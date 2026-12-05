"""Verification of signed agent requests.

Order of checks (cheapest first; nonce is recorded only *after* the
signature verifies, so an attacker cannot burn legitimate nonces):

1. Required headers present and well-formed; no query string.
2. Timestamp within ±CODEON_AGENT_MAX_CLOCK_SKEW_SECONDS.
3. Agent exists and is active (revoked → 403).
4. Ed25519 signature valid for the current key, or the previous key
   during the post-rotation grace window.
5. Nonce never seen before for this agent (atomic cache ``add``; Redis in
   production). If the cache is unavailable the request is rejected.

Session cookies are never consulted: agent endpoints authenticate only via
these headers.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass

from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest
from django.utils import timezone

from . import protocol
from .models import Agent

logger = logging.getLogger("codeon.agents.auth")


@dataclass
class AgentAuthError(Exception):
    code: str
    message: str
    status: int = 401

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def _header(request: HttpRequest, name: str) -> str:
    return request.headers.get(name, "").strip()


@dataclass(frozen=True)
class SignedHeaders:
    agent_id: str
    timestamp: int
    nonce: str
    signature: str


def parse_signed_headers(request: HttpRequest, *, require_agent_id: bool = True) -> SignedHeaders:
    if request.META.get("QUERY_STRING"):
        raise AgentAuthError("invalid_request", "Query strings are not allowed on agent endpoints.", 400)
    raw_ts = _header(request, protocol.HEADER_TIMESTAMP)
    nonce = _header(request, protocol.HEADER_NONCE)
    signature = _header(request, protocol.HEADER_SIGNATURE)
    agent_id = _header(request, protocol.HEADER_AGENT_ID)
    if not (raw_ts and nonce and signature) or (require_agent_id and not agent_id):
        raise AgentAuthError("missing_signature", "Signed request headers are missing.")
    if not protocol.TIMESTAMP_RE.match(raw_ts):
        raise AgentAuthError("invalid_timestamp", "Timestamp is malformed.")
    if not protocol.NONCE_RE.match(nonce):
        raise AgentAuthError("invalid_nonce", "Nonce must be 32 lower-case hex characters.")
    if len(signature) > 128:
        raise AgentAuthError("invalid_signature", "Signature is malformed.")
    if require_agent_id:
        try:
            agent_id = str(uuid.UUID(agent_id))
        except ValueError as exc:
            raise AgentAuthError("invalid_agent_id", "Agent ID is malformed.") from exc
    timestamp = int(raw_ts)
    skew = settings.CODEON_AGENT_MAX_CLOCK_SKEW_SECONDS
    if abs(time.time() - timestamp) > skew:
        raise AgentAuthError("timestamp_out_of_window", f"Request timestamp is outside the ±{skew}s window.")
    return SignedHeaders(agent_id, timestamp, nonce, signature)


def consume_nonce(scope: str, nonce: str) -> None:
    """Record a nonce exactly once. Fail closed if the cache is unavailable."""
    ttl = settings.CODEON_AGENT_MAX_CLOCK_SKEW_SECONDS * 2 + 10
    try:
        fresh = cache.add(f"agent-nonce:{scope}:{nonce}", 1, ttl)
    except Exception as exc:  # noqa: BLE001
        logger.error("nonce store unavailable; rejecting agent request")
        raise AgentAuthError("auth_unavailable", "Authentication backend unavailable.", 503) from exc
    if not fresh:
        raise AgentAuthError("replayed_request", "Nonce has already been used.")


def verify_request_signature(public_key_b64: str, request: HttpRequest, headers: SignedHeaders) -> bool:
    message = protocol.canonical_request(
        request.method, request.path, headers.timestamp, headers.nonce, request.body, headers.agent_id
    )
    return protocol.verify_signature(public_key_b64, message, headers.signature)


def authenticate_agent(request: HttpRequest) -> Agent:
    headers = parse_signed_headers(request)
    agent = Agent.objects.select_related("server").filter(pk=headers.agent_id).first()
    if agent is None:
        raise AgentAuthError("unknown_agent", "Agent is not enrolled.")
    if agent.status != Agent.Status.ACTIVE:
        raise AgentAuthError("agent_revoked", "Agent access has been revoked. Re-enroll the agent.", 403)

    ok = verify_request_signature(agent.public_key, request, headers)
    if not ok and agent.previous_public_key and agent.previous_key_valid_until:
        if agent.previous_key_valid_until > timezone.now():
            ok = verify_request_signature(agent.previous_public_key, request, headers)
    if not ok:
        raise AgentAuthError("invalid_signature", "Request signature verification failed.")

    consume_nonce(agent.pk.hex, headers.nonce)
    request.codeon_nonce = headers.nonce  # type: ignore[attr-defined]
    return agent


def check_rate_limit(scope: str, limit: int, window_seconds: int) -> None:
    bucket = int(time.time() // window_seconds)
    key = f"agent-rate:{scope}:{bucket}"
    try:
        if cache.add(key, 1, window_seconds + 5):
            return
        count = cache.incr(key)
    except ValueError:
        return  # key expired between add and incr: treat as first hit
    except Exception as exc:  # noqa: BLE001
        raise AgentAuthError("auth_unavailable", "Rate limiter unavailable.", 503) from exc
    if count > limit:
        raise AgentAuthError("rate_limited", "Too many requests.", 429)
