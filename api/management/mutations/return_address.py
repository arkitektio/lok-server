"""An organization's return addresses: where sign-ins by redirect may return to
(``fakts.return_addresses``), and its locked-down mode."""

import strawberry
from graphql import GraphQLError
from kante.types import Info

from api.management import types
from api.management.authz import (
    as_model,
    assert_member_or_guest,
    assert_owner_or_admin,
    get_or_denied,
    get_user,
)
from api.management.device_code_authz import resolve_device_code_with_proof
from fakts import enums, return_addresses
from fakts import models as fakts_models
from karakter import models as karakter_models


@strawberry.input(description="Ask an admin to allow where a sign-in by redirect returns to.")
class RequestReturnAddressInput:
    device_code: strawberry.ID
    code: str = strawberry.field(description="The code of the sign-in, as the approval page shows it.")
    organization: strawberry.ID
    note: str | None = strawberry.field(default=None, description="Why, for the admin.")


def request_return_address(
    info: Info, input: RequestReturnAddressInput
) -> types.ManagementReturnAddress:
    """Request the return address of a pending sign-in by redirect for an
    organization. Allowing it is up to an admin, for the organization; the person
    signing in approves (a fresh sign-in) themselves afterwards."""
    device_code = resolve_device_code_with_proof(
        fakts_models.DeviceCode,
        device_code_id=input.device_code,
        code=input.code,
        kind="app",
    )
    if not device_code.is_redirect:
        raise GraphQLError("This sign-in does not return anywhere.")
    organization = get_or_denied(karakter_models.Organization.objects, pk=input.organization)
    membership = assert_member_or_guest(info, organization)
    try:
        address = return_addresses.parse_return(device_code.redirect_uri)
        return return_addresses.request(
            membership.organization, address, as_model(get_user(info)), input.note or ""
        )
    except return_addresses.InvalidReturn as e:
        raise GraphQLError(str(e)) from e


@strawberry.input(description="Allow (or block) an app scheme or website origin for an organization's sign-ins.")
class AddReturnAddressInput:
    organization: strawberry.ID
    address: str = strawberry.field(
        description="An app's scheme (`myapp` or `myapp://`) or a website (`https://lab.example.org`)."
    )
    blocked: bool = False


def _address_of(text: str) -> return_addresses.ReturnAddress:
    text = text.strip()
    if ":" not in text:
        text = f"{text}://"
    try:
        return return_addresses.parse_return(text)
    except return_addresses.InvalidReturn as e:
        raise GraphQLError(str(e)) from e


def add_return_address(
    info: Info, input: AddReturnAddressInput
) -> types.ManagementReturnAddress:
    """Allow or block an address for the organization (owner or admin only)."""
    organization = get_or_denied(karakter_models.Organization.objects, pk=input.organization)
    assert_owner_or_admin(info, organization)
    address = _address_of(input.address)
    try:
        entry = return_addresses._entry(organization, address)
    except return_addresses.InvalidReturn as e:
        raise GraphQLError(str(e)) from e
    status = (
        enums.ReturnAddressStatus.BLOCKED if input.blocked else enums.ReturnAddressStatus.ALLOWED
    )
    return return_addresses.decide(entry, status, as_model(get_user(info)))


@strawberry.input(description="Allow, block or reopen one of an organization's return addresses.")
class DecideReturnAddressInput:
    id: strawberry.ID
    status: types.ReturnAddressState


def _entry_as_admin(info: Info, id: strawberry.ID) -> fakts_models.ReturnAddressEntry:
    entry = get_or_denied(
        fakts_models.ReturnAddressEntry.objects.select_related("organization"), pk=id
    )
    assert_owner_or_admin(info, entry.organization)
    return entry


def decide_return_address(
    info: Info, input: DecideReturnAddressInput
) -> types.ManagementReturnAddress:
    """Decide a return address, e.g. allow a member's request (owner or admin only).
    Allowing a request lets the member approve their sign-in again; it signs no one in."""
    entry = _entry_as_admin(info, input.id)
    return return_addresses.decide(
        entry, enums.ReturnAddressStatus(input.status.value), as_model(get_user(info))
    )


@strawberry.input
class DeleteReturnAddressInput:
    id: strawberry.ID


def delete_return_address(info: Info, input: DeleteReturnAddressInput) -> strawberry.ID:
    """Forget a return address (owner or admin only). Already allowed sign-ins keep working."""
    entry = _entry_as_admin(info, input.id)
    entry.delete()
    return input.id


@strawberry.input(description="Turn an organization's locked-down mode on or off.")
class SetOrganizationLockedDownInput:
    organization: strawberry.ID
    locked_down: bool


def set_organization_locked_down(
    info: Info, input: SetOrganizationLockedDownInput
) -> types.ManagementOrganization:
    """In locked-down mode only an admin may allow a new address sign-ins return
    to; members request one instead (owner or admin only)."""
    organization = get_or_denied(karakter_models.Organization.objects, pk=input.organization)
    assert_owner_or_admin(info, organization)
    organization.locked_down = input.locked_down
    organization.save(update_fields=["locked_down"])
    return organization
