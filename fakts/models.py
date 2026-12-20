import datetime
import secrets as _secrets
import uuid

# Create your models here.
from typing import TYPE_CHECKING, Any

from authlib.oauth2.rfc6749 import ClientMixin
from authlib.oauth2.rfc6749.errors import InvalidClientError
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractUser, Group  # noqa: F401  (AbstractUser re-exported as fakts.models.AbstractUser)
from django.db import models
from django.db.models import Q  # noqa: F401  (re-exported as fakts.models.Q)
from django.utils import timezone
from django_choices_field import TextChoicesField

from fakts import base_models, enums, errors, fields
from karakter.models import MediaStore, Membership, Organization, User

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager


def generate_client_id() -> str:
    """Generate a unique OAuth2 client id."""
    return str(uuid.uuid4())


def generate_client_secret() -> str:
    """Generate a confidential client secret (relying parties only — fakts
    clients are public and carry none)."""
    return _secrets.token_urlsafe(32)


def generate_device_secret() -> str:
    """Generate a staged authorization's full-entropy polling secret."""
    return _secrets.token_urlsafe(32)


class KommunityPartner(models.Model):
    name = models.CharField(max_length=1000)
    description = models.TextField(
        default="No description available", null=True, blank=True
    )
    short_description = models.CharField(max_length=280, null=True, blank=True)
    logo_url = models.CharField(max_length=1000, null=True, blank=True)
    image_url = models.CharField(max_length=1000, null=True, blank=True)
    website_url = models.CharField(max_length=1000, null=True, blank=True)
    identifier = fields.IdentifierField(unique=True)
    auth_url = models.CharField(max_length=1000, null=True, blank=True)
    license_agreement = models.TextField(
        null=True,
        blank=True,
        help_text="Optional license agreement text shown before connecting this partner.",
    )
    pre_authorize_hook = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="Optional hook called after creating a partner hub. The response must explicitly approve the hub.",
    )
    pre_authorize_token = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="Optional bearer token sent to the pre-authorize hook.",
    )
    oauth_client = models.ForeignKey(
        "Client", on_delete=models.CASCADE, null=True, related_name="kommunity_partners"
    )
    partner_kind = models.CharField(
        max_length=50,
        choices=[(e.value, e.name) for e in enums.PartnerKind],
        help_text="The kind of partner",
    )
    kommunity_kind = models.CharField(
        max_length=50,
        choices=[(e.value, e.name) for e in enums.KommunityKind],
        help_text="The kind of kommunity",
    )
    auto_configure = models.BooleanField(default=False)
    preconfigured_hub = models.JSONField(
        help_text="A preconfigured hub that gets created in an organization when this partner is applied to it.",
        null=True,
        blank=True,
    )
    filter_config = models.JSONField(
        help_text="Filter conditions to determine which users/organizations this partner applies to. Example: {'email_domain_equals': ['example.com', 'test.org'], 'email_domain_ends_with': ['edu']}",
        null=True,
        blank=True,
        default=dict,
    )

    def __str__(self) -> str:
        return f"{self.identifier}"

    @property
    def preconfigured_hub_as_model(self) -> base_models.HubManifest | None:
        if not self.preconfigured_hub:
            return None
        return base_models.HubManifest(**self.preconfigured_hub)

    def applies_to_user(self, user: User) -> bool:
        """
        Check if this partner's filter conditions apply to the given user.

        If no filter_config is set, the partner applies to everyone.
        If filter_config is set, all conditions must be satisfied.

        Supported filter conditions:
        - email_domain_equals: list of domains that the user's email must match exactly
        - email_domain_ends_with: list of domain suffixes that the user's email domain must end with
        - username_equals: list of usernames that must match exactly
        - username_contains: list of substrings that must be in the username
        """
        if not self.filter_config:
            return True

        user_email = getattr(user, "email", None) or ""
        user_email_domain = (
            user_email.split("@")[-1].lower() if "@" in user_email else ""
        )
        username = getattr(user, "username", "") or ""

        # Check email_domain_equals
        if "email_domain_equals" in self.filter_config:
            domains = self.filter_config["email_domain_equals"]
            if isinstance(domains, list) and domains:
                if user_email_domain.lower() not in [d.lower() for d in domains]:
                    return False

        # Check email_domain_ends_with
        if "email_domain_ends_with" in self.filter_config:
            suffixes = self.filter_config["email_domain_ends_with"]
            if isinstance(suffixes, list) and suffixes:
                if not any(user_email_domain.endswith(s.lower()) for s in suffixes):
                    return False

        # Check username_equals
        if "username_equals" in self.filter_config:
            usernames = self.filter_config["username_equals"]
            if isinstance(usernames, list) and usernames:
                if username not in usernames:
                    return False

        # Check username_contains
        if "username_contains" in self.filter_config:
            substrings = self.filter_config["username_contains"]
            if isinstance(substrings, list) and substrings:
                if not any(s in username for s in substrings):
                    return False

        return True


class Layer(models.Model):
    name = models.CharField(max_length=1000)
    identifier = fields.IdentifierField(unique=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="layers",
    )
    logo = models.ForeignKey(MediaStore, on_delete=models.CASCADE, null=True)
    description = models.TextField(
        default="No description available", null=True, blank=True
    )
    dns_probe = models.TextField(default="No probe available", null=True, blank=True)
    get_probe = models.TextField(default="No probe available", null=True, blank=True)
    kind = models.CharField(
        max_length=50,
        help_text="The kind of layer",
    )

    def __str__(self) -> str:
        return f"{self.identifier}"


class IonscaleLayer(Layer):
    tailnet_name = models.CharField(max_length=1000, unique=True)
    # Desired per-mesh DNS state. lok is the source of truth: these are pushed to
    # ionscale via `set-dns` (see ionscale.manager.apply_dns_config). HTTPS certs
    # require MagicDNS (the cert domain *is* the MagicDNS name), enforced at the
    # mutation layer. Default on for new meshes.
    magic_dns_enabled = models.BooleanField(default=True)
    https_enabled = models.BooleanField(default=True)

    def __str__(self) -> str:
        return f"Ionscale Layer: {self.identifier} ({self.tailnet_name})"


class IonscaleAuthKey(models.Model):
    hub = models.ForeignKey(
        "Hub",
        on_delete=models.CASCADE,
        related_name="ionscale_auth_keys",
        null=True,
        blank=True,
    )
    layer = models.ForeignKey(
        IonscaleLayer, on_delete=models.CASCADE, related_name="auth_keys"
    )
    key = models.CharField(max_length=1000)
    created_at = models.DateTimeField(auto_now_add=True)
    creator = models.ForeignKey(
        get_user_model(),
        on_delete=models.CASCADE,
        related_name="created_ionscale_auth_keys",
    )
    ephemeral = models.BooleanField(default=False)
    tags = models.JSONField(default=list)

    def __str__(self) -> str:
        return f"Auth Key for {self.layer.tailnet_name} ({self.created_at})"


class Service(models.Model):
    name = models.CharField(max_length=1000)
    identifier = fields.IdentifierField()
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="services",
        help_text="The organization this service registration belongs to.",
    )
    logo = models.ForeignKey(MediaStore, on_delete=models.CASCADE, null=True)
    description = models.TextField(
        default="No description available", null=True, blank=True
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "identifier"],
                name="Only one service identifier per organization",
            )
        ]

    def __str__(self) -> str:
        return f"{self.identifier}"

    def validate_instance(self, instance: dict[str, Any]) -> list[str]:
        errors = []
        warnings = []

        if not instance.get("key"):
            errors.append("Instance does not contain a key")

        return errors + warnings


class ServiceRelease(models.Model):
    service = models.ForeignKey(
        Service, on_delete=models.CASCADE, related_name="releases"
    )
    version = fields.VersionField()
    settings = models.JSONField(
        default=list,
        db_default=models.Value([], output_field=models.JSONField()),
        help_text="The setting slots (fakts.base_models.Setting) the release's manifest declares.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["service", "version"],
                name="Only one per service and version",
            )
        ]

    def __str__(self) -> str:
        return f"{self.service}:{self.version}"


class ServiceInstance(models.Model):
    """One service running in a hub, named by its name there (``instance_id``: ``mikro``).

    The hub names its services itself: the name is unique within the hub, and with the hub's own
    uuid (``Hub.uid``) it is what a token composed for the service says (``aud: [mikro]``,
    ``hub: <uid>``) and what a guest's collaborations are listed under. Authorized again, by
    another admin or with another release, it is the same instance, updated in place.
    """

    if TYPE_CHECKING:
        # What Django adds, said for the type checker (it does not run django-stubs' plugin).
        @property
        def organization_id(self) -> int:
            """The organization's primary key."""
            ...

        @property
        def setting_bindings(self) -> "RelatedManager[SettingBinding]":
            """The values bound to this instance's setting slots."""
            ...

    hub = models.ForeignKey("Hub", on_delete=models.CASCADE, related_name="instances")
    service = models.ForeignKey(
        Service,
        on_delete=models.CASCADE,
        related_name="instances",
        help_text="The service this is an instance of: its release's, held here so that a hub runs one instance of a service per instance_id",
    )
    release = models.ForeignKey(
        ServiceRelease, on_delete=models.CASCADE, related_name="instances"
    )
    logo = models.ForeignKey(MediaStore, on_delete=models.CASCADE, null=True)
    instance_id = models.CharField(
        max_length=1000,
        help_text="The service's name in its hub (`mikro`): unique there, and what tokens for it name as their audience.",
    )
    private_key = models.TextField(
        help_text="The private key of the instance, used for signing claims.",
        null=True,
        blank=True,
    )
    steward = models.ForeignKey(
        get_user_model(),
        on_delete=models.CASCADE,
        related_name="stewarded_instances",
        help_text="The user who is responsible for this instance. If null the admin is stewared by admin user.",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="service_instances",
        help_text="The organization that owns this instance. If null the instance is global.",
    )
    device = models.ForeignKey(
        "Device",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="service_instances",
    )
    template = models.TextField()
    denied_users = models.ManyToManyField(
        get_user_model(), related_name="denied_instances"
    )
    denied_groups = models.ManyToManyField(Group, related_name="denied_instances")
    allowed_users = models.ManyToManyField(
        get_user_model(), related_name="allowed_instances"
    )
    allowed_groups = models.ManyToManyField(Group, related_name="allowed_instances")
    allowed_organizations = models.ManyToManyField(
        Organization, related_name="allowed_instances"
    )
    public_key = models.TextField(
        null=True,
        blank=True,
        help_text="The public key of the instance, if applicable.",
    )
    token = models.CharField(
        max_length=1000, help_text="The token of the instance, used for authentication."
    )

    def __str__(self) -> str:
        return f"{self.release}:{self.instance_id}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save the instance, with its release's service: a new release of the same service is the same instance."""
        self.service = self.release.service
        if (
            kwargs.get("update_fields") is not None
            and "release" in kwargs["update_fields"]
        ):
            kwargs["update_fields"] = {*kwargs["update_fields"], "service"}
        super().save(*args, **kwargs)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["hub", "instance_id"],
                name="one_service_of_a_name_per_hub",
            ),
            models.UniqueConstraint(
                fields=["token", "hub"],
                name="Only one token per hub",
            ),
        ]

    def render(
        self,
        context: base_models.LinkingContext,
        rules: "dict[int, list[AliasRule]] | None" = None,
    ) -> base_models.InstanceClaim:
        """Render the aliases the client is handed, in the hub owner's order
        (``fakts.services.alias_priority``): ``rules`` are those that name the client, by alias id."""
        from fakts.services.alias_priority import effective_priority

        ranked: list[tuple[int, int, base_models.Alias]] = []
        for alias in self.aliases.all():
            priority = effective_priority(alias, (rules or {}).get(alias.id, ()))
            if priority is None:
                continue
            try:
                url = alias.to_url(context)
                # An unresolvable mesh alias (hub node not on the mesh) is left out.
                if url is not None:
                    ranked.append(
                        (
                            priority,
                            alias.id,
                            url.model_copy(update={"priority": priority}),
                        )
                    )
            except AssertionError as e:
                raise errors.InstanceAliasNotFound(
                    f"Error rendering alias {alias}: {str(e)}"
                ) from e
        urls = [url for _, _, url in sorted(ranked, key=lambda entry: entry[:2])]

        challenge_key = (
            {"kind": "ed25519", "key": self.public_key} if self.public_key else None
        )
        certificate = self.hub.tls_certificate if self.hub_id else None

        return base_models.InstanceClaim(
            service=self.release.service.identifier,
            identifier=self.instance_id,
            aliases=urls,
            challenge_key=challenge_key,
            tls=base_models.TlsClaim(certificates=[certificate])
            if certificate
            else None,
        )


class InstancePermission(models.Model):
    kind = models.CharField(
        max_length=10,
        choices=[(e.value, e.name) for e in enums.InstancePermissionKind],
        help_text="Allow or deny access",
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="instance_permissions"
    )
    user = models.ForeignKey(
        get_user_model(),
        on_delete=models.CASCADE,
        related_name="instance_permissions",
        null=True,
        blank=True,
    )
    instance = models.ForeignKey(
        ServiceInstance, on_delete=models.CASCADE, related_name="permissions"
    )


class InstanceAlias(models.Model):
    """An alias for a service instance. This is used to provide a more user-friendly name for the instance."""

    layer = models.ForeignKey(
        Layer, on_delete=models.CASCADE, related_name="aliases", null=True, blank=True
    )
    instance = models.ForeignKey(
        ServiceInstance, on_delete=models.CASCADE, related_name="aliases"
    )
    name = models.CharField(
        max_length=1000, null=True, blank=True, help_text="The name of the alias"
    )
    host = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="The host of the alias (e.g. 'example.com'). Not set for a mesh alias, which resolves to its hub node on the organization's mesh.",
    )
    port = models.IntegerField(
        null=True,
        blank=True,
        help_text="The port of the alias",
    )
    kind = TextChoicesField(
        choices_enum=enums.AliasKindChoices,
        default=enums.AliasKindChoices.ABSOLUTE.value,
        help_text="The kind of alias. If absolute, the alias is an absolute URL. If mesh, it resolves to its hub node on the organization's mesh. If docker, it is only reachable from inside the hub's own docker environment.",
    )
    ssl = models.BooleanField(
        default=True,
        help_text="If the alias is available over SSL or not. If not set, the alias is assumed to be available over SSL.",
    )
    public = models.BooleanField(
        default=False,
        help_text="If the alias is publicly reachable. If true, the coordination server can also check the alias's health directly (in addition to client-side reports), which allows checking its health from the kontrol interface.",
    )
    challenge = models.TextField(
        default="ht",
        help_text=""""A challenge URL to verify the alias on the client. If it returns a 200 OK, the alias is valid. It can additionally return a JSON object with a `challenge
        key that contains the challenge to be solved by the client.""",
    )
    path = models.CharField(
        max_length=1000, null=True, blank=True, help_text="The path of the alias,"
    )
    scope = models.CharField(
        max_length=20,
        default="local",
        help_text="The scope of the alias. 'local' means that the alias is only available within the local network. 'network' means that the alias is available within the organization's network.",
    )
    priority = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Where the hub's owner ranks this alias, lower first. Unset: its reach's default (internal 10, loopback 20, lan 30, mesh 40, public 50; one more for the other of plain and https).",
    )
    enabled = models.BooleanField(
        default=True, help_text="Whether clients are handed this alias at all."
    )
    probe_status = TextChoicesField(
        choices_enum=enums.AliasProbeStatusChoices,
        null=True,
        blank=True,
        help_text="The outcome of lok's last probe of this alias's signed challenge (public aliases only). Null if never probed.",
    )
    probed_at = models.DateTimeField(
        null=True, blank=True, help_text="When lok last probed this alias."
    )
    probe_http_status = models.IntegerField(
        null=True,
        blank=True,
        help_text="The HTTP status the last probe got, if it got one.",
    )
    probe_latency_ms = models.IntegerField(
        null=True,
        blank=True,
        help_text="How long the last probe's request took, in milliseconds.",
    )
    last_verified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When a probe last got a valid signature from the instance (up, and proven to be it).",
    )

    class Meta:
        """Meta class for InstanceAlias model."""

        constraints = [
            models.UniqueConstraint(
                fields=["instance", "host", "port", "ssl", "path", "kind"],
                name="Only one alias per instance host port ssl path kind",
            ),
            # lok probes public aliases from the internet: only over https.
            models.CheckConstraint(
                condition=~models.Q(public=True, ssl=False),
                name="public_alias_requires_ssl",
            ),
        ]

    @property
    def reach(self) -> str:
        """Where the address works, from what is stored (``fakts.services.alias_reach``)."""
        from fakts.services.alias_reach import reach_of

        return reach_of(self.kind, self.scope, self.host)

    def to_url(self, linking: base_models.LinkingContext) -> base_models.Alias | None:
        """Convert the alias to a URL based on the linking context. ``None`` for a
        mesh alias whose hub node cannot currently be resolved."""
        if self.kind == enums.AliasKindChoices.MESH.value:
            # Mesh alias: the host is the hub node's MagicDNS name on the org's mesh,
            # so only clients on the mesh pass its challenge.
            from fakts.services.mesh import resolve_hub_mesh_host

            host = (
                resolve_hub_mesh_host(self.instance.hub)
                if self.instance.hub_id
                else None
            )
            if host is None:
                return None
            return base_models.Alias(
                id=str(self.id),
                ssl=self.ssl,
                host=host,
                port=self.port,
                path=self.path,
                challenge=self.challenge,
                public=self.public,
                kind=enums.AliasKindChoices.MESH.value,
                reach=self.reach,
            )
        if self.kind == enums.AliasKindChoices.DOCKER.value:
            # Docker alias: a name on the hub's own docker network. Every client
            # gets it; only one running in that network passes its challenge.
            return base_models.Alias(
                id=str(self.id),
                ssl=self.ssl,
                host=self.host,
                port=self.port,
                path=self.path,
                challenge=self.challenge,
                public=False,
                kind=enums.AliasKindChoices.DOCKER.value,
                reach=self.reach,
            )
        else:
            return base_models.Alias(
                id=str(self.id),
                ssl=self.ssl,
                host=self.host,
                port=self.port,
                path=self.path,
                challenge=self.challenge,
                public=self.public,
                kind=enums.AliasKindChoices.ABSOLUTE.value,
                reach=self.reach,
            )

    def __str__(self) -> str:
        """String representation of the InstanceAlias model."""
        return f"{self.instance}@{self.layer}:{self.name}"


class MandateQuerySet(models.QuerySet):
    def live(self) -> "MandateQuerySet":
        """Mandates that still work: not revoked, not expired, the grantor still active.

        One row is enough: revoking pushes down to every child at once, and a child
        never outlives its parent (see ``fakts.services.mandates``)."""
        now = timezone.now()
        return self.filter(
            revoked_at__isnull=True, membership__user__is_active=True
        ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))


class Mandate(models.Model):
    """A standing authority to act as the grantor, inside one hub, up to a pinned manifest.

    Every headless login goes through one. Who may use it is the *claimant*:

    - ``key``: whoever holds the mandate key exchanges it at the token endpoint
      (``urn:fakts:grant-type:mandate-key``) for an access token of a client acting as
      the grantor. Only the key's SHA-256 is stored. There is no refresh chain: the
      client runs the grant again when its access token expires, and every grant
      re-checks the mandate.
    - ``agent``: the app named by ``agent_identifier`` (a deployer) may issue keyed
      child mandates under it, one per instance it runs. kabinet's release approvals
      are agent mandates.

    Who issued it is the *origin*, and a mandate dies with its issuer: the grantor
    membership, the issuing client (``issuing_client``), the parent agent mandate
    (``parent``), the hub that asked for it, or the deployment config entry
    (``config_name``) that names it. Deletions cascade; revocations are pushed down
    to every child by ``fakts.services.mandates.revoke_mandate``.
    """

    membership = models.ForeignKey(
        "karakter.Membership",
        on_delete=models.CASCADE,
        related_name="granted_mandates",
        help_text="The grantor: every client logged in under this mandate acts as this membership.",
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="mandates"
    )
    hub = models.ForeignKey(
        "Hub",
        on_delete=models.CASCADE,
        related_name="mandates",
        help_text="The hub the clients compose against.",
    )
    claimant = TextChoicesField(
        choices_enum=enums.MandateClaimantChoices,
        help_text="Who may use this mandate: the holder of its key, or the agent app it names.",
    )
    origin = TextChoicesField(
        choices_enum=enums.MandateOriginChoices,
        help_text="Who issued this mandate. It dies with its issuer.",
    )
    label = models.CharField(
        max_length=1000,
        blank=True,
        default="",
        help_text="A human name for the mandate.",
    )
    key_hash = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        help_text="SHA-256 (hex) of the mandate key. Unique across revoked mandates too: a revoked key never works again.",
    )
    key_prefix = models.CharField(
        max_length=12,
        blank=True,
        default="",
        help_text="The first characters of the key, to recognise it by.",
    )
    agent_identifier = fields.IdentifierField(
        null=True,
        blank=True,
        help_text="The app (by identifier, within the organization) allowed to issue keyed child mandates. Set for agent mandates only.",
    )
    agent_device = models.ForeignKey(
        "Device",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="agent_mandates",
        help_text="If set, only an agent client running on this device may issue.",
    )
    agent_membership = models.ForeignKey(
        "karakter.Membership",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="agent_mandates",
        help_text="If set, only an agent client acting as this membership may issue.",
    )
    subject_manifest = models.JSONField(
        help_text="The pin (a MandatePin): identifier, version, device, and the scope and requirement ceilings. Read it through `pin`."
    )
    attestation = models.CharField(
        max_length=1000,
        blank=True,
        default="",
        help_text="Opaque binding set by the approving service (e.g. a release digest). lok stores it; the agent checks it.",
    )
    max_clients = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Keyed: how many clients (one per device) may log in with the key. Agent: how many live keyed children it may have. Null means unlimited.",
    )
    allow_mesh = models.BooleanField(
        default=False,
        help_text="Whether a client logging in with the key may ask for a mesh key.",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
        help_text="The agent mandate this one was issued under.",
    )
    issuing_client = models.ForeignKey(
        "Client",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="issued_mandates",
        help_text="The app client that issued this mandate (itself, or as the agent of `parent`).",
    )
    config_name = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="The deployment config entry that declares this mandate.",
    )
    hub_request = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="The identifier of the hub manifest's client request this mandate answers.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="After this the mandate no longer works. Null: as long as its issuer.",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.CharField(
        max_length=64,
        choices=enums.MandateRevocationChoices.choices,
        null=True,
        blank=True,
    )
    last_used_at = models.DateTimeField(
        null=True, blank=True, help_text="When the key was last exchanged for a token."
    )

    objects = MandateQuerySet.as_manager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(
                        claimant="key",
                        key_hash__isnull=False,
                        agent_identifier__isnull=True,
                    )
                    | Q(
                        claimant="agent",
                        key_hash__isnull=True,
                        agent_identifier__isnull=False,
                    )
                ),
                name="A keyed mandate has a key, an agent mandate names an agent",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        origin="member",
                        parent__isnull=True,
                        issuing_client__isnull=True,
                        config_name__isnull=True,
                        hub_request__isnull=True,
                    )
                    | Q(
                        origin="client",
                        parent__isnull=True,
                        issuing_client__isnull=False,
                        config_name__isnull=True,
                        hub_request__isnull=True,
                    )
                    | Q(
                        origin="agent",
                        parent__isnull=False,
                        issuing_client__isnull=False,
                        config_name__isnull=True,
                        hub_request__isnull=True,
                    )
                    | Q(
                        origin="hub",
                        parent__isnull=True,
                        issuing_client__isnull=True,
                        config_name__isnull=True,
                        hub_request__isnull=False,
                    )
                    | Q(
                        origin="config",
                        parent__isnull=True,
                        issuing_client__isnull=True,
                        config_name__isnull=False,
                        hub_request__isnull=True,
                    )
                ),
                name="A mandate records exactly the issuer its origin names",
            ),
            models.UniqueConstraint(
                fields=["config_name"],
                condition=Q(config_name__isnull=False, revoked_at__isnull=True),
                name="One live mandate per config entry",
            ),
            models.UniqueConstraint(
                fields=["hub", "hub_request"],
                condition=Q(hub_request__isnull=False, revoked_at__isnull=True),
                name="One live mandate per client request of a hub",
            ),
        ]

    @property
    def pin(self) -> base_models.MandatePin:
        return base_models.MandatePin.model_validate(self.subject_manifest)

    def is_live(self) -> bool:
        """Whether the mandate still works (the row-level ``MandateQuerySet.live``)."""
        if self.revoked_at is not None:
            return False
        if self.expires_at is not None and self.expires_at <= timezone.now():
            return False
        return self.membership.user.is_active

    def __str__(self) -> str:
        pin = self.pin
        return f"Mandate {self.pk} ({self.claimant}, {self.origin}) → {pin.identifier or '*'}:{pin.version or '*'}"


class Hub(models.Model):
    if TYPE_CHECKING:
        # What Django adds, said for the type checker (it does not run django-stubs' plugin).
        @property
        def organization_id(self) -> int:
            """The organization's primary key."""
            ...

        @property
        def client_id(self) -> int | None:
            """The hub client's primary key, once it has one."""
            ...

    name = models.CharField(max_length=1000)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="hubs",
    )
    identifier = fields.IdentifierField()
    description = models.TextField(
        default="No description available", null=True, blank=True
    )
    creator = models.ForeignKey(
        get_user_model(),
        on_delete=models.CASCADE,
        related_name="created_hubs",
    )
    client = models.OneToOneField(
        "Client",
        on_delete=models.SET_NULL,
        related_name="hub_identity",
        null=True,
        blank=True,
        help_text="The hub server's identity (a public unified Client, bound at hub device-code "
        "accept). Hub servers poll the token endpoint as this client and receive their config "
        "in the token response envelope. Null for hubs provisioned outside the device-code "
        "flow (e.g. partner auto-configuration), which still use `token` + /f/claimhub/. "
        "Distinct from `Client.hub` — the hub an *app* client composes against.",
    )
    # Deprecated: only the partner-webhook /f/claimhub/ path still uses this.
    # Interactive hubs authenticate via their client identity instead.
    # Unique: it is a bearer secret looked up by value at /f/claimhub/, so it
    # must identify exactly one hub (and the lookup is an index hit, not a scan).
    token = models.CharField(max_length=1000, unique=True, default=uuid.uuid4)
    uid = models.UUIDField(
        default=uuid.uuid4,
        help_text="The hub's identity: a uuid the hub generated for itself and sends when it is authorized (a kommunity partner, in lok's config). "
        "Tokens for its services carry it (`hub`); the same hub authorized in another organization keeps it.",
    )
    auth_key = models.ForeignKey(
        IonscaleAuthKey,
        on_delete=models.SET_NULL,
        related_name="hubs",
        null=True,
        blank=True,
        help_text="The hub's currently live mesh key (rotated on every re-authorization).",
    )
    tls_certificate = models.TextField(
        null=True,
        blank=True,
        help_text="The one self-signed certificate (PEM) the hub's gateway serves; apps trust exactly it for the hub's "
        "aliases (`fakts.services.hub_tls`). Null for a plain-HTTP hub. Replaced on every re-authorization.",
    )
    last_seen_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the hub last reported its health (/f/hubhealth/).",
    )
    last_healthy = models.BooleanField(
        null=True,
        blank=True,
        help_text="Whether the hub's last health report said it was healthy.",
    )
    version = models.CharField(
        max_length=1000,
        blank=True,
        default="",
        help_text="The hub software version, as last reported.",
    )
    mesh_connected = models.BooleanField(
        null=True,
        blank=True,
        help_text="Whether the hub's last health report said its node is on the mesh (null: not reported).",
    )
    mesh_host = models.CharField(
        max_length=1000,
        blank=True,
        default="",
        help_text="The hub node's MagicDNS name (or mesh IP), as last reported by the hub.",
    )
    hidden_from = models.ManyToManyField(
        Membership,
        through="HubHiding",
        related_name="hidden_hubs",
        blank=True,
        help_text="Members an admin hid this hub from: they neither see it nor use it "
        "(fakts.services.hub_visibility). The owner and admins always see every hub.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "uid"],
                name="one_hub_of_a_uid_per_organization",
            )
        ]

    @property
    def mesh_tag(self) -> str:
        """The ionscale tag every mesh key (and so node) of this hub carries."""
        return f"tag:hub-{self.pk}"

    @property
    def offline_at(self) -> datetime.datetime | None:
        """When the hub stops counting as online unless it reports again; None if it never reported."""
        if self.last_seen_at is None:
            return None
        interval = getattr(settings, "HUB_HEALTH_INTERVAL", 60)
        return self.last_seen_at + datetime.timedelta(seconds=3 * interval)

    @property
    def online(self) -> bool:
        """Reported health within the last three reporting intervals."""
        offline_at = self.offline_at
        return offline_at is not None and timezone.now() <= offline_at

    @property
    def last_verified_at(self) -> datetime.datetime | None:
        """When lok last proved one of the hub's public aliases up and authentic (a signed probe)."""
        return InstanceAlias.objects.filter(instance__hub=self, public=True).aggregate(
            latest=models.Max("last_verified_at")
        )["latest"]

    @property
    def reachable(self) -> bool:
        """lok verified one of the hub's public aliases within the last three probe intervals.

        Independent of ``online`` (the hub calling in): a hosted hub that never reports
        is still reachable when its instances answer lok's signed challenge."""
        latest = self.last_verified_at
        if latest is None:
            return False
        interval = getattr(settings, "HUB_PROBE_INTERVAL", 60)
        return (timezone.now() - latest).total_seconds() <= 3 * interval

    def __str__(self) -> str:
        return f"{self.name} ({self.organization})"


class HubHiding(models.Model):
    """A hub hidden from one member of its organization.

    Per membership, so it goes when the membership does. Hiding blocks access, not only
    listings: what a hidden member had on the hub is revoked when the row is made, and
    nothing new is issued (``fakts.services.hub_visibility``). It does not apply to the
    organization's owner or admins, also while the row exists.
    """

    if TYPE_CHECKING:
        # What Django adds, said for the type checker (it does not run django-stubs' plugin).
        @property
        def membership_id(self) -> int:
            """The hidden-from membership's primary key."""
            ...

    hub = models.ForeignKey(Hub, on_delete=models.CASCADE, related_name="hidings")
    membership = models.ForeignKey(
        Membership, on_delete=models.CASCADE, related_name="hub_hidings"
    )
    hidden_by = models.ForeignKey(
        get_user_model(),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["hub", "membership"], name="one_hiding_of_a_hub_per_membership"
            )
        ]

    def __str__(self) -> str:
        return f"{self.hub} hidden from membership {self.membership_id}"


class HubHealthSnapshot(models.Model):
    """One health report of a hub. Only the latest ``settings.HUB_HEALTH_RETENTION``
    per hub are kept (see ``fakts.services.hubs.report_hub_health``)."""

    hub = models.ForeignKey(
        Hub, on_delete=models.CASCADE, related_name="health_snapshots"
    )
    healthy = models.BooleanField()
    payload = models.JSONField(default=dict, help_text="The raw HubHealthReport.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class DeviceCode(models.Model):
    """A staged authorization on the canonical grant (RFC 8628 shaped), for
    apps and hubs alike.

    ``/o/app-authorization/`` / ``/o/hub-authorization/`` create it together
    with the dynamically registered *public* unified ``Client`` — the staged
    row IS the client, unbound until a human accepts in kontrol (which binds
    membership/organization and, for apps, release/hub/mappings; for hubs,
    creates the ``Hub`` and links ``Hub.client``). The device then exchanges
    ``secret`` at ``/o/token/`` (device-code grant) for tokens + its rendered
    config in one response, which burns the code.

    ``code`` is the short human user code (configure URL, decline proof);
    ``secret`` the full-entropy polling secret. Approval marker: the client's
    ``membership`` is set.
    """

    created_at = models.DateTimeField(auto_now_add=True)
    kind = TextChoicesField(
        choices_enum=enums.DeviceCodeKindChoices,
        default=enums.DeviceCodeKindChoices.APP.value,
        help_text="What accepting this code produces: an app client or a whole hub.",
    )
    code = models.CharField(max_length=100, unique=True)
    secret = models.CharField(
        max_length=100,
        unique=True,
        default=generate_device_secret,
        help_text="The full-entropy device_code polled at the token endpoint. Distinct from "
        "`code`, the short human-transcribable user code shown in the configure URL — a "
        "shoulder-surfed user code must not be a polling secret.",
    )
    client = models.OneToOneField(
        "Client",
        on_delete=models.CASCADE,
        related_name="device_code",
        help_text="The unified client dynamically registered at start — the staged row itself. "
        "Approval binds it in place, or, when the same app was approved before unchanged, "
        "points here to that client instead; the code is burned at token issuance.",
    )
    polling_client_id = models.CharField(
        max_length=48,
        unique=True,
        null=True,
        blank=True,
        help_text="The client_id the device registered with and polls as, when approval kept an "
        "earlier client instead of the staged one. The token endpoint resolves it to `client` "
        "for as long as the code lives.",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="device_codes",
        help_text="The organization the code was accepted into. Null while pending.",
    )
    granted_scope = models.TextField(
        default="",
        help_text="Space-separated scope granted at accept; becomes the token request's scope.",
    )
    interval = models.IntegerField(
        default=5, help_text="Minimum polling interval in seconds (RFC 8628)."
    )
    last_polled_at = models.DateTimeField(null=True, blank=True)
    staging_manifest = models.JSONField(
        default=dict, help_text="The app Manifest or HubManifest staged at start."
    )
    expires_at = models.DateTimeField()
    denied = models.BooleanField(default=False)
    request_auth_key = models.BooleanField(
        default=False,
        help_text="The app asked for a pre-authorized mesh key (app codes only; hubs ask in their manifest).",
    )
    auth_key = models.ForeignKey(
        "IonscaleAuthKey",
        on_delete=models.SET_NULL,
        related_name="app_device_code",
        null=True,
        blank=True,
        help_text="Mesh key minted at accept for an app that set `request_auth_key` (or a hub whose "
        "manifest did). Handed out once, in the device-code grant's token response, and gone with "
        "the burned code.",
    )

    mode = TextChoicesField(
        choices_enum=enums.DeviceCodeModeChoices,
        default=enums.DeviceCodeModeChoices.DEVICE.value,
        help_text="DEVICE: the device polls `secret` at the token endpoint. REDIRECT: approving "
        "mints an authorization code the browser returns to `redirect_uri` with.",
    )
    redirect_uri = models.TextField(
        default="", blank=True, help_text="REDIRECT: where the browser returns, exactly as the app registered it."
    )
    redirect_state = models.CharField(
        max_length=500, default="", blank=True, help_text="REDIRECT: the app's `state`, returned with the code."
    )
    redirect_issuer = models.TextField(
        default="",
        blank=True,
        help_text="REDIRECT: the issuer the app started at, returned as `iss` (RFC 9207) so an app "
        "signing in to several deployments knows which one answered.",
    )
    code_challenge = models.CharField(max_length=128, default="", blank=True)
    code_challenge_method = models.CharField(max_length=10, default="", blank=True)
    issued_code = models.CharField(
        max_length=120,
        null=True,
        blank=True,
        unique=True,
        help_text="REDIRECT: the authorization code minted at accept. The code grant finds the "
        "mesh key here, and burns this row with the code.",
    )

    @property
    def is_redirect(self) -> bool:
        return self.mode == enums.DeviceCodeModeChoices.REDIRECT.value

    @property
    def manifest_as_model(self) -> base_models.Manifest:
        return base_models.Manifest(**self.staging_manifest)

    @property
    def hub_manifest_as_model(self) -> base_models.HubManifest:
        return base_models.HubManifest(**self.staging_manifest)

    # --- authlib DeviceCredentialMixin contract (rfc8628) ---

    def get_client_id(self) -> str | None:
        return self.client.client_id if self.client_id else None

    def get_scope(self) -> str:
        return self.granted_scope

    def get_user_code(self) -> str:
        return self.code

    def get_expires_in(self) -> int:
        return int((self.expires_at - self.created_at).total_seconds())

    def is_expired(self) -> bool:
        from django.utils import timezone

        return timezone.now() > self.expires_at

    def get_nonce(self) -> None:
        return None

    def get_auth_time(self) -> None:
        return None


class MeshDeviceCode(models.Model):
    """A device-code flow for a machine that wants to join an organization's mesh.

    Mirrors ``ServiceDeviceCode``: ``code`` is the human-visible value that goes in the
    configure URL, ``challenge_code`` is the secret the machine polls with. On accept a
    per-machine pre-authorized ``IonscaleAuthKey`` is minted and linked as ``auth_key``,
    and ``machine_name`` is returned to the machine as a hint for ``tailscale up --hostname``.
    """

    created_at = models.DateTimeField(auto_now_add=True)
    code = models.CharField(max_length=100, unique=True)
    challenge_code = models.CharField(max_length=100, unique=True)
    user = models.ForeignKey(get_user_model(), on_delete=models.CASCADE, null=True)
    auth_key = models.ForeignKey(
        "IonscaleAuthKey",
        on_delete=models.SET_NULL,
        related_name="mesh_device_code",
        null=True,
        blank=True,
    )
    requested_machine_name = models.CharField(max_length=1000, null=True, blank=True)
    machine_name = models.CharField(max_length=1000, null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    staging_ephemeral = models.BooleanField(default=False)
    staging_tags = models.JSONField(default=list)
    staging_relay = models.BooleanField(
        default=False,
        help_text="The machine asked to join as a peer relay (to forward UDP for the organization's nodes).",
    )
    relay = models.BooleanField(
        default=False,
        help_text="The authorizer let it join as a peer relay: its key carries the organization's relay tag.",
    )
    expires_at = models.DateTimeField()
    denied = models.BooleanField(default=False)

    def __str__(self) -> str:
        return f"MeshDeviceCode {self.code} ({self.requested_machine_name})"


class AppMeshEnrollment(models.Model):
    """An app installation's standing on its organization's mesh.

    One row per (membership, app, device) — the app, not the release, so an
    upgrade stays the same enrollment. Every re-grant that asks for a mesh key
    goes through here: the new key is minted, the previous one revoked, and the
    enrollment's stale nodes pruned, so re-authenticating never accumulates keys
    or machines. Keys carry ``tag:app-<pk>`` so the enrollment's nodes can be
    told apart on the tailnet.
    """

    created_at = models.DateTimeField(auto_now_add=True)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="app_mesh_enrollments"
    )
    membership = models.ForeignKey(
        "karakter.Membership",
        on_delete=models.CASCADE,
        related_name="app_mesh_enrollments",
    )
    app = models.ForeignKey(
        "App", on_delete=models.CASCADE, related_name="mesh_enrollments"
    )
    device = models.ForeignKey(
        "Device",
        on_delete=models.CASCADE,
        related_name="mesh_enrollments",
        null=True,
        blank=True,
        help_text="The device the app runs on. Without one, nodes are never pruned: two "
        "installations on different machines would be indistinguishable.",
    )
    auth_key = models.ForeignKey(
        "IonscaleAuthKey",
        on_delete=models.SET_NULL,
        related_name="app_mesh_enrollments",
        null=True,
        blank=True,
        help_text="The currently live key; the previous one is revoked in ionscale on re-grant.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["membership", "app", "device"],
                nulls_distinct=False,
                name="One mesh enrollment per membership, app and device",
            )
        ]

    @property
    def tag(self) -> str:
        return f"tag:app-{self.pk}"

    def __str__(self) -> str:
        return f"AppMeshEnrollment {self.app_id}/{self.membership_id}/{self.device_id}"


class App(models.Model):
    name = models.CharField(max_length=1000)
    identifier = fields.IdentifierField()
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="apps",
        help_text="The organization this app registration belongs to — the same identifier in two organizations is two registrations.",
    )
    logo = models.ForeignKey(MediaStore, on_delete=models.CASCADE, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "identifier"],
                name="Only one app identifier per organization",
            )
        ]

    def __str__(self) -> str:
        return f"{self.identifier}"


class Release(models.Model):
    app = models.ForeignKey(App, on_delete=models.CASCADE, related_name="releases")
    version = fields.VersionField()
    is_latest = models.BooleanField(default=False)
    is_dev = models.BooleanField(default=False)
    name = models.CharField(max_length=1000)
    logo = models.ForeignKey(MediaStore, on_delete=models.CASCADE, null=True)
    scopes = models.JSONField(default=list)
    requirements = models.JSONField(default=dict)

    # NOTE: no is_latest()/is_dev() methods here — defining methods with the
    # same names as the fields above silently shadowed the field descriptors.

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["app", "version"],
                name="Only one per app and version",
            )
        ]

    def __str__(self) -> str:
        return f"{self.app}:{self.version}"


class DeviceGroup(models.Model):
    name = models.CharField(max_length=1000)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="device_groups",
    )

    def __str__(self) -> str:
        return f"{self.name} ({self.organization})"


class Device(models.Model):
    node_id = models.CharField(max_length=1000)
    name = models.CharField(max_length=1000, null=True, blank=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="devices",
    )
    device_groups = models.ManyToManyField(
        DeviceGroup, related_name="devices", blank=True
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["node_id", "organization"],
                name="Only one node_id per organization",
            ),
        ]


class Client(models.Model, ClientMixin):
    """The one client model: every OAuth2 principal is a row here.

    Kinds of rows and their lifecycle:

    - **App clients** (`development`/`website`/`desktop`/`mobile`): the row is created by
      dynamic registration at ``/o/app-authorization/`` with identity fields
      only; human approval *binds* it (membership, organization, release, hub,
      mappings, scope). ``membership`` null == not yet approved.
    - **Hub identities** (`hub`): same lifecycle via ``/o/hub-authorization/``;
      the created ``Hub`` links back via ``Hub.client`` (reverse:
      ``client.hub_identity``).
    - **Relying parties** (`relying_party`): confidential OIDC clients
      provisioned from config by ``ensureopenid``; global (no organization).

    Implements authlib's ``ClientMixin`` directly — there is no separate
    OAuth2 client table anymore.
    """

    if TYPE_CHECKING:
        # What Django adds, said for the type checker (it does not run django-stubs' plugin).
        @property
        def membership_id(self) -> int | None:
            """The membership's primary key, when the client acts for one."""
            ...

        @property
        def setting_bindings(self) -> "RelatedManager[SettingBinding]":
            """The values bound to this client's setting slots."""
            ...

    # --- OAuth2 identity -------------------------------------------------
    client_id = models.CharField(max_length=48, unique=True, default=generate_client_id)
    client_secret = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text="Empty for public clients (every fakts-provisioned client). Only relying parties are confidential.",
    )
    redirect_uris = models.TextField(blank=True, default="")
    scope = models.TextField(
        blank=True,
        default="",
        help_text="Space-separated scope this client may request; written at accept from the granted org scopes.",
    )
    token_endpoint_auth_method = models.CharField(max_length=48, default="none")
    grant_types = models.TextField(default="")
    response_types = models.TextField(blank=True, default="")
    id_token_signed_response_alg = models.CharField(max_length=48, default="RS256")
    membership = models.ForeignKey(
        "karakter.Membership",
        on_delete=models.CASCADE,
        related_name="clients",
        null=True,
        blank=True,
        help_text="The (user, organization) this client acts for. Null means not yet approved (staged) or a global relying party.",
    )
    email_template = models.CharField(
        max_length=500,
        null=True,
        blank=True,
        help_text="Template for the OIDC `email` claim rendered from membership variables "
        "(e.g. '{username}@corp.example'). When blank, the user's own email is used. "
        "See authapp.oidc_claims.resolve_email.",
    )
    require_nonce = models.BooleanField(
        default=False,
        help_text=(
            "Reject an authorization-code request from this client that carries no `nonce`. "
            "OIDC Core §3.1.2.1 makes `nonce` OPTIONAL for the code flow, and no discovery "
            "field can advertise a stricter rule, so this is a deliberate non-standard "
            "tightening that has to be agreed with the relying party out of band — hence "
            "per-client and off by default. Only meaningful for the handful of rows "
            "provisioned as OIDC relying parties from `openid_apps`: the clients minted "
            "dynamically by the device-code and mandate-key paths never run the code flow at all."
        ),
    )

    # --- App/deployment side ---------------------------------------------
    hub = models.ForeignKey(
        Hub, on_delete=models.CASCADE, related_name="clients", null=True, blank=True
    )
    functional = models.BooleanField(default=True)
    latest_report_resolved = models.BooleanField(
        default=False,
        help_text=(
            "Has an operator acknowledged the client's most recent report? Denormalised from"
            " Report.resolved_at (like `functional` itself) so the dashboard can list clients"
            " needing attention with a plain indexed filter. Cleared by every incoming report,"
            " so a client that is still broken comes back onto the list."
        ),
    )
    report_requested_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When an operator asked this client to re-report its configuration; null when"
            " nothing is pending. While set, every token response for this client carries"
            " `please_report: true` (see authapp.fakts_grants.FaktsEnvelopeMixin), so the"
            " client re-reports on its next hourly refresh at the latest. Cleared by the"
            " incoming report (fakts.services.clients.report_client)."
        ),
    )
    report_requested_by = models.ForeignKey(
        get_user_model(),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="requested_client_reports",
        help_text="The operator who asked for the report; kept for the dashboard's audit trail.",
    )
    name = models.CharField(max_length=1000, default="No name")
    release = models.ForeignKey(
        Release, on_delete=models.CASCADE, related_name="clients", null=True, blank=True
    )
    kind = TextChoicesField(
        choices_enum=enums.ClientKindChoices,
        default=enums.ClientKindChoices.DEVELOPMENT.value,
        help_text="What kind of principal this client is.",
    )
    role = TextChoicesField(
        choices_enum=enums.ClientRoleChoices,
        default=enums.ClientRoleChoices.INTERFACE.value,
        help_text="Operational role: human INTERFACE vs autonomous task-receiving AGENT.",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="clients",
        null=True,
        blank=True,
        help_text="Denormalized from membership (carries constraints and tenant scoping). Null for staged rows and global relying parties.",
    )
    public = models.BooleanField(default=False)
    node = models.ForeignKey(
        Device, null=True, blank=True, related_name="clients", on_delete=models.SET_NULL
    )
    public_sources = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    requirements_hash = models.CharField(
        max_length=1000, unique=False, blank=True, default=""
    )
    statuses = models.JSONField(
        default=dict,
        help_text="Per-requirement grant outcomes: {'key': 'granted'|'denied'|'unavailable'}.",
    )
    logo = models.ForeignKey(
        MediaStore, on_delete=models.CASCADE, null=True, blank=True
    )
    last_reported_at = models.DateTimeField(auto_now=True)
    last_healthy_report = models.ForeignKey(
        "Report",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="The most recent report where the client was functional; null if it has never reported healthy.",
    )
    manifest = models.JSONField(default=dict)
    scopes = models.ManyToManyField(
        "karakter.Scope", related_name="clients", blank=True
    )
    mandate = models.ForeignKey(
        Mandate,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="clients",
        help_text="The keyed mandate this client logs in with. Revoking the mandate deletes the client.",
    )
    manifest_hash = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="SHA-256 of the manifest the client was last bound with: a mandate-key login re-binds only when it changes.",
    )

    @property
    def token_client_id(self) -> str:
        """The ``client_id`` claim of this client's tokens: its identity for the
        release it runs now (``ClientIdentity``), or its own id while it has never
        changed release."""
        if self.release_id is None:
            return self.client_id
        # `.all()`, filtered here: a list that prefetched the identities asks nothing more.
        for identity in self.identities.all():
            if identity.release_id == self.release_id:
                return identity.token_client_id
        return self.client_id

    @classmethod
    def for_token_client_id(
        cls, token_client_id: str, queryset: "models.QuerySet[Client] | None" = None
    ) -> "Client":
        """The client a token's ``client_id`` claim names: by its own id, or by the
        identity it had under any release it has run. Raises ``DoesNotExist``."""
        clients = cls.objects.all() if queryset is None else queryset
        return (
            clients.filter(
                Q(client_id=token_client_id)
                | Q(identities__token_client_id=token_client_id)
            )
            .distinct()
            .get()
        )

    class Meta:
        constraints = [
            # A client's identity is (release, membership, node, hub): the same app
            # approved by the same person on the same device is a *different*
            # client per hub. Matches the rotation key in ``bind_client``.
            models.UniqueConstraint(
                fields=["release", "membership", "node", "hub"],
                condition=Q(mandate__isnull=True),
                name="Only one client per release, membership, node and hub",
            ),
            # A mandated client acts as the grantor, so its identity is the mandate
            # and the device instead: it never collides with the grantor's own login.
            models.UniqueConstraint(
                fields=["mandate", "node"],
                condition=Q(mandate__isnull=False, node__isnull=False),
                name="Only one client per mandate and device",
            ),
            models.UniqueConstraint(
                fields=["mandate"],
                condition=Q(mandate__isnull=False, node__isnull=True),
                name="Only one deviceless client per mandate",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} Client {self.client_id}"

    # --- Derived identity -------------------------------------------------

    @property
    def please_report(self) -> bool:
        """Whether an operator is waiting for this client to re-report itself."""
        return self.report_requested_at is not None

    @property
    def user(self) -> User | None:
        """The acting user, derived from the membership (there is no user FK)."""
        return self.membership.user if self.membership_id else None

    def resolve_membership(self) -> Membership:
        """The membership every issued token is scoped to. No fallback hops —
        an unbound client simply cannot get a token."""
        if self.membership_id:
            return self.membership
        raise InvalidClientError(
            description="Client is not attached to an organization membership."
        )

    @property
    def user_id(self) -> int:
        """authlib's save_token stores this as the token's subject (a Membership pk)."""
        return self.resolve_membership().id

    # --- authlib ClientMixin ----------------------------------------------

    def get_client_id(self) -> str:
        return self.client_id

    def get_default_redirect_uri(self) -> str | None:
        return self.redirect_uris.split()[0] if self.redirect_uris.split() else None

    def get_allowed_scope(self, scope: str | None) -> str:
        """Narrow a requested scope to what this client is registered for.

        An omitted scope resolves to the client's *own* registered scope rather
        than "". Returning "" made the stored `OAuth2Token.scope` disagree with
        the token actually issued: `authapp.token_generators.get_extra_claims`
        falls back to `client.scope` when the request carries none, and RFC 9068
        extra claims override the base claim — so the signed JWT advertised the
        client's entire allowed scope while the database row recorded none.

        That split had two edges: the DB-backed validator at `/o/user_info/`
        rejected a token whose own JWT claimed `profile`, and any resource server
        trusting the JWT granted more than lok had recorded as granted. Both
        halves now derive from the same value.
        """
        if not scope:
            return self.scope or ""
        allowed = set(self.scope.split())
        return " ".join([s for s in scope.split() if s in allowed])

    def check_redirect_uri(self, redirect_uri: str | None) -> bool:
        """Exact-match against the registered, space-joined list. A substring
        test would match a registered URI appearing anywhere in an attacker's
        URL (e.g. as a query parameter)."""
        if not redirect_uri:
            return False
        return redirect_uri in self.redirect_uris.split()

    def check_client_secret(self, client_secret: str | None) -> bool:
        """Constant-time comparison — `==` short-circuits at the first
        differing byte and leaks the secret's prefix through timing."""
        if not client_secret:
            return False
        return _secrets.compare_digest(str(self.client_secret), str(client_secret))

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        """`none` is accepted at the token/revocation endpoints only for
        clients explicitly registered public (every fakts client); confidential
        relying parties use the secret methods."""
        if endpoint in ("token", "revocation"):
            if method == "none":
                return self.token_endpoint_auth_method == "none"
            return method in ("client_secret_basic", "client_secret_post")

        return self.token_endpoint_auth_method == method

    def check_response_type(self, response_type: str) -> bool:
        allowed = self.response_types.split() or ["code"]
        return response_type in allowed

    def check_grant_type(self, grant_type: str) -> bool:
        return grant_type in self.grant_types.split()


class ServiceInstanceMapping(models.Model):
    client = models.ForeignKey(
        Client, on_delete=models.CASCADE, related_name="mappings"
    )
    instance = models.ForeignKey(
        ServiceInstance, on_delete=models.CASCADE, related_name="mappings"
    )
    key = models.CharField(max_length=1000)
    description = models.TextField(max_length=1000, null=True, blank=True)
    optional = models.BooleanField(default=False)
    wants_version = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="The requirement's version specifier (`>=12.1,<14`), if it named one.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["key", "client"],
                name="Only one instance per key and hub",
            )
        ]

    def __str__(self) -> str:
        return f"{self.key}:{self.instance}@{self.client}"


class UsedAlias(models.Model):
    """A client's most recent self-report for one requirement key: which alias it
    resolved to and whether it was reachable."""

    valid = models.BooleanField(default=True)
    alias = models.ForeignKey(
        InstanceAlias,
        on_delete=models.CASCADE,
        related_name="usages",
        null=True,
        blank=True,
    )
    client = models.ForeignKey(
        Client, on_delete=models.CASCADE, related_name="used_aliases"
    )
    key = models.CharField(max_length=1000)
    reason = models.TextField(null=True, blank=True)
    used_at = models.DateTimeField(
        auto_now=True, help_text="When the client last reported this usage."
    )

    def __str__(self) -> str:
        return f"{self.alias} used in {self.key} at {self.used_at}"


class Report(models.Model):
    """A point-in-time snapshot of a client's self-report (functional flag +
    the per-requirement alias_reports payload). Only the latest N per client
    are retained (N configurable via settings.CLIENT_REPORT_RETENTION)."""

    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="reports")
    functional = models.BooleanField(default=True)
    alias_reports = models.JSONField(
        default=dict,
        help_text="Raw snapshot of the reported payload: {key: {alias_id, valid, reason}}.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When an operator acknowledged this report; null while it still needs attention.",
    )
    resolved_by = models.ForeignKey(
        get_user_model(),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="resolved_reports",
        help_text="The member who acknowledged this report.",
    )
    resolution_note = models.TextField(
        null=True,
        blank=True,
        help_text="Optional note from the operator explaining how the report was dealt with.",
    )

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"Report for {self.client} at {self.created_at}"

    @property
    def is_resolved(self) -> bool:
        return self.resolved_at is not None

    @property
    def is_latest(self) -> bool:
        """Whether this is the client's most recent report."""
        latest = self.client.reports.order_by("-created_at", "-id").first()
        return latest is not None and latest.pk == self.pk

    def resolve(self, user: User, note: str | None = None) -> None:
        """Acknowledge this report.

        Acknowledgement deliberately does NOT touch `client.functional` — the
        client said it was broken and that stays on the record. It only means an
        operator has triaged it, which is what takes the client off the
        dashboard's action list. Resolving the client's *latest* report also
        flips `client.latest_report_resolved`; the next report to arrive clears
        that again (see fakts.services.clients.report_client), so a client that
        is still broken comes back.
        """
        self.resolved_at = timezone.now()
        self.resolved_by = user
        self.resolution_note = note
        self.save(update_fields=["resolved_at", "resolved_by", "resolution_note"])
        if self.is_latest:
            Client.objects.filter(pk=self.client_id).update(latest_report_resolved=True)

    def unresolve(self) -> None:
        """Reopen an acknowledged report."""
        self.resolved_at = None
        self.resolved_by = None
        self.resolution_note = None
        self.save(update_fields=["resolved_at", "resolved_by", "resolution_note"])
        if self.is_latest:
            Client.objects.filter(pk=self.client_id).update(
                latest_report_resolved=False
            )


class ClientIdentity(models.Model):
    """The id a client is known by, in the tokens it gets, while it runs one release.

    A ``Client`` is one installation: its OAuth ``client_id`` is the credential
    its refresh chain hangs on, and that never changes while the installation
    lives. But the services key what they remember about a caller (the history
    of every change, a rekuest agent) by the ``client_id`` *claim* of the token,
    together with the release the token named when they first saw it, and never
    look at the release again. So an installation that moves to another release
    has to look like another client to them, or everything it did before would
    read as done by the new version.

    One row per release a client has run, made the first time the client moves
    off the release it was approved on (``bind_client``). The release it started
    on keeps the client's own ``client_id`` as its token id, so a client that
    never changes release has no rows at all and nothing changes for it. Going
    back to an earlier release finds that release's row again, and with it the
    identity the services already know.
    """

    client = models.ForeignKey(
        "Client", on_delete=models.CASCADE, related_name="identities"
    )
    release = models.ForeignKey(
        Release, on_delete=models.CASCADE, related_name="client_identities"
    )
    token_client_id = models.CharField(
        max_length=48,
        unique=True,
        default=generate_client_id,
        help_text="The `client_id` claim of the tokens this client gets while it runs this release.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["client", "release"], name="One identity per client and release"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.client} as {self.token_client_id}"


class BugReport(models.Model):
    """A bug a person reported from inside a client (Orkestrator's "Report a bug").

    Not a `Report`: that is a client's own configuration report. This is a user
    saying something went wrong, with what the client recorded around it.

    It hangs on the client that filed it (taken from the token, never from the
    payload), and remembers that client's release at the time, so an
    organization can read its reports per client, per release and per app. The
    release is kept separately because a client can be deleted or move on to a
    newer release, and the report is about the version it was filed from.
    """

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="bug_reports"
    )
    client = models.ForeignKey(
        Client,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bug_reports",
    )
    release = models.ForeignKey(
        Release,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bug_reports",
    )
    reporter = models.ForeignKey(
        get_user_model(),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bug_reports",
    )
    title = models.CharField(max_length=200)
    description = models.TextField()
    expected = models.TextField(null=True, blank=True)
    route = models.CharField(
        max_length=500, null=True, blank=True, help_text="The page the reporter was on."
    )
    app_version = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="The version the client says it runs.",
    )
    platform = models.CharField(max_length=300, null=True, blank=True)
    diagnostics = models.JSONField(
        default=dict,
        help_text="What the client recorded: recent errors, failed requests, steps, console. Opaque to lok.",
    )
    screenshot = models.BinaryField(null=True, blank=True, editable=False)
    screenshot_content_type = models.CharField(max_length=50, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        get_user_model(),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="resolved_bug_reports",
    )
    resolution_note = models.TextField(null=True, blank=True)
    forwarded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When an admin passed this report on to the app's own issue tracker.",
    )
    forwarded_by = models.ForeignKey(
        get_user_model(),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="forwarded_bug_reports",
    )
    forwarded_url = models.URLField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="The issue it became, when known.",
    )
    # Set when lok opened the issue itself through the GitHub App, so the App's
    # webhook can find the report again when the issue is closed or reopened.
    github_repo = models.CharField(
        max_length=200,
        null=True,
        blank=True,
        help_text="owner/name of the repository lok opened the issue in.",
    )
    github_issue_number = models.PositiveIntegerField(null=True, blank=True)
    github_issue_state = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        help_text="open or closed, as GitHub last reported it.",
    )
    screenshot_token = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        unique=True,
        help_text="Set only when an admin chose to publish the screenshot with the issue: it is then served, unauthenticated, at /f/bugshot/<token>/.",
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["organization", "-created_at"]),
            models.Index(fields=["client", "-created_at"]),
            models.Index(fields=["release", "-created_at"]),
            models.Index(fields=["github_repo", "github_issue_number"]),
        ]

    def __str__(self) -> str:
        return f"Bug report {self.title!r} ({self.created_at})"

    @staticmethod
    def visible_to(
        queryset: "models.QuerySet[BugReport]", user: User
    ) -> "models.QuerySet[BugReport]":
        """Narrow ``queryset`` to what ``user`` may read: every report of an
        organization they own or administer, and the ones they filed themselves."""
        from karakter import roles

        return queryset.filter(
            roles.owner_or_admin_q(user, "organization") | Q(reporter=user)
        ).distinct()


class TailscaleInspector(models.Model):
    name = models.CharField(max_length=1000)
    api_key = models.CharField(max_length=1000)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="tailscale_inspectors",
    )

    def __str__(self) -> str:
        return f"{self.name} ({self.organization})"


class LinkInspector(models.Model):
    name = models.CharField(max_length=1000)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="link_inspectors",
    )
    link = models.CharField(max_length=1000)

    def __str__(self) -> str:
        return f"{self.name} ({self.organization})"


class AliasRule(models.Model):
    """Disables or re-ranks one alias for some clients: one client, every client of an app, of a
    user, or of a member holding a role (``fakts.services.alias_priority``)."""

    alias = models.ForeignKey(
        InstanceAlias, on_delete=models.CASCADE, related_name="rules"
    )
    effect = models.CharField(
        max_length=10,
        choices=enums.AliasRuleEffectChoices.choices,
        help_text="What the rule does to the alias for the clients it names.",
    )
    priority = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="The alias's priority for these clients (effect 'priority' only), lower first.",
    )
    app = models.ForeignKey(
        App,
        on_delete=models.CASCADE,
        related_name="alias_rules",
        null=True,
        blank=True,
        help_text="Every client of this app.",
    )
    client = models.ForeignKey(
        Client,
        on_delete=models.CASCADE,
        related_name="alias_rules",
        null=True,
        blank=True,
        help_text="This one client.",
    )
    user = models.ForeignKey(
        get_user_model(),
        on_delete=models.CASCADE,
        related_name="alias_rules",
        null=True,
        blank=True,
        help_text="Every client of this user.",
    )
    role = models.ForeignKey(
        "karakter.Role",
        on_delete=models.CASCADE,
        related_name="alias_rules",
        null=True,
        blank=True,
        help_text="Every client of a member holding this role.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        app__isnull=False,
                        client__isnull=True,
                        user__isnull=True,
                        role__isnull=True,
                    )
                    | models.Q(
                        app__isnull=True,
                        client__isnull=False,
                        user__isnull=True,
                        role__isnull=True,
                    )
                    | models.Q(
                        app__isnull=True,
                        client__isnull=True,
                        user__isnull=False,
                        role__isnull=True,
                    )
                    | models.Q(
                        app__isnull=True,
                        client__isnull=True,
                        user__isnull=True,
                        role__isnull=False,
                    )
                ),
                name="alias_rule_names_one_subject",
            ),
            models.CheckConstraint(
                condition=models.Q(effect="priority", priority__isnull=False)
                | models.Q(effect="disable", priority__isnull=True),
                name="alias_rule_priority_iff_ranking",
            ),
        ]


class SettingValue(models.Model):
    """A stored value a setting slot can be bound to: a user's own, or the organization's.

    An organization value is usable by the members its access lists admit
    (``fakts.services.settings.admits``); a user value only by its owner.
    """

    if TYPE_CHECKING:
        # What Django adds, said for the type checker (it does not run django-stubs' plugin).
        @property
        def owner_id(self) -> int | None:
            """The owner's primary key: None for an organization's value."""
            ...

        @property
        def organization_id(self) -> int:
            """The organization's primary key."""
            ...

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="setting_values"
    )
    owner = models.ForeignKey(
        get_user_model(),
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="setting_values",
        help_text="The user the value belongs to. Null: an organization value.",
    )
    name = models.CharField(max_length=1000)
    kind = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="A free tag (`openai`): slots of the same kind bind to it automatically.",
    )
    secret = models.BooleanField(default=False)
    ciphertext = models.TextField(
        help_text="The value, AES-GCM sealed (fakts.services.setting_crypto)."
    )
    last4 = models.CharField(
        max_length=4,
        blank=True,
        default="",
        help_text="The last characters of a secret value, to recognise it by.",
    )
    created_by = models.ForeignKey(
        get_user_model(),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_setting_values",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    rotated_at = models.DateTimeField(auto_now_add=True)
    allowed_users = models.ManyToManyField(
        get_user_model(), related_name="allowed_setting_values", blank=True
    )
    allowed_groups = models.ManyToManyField(
        Group, related_name="allowed_setting_values", blank=True
    )
    allowed_roles = models.ManyToManyField(
        "karakter.Role", related_name="allowed_setting_values", blank=True
    )
    denied_users = models.ManyToManyField(
        get_user_model(), related_name="denied_setting_values", blank=True
    )
    denied_groups = models.ManyToManyField(
        Group, related_name="denied_setting_values", blank=True
    )

    def __str__(self) -> str:
        return f"{self.name} ({self.kind or '-'})"


class SettingBinding(models.Model):
    """A slot bound to a value: an app client's, or a service instance's for one user (or, null, every user)."""

    if TYPE_CHECKING:
        # What Django adds, said for the type checker (it does not run django-stubs' plugin).
        @property
        def client_id(self) -> int | None:
            """The client's primary key, when the binding is a client's."""
            ...

        @property
        def user_id(self) -> int | None:
            """The user's primary key, when the binding is a user's."""
            ...

        @property
        def value_id(self) -> int:
            """The bound value's primary key."""
            ...

    client = models.ForeignKey(
        Client,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="setting_bindings",
    )
    instance = models.ForeignKey(
        ServiceInstance,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="setting_bindings",
    )
    user = models.ForeignKey(
        get_user_model(),
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="setting_bindings",
        help_text="For an instance: the user it is bound for. Null: the admin's default for every user.",
    )
    key = models.CharField(max_length=1000)
    value = models.ForeignKey(
        SettingValue, on_delete=models.CASCADE, related_name="bindings"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    client__isnull=False, instance__isnull=True, user__isnull=True
                )
                | Q(client__isnull=True, instance__isnull=False),
                name="A setting binding is a client's or an instance's",
            ),
            models.UniqueConstraint(
                fields=["client", "key"],
                condition=Q(client__isnull=False),
                name="One binding per client and key",
            ),
            models.UniqueConstraint(
                fields=["instance", "user", "key"],
                condition=Q(instance__isnull=False, user__isnull=False),
                name="One binding per instance, user and key",
            ),
            models.UniqueConstraint(
                fields=["instance", "key"],
                condition=Q(instance__isnull=False, user__isnull=True),
                name="One default binding per instance and key",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.key} -> {self.value_id}"


class ReturnAddressEntry(models.Model):
    """One of an organization's return addresses: an app scheme or a website's
    origin a sign-in by redirect may return to (see ``fakts.return_addresses``).

    ``pending`` entries are requests (from a member of a locked-down
    organization), ``allowed`` ones pass, ``blocked`` ones refuse even where
    anyone could otherwise allow them. ``app_identifier`` narrows an entry to one
    app; empty, it is for every app.
    """

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="return_addresses"
    )
    kind = TextChoicesField(choices_enum=enums.ReturnAddressKindChoices)
    value = models.CharField(max_length=300, help_text="`pokket`, or `https://lab.example.org`.")
    app_identifier = models.CharField(max_length=1000, default="", blank=True)
    status = TextChoicesField(
        choices_enum=enums.ReturnAddressStatus,
        default=enums.ReturnAddressStatus.PENDING.value,
    )
    note = models.TextField(default="", blank=True)
    requested_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    decided_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "kind", "value", "app_identifier"],
                name="unique_return_address_per_org",
            )
        ]

    def __str__(self) -> str:
        return f"{self.value} ({self.status}) in {self.organization_id}"
