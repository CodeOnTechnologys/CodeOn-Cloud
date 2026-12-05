"""Helpers for agent API tests: real Ed25519 keys, real signatures."""

from __future__ import annotations

import base64
import json
import secrets
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from apps.agents import protocol
from apps.agents.models import Agent
from apps.agents.services import identity as identity_service


def new_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def pub_b64(key: Ed25519PrivateKey) -> str:
    return base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()


def signed_headers(key, *, path: str, body: bytes, agent_id: str, timestamp=None, nonce=None, method="POST") -> dict:
    timestamp = int(time.time()) if timestamp is None else timestamp
    nonce = nonce or secrets.token_hex(16)
    sig = base64.b64encode(key.sign(protocol.canonical_request(method, path, timestamp, nonce, body, agent_id))).decode()
    return {
        "HTTP_X_CODEON_AGENT_ID": agent_id,
        "HTTP_X_CODEON_TIMESTAMP": str(timestamp),
        "HTTP_X_CODEON_NONCE": nonce,
        "HTTP_X_CODEON_SIGNATURE": sig,
    }


def signed_post(client, path: str, payload, key, agent_id: str, *, body: bytes | None = None, sign_body: bytes | None = None, **kw):
    """POST ``payload`` signed with ``key``. ``sign_body`` lets a test sign
    different bytes than it sends (tampering)."""
    raw = body if body is not None else json.dumps(payload, separators=(",", ":")).encode()
    headers = signed_headers(key, path=path, body=sign_body if sign_body is not None else raw, agent_id=agent_id, **kw)
    return client.post(path, data=raw, content_type="application/json", **headers)


def enroll_agent(client, server, user=None) -> tuple[Agent, Ed25519PrivateKey]:
    issued = identity_service.create_enrollment(server, user=user)
    key = new_key()
    payload = {"token": issued.token, "public_key": pub_b64(key), "agent_version": "0.2.0", "hostname": "vps-1"}
    response = signed_post(client, "/api/v1/agents/enroll/", payload, key, "enroll")
    assert response.status_code == 201, response.content
    return Agent.objects.get(pk=response.json()["data"]["agent_id"]), key


def heartbeat_payload(**overrides) -> dict:
    data = {
        "timestamp": int(time.time()),
        "agent_version": "0.2.0",
        "hostname": "vps-1",
        "os_name": "Ubuntu",
        "os_version": "24.04",
        "kernel_version": "6.8.0",
        "architecture": "x86_64",
        "python_version": "3.12.3",
        "cpu_count": 4,
        "memory_total_bytes": 8 * 1024**3,
        "disk_total_bytes": 80 * 1024**3,
        "boot_time": int(time.time()) - 3600,
        "uptime_seconds": 3600,
        "runtimes": {"python3": "3.12.3", "node": "20.11.1"},
        "docker": {"available": True, "version": "27.3.1"},
        "podman": {"available": False, "version": ""},
        "network_interfaces": [{"name": "eth0", "addresses": ["203.0.113.10"], "is_up": True, "speed_mbps": 1000}],
    }
    data.update(overrides)
    return data


def metric_sample(**overrides) -> dict:
    data = {
        "timestamp": int(time.time()),
        "cpu_percent": 12.5,
        "cpu_count": 4,
        "load_1": 0.5,
        "load_5": 0.4,
        "load_15": 0.3,
        "memory_total_bytes": 8 * 1024**3,
        "memory_used_bytes": 2 * 1024**3,
        "memory_available_bytes": 6 * 1024**3,
        "memory_percent": 25.0,
        "disk_total_bytes": 80 * 1024**3,
        "disk_used_bytes": 20 * 1024**3,
        "disk_free_bytes": 60 * 1024**3,
        "disk_percent": 25.0,
        "net_bytes_sent_total": 1000,
        "net_bytes_recv_total": 2000,
        "net_sent_bytes_per_sec": 10.0,
        "net_recv_bytes_per_sec": 20.0,
        "uptime_seconds": 3600,
        "process_count": 120,
    }
    data.update(overrides)
    return data
