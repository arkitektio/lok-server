"""Hiding a hub from some members of its organization.

An admin hides a hub from chosen members (``models.HubHiding``, one row per
membership). Hiding blocks access, not only listings: a hidden member does not see
the hub nor what runs on it, cannot log an app into it or issue a mandate for it,
and loses what they had there when the row is made (their mandates on the hub are
revoked, their clients there deleted, their sessions ended).

It never applies to the organization's owner or admins, also while a row exists:
making a hidden member an admin shows them the hub, and demoting them hides it again.

Everything that resolves a hub for a person asks here:

- ``hidden_hub_ids(user)``: a subquery for ``.exclude(<path>hub_id__in=…)`` on lists,
- ``is_hidden_from(hub, membership)`` / ``assert_visible`` for one hub.

Known limit: hub services verify tokens themselves. A token lok minted for another
hub of the organization is not bound to this one by lok; services that care check
the token's ``hub`` claim.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import QuerySet

from fakts import models

if TYPE_CHECKING:
    from karakter.models import Membership, User

logger = logging.getLogger(__name__)

DENIED = "Not found, or you are not authorized to access it."


class HubHidden(Exception):
    """The hub is hidden from this membership: treat it as if it did not exist."""


def hidden_hub_ids(user: object) -> QuerySet:
    """The ids of the hubs hidden from ``user`` (a subquery, any organization).

    Use as ``queryset.exclude(<path>hub_id__in=hidden_hub_ids(user))``. A subquery and
    not a negated multi-join ``Q``: Django does not keep conditions on one row when it
    negates a lookup across a multi-valued relation. Hidings of an admin or of the
    organization's owner do not count.
    """
    if user is None or not getattr(user, "is_authenticated", True):
        return models.HubHiding.objects.none().values("hub_id")
    return (
        models.HubHiding.objects.filter(
            membership__user=user, membership__is_admin=False
        )
        .exclude(hub__organization__owner=user)
        .values("hub_id")
    )


def is_hidden_from(hub: models.Hub | int | None, membership: Membership | None) -> bool:
    """Whether ``hub`` is hidden from ``membership`` (False for no hub or no membership)."""
    if hub is None or membership is None:
        return False
    hub_id = hub if isinstance(hub, int) else hub.pk
    return (
        models.HubHiding.objects.filter(
            hub_id=hub_id, membership_id=membership.pk, membership__is_admin=False
        )
        .exclude(hub__organization__owner_id=membership.user_id)
        .exists()
    )


def assert_visible(hub: models.Hub | None, membership: Membership | None) -> None:
    """Raise the uniform not-found error when ``hub`` is hidden from ``membership``."""
    if is_hidden_from(hub, membership):
        from graphql import GraphQLError

        raise GraphQLError(DENIED)


def ensure_not_hidden(
    hub: models.Hub | int | None, membership: Membership | None
) -> None:
    """Service-layer guard: raise :class:`HubHidden` when ``hub`` is hidden from ``membership``."""
    if is_hidden_from(hub, membership):
        raise HubHidden("This hub is not available to this member.")


def _exempt(hub: models.Hub, membership: Membership) -> str | None:
    """Why ``membership`` cannot be hidden from ``hub``, or None."""
    if membership.organization_id != hub.organization_id:
        return "is not a member of the hub's organization"
    if membership.user_id == hub.organization.owner_id:
        return "owns the organization"
    if membership.is_admin:
        return "is an admin of the organization"
    if hub.client_id and hub.client and hub.client.membership_id == membership.pk:
        return "registered the hub (its identity acts as them)"
    return None


def cut_access(hub: models.Hub, membership: Membership) -> int:
    """End what ``membership`` has on ``hub``: revoke its mandates there, delete its clients.

    Returns the number of clients deleted. The hub's own identity client is never touched.
    """
    from fakts.services import mandates as mandate_services

    deleted = 0
    for mandate in models.Mandate.objects.filter(
        membership=membership, hub=hub, revoked_at__isnull=True, parent__isnull=True
    ).order_by("pk"):
        deleted += mandate_services.revoke_mandate(mandate)
    clients = models.Client.objects.filter(membership=membership, hub=hub).exclude(
        hub_identity__isnull=False
    )
    deleted += mandate_services.delete_clients(clients)
    return deleted


@transaction.atomic
def set_hidden_from(
    hub: models.Hub, memberships: Iterable[Membership], by: User | None
) -> models.Hub:
    """Make ``memberships`` exactly the members ``hub`` is hidden from.

    Newly hidden members lose their access at once (:func:`cut_access`). Unhiding only
    deletes the row: what was revoked stays revoked, and the member approves again.
    """
    wanted = {m.pk: m for m in memberships}
    current = set(
        models.HubHiding.objects.filter(hub=hub).values_list("membership_id", flat=True)
    )
    # Only the newly hidden are checked: a hidden member made admin since keeps their
    # row (it applies again if they are demoted), and must not block every later save.
    refused = [
        f"{m.user.username} {why}"
        for pk, m in wanted.items()
        if pk not in current and (why := _exempt(hub, m)) is not None
    ]
    if refused:
        raise ValidationError("Cannot hide the hub from: " + "; ".join(refused) + ".")

    models.HubHiding.objects.filter(hub=hub).exclude(
        membership_id__in=wanted.keys()
    ).delete()
    added = [m for pk, m in wanted.items() if pk not in current]
    for membership in added:
        models.HubHiding.objects.create(hub=hub, membership=membership, hidden_by=by)
        deleted = cut_access(hub, membership)
        logger.info(
            "Hub %s hidden from membership %s by %s; %s client(s) deleted",
            hub.pk,
            membership.pk,
            getattr(by, "pk", None),
            deleted,
        )
    return hub
