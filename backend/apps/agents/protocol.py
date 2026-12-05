"""Agent wire protocol: canonical request signing and signed job envelopes.

This module must stay byte-for-byte compatible with
``worker-agent/codeon_agent/security/signing.py``. Both test suites check
the same fixed test vector (``tests/test_protocol_vector``) to catch drift.

Request canonical form (UTF-8, fields joined by a single ``\\n``, no trailing newline)::

    CODEON-AGENT-SIG-V1
    <METHOD>          upper-case HTTP method
    <PATH>            request path exactly as sent, no query string
    <TIMESTAMP>       integer Unix seconds, decimal
    <NONCE>           32 lower-case hex chars (128 random bits)
    <BODY_SHA256>     lower-case hex SHA-256 of the raw body bytes
    <AGENT_ID>        canonical lower-case UUID, or "enroll" during enrollment

The signature is Ed25519 over those bytes, sent as standard base64 in
``X-CodeOn-Signature``.

Job envelopes are canonical JSON (sorted keys, compact separators, UTF-8)
prefixed with ``CODEON-JOB-V1\\n`` and signed with the Control Plane key.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

REQUEST_PREFIX = "CODEON-AGENT-SIG-V1"
JOB_PREFIX = b"CODEON-JOB-V1\n"
ENROLL_AGENT_ID = "enroll"

HEADER_AGENT_ID = "X-CodeOn-Agent-ID"
HEADER_TIMESTAMP = "X-CodeOn-Timestamp"
HEADER_NONCE = "X-CodeOn-Nonce"
HEADER_SIGNATURE = "X-CodeOn-Signature"

NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
TIMESTAMP_RE = re.compile(r"^[0-9]{1,12}$")


class SignatureError(Exception):
    """Raised for any malformed or unverifiable signature material."""


# --------------------------------------------------------------- requests
def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def canonical_request(method: str, path: str, timestamp: int | str, nonce: str, body: bytes, agent_id: str) -> bytes:
    return "\n".join(
        [REQUEST_PREFIX, method.upper(), path, str(int(timestamp)), nonce, body_sha256(body), agent_id]
    ).encode("utf-8")


def decode_public_key(b64: str) -> Ed25519PublicKey:
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SignatureError("Public key is not valid base64.") from exc
    if len(raw) != 32:
        raise SignatureError("Public key must be 32 raw bytes.")
    return Ed25519PublicKey.from_public_bytes(raw)


def public_key_fingerprint(b64: str) -> str:
    return hashlib.sha256(base64.b64decode(b64)).hexdigest()


def verify_signature(public_key_b64: str, message: bytes, signature_b64: str) -> bool:
    try:
        signature = base64.b64decode(signature_b64, validate=True)
    except (binascii.Error, ValueError):
        return False
    if len(signature) != 64:
        return False
    try:
        decode_public_key(public_key_b64).verify(signature, message)
    except (InvalidSignature, SignatureError, ValueError):
        return False
    return True


# ------------------------------------------------------ control plane key
@lru_cache(maxsize=1)
def control_plane_private_key() -> Ed25519PrivateKey:
    seed_b64 = settings.CODEON_SIGNING_KEY
    if settings.CODEON_SIGNING_KEY_FILE:
        path = Path(settings.CODEON_SIGNING_KEY_FILE)
        if not path.is_file():
            raise ImproperlyConfigured(f"Signing key file {path} does not exist.")
        seed_b64 = path.read_text(encoding="utf-8").strip()
    if not seed_b64:
        raise ImproperlyConfigured(
            "No Control Plane signing key. Set CODEON_SIGNING_KEY or CODEON_SIGNING_KEY_FILE "
            "(generate with: python manage.py codeon_generate_signing_key)."
        )
    try:
        seed = base64.b64decode(seed_b64, validate=True)
    except binascii.Error as exc:
        raise ImproperlyConfigured("CODEON_SIGNING_KEY is not valid base64.") from exc
    if len(seed) != 32:
        raise ImproperlyConfigured("CODEON_SIGNING_KEY must decode to a 32-byte Ed25519 seed.")
    return Ed25519PrivateKey.from_private_bytes(seed)


def control_plane_public_key_b64() -> str:
    raw = control_plane_private_key().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


# ---------------------------------------------------------- job envelopes
def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign_envelope(envelope: dict[str, Any]) -> str:
    signature = control_plane_private_key().sign(JOB_PREFIX + canonical_json(envelope))
    return base64.b64encode(signature).decode("ascii")
