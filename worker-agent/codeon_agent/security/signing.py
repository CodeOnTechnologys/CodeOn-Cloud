"""Request signing. Must stay byte-compatible with the Control Plane's
``backend/apps/agents/protocol.py`` (both suites check the same test vector).

Canonical request (UTF-8, ``\\n``-joined, no trailing newline)::

    CODEON-AGENT-SIG-V1
    <METHOD>
    <PATH>          exactly as sent, no query string
    <TIMESTAMP>     integer Unix seconds
    <NONCE>         32 lower-case hex chars
    <BODY_SHA256>   lower-case hex
    <AGENT_ID>      lower-case UUID, or "enroll"
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

REQUEST_PREFIX = "CODEON-AGENT-SIG-V1"
ROTATE_PREFIX = "CODEON-ROTATE-V1"
ENROLL_AGENT_ID = "enroll"

HEADER_AGENT_ID = "X-CodeOn-Agent-ID"
HEADER_TIMESTAMP = "X-CodeOn-Timestamp"
HEADER_NONCE = "X-CodeOn-Nonce"
HEADER_SIGNATURE = "X-CodeOn-Signature"


def generate_private_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def public_key_b64(private_key: Ed25519PrivateKey) -> str:
    raw = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def public_key_fingerprint(private_key: Ed25519PrivateKey) -> str:
    return hashlib.sha256(base64.b64decode(public_key_b64(private_key))).hexdigest()


def new_nonce() -> str:
    return secrets.token_hex(16)


def canonical_request(method: str, path: str, timestamp: int, nonce: str, body: bytes, agent_id: str) -> bytes:
    return "\n".join(
        [REQUEST_PREFIX, method.upper(), path, str(int(timestamp)), nonce, hashlib.sha256(body).hexdigest(), agent_id]
    ).encode("utf-8")


def sign(private_key: Ed25519PrivateKey, message: bytes) -> str:
    return base64.b64encode(private_key.sign(message)).decode("ascii")


def signed_headers(
    private_key: Ed25519PrivateKey,
    *,
    method: str,
    path: str,
    body: bytes,
    agent_id: str,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    timestamp = int(time.time()) if timestamp is None else int(timestamp)
    nonce = nonce or new_nonce()
    signature = sign(private_key, canonical_request(method, path, timestamp, nonce, body, agent_id))
    return {
        HEADER_AGENT_ID: agent_id,
        HEADER_TIMESTAMP: str(timestamp),
        HEADER_NONCE: nonce,
        HEADER_SIGNATURE: signature,
    }


def rotation_proof(new_key: Ed25519PrivateKey, agent_id: str, nonce: str) -> str:
    message = "\n".join([ROTATE_PREFIX, agent_id, public_key_b64(new_key), nonce]).encode("utf-8")
    return sign(new_key, message)
