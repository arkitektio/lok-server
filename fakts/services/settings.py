"""Settings: values apps and services read, reaching a principal only through a binding.

An app's slot is bound per client (``SettingBinding(client, key)``); a service's slot per
instance and user, or for every user by an admin (``SettingBinding(instance, None, key)``),
which a user's own binding overrides.
"""

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from django.contrib.auth.models import AbstractUser
from django.db.models import Q, QuerySet
from django.utils import timezone

from fakts import models
from fakts.base_models import MandatePin, Manifest, Setting
from fakts.services import setting_crypto
from karakter.models import Membership, Organization

#: A value's access lists, prefetched wherever ``admits`` runs.
_ACL = (
    "allowed_users",
    "allowed_groups",
    "allowed_roles",
    "denied_users",
    "denied_groups",
)


class SettingUnbound(Exception):
    """A required slot has no value to bind, or the chosen value may not be used."""


@dataclass(frozen=True)
class Pick:
    value: models.SettingValue | None
    ambiguous: bool = False


@dataclass
class Resolved:
    values: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    version: str = ""


def slots_of(raw: Iterable[dict] | None) -> list[Setting]:
    return [Setting.model_validate(s) for s in raw or []]


def admits(value: models.SettingValue, user: AbstractUser) -> bool:
    """A user value admits its owner; an org value the members its lists admit.

    No allow list: every full member. A guest only when named in ``allowed_users``.
    """
    if value.owner_id is not None:
        return value.owner_id == user.pk
    membership = (
        Membership.objects.filter(user=user, organization_id=value.organization_id)
        .prefetch_related("roles")
        .first()
    )
    if membership is None:
        return False
    group_ids = {g.pk for g in user.groups.all()}
    if any(u.pk == user.pk for u in value.denied_users.all()) or any(
        g.pk in group_ids for g in value.denied_groups.all()
    ):
        return False
    allowed_users = {u.pk for u in value.allowed_users.all()}
    if membership.is_scoped:
        return user.pk in allowed_users
    allowed_groups = {g.pk for g in value.allowed_groups.all()}
    allowed_roles = {r.pk for r in value.allowed_roles.all()}
    if not (allowed_users or allowed_groups or allowed_roles):
        return True
    return (
        user.pk in allowed_users
        or bool(allowed_groups & group_ids)
        or bool(allowed_roles & {r.pk for r in membership.roles.all()})
    )


def _with_acl(
    queryset: QuerySet[models.SettingValue],
) -> QuerySet[models.SettingValue]:
    return queryset.prefetch_related(*_ACL)


def usable_values(
    user: AbstractUser, organization: Organization, kind: str | None = None
) -> list[models.SettingValue]:
    """The user's own values, then the organization values that admit them."""
    values = models.SettingValue.objects.filter(organization=organization).filter(
        Q(owner=user) | Q(owner__isnull=True)
    )
    if kind is not None:
        values = values.filter(kind=kind)
    values = list(_with_acl(values).order_by("name", "pk"))
    own = [v for v in values if v.owner_id == user.pk]
    return own + [v for v in values if v.owner_id is None and admits(v, user)]


def auto_pick(slot: Setting, user: AbstractUser, organization: Organization) -> Pick:
    """The user's one own value of the slot's kind, else the one usable org value of it."""
    if slot.kind is None:
        return Pick(None)
    usable = usable_values(user, organization, slot.kind)
    for tier in ([v for v in usable if v.owner_id is not None], usable):
        if len(tier) == 1:
            return Pick(tier[0])
        if len(tier) > 1:
            return Pick(None, ambiguous=True)
    return Pick(None)


def plaintext(value: models.SettingValue) -> str:
    return setting_crypto.decrypt(value.ciphertext)


def _seal(value: models.SettingValue, text: str) -> None:
    value.ciphertext = setting_crypto.encrypt(text)
    # A short secret would be mostly shown by its tail.
    value.last4 = text[-4:] if value.secret and len(text) >= 12 else ""


def create_value(
    *,
    organization: Organization,
    owner: AbstractUser | None,
    name: str,
    kind: str | None,
    secret: bool,
    text: str,
    created_by: AbstractUser | None,
) -> models.SettingValue:
    value = models.SettingValue(
        organization=organization,
        owner=owner,
        name=name,
        kind=kind,
        secret=secret,
        created_by=created_by,
    )
    _seal(value, text)
    value.save()
    return value


def rotate_value(value: models.SettingValue, text: str) -> models.SettingValue:
    _seal(value, text)
    value.rotated_at = timezone.now()
    value.save(update_fields=["ciphertext", "last4", "rotated_at"])
    return value


# --- bindings -------------------------------------------------------------------------------


def client_binding(client: models.Client, key: str) -> models.SettingBinding | None:
    binding = (
        client.setting_bindings.filter(key=key)
        .select_related("value")
        .prefetch_related(*(f"value__{f}" for f in _ACL))
        .first()
    )
    user = client.user
    if binding is None or user is None or not admits(binding.value, user):
        return None
    return binding


def instance_binding(
    instance: models.ServiceInstance, user: AbstractUser, key: str
) -> models.SettingBinding | None:
    """The user's own binding, else the admin's default if its value admits the user."""
    bindings = (
        instance.setting_bindings.filter(key=key)
        .filter(Q(user=user) | Q(user__isnull=True))
        .select_related("value")
        .prefetch_related(*(f"value__{f}" for f in _ACL))
    )
    for binding in sorted(bindings, key=lambda b: b.user_id is None):
        if admits(binding.value, user):
            return binding
    return None


def _chosen(value_id: int | str, user: AbstractUser) -> models.SettingValue:
    try:
        value = _with_acl(models.SettingValue.objects.filter(pk=value_id)).first()
    except (ValueError, TypeError):
        value = None
    if value is None or not admits(value, user):
        raise SettingUnbound("You may not use this setting value.")
    return value


def bind_client_settings(
    client: models.Client,
    manifest: Manifest,
    user: AbstractUser,
    organization: Organization,
    picks: dict[str, int | str | None] | None = None,
) -> None:
    """Bind the app's slots: an explicit pick, else a binding it keeps, else an auto-pick.

    A pick of ``None`` leaves the slot unbound. Raises :class:`SettingUnbound` for a required slot left so.
    """
    picks = picks or {}
    declared = {slot.key for slot in manifest.settings}
    client.setting_bindings.exclude(key__in=declared).delete()
    for slot in manifest.settings:
        value: models.SettingValue | None
        if slot.key in picks:
            chosen = picks[slot.key]
            value = _chosen(chosen, user) if chosen is not None else None
        else:
            kept = client_binding(client, slot.key)
            if kept is not None:
                continue
            value = auto_pick(slot, user, organization).value
        if value is None:
            client.setting_bindings.filter(key=slot.key).delete()
            if slot.required:
                raise SettingUnbound(
                    f"The app needs a value for the setting '{slot.key}'."
                )
            continue
        models.SettingBinding.objects.update_or_create(
            client=client, key=slot.key, defaults={"value": value}
        )


def bind_instance_settings(
    instance: models.ServiceInstance, user: AbstractUser, organization: Organization
) -> None:
    """Make every slot of the instance resolve for the user, auto-binding where it can.

    Raises :class:`SettingUnbound` for a required slot that stays unbound.
    """
    for slot in slots_of(instance.release.settings):
        if instance_binding(instance, user, slot.key) is not None:
            continue
        value = auto_pick(slot, user, organization).value
        if value is not None:
            models.SettingBinding.objects.update_or_create(
                instance=instance, user=user, key=slot.key, defaults={"value": value}
            )
        elif slot.required:
            raise SettingUnbound(
                f"The service '{instance.instance_id}' needs a value for the setting '{slot.key}'."
            )


def assert_pin_bindable(pin: MandatePin, membership: Membership) -> None:
    """Refuse a pin whose chosen values the grantor may not use, or whose other
    required slots could not be auto-bound for them."""
    for slot in pin.settings or []:
        if slot.value is not None:
            value = _chosen(slot.value, membership.user)
            if value.organization_id != membership.organization_id:
                raise SettingUnbound(
                    f"The value chosen for '{slot.key}' belongs to another organization."
                )
            continue
        if not slot.required:
            continue
        pick = auto_pick(
            Setting(key=slot.key, kind=slot.kind),
            membership.user,
            membership.organization,
        )
        if pick.value is None:
            why = "several values fit" if pick.ambiguous else "no value fits"
            raise SettingUnbound(
                f"The setting '{slot.key}' cannot be bound automatically ({why})."
            )


# --- resolution -----------------------------------------------------------------------------


def resolve(
    slots: list[Setting], lookup: Callable[[str], models.SettingBinding | None]
) -> Resolved:
    """The decrypted values of ``slots``; a slot without a binding takes its default or is missing."""
    resolved = Resolved()
    stamp = hashlib.sha256()
    for slot in slots:
        binding = lookup(slot.key)
        if binding is not None:
            resolved.values[slot.key] = plaintext(binding.value)
            stamp.update(
                f"{slot.key}={binding.value_id}@{binding.value.rotated_at.isoformat()};".encode()
            )
        elif slot.default is not None:
            resolved.values[slot.key] = slot.default
            stamp.update(f"{slot.key}=default;".encode())
        else:
            resolved.missing.append(slot.key)
    resolved.version = stamp.hexdigest()[:16]
    return resolved


def resolve_client(client: models.Client) -> Resolved:
    if not client.manifest:
        return Resolved()
    manifest = Manifest.model_validate(client.manifest)
    return resolve(manifest.settings, lambda key: client_binding(client, key))


def resolve_instance(
    instance: models.ServiceInstance, user: AbstractUser, keys: list[str]
) -> Resolved:
    """Raises ``KeyError`` for a key the instance's release does not declare."""
    slots = {slot.key: slot for slot in slots_of(instance.release.settings)}
    unknown = sorted(set(keys) - set(slots))
    if unknown:
        raise KeyError(", ".join(unknown))
    return resolve(
        [slots[key] for key in dict.fromkeys(keys)],
        lambda key: instance_binding(instance, user, key),
    )
