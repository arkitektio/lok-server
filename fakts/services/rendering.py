"""Rendering of fakts envelopes + requirement/instance resolution.

These functions turn clients/hubs into the payloads handed back to apps
(alongside the OAuth2 token response — see ``authapp.fakts_grants``), resolve
which service instance satisfies a requirement, and (re)compose a client's
service-instance mappings from its manifest.
"""

from django.conf import settings
from django.db import transaction
from django.http import HttpRequest

from fakts import base_models, errors, models
from fakts.base_models import (
    Alias,
    FaktsEnvelope,
    HubClaimAnswer,
    HubClientClaim,
    HubClientRequestClaim,
    HubInstanceClaim,
    InstanceClaim,
    SelfClaim,
)
from fakts.services import alias_priority, versions
from fakts.services.tokens import hash_requirements
from karakter.models import Membership


def _identity(membership: Membership, hub: models.Hub | None) -> dict:
    """``self``'s identity fields: the same values as the access token's
    ``sub`` / ``org`` claims, plus the (stable) hub pk."""
    return {
        "sub": str(membership.user_id) if membership else None,
        "organization": str(membership.organization_id) if membership else None,
        "hub": str(hub.pk) if hub is not None else None,
    }


def render_server_fakts(
    hub: models.Hub, context: base_models.ServerLinkingContext
) -> HubClaimAnswer:
    identity = _identity(hub.client.membership if hub.client_id else None, hub)
    identity["organization"] = str(hub.organization_id)
    self_claim = SelfClaim(
        deployment_name=context.deployment_name,
        alias=Alias(
            id="self",
            host=context.request.host,
            port=context.request.port,
            ssl=context.request.is_secure,
            path="lok",
            challenge="ht",
        ),
        jwks_url=context.request.jwks_url,
        **identity,
    )

    instance_claims: dict[str, HubInstanceClaim] = {}
    client_claims: dict[str, HubClientClaim] = {}

    # By the name the hub gave each of its services: the hub named them, so it knows them by it.
    for instance in hub.instances.select_related("release__service"):
        instance_claims[instance.instance_id] = HubInstanceClaim(
            identifier=instance.instance_id,
            private_key=instance.private_key,
            id=instance.instance_id,
            service=instance.release.service.identifier,
        )

    for client in hub.clients.all():
        client_claims[client.client_id] = HubClientClaim(
            client_id=client.client_id,
        )

    request_claims: dict[str, HubClientRequestClaim] = {}
    for mandate in hub.mandates.filter(
        origin="hub", revoked_at__isnull=True
    ).prefetch_related("clients"):
        request_claims[mandate.hub_request] = HubClientRequestClaim(
            mandate=str(mandate.pk),
            key_sha256=mandate.key_hash,
            client_ids=[client.client_id for client in mandate.clients.all()],
        )

    claim = HubClaimAnswer(
        self=self_claim,
        instances=instance_claims,
        clients=client_claims,
        client_requests=request_claims,
    )

    return claim


def render_envelope_from_context(
    client: models.Client, context: base_models.LinkingContext
) -> dict:
    """Render the fakts envelope (self + instances + statuses) for a client.

    Auth material is *not* part of the envelope — it travels in the standard
    OAuth2 token-response fields the envelope is appended to.
    """
    self_claim = SelfClaim(
        deployment_name=context.deployment_name,
        alias=Alias(
            id="self",
            host=context.request.host,
            port=context.request.port,
            ssl=context.request.is_secure,
            path="lok",
            challenge="ht",
        ),
        jwks_url=context.request.jwks_url,
        **_identity(
            client.membership if client.membership_id else None,
            client.hub if client.hub_id else None,
        ),
    )

    instances_map: dict[str, InstanceClaim] = {}
    # The hub owner's rules for this client (its own, its app's, its user's, its roles'),
    # loaded once for every instance it is handed.
    rules = alias_priority.rules_for(client)

    for mapping in client.mappings.all():
        instance: models.ServiceInstance = mapping.instance

        value = instance.render(context, rules=rules)
        value.version = versions.known(instance.release.version)
        value.satisfies = versions.satisfies(
            instance.release.version, mapping.wants_version
        )
        instances_map[mapping.key] = value

    envelope = FaktsEnvelope(
        self=self_claim,
        instances=instances_map,
        statuses=client.statuses,
    )

    return envelope.model_dump()


def render_envelope(request: HttpRequest, client: models.Client) -> dict:
    """Render the fakts envelope from an incoming HTTP request (the token
    endpoint's). The envelope stays host-aware: its `self` alias is this
    request's host, so every refresh re-renders it for where the client is
    actually connecting from."""
    context = create_linking_context(request, client)
    return render_envelope_from_context(client, context)


def render_hub_envelope(request: HttpRequest, hub: models.Hub) -> dict:
    """Render a hub's config envelope for the token response (the hub-client
    counterpart of :func:`render_envelope`): `self` (incl. `jwks_url`),
    `instances` (with private keys) and `clients` (by OAuth2 client_id). Hub
    servers refresh hourly and pick up new instances/clients with each
    re-render. Mesh keys are not part of it: like an app's, a hub's key rides
    the initial device-code response only (``FaktsDeviceCodeGrant.append_mesh_key``)."""
    context = create_serverlinking_context(request, hub)
    return render_server_fakts(hub, context).model_dump()


def find_instance_for_requirement_and_hub(
    requirement: base_models.Requirement, user: models.AbstractUser, hub: models.Hub
) -> models.ServiceInstance | None:
    instance = (
        models.ServiceInstance.objects.filter(
            release__service__identifier=requirement.service,
            hub=hub,
        )
        .filter(
            models.Q(allowed_users__isnull=True)
            | models.Q(allowed_users=user)
            & (models.Q(denied_users__isnull=True) | ~models.Q(denied_users=user))
            & (
                models.Q(allowed_groups__isnull=True)
                | models.Q(allowed_groups__in=user.groups.all())
            )
            & (
                models.Q(denied_groups__isnull=True)
                | ~models.Q(denied_groups__in=user.groups.all())
            )
        )
        .first()
    )

    return instance


@transaction.atomic
def auto_compose(
    client: models.Client,
    manifest: base_models.Manifest,
    user: models.AbstractUser,
    organization: models.Organization,
    device: models.Device | None = None,
    declined_requirements: list[str] | None = None,
    setting_picks: dict[str, int | str | None] | None = None,
) -> models.Client:
    """Map the requirements onto the hub's instances and bind the setting slots.

    Refuses a required requirement or slot that stays unfilled, and an instance whose
    required slots do not resolve for ``user``: no approving an app into a dead end.
    """
    from fakts.services import settings as setting_services

    setting_services.bind_client_settings(
        client, manifest, user, organization, setting_picks
    )

    requirements = manifest.requirements

    if not requirements:
        return client

    declined = set(declined_requirements or [])
    statuses: dict[str, str] = {}

    for old_mapping in client.mappings.all():
        old_mapping.delete()

    for req in requirements:
        if req.optional and req.key in declined:
            statuses[req.key] = "denied"
            continue

        try:
            instance = find_instance_for_requirement_and_hub(req, user, hub=client.hub)

            if instance is None:
                raise errors.InstanceNotFound(
                    f"No instance for {req.service} in this hub."
                )

            setting_services.bind_instance_settings(instance, user, organization)

            models.ServiceInstanceMapping.objects.update_or_create(
                client=client,
                instance=instance,
                key=req.key,
                defaults={"wants_version": req.version},
            )
            statuses[req.key] = "granted"

        except setting_services.SettingUnbound:
            if not req.optional:
                raise
            statuses[req.key] = "unavailable"
        except Exception as e:
            if req.optional:
                statuses[req.key] = "unavailable"
            else:
                raise Exception(
                    f"Unable to find instance for requirement {req.service}"
                ) from e

    client.requirements_hash = hash_requirements(requirements)
    client.statuses = statuses
    client.save()

    return client


def _jwks_url(request: HttpRequest) -> str:
    """The JWKS endpoint, anchored to the configured issuer like openid-configuration's."""
    from authapp.views import issuer_absolute_uri

    return issuer_absolute_uri(request, "jwks")


def create_linking_context(
    request: HttpRequest, client: models.Client
) -> base_models.LinkingContext:
    host_string = request.get_host().split(":")
    if len(host_string) == 2:
        host = host_string[0]
        port = host_string[1]
    else:
        host = host_string[0]
        port = None

    base_url = request.build_absolute_uri("/") + settings.MY_SCRIPT_NAME

    return base_models.LinkingContext(
        request=base_models.LinkingRequest(
            host=host,
            port=port,
            base_url=base_url,
            is_secure=request.is_secure(),
            jwks_url=_jwks_url(request),
        ),
        secure=request.is_secure(),
        manifest=base_models.Manifest(
            identifier=client.release.app.identifier,
            version=client.release.version,
            scopes=client.release.scopes,
        ),
        client=base_models.LinkingClient(
            client_id=client.client_id,
            name=client.name,
        ),
    )


def create_serverlinking_context(
    request: HttpRequest,
    hub: models.Hub,
    claim: base_models.ServerClaimRequest | None = None,
) -> base_models.ServerLinkingContext:
    host_string = request.get_host().split(":")
    if len(host_string) == 2:
        host = host_string[0]
        port = host_string[1]
    else:
        host = host_string[0]
        port = None

    base_url = request.build_absolute_uri("/") + settings.MY_SCRIPT_NAME

    return base_models.ServerLinkingContext(
        request=base_models.LinkingRequest(
            host=host,
            port=port,
            base_url=base_url,
            is_secure=request.is_secure(),
            jwks_url=_jwks_url(request),
        ),
    )


def create_fake_linking_context(
    client: models.Client, host: str, port: str | None, secure: bool = False
) -> base_models.LinkingContext:
    return base_models.LinkingContext(
        request=base_models.LinkingRequest(
            host=host,
            port=port,
            is_secure=secure,
        ),
        secure=secure,
        manifest=base_models.Manifest(
            identifier=client.release.app.identifier,
            version=client.release.version,
            scopes=client.release.scopes,
        ),
        client=base_models.LinkingClient(
            client_id=client.client_id,
            name=client.name,
        ),
    )
