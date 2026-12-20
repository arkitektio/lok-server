"""Where a sign-in may return to: the redirect flow's return addresses.

An app or website signing in by redirect (``/o/app-redirect/``) names the URI
the browser goes back to with the code. Whether it may is decided here, in two
steps:

1. **By the kind of client**, at the start (anyone may start a sign-in, so this
   is all that can be checked then): a phone app returns by its own scheme, a
   desktop app by its scheme or a loopback address (RFC 8252 §7.3, only the
   local machine can receive it), a website by https.
2. **By the organization**, at approval, once the person approving has picked
   the organization: loopback always passes, and so do the schemes the
   deployment pre-allows (``deployment.return_schemes``, the apps it ships);
   anything else is one of the organization's return addresses. In a
   locked-down organization only an admin may allow a new one; otherwise
   whoever approves allows it for the organization by approving.

What an organization keeps is an *address*, not a URI: the scheme of an app
(``pokket``) or the origin of a website (``https://lab.example.org``). The
client still registers its exact redirect URI, and the code exchange matches it
exactly.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from django.conf import settings

from fakts import enums
from karakter.deeplinks import normalize_protocol

if TYPE_CHECKING:
    from karakter import models as karakter_models

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

#: The longest redirect URI accepted at the start.
MAX_REDIRECT_URI_LENGTH = 2000


class ReturnKind(str, enum.Enum):
    SCHEME = "scheme"
    ORIGIN = "origin"
    LOOPBACK = "loopback"


@dataclass(frozen=True)
class ReturnAddress:
    """A redirect URI read as where it returns to."""

    kind: ReturnKind
    #: ``pokket``; ``https://lab.example.org``; ``http://127.0.0.1``.
    value: str


class InvalidReturn(ValueError):
    """A redirect URI no client may return to, or not this kind of client."""


def parse_return(redirect_uri: str) -> ReturnAddress:
    """Read a redirect URI as its return address, refusing what is never one."""
    uri = (redirect_uri or "").strip()
    if not uri or len(uri) > MAX_REDIRECT_URI_LENGTH:
        raise InvalidReturn("A redirect URI is required, of at most 2000 characters.")
    if "#" in uri:
        raise InvalidReturn("A redirect URI cannot carry a fragment.")
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    if not scheme:
        raise InvalidReturn(f"'{uri}' is not an absolute URI.")
    if scheme in {"http", "https"}:
        host = (parts.hostname or "").lower()
        if not host:
            raise InvalidReturn(f"'{uri}' names no host.")
        if parts.username or parts.password:
            raise InvalidReturn("A redirect URI cannot carry credentials.")
        if host in LOOPBACK_HOSTS:
            # Any port: RFC 8252 §7.3, the app picks a free one per sign-in.
            return ReturnAddress(ReturnKind.LOOPBACK, f"{scheme}://{host}")
        if scheme != "https":
            raise InvalidReturn("A website returns by https.")
        port = f":{parts.port}" if parts.port and parts.port != 443 else ""
        return ReturnAddress(ReturnKind.ORIGIN, f"https://{host}{port}")
    try:
        return ReturnAddress(ReturnKind.SCHEME, normalize_protocol(scheme))
    except ValueError as e:
        raise InvalidReturn(str(e)) from e


#: What each kind of client may return by.
KIND_RETURNS: dict[str, frozenset[ReturnKind]] = {
    enums.ClientKindVanilla.MOBILE.value: frozenset({ReturnKind.SCHEME}),
    enums.ClientKindVanilla.DESKTOP.value: frozenset({ReturnKind.SCHEME, ReturnKind.LOOPBACK}),
    enums.ClientKindVanilla.WEBSITE.value: frozenset({ReturnKind.ORIGIN, ReturnKind.LOOPBACK}),
    enums.ClientKindVanilla.DEVELOPMENT.value: frozenset(
        {ReturnKind.SCHEME, ReturnKind.LOOPBACK, ReturnKind.ORIGIN}
    ),
}


def check_kind(redirect_uri: str, client_kind: str) -> ReturnAddress:
    """The return address, if this kind of client may return there."""
    address = parse_return(redirect_uri)
    allowed = KIND_RETURNS.get(client_kind)
    if allowed is None:
        raise InvalidReturn(f"A {client_kind} client cannot sign in by redirect.")
    if address.kind not in allowed:
        raise InvalidReturn(
            {
                ReturnKind.SCHEME: f"A {client_kind} client cannot return to an app scheme.",
                ReturnKind.ORIGIN: f"A {client_kind} client cannot return to a website.",
                ReturnKind.LOOPBACK: f"A {client_kind} client cannot return to a loopback address.",
            }[address.kind]
        )
    return address


def deployment_schemes() -> frozenset[str]:
    """The app schemes every organization of this deployment may return to."""
    return frozenset(getattr(settings, "FAKTS_RETURN_SCHEMES", ()) or ())


class Verdict(str, enum.Enum):
    """Whether a sign-in may return to an address, for the person approving it."""

    #: Loopback, pre-allowed by the deployment, or allowed by the organization.
    ALLOWED = "allowed"
    #: New to the organization, and approving allows it for the organization.
    APPROVER_ALLOWS = "approver_allows"
    #: New, and the organization is locked down: the approver (an admin) may allow it, explicitly.
    ADMIN_ALLOWS = "admin_allows"
    #: New, and the organization is locked down: an admin must allow it first; the approver may request it.
    NEEDS_ADMIN = "needs_admin"
    #: Blocked by an admin of the organization.
    BLOCKED = "blocked"


def verdict(
    address: ReturnAddress,
    organization: "karakter_models.Organization",
    is_admin: bool,
    app_identifier: str | None = None,
) -> Verdict:
    """Whether a sign-in into ``organization`` may return to ``address``."""
    from fakts.models import ReturnAddressEntry

    if address.kind is ReturnKind.LOOPBACK:
        return Verdict.ALLOWED
    if address.kind is ReturnKind.SCHEME and address.value in deployment_schemes():
        return Verdict.ALLOWED
    entries = ReturnAddressEntry.objects.filter(
        organization=organization, kind=address.kind.value, value=address.value
    )
    # An entry for one app passes only that app; one for none, every app.
    relevant = [
        entry
        for entry in entries
        if not entry.app_identifier or entry.app_identifier == app_identifier
    ]
    statuses = {entry.status for entry in relevant}
    if enums.ReturnAddressStatus.BLOCKED.value in statuses:
        return Verdict.BLOCKED
    if enums.ReturnAddressStatus.ALLOWED.value in statuses:
        return Verdict.ALLOWED
    if not organization.locked_down:
        return Verdict.APPROVER_ALLOWS
    return Verdict.ADMIN_ALLOWS if is_admin else Verdict.NEEDS_ADMIN




# --- keeping an organization's return addresses -------------------------------


def _entry(organization: "karakter_models.Organization", address: ReturnAddress):
    from fakts.models import ReturnAddressEntry

    if address.kind is ReturnKind.LOOPBACK:
        raise InvalidReturn("A loopback address always passes; it is not kept.")
    entry, _ = ReturnAddressEntry.objects.get_or_create(
        organization=organization,
        kind=address.kind.value,
        value=address.value,
        app_identifier="",
    )
    return entry


def allow(
    organization: "karakter_models.Organization",
    address: ReturnAddress,
    user: "karakter_models.User",
):
    """Allow ``address`` for every sign-in into ``organization``."""
    return decide(_entry(organization, address), enums.ReturnAddressStatus.ALLOWED, user)


def request(
    organization: "karakter_models.Organization",
    address: ReturnAddress,
    user: "karakter_models.User",
    note: str = "",
):
    """Ask an admin to allow ``address``. An address already decided stays as it is."""
    entry = _entry(organization, address)
    if entry.status == enums.ReturnAddressStatus.PENDING.value and entry.requested_by_id is None:
        entry.requested_by = user
        entry.note = note[:2000]
        entry.save(update_fields=["requested_by", "note"])
    return entry


def decide(entry, status: enums.ReturnAddressStatus, user: "karakter_models.User"):
    """Allow, block or reopen one entry."""
    from django.utils import timezone

    entry.status = status.value
    entry.decided_by = user if status is not enums.ReturnAddressStatus.PENDING else None
    entry.decided_at = timezone.now() if status is not enums.ReturnAddressStatus.PENDING else None
    entry.save(update_fields=["status", "decided_by", "decided_at"])
    return entry
