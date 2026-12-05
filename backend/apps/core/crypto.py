"""Authenticated encryption for secrets stored in the database.

Format of a stored value::

    enc:v1:<key_id>:<base64url(nonce[12] || ciphertext+tag)>

* AES-256-GCM (authenticated; tampering is detected).
* Associated data binds a ciphertext to its purpose (e.g. the model field),
  so a value cannot be copy-pasted into another column and decrypted there.
* Keys live outside the database (environment variable or key file) and are
  identified by id, which allows rotation: the first key encrypts, all keys
  decrypt. Re-encrypt with :func:`rotate` / the ``codeon_rotate_secrets``
  command, then retire old keys.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import secrets
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

PREFIX = "enc:v1:"
_KEY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class DecryptionError(Exception):
    """Raised when a ciphertext cannot be authenticated or its key is unknown."""


@dataclass(frozen=True)
class Keyring:
    primary_id: str
    keys: dict[str, bytes]

    def encrypt(self, plaintext: str, associated_data: str) -> str:
        nonce = os.urandom(12)
        ct = AESGCM(self.keys[self.primary_id]).encrypt(nonce, plaintext.encode("utf-8"), associated_data.encode())
        payload = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
        return f"{PREFIX}{self.primary_id}:{payload}"

    def decrypt(self, token: str, associated_data: str) -> str:
        if not token.startswith(PREFIX):
            raise DecryptionError("Value is not an encrypted token.")
        try:
            key_id, payload = token[len(PREFIX) :].split(":", 1)
            raw = base64.urlsafe_b64decode(payload.encode("ascii"))
        except (ValueError, binascii.Error) as exc:
            raise DecryptionError("Malformed encrypted token.") from exc
        key = self.keys.get(key_id)
        if key is None:
            raise DecryptionError(f"Unknown encryption key id {key_id!r}.")
        if len(raw) < 12 + 16:
            raise DecryptionError("Malformed encrypted token.")
        try:
            return AESGCM(key).decrypt(raw[:12], raw[12:], associated_data.encode()).decode("utf-8")
        except InvalidTag as exc:
            raise DecryptionError("Ciphertext failed authentication.") from exc

    def key_id_of(self, token: str) -> str | None:
        if not token.startswith(PREFIX):
            return None
        return token[len(PREFIX) :].split(":", 1)[0]


def parse_keyring(spec: str) -> Keyring:
    """Parse ``id:base64key`` entries separated by commas or newlines."""
    entries = [e.strip() for e in re.split(r"[,\n]", spec) if e.strip() and not e.strip().startswith("#")]
    if not entries:
        raise ImproperlyConfigured(
            "No encryption keys configured. Set CODEON_ENCRYPTION_KEYS or CODEON_ENCRYPTION_KEY_FILE "
            "(generate one with: python manage.py codeon_generate_key)."
        )
    keys: dict[str, bytes] = {}
    primary_id = ""
    for entry in entries:
        if ":" not in entry:
            raise ImproperlyConfigured("Encryption key entries must look like 'key_id:base64key'.")
        key_id, b64 = entry.split(":", 1)
        if not _KEY_ID_RE.match(key_id):
            raise ImproperlyConfigured(f"Invalid encryption key id {key_id!r}.")
        try:
            key = base64.b64decode(b64, validate=True)
        except binascii.Error as exc:
            raise ImproperlyConfigured(f"Encryption key {key_id!r} is not valid base64.") from exc
        if len(key) != 32:
            raise ImproperlyConfigured(f"Encryption key {key_id!r} must decode to exactly 32 bytes.")
        if key_id in keys:
            raise ImproperlyConfigured(f"Duplicate encryption key id {key_id!r}.")
        keys[key_id] = key
        primary_id = primary_id or key_id
    return Keyring(primary_id=primary_id, keys=keys)


@lru_cache(maxsize=1)
def get_keyring() -> Keyring:
    spec = settings.CODEON_ENCRYPTION_KEYS
    if settings.CODEON_ENCRYPTION_KEY_FILE:
        path = Path(settings.CODEON_ENCRYPTION_KEY_FILE)
        if not path.is_file():
            raise ImproperlyConfigured(f"Encryption key file {path} does not exist.")
        spec = path.read_text(encoding="utf-8")
    return parse_keyring(spec)


def generate_key_entry(key_id: str | None = None) -> str:
    key_id = key_id or f"k{secrets.token_hex(3)}"
    return f"{key_id}:{base64.b64encode(os.urandom(32)).decode()}"


def encrypt(plaintext: str, associated_data: str) -> str:
    return get_keyring().encrypt(plaintext, associated_data)


def decrypt(token: str, associated_data: str) -> str:
    return get_keyring().decrypt(token, associated_data)


def needs_rotation(token: str) -> bool:
    keyring = get_keyring()
    return keyring.key_id_of(token) != keyring.primary_id


def rotate(token: str, associated_data: str) -> str:
    """Re-encrypt ``token`` under the current primary key."""
    return encrypt(decrypt(token, associated_data), associated_data)
