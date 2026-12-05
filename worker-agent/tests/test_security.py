"""Signing, verification, redaction and the shared protocol test vector."""

from __future__ import annotations

import base64
import hashlib

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from codeon_agent.security import signing
from codeon_agent.security.redaction import REDACTED, redact
from codeon_agent.security.verification import verify_envelope

from .conftest import make_envelope, sign_job

# Shared with backend/apps/agents/tests/test_protocol_vector.py — if either
# implementation changes its canonical form, both suites fail.
VECTOR_SEED = b"\x01" * 32
VECTOR_ARGS = (
    "POST",
    "/api/v1/agents/heartbeat/",
    1700000000,
    "00112233445566778899aabbccddeeff",
    b'{"a":1}',
    "6f1c1d2e-0000-4000-8000-000000000001",
)
VECTOR_PUBLIC_KEY = "iojj3XQJ8ZX9UtstPLpdcspnCb8dlBIb83SIAbQPb1w="
VECTOR_SIGNATURE = "K6aAz3YpO4OyknY+dird16Gp52TS0sYqySpHEdi/dyQEG66wiKBfKZs+Sz21upC/GFSbwaPIqGlNy5ymR5DaCQ=="


def test_protocol_vector():
    key = Ed25519PrivateKey.from_private_bytes(VECTOR_SEED)
    assert signing.public_key_b64(key) == VECTOR_PUBLIC_KEY
    message = signing.canonical_request(*VECTOR_ARGS)
    assert message.split(b"\n")[0] == b"CODEON-AGENT-SIG-V1"
    assert message.split(b"\n")[5].decode() == hashlib.sha256(b'{"a":1}').hexdigest()
    assert signing.sign(key, message) == VECTOR_SIGNATURE


def test_signed_headers_shape():
    key = signing.generate_private_key()
    headers = signing.signed_headers(key, method="post", path="/p/", body=b"{}", agent_id="enroll", timestamp=1700000000)
    assert headers["X-CodeOn-Timestamp"] == "1700000000"
    assert len(headers["X-CodeOn-Nonce"]) == 32 and int(headers["X-CodeOn-Nonce"], 16) >= 0
    assert len(base64.b64decode(headers["X-CodeOn-Signature"])) == 64


def test_nonces_are_unique():
    assert len({signing.new_nonce() for _ in range(1000)}) == 1000


def test_signature_changes_with_body():
    key = signing.generate_private_key()
    a = signing.sign(key, signing.canonical_request("POST", "/p", 1, "0" * 32, b"a", "x"))
    b = signing.sign(key, signing.canonical_request("POST", "/p", 1, "0" * 32, b"b", "x"))
    assert a != b


def test_envelope_verification(identity, cp_key):
    item = sign_job(cp_key, make_envelope(identity))
    assert verify_envelope(identity.control_plane_public_key, item["envelope"], item["signature"])
    tampered = dict(item["envelope"], job_type="health_check")
    assert not verify_envelope(identity.control_plane_public_key, tampered, item["signature"])
    other = signing.public_key_b64(signing.generate_private_key())
    assert not verify_envelope(other, item["envelope"], item["signature"])
    assert not verify_envelope(identity.control_plane_public_key, item["envelope"], "not-base64!!")


def test_redaction():
    token = "coe_" + "A" * 43
    assert token not in redact(f"enrolling with {token}")
    assert "hunter22" not in redact("https://u:hunter22@host/x")
    pem = "-----BEGIN PRIVATE KEY-----\nMC4CAQAw\n-----END PRIVATE KEY-----"
    assert "MC4CAQAw" not in redact(pem)
    assert REDACTED in redact("DB_PASSWORD=abc123")
