"""AES-GCM for stored setting values, keyed by ``settings.SETTINGS_ENCRYPTION_KEYS``.

A ciphertext is ``<key id>:<base64(nonce + sealed)>``; the key id is the first 8 hex of the
key's SHA-256, so a rotated-out key still decrypts what it sealed.
"""

import base64
import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def _keys() -> list[tuple[str, bytes]]:
    keys = []
    for encoded in getattr(settings, "SETTINGS_ENCRYPTION_KEYS", None) or []:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) != 32:
            raise ImproperlyConfigured("A settings encryption key must be 32 bytes.")
        keys.append((hashlib.sha256(raw).hexdigest()[:8], raw))
    return keys


def encrypt(plaintext: str) -> str:
    keys = _keys()
    if not keys:
        raise ImproperlyConfigured(
            "settings_encryption_keys is empty: lok cannot store setting values."
        )
    kid, key = keys[0]
    nonce = os.urandom(12)
    sealed = AESGCM(key).encrypt(nonce, plaintext.encode(), kid.encode())
    return f"{kid}:{base64.b64encode(nonce + sealed).decode()}"


def decrypt(ciphertext: str) -> str:
    kid, _, body = ciphertext.partition(":")
    key = dict(_keys()).get(kid)
    if key is None:
        raise ImproperlyConfigured(f"No settings encryption key {kid} is configured.")
    blob = base64.b64decode(body)
    return AESGCM(key).decrypt(blob[:12], blob[12:], kid.encode()).decode()
