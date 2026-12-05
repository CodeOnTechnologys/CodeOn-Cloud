from __future__ import annotations

import io
import json
import logging

import httpx
import pytest

from codeon_agent.client import (
    AuthError,
    ControlPlaneClient,
    ProtocolError,
    RevokedError,
    TransientError,
)
from codeon_agent.enrollment import AlreadyEnrolledError, enroll
from codeon_agent.identity import IdentityStore
from codeon_agent.security import signing

from .conftest import CP_URL, body_of, err_response, ok_response

TOKEN = "coe_" + "x" * 43


def _client(config, store=None, handler=None):
    return ControlPlaneClient(config, store, transport=httpx.MockTransport(handler))


def test_enrollment_generates_key_locally_and_persists(config, cp_key):
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        seen["headers"] = dict(request.headers)
        seen["body"] = body_of(request)
        return ok_response(
            {
                "agent_id": "6f1c1d2e-0000-4000-8000-000000000001",
                "server_id": "6f1c1d2e-0000-4000-8000-000000000002",
                "server_name": "web-1",
                "control_plane_public_key": signing.public_key_b64(cp_key),
            },
            201,
        )

    store = IdentityStore(config.state_dir)
    identity = enroll(_client(config, store, handler), store, TOKEN)
    assert seen["path"] == "/api/v1/agents/enroll/"
    assert seen["headers"]["x-codeon-agent-id"] == "enroll"
    # The request carries the public key; the private key never leaves the machine.
    assert seen["body"]["public_key"] == signing.public_key_b64(identity.private_key)
    assert "PRIVATE" not in json.dumps(seen["body"])
    # Proof of possession: signature verifies with the submitted public key.
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    import base64

    pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(seen["body"]["public_key"]))
    message = signing.canonical_request(
        "POST", "/api/v1/agents/enroll/", int(seen["headers"]["x-codeon-timestamp"]),
        seen["headers"]["x-codeon-nonce"], json.dumps(seen["body"], separators=(",", ":")).encode(), "enroll",
    )
    pub.verify(base64.b64decode(seen["headers"]["x-codeon-signature"]), message)
    assert store.load().agent_id == identity.agent_id


def test_enrollment_refuses_to_overwrite_identity(config, store):
    with pytest.raises(AlreadyEnrolledError):
        enroll(_client(config, store, lambda r: ok_response()), store, TOKEN)


def test_enrollment_rejects_malformed_token(config, tmp_path):
    store = IdentityStore(tmp_path / "s")
    with pytest.raises(ValueError):
        enroll(_client(config, store, lambda r: ok_response()), store, "bad token; rm -rf /")


def test_failed_enrollment_leaves_no_identity(config, tmp_path):
    store = IdentityStore(tmp_path / "s")
    with pytest.raises(ProtocolError):
        enroll(_client(config, store, lambda r: err_response("token_unusable", 400)), store, TOKEN)
    assert not store.exists()


def test_token_is_never_logged(config, tmp_path, caplog, cp_key):
    caplog.set_level(logging.DEBUG)
    store = IdentityStore(tmp_path / "s")

    def handler(request):
        return ok_response({"agent_id": "a" * 8, "server_id": "b", "control_plane_public_key": signing.public_key_b64(cp_key)}, 201)

    enroll(_client(config, store, handler), store, TOKEN)
    assert TOKEN not in caplog.text


def test_signed_request_headers(config, store, identity):
    captured = {}

    def handler(request):
        captured.update(dict(request.headers))
        captured["body"] = request.content
        return ok_response({"heartbeat_interval": 30})

    client = _client(config, store, handler)
    client.heartbeat({"x": 1})
    assert captured["x-codeon-agent-id"] == identity.agent_id
    message = signing.canonical_request(
        "POST", "/api/v1/agents/heartbeat/", int(captured["x-codeon-timestamp"]),
        captured["x-codeon-nonce"], captured["body"], identity.agent_id,
    )
    import base64

    identity.private_key.public_key().verify(base64.b64decode(captured["x-codeon-signature"]), message)


def test_base_path_is_included_in_signature(state_dir, store, identity):
    from codeon_agent.config import AgentConfig

    config = AgentConfig(control_plane_url=CP_URL + "/codeon", state_dir=state_dir)
    seen = {}
    client = _client(config, store, lambda r: (seen.setdefault("path", r.url.path), ok_response())[1])
    client.heartbeat({})
    assert seen["path"] == "/codeon/api/v1/agents/heartbeat/"


@pytest.mark.parametrize(
    "response,exc",
    [
        (err_response("agent_revoked", 403), RevokedError),
        (err_response("invalid_signature", 401), AuthError),
        (err_response("rate_limited", 429), TransientError),
        (httpx.Response(502, text="bad gateway"), TransientError),
        (err_response("validation_error", 400), ProtocolError),
        (httpx.Response(302, headers={"Location": "http://evil"}), ProtocolError),
    ],
)
def test_error_mapping(config, store, response, exc):
    with pytest.raises(exc):
        _client(config, store, lambda r: response).heartbeat({})


def test_network_failure_is_transient(config, store):
    def handler(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(TransientError):
        _client(config, store, handler).heartbeat({})


def test_pending_key_fallback_after_lost_rotation_response(config, store, identity):
    """If the server accepted a rotation but the response was lost, requests
    signed with the old key fail; the client retries with the pending key and
    promotes it."""
    new_key = signing.generate_private_key()
    store.save_pending(new_key)
    expected = signing.public_key_b64(new_key)

    def handler(request):
        import base64

        message = signing.canonical_request(
            "POST", request.url.path, int(request.headers["x-codeon-timestamp"]),
            request.headers["x-codeon-nonce"], request.content, identity.agent_id,
        )
        try:
            new_key.public_key().verify(base64.b64decode(request.headers["x-codeon-signature"]), message)
        except Exception:  # noqa: BLE001
            return err_response("invalid_signature", 401)
        return ok_response()

    client = _client(config, store, handler)
    client.heartbeat({})
    assert signing.public_key_b64(store.load().private_key) == expected
    assert not store.pending_path.exists()


def test_cli_never_accepts_token_argument():
    from codeon_agent.main import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(["enroll", "--token", TOKEN])


def test_cli_reads_token_from_stdin(monkeypatch, config, tmp_path, cp_key):
    from codeon_agent import main as main_mod

    captured = {}

    def fake_enroll(client, store, token, force=False):
        captured["token"] = token
        raise ValueError("stop here")

    monkeypatch.setattr(main_mod, "enroll", fake_enroll)
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    args = main_mod.build_parser().parse_args(["enroll"])
    assert main_mod.cmd_enroll(args, config) == 1
    assert captured["token"] == TOKEN
