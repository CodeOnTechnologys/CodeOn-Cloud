"""Agent API v1 — consumed only by Worker Agents.

Every endpoint goes through :func:`agent_endpoint`, which enforces, in order:
method (POST) → content type (JSON) → body size limit → authentication
(Ed25519 signature, timestamp, nonce; never session cookies) → per-agent rate
limit → strict Pydantic validation → handler. Responses always use::

    {"ok": true,  "data": {...}}
    {"ok": false, "error": {"code": "...", "message": "..."}}
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from typing import Any

from django.conf import settings
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from pydantic import BaseModel, ValidationError

from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.core.net import client_ip

from . import protocol, schemas
from .authentication import (
    AgentAuthError,
    authenticate_agent,
    check_rate_limit,
    consume_nonce,
    parse_signed_headers,
    verify_request_signature,
)
from .models import Agent
from .services import identity, jobs, logs

logger = logging.getLogger("codeon.agents.api")


def ok(data: dict[str, Any] | None = None, status: int = 200) -> JsonResponse:
    return JsonResponse({"ok": True, "data": data or {}}, status=status)


def error(code: str, message: str, status: int, details: list | None = None) -> JsonResponse:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if details:
        body["error"]["details"] = details
    return JsonResponse(body, status=status)


def _validation_details(exc: ValidationError) -> list[dict[str, str]]:
    # Never echo the offending input back (it could contain secrets).
    return [{"loc": ".".join(str(p) for p in e["loc"]), "msg": e["msg"]} for e in exc.errors()[:20]]


def _intervals() -> dict[str, int]:
    return {
        "heartbeat_interval": settings.CODEON_AGENT_HEARTBEAT_INTERVAL_SECONDS,
        "metrics_interval": settings.CODEON_AGENT_METRICS_INTERVAL_SECONDS,
        "job_poll_interval": settings.CODEON_AGENT_JOB_POLL_INTERVAL_SECONDS,
    }


def agent_endpoint(schema: type[BaseModel] | None, *, authenticated: bool = True) -> Callable:
    def decorator(handler: Callable) -> Callable:
        @csrf_exempt  # no cookies are used; authenticity comes from the signature
        @functools.wraps(handler)
        def view(request: HttpRequest, *args, **kwargs) -> JsonResponse:
            if request.method != "POST":
                return error("method_not_allowed", "Use POST.", 405)
            if request.content_type != "application/json":
                return error("unsupported_media_type", "Content-Type must be application/json.", 415)
            limit = settings.CODEON_AGENT_MAX_BODY_BYTES
            try:
                declared = int(request.META.get("CONTENT_LENGTH") or 0)
            except ValueError:
                return error("invalid_request", "Invalid Content-Length.", 400)
            if declared > limit:
                return error("payload_too_large", f"Body exceeds {limit} bytes.", 413)
            body = request.body
            if len(body) > limit:
                return error("payload_too_large", f"Body exceeds {limit} bytes.", 413)

            ip = client_ip(request)
            agent: Agent | None = None
            try:
                if authenticated:
                    agent = authenticate_agent(request)
                    check_rate_limit(f"agent:{agent.pk.hex}", settings.CODEON_AGENT_RATE_LIMIT_PER_MINUTE, 60)
                else:
                    check_rate_limit(f"enroll:{ip}", settings.CODEON_ENROLL_RATE_LIMIT_PER_10_MIN, 600)
            except AgentAuthError as exc:
                if exc.status in (401, 403):
                    logger.warning("agent auth rejected code=%s ip=%s path=%s", exc.code, ip, request.path)
                return error(exc.code, exc.message, exc.status)

            try:
                data = schema.model_validate_json(body) if schema is not None else None
            except ValidationError as exc:
                return error("validation_error", "Request body failed validation.", 400, _validation_details(exc))

            if agent is not None:
                now = timezone.now()
                if agent.last_seen_at is None or (now - agent.last_seen_at).total_seconds() > 10 or agent.last_seen_ip != ip:
                    Agent.objects.filter(pk=agent.pk).update(last_seen_at=now, last_seen_ip=ip)
            try:
                return handler(request, agent, data, *args, **kwargs)
            except (identity.EnrollmentError, jobs.JobError) as exc:
                return error(exc.code, exc.message, exc.status)

        return view

    return decorator


# ----------------------------------------------------------------- enroll
@agent_endpoint(schemas.EnrollRequest, authenticated=False)
def enroll(request: HttpRequest, _agent, data: schemas.EnrollRequest) -> JsonResponse:
    """Unauthenticated except for the token — but the request must be signed
    by the private key matching ``public_key`` (proof of possession), with
    AGENT_ID = "enroll" in the canonical string."""
    ip = client_ip(request)
    try:
        headers = parse_signed_headers(request, require_agent_id=False)
        if request.headers.get(protocol.HEADER_AGENT_ID, protocol.ENROLL_AGENT_ID) != protocol.ENROLL_AGENT_ID:
            raise AgentAuthError("invalid_agent_id", "Enrollment requests must use agent id 'enroll'.")
        headers = type(headers)(protocol.ENROLL_AGENT_ID, headers.timestamp, headers.nonce, headers.signature)
        if not verify_request_signature(data.public_key, request, headers):
            raise AgentAuthError("invalid_signature", "Enrollment request is not signed by the submitted key.")
        consume_nonce("enroll", headers.nonce)
        agent = identity.enroll(
            token=data.token, public_key=data.public_key, agent_version=data.agent_version,
            hostname=data.hostname, ip=ip,
        )
    except (AgentAuthError, identity.EnrollmentError) as exc:
        record_event(
            "agent.enrollment_failed",
            request=request,
            actor_type=AuditEvent.ActorType.ANONYMOUS,
            metadata={"code": exc.code, "hostname": data.hostname},
        )
        return error(exc.code, exc.message, exc.status)
    return ok(
        {
            "agent_id": str(agent.pk),
            "server_id": str(agent.server_id),
            "server_name": agent.server.name,
            "control_plane_public_key": protocol.control_plane_public_key_b64(),
            **_intervals(),
        },
        status=201,
    )


# -------------------------------------------------------------- heartbeat
@agent_endpoint(schemas.HeartbeatRequest)
def heartbeat(request: HttpRequest, agent: Agent, data: schemas.HeartbeatRequest) -> JsonResponse:
    from apps.servers.services import apply_heartbeat

    if data.agent_version != agent.version:
        Agent.objects.filter(pk=agent.pk).update(version=data.agent_version)
    server = apply_heartbeat(agent.server_id, agent_label=identity.agent_label(agent), data=data)
    pending = server.jobs.filter(status="pending").count()
    return ok(
        {
            "server_status": server.effective_status,
            "maintenance_mode": server.maintenance_mode,
            "pending_jobs": pending,
            "server_time": int(timezone.now().timestamp()),
            **_intervals(),
        }
    )


# ---------------------------------------------------------------- metrics
@agent_endpoint(schemas.MetricsRequest)
def metrics(request: HttpRequest, agent: Agent, data: schemas.MetricsRequest) -> JsonResponse:
    from apps.monitoring.services import ingest_server_metrics

    result = ingest_server_metrics(agent.server, data.samples)
    return ok({"accepted": result.accepted, "rejected": result.rejected})


# ----------------------------------------------------------------- status
@agent_endpoint(schemas.StatusRequest)
def status(request: HttpRequest, agent: Agent, data: schemas.StatusRequest) -> JsonResponse:
    from apps.servers.services import apply_agent_state

    apply_agent_state(
        agent.server_id, agent=agent, state=data.state, message=data.message, agent_label=identity.agent_label(agent)
    )
    return ok({"recorded": True})


# ------------------------------------------------------------------- jobs
@agent_endpoint(schemas.JobPollRequest)
def jobs_poll(request: HttpRequest, agent: Agent, data: schemas.JobPollRequest) -> JsonResponse:
    return ok({"jobs": jobs.claim_jobs(agent, data.max_jobs)})


@agent_endpoint(schemas.JobResultRequest)
def job_result(request: HttpRequest, agent: Agent, data: schemas.JobResultRequest, job_id) -> JsonResponse:
    job, duplicate = jobs.record_result(agent, str(job_id), data, agent_label=identity.agent_label(agent))
    return ok({"job_id": str(job.pk), "status": job.status, "duplicate": duplicate})


# ------------------------------------------------------------------- logs
@agent_endpoint(schemas.LogsRequest)
def agent_logs(request: HttpRequest, agent: Agent, data: schemas.LogsRequest) -> JsonResponse:
    return ok({"accepted": logs.ingest_logs(agent, data.entries)})


# ------------------------------------------------------------ rotate key
@agent_endpoint(schemas.RotateKeyRequest)
def rotate_key(request: HttpRequest, agent: Agent, data: schemas.RotateKeyRequest) -> JsonResponse:
    rotated = identity.rotate_key(
        agent, new_public_key=data.new_public_key, proof=data.proof, nonce=request.codeon_nonce
    )
    return ok(
        {
            "agent_id": str(rotated.pk),
            "previous_key_valid_until": int(rotated.previous_key_valid_until.timestamp()),
        }
    )


# -------------------------------------------------------------- progress
@agent_endpoint(schemas.ProgressRequest)
def job_progress(request: HttpRequest, agent: Agent, data: schemas.ProgressRequest, job_id) -> JsonResponse:
    from apps.deployments.models import DeploymentJob
    from apps.deployments.services import DeploymentError, apply_progress

    job = DeploymentJob.objects.select_related("deployment__project").filter(pk=job_id, server_id=agent.server_id).first()
    if job is None:
        return error("not_found", "Job not found.", 404)
    if job.claimed_by_id != agent.pk or job.status not in (DeploymentJob.Status.CLAIMED, DeploymentJob.Status.RUNNING):
        return error("not_claimed", "Job is not running on this agent.", 409)
    try:
        return ok(apply_progress(job, data))
    except DeploymentError as exc:
        return error(exc.code, exc.message, 400)
