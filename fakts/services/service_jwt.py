"""The ``RekuestService`` JWT a service instance signs a request to lok with (``arkitekt_service.trust.sign``).

Ed25519 over ``header.payload``, verified against the instance's raw public key
(``ServiceInstance.public_key``); the claims bind it to one request (``htm``, ``htu``, ``bh``).
"""

import base64
import binascii
import hashlib
import json
import time
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from django.core.cache import cache

SCHEME = "RekuestService"
TYP = "rekuest-service+jwt"
AUDIENCE = "lok"
LIFETIME_SECONDS = 60
MAX_SKEW = 30


class ServiceTokenInvalid(Exception):
    """The request does not prove which instance sent it. The message says why (safe to return)."""


@dataclass(frozen=True)
class ServiceToken:
    claims: dict
    signing_input: bytes
    signature: bytes

    @property
    def issuer(self) -> str | None:
        return self.claims.get("iss")

    @property
    def hub(self) -> str | None:
        return self.claims.get("hub")


def _b64url(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def body_hash(body: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=").decode()


def parse(authorization: str | None) -> ServiceToken:
    """The token in an ``Authorization`` header, not yet verified."""
    if not authorization or not authorization.startswith(f"{SCHEME} "):
        raise ServiceTokenInvalid("No service token")
    parts = authorization[len(SCHEME) + 1 :].strip().split(".")
    if len(parts) != 3:
        raise ServiceTokenInvalid("Malformed service token")
    try:
        header = json.loads(_b64url(parts[0]))
        claims = json.loads(_b64url(parts[1]))
        signature = _b64url(parts[2])
    except (binascii.Error, ValueError) as e:
        raise ServiceTokenInvalid("Malformed service token") from e
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise ServiceTokenInvalid("Malformed service token")
    if header.get("typ") != TYP or header.get("alg") not in ("Ed25519", "EdDSA"):
        raise ServiceTokenInvalid("Not a service token")
    return ServiceToken(
        claims=claims,
        signing_input=f"{parts[0]}.{parts[1]}".encode(),
        signature=signature,
    )


def verify(
    token: ServiceToken,
    public_key: str,
    *,
    method: str,
    paths: set[str],
    body: bytes,
) -> None:
    """Check the signature with ``public_key`` (base64 raw Ed25519) and the request binding; each jti once."""
    try:
        key = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(public_key, validate=True)
        )
        key.verify(token.signature, token.signing_input)
    except (binascii.Error, ValueError, InvalidSignature) as e:
        raise ServiceTokenInvalid("Bad service token signature") from e
    claims = token.claims
    if claims.get("aud") != AUDIENCE:
        raise ServiceTokenInvalid("Service token is not addressed to lok")
    now = int(time.time())
    exp, iat = claims.get("exp"), claims.get("iat")
    if (
        not isinstance(exp, int)
        or not isinstance(iat, int)
        or exp < now - MAX_SKEW
        or iat > now + MAX_SKEW
        or exp - iat > LIFETIME_SECONDS + MAX_SKEW
    ):
        raise ServiceTokenInvalid("Service token expired or not yet valid")
    if claims.get("htm") != method.upper() or claims.get("htu") not in paths:
        raise ServiceTokenInvalid("Service token was signed for another request")
    if claims.get("bh") != body_hash(body):
        raise ServiceTokenInvalid("Service token was signed for another body")
    jti = claims.get("jti")
    if not jti or not cache.add(
        f"fakts:service-jti:{token.hub}:{token.issuer}:{jti}",
        1,
        LIFETIME_SECONDS + 2 * MAX_SKEW,
    ):
        raise ServiceTokenInvalid("Service token without an id, or used before")
