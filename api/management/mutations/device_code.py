import logging

import kante
import strawberry
from django.db import transaction
from graphql import GraphQLError
from kante import Info

from api.management import types
from api.management.authz import (
    DENIED,
    as_model,
    assert_member_or_guest,
    get_or_denied,
    get_user,
)
from api.management.device_code_authz import resolve_device_code_with_proof
from fakts import logic, return_addresses
from fakts import models as fakts_models
from fakts.services import device_codes
from fakts.services import settings as setting_services
from fakts.services.mandates import is_org_admin
from fakts.services.hub_visibility import assert_visible
from karakter import models as karakter_models
from karakter.collaboration_grants import granted_hub_ids, mesh_hub_ids

logger = logging.getLogger(__name__)


@kante.input
class SettingBindingPickInput:
    """What one of the app's setting slots is bound to: a value you may use, or a new one of yours."""

    key: str
    value_id: strawberry.ID | None = strawberry.field(
        default=None, description="A value from the slot's candidates."
    )
    new_value: str | None = strawberry.field(
        default=None,
        description="A new value, stored as yours (of the slot's kind and secrecy).",
    )
    name: str | None = strawberry.field(
        default=None, description="The new value's name. Left out: the slot's key."
    )


@kante.input
class AcceptDeviceCodeInput:
    """Input for accepting a pending app device code into one of your hubs."""

    device_code: strawberry.ID
    code: str = strawberry.field(
        description="The user-facing code the device displayed — proof that the approver actually saw the enrolment request"
    )
    hub: strawberry.ID
    device_name: str | None = strawberry.field(
        default=None,
        description="Name to give a newly created device (ignored if the device already exists).",
    )
    declined_requirements: list[str] = strawberry.field(default_factory=list)
    """Requirement keys the user has explicitly declined (optional requirements only)."""
    allow_ionscale: bool = strawberry.field(
        default=True,
        description="Hand the app a pre-authorized key for the organization's mesh, if it asked for one (`requestAuthKey`).",
    )
    setting_bindings: list[SettingBindingPickInput] = strawberry.field(
        default_factory=list,
        description="Picks for the app's setting slots. A slot left out is bound automatically; one picked with neither a value nor a new value stays unbound.",
    )
    allow_return_address: bool = strawberry.field(
        default=False,
        description="For a sign-in by redirect into a locked-down organization: allow its return address for the organization (admins only, see `returnAddress`). Elsewhere approving a new address allows it anyway.",
    )


def accept_device_code(
    info: Info, input: AcceptDeviceCodeInput
) -> types.ManagementClient:
    """
    Accept a pending app device code: bind the staged client to the caller's
    membership in the hub's organization, map its requirements onto the hub's
    service instances and mint its credentials.

    Requires the user code the device displayed (proof of possession) and
    membership in the hub's organization. A guest of some of its collaborations
    may approve an app into a hub that runs one of their live collaborations; its
    tokens carry no roles, only those collaborations. Their app gets a mesh key
    only when one of those live grants allows the mesh, and then reaches only the
    hubs such grants run on (``ionscale.acl``).
    """
    user = get_user(info)
    device_code = resolve_device_code_with_proof(
        fakts_models.DeviceCode,
        device_code_id=input.device_code,
        code=input.code,
        kind="app",
    )

    # A code that can never yield a token must not be "accepted": the grant side
    # rejects expired and denied codes, but `bind_client` still ran, and its
    # identity rotation *deletes* the existing client for the same
    # (release, membership, node, hub) tuple — so accepting a stale or already
    # declined code knocked out a working client.
    if device_code.is_expired():
        raise GraphQLError("This device code has expired.")
    if device_code.denied:
        raise GraphQLError("This device code was already denied.")
    hub = get_or_denied(fakts_models.Hub.objects, id=input.hub)

    organization = hub.organization
    # Accepting mints a client and an API token inside `organization`, so the
    # caller must belong to it -- otherwise any authenticated user could name
    # another tenant's hub and provision credentials there.
    membership = assert_member_or_guest(info, organization)
    # A hub hidden from the caller is one they cannot log apps into.
    assert_visible(hub, membership)
    allow_mesh = True
    if membership.is_scoped:
        # A guest logs apps in only where their collaborations live: anywhere
        # else the client would reach nothing it may use.
        if hub.pk not in granted_hub_ids(membership):
            raise GraphQLError(DENIED)
        allow_mesh = hub.pk in mesh_hub_ids(membership)

    allow_return = _check_return(device_code, membership, input.allow_return_address)

    # One transaction for approve + mesh key: `validate_device_code` makes the
    # code redeemable (the device is polling /o/token/), and redemption burns the
    # code. Committing the approval before the key was minted let the poll win
    # the race: the app got tokens without its mesh key and the key save then hit
    # a deleted row, failing this mutation after the app was already authorized.
    with transaction.atomic():
        setting_picks = _setting_picks(
            device_code, input.setting_bindings, as_model(user), organization
        )
        try:
            validate_device_code = logic.validate_device_code(
                device_code=device_code,
                user=as_model(user),
                organization=organization,
                hub=hub,
                device_name=input.device_name,
                declined_requirements=input.declined_requirements,
                setting_picks=setting_picks,
            )
        except setting_services.SettingUnbound as e:
            raise GraphQLError(str(e)) from e

        if input.allow_ionscale and device_code.request_auth_key and allow_mesh:
            _grant_mesh_key(device_code, user, organization)

        if device_code.is_redirect:
            if allow_return is not None:
                return_addresses.allow(organization, allow_return, as_model(user))
            device_codes.mint_redirect_code(validate_device_code)

    return validate_device_code.client


def _check_return(
    device_code: fakts_models.DeviceCode,
    membership: karakter_models.Membership,
    allow: bool,
) -> return_addresses.ReturnAddress | None:
    """Refuse a sign-in by redirect that may not return to its address in this
    organization; the address to allow for it on approval, if it is new there."""
    if not device_code.is_redirect:
        return None
    address = return_addresses.parse_return(device_code.redirect_uri)
    verdict = return_addresses.verdict(
        address,
        membership.organization,
        is_org_admin(membership),
        (device_code.staging_manifest or {}).get("identifier"),
    )
    V = return_addresses.Verdict
    if verdict is V.BLOCKED:
        raise GraphQLError(
            f"An admin of this organization blocked sign-ins returning to {address.value}."
        )
    if verdict is V.NEEDS_ADMIN:
        raise GraphQLError(
            f"{address.value} is new to this organization, and only an admin may allow it. "
            "Request it, and sign in again once an admin has."
        )
    if verdict is V.APPROVER_ALLOWS and membership.is_scoped:
        raise GraphQLError(
            f"{address.value} is new to this organization, and a guest cannot allow it."
        )
    if verdict is V.ADMIN_ALLOWS and not allow:
        raise GraphQLError(
            f"{address.value} is new to this organization: allow it for the organization to approve."
        )
    return None if verdict is V.ALLOWED else address


def _setting_picks(
    device_code: fakts_models.DeviceCode,
    picks: list[SettingBindingPickInput],
    user: karakter_models.User,
    organization: karakter_models.Organization,
) -> dict[str, int | str | None]:
    """The picks by slot key; a new value is stored as the user's own first."""
    slots = {slot.key: slot for slot in device_code.manifest_as_model.settings}
    chosen: dict[str, int | str | None] = {}
    for pick in picks:
        slot = slots.get(pick.key)
        if slot is None:
            raise GraphQLError(f"The app declares no setting '{pick.key}'.")
        if pick.new_value is not None:
            chosen[pick.key] = setting_services.create_value(
                organization=organization,
                owner=user,
                name=pick.name or slot.key,
                kind=slot.kind,
                secret=slot.secret,
                text=pick.new_value,
                created_by=user,
            ).pk
        else:
            chosen[pick.key] = pick.value_id
    return chosen


def _grant_mesh_key(
    device_code: fakts_models.DeviceCode,
    user: karakter_models.User,
    organization: karakter_models.Organization,
) -> None:
    """Mint the app's mesh key onto the code; the token response hands it out once.

    Best-effort: without a mesh, or with ionscale failing, the app is still
    authorized and falls back to the interactive mesh login.
    """
    client = fakts_models.Client.objects.select_related(
        "membership", "release__app", "node"
    ).get(pk=device_code.client_id)
    try:
        # A savepoint, so a failed enrollment cannot poison the caller's transaction.
        with transaction.atomic():
            key = logic.enroll_app_on_mesh(
                user=user,
                organization=organization,
                membership=client.membership,
                app=client.release.app,
                device=client.node,
            )
    except Exception:
        logger.warning(
            "Could not mint a mesh key for client %s", client.client_id, exc_info=True
        )
        return
    if key is not None:
        # `update`, not `save(update_fields=...)`: if the code was already redeemed
        # (and burned), the app is authorized without a key; don't fail the approval.
        if not fakts_models.DeviceCode.objects.filter(pk=device_code.pk).update(
            auth_key=key
        ):
            logger.warning(
                "Device code for client %s was redeemed before its mesh key was attached",
                client.client_id,
            )


@kante.input
class DeclineDeviceCodeInput:
    """Input for declining a pending device code."""

    device_code: strawberry.ID
    code: str | None = strawberry.field(
        default=None,
        description="The code the device displayed. Proves the caller was actually "
        "shown this enrolment; without it, a guessed id is enough to deny "
        "someone else's. Optional only until clients are updated to send it.",
    )


def decline_device_code(
    info: Info, input: DeclineDeviceCodeInput
) -> types.ManagementDeviceCode:
    """
    Decline a pending app device code.

    Marks the device code as denied; the polling device receives `access_denied`.
    """
    device_code = resolve_device_code_with_proof(
        fakts_models.DeviceCode,
        device_code_id=input.device_code,
        code=input.code,
        kind="app",
    )

    device_code.denied = True
    device_code.save()

    return device_code
