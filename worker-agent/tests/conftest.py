from __future__ import annotations

import base64
import json
import time
import uuid
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from codeon_agent.config import AgentConfig
from codeon_agent.identity import Identity, IdentityStore
from codeon_agent.security import signing
from codeon_agent.security.verification import JOB_PREFIX, canonical_json

CP_URL = "https://cp.example.test"


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def config(state_dir: Path) -> AgentConfig:
    return AgentConfig(control_plane_url=CP_URL, state_dir=state_dir, base_backoff=2, max_backoff=60)


@pytest.fixture
def cp_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def identity(cp_key) -> Identity:
    now = time.time()
    return Identity(
        agent_id=str(uuid.uuid4()),
        server_id=str(uuid.uuid4()),
        server_name="web-1",
        control_plane_public_key=signing.public_key_b64(cp_key),
        private_key=signing.generate_private_key(),
        enrolled_at=now,
        key_created_at=now,
    )


@pytest.fixture
def store(state_dir: Path, identity: Identity) -> IdentityStore:
    s = IdentityStore(state_dir)
    s.save(identity)
    return s


def sign_job(cp_key: Ed25519PrivateKey, envelope: dict) -> dict:
    sig = base64.b64encode(cp_key.sign(JOB_PREFIX + canonical_json(envelope))).decode()
    return {"envelope": envelope, "signature": sig}


def make_envelope(identity: Identity, **overrides) -> dict:
    now = int(time.time())
    env = {
        "version": 1,
        "job_id": str(uuid.uuid4()),
        "job_type": "report_agent_status",
        "agent_id": identity.agent_id,
        "server_id": identity.server_id,
        "payload": {},
        "issued_at": now,
        "expires_at": now + 600,
        "timeout_seconds": 5,
        "attempt": 1,
        "idempotency_key": "k",
    }
    env.update(overrides)
    return env


def ok_response(data: dict | None = None, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"ok": True, "data": data or {}})


def err_response(code: str, status: int, message: str = "x") -> httpx.Response:
    return httpx.Response(status, json={"ok": False, "error": {"code": code, "message": message}})


def body_of(request: httpx.Request) -> dict:
    return json.loads(request.content.decode())
