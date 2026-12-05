"""Typed agent jobs: creation, claiming (signed envelopes), results, reaping.

Only job types listed in ``PAYLOAD_SCHEMAS`` can be dispatched in Phase 2.
Deployment job types exist in the model but are refused here until their
adapters ship (Phase 3). There is no "run command" job type at all.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Annotated, Any

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.core.redaction import redact
from apps.deployments.models import DeploymentJob
from apps.servers.models import Server

from .. import protocol
from ..models import Agent

logger = logging.getLogger("codeon.agents.jobs")

JT = DeploymentJob.JobType
ST = DeploymentJob.Status
TERMINAL = {ST.SUCCEEDED, ST.FAILED, ST.EXPIRED, ST.CANCELLED}
REAP_GRACE = timedelta(seconds=60)


class JobError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


# ------------------------------------------------------------ payloads
class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmptyPayload(_Payload):
    pass


class HealthCheckPayload(_Payload):
    """Without ``url`` the agent runs self-checks (state dir, disk, clock).
    With ``url`` it probes a service *on the agent's own host* only."""

    url: Annotated[str, Field(max_length=300)] | None = None
    expected_status: Annotated[int, Field(ge=100, le=599)] = 200
    timeout_seconds: Annotated[int, Field(ge=1, le=30)] = 5

    @field_validator("url")
    @classmethod
    def _local_only(cls, value: str | None) -> str | None:
        if value is None:
            return value
        from urllib.parse import urlparse

        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("Health check URL must target http(s)://127.0.0.1, localhost or [::1].")
        if parsed.username or parsed.password:
            raise ValueError("Credentials are not allowed in health check URLs.")
        return value


DIAGNOSTIC_SCHEMAS: dict[str, type[BaseModel]] = {
    JT.COLLECT_METRICS: EmptyPayload,
    JT.HEALTH_CHECK: HealthCheckPayload,
    JT.REPORT_AGENT_STATUS: EmptyPayload,
    JT.RUNTIME_DETECTION: EmptyPayload,
}
DIAGNOSTIC_JOB_TYPES = list(DIAGNOSTIC_SCHEMAS)


def _deployment_schemas() -> dict[str, type[BaseModel]]:
    from apps.deployments.payloads import AppActionPayload, CleanupPayload, DeployPayload, RollbackPayload

    return {
        JT.DEPLOY_NATIVE: DeployPayload,
        JT.DEPLOY_DOCKER: DeployPayload,
        JT.DEPLOY_PODMAN: DeployPayload,
        JT.ROLLBACK_DEPLOYMENT: RollbackPayload,
        JT.START_APPLICATION: AppActionPayload,
        JT.STOP_APPLICATION: AppActionPayload,
        JT.RESTART_APPLICATION: AppActionPayload,
        JT.CLEANUP_RELEASE: CleanupPayload,
    }


# Every dispatchable job type and its strict payload schema. Anything not
# listed here (e.g. clone/build as standalone jobs) can never reach an agent.
PAYLOAD_SCHEMAS: dict[str, type[BaseModel]] = {**DIAGNOSTIC_SCHEMAS, **_deployment_schemas()}
DEPLOY_SECRET_JOB_TYPES = {JT.DEPLOY_NATIVE, JT.DEPLOY_DOCKER, JT.DEPLOY_PODMAN}


# ------------------------------------------------------------ creation
def create_job(
    server: Server,
    job_type: str,
    payload: dict[str, Any] | None = None,
    *,
    user=None,
    ttl_seconds: int = 600,
    timeout_seconds: int = 120,
    max_attempts: int = 2,
    idempotency_key: str | None = None,
    request=None,
    deployment=None,
    audit: bool = True,
) -> DeploymentJob:
    schema = PAYLOAD_SCHEMAS.get(job_type)
    if schema is None:
        raise JobError("job_type_not_allowed", f"Job type {job_type!r} is not dispatchable.")
    if not Agent.objects.filter(server=server, status=Agent.Status.ACTIVE).exists():
        raise JobError("no_agent", "This server has no enrolled agent.", 409)
    try:
        model = schema.model_validate(payload or {})
    except ValidationError as exc:
        raise JobError("invalid_payload", "; ".join(e["msg"] for e in exc.errors())) from exc
    # Diagnostic payloads drop None; deployment payloads keep explicit nulls
    # (the agent's strict schema expects every field).
    clean = model.model_dump(exclude_none=job_type in DIAGNOSTIC_SCHEMAS)
    job = DeploymentJob.objects.create(
        server=server,
        deployment=deployment,
        job_type=job_type,
        payload=clean,
        idempotency_key=idempotency_key or f"{job_type}:{uuid.uuid4()}",
        expires_at=timezone.now() + timedelta(seconds=ttl_seconds),
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
        created_by=user,
    )
    if audit:
        record_event("job.created", request=request, actor=user, target=server, metadata={"job_id": str(job.pk), "type": job_type})
    return job


# ---------------------------------------------------------- dispatching
def expire_pending(server_id=None) -> int:
    qs = DeploymentJob.objects.filter(status=ST.PENDING, expires_at__lte=timezone.now())
    if server_id is not None:
        qs = qs.filter(server_id=server_id)
    return qs.update(status=ST.EXPIRED, completed_at=timezone.now(), error_message="Expired before an agent claimed it")


def build_envelope(job: DeploymentJob, agent: Agent) -> dict[str, Any]:
    payload = dict(job.payload)
    if job.job_type in DEPLOY_SECRET_JOB_TYPES and job.deployment_id:
        # Secrets are resolved now, travel only inside this signed envelope
        # (over TLS), and are never written to the job row or any log.
        from apps.deployments.services import deploy_secrets

        payload["secrets"] = deploy_secrets(job)
    return {
        "version": 1,
        "job_id": str(job.pk),
        "job_type": job.job_type,
        "agent_id": str(agent.pk),
        "server_id": str(job.server_id),
        "payload": payload,
        "issued_at": int(timezone.now().timestamp()),
        "expires_at": int(job.expires_at.timestamp()),
        "timeout_seconds": job.timeout_seconds,
        "attempt": job.attempts,
        "idempotency_key": job.idempotency_key,
    }


def claim_jobs(agent: Agent, max_jobs: int) -> list[dict[str, Any]]:
    """Atomically claim up to ``max_jobs`` pending jobs and return signed envelopes."""
    expire_pending(agent.server_id)
    claimed: list[dict[str, Any]] = []
    candidates = DeploymentJob.objects.filter(
        server_id=agent.server_id, status=ST.PENDING, job_type__in=list(PAYLOAD_SCHEMAS)
    ).order_by("-priority", "created_at")[: max_jobs * 2]
    now = timezone.now()
    for job in candidates:
        if len(claimed) >= max_jobs:
            break
        won = DeploymentJob.objects.filter(pk=job.pk, status=ST.PENDING, expires_at__gt=now).update(
            status=ST.CLAIMED, claimed_by=agent, claimed_at=now, attempts=F("attempts") + 1
        )
        if not won:
            continue  # claimed concurrently or just expired
        job.refresh_from_db()
        envelope = build_envelope(job, agent)
        claimed.append({"envelope": envelope, "signature": protocol.sign_envelope(envelope)})
    return claimed


def _redact_tree(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "[truncated]"
    if isinstance(value, str):
        return redact(value)[:4000]
    if isinstance(value, dict):
        return {str(k)[:100]: _redact_tree(v, depth + 1) for k, v in list(value.items())[:100]}
    if isinstance(value, list):
        return [_redact_tree(v, depth + 1) for v in value[:200]]
    return value


def record_result(agent: Agent, job_id: str, data, *, agent_label: str) -> tuple[DeploymentJob, bool]:
    """Apply a job result. Returns (job, duplicate). Re-submitting a result
    for a finished job is a harmless no-op (idempotent)."""
    try:
        job_uuid = uuid.UUID(job_id)
    except ValueError as exc:
        raise JobError("not_found", "Job not found.", 404) from exc
    with transaction.atomic():
        job = DeploymentJob.objects.select_for_update().filter(pk=job_uuid, server_id=agent.server_id).first()
        if job is None:
            raise JobError("not_found", "Job not found.", 404)
        if job.status in TERMINAL:
            return job, True
        if job.claimed_by_id != agent.pk:
            raise JobError("not_claimed", "Job is not claimed by this agent.", 409)
        now = timezone.now()
        job.result = _redact_tree(data.result)
        job.error_message = redact(data.error)[:4000]
        if data.status == "succeeded":
            job.status = ST.SUCCEEDED
            job.completed_at = now
        elif job.attempts < job.max_attempts and job.expires_at > now:
            job.status = ST.PENDING  # retry
            job.claimed_by = None
            job.claimed_at = None
        else:
            job.status = ST.FAILED
            job.completed_at = now
        job.save()
    if job.status == ST.SUCCEEDED:
        _apply_side_effects(agent, job)
    if job.status in (ST.SUCCEEDED, ST.FAILED) and job.job_type not in DIAGNOSTIC_SCHEMAS:
        from apps.deployments.services import apply_job_result

        apply_job_result(job, data)
    if job.status in (ST.SUCCEEDED, ST.FAILED):
        record_event(
            f"job.{job.status}",
            actor_type=AuditEvent.ActorType.AGENT,
            actor_label=agent_label,
            target=job.server,
            metadata={"job_id": str(job.pk), "type": job.job_type},
        )
    return job, False


def _apply_side_effects(agent: Agent, job: DeploymentJob) -> None:
    """Persist facts carried in successful diagnostic results (validated)."""
    from ..schemas import ContainerEngine, MetricSample, RuntimeName  # local import avoids a cycle
    from pydantic import TypeAdapter

    result = job.result or {}
    try:
        if job.job_type == JT.RUNTIME_DETECTION:
            runtimes = TypeAdapter(dict[RuntimeName, str]).validate_python(result.get("runtimes", {}))
            docker = ContainerEngine.model_validate(result.get("docker", {}))
            podman = ContainerEngine.model_validate(result.get("podman", {}))
            Server.objects.filter(pk=agent.server_id).update(
                runtimes={k: v[:80] for k, v in list(runtimes.items())[:32]},
                docker_available=docker.available,
                docker_version=docker.version,
                podman_available=podman.available,
                podman_version=podman.version,
            )
        elif job.job_type == JT.COLLECT_METRICS and "sample" in result:
            from apps.monitoring.services import ingest_server_metrics

            ingest_server_metrics(agent.server, [MetricSample.model_validate(result["sample"])])
    except ValidationError:
        logger.warning("ignored malformed %s result job=%s", job.job_type, job.pk)


# --------------------------------------------------------------- reaping
def reap_stale_jobs() -> dict[str, int]:
    """Claimed jobs whose agent never reported within timeout + grace are
    retried (if attempts remain) or failed. Idempotent."""
    now = timezone.now()
    retried = failed = 0
    for job in DeploymentJob.objects.filter(status__in=[ST.CLAIMED, ST.RUNNING], claimed_at__isnull=False):
        deadline = job.claimed_at + timedelta(seconds=job.timeout_seconds) + REAP_GRACE
        if deadline > now:
            continue
        base = DeploymentJob.objects.filter(pk=job.pk, status=job.status, claimed_at=job.claimed_at)
        if job.attempts < job.max_attempts and job.expires_at > now:
            retried += base.update(status=ST.PENDING, claimed_by=None, claimed_at=None)
        else:
            failed += base.update(status=ST.FAILED, completed_at=now, error_message="Agent did not report a result in time")
    expired = expire_pending()
    return {"retried": retried, "failed": failed, "expired": expired}


def cancel_job(job: DeploymentJob, *, user, request=None) -> bool:
    updated = DeploymentJob.objects.filter(Q(status=ST.PENDING), pk=job.pk).update(
        status=ST.CANCELLED, completed_at=timezone.now(), error_message="Cancelled by administrator"
    )
    if updated:
        record_event("job.cancelled", request=request, actor=user, target=job.server, metadata={"job_id": str(job.pk)})
    return bool(updated)
