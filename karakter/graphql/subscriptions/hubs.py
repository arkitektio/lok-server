"""Hub health reports of the active organization, live."""

from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Annotated

import strawberry
from channels.db import database_sync_to_async
from kante.types import Info

from karakter.authz import get_organization
from karakter.channels import hub_health_channel, hub_health_group

if TYPE_CHECKING:
    from fakts.types import Hub

__all__ = ["hub_health"]


async def hub_health(
    self: object, info: Info, hub: strawberry.ID | None = None
) -> AsyncGenerator[Annotated["Hub", strawberry.lazy("fakts.types")], None]:
    """The hub, each time one of the organization's hubs reports its health (only `hub`, when given).

    A hub that goes silent sends nothing: its `offlineAt` says when it stops
    counting as online, so a client sets a timer for that instead of polling.
    """
    from fakts import models as fakts_models
    from fakts.services.hub_visibility import hidden_hub_ids

    organization = await database_sync_to_async(get_organization)(info)
    user = info.context.request.user

    def reported(hub_id: int) -> fakts_models.Hub | None:
        # A hub hidden from the caller reports nothing to them.
        return (
            fakts_models.Hub.objects.filter(id=hub_id, organization=organization)
            .exclude(pk__in=hidden_hub_ids(user))
            .first()
        )

    async for signal in hub_health_channel.listen(
        info.context, [hub_health_group(organization.pk)]
    ):
        if hub is not None and str(signal.hub_id) != str(hub):
            continue
        row = await database_sync_to_async(reported)(signal.hub_id)
        if row is not None:
            yield row
