"""HTTPS client for the Control Plane agent API (v1).

* Every request after enrollment is signed with the agent key.
* Errors are mapped to typed exceptions so the scheduler can decide between
  backing off (transient), stopping (revoked) and logging (protocol).
* Redirects are never followed (a redirect could downgrade to HTTP or point
  elsewhere); TLS verification is always on.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import __version__
from .config import AgentConfig
from .identity import Identity, IdentityStore
from .security import signing

logger = logging.getLogger("codeon_agent.client")

API_PREFIX = "/api/v1/agents/"


class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status


class TransientError(ApiError):
    """Network failure, timeout, 5xx or 429 — retry with backoff."""


class AuthError(ApiError):
    """401 — signature/timestamp/nonce rejected (e.g. clock skew)."""


class RevokedError(ApiError):
    """403 agent_revoked — stop and require re-enrollment."""


class ProtocolError(ApiError):
    """Other 4xx — the request itself was invalid; retrying will not help."""


class ControlPlaneClient:
    def __init__(
        self,
        config: AgentConfig,
        store: IdentityStore | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self._base = config.control_plane_url.rstrip("/")
        self._base_path = urlparse(self._base).path.rstrip("/")
        self._http = httpx.Client(
            timeout=config.request_timeout,
            verify=str(config.ca_bundle) if config.ca_bundle else True,
            follow_redirects=False,
            transport=transport,
            headers={"User-Agent": f"codeon-agent/{__version__}", "Accept": "application/json"},
        )
        self.identity: Identity | None = None

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------ helpers
    def _path(self, endpoint: str) -> str:
        return f"{self._base_path}{API_PREFIX}{endpoint}"

    def _send(self, endpoint: str, payload: dict[str, Any], key: Ed25519PrivateKey, agent_id: str) -> dict[str, Any]:
        path = self._path(endpoint)
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = signing.signed_headers(key, method="POST", path=path, body=body, agent_id=agent_id)
        headers["Content-Type"] = "application/json"
        try:
            response = self._http.post(self._base + path[len(self._base_path):], content=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise TransientError("timeout", f"Request to {endpoint} timed out") from exc
        except httpx.TransportError as exc:
            raise TransientError("network_error", f"{type(exc).__name__}: {exc}") from exc
        return self._parse(endpoint, response)

    @staticmethod
    def _parse(endpoint: str, response: httpx.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError:
            body = None
        if 200 <= response.status_code < 300 and isinstance(body, dict) and body.get("ok") is True:
            data = body.get("data")
            return data if isinstance(data, dict) else {}
        err = body.get("error", {}) if isinstance(body, dict) else {}
        code = str(err.get("code") or f"http_{response.status_code}")[:64]
        message = str(err.get("message") or response.reason_phrase or "Unexpected response")[:300]
        status = response.status_code
        if 300 <= status < 400:
            raise ProtocolError("unexpected_redirect", "Control Plane responded with a redirect; check control_plane_url", status)
        if status == 403 and code == "agent_revoked":
            raise RevokedError(code, message, status)
        if status == 401:
            raise AuthError(code, message, status)
        if status == 429 or status >= 500 or (200 <= status < 300):
            raise TransientError(code, message, status)
        raise ProtocolError(code, message, status)

    # ---------------------------------------------------------- endpoints
    def enroll(self, *, token: str, private_key: Ed25519PrivateKey, hostname: str) -> dict[str, Any]:
        payload = {
            "token": token,
            "public_key": signing.public_key_b64(private_key),
            "agent_version": __version__,
            "hostname": hostname[:253],
        }
        return self._send("enroll/", payload, private_key, signing.ENROLL_AGENT_ID)

    def _identity(self) -> Identity:
        if self.identity is None:
            if self.store is None:
                raise RuntimeError("No identity available")
            self.identity = self.store.load()
        return self.identity

    def post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        identity = self._identity()
        try:
            return self._send(endpoint, payload, identity.private_key, identity.agent_id)
        except AuthError as exc:
            # A key rotation may have succeeded server-side while we lost the
            # response: the pending key is then the one the server expects.
            if exc.code == "invalid_signature" and identity.pending_private_key is not None and self.store:
                logger.warning("signature rejected; trying pending rotated key")
                result = self._send(endpoint, payload, identity.pending_private_key, identity.agent_id)
                self.store.promote_pending(identity)
                logger.info("pending key promoted after server confirmation")
                return result
            raise

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.post("heartbeat/", payload)

    def send_metrics(self, samples: list[dict[str, Any]]) -> dict[str, Any]:
        return self.post("metrics/", {"samples": samples})

    def report_status(self, state: str, message: str = "") -> dict[str, Any]:
        return self.post("status/", {"state": state, "message": message[:300]})

    def poll_jobs(self, max_jobs: int = 5) -> list[dict[str, Any]]:
        return list(self.post("jobs/poll/", {"max_jobs": max_jobs}).get("jobs", []))

    def submit_result(self, job_id: str, result: dict[str, Any]) -> dict[str, Any]:
        return self.post(f"jobs/{job_id}/result/", result)

    def ship_logs(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        return self.post("logs/", {"entries": entries})

    def rotate_key(self, new_key: Ed25519PrivateKey) -> dict[str, Any]:
        """Signed by the current key; ``proof`` binds the new key to this request's nonce."""
        identity = self._identity()
        path = self._path("rotate-key/")
        nonce = signing.new_nonce()
        payload = {
            "new_public_key": signing.public_key_b64(new_key),
            "proof": signing.rotation_proof(new_key, identity.agent_id, nonce),
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = signing.signed_headers(
            identity.private_key, method="POST", path=path, body=body, agent_id=identity.agent_id, nonce=nonce
        )
        headers["Content-Type"] = "application/json"
        try:
            response = self._http.post(self._base + path[len(self._base_path):], content=body, headers=headers)
        except httpx.TransportError as exc:
            raise TransientError("network_error", str(exc)) from exc
        return self._parse("rotate-key/", response)
