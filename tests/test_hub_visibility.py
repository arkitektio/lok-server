"""Hiding a hub from some members (fakts.services.hub_visibility).

A hidden member neither sees the hub nor what runs on it, cannot log an app into it
or issue a mandate for it, and loses what they had there when it is hidden. The
owner and admins are never hidden; a guest can be.
"""

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from pydantic import SecretStr

from api.management.authz import DENIED
from api.management.schema import schema as management_schema
from authapp.models import OAuth2Token
from fakts import models
from fakts.services import mandates
from fakts.services.hub_visibility import (
    HubHidden,
    hidden_hub_ids,
    is_hidden_from,
    set_hidden_from,
)
from karakter import models as karakter_models
from karakter.roles import ADMIN
from lok_server.schema import schema as main_schema
from tests import factories
from tests.conftest import build_auth_context

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse as TestResponse

APP = {
    "identifier": "com.example.hidden",
    "version": "1.0.0",
    "scopes": [],
    "requirements": [],
}


def _world() -> SimpleNamespace:
    org = factories.make_organization()
    owner = factories.make_membership(user=org.owner, organization=org)
    hub = factories.make_hub(organization=org)
    other_hub = factories.make_hub(organization=org)
    member = factories.make_membership(organization=org)
    bystander = factories.make_membership(organization=org)
    admin = factories.make_membership(organization=org)
    admin.roles.add(
        karakter_models.Role.objects.get_or_create(organization=org, identifier=ADMIN)[
            0
        ]
    )
    admin.refresh_from_db()
    instance = factories.make_service_instance(hub=hub)
    models.InstanceAlias.objects.create(instance=instance, host="hidden.example.com")
    return SimpleNamespace(
        org=org,
        owner=owner,
        hub=hub,
        other_hub=other_hub,
        member=member,
        bystander=bystander,
        admin=admin,
        instance=instance,
    )


def _ctx(membership: karakter_models.Membership) -> object:
    client = factories.make_client(membership=membership)
    return build_auth_context(membership.user, membership.organization, client)


HUBS = "query { hubs { id } }"
HUB = "query ($id: ID!) { hub(id: $id) { id hiddenFrom { id } } }"
ALIASES = "query { instanceAliases { id } }"
INSTANCES = "query { serviceInstances { id } }"
SET = """mutation ($id: ID!, $m: [ID!]!) {
  setHubHiddenFrom(input: {id: $id, memberships: $m}) { id hiddenFrom { id } }
}"""


async def _run(ctx: object, query: str, **variables: object):  # noqa: ANN202
    return await management_schema.execute(
        query, context_value=ctx, variable_values=variables or None
    )


# --------------------------------------------------------------------------- #
# what a hidden member sees
# --------------------------------------------------------------------------- #


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_hidden_member_neither_lists_nor_reads_the_hub_or_its_contents() -> (
    None
):
    w = await sync_to_async(_world)()
    await sync_to_async(set_hidden_from)(w.hub, [w.member], by=w.org.owner)
    ctx = await sync_to_async(_ctx)(w.member)

    listed = await _run(ctx, HUBS)
    assert not listed.errors, listed.errors
    assert listed.data is not None
    assert {h["id"] for h in listed.data["hubs"]} == {str(w.other_hub.pk)}

    single = await _run(ctx, HUB, id=str(w.hub.pk))
    assert single.errors and single.errors[0].message == DENIED

    aliases = await _run(ctx, ALIASES)
    assert not aliases.errors, aliases.errors
    assert aliases.data is not None
    assert aliases.data["instanceAliases"] == []

    instances = await _run(ctx, INSTANCES)
    assert not instances.errors, instances.errors
    assert instances.data is not None
    assert instances.data["serviceInstances"] == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_others_still_see_it_and_only_admins_see_who_is_hidden() -> None:
    w = await sync_to_async(_world)()
    await sync_to_async(set_hidden_from)(w.hub, [w.member], by=w.org.owner)

    bystander = await _run(
        await sync_to_async(_ctx)(w.bystander), HUB, id=str(w.hub.pk)
    )
    assert not bystander.errors, bystander.errors
    assert bystander.data is not None
    assert bystander.data["hub"]["hiddenFrom"] == []

    admin = await _run(await sync_to_async(_ctx)(w.admin), HUB, id=str(w.hub.pk))
    assert not admin.errors, admin.errors
    assert admin.data is not None
    assert admin.data["hub"]["hiddenFrom"] == [{"id": str(w.member.pk)}]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_the_main_schema_hides_it_too() -> None:
    w = await sync_to_async(_world)()
    await sync_to_async(set_hidden_from)(w.hub, [w.member], by=w.org.owner)
    ctx = await sync_to_async(_ctx)(w.member)

    result = await main_schema.execute(
        "query ($id: ID!) { hub(id: $id) { id } }",
        context_value=ctx,
        variable_values={"id": str(w.hub.pk)},
    )
    assert result.errors

    listed = await main_schema.execute("query { hubs { id } }", context_value=ctx)
    if listed.errors is None:
        assert listed.data is not None
        assert str(w.hub.pk) not in {h["id"] for h in listed.data["hubs"]}


# --------------------------------------------------------------------------- #
# the mutation
# --------------------------------------------------------------------------- #


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_admins_hide_and_unhide_members_do_not() -> None:
    w = await sync_to_async(_world)()

    denied = await _run(
        await sync_to_async(_ctx)(w.bystander),
        SET,
        id=str(w.hub.pk),
        m=[str(w.member.pk)],
    )
    assert denied.errors and denied.errors[0].message == DENIED

    admin_ctx = await sync_to_async(_ctx)(w.admin)
    hidden = await _run(admin_ctx, SET, id=str(w.hub.pk), m=[str(w.member.pk)])
    assert not hidden.errors, hidden.errors
    assert hidden.data is not None
    assert hidden.data["setHubHiddenFrom"]["hiddenFrom"] == [{"id": str(w.member.pk)}]

    shown = await _run(admin_ctx, SET, id=str(w.hub.pk), m=[])
    assert not shown.errors, shown.errors
    assert shown.data is not None
    assert not await sync_to_async(is_hidden_from)(w.hub, w.member)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_membership_of_another_organization_is_refused() -> None:
    w = await sync_to_async(_world)()
    stranger = await sync_to_async(factories.make_membership)()
    result = await _run(
        await sync_to_async(_ctx)(w.admin), SET, id=str(w.hub.pk), m=[str(stranger.pk)]
    )
    assert result.errors and result.errors[0].message == DENIED


@pytest.mark.django_db
def test_the_owner_admins_and_the_hub_identity_cannot_be_hidden() -> None:
    w = _world()
    for exempt in (w.owner, w.admin):
        with pytest.raises(ValidationError):
            set_hidden_from(w.hub, [exempt], by=w.org.owner)

    identity = factories.make_oauth2_client(membership=w.member)
    w.hub.client = identity
    w.hub.save(update_fields=["client"])
    with pytest.raises(ValidationError):
        set_hidden_from(w.hub, [w.member], by=w.org.owner)
    assert not models.HubHiding.objects.exists()


@pytest.mark.django_db
def test_admins_are_exempt_while_admin_and_hidden_again_once_demoted() -> None:
    w = _world()
    set_hidden_from(w.hub, [w.member], by=w.org.owner)
    role = karakter_models.Role.objects.get(organization=w.org, identifier=ADMIN)

    w.member.roles.add(role)
    w.member.refresh_from_db()
    assert not is_hidden_from(w.hub, w.member)
    assert w.hub.pk not in set(
        hidden_hub_ids(w.member.user).values_list("hub_id", flat=True)
    )

    w.member.roles.remove(role)
    w.member.refresh_from_db()
    assert is_hidden_from(w.hub, w.member)


@pytest.mark.django_db
def test_a_guest_can_be_hidden() -> None:
    w = _world()
    guest = factories.make_membership(organization=w.org)
    collaboration = karakter_models.Collaboration.objects.create(
        organization=w.org, name="shared"
    )
    karakter_models.CollaborationGrant.objects.create(
        membership=guest, collaboration=collaboration, granted_by=w.org.owner
    )
    set_hidden_from(w.hub, [guest], by=w.org.owner)
    assert is_hidden_from(w.hub, guest)


# --------------------------------------------------------------------------- #
# hiding cuts access
# --------------------------------------------------------------------------- #


@pytest.mark.django_db
def test_hiding_revokes_mandates_and_logins_on_that_hub_only() -> None:
    w = _world()
    mandate, _ = factories.make_mandate_key(
        hub=w.hub, membership=w.member, pin={"identifier": APP["identifier"]}
    )
    there = factories.make_client(membership=w.member, hub=w.hub)
    elsewhere = factories.make_client(
        membership=w.member, hub=w.other_hub, release=there.release
    )
    token = OAuth2Token.objects.create(
        client_id=there.client_id,
        user=w.member,
        token_type="Bearer",
        access_token="at-hidden",
        refresh_token="rt-hidden",
        scope="openid",
        issued_at=0,
        expires_in=3600,
    )

    set_hidden_from(w.hub, [w.member], by=w.org.owner)

    mandate.refresh_from_db()
    assert mandate.revoked_at is not None
    assert not models.Client.objects.filter(pk=there.pk).exists()
    assert models.Client.objects.filter(pk=elsewhere.pk).exists()
    token.refresh_from_db()
    assert token.revoked


@pytest.mark.django_db
def test_nothing_new_is_issued_for_a_hidden_member() -> None:
    w = _world()
    set_hidden_from(w.hub, [w.member], by=w.org.owner)

    with pytest.raises(mandates.MandateError):
        factories.make_mandate_key(
            hub=w.hub, membership=w.member, pin={"identifier": APP["identifier"]}
        )

    from fakts.base_models import Manifest
    from fakts.services.clients import bind_client

    staged = factories.make_device_code().client
    with pytest.raises(HubHidden):
        bind_client(staged, Manifest.model_validate(APP), w.member, hub=w.hub)


@pytest.mark.django_db
def test_a_login_that_raced_the_hiding_gets_no_token(client: Client) -> None:
    w = _world()
    _, key = factories.make_mandate_key(
        hub=w.hub, membership=w.member, pin={"identifier": APP["identifier"]}
    )
    # The row alone, as if a grant had committed between the hiding and its revocations.
    models.HubHiding.objects.create(hub=w.hub, membership=w.member)

    resp = client.post(
        reverse("token"),
        data={
            "grant_type": "urn:fakts:grant-type:mandate-key",
            "key": key,
            "manifest": json.dumps(APP),
        },
        secure=True,
    )
    assert resp.status_code == 400, resp.content
    assert "access_token" not in resp.json()


@pytest.mark.django_db
def test_ensuremandates_skips_a_hidden_member() -> None:
    from io import StringIO

    from django.test import override_settings

    from lok_server.configuration import MandateKeySettings

    w = _world()
    set_hidden_from(w.hub, [w.member], by=w.org.owner)
    spec = MandateKeySettings(
        name="hidden-key",
        key=SecretStr("h" * 40),
        user=w.member.user.username,
        organization=w.org.slug,
        hub=w.hub.identifier,
    )
    err = StringIO()
    with override_settings(MANDATE_KEYS=[spec]):
        call_command("ensuremandates", stdout=StringIO(), stderr=err)
    assert "hidden" in err.getvalue()
    assert not models.Mandate.objects.filter(config_name="hidden-key").exists()


# --------------------------------------------------------------------------- #
# the token gate, and admins promoted and demoted
# --------------------------------------------------------------------------- #


def _app_login(
    client: Client, membership: karakter_models.Membership, hub: models.Hub
) -> dict:
    from tests.test_app_mesh_key import _grant

    return _grant(client, membership, hub, request_auth_key=False, allow_ionscale=False)


def _refresh(client: Client, token: dict) -> "TestResponse":
    return client.post(
        reverse("token"),
        data={
            "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
            "client_id": token["client_id"],
        },
        secure=True,
    )


@pytest.mark.django_db
def test_a_surviving_login_of_a_demoted_admin_cannot_refresh(client: Client) -> None:
    w = _world()
    token = _app_login(client, w.member, w.hub)
    # The row alone, as a hidden admin who was demoted has it: their logins were never cut.
    models.HubHiding.objects.create(hub=w.hub, membership=w.member)

    resp = _refresh(client, token)
    assert resp.status_code == 400, resp.content
    assert resp.json()["error"] == "invalid_grant"


@pytest.mark.django_db
def test_a_surviving_mandate_client_gets_no_token(client: Client) -> None:
    w = _world()
    _, key = factories.make_mandate_key(
        hub=w.hub, membership=w.member, pin={"identifier": APP["identifier"]}
    )
    login = {
        "grant_type": "urn:fakts:grant-type:mandate-key",
        "key": key,
        "manifest": json.dumps(APP),
    }
    assert client.post(reverse("token"), data=login, secure=True).status_code == 200
    models.HubHiding.objects.create(hub=w.hub, membership=w.member)

    resp = client.post(reverse("token"), data=login, secure=True)
    assert resp.status_code == 400, resp.content


@pytest.mark.django_db
def test_a_hidden_member_made_admin_does_not_block_later_changes() -> None:
    w = _world()
    set_hidden_from(w.hub, [w.member], by=w.org.owner)
    role = karakter_models.Role.objects.get(organization=w.org, identifier=ADMIN)
    w.member.roles.add(role)
    w.member.refresh_from_db()

    # The UI sends every current id back with each change.
    set_hidden_from(w.hub, [w.member, w.bystander], by=w.org.owner)
    assert is_hidden_from(w.hub, w.bystander)
    assert models.HubHiding.objects.filter(hub=w.hub, membership=w.member).exists()


@pytest.mark.django_db
def test_hiding_one_hub_keeps_the_login_and_enrollment_on_another(
    client: Client,
) -> None:
    w = _world()
    _app_login(client, w.member, w.hub)
    other = _app_login(client, w.member, w.other_hub)

    set_hidden_from(w.hub, [w.member], by=w.org.owner)

    assert not models.Client.objects.filter(membership=w.member, hub=w.hub).exists()
    assert models.Client.objects.filter(membership=w.member, hub=w.other_hub).exists()
    assert _refresh(client, other).status_code == 200
