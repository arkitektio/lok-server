"""Settings: a required slot is required, and a service reads only what it declared, for its own users."""

import base64
import json
import time
import uuid
from typing import TYPE_CHECKING

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from joserfc import jwt
from joserfc.jwk import OKPKey, RSAKey

from fakts import models
from fakts.services import device_codes, service_jwt
from fakts.services import settings as setting_services
from tests import factories

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse as TestResponse

SLOT = {"key": "openai_api_key", "kind": "openai", "secret": True}


def _user_token(user_id: int, org_id: int, hub_uid: uuid.UUID, aud: list[str]) -> str:
    claims = {
        "sub": str(user_id),
        "org": str(org_id),
        "hub": str(hub_uid),
        "aud": aud,
        "iss": settings.OIDC_ISSUER,
        "exp": int(time.time()) + 60,
    }
    return jwt.encode({"alg": "RS256"}, claims, RSAKey.import_key(settings.PRIVATE_KEY))


def _ask(
    client: Client, key: OKPKey, instance: models.ServiceInstance, payload: dict
) -> "TestResponse":
    """POST as the instance would (``arkitekt_service.trust.sign``)."""
    path = reverse("fakts:servicesettings")
    body = json.dumps(payload).encode()
    now = int(time.time())
    claims = {
        "iss": instance.instance_id,
        "aud": "lok",
        "iat": now,
        "exp": now + 60,
        "jti": uuid.uuid4().hex,
        "htm": "POST",
        "htu": path,
        "bh": service_jwt.body_hash(body),
        "hub": str(instance.hub.uid),
    }
    header = {"alg": "Ed25519", "kid": key.thumbprint(), "typ": service_jwt.TYP}
    token = jwt.encode(header, claims, key, algorithms=["Ed25519"])
    return client.post(
        path,
        data=body,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"RekuestService {token}",
    )


@pytest.mark.django_db
def test_service_reads_only_declared_slots_for_tokens_naming_it(client: Client) -> None:
    hub = factories.make_hub()
    organization = hub.organization
    user = factories.make_membership(organization=organization).user
    key = OKPKey.generate_key("Ed25519")
    x = str(key.as_dict(private=False)["x"])
    instance = factories.make_service_instance(
        hub=hub,
        release=factories.make_service_release(settings=[SLOT]),
        public_key=base64.b64encode(
            base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))
        ).decode(),
    )
    default = setting_services.create_value(
        organization=organization,
        owner=None,
        name="Lab key",
        kind="openai",
        secret=True,
        text="sk-lab",
        created_by=organization.owner,
    )
    models.SettingBinding.objects.create(
        instance=instance, user=None, key="openai_api_key", value=default
    )

    # Every service of the user's app is in its aud; a token not naming this one reads nothing.
    other = _user_token(user.pk, organization.pk, hub.uid, ["lok", "mikro"])
    assert (
        _ask(
            client, key, instance, {"token": other, "keys": ["openai_api_key"]}
        ).status_code
        == 403
    )

    token = _user_token(
        user.pk, organization.pk, hub.uid, ["lok", instance.instance_id]
    )
    undeclared = _ask(client, key, instance, {"token": token, "keys": ["github_token"]})
    assert undeclared.status_code == 400

    answer = _ask(client, key, instance, {"token": token, "keys": ["openai_api_key"]})
    assert answer.status_code == 200
    assert answer.json()["values"] == {"openai_api_key": "sk-lab"}


@pytest.mark.django_db
def test_unbound_required_slot_refuses_approval() -> None:
    hub = factories.make_hub()
    organization = hub.organization
    manifest = {
        "identifier": "com.example.llm",
        "version": "1.0.0",
        "scopes": [],
        "requirements": [],
        "settings": [SLOT],
    }

    refused = factories.make_device_code(staging_manifest=manifest)
    with pytest.raises(setting_services.SettingUnbound):
        device_codes.validate_device_code(refused, hub.creator, organization, hub)
    refused.client.refresh_from_db()
    assert refused.client.membership_id is None

    value = setting_services.create_value(
        organization=organization,
        owner=hub.creator,
        name="Mine",
        kind="openai",
        secret=True,
        text="sk-mine",
        created_by=hub.creator,
    )
    approved = device_codes.validate_device_code(
        factories.make_device_code(staging_manifest=manifest),
        hub.creator,
        organization,
        hub,
    )
    assert setting_services.resolve_client(approved.client).values == {
        "openai_api_key": "sk-mine"
    }
    assert approved.client.setting_bindings.get().value == value
