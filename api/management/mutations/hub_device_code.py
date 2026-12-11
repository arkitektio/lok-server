import logging

import kante
import strawberry
from django.db import IntegrityError, transaction
from graphql import GraphQLError
from kante import Info
from pydantic import ValidationError as PydanticValidationError

from api.management import types
from api.management.authz import (
    HUB_ADMIN_REQUIRED,
    assert_member,
    get_or_denied,
    is_owner_or_admin,
)
from api.management.device_code_authz import resolve_device_code_with_proof
from fakts import logic
from fakts import models as fakts_models
from fakts.base_models import HubManifest
from fakts.services import aliases as alias_services
from fakts.services import hubs as hub_services
from fakts.services import versions
from fakts.services.hub_tls import validate_tls_certificate
from fakts.services.instance_keys import validate_challenge_key
from fakts.services.mandates import MandateError
from fakts.services.permissions import register_permissions
from karakter import models
from karakter.hashers import hash_device_id

logger = logging.getLogger(__name__)


@kante.input
class AcceptHubDeviceCodeInput:
    """Input for accepting a pending hub device code into an organization."""

    device_code: strawberry.ID
    code: str = strawberry.field(
        description="The user-facing code the device displayed — proof that the approver actually saw the enrolment request"
    )
    organization: strawberry.ID
    allow_ionscale: bool = True


def accept_hub_device_code(
    info: Info, input: AcceptHubDeviceCodeInput
) -> types.ManagementHub:
    """
    Accept a pending hub device code: provision the hub described by its staged
    manifest (service instances, roles, scopes, aliases, clients) inside the
    organization and bind the hub's identity client to the caller's membership.

    Requires the user code the device displayed (proof of possession) and
    ownership of — or the `admin` role in — the target organization.

    A manifest whose identifier already names a hub in the organization
    re-authorizes that hub in place: its instances, aliases and clients are
    upserted, its identity moves to the new staged client (the old one's
    refresh chain dies), and its mesh key is rotated.
    """
    user = info.context.request.user
    device_code = resolve_device_code_with_proof(
        fakts_models.DeviceCode,
        device_code_id=input.device_code,
        code=input.code,
        kind="hub",
    )
    organization = get_or_denied(models.Organization.objects, id=input.organization)

    # Creates a hub (plus service instances and auth keys) inside `organization`.
    # Membership first, so a non-member still only learns the generic denial;
    # a member who is not an owner/admin gets told to ask one.
    assert_member(info, organization)
    if not is_owner_or_admin(user, organization):
        raise GraphQLError(HUB_ADMIN_REQUIRED)

    try:
        manifest = device_code.hub_manifest_as_model
    except (PydanticValidationError, TypeError) as exc:
        raise GraphQLError(
            "The staged hub manifest of this device code is malformed."
        ) from exc

    try:
        with transaction.atomic():
            return _provision_hub(
                info, input, device_code, organization, manifest, user
            )
    except IntegrityError as exc:
        # A concurrent accept of the same identifier, or a duplicate further down
        # the manifest; the transaction leaves no half-built hub behind.
        raise GraphQLError(
            "Could not provision the hub: the manifest conflicts with existing objects in this organization."
        ) from exc


def _provision_hub(
    info: Info,
    input: AcceptHubDeviceCodeInput,
    device_code: fakts_models.DeviceCode,
    organization: models.Organization,
    manifest: HubManifest,
    user: models.User,
) -> fakts_models.Hub:
    # The hub names itself: authorized again under the same uid, it is the same hub, and what it
    # says now replaces what was known of it (its label, its services and their keys).
    hub, created = fakts_models.Hub.objects.select_for_update().get_or_create(
        organization=organization,
        uid=manifest.uid,
        defaults={
            "identifier": manifest.identifier,
            "name": manifest.identifier,
            "description": manifest.description or "",
            "creator": user,
        },
    )
    if not created:
        hub.identifier, hub.name = manifest.identifier, manifest.identifier
        hub.description = manifest.description or hub.description
        hub.save(update_fields=["identifier", "name", "description"])
    # What it says now replaces what was known: a new certificate is the rotation, none makes
    # it a plain-HTTP hub again.
    hub.tls_certificate = (
        validate_tls_certificate(manifest.tls_certificate)
        if manifest.tls_certificate
        else None
    )
    hub.save(update_fields=["tls_certificate"])
    # A service the hub no longer runs goes, with the grants that were listed under it.
    hub.instances.exclude(
        instance_id__in=[servicer.name for servicer in manifest.instances]
    ).delete()

    for servicer in manifest.instances:
        service_manifest = servicer.manifest
        device_id = service_manifest.device_id
        if device_id:
            device, _ = fakts_models.Device.objects.get_or_create(
                organization=organization,
                node_id=hash_device_id(device_id, organization),
            )
        else:
            device = None
        service, _ = fakts_models.Service.objects.get_or_create(
            identifier=service_manifest.identifier,
            organization=organization,
            defaults={
                "name": service_manifest.identifier,
                "description": service_manifest.description or "",
            },
        )
        # One service of a name per hub: authorized again (by another admin, with another
        # release, from another device), it is the same instance, named as the hub names it.
        instance = fakts_models.ServiceInstance.objects.filter(
            hub=hub, instance_id=servicer.name
        ).first()
        release = versions.release_for(
            service,
            service_manifest.version,
            instance,
            settings=[slot.model_dump() for slot in service_manifest.settings],
        )
        if instance is None:
            instance = fakts_models.ServiceInstance.objects.create(
                release=release,
                device=device,
                steward=user,
                token=servicer.name,
                hub=hub,
                instance_id=servicer.name,
                organization=organization,
            )
        elif (instance.release, instance.device, instance.steward) != (
            release,
            device,
            user,
        ):
            instance.release, instance.device, instance.steward = release, device, user
            instance.save(update_fields=["release", "device", "steward"])

        # The instance's public key, vouched for from here on (its private half never left the
        # instance). A re-authorized hub may bring a new one: that is the rotation.
        if (
            service_manifest.challenge_key
            and instance.public_key != service_manifest.challenge_key
        ):
            instance.public_key = validate_challenge_key(service_manifest.challenge_key)
            instance.save(update_fields=["public_key"])

        register_permissions(instance, service_manifest)

        for alias in servicer.aliases:
            alias_services.upsert_instance_alias(instance, alias)

    accepting_user = info.context.request.user
    membership = get_or_denied(
        models.Membership.objects, user=accepting_user, organization=organization
    )

    # The hub's own apps are approved with it: each gets a mandate under the key the
    # hub proposed, granted by the approver. Re-authorization re-pins them.
    try:
        hub_services.ensure_hub_mandates(hub, manifest, membership)
    except MandateError as e:
        raise GraphQLError(str(e)) from e

    # Bind the staged (registered-at-start) client to the hub and the approving
    # user's membership: the hub server polls the token endpoint as this client
    # and receives its config in the token response envelope.
    staged = device_code.client
    staged.membership = membership
    staged.organization = organization
    staged.scope = "openid"
    staged.name = manifest.identifier
    staged.save()
    previous_identity = hub.client
    hub.client = staged
    hub.save(update_fields=["client"])
    if previous_identity is not None and previous_identity.pk != staged.pk:
        # The re-authorizing server takes over; the old one's refresh chain dies.
        previous_identity.delete()

    if input.allow_ionscale and manifest.request_auth_key:
        _grant_hub_mesh_key(device_code, user, hub)

    device_code.organization = organization
    device_code.granted_scope = "openid"
    device_code.save()

    return hub


def _grant_hub_mesh_key(
    device_code: fakts_models.DeviceCode, user: models.User, hub: fakts_models.Hub
) -> None:
    """Mint (or rotate) the hub's mesh key onto the code; the token response hands
    it out once, exactly like an app's.

    Best-effort: without a mesh, or with ionscale failing, the hub is still
    provisioned (a savepoint keeps a failure from poisoning the accept's
    transaction) and can join the mesh interactively.
    """
    try:
        with transaction.atomic():
            key = logic.enroll_hub_on_mesh(user=user, hub=hub)
    except Exception:
        logger.warning("Could not mint a mesh key for hub %s", hub, exc_info=True)
        return
    if key is not None:
        device_code.auth_key = key
        device_code.save(update_fields=["auth_key"])


@kante.input
class DeclineHubDeviceCodeInput:
    """Input for declining a pending device code."""

    device_code: strawberry.ID
    code: str | None = strawberry.field(
        default=None,
        description="The code the device displayed. Proves the caller was actually "
        "shown this enrolment; without it, a guessed id is enough to deny "
        "someone else's. Optional only until clients are updated to send it.",
    )


def decline_hub_device_code(
    info: Info, input: DeclineHubDeviceCodeInput
) -> types.ManagementHubDeviceCode:
    """
    Decline a pending hub device code.

    Marks the device code as denied; the polling hub receives `access_denied`.
    """
    device_code = resolve_device_code_with_proof(
        fakts_models.DeviceCode,
        device_code_id=input.device_code,
        code=input.code,
        kind="hub",
    )

    device_code.denied = True
    device_code.save()

    return device_code
