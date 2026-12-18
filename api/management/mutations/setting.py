"""Settings through kontrol: stored values (yours, or the organization's) and what slots bind to them."""

import kante
import strawberry
from django.contrib.auth.models import Group
from graphql import GraphQLError
from kante import Info

from api.management import types
from api.management.authz import (
    DENIED,
    as_model,
    assert_member_or_guest,
    get_or_denied,
    get_user,
    is_owner_or_admin,
)
from fakts import models as fakts_models
from fakts.services import settings as services
from karakter import models


@kante.input
class CreateSettingValueInput:
    organization: strawberry.ID
    name: str
    value: str
    kind: str | None = strawberry.field(
        default=None, description="Slots of this kind bind to the value automatically."
    )
    secret: bool = strawberry.field(
        default=True, description="Never shown again; only its last characters are."
    )
    for_organization: bool = strawberry.field(
        default=False,
        description="The organization's value (owners and admins), not your own.",
    )


@kante.input
class UpdateSettingValueInput:
    id: strawberry.ID
    name: str | None = None
    kind: str | None = None
    value: str | None = strawberry.field(
        default=None, description="A new value: the old one is replaced (rotated)."
    )


@kante.input
class DeleteSettingValueInput:
    id: strawberry.ID


@kante.input
class SetSettingValueAccessInput:
    """Who of the organization may use one of its values. A list left out stays as it is."""

    id: strawberry.ID
    allowed_users: list[strawberry.ID] | None = None
    allowed_groups: list[strawberry.ID] | None = None
    allowed_roles: list[strawberry.ID] | None = None
    denied_users: list[strawberry.ID] | None = None
    denied_groups: list[strawberry.ID] | None = None


@kante.input
class SetSettingBindingInput:
    """Bind a slot of an app client, or of a service instance for a user (or, as an admin, every user)."""

    key: str
    value: strawberry.ID
    client: strawberry.ID | None = None
    service_instance: strawberry.ID | None = None
    user: strawberry.ID | None = strawberry.field(
        default=None,
        description="For a service instance: whose binding. Left out: yours, or with forAllUsers the default.",
    )
    for_all_users: bool = strawberry.field(
        default=False,
        description="For a service instance: the default for every user (owners and admins; organization values only).",
    )


@kante.input
class ClearSettingBindingInput:
    id: strawberry.ID


def _may_manage(info: Info, value: fakts_models.SettingValue) -> None:
    user = get_user(info)
    if value.owner_id is not None:
        if value.owner_id != user.id:
            raise GraphQLError(DENIED)
    elif not is_owner_or_admin(user, value.organization):
        raise GraphQLError(DENIED)


def create_setting_value(
    info: Info, input: CreateSettingValueInput
) -> types.ManagementSettingValue:
    """Store a value setting slots can be bound to."""
    organization = get_or_denied(models.Organization.objects, id=input.organization)
    assert_member_or_guest(info, organization)
    user = get_user(info)
    if input.for_organization and not is_owner_or_admin(user, organization):
        raise GraphQLError(DENIED)
    return services.create_value(  # type: ignore[return-value]
        organization=organization,
        owner=None if input.for_organization else as_model(user),
        name=input.name,
        kind=input.kind,
        secret=input.secret,
        text=input.value,
        created_by=as_model(user),
    )


def update_setting_value(
    info: Info, input: UpdateSettingValueInput
) -> types.ManagementSettingValue:
    """Rename, re-tag or rotate a value (its owner; owners and admins for the organization's)."""
    value = get_or_denied(
        fakts_models.SettingValue.objects.select_related("organization"), id=input.id
    )
    _may_manage(info, value)
    if input.name is not None or input.kind is not None:
        value.name = input.name if input.name is not None else value.name
        value.kind = input.kind if input.kind is not None else value.kind
        value.save(update_fields=["name", "kind"])
    if input.value is not None:
        services.rotate_value(value, input.value)
    return value  # type: ignore[return-value]


def delete_setting_value(info: Info, input: DeleteSettingValueInput) -> strawberry.ID:
    """Delete a value and every binding to it."""
    value = get_or_denied(
        fakts_models.SettingValue.objects.select_related("organization"), id=input.id
    )
    _may_manage(info, value)
    value.delete()
    return input.id


def set_setting_value_access(
    info: Info, input: SetSettingValueAccessInput
) -> types.ManagementSettingValue:
    """Set who may use an organization value (owners and admins). No allow list: every member."""
    value = get_or_denied(
        fakts_models.SettingValue.objects.select_related("organization"), id=input.id
    )
    if value.owner_id is not None:
        raise GraphQLError("Only you use your own value: it has no access lists.")
    _may_manage(info, value)
    members = models.User.objects.filter(memberships__organization=value.organization)
    lists = {
        "allowed_users": (input.allowed_users, members),
        "denied_users": (input.denied_users, members),
        "allowed_groups": (input.allowed_groups, Group.objects.all()),
        "denied_groups": (input.denied_groups, Group.objects.all()),
        "allowed_roles": (
            input.allowed_roles,
            models.Role.objects.filter(organization=value.organization),
        ),
    }
    for name, (ids, candidates) in lists.items():
        if ids is None:
            continue
        rows = list(candidates.filter(pk__in=ids).distinct())
        if len(rows) != len(set(ids)):
            raise GraphQLError(DENIED)
        getattr(value, name).set(rows)
    return value  # type: ignore[return-value]


def _check_value(value: fakts_models.SettingValue, user: models.User) -> None:
    if not services.admits(value, user):
        raise GraphQLError("This value may not be used for that user.")


def set_setting_binding(
    info: Info, input: SetSettingBindingInput
) -> types.ManagementSettingBinding:
    """Bind a declared slot to a value the slot's user may use."""
    caller = get_user(info)
    value = get_or_denied(
        fakts_models.SettingValue.objects.select_related("organization"), id=input.value
    )
    if (input.client is None) == (input.service_instance is None):
        raise GraphQLError("Name a client or a service instance.")

    if input.client is not None:
        client = get_or_denied(
            fakts_models.Client.objects.select_related(
                "membership__user", "organization"
            ),
            id=input.client,
        )
        if client.membership_id is None or (
            client.membership.user_id != caller.id
            and not is_owner_or_admin(caller, client.organization)
        ):
            raise GraphQLError(DENIED)
        declared = {
            s.key for s in services.slots_of((client.manifest or {}).get("settings"))
        }
        if input.key not in declared:
            raise GraphQLError(f"The app declares no setting '{input.key}'.")
        _check_value(value, client.membership.user)
        binding, _ = fakts_models.SettingBinding.objects.update_or_create(
            client=client, key=input.key, defaults={"value": value}
        )
        return binding  # type: ignore[return-value]

    instance = get_or_denied(
        fakts_models.ServiceInstance.objects.select_related("organization", "release"),
        id=input.service_instance,
    )
    assert_member_or_guest(info, instance.organization)
    declared = {s.key for s in services.slots_of(instance.release.settings)}
    if input.key not in declared:
        raise GraphQLError(f"The service declares no setting '{input.key}'.")
    if input.for_all_users:
        if not is_owner_or_admin(caller, instance.organization):
            raise GraphQLError(DENIED)
        if (
            value.owner_id is not None
            or value.organization_id != instance.organization_id
        ):
            raise GraphQLError("A default for every user is an organization value.")
        target = None
    else:
        target = as_model(caller)
        if input.user is not None and str(input.user) != str(caller.id):
            if not is_owner_or_admin(caller, instance.organization):
                raise GraphQLError(DENIED)
            target = get_or_denied(
                models.User.objects.filter(
                    memberships__organization=instance.organization
                ).distinct(),
                id=input.user,
            )
        _check_value(value, target)
    binding, _ = fakts_models.SettingBinding.objects.update_or_create(
        instance=instance, user=target, key=input.key, defaults={"value": value}
    )
    return binding  # type: ignore[return-value]


def clear_setting_binding(info: Info, input: ClearSettingBindingInput) -> strawberry.ID:
    """Unbind a slot: yours, or (owners and admins) any of the organization's."""
    binding = get_or_denied(
        fakts_models.SettingBinding.objects.select_related(
            "client__membership", "client__organization", "instance__organization"
        ),
        id=input.id,
    )
    caller = get_user(info)
    if binding.client_id is not None:
        own = binding.client.membership is not None and (
            binding.client.membership.user_id == caller.id
        )
        organization = binding.client.organization
    else:
        own = binding.user_id == caller.id
        organization = binding.instance.organization
    if not own and not is_owner_or_admin(caller, organization):
        raise GraphQLError(DENIED)
    binding.delete()
    return input.id
