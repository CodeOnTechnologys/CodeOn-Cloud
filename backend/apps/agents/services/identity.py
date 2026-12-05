"""Agent identity lifecycle: enrollment tokens, enrollment, revocation, key rotation."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpRequest
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.deployments.models import DeploymentJob
from apps.servers.models import Server

from .. import protocol
from ..models import Agent, AgentEnrollment, hash_token

TOKEN_PREFIX = "coe_"
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 24 * 3600
ROTATE_PREFIX = "CODEON-ROTATE-V1"


class EnrollmentError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def agent_label(agent: Agent) -> str:
    return f"agent:{agent.key_fingerprint[:12]}"


# ------------------------------------------------------------ enrollment
@dataclass(frozen=True)
class IssuedToken:
    enrollment: AgentEnrollment
    token: str  # plaintext — returned to the caller once, never stored


def create_enrollment(server: Server, *, user, ttl_seconds: int | None = None, request: HttpRequest | None = None) -> IssuedToken:
    """Issue a single-use token. Any previously unused tokens for the server are revoked."""
    ttl = ttl_seconds or settings.CODEON_ENROLLMENT_TOKEN_TTL_SECONDS
    ttl = max(MIN_TTL_SECONDS, min(int(ttl), MAX_TTL_SECONDS))
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)  # 256 bits from the OS CSPRNG
    now = timezone.now()
    with transaction.atomic():
        AgentEnrollment.objects.filter(server=server, used_at__isnull=True, revoked_at__isnull=True).update(
            revoked_at=now
        )
        enrollment = AgentEnrollment.objects.create(
            server=server,
            token_hash=hash_token(token),
            token_hint=token[-4:],
            created_by=user,
            expires_at=now + timedelta(seconds=ttl),
        )
    record_event(
        "agent.enrollment_token_created",
        request=request,
        actor=user,
        target=server,
        metadata={"token_hint": enrollment.token_hint, "ttl_seconds": ttl},
    )
    return IssuedToken(enrollment, token)


def enroll(
    *, token: str, public_key: str, agent_version: str, hostname: str, ip: str | None
) -> Agent:
    """Consume ``token`` atomically and register ``public_key`` for its server.

    The caller must already have verified proof-of-possession of the private
    key (the enrollment request is signed with it). Raises EnrollmentError.
    """
    now = timezone.now()
    fingerprint = protocol.public_key_fingerprint(public_key)
    with transaction.atomic():
        enrollment = (
            AgentEnrollment.objects.select_for_update().select_related("server").filter(token_hash=hash_token(token)).first()
        )
        if enrollment is None:
            raise EnrollmentError("invalid_token", "Enrollment token is invalid.", 401)
        # Conditional UPDATE is the single-use guarantee: even without row
        # locks (SQLite) only one concurrent request can flip used_at.
        consumed = AgentEnrollment.objects.filter(
            pk=enrollment.pk, used_at__isnull=True, revoked_at__isnull=True, expires_at__gt=now
        ).update(used_at=now, used_from_ip=ip)
        if consumed != 1:
            raise EnrollmentError("token_unusable", "Enrollment token is expired, revoked or already used.", 401)
        if Agent.objects.filter(key_fingerprint=fingerprint).exists():
            raise EnrollmentError("key_reused", "This public key is already registered. Generate a new key.", 409)

        server = Server.objects.select_for_update().get(pk=enrollment.server_id)
        Agent.objects.filter(server=server, status=Agent.Status.ACTIVE).update(
            status=Agent.Status.REVOKED, revoked_at=now, revoked_reason="Superseded by re-enrollment"
        )
        try:
            agent = Agent.objects.create(
                server=server,
                public_key=public_key,
                key_fingerprint=fingerprint,
                version=agent_version,
                enrolled_at=now,
                enrolled_from_ip=ip,
                last_seen_at=now,
                last_seen_ip=ip,
            )
        except IntegrityError as exc:  # concurrent enrollment for the same server
            raise EnrollmentError("conflict", "Concurrent enrollment detected; retry.", 409) from exc
        AgentEnrollment.objects.filter(pk=enrollment.pk).update(agent=agent)

        server.status = Server.Status.OFFLINE  # enrolled; online only after the first verified heartbeat
        server.status_message = ""
        if hostname and not server.reported_hostname:
            server.reported_hostname = hostname
        server.save(update_fields=["status", "status_message", "reported_hostname", "updated_at"])

        record_event(
            "agent.enrolled",
            actor_type=AuditEvent.ActorType.AGENT,
            actor_label=agent_label(agent),
            target=server,
            metadata={"agent_id": str(agent.pk), "version": agent_version, "ip": ip or ""},
        )
    return agent


# ------------------------------------------------------------ revocation
def revoke_agent(server: Server, *, user, reason: str = "", request: HttpRequest | None = None) -> int:
    """Revoke every active agent of ``server`` and cancel its outstanding jobs."""
    now = timezone.now()
    reason = (reason or "Revoked by administrator")[:200]
    with transaction.atomic():
        revoked = Agent.objects.filter(server=server, status=Agent.Status.ACTIVE).update(
            status=Agent.Status.REVOKED, revoked_at=now, revoked_reason=reason
        )
        AgentEnrollment.objects.filter(server=server, used_at__isnull=True, revoked_at__isnull=True).update(
            revoked_at=now
        )
        DeploymentJob.objects.filter(
            server=server, status__in=[DeploymentJob.Status.PENDING, DeploymentJob.Status.CLAIMED, DeploymentJob.Status.RUNNING]
        ).update(status=DeploymentJob.Status.CANCELLED, completed_at=now, error_message="Agent revoked")
        Server.objects.filter(pk=server.pk).update(
            status=Server.Status.PENDING_ENROLLMENT, status_message="Agent revoked", updated_at=now
        )
    server.refresh_from_db()
    record_event("agent.revoked", request=request, actor=user, target=server, metadata={"reason": reason, "count": revoked})
    return revoked


# ---------------------------------------------------------- key rotation
def rotation_proof_message(agent_id: str, new_public_key: str, nonce: str) -> bytes:
    return "\n".join([ROTATE_PREFIX, agent_id, new_public_key, nonce]).encode("utf-8")


def rotate_key(agent: Agent, *, new_public_key: str, proof: str, nonce: str) -> Agent:
    """Replace the agent's key. The request itself is signed by the current key
    (authenticated upstream); ``proof`` shows possession of the new key."""
    message = rotation_proof_message(str(agent.pk), new_public_key, nonce)
    if not protocol.verify_signature(new_public_key, message, proof):
        raise EnrollmentError("invalid_proof", "Proof of possession for the new key is invalid.", 400)
    fingerprint = protocol.public_key_fingerprint(new_public_key)
    if Agent.objects.filter(key_fingerprint=fingerprint).exclude(pk=agent.pk).exists() or fingerprint == agent.key_fingerprint:
        raise EnrollmentError("key_reused", "The new key must be unique.", 409)
    now = timezone.now()
    grace = timedelta(seconds=settings.CODEON_AGENT_KEY_ROTATION_GRACE_SECONDS)
    with transaction.atomic():
        locked = Agent.objects.select_for_update().get(pk=agent.pk)
        locked.previous_public_key = locked.public_key
        locked.previous_key_valid_until = now + grace
        locked.public_key = new_public_key
        locked.key_fingerprint = fingerprint
        locked.key_rotated_at = now
        locked.save(
            update_fields=[
                "previous_public_key", "previous_key_valid_until", "public_key",
                "key_fingerprint", "key_rotated_at", "updated_at",
            ]
        )
    record_event(
        "agent.key_rotated",
        actor_type=AuditEvent.ActorType.AGENT,
        actor_label=agent_label(locked),
        target=locked.server,
        metadata={"agent_id": str(locked.pk)},
    )
    return locked
