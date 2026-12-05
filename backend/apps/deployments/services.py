"""Deployment orchestration (Control Plane side).

Django never executes deployment work. It records intent, validates it,
dispatches ONE signed, typed job per deployment to the target server's agent
(through Celery), and applies the progress and results the agent reports —
always through the state machine, which forbids skipping the health check.

    start_deployment ─► CREATED → QUEUED ─(celery: dispatch_deployment)─► DeploymentJob(pending)
    agent claims job ─► progress(stage, logs) ─► VALIDATING … SWITCHING_TRAFFIC
    agent result ─► SUCCESSFUL | FAILED | ROLLED_BACK | CANCELLED (+ Release bookkeeping)
"""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.core.redaction import redact
from apps.monitoring.models import ApplicationHealth
from apps.notifications.models import Notification
from apps.notifications.services import notify_admins
from apps.projects.models import DeploymentMethod, Project

from .models import Deployment, DeploymentJob, DeploymentLog, Release
from .payloads import AppActionPayload, CleanupPayload, DeployPayload, RollbackPayload
from .state_machine import ACTIVE, DeploymentStatus as S, can_transition

logger = logging.getLogger("codeon.deployments")
JT = DeploymentJob.JobType

DEPLOY_JOB_TYPES = {
    DeploymentMethod.NATIVE: JT.DEPLOY_NATIVE,
    DeploymentMethod.DOCKER: JT.DEPLOY_DOCKER,
    DeploymentMethod.PODMAN: JT.DEPLOY_PODMAN,
}
PIPELINE_JOB_TYPES = {*DEPLOY_JOB_TYPES.values(), JT.ROLLBACK_DEPLOYMENT}
APP_ACTION_JOB_TYPES = {"start": JT.START_APPLICATION, "stop": JT.STOP_APPLICATION, "restart": JT.RESTART_APPLICATION}
# Stages an agent may report through progress (terminal states come only from results).
REPORTABLE_STAGES = {
    S.VALIDATING, S.CLONING, S.BUILDING, S.DEPLOYING, S.STARTING, S.HEALTH_CHECKING, S.SWITCHING_TRAFFIC, S.ROLLING_BACK,
}
CANCELLABLE = {S.CREATED, S.QUEUED, S.VALIDATING, S.CLONING, S.BUILDING}


class DeploymentError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def new_release_id() -> str:
    return f"{timezone.now():%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"


# ------------------------------------------------------------- payloads
def build_deploy_payload(project: Project, deployment: Deployment) -> dict[str, Any]:
    payload = DeployPayload(
        deployment_id=str(deployment.pk),
        project_id=str(project.pk),
        app=project.slug,
        release_id=deployment.release_id,
        method=project.deployment_method,
        framework=project.framework,
        source={
            "repository_url": project.repository_url,
            "ref": deployment.branch,
            "commit": deployment.commit_sha or None,
            "uses_credential": project.git_credential_id is not None,
        },
        build={
            "root_directory": project.root_directory,
            "install_command": project.install_command,
            "build_command": project.build_command,
            "static_output_directory": project.static_output_directory,
            "dockerfile_path": project.dockerfile_path if project.deployment_method != DeploymentMethod.NATIVE else "",
            "compose_file_path": project.compose_file_path if project.deployment_method != DeploymentMethod.NATIVE else "",
            "compose_service": project.compose_service if project.compose_file_path else "",
            "timeout_seconds": project.deploy_timeout_seconds,
        },
        run={
            "start_command": project.start_command,
            "app_port": project.app_port,
            "cpu_limit": float(project.cpu_limit) if project.cpu_limit else None,
            "memory_limit_mb": project.memory_limit_mb,
            "static": project.is_static and project.deployment_method == DeploymentMethod.NATIVE,
        },
        health=_health_spec(project),
        retention=project.release_retention,
    )
    return payload.model_dump()


def _health_spec(project: Project) -> dict[str, Any]:
    return {
        "type": project.health_check_type,
        "path": project.health_check_path or "/",
        "expected_status": project.health_check_expected_status,
        "expected_content": project.health_check_expected_content,
        "timeout_seconds": min(project.health_check_timeout_seconds, 60),
        "retries": project.health_check_retries,
        "interval_seconds": project.health_check_interval_seconds,
    }


def deploy_secrets(job: DeploymentJob) -> dict[str, Any]:
    """Plaintext secrets for a deploy job, resolved at claim time only."""
    from apps.environment.services import resolve_for_deployment

    deployment = job.deployment
    project = deployment.project
    token = project.git_credential.token if project.git_credential_id else None
    return {"env": resolve_for_deployment(project, deployment), "git_token": token}


# ---------------------------------------------------------- preconditions
def _check_server(project: Project) -> None:
    from apps.agents.models import Agent
    from apps.servers.models import Server

    # Always re-read liveness from the database: a cached instance could be stale.
    server = Server.objects.get(pk=project.server_id)
    if not Agent.objects.filter(server=server, status=Agent.Status.ACTIVE).exists():
        raise DeploymentError("no_agent", f"{server.name} has no enrolled agent.")
    if server.effective_status != "online":
        raise DeploymentError("server_offline", f"{server.name} is {server.get_effective_status_display().lower()}.")
    if project.deployment_method not in server.supported_deployment_methods:
        raise DeploymentError(
            "method_unavailable",
            f"{project.get_deployment_method_display()} is not available on {server.name} (as reported by its agent).",
        )


# ------------------------------------------------------------- start
def start_deployment(
    project: Project, *, user=None, trigger: str = Deployment.Trigger.MANUAL, commit: str = "", request=None
) -> Deployment:
    if project.is_paused:
        raise DeploymentError("paused", "This project is paused.")
    project.full_clean(exclude=["slug"])
    _check_server(project)
    commit = commit or project.pinned_commit
    with transaction.atomic():
        try:
            with transaction.atomic():
                deployment = Deployment.objects.create(
                    project=project,
                    server=project.server,
                    number=Deployment.next_number(project.pk),
                    trigger=trigger,
                    triggered_by=user,
                    method=project.deployment_method,
                    branch=project.branch,
                    commit_sha=commit,
                    release_id=new_release_id(),
                    previous_release=project.releases.filter(status=Release.Status.ACTIVE).first(),
                )
        except IntegrityError as exc:
            raise DeploymentError("already_running", "A deployment for this project is already in progress.") from exc
        deployment.config_snapshot = build_deploy_payload(project, deployment)
        deployment.save(update_fields=["config_snapshot"])
        Release.objects.create(
            project=project, server=project.server, deployment=deployment,
            release_id=deployment.release_id, method=deployment.method, commit_sha=commit,
        )
        deployment.transition_to(S.QUEUED)
        record_event(
            "deployment.started", request=request, actor=user, target=project,
            metadata={"deployment": str(deployment.pk), "number": deployment.number, "trigger": trigger},
        )
        from .tasks import dispatch_deployment

        transaction.on_commit(lambda: dispatch_deployment.delay(str(deployment.pk)))
    return deployment


def dispatch(deployment_id: str) -> DeploymentJob | None:
    """Create the signed-job record for a QUEUED deployment. Idempotent."""
    from apps.agents.services.jobs import JobError, create_job

    deployment = Deployment.objects.select_related("project", "server", "rollback_target").filter(pk=deployment_id).first()
    if deployment is None or deployment.status != S.QUEUED:
        return None
    existing = deployment.jobs.filter(job_type__in=PIPELINE_JOB_TYPES).first()
    if existing is not None:
        return existing
    if deployment.trigger == Deployment.Trigger.ROLLBACK:
        job_type = JT.ROLLBACK_DEPLOYMENT
        payload = RollbackPayload(
            deployment_id=str(deployment.pk), app=deployment.project.slug, method=deployment.method,
            target_release_id=deployment.release_id, health=_health_spec(deployment.project),
        ).model_dump()
    else:
        job_type = DEPLOY_JOB_TYPES[deployment.method]
        payload = deployment.config_snapshot
    try:
        job = create_job(
            deployment.server, job_type, payload,
            deployment=deployment,
            user=deployment.triggered_by,
            ttl_seconds=settings.CODEON_DEPLOY_CLAIM_TIMEOUT_SECONDS,
            timeout_seconds=deployment.project.deploy_timeout_seconds,
            max_attempts=1,  # deployments are never blindly re-run; start a new one instead
            idempotency_key=f"pipeline:{deployment.pk}",
            audit=False,
        )
    except (JobError, IntegrityError) as exc:
        message = getattr(exc, "message", str(exc))
        _finish(deployment, S.FAILED, error=f"Could not dispatch: {message}")
        return None
    Deployment.objects.filter(pk=deployment.pk).update(
        timeout_at=job.expires_at + timedelta(seconds=job.timeout_seconds)
    )
    _log_system(deployment, f"Job dispatched to {deployment.server.name}; waiting for the agent to claim it.")
    return job


# ----------------------------------------------------------- progress
def _broadcast(deployment: Deployment, message: dict[str, Any]) -> None:
    from apps.dashboard.realtime import send_to_group

    transaction.on_commit(lambda: send_to_group(f"deployment-{deployment.pk}", message))


def _status_message(deployment: Deployment) -> dict[str, Any]:
    return {
        "type": "status",
        "status": deployment.status,
        "label": deployment.get_status_display(),
        "message": deployment.progress_message,
        "terminal": deployment.is_terminal,
    }


def _next_sequence(deployment: Deployment) -> int:
    last = deployment.logs.order_by("-sequence").values_list("sequence", flat=True).first()
    return (last or 0) + 1


def _log_system(deployment: Deployment, message: str, level: str = "info") -> None:
    """Control Plane's own log lines use sequences far above agent ranges."""
    seq = max(_next_sequence(deployment), 1_000_000_000)
    DeploymentLog.objects.create(
        deployment=deployment, sequence=seq, level=level, stream=DeploymentLog.Stream.SYSTEM, message=message[:4000]
    )


def append_logs(deployment: Deployment, entries, secret_values: list[str]) -> int:
    """Store redacted lines, enforcing the per-deployment size cap. Idempotent
    by (deployment, sequence) so resent batches are ignored."""
    if not entries:
        return 0
    limit = settings.CODEON_DEPLOY_LOG_MAX_BYTES
    budget = limit - deployment.log_bytes
    rows, used, truncated = [], 0, False
    for e in entries:
        message = redact(e.message, secret_values)[:4000]
        size = len(message.encode())
        if used + size > budget:
            truncated = True
            break
        used += size
        rows.append(
            DeploymentLog(
                deployment=deployment, sequence=e.sequence, timestamp=datetime.fromtimestamp(e.timestamp, tz=UTC),
                level=e.level, stream=e.stream, stage=e.stage, message=message,
            )
        )
    created = DeploymentLog.objects.bulk_create(rows, ignore_conflicts=True, batch_size=500)
    updates = {"log_bytes": F("log_bytes") + used}
    if truncated and not deployment.log_truncated:
        updates["log_truncated"] = True
        DeploymentLog.objects.get_or_create(
            deployment=deployment, sequence=999_999_999,
            defaults={"level": "warning", "message": f"Log limit of {limit // 1024} KiB reached; further output was discarded."},
        )
    Deployment.objects.filter(pk=deployment.pk).update(**updates)
    _broadcast(
        deployment,
        {"type": "logs", "lines": [
            {"seq": r.sequence, "ts": r.timestamp.isoformat(), "level": r.level, "stream": r.stream, "message": r.message}
            for r in rows
        ]},
    )
    return len(created)


def apply_progress(job: DeploymentJob, data) -> dict[str, Any]:
    """Apply an agent progress report (validated ``ProgressRequest``)."""
    from apps.environment.services import secret_values

    deployment = job.deployment
    if deployment is None:
        raise DeploymentError("not_a_deployment_job", "Progress is only accepted for deployment jobs.")
    if job.status == DeploymentJob.Status.CLAIMED:
        DeploymentJob.objects.filter(pk=job.pk, status=DeploymentJob.Status.CLAIMED).update(status=DeploymentJob.Status.RUNNING)
    deployment.refresh_from_db()
    if data.stage and data.stage != deployment.status and not deployment.is_terminal:
        if data.stage in REPORTABLE_STAGES and can_transition(deployment.status, data.stage):
            deployment.transition_to(data.stage)
        else:
            logger.warning("ignored illegal stage %s -> %s for %s", deployment.status, data.stage, deployment.pk)
    if data.message:
        Deployment.objects.filter(pk=deployment.pk).update(progress_message=redact(data.message)[:300])
        deployment.progress_message = redact(data.message)[:300]
    append_logs(deployment, data.logs, secret_values(deployment.project))
    _broadcast(deployment, _status_message(deployment))
    return {"cancel_requested": deployment.cancel_requested_at is not None, "status": deployment.status}


# ------------------------------------------------------------- results
def _finish(deployment: Deployment, target: str, *, error: str = "", failed_stage: str = "") -> None:
    """Move to a terminal state through the state machine (via intermediates if needed)."""
    deployment.refresh_from_db()
    if deployment.is_terminal:
        return
    if target == S.ROLLED_BACK and deployment.status != S.ROLLING_BACK:
        if can_transition(deployment.status, S.ROLLING_BACK):
            deployment.transition_to(S.ROLLING_BACK)
        else:
            target = S.FAILED
    if target == S.CANCELLED and not can_transition(deployment.status, S.CANCELLED):
        target = S.FAILED
    deployment.transition_to(target, error=error)
    if failed_stage:
        Deployment.objects.filter(pk=deployment.pk).update(failed_stage=failed_stage[:20])
    Release.objects.filter(deployment=deployment, status=Release.Status.BUILDING).update(status=Release.Status.FAILED)
    _broadcast(deployment, _status_message(deployment))
    if target in (S.FAILED, S.ROLLED_BACK):
        project = deployment.project
        record_event(
            f"deployment.{target}", actor_type=AuditEvent.ActorType.SYSTEM, actor_label="deployment-engine",
            target=project, metadata={"deployment": str(deployment.pk), "error": error[:300]},
        )
        notify_admins(
            event_type=f"deployment.{target}",
            title=f"{project.name} #{deployment.number} {'rolled back' if target == S.ROLLED_BACK else 'failed'}",
            message=redact(error)[:500],
            link=reverse("projects:deployment", args=[project.pk, deployment.pk]),
            level=Notification.Level.ERROR,
        )


def apply_job_result(job: DeploymentJob, data) -> None:
    """Called by the job service after an agent reports a result."""
    if job.job_type in PIPELINE_JOB_TYPES and job.deployment_id:
        _apply_pipeline_result(job, data)
    elif job.job_type in APP_ACTION_JOB_TYPES.values():
        _apply_app_action_result(job, data)
    elif job.job_type == JT.CLEANUP_RELEASE:
        _apply_cleanup_result(job, data)


def _apply_pipeline_result(job: DeploymentJob, data) -> None:
    deployment = Deployment.objects.select_related("project").get(pk=job.deployment_id)
    result = job.result if isinstance(job.result, dict) else {}  # already redacted by the job service
    health = result.get("health") if isinstance(result.get("health"), dict) else {}
    Deployment.objects.filter(pk=deployment.pk).update(health_check_result=health)
    sha = str(result.get("commit_sha", ""))
    if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha) and deployment.trigger != Deployment.Trigger.ROLLBACK:
        Deployment.objects.filter(pk=deployment.pk).update(commit_sha=sha)
        Release.objects.filter(deployment=deployment).update(commit_sha=sha)

    if data.status == "succeeded":
        deployment.refresh_from_db()
        # Defence in depth: success is only accepted after the agent reported
        # the health-check and traffic-switch stages AND a passing health result.
        if deployment.status != S.SWITCHING_TRAFFIC or health.get("passed") is not True:
            _finish(deployment, S.FAILED, error="Agent reported success without a verified health check and traffic switch.")
            return
        _activate(deployment, result)
        return

    error = data.error or "Deployment failed"
    stage = str(result.get("failed_stage", ""))[:20]
    if result.get("cancelled"):
        _finish(deployment, S.CANCELLED, error="Cancelled", failed_stage=stage)
    elif result.get("rolled_back"):
        _finish(deployment, S.ROLLED_BACK, error=error, failed_stage=stage)
    else:
        _finish(deployment, S.FAILED, error=error, failed_stage=stage)


def _activate(deployment: Deployment, result: dict[str, Any]) -> None:
    project = deployment.project
    now = timezone.now()
    with transaction.atomic():
        if deployment.trigger == Deployment.Trigger.ROLLBACK:
            target = Release.objects.select_for_update().get(project=project, release_id=deployment.release_id)
        else:
            target = Release.objects.select_for_update().get(deployment=deployment)
        Release.objects.filter(project=project, status=Release.Status.ACTIVE).exclude(pk=target.pk).update(
            status=Release.Status.AVAILABLE
        )
        artifact = {k: result[k] for k in ("path", "image", "slot", "port", "container") if k in result}
        target.status = Release.Status.ACTIVE
        target.activated_at = now
        target.artifact = artifact or target.artifact
        target.save(update_fields=["status", "activated_at", "artifact", "updated_at"])
        deployment.transition_to(S.SUCCESSFUL)
        Project.objects.filter(pk=project.pk).update(current_deployment=deployment)
        ApplicationHealth.objects.update_or_create(
            project=project,
            defaults={
                "status": ApplicationHealth.Status.HEALTHY,
                "process_state": "running",
                "http_status": (result.get("health") or {}).get("http_status"),
                "response_time_ms": (result.get("health") or {}).get("response_time_ms"),
                "consecutive_failures": 0,
                "message": "Healthy after deployment",
                "checked_at": now,
                "status_changed_at": now,
            },
        )
    _broadcast(deployment, _status_message(deployment))
    record_event(
        "deployment.successful", actor_type=AuditEvent.ActorType.SYSTEM, actor_label="deployment-engine",
        target=project, metadata={"deployment": str(deployment.pk), "release": target.release_id},
    )
    schedule_cleanup(project)


def fail_orphaned_deployments() -> int:
    """Active deployments whose pipeline job ended without a result (expired,
    reaped after timeout, cancelled by revocation) are failed. Idempotent."""
    count = 0
    terminal_jobs = [DeploymentJob.Status.FAILED, DeploymentJob.Status.EXPIRED, DeploymentJob.Status.CANCELLED]
    for deployment in Deployment.objects.filter(status__in=[s.value for s in ACTIVE]).select_related("project"):
        job = deployment.jobs.filter(job_type__in=PIPELINE_JOB_TYPES).first()
        if job is None:
            stale = deployment.created_at < timezone.now() - timedelta(minutes=10)
            if stale and deployment.status in (S.CREATED, S.QUEUED):
                _finish(deployment, S.FAILED, error="Deployment was never dispatched.")
                count += 1
            continue
        if job.status in terminal_jobs:
            reason = job.error_message or f"Agent job {job.get_status_display().lower()}"
            stage = deployment.status
            # Past STARTING the agent may have left a new instance; its own
            # recovery keeps the previous release serving (never switched).
            _finish(deployment, S.FAILED, error=reason, failed_stage=stage)
            count += 1
    return count


# --------------------------------------------------------- cancellation
def cancel_deployment(deployment: Deployment, *, user, request=None) -> str:
    deployment.refresh_from_db()
    if deployment.status not in CANCELLABLE:
        raise DeploymentError(
            "not_cancellable", "Only deployments that have not started the new release can be cancelled safely."
        )
    job = deployment.jobs.filter(job_type__in=PIPELINE_JOB_TYPES).first()
    if job is None or job.status == DeploymentJob.Status.PENDING:
        if job is not None:
            DeploymentJob.objects.filter(pk=job.pk, status=DeploymentJob.Status.PENDING).update(
                status=DeploymentJob.Status.CANCELLED, completed_at=timezone.now(), error_message="Cancelled by administrator"
            )
        _finish(deployment, S.CANCELLED, error="Cancelled before the agent started")
        outcome = "cancelled"
    else:
        Deployment.objects.filter(pk=deployment.pk, cancel_requested_at__isnull=True).update(cancel_requested_at=timezone.now())
        _log_system(deployment, "Cancellation requested; the agent stops at the next safe point.", "warning")
        outcome = "requested"
    record_event("deployment.cancel_requested", request=request, actor=user, target=deployment.project,
                 metadata={"deployment": str(deployment.pk), "outcome": outcome})
    return outcome


# ------------------------------------------------------------- rollback
def rollback(project: Project, release: Release, *, user=None, request=None) -> Deployment:
    if release.project_id != project.pk or release.status != Release.Status.AVAILABLE:
        raise DeploymentError("release_unavailable", "That release is not available for rollback.")
    if release.method != project.deployment_method:
        raise DeploymentError("method_changed", "The release was built with a different deployment method.")
    _check_server(project)
    with transaction.atomic():
        try:
            with transaction.atomic():
                deployment = Deployment.objects.create(
                    project=project, server=project.server, number=Deployment.next_number(project.pk),
                    trigger=Deployment.Trigger.ROLLBACK, triggered_by=user, method=release.method,
                    branch=release.deployment.branch, commit_sha=release.commit_sha, release_id=release.release_id,
                    rollback_target=release.deployment,
                    previous_release=project.releases.filter(status=Release.Status.ACTIVE).first(),
                    config_snapshot={"rollback_to": release.release_id},
                )
        except IntegrityError as exc:
            raise DeploymentError("already_running", "A deployment for this project is already in progress.") from exc
        deployment.transition_to(S.QUEUED)
        record_event("deployment.rollback_started", request=request, actor=user, target=project,
                     metadata={"deployment": str(deployment.pk), "release": release.release_id})
        from .tasks import dispatch_deployment

        transaction.on_commit(lambda: dispatch_deployment.delay(str(deployment.pk)))
    return deployment


# ---------------------------------------------------------- app actions
def app_action(project: Project, action: str, *, user=None, request=None) -> DeploymentJob:
    from apps.agents.services.jobs import JobError, create_job

    if action not in APP_ACTION_JOB_TYPES:
        raise DeploymentError("invalid_action", "Unknown action.")
    if not project.releases.filter(status=Release.Status.ACTIVE).exists():
        raise DeploymentError("not_deployed", "This project has no active release yet.")
    if Deployment.objects.filter(project=project, status__in=[s.value for s in ACTIVE]).exists():
        raise DeploymentError("deploying", "Wait for the running deployment to finish.")
    payload = AppActionPayload(app=project.slug, method=project.deployment_method).model_dump()
    try:
        job = create_job(
            project.server, APP_ACTION_JOB_TYPES[action], payload, user=user, request=request,
            ttl_seconds=300, timeout_seconds=120, max_attempts=1,
            idempotency_key=f"app:{project.pk}:{action}:{uuid.uuid4()}",
        )
    except JobError as exc:
        raise DeploymentError(exc.code, exc.message) from exc
    return job


def _project_for_job(job: DeploymentJob) -> Project | None:
    app = (job.payload or {}).get("app")
    return Project.objects.filter(slug=app, server_id=job.server_id).first() if app else None


def _apply_app_action_result(job: DeploymentJob, data) -> None:
    project = _project_for_job(job)
    if project is None:
        return
    now = timezone.now()
    running = bool((job.result or {}).get("running")) if data.status == "succeeded" else None
    status = (
        ApplicationHealth.Status.UNKNOWN if running is None
        else ApplicationHealth.Status.HEALTHY if running else ApplicationHealth.Status.STOPPED
    )
    ApplicationHealth.objects.update_or_create(
        project=project,
        defaults={
            "status": status,
            "process_state": str((job.result or {}).get("state", ""))[:40],
            "message": (data.error or f"{job.get_job_type_display()} completed")[:300],
            "checked_at": now,
            "status_changed_at": now,
        },
    )


# --------------------------------------------------------------- cleanup
def schedule_cleanup(project: Project) -> DeploymentJob | None:
    from apps.agents.services.jobs import JobError, create_job

    protect = list(
        project.releases.filter(status__in=[Release.Status.ACTIVE, Release.Status.AVAILABLE])
        .order_by("-created_at").values_list("release_id", flat=True)[: project.release_retention]
    )
    payload = CleanupPayload(app=project.slug, method=project.deployment_method, keep=project.release_retention,
                             protect_release_ids=protect).model_dump()
    try:
        return create_job(project.server, JT.CLEANUP_RELEASE, payload, ttl_seconds=3600, timeout_seconds=600,
                          max_attempts=2, idempotency_key=f"cleanup:{project.pk}:{uuid.uuid4()}", audit=False)
    except JobError:
        logger.warning("cleanup not scheduled for %s", project.slug)
        return None


def _apply_cleanup_result(job: DeploymentJob, data) -> None:
    project = _project_for_job(job)
    if project is None or data.status != "succeeded":
        return
    removed = [r for r in (job.result or {}).get("removed_release_ids", []) if isinstance(r, str)][:100]
    if removed:
        # Never mark the active release removed, whatever the agent says.
        Release.objects.filter(project=project, release_id__in=removed).exclude(status=Release.Status.ACTIVE).update(
            status=Release.Status.REMOVED, removed_at=timezone.now()
        )
        record_event("deployment.releases_cleaned", actor_type=AuditEvent.ActorType.SYSTEM, actor_label="deployment-engine",
                     target=project, metadata={"removed": ", ".join(removed)[:400]})
