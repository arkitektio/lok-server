"""Device-code flow: staging device codes and validating them into clients."""

import datetime
import logging

from django.db import transaction
from django.utils import timezone

from fakts import base_models, enums, models
from fakts.services.clients import (
    bind_client,
    create_public_client,
    find_unchanged_client,
)
from fakts.services.tokens import create_challenge_code, create_device_code
from fakts.utils import download_logo
from karakter import models as karakter_models

logger = logging.getLogger(__name__)

# `expiration_time_seconds` arrives in an *unauthenticated* start request, and was
# applied verbatim — so an anonymous caller could stage a code that stays pending
# (and brute-forceable) indefinitely. Clamp it to a sane ceiling.
MAX_DEVICE_CODE_LIFETIME_SECONDS = 900


def _expires_at(requested_seconds: int) -> datetime.datetime:
    """Clamp a caller-supplied lifetime and turn it into an absolute deadline."""
    seconds = max(1, min(int(requested_seconds), MAX_DEVICE_CODE_LIFETIME_SECONDS))
    return timezone.now() + datetime.timedelta(seconds=seconds)


class LogoDownloadError(Exception):
    """Raised when a manifest logo could not be downloaded while staging a device code."""


def start_device_code(
    start_grant: base_models.DeviceCodeStartRequest,
) -> models.DeviceCode:
    """Stage a (client) device code from a start request, downloading the logo.

    This is also dynamic client registration: a *public* OAuth2 client is
    minted here so the device can immediately poll the token endpoint
    (grant_type urn:ietf:params:oauth:grant-type:device_code) as that client.
    It stays unusable until a human accepts the code — only then does it gain a
    membership (organization) and scopes. Purging the device code of a
    never-approved registration deletes the orphan OAuth2 client with it (see
    ``purge_expired_device_codes``).
    """
    manifest = start_grant.manifest

    try:
        # Validation only: the logo must be downloadable, but it is re-fetched
        # (and stored) at accept by bind_client.
        download_logo(manifest.logo) if manifest.logo else None
    except Exception as e:
        raise LogoDownloadError(str(e)) from e

    logger.debug(
        "Received start challenge for %s:%s", manifest.identifier, manifest.version
    )

    # Registration writes the requested attributes straight onto the staged
    # (unbound) client — the staged row IS the client.
    client = create_public_client(
        kind=start_grant.requested_client_kind.value,
        role=start_grant.requested_client_role.value,
        redirect_uris=start_grant.redirect_uris,
        public=start_grant.request_public,
    )

    return models.DeviceCode.objects.create(
        kind=enums.DeviceCodeKindChoices.APP.value,
        code=create_device_code(),
        secret=create_challenge_code(),
        client=client,
        staging_manifest=manifest.model_dump(mode="json"),
        expires_at=_expires_at(start_grant.expiration_time_seconds),
        request_auth_key=start_grant.request_auth_key,
    )


def purge_expired_device_codes() -> int:
    """Delete expired, never-approved device codes and their orphan OAuth2 clients.

    Approved codes are burned at token issuance; this reaps the ones nobody
    ever accepted so dynamically registered (but unbound) OAuth2 clients don't
    accumulate. Called opportunistically from the authorization endpoints.
    """
    count = 0
    expired = models.DeviceCode.objects.filter(
        expires_at__lt=timezone.now(), client__membership__isnull=True
    ).select_related("client")
    for device_code in expired:
        # Deleting the staged client cascades onto its device code.
        device_code.client.delete()
        count += 1
    return count


def start_hub_device_code(
    start_grant: base_models.HubStartRequest,
) -> models.DeviceCode:
    """Stage a hub device code from a start request, downloading the logo."""
    manifest = start_grant.hub

    try:
        logo = download_logo(manifest.logo) if manifest.logo else None  # noqa: F841 (validates logo is reachable)
    except Exception as e:
        raise LogoDownloadError(str(e)) from e

    logger.debug("Received start challenge for %s", manifest.identifier)

    client = create_public_client(kind=enums.ClientKindVanilla.HUB.value)

    return models.DeviceCode.objects.create(
        kind=enums.DeviceCodeKindChoices.HUB.value,
        code=create_device_code(),
        secret=create_challenge_code(),
        client=client,
        staging_manifest=manifest.model_dump(mode="json"),
        expires_at=_expires_at(start_grant.expiration_time_seconds),
    )


def start_mesh_device_code(
    start_grant: base_models.MeshDeviceCodeStartRequest,
) -> models.MeshDeviceCode:
    """Stage a mesh device code from a start request.

    A machine requests to join an organization's mesh; a human authorizer later accepts
    (minting the pre-auth key) via the management GraphQL. ``code`` is the human-visible
    value for the configure URL, ``challenge_code`` is the secret the machine polls with.
    """
    logger.debug(
        "Received mesh start challenge for machine %r",
        start_grant.requested_machine_name,
    )

    return models.MeshDeviceCode.objects.create(
        code=create_device_code(),
        challenge_code=create_challenge_code(),
        requested_machine_name=start_grant.requested_machine_name,
        description=start_grant.description,
        staging_ephemeral=start_grant.ephemeral,
        staging_tags=start_grant.tags,
        staging_relay=start_grant.relay,
        expires_at=_expires_at(start_grant.expiration_time_seconds),
    )


@transaction.atomic
def validate_device_code(
    device_code: models.DeviceCode,
    user: models.AbstractUser,
    organization: models.Organization,
    hub: models.Hub,
    device_name: str | None = None,
    declined_requirements: list[str] | None = None,
    setting_picks: dict[str, int | str | None] | None = None,
) -> models.DeviceCode:
    """Approve a device code: bind the staged (registered-at-start) client to
    the approving user's membership in place.

    An app approved again unchanged (``find_unchanged_client``) keeps its earlier
    client: the code points to that client, the staged row goes, and the device,
    which still polls as the staged client_id (``polling_client_id``), gets tokens
    for the earlier client_id. Otherwise re-approval rotates identity:
    ``bind_client`` deletes any other bound client for the same (release,
    membership, node, hub), and the previous installation's client_id and refresh
    chain die.
    """
    membership = karakter_models.Membership.objects.get(
        user=user, organization=organization
    )
    from fakts.services.hub_visibility import ensure_not_hidden

    ensure_not_hidden(hub, membership)
    manifest = device_code.manifest_as_model
    staged = device_code.client

    kept = find_unchanged_client(staged, manifest, membership, hub)
    if kept is not None:
        # A code of the kept client that was approved but never polled is stale now.
        models.DeviceCode.objects.filter(client=kept).exclude(
            pk=device_code.pk
        ).delete()
        kept.redirect_uris = staged.redirect_uris
        kept.public = staged.public
        kept.save(update_fields=["redirect_uris", "public"])
        device_code.polling_client_id = staged.client_id
        device_code.client = kept
        device_code.save(update_fields=["polling_client_id", "client"])
        staged.delete()

    client = bind_client(
        device_code.client,
        manifest,
        membership,
        hub=hub,
        declined_requirements=declined_requirements,
        device_name=device_name,
        setting_picks=setting_picks,
    )

    device_code.organization = organization
    device_code.granted_scope = client.scope
    device_code.save()
    return device_code


# --- sign-in by redirect ----------------------------------------------------


def start_redirect_code(
    start: base_models.AppRedirectStartRequest, issuer: str
) -> models.DeviceCode:
    """Stage a sign-in by redirect: the same staged client and approval page as
    the device code, ending in an authorization code instead of a poll.

    The redirect URI is checked against the client kind here; against the
    organization's return addresses only at approval, once one is picked.
    """
    from fakts.return_addresses import check_kind

    check_kind(start.redirect_uri, start.requested_client_kind.value)
    manifest = start.manifest
    try:
        download_logo(manifest.logo) if manifest.logo else None
    except Exception as e:
        raise LogoDownloadError(str(e)) from e

    client = create_public_client(
        kind=start.requested_client_kind.value,
        role=start.requested_client_role.value,
        redirect_uris=[start.redirect_uri.strip()],
        public=start.request_public,
    )
    return models.DeviceCode.objects.create(
        kind=enums.DeviceCodeKindChoices.APP.value,
        mode=enums.DeviceCodeModeChoices.REDIRECT.value,
        code=create_device_code(),
        secret=create_challenge_code(),
        client=client,
        staging_manifest=manifest.model_dump(mode="json"),
        expires_at=_expires_at(start.expiration_time_seconds),
        request_auth_key=start.request_auth_key,
        redirect_uri=start.redirect_uri.strip(),
        redirect_state=start.state,
        redirect_issuer=issuer,
        code_challenge=start.code_challenge,
        code_challenge_method=start.code_challenge_method,
    )


def mint_redirect_code(device_code: models.DeviceCode) -> str:
    """After approval: the authorization code the browser returns with.

    Written as the code grant's own ``save_authorization_code`` writes it (the
    approving membership, the exact redirect URI, the PKCE challenge), so the
    exchange at ``/o/token/`` is the standard grant, PKCE and redirect URI
    matching included.
    """
    from authlib.common.security import generate_token

    from authapp.models import AuthorizationCode

    client = device_code.client
    code = generate_token(48)
    AuthorizationCode.objects.create(
        code=code,
        client_id=client.client_id,
        redirect_uri=device_code.redirect_uri,
        scope=device_code.granted_scope,
        membership=client.membership,
        code_challenge=device_code.code_challenge,
        code_challenge_method=device_code.code_challenge_method,
    )
    device_code.issued_code = code
    device_code.save(update_fields=["issued_code"])
    return code


def return_to(device_code: models.DeviceCode) -> str | None:
    """Where the browser goes once a sign-in by redirect is decided: the app's
    redirect URI with the code (or ``access_denied``), its ``state`` and the
    issuer. The client id goes along: approving an app again may keep its
    earlier client, which is then the one the code belongs to."""
    from urllib.parse import urlencode, urlsplit, urlunsplit

    if not device_code.is_redirect:
        return None
    if device_code.denied:
        params = {"error": "access_denied", "error_description": "The sign-in was declined."}
    elif device_code.issued_code:
        params = {"code": device_code.issued_code, "client_id": device_code.client.client_id}
    else:
        return None
    if device_code.redirect_state:
        params["state"] = device_code.redirect_state
    if device_code.redirect_issuer:
        params["iss"] = device_code.redirect_issuer
    parts = urlsplit(device_code.redirect_uri)
    query = "&".join(filter(None, [parts.query, urlencode(params)]))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def purge_spent_redirect_codes() -> int:
    """Delete redirect sign-ins approved but never exchanged, once their code is past use."""
    cutoff = timezone.now() - datetime.timedelta(minutes=15)
    deleted, _ = models.DeviceCode.objects.filter(
        mode=enums.DeviceCodeModeChoices.REDIRECT.value,
        expires_at__lt=cutoff,
        client__membership__isnull=False,
    ).delete()
    return deleted
