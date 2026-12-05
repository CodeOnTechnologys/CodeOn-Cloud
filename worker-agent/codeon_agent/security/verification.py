"""Verification of Control-Plane-signed job envelopes."""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

JOB_PREFIX = b"CODEON-JOB-V1\n"


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def verify_envelope(control_plane_public_key_b64: str, envelope: dict[str, Any], signature_b64: str) -> bool:
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(control_plane_public_key_b64, validate=True))
        signature = base64.b64decode(signature_b64, validate=True)
        key.verify(signature, JOB_PREFIX + canonical_json(envelope))
    except (InvalidSignature, binascii.Error, ValueError, TypeError):
        return False
    return True
