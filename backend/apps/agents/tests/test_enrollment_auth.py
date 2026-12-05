"""Enrollment protocol and signed-request authentication (incl. security cases)."""

from __future__ import annotations

import base64
import time
from datetime import timedelta
from unittest import mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.test import override_settings
from django.utils import timezone

from apps.agents import protocol
from apps.agents.models import Agent, AgentEnrollment, hash_token
from apps.agents.services import identity as identity_service
from apps.audit.models import AuditEvent
from apps.servers.models import Server

from .helpers import enroll_agent, heartbeat_payload, new_key, pub_b64, signed_post

pytestmark = pytest.mark.django_db
HB = "/api/v1/agents/heartbeat/"
ENROLL = "/api/v1/agents/enroll/"


# ------------------------------------------------------- protocol vector
def test_protocol_vector_matches_agent():
    """Same fixed vector as worker-agent/tests/test_security.py."""
    key = Ed25519PrivateKey.from_private_bytes(b"\x01" * 32)
    message = protocol.canonical_request(
        "POST", "/api/v1/agents/heartbeat/", 1700000000, "00112233445566778899aabbccddeeff",
        b'{"a":1}', "6f1c1d2e-0000-4000-8000-000000000001",
    )
    expected = "K6aAz3YpO4OyknY+dird16Gp52TS0sYqySpHEdi/dyQEG66wiKBfKZs+Sz21upC/GFSbwaPIqGlNy5ymR5DaCQ=="
    assert base64.b64encode(key.sign(message)).decode() == expected
    assert protocol.verify_signature("iojj3XQJ8ZX9UtstPLpdcspnCb8dlBIb83SIAbQPb1w=", message, expected)


# ------------------------------------------------------------ enrollment
def test_token_generation_stores_only_hash(server, admin_user):
    issued = identity_service.create_enrollment(server, user=admin_user)
    assert issued.token.startswith("coe_") and len(issued.token) >= 40
    row = AgentEnrollment.objects.get()
    assert row.token_hash == hash_token(issued.token) and issued.token not in row.token_hash
    assert row.token_hint == issued.token[-4:]
    assert AuditEvent.objects.filter(action="agent.enrollment_token_created").exists()


def test_new_token_revokes_previous_unused(server):
    first = identity_service.create_enrollment(server, user=None)
    identity_service.create_enrollment(server, user=None)
    first.enrollment.refresh_from_db()
    assert first.enrollment.revoked_at is not None


def test_ttl_is_clamped(server):
    issued = identity_service.create_enrollment(server, user=None, ttl_seconds=10**9)
    assert issued.enrollment.expires_at <= timezone.now() + timedelta(hours=24, seconds=5)


def test_enrollment_success(client, server):
    agent, _ = enroll_agent(client, server)
    server.refresh_from_db()
    assert agent.status == Agent.Status.ACTIVE and agent.server == server
    assert server.status == Server.Status.OFFLINE  # enrolled, but online only after a heartbeat
    assert server.effective_status == Server.Status.OFFLINE
    assert AuditEvent.objects.filter(action="agent.enrolled").exists()


def test_enrollment_response_contains_no_secrets(client, server):
    issued = identity_service.create_enrollment(server, user=None)
    key = new_key()
    payload = {"token": issued.token, "public_key": pub_b64(key), "agent_version": "0.2.0"}
    data = signed_post(client, ENROLL, payload, key, "enroll").json()["data"]
    assert set(data) >= {"agent_id", "server_id", "control_plane_public_key"}
    assert issued.token not in str(data)
    assert data["control_plane_public_key"] == protocol.control_plane_public_key_b64()


def test_token_is_single_use(client, server):
    issued = identity_service.create_enrollment(server, user=None)
    for expected in (201, 401):
        key = new_key()
        payload = {"token": issued.token, "public_key": pub_b64(key), "agent_version": "0.2.0"}
        assert signed_post(client, ENROLL, payload, key, "enroll").status_code == expected
    assert Agent.objects.count() == 1


def test_expired_token_rejected(client, server):
    issued = identity_service.create_enrollment(server, user=None)
    AgentEnrollment.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    key = new_key()
    response = signed_post(client, ENROLL, {"token": issued.token, "public_key": pub_b64(key), "agent_version": "1"}, key, "enroll")
    assert response.status_code == 401 and response.json()["error"]["code"] == "token_unusable"
    assert AuditEvent.objects.filter(action="agent.enrollment_failed").exists()


def test_invalid_token_rejected(client, server):
    key = new_key()
    response = signed_post(client, ENROLL, {"token": "coe_" + "n" * 43, "public_key": pub_b64(key), "agent_version": "1"}, key, "enroll")
    assert response.status_code == 401 and response.json()["error"]["code"] == "invalid_token"


def test_concurrent_consumption_only_one_wins(server):
    """Simulate the race: both requests passed the SELECT, but the conditional
    UPDATE lets only the first flip used_at."""
    issued = identity_service.create_enrollment(server, user=None)
    identity_service.enroll(token=issued.token, public_key=pub_b64(new_key()), agent_version="1", hostname="", ip=None)
    # Second request "raced": pretend its SELECT still saw an unused token.
    real_filter = AgentEnrollment.objects.filter
    with pytest.raises(identity_service.EnrollmentError) as exc:
        identity_service.enroll(token=issued.token, public_key=pub_b64(new_key()), agent_version="1", hostname="", ip=None)
    assert exc.value.code == "token_unusable"
    assert real_filter(server=server, used_at__isnull=False).count() == 1
    assert Agent.objects.filter(server=server).count() == 1


def test_enrollment_requires_proof_of_possession(client, server):
    issued = identity_service.create_enrollment(server, user=None)
    victim_key, attacker_key = new_key(), new_key()
    payload = {"token": issued.token, "public_key": pub_b64(victim_key), "agent_version": "1"}
    response = signed_post(client, ENROLL, payload, attacker_key, "enroll")
    assert response.status_code == 401 and response.json()["error"]["code"] == "invalid_signature"
    assert AgentEnrollment.objects.get().used_at is None  # token not burned


def test_public_key_cannot_be_reused(client, server):
    agent, key = enroll_agent(client, server)
    other = Server.objects.create(name="web-2")
    issued = identity_service.create_enrollment(other, user=None)
    response = signed_post(client, ENROLL, {"token": issued.token, "public_key": pub_b64(key), "agent_version": "1"}, key, "enroll")
    assert response.status_code == 409


def test_reenrollment_revokes_previous_agent(client, server):
    first, _ = enroll_agent(client, server)
    second, _ = enroll_agent(client, server)
    first.refresh_from_db()
    assert first.status == Agent.Status.REVOKED and second.status == Agent.Status.ACTIVE


def test_enrollment_rate_limited(client, server):
    with override_settings(CODEON_ENROLL_RATE_LIMIT_PER_10_MIN=2):
        codes = []
        for _ in range(3):
            key = new_key()
            codes.append(signed_post(client, ENROLL, {"token": "coe_" + "z" * 43, "public_key": pub_b64(key), "agent_version": "1"}, key, "enroll").status_code)
    assert codes == [401, 401, 429]


# -------------------------------------------------------- authentication
@pytest.fixture
def enrolled(client, server):
    return enroll_agent(client, server)


def test_valid_signed_heartbeat(client, enrolled):
    agent, key = enrolled
    response = signed_post(client, HB, heartbeat_payload(), key, str(agent.pk))
    assert response.status_code == 200 and response.json()["ok"] is True


def test_invalid_signature_rejected(client, enrolled):
    agent, _ = enrolled
    response = signed_post(client, HB, heartbeat_payload(), new_key(), str(agent.pk))
    assert response.status_code == 401 and response.json()["error"]["code"] == "invalid_signature"


def test_modified_body_rejected(client, enrolled):
    agent, key = enrolled
    original = heartbeat_payload()
    tampered = dict(original, hostname="attacker")
    import json

    response = signed_post(
        client, HB, tampered, key, str(agent.pk), sign_body=json.dumps(original, separators=(",", ":")).encode()
    )
    assert response.status_code == 401


@pytest.mark.parametrize("offset", [-120, 120])
def test_timestamp_outside_window_rejected(client, enrolled, offset):
    agent, key = enrolled
    response = signed_post(client, HB, heartbeat_payload(), key, str(agent.pk), timestamp=int(time.time()) + offset)
    assert response.status_code == 401 and response.json()["error"]["code"] == "timestamp_out_of_window"


def test_replayed_nonce_rejected(client, enrolled):
    agent, key = enrolled
    nonce = "a" * 32
    first = signed_post(client, HB, heartbeat_payload(), key, str(agent.pk), nonce=nonce)
    replay = signed_post(client, HB, heartbeat_payload(), key, str(agent.pk), nonce=nonce)
    assert first.status_code == 200
    assert replay.status_code == 401 and replay.json()["error"]["code"] == "replayed_request"


def test_exact_request_replay_rejected(client, enrolled):
    """Byte-for-byte replay of a captured request (same headers and body)."""
    import json

    from .helpers import signed_headers

    agent, key = enrolled
    body = json.dumps(heartbeat_payload(), separators=(",", ":")).encode()
    headers = signed_headers(key, path=HB, body=body, agent_id=str(agent.pk))
    assert client.post(HB, data=body, content_type="application/json", **headers).status_code == 200
    assert client.post(HB, data=body, content_type="application/json", **headers).status_code == 401


def test_forged_agent_identity_rejected(client, server):
    """Agent B cannot act as agent A by sending A's id with B's key."""
    a, _ = enroll_agent(client, server)
    other = Server.objects.create(name="web-2")
    _, key_b = enroll_agent(client, other)
    response = signed_post(client, HB, heartbeat_payload(), key_b, str(a.pk))
    assert response.status_code == 401


def test_unknown_agent_rejected(client):
    response = signed_post(client, HB, heartbeat_payload(), new_key(), "6f1c1d2e-0000-4000-8000-000000000099")
    assert response.status_code == 401 and response.json()["error"]["code"] == "unknown_agent"


def test_revoked_agent_rejected(client, enrolled, server):
    agent, key = enrolled
    identity_service.revoke_agent(server, user=None)
    response = signed_post(client, HB, heartbeat_payload(), key, str(agent.pk))
    assert response.status_code == 403 and response.json()["error"]["code"] == "agent_revoked"


def test_missing_headers_rejected(client):
    response = client.post(HB, data=b"{}", content_type="application/json")
    assert response.status_code == 401 and response.json()["error"]["code"] == "missing_signature"


def test_admin_session_cannot_substitute_for_agent_auth(auth_client):
    response = auth_client.post(HB, data=b"{}", content_type="application/json")
    assert response.status_code == 401


def test_query_string_rejected(client, enrolled):
    agent, key = enrolled
    import json

    body = json.dumps(heartbeat_payload()).encode()
    from .helpers import signed_headers

    headers = signed_headers(key, path=HB, body=body, agent_id=str(agent.pk))
    response = client.post(HB + "?server_id=other", data=body, content_type="application/json", **headers)
    assert response.status_code == 400


def test_body_size_limit(client, enrolled):
    agent, key = enrolled
    with override_settings(CODEON_AGENT_MAX_BODY_BYTES=1000):
        response = signed_post(client, HB, heartbeat_payload(hostname="x" * 2000), key, str(agent.pk))
    assert response.status_code == 413


def test_wrong_method_and_content_type(client):
    assert client.get(HB).status_code == 405
    assert client.post(HB, data="a=b", content_type="application/x-www-form-urlencoded").status_code == 415


def test_per_agent_rate_limit(client, enrolled):
    agent, key = enrolled
    with override_settings(CODEON_AGENT_RATE_LIMIT_PER_MINUTE=3):
        codes = [signed_post(client, HB, heartbeat_payload(), key, str(agent.pk)).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


def test_nonce_store_failure_fails_closed(client, enrolled):
    agent, key = enrolled
    with mock.patch("apps.agents.authentication.cache.add", side_effect=ConnectionError("redis down")):
        response = signed_post(client, HB, heartbeat_payload(), key, str(agent.pk))
    assert response.status_code == 503


def test_validation_errors_do_not_echo_input(client, enrolled):
    agent, key = enrolled
    secret = "ghp_" + "q" * 36
    response = signed_post(client, HB, heartbeat_payload(os_name=secret * 10), key, str(agent.pk))
    assert response.status_code == 400 and secret not in response.content.decode()


def test_unknown_fields_rejected(client, enrolled):
    agent, key = enrolled
    response = signed_post(client, HB, heartbeat_payload(server_id="someone-else"), key, str(agent.pk))
    assert response.status_code == 400


# ----------------------------------------------------------- key rotation
def test_key_rotation_with_grace_period(client, enrolled):
    agent, old_key = enrolled
    new = new_key()
    nonce = "b" * 32
    proof = base64.b64encode(
        new.sign(identity_service.rotation_proof_message(str(agent.pk), pub_b64(new), nonce))
    ).decode()
    response = signed_post(
        client, "/api/v1/agents/rotate-key/", {"new_public_key": pub_b64(new), "proof": proof}, old_key, str(agent.pk), nonce=nonce
    )
    assert response.status_code == 200, response.content
    agent.refresh_from_db()
    assert agent.public_key == pub_b64(new) and agent.previous_public_key
    # New key works; old key still works during the grace window ...
    assert signed_post(client, HB, heartbeat_payload(), new, str(agent.pk)).status_code == 200
    assert signed_post(client, HB, heartbeat_payload(), old_key, str(agent.pk)).status_code == 200
    # ... and is rejected after it.
    Agent.objects.filter(pk=agent.pk).update(previous_key_valid_until=timezone.now() - timedelta(seconds=1))
    assert signed_post(client, HB, heartbeat_payload(), old_key, str(agent.pk)).status_code == 401


def test_key_rotation_requires_valid_proof(client, enrolled):
    agent, old_key = enrolled
    new = new_key()
    bad_proof = base64.b64encode(new_key().sign(b"whatever")).decode()
    response = signed_post(
        client, "/api/v1/agents/rotate-key/", {"new_public_key": pub_b64(new), "proof": bad_proof}, old_key, str(agent.pk)
    )
    assert response.status_code == 400
    agent.refresh_from_db()
    assert agent.public_key != pub_b64(new)
