import logging

import strawberry
from kante.types import Info

from api.management import types
from api.management.authz import (
    DENIED,
    as_model,
    assert_owner_or_admin,
    get_or_denied,
    get_user,
)
from fakts import models as fakts_models

logger = logging.getLogger(__name__)


@strawberry.input
class UpdateHubInput:
    id: strawberry.ID
    name: str | None = None
    description: str | None = None


def update_hub(info: Info, input: UpdateHubInput) -> types.ManagementHub:
    hub = get_or_denied(fakts_models.Hub.objects, pk=input.id)

    assert_owner_or_admin(info, hub.organization)

    # Previously this saved the hub without ever applying the input, so the
    # mutation reported success and changed nothing.
    if input.name is not None:
        hub.name = input.name
    if input.description is not None:
        hub.description = input.description

    hub.save()
    return hub


@strawberry.input
class DeleteHubInput:
    id: strawberry.ID


def delete_hub(info: Info, input: DeleteHubInput) -> strawberry.ID:
    hub = get_or_denied(fakts_models.Hub.objects, pk=input.id)
    # Same bar as adding (accepting) a hub: the owner or an admin.
    assert_owner_or_admin(info, hub.organization)
    hub.delete()
    return input.id


@strawberry.input
class ProbeHubInput:
    id: strawberry.ID


def probe_hub(info: Info, input: ProbeHubInput) -> types.ManagementHub:
    """Probe the hub's public aliases now (their signed challenge), instead of waiting for the next sweep."""
    from fakts.services.alias_probe import probe_hub as run_probe

    hub = get_or_denied(fakts_models.Hub.objects, pk=input.id)
    assert_owner_or_admin(info, hub.organization)
    run_probe(hub)
    return hub


@strawberry.input(
    description="Hide a hub from some members of its organization: exactly the memberships given (an empty list shows it to everyone again)."
)
class SetHubHiddenFromInput:
    id: strawberry.ID
    memberships: list[strawberry.ID] = strawberry.field(
        description="The memberships the hub is hidden from from now on. Not the owner's, an admin's, or the membership the hub was registered with."
    )


def set_hub_hidden_from(
    info: Info, input: SetHubHiddenFromInput
) -> types.ManagementHub:
    """Hide the hub from exactly these members. A newly hidden member loses what they had on
    it at once: their mandates there are revoked, their app logins into it end."""
    from django.core.exceptions import ValidationError
    from graphql import GraphQLError

    from fakts.services.hub_visibility import set_hidden_from
    from karakter import models as karakter_models

    hub = get_or_denied(
        fakts_models.Hub.objects.select_related("organization", "client"), pk=input.id
    )
    assert_owner_or_admin(info, hub.organization)

    try:
        wanted = list(
            karakter_models.Membership.objects.filter(
                pk__in=input.memberships, organization=hub.organization
            ).select_related("user")
        )
    except (ValueError, ValidationError) as exc:
        raise GraphQLError(DENIED) from exc
    if len(wanted) != len(set(input.memberships)):
        raise GraphQLError(DENIED)

    try:
        set_hidden_from(hub, wanted, by=as_model(get_user(info)))
    except ValidationError as exc:
        raise GraphQLError("; ".join(exc.messages)) from exc
    return hub  # type: ignore[return-value]
