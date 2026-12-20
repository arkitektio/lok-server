"""Sign-in by redirect: ``/o/app-redirect/`` with PKCE, approved on the same
page as a device code, returning to the app with an authorization code; and the
organization's return addresses (``fakts.return_addresses``) with locked-down mode."""

import base64
import hashlib
import json
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.urls import reverse
from graphql import GraphQLError

from api.management.mutations.device_code import (
    AcceptDeviceCodeInput,
    DeclineDeviceCodeInput,
    accept_device_code,
    decline_device_code,
)
from api.management.mutations.return_address import (
    AddReturnAddressInput,
    DecideReturnAddressInput,
    RequestReturnAddressInput,
    add_return_address,
    decide_return_address,
    request_return_address,
)
from api.management.types import ManagementDeviceCode, ReturnAddressState
from fakts import enums, models, return_addresses
from fakts.return_addresses import InvalidReturn, ReturnKind, Verdict
from karakter.models import Membership
from tests import factories

VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


def _info(user: Any) -> SimpleNamespace:
    return SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace(user=user)))


def _start(
    client: Client,
    redirect_uri: str = "myapp://signed-in",
    kind: str = "mobile",
    identifier: str = "com.example.myapp",
) -> "Any":
    return client.post(
        reverse("app_redirect"),
        data=json.dumps(
            {
                "manifest": {
                    "identifier": identifier,
                    "version": "1.0.0",
                    "scopes": [],
                    "requirements": [],
                },
                "redirect_uri": redirect_uri,
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
                "state": "xyz",
                "requested_client_kind": kind,
            }
        ),
        content_type="application/json",
    )


def _code_of(body: dict[str, Any]) -> models.DeviceCode:
    return models.DeviceCode.objects.get(code=body["authorization_url"].rstrip("/").split("/")[-1])


def _accept(device_code: models.DeviceCode, membership: Membership, hub: models.Hub, **kw: Any):
    return accept_device_code(
        _info(membership.user),
        AcceptDeviceCodeInput(
            device_code=str(device_code.pk), code=device_code.code, hub=str(hub.pk), **kw
        ),
    )


def _return_to(device_code: models.DeviceCode, user: Any) -> str | None:
    device_code.refresh_from_db()
    return ManagementDeviceCode.return_to.base_resolver.wrapped_func(device_code, _info(user))


def _exchange(client: Client, query: dict[str, list[str]], verifier: str = VERIFIER, redirect_uri="myapp://signed-in"):
    return client.post(
        reverse("token"),
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "client_id": query["client_id"][0],
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
        secure=True,
    )


@pytest.fixture
def org():
    owner = factories.make_user()
    organization = factories.make_organization(owner=owner)
    admin = factories.make_membership(user=owner, organization=organization)
    member = factories.make_membership(organization=organization)
    hub = factories.make_hub(organization=organization)
    return SimpleNamespace(organization=organization, admin=admin, member=member, hub=hub)


# --- addresses ---------------------------------------------------------------


@pytest.mark.parametrize(
    "uri,kind,value",
    [
        ("myapp://cb", ReturnKind.SCHEME, "myapp"),
        ("https://Lab.Example.org/cb?x=1", ReturnKind.ORIGIN, "https://lab.example.org"),
        ("https://lab.example.org:8443/cb", ReturnKind.ORIGIN, "https://lab.example.org:8443"),
        ("http://127.0.0.1:53111/cb", ReturnKind.LOOPBACK, "http://127.0.0.1"),
    ],
)
def test_parse_return(uri, kind, value):
    address = return_addresses.parse_return(uri)
    assert (address.kind, address.value) == (kind, value)


@pytest.mark.parametrize(
    "uri",
    ["", "http://lab.example.org/cb", "https://lab.example.org/cb#x", "javascript://x", "https://u:p@lab.example.org/"],
)
def test_parse_return_refuses(uri):
    with pytest.raises(InvalidReturn):
        return_addresses.parse_return(uri)


@pytest.mark.django_db
def test_start_checks_kind(client: Client):
    assert _start(client, "https://lab.example.org/cb", kind="mobile").status_code == 400
    assert _start(client, "myapp://cb", kind="website").status_code == 400
    assert _start(client, "https://lab.example.org/cb", kind="website").status_code == 200


@pytest.mark.django_db
def test_well_known_advertises_redirect(client: Client):
    body = client.get("/lok/.well-known/fakts").json()
    assert body["app_redirect_endpoint"].endswith("/o/app-redirect/")


# --- the sign-in -------------------------------------------------------------


@pytest.mark.django_db
def test_approve_returns_with_a_code_and_exchanges_with_pkce(client: Client, org):
    resp = _start(client)
    assert resp.status_code == 200, resp.content
    device_code = _code_of(resp.json())

    _accept(device_code, org.member, org.hub)
    url = _return_to(device_code, org.member.user)
    assert url and url.startswith("myapp://signed-in?")
    query = parse_qs(urlsplit(url).query)
    assert query["state"] == ["xyz"]
    assert "iss" in query

    # Approving a new address allowed it for the organization.
    assert models.ReturnAddressEntry.objects.get(
        organization=org.organization, value="myapp"
    ).status == enums.ReturnAddressStatus.ALLOWED.value

    assert _exchange(client, query, verifier="w" * 64).status_code == 400
    token = _exchange(client, query)
    assert token.status_code == 200, token.content
    assert token.json()["access_token"]
    assert not models.DeviceCode.objects.filter(pk=device_code.pk).exists()
    # Codes are single-use.
    assert _exchange(client, query).status_code == 400

    # The refresh chain outlives the staged sign-in it came from.
    refreshed = client.post(
        reverse("token"),
        data={
            "grant_type": "refresh_token",
            "refresh_token": token.json()["refresh_token"],
            "client_id": query["client_id"][0],
        },
        secure=True,
    )
    assert refreshed.status_code == 200, refreshed.content
    assert "instances" in refreshed.json()


@pytest.mark.django_db
def test_return_to_is_only_for_the_approver(client: Client, org):
    device_code = _code_of(_start(client).json())
    assert _return_to(device_code, org.member.user) is None  # not decided yet
    _accept(device_code, org.member, org.hub)
    assert _return_to(device_code, org.admin.user) is None
    assert _return_to(device_code, org.member.user)


@pytest.mark.django_db
def test_decline_returns_access_denied(client: Client, org):
    device_code = _code_of(_start(client).json())
    decline_device_code(
        _info(org.member.user),
        DeclineDeviceCodeInput(device_code=str(device_code.pk), code=device_code.code),
    )
    query = parse_qs(urlsplit(_return_to(device_code, org.member.user)).query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == ["xyz"]


@pytest.mark.django_db
def test_device_grant_cannot_poll_a_redirect_sign_in(client: Client, org):
    resp = _start(client)
    device_code = _code_of(resp.json())
    _accept(device_code, org.member, org.hub)
    poll = client.post(
        reverse("token"),
        data={
            "grant_type": DEVICE_CODE_GRANT,
            "device_code": device_code.secret,
            "client_id": resp.json()["client_id"],
        },
        secure=True,
    )
    assert poll.status_code == 400


# --- verdicts and locked-down mode ---------------------------------------------


@pytest.mark.django_db
def test_deployment_schemes_and_loopback_always_pass(org, settings):
    settings.FAKTS_RETURN_SCHEMES = ["pokket"]
    org.organization.locked_down = True
    org.organization.save()
    for uri in ("pokket://x", "http://127.0.0.1:4000/cb"):
        address = return_addresses.parse_return(uri)
        assert return_addresses.verdict(address, org.organization, False) is Verdict.ALLOWED


@pytest.mark.django_db
def test_locked_down_member_requests_and_admin_allows(client: Client, org):
    org.organization.locked_down = True
    org.organization.save()
    device_code = _code_of(_start(client).json())

    with pytest.raises(GraphQLError, match="only an admin"):
        _accept(device_code, org.member, org.hub)

    entry = request_return_address(
        _info(org.member.user),
        RequestReturnAddressInput(
            device_code=str(device_code.pk), code=device_code.code, organization=str(org.organization.pk)
        ),
    )
    assert entry.status == enums.ReturnAddressStatus.PENDING.value
    assert entry.requested_by == org.member.user

    with pytest.raises(GraphQLError):
        decide_return_address(
            _info(org.member.user),
            DecideReturnAddressInput(id=str(entry.pk), status=ReturnAddressState.ALLOWED),
        )
    decide_return_address(
        _info(org.admin.user),
        DecideReturnAddressInput(id=str(entry.pk), status=ReturnAddressState.ALLOWED),
    )
    # The admin allowed the address, not the sign-in: the member approves it themselves.
    device_code.refresh_from_db()
    assert not device_code.issued_code
    _accept(device_code, org.member, org.hub)
    assert _return_to(device_code, org.member.user)


@pytest.mark.django_db
def test_locked_down_admin_allows_explicitly(client: Client, org):
    org.organization.locked_down = True
    org.organization.save()
    device_code = _code_of(_start(client).json())
    with pytest.raises(GraphQLError, match="allow it"):
        _accept(device_code, org.admin, org.hub)
    _accept(device_code, org.admin, org.hub, allow_return_address=True)
    assert _return_to(device_code, org.admin.user)


@pytest.mark.django_db
def test_blocked_address_refuses(client: Client, org):
    add_return_address(
        _info(org.admin.user),
        AddReturnAddressInput(organization=str(org.organization.pk), address="myapp", blocked=True),
    )
    device_code = _code_of(_start(client).json())
    with pytest.raises(GraphQLError, match="blocked"):
        _accept(device_code, org.member, org.hub)


@pytest.mark.django_db
def test_only_admins_add_addresses(org):
    with pytest.raises(GraphQLError):
        add_return_address(
            _info(org.member.user),
            AddReturnAddressInput(organization=str(org.organization.pk), address="https://lab.example.org"),
        )


@pytest.mark.django_db
def test_allowed_origin_gets_cors(client: Client, org):
    origin = "https://lab.example.org"
    preflight = dict(HTTP_ORIGIN=origin, HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST")
    assert "access-control-allow-origin" not in client.options(reverse("token"), **preflight).headers
    add_return_address(
        _info(org.admin.user),
        AddReturnAddressInput(organization=str(org.organization.pk), address=origin),
    )
    assert client.options(reverse("token"), **preflight).headers["access-control-allow-origin"] == origin
