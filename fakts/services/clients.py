"""Client lifecycle on the unified Client model.

Registration (``create_public_client``) mints an unbound public client row;
approval (``bind_client``) fills the same row in place — membership,
organization, release/hub, instance mappings, and the real scope string.
Depends on :mod:`fakts.services.rendering` for ``auto_compose``.
"""

import hashlib
import json
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet

from fakts import base_models, enums, models
from fakts.base_models import BASE_OIDC_SCOPES, Manifest
from fakts.models import generate_client_id
from fakts.services.rendering import auto_compose
from karakter import models as karakter_models
from karakter.hashers import hash_device_id

logger = logging.getLogger(__name__)

# Every fakts client is a *public* OAuth2 client: it holds no secret, exchanges
# its device code once, and from then on its identity is the rotated
# refresh-token chain. authorization_code is included so website-kind clients
# (with registered redirect URIs and PKCE) can use the standard code flow.
# Clients that log in with a mandate key are registered for that grant only
# (see fakts.services.mandates).
FAKTS_CLIENT_GRANT_TYPES = (
    "urn:ietf:params:oauth:grant-type:device_code refresh_token authorization_code"
)


class DeviceAuthRequired(Exception):
    """Raised when an organization requires device authentication but the client
    manifest carries no ``device_id``."""


def hash_manifest(manifest: Manifest) -> str:
    """Return a stable SHA-256 hash of a manifest for change detection."""
    dumped = manifest.model_dump(mode="json")
    # A requirement without a version hashes as it did before the field existed.
    for requirement in dumped.get("requirements") or []:
        if requirement.get("version") is None:
            requirement.pop("version", None)
    # Likewise a manifest without setting slots.
    if not dumped.get("settings"):
        dumped.pop("settings", None)
    return hashlib.sha256(json.dumps(dumped, sort_keys=True).encode()).hexdigest()


def create_public_client(
    kind: str = enums.ClientKindVanilla.DEVELOPMENT.value,
    role: str = enums.ClientRoleVanilla.INTERFACE.value,
    redirect_uris: list[str] | None = None,
    public: bool = False,
    grant_types: str = FAKTS_CLIENT_GRANT_TYPES,
) -> models.Client:
    """Dynamic client registration: mint an *unbound* public client row.

    The row carries only identity and the requested attributes; it cannot get a
    token until :func:`bind_client` attaches a membership at approval.
    """
    return models.Client.objects.create(
        client_id=generate_client_id(),
        client_secret="",
        token_endpoint_auth_method="none",
        grant_types=grant_types,
        scope="",
        kind=kind,
        role=role if isinstance(role, str) else role.value,
        redirect_uris=" ".join(redirect_uris) if redirect_uris else "",
        public=public,
    )


def finalize_client_scope(client: models.Client) -> str:
    """Write the client's real requestable scope: the granted organization
    scopes (``Client.scopes`` M2M) on top of the OIDC base scopes. This is the
    scope unification point — issued JWTs carry these instead of silently
    falling back to the OIDC defaults."""
    granted = sorted(
        set(client.scopes.values_list("identifier", flat=True)) - set(BASE_OIDC_SCOPES)
    )
    scope = " ".join(BASE_OIDC_SCOPES + granted)
    client.scope = scope
    client.save(update_fields=["scope"])
    return scope


def find_unchanged_client(
    staged: models.Client,
    manifest: base_models.Manifest,
    membership: karakter_models.Membership,
    hub: models.Hub | None,
) -> models.Client | None:
    """The client this approval would replace, if the app did not change.

    An app approved again by the same member, on the same device, into the same
    hub, as the same kind and role, with a byte-for-byte identical manifest is the
    same installation: it keeps its client_id (so the services that key on it, like
    rekuest's agents, see the same client) and only gets a fresh session. A device-
    less login counts as the same device as every other device-less login.
    """
    organization = membership.organization
    candidates = models.Client.objects.filter(
        membership=membership,
        hub=hub,
        kind=staged.kind,
        role=staged.role,
        mandate__isnull=True,
        release__app__organization=organization,
        release__app__identifier=manifest.identifier,
        release__version=manifest.version,
        manifest_hash=hash_manifest(manifest),
    ).exclude(pk=staged.pk)
    if manifest.device_id:
        candidates = candidates.filter(
            node__organization=organization,
            node__node_id=hash_device_id(manifest.device_id, organization),
        )
    else:
        candidates = candidates.filter(node__isnull=True)
    return candidates.first()


@transaction.atomic
def bind_client(
    client: models.Client,
    manifest: base_models.Manifest,
    membership: karakter_models.Membership,
    hub: models.Hub | None = None,
    declined_requirements: list[str] | None = None,
    device_name: str | None = None,
    mandate: models.Mandate | None = None,
    setting_picks: dict[str, int | str | None] | None = None,
) -> models.Client:
    """Approve a registered client: bind it to a membership and fill in the
    app side (org-scoped App/Release, node, instance mappings, scopes) in place.

    Re-approval rotates identity: any *other* bound client for the same
    (release identity, membership, node, hub) is deleted — the old client_id
    and its refresh chain die, and this row (with its fresh client_id from
    registration) takes over. The mandates the old row issued move to this one:
    re-approving an app is the same issuer.

    A client logging in with a mandate key (``mandate``) acts as the grantor; its
    identity is the mandate and the device instead, so it never rotates the
    grantor's own login out (or is rotated out by it).
    """
    from fakts.services.hub_visibility import ensure_not_hidden
    from fakts.utils import download_logo

    # A hub hidden from the member takes no app of theirs (fakts.services.hub_visibility).
    ensure_not_hidden(hub, membership)

    organization = membership.organization
    user = membership.user

    try:
        logo = download_logo(manifest.logo) if manifest.logo else None
    except Exception as e:
        raise ValueError(f"Could not download logo {e}") from e

    display_name = manifest.title or manifest.identifier

    # Apps are org-scoped: the same identifier registered in two organizations
    # is two rows, so one tenant's manifest can never mutate another's catalog.
    app, _ = models.App.objects.get_or_create(
        identifier=manifest.identifier,
        organization=organization,
        defaults={"name": display_name},
    )
    dirty = False
    if logo:
        app.logo = logo
        dirty = True
    if manifest.title and app.name != manifest.title:
        app.name = manifest.title
        dirty = True
    if dirty:
        app.save()

    release, _ = models.Release.objects.update_or_create(
        app=app,
        version=manifest.version,
        defaults={
            "name": manifest.title or manifest.version,
            "logo": logo,
            "scopes": manifest.scopes,
            "requirements": manifest.model_dump()["requirements"],
        },
    )

    if organization.require_device_auth and not manifest.device_id:
        raise DeviceAuthRequired(
            "This organization requires device authentication; the client manifest "
            "must include a device_id."
        )

    if manifest.device_id:
        node = models.Device.objects.get_or_create(
            organization=organization,
            node_id=hash_device_id(manifest.device_id, organization),
            defaults={"name": device_name},
        )[0]
    else:
        node = None

    # Identity rotation on re-approval: the previous installation's client (and
    # with it its refresh chain and report history) is deleted.
    if mandate is None:
        stale = models.Client.objects.filter(
            release=release,
            membership=membership,
            node=node,
            hub=hub,
            kind=client.kind,
            mandate__isnull=True,
        )
    else:
        stale = models.Client.objects.filter(mandate=mandate, node=node)
    stale = stale.exclude(pk=client.pk)
    # Re-parent before the delete: the cascade would otherwise take the
    # mandates the old row issued with it.
    models.Mandate.objects.filter(issuing_client__in=stale).update(
        issuing_client=client
    )
    stale.delete()

    _keep_identities(client, release)

    client.mandate = mandate
    client.manifest_hash = hash_manifest(manifest)
    client.membership = membership
    client.organization = organization
    client.release = release
    client.hub = hub
    client.node = node
    client.name = display_name
    client.manifest = manifest.model_dump()
    client.logo = logo or release.logo
    client.public_sources = (
        [t.model_dump() for t in manifest.public_sources]
        if manifest.public_sources
        else []
    )
    client.save()

    client = auto_compose(
        client,
        manifest,
        user,
        organization,
        device=node,
        declined_requirements=declined_requirements,
        setting_picks=setting_picks,
    )

    # What the app asks for and the organization has. A scope no service of the organization
    # declares grants nothing to grant: an app that knows many services (Orkestrator asks for
    # each one's all-scope) still logs in where only some of them run. A mandate's pin is
    # stricter: it refuses a scope the organization does not define (fakts.services.mandates).
    client.scopes.clear()
    requested = set(manifest.scopes or [])
    held = list(
        karakter_models.Scope.objects.filter(
            identifier__in=requested, organization=organization
        )
    )
    client.scopes.add(*held)
    absent = sorted(requested - {scope.identifier for scope in held})
    if absent:
        logger.info(
            "Client %s asked for scopes %s that %s does not define; not granted",
            client.client_id,
            ", ".join(absent),
            organization.slug,
        )

    finalize_client_scope(client)

    # The client's hub decides which hub sidecar its app sidecar may reach.
    from ionscale.acl import schedule_acl_apply

    schedule_acl_apply(organization.pk)

    return client


def _keep_identities(client: models.Client, release: models.Release) -> None:
    """Give a client that moves to another release its identity there (``ClientIdentity``).

    Called before the release is written. Nothing happens for a first binding or
    a re-binding on the same release. On a move, the release it leaves keeps the
    id it has had in its tokens so far (the client's own, if it never moved), and
    the release it arrives at gets one of its own, or the one it had there before.
    """
    previous_id = client.release_id
    if previous_id is None or previous_id == release.pk:
        return
    models.ClientIdentity.objects.get_or_create(
        client=client,
        release_id=previous_id,
        defaults={"token_client_id": client.token_client_id},
    )
    models.ClientIdentity.objects.get_or_create(client=client, release=release)


MANIFEST_UNCHANGED = "unchanged"
MANIFEST_ADOPTED = "adopted"
MANIFEST_APPROVAL_REQUIRED = "approval_required"


def offer_manifest(client: models.Client, manifest: base_models.Manifest) -> str | None:
    """A running installation says what it is now: adopt it if nobody has to be asked.

    An app sends its manifest with every refresh. Mostly it is the one the client
    was approved with, and nothing happens. After an update it differs, and then:

    - it asks for nothing more than was approved (the same app on the same
      device, no scope and no service beyond those of the manifest a person
      approved): the client is re-bound to it in place. It keeps its session, and
      moves to the new release under an identity of its own there
      (``ClientIdentity``), so what it did as the earlier version stays that
      version's.
    - it asks for more, or for anything a person has to look at: nothing changes,
      and the caller is told so (``MANIFEST_APPROVAL_REQUIRED``). The client keeps
      working as what was approved until someone approves it again.

    Returns None for a client this does not apply to (a hub, a relying party, a
    client that logs in with a mandate key: that one re-binds in its own grant).
    Never raises: a refresh must not fail over what it was only offered.
    """
    if (
        client.release_id is None
        or client.membership_id is None
        or client.mandate_id is not None
    ):
        return None
    if client.manifest_hash == hash_manifest(manifest):
        return MANIFEST_UNCHANGED

    membership = client.membership
    organization = membership.organization
    try:
        approved = base_models.Manifest(**client.manifest)
    except Exception:
        return MANIFEST_APPROVAL_REQUIRED

    if manifest.identifier != client.release.app.identifier:
        return MANIFEST_APPROVAL_REQUIRED
    held_device = client.node.node_id if client.node_id is not None else None
    offered_device = (
        hash_device_id(manifest.device_id, organization) if manifest.device_id else None
    )
    if held_device != offered_device:
        return MANIFEST_APPROVAL_REQUIRED
    if organization.require_device_auth and not manifest.device_id:
        return MANIFEST_APPROVAL_REQUIRED
    if not set(manifest.scopes or []) <= set(approved.scopes or []) | set(
        BASE_OIDC_SCOPES
    ):
        return MANIFEST_APPROVAL_REQUIRED
    if not {r.service for r in manifest.requirements or []} <= {
        r.service for r in approved.requirements or []
    }:
        return MANIFEST_APPROVAL_REQUIRED
    if {s.key for s in manifest.settings if s.required} - {
        s.key for s in approved.settings
    }:
        return MANIFEST_APPROVAL_REQUIRED

    # Another login of this person already holds the place this client would move
    # to (the same app version on the same device and hub): binding would delete
    # it and end its session. Two browsers without a device id are the usual case.
    taken = models.Client.objects.filter(
        release__app_id=client.release.app_id,
        release__version=manifest.version,
        membership=membership,
        node_id=client.node_id,
        hub_id=client.hub_id,
        mandate__isnull=True,
    ).exclude(pk=client.pk)
    if taken.exists():
        return MANIFEST_APPROVAL_REQUIRED

    # What the person declined when they approved stays declined.
    declined = [
        key for key, status in (client.statuses or {}).items() if status == "denied"
    ]
    try:
        bind_client(
            client, manifest, membership, hub=client.hub, declined_requirements=declined
        )
    except Exception:
        logger.exception(
            "Could not adopt the manifest client %s offered", client.client_id
        )
        return None
    logger.info(
        "Client %s moved to %s %s without re-approval",
        client.client_id,
        manifest.identifier,
        manifest.version,
    )
    return MANIFEST_ADOPTED


PRIOR_ACCESS_ACTIVE = "active"
PRIOR_ACCESS_EXPIRED = "expired"
PRIOR_ACCESS_REVOKED = "revoked"


def find_prior_clients(
    manifest: Manifest, user: karakter_models.User
) -> QuerySet[models.Client]:
    """Bound clients ``user`` previously approved for the app/device this manifest
    describes, most recently seen first.

    Used by the configure page to say "you already authorized this app on this
    device into hub X" and to preselect that hub when the device re-registers
    after its refresh chain died. The lookup is derived from the surviving
    ``Client`` rows only (``bind_client`` deletes them at *re*-approval, never at
    token expiry), so nothing is persisted for it.

    Scoping is deliberate: ``device_id`` is self-asserted by an unauthenticated
    device, so the answer must never reveal anything about other users. Only
    clients bound to one of the caller's own memberships are considered, and the
    device id is hashed with each of the caller's organizations' salts (the hash
    is per-organization). A manifest without ``device_id`` matches nothing.
    """
    if not manifest.device_id:
        return models.Client.objects.none()

    memberships = karakter_models.Membership.objects.filter(user=user).select_related(
        "organization"
    )
    node_q = Q(pk__in=[])
    for membership in memberships:
        organization = membership.organization
        node_q |= Q(
            node__organization=organization,
            node__node_id=hash_device_id(manifest.device_id, organization),
        )

    return (
        models.Client.objects.filter(node_q)
        .filter(
            membership__user=user,
            hub__isnull=False,
            release__app__identifier=manifest.identifier,
            mandate__isnull=True,
        )
        .select_related("hub", "hub__organization", "release", "release__app", "node")
        .prefetch_related("scopes")
        .order_by("-last_reported_at", "-created_at")
    )


def client_access_state(client: models.Client) -> str:
    """Whether a previously approved client can still refresh.

    ``revoked``: its newest token was revoked (operator action or reuse
    detection) — the configure page must not present re-approval as a routine
    renewal in that case. ``expired``: the chain simply ran out (or never issued
    a token). ``active``: it can still refresh, i.e. the new registration is a
    parallel install rather than a renewal.
    """
    from authapp.models import OAuth2Token

    if client.mandate_id is not None:
        # A mandated client has no refresh chain: it is as alive as its mandate.
        mandate = client.mandate
        if mandate.is_live():
            return PRIOR_ACCESS_ACTIVE
        return (
            PRIOR_ACCESS_REVOKED
            if mandate.revoked_at is not None
            else PRIOR_ACCESS_EXPIRED
        )

    latest = (
        OAuth2Token.objects.filter(client_id=client.client_id)
        .order_by("-issued_at", "-id")
        .first()
    )
    if latest is None:
        return PRIOR_ACCESS_EXPIRED
    if latest.revoked:
        return PRIOR_ACCESS_REVOKED
    if latest.is_refresh_token_active():
        return PRIOR_ACCESS_ACTIVE
    return PRIOR_ACCESS_EXPIRED


def _resolve_reported_alias(
    client: models.Client, alias_id: str | None
) -> models.InstanceAlias | None:
    """Resolve an alias id from a self-report, scoped to the client's organization.

    The alias id arrives from a Bearer-authenticated client and must never be
    trusted verbatim: scoping the lookup to the instances of the client's own
    organization keeps one tenant from attaching its reports to (or probing the
    existence of) another tenant's aliases. An unknown or foreign id is treated
    as "no alias" — the key's valid/reason are still recorded, but the foreign
    reference is not applied.
    """
    if not alias_id:
        return None
    if client.organization_id is None:
        return None
    alias = (
        models.InstanceAlias.objects.filter(
            id=alias_id, instance__hub__organization_id=client.organization_id
        )
        .select_related("instance")
        .first()
    )
    if alias is None:
        logger.warning(
            "Client %s reported alias %r which is not visible in its organization; ignoring the reference",
            client.client_id,
            alias_id,
        )
    return alias


@transaction.atomic
def report_client(
    client: models.Client, claim: base_models.ReportRequest
) -> models.Client:
    """Record a client's self-report (functional flag + per-requirement alias reports).

    The client is resolved by the caller from its Bearer access token (the
    JWT's `client_id` claim) — the old opaque client token no longer exists.

    Also snapshots the report into a ``Report`` row, updates the client's
    ``last_healthy_report`` pointer when the client reports healthy, and prunes
    the client's report history to the latest ``settings.CLIENT_REPORT_RETENTION``
    (the last-healthy report is always kept, even if it falls outside that window).
    """
    # Lock the client row so concurrent reports don't race the prune / pointer update.
    client = models.Client.objects.select_for_update().get(pk=client.pk)
    client.functional = claim.functional
    # A fresh report is unacknowledged by definition: whatever an operator
    # resolved applied to the *previous* report. This is what makes a still-broken
    # client reappear on the dashboard's action list after being triaged.
    client.latest_report_resolved = False
    # The client has now reported, so an operator's outstanding request is
    # satisfied — clearing it here is what stops `please_report` from being
    # repeated on every subsequent token refresh.
    client.report_requested_at = None
    client.report_requested_by = None
    client.save()

    for req_key, alias_report in claim.alias_reports.items():
        alias = _resolve_reported_alias(client, alias_report.alias_id)

        models.UsedAlias.objects.update_or_create(
            client=client,
            key=req_key,
            defaults={
                "alias": alias,
                "valid": alias_report.valid,
                "reason": alias_report.reason,
            },
        )

    # Snapshot this report (raw payload; valid/reason are the frozen issue signal).
    report = models.Report.objects.create(
        client=client,
        functional=claim.functional,
        alias_reports={
            key: {"alias_id": r.alias_id, "valid": r.valid, "reason": r.reason}
            for key, r in claim.alias_reports.items()
        },
    )

    # Track the last healthy report; it persists across pruning.
    if claim.functional:
        client.last_healthy_report = report
        client.save(update_fields=["last_healthy_report"])

    # Keep only the latest N reports, but never delete the last-healthy pointer's target.
    retention = getattr(settings, "CLIENT_REPORT_RETENTION", 5)
    keep_ids = list(
        models.Report.objects.filter(client=client)
        .order_by("-created_at", "-id")
        .values_list("id", flat=True)[:retention]
    )
    if client.last_healthy_report_id:
        keep_ids.append(client.last_healthy_report_id)
    models.Report.objects.filter(client=client).exclude(id__in=keep_ids).delete()

    return client
