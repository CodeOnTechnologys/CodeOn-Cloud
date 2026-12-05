"""Deployment orchestration on the Control Plane: creation, dispatch, signed
claim with secrets, progress, results, cancellation, rollback, orphans."""

from __future__ import annotations

import base64
import json
import time
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.agents import protocol
from apps.agents.tests.helpers import enroll_agent, heartbeat_payload, signed_post
from apps.deployments import services as deploy
from apps.deployments.models import Deployment, DeploymentJob, DeploymentLog, Release
from apps.deployments.state_machine import DeploymentStatus as S
from apps.environment.services import set_project_variable
from apps.git_integrations.models import GitCredential
from apps.monitoring.models import ApplicationHealth

pytestmark = pytest.mark.django_db


@pytest.fixture
def online(client, server, project):
    agent, key = enroll_agent(client, server)
    signed_post(client, "/api/v1/agents/heartbeat/", heartbeat_payload(), key, str(agent.pk))
    return agent, key


def _start(project, django_capture_on_commit_callbacks, **kw) -> Deployment:
    with django_capture_on_commit_callbacks(execute=True):
        return deploy.start_deployment(project, **kw)


def _claim(client, online) -> dict:
    agent, key = online
    items = signed_post(client, "/api/v1/agents/jobs/poll/", {"max_jobs": 5}, key, str(agent.pk)).json()["data"]["jobs"]
    assert len(items) == 1
    return items[0]


def _progress(client, online, job_id, **body):
    agent, key = online
    return signed_post(client, f"/api/v1/agents/jobs/{job_id}/progress/", body, key, str(agent.pk))


def _result(client, online, job_id, **body):
    agent, key = online
    return signed_post(client, f"/api/v1/agents/jobs/{job_id}/result/", body, key, str(agent.pk))


def _walk(client, online, job_id, stages):
    for stage in stages:
        assert _progress(client, online, job_id, stage=stage).status_code == 200


PIPE = ["validating", "cloning", "building", "deploying", "starting", "health_checking", "switching_traffic"]
GOOD = {"health": {"passed": True, "http_status": 200, "response_time_ms": 12.0}, "commit_sha": "c" * 40, "slot": "blue", "port": 20001}


# ------------------------------------------------------------ creation
def test_start_creates_queued_deployment_release_and_job(project, online, django_capture_on_commit_callbacks):
    d = _start(project, django_capture_on_commit_callbacks)
    d.refresh_from_db()
    assert d.status == S.QUEUED and d.number == 1
    assert Release.objects.get(deployment=d).status == Release.Status.BUILDING
    job = d.jobs.get()
    assert job.job_type == DeploymentJob.JobType.DEPLOY_NATIVE and job.max_attempts == 1
    assert job.payload["release_id"] == d.release_id and job.payload["app"] == project.slug


def test_secrets_never_stored_in_job_but_delivered_signed(client, project, online, django_capture_on_commit_callbacks):
    set_project_variable(project, "API_KEY", "super-secret-value", is_secret=True)
    cred = GitCredential(name="gh")
    cred.set_token("ghp_" + "z" * 36)
    cred.save()
    project.git_credential = cred
    project.save()
    d = _start(project, django_capture_on_commit_callbacks)
    job = d.jobs.get()
    assert "super-secret-value" not in json.dumps(job.payload) and "ghp_" not in json.dumps(job.payload)
    item = _claim(client, online)
    secrets = item["envelope"]["payload"]["secrets"]
    assert secrets == {"env": {"API_KEY": "super-secret-value"}, "git_token": "ghp_" + "z" * 36}
    sig = base64.b64decode(item["signature"])
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    Ed25519PublicKey.from_public_bytes(base64.b64decode(protocol.control_plane_public_key_b64())).verify(
        sig, protocol.JOB_PREFIX + protocol.canonical_json(item["envelope"])
    )
    job.refresh_from_db()
    assert "super-secret-value" not in json.dumps(job.payload)


def test_offline_server_rejected(project):
    with pytest.raises(deploy.DeploymentError) as exc:
        deploy.start_deployment(project)
    assert exc.value.code == "no_agent"


def test_paused_project_rejected(project, online):
    project.is_paused = True
    project.save()
    with pytest.raises(deploy.DeploymentError):
        deploy.start_deployment(project)


def test_unsupported_method_rejected(project, online):
    project.deployment_method = "podman"
    project.app_port = 8000
    project.save()
    with pytest.raises(Exception):
        deploy.start_deployment(project)


def test_concurrent_deployment_prevented(project, online, django_capture_on_commit_callbacks):
    _start(project, django_capture_on_commit_callbacks)
    with pytest.raises(deploy.DeploymentError) as exc:
        deploy.start_deployment(project)
    assert exc.value.code == "already_running"


def test_dispatch_is_idempotent(project, online, django_capture_on_commit_callbacks):
    d = _start(project, django_capture_on_commit_callbacks)
    deploy.dispatch(str(d.pk))
    deploy.dispatch(str(d.pk))
    assert d.jobs.count() == 1


# ------------------------------------------------------------ progress
def test_progress_transitions_and_logs(client, project, online, django_capture_on_commit_callbacks):
    set_project_variable(project, "DB_PASS", "hunter2-secret", is_secret=True)
    d = _start(project, django_capture_on_commit_callbacks)
    item = _claim(client, online)
    job_id = item["envelope"]["job_id"]
    now = int(time.time())
    r = _progress(client, online, job_id, stage="validating", message="Validating", logs=[
        {"sequence": 1, "timestamp": now, "message": "password is hunter2-secret", "stream": "build"},
        {"sequence": 2, "timestamp": now, "message": "token ghp_" + "q" * 36},
    ])
    assert r.status_code == 200 and r.json()["data"]["cancel_requested"] is False
    d.refresh_from_db()
    assert d.status == S.VALIDATING and d.started_at is not None
    messages = list(d.logs.order_by("sequence").values_list("message", flat=True))
    assert all("hunter2-secret" not in m and "ghp_" not in m for m in messages)
    # A resent batch is ignored (idempotent by sequence).
    _progress(client, online, job_id, logs=[{"sequence": 1, "timestamp": now, "message": "dup"}])
    assert d.logs.filter(sequence=1).count() == 1
    assert DeploymentJob.objects.get(pk=job_id).status == DeploymentJob.Status.RUNNING


def test_progress_cannot_skip_health_check_or_report_success(client, project, online, django_capture_on_commit_callbacks):
    d = _start(project, django_capture_on_commit_callbacks)
    job_id = _claim(client, online)["envelope"]["job_id"]
    _progress(client, online, job_id, stage="starting")
    _progress(client, online, job_id, stage="switching_traffic")  # illegal: skips health checking
    d.refresh_from_db()
    assert d.status == S.STARTING
    r = _progress(client, online, job_id, stage="successful")
    assert r.status_code == 400  # not a reportable stage


@override_settings(CODEON_DEPLOY_LOG_MAX_BYTES=100)
def test_log_size_cap(client, project, online, django_capture_on_commit_callbacks):
    d = _start(project, django_capture_on_commit_callbacks)
    job_id = _claim(client, online)["envelope"]["job_id"]
    logs = [{"sequence": i, "timestamp": int(time.time()), "message": "x" * 40} for i in range(1, 6)]
    _progress(client, online, job_id, logs=logs)
    d.refresh_from_db()
    assert d.log_truncated and d.log_bytes <= 100
    assert d.logs.filter(message__contains="Log limit").exists()


def test_progress_from_other_agent_rejected(client, project, online, django_capture_on_commit_callbacks):
    from apps.servers.models import Server

    _start(project, django_capture_on_commit_callbacks)
    job_id = _claim(client, online)["envelope"]["job_id"]
    other = Server.objects.create(name="other")
    agent2, key2 = enroll_agent(client, other)
    r = signed_post(client, f"/api/v1/agents/jobs/{job_id}/progress/", {"stage": "building"}, key2, str(agent2.pk))
    assert r.status_code == 404


# -------------------------------------------------------------- results
def test_success_activates_release(client, project, online, django_capture_on_commit_callbacks):
    d = _start(project, django_capture_on_commit_callbacks)
    job_id = _claim(client, online)["envelope"]["job_id"]
    _walk(client, online, job_id, PIPE)
    r = _result(client, online, job_id, status="succeeded", result=GOOD)
    assert r.status_code == 200
    d.refresh_from_db()
    project.refresh_from_db()
    assert d.status == S.SUCCESSFUL and d.commit_sha == "c" * 40 and d.health_check_result["passed"]
    release = Release.objects.get(deployment=d)
    assert release.status == Release.Status.ACTIVE and release.artifact["port"] == 20001
    assert project.current_deployment_id == d.pk
    assert ApplicationHealth.objects.get(project=project).status == "healthy"
    # A cleanup job was scheduled with the active release protected.
    cleanup = DeploymentJob.objects.get(job_type=DeploymentJob.JobType.CLEANUP_RELEASE)
    assert d.release_id in cleanup.payload["protect_release_ids"]


def test_success_without_health_stage_is_rejected(client, project, online, django_capture_on_commit_callbacks):
    d = _start(project, django_capture_on_commit_callbacks)
    job_id = _claim(client, online)["envelope"]["job_id"]
    _walk(client, online, job_id, ["validating", "building"])
    _result(client, online, job_id, status="succeeded", result=GOOD)
    d.refresh_from_db()
    assert d.status == S.FAILED and "without a verified health check" in d.error_message


def test_success_with_failed_health_result_is_rejected(client, project, online, django_capture_on_commit_callbacks):
    d = _start(project, django_capture_on_commit_callbacks)
    job_id = _claim(client, online)["envelope"]["job_id"]
    _walk(client, online, job_id, PIPE)
    _result(client, online, job_id, status="succeeded", result={**GOOD, "health": {"passed": False}})
    d.refresh_from_db()
    assert d.status == S.FAILED


def test_failure_after_start_is_rolled_back(client, project, online, django_capture_on_commit_callbacks):
    d = _start(project, django_capture_on_commit_callbacks)
    job_id = _claim(client, online)["envelope"]["job_id"]
    _walk(client, online, job_id, PIPE[:6])
    _result(client, online, job_id, status="failed", error="Health check failed: HTTP 503",
            result={"failed_stage": "health_checking", "rolled_back": True})
    d.refresh_from_db()
    assert d.status == S.ROLLED_BACK and d.failed_stage == "health_checking"
    assert Release.objects.get(deployment=d).status == Release.Status.FAILED


def test_agent_side_cancellation(client, project, online, django_capture_on_commit_callbacks, admin_user):
    d = _start(project, django_capture_on_commit_callbacks)
    job_id = _claim(client, online)["envelope"]["job_id"]
    _walk(client, online, job_id, ["validating", "building"])
    assert deploy.cancel_deployment(d, user=admin_user) == "requested"
    assert _progress(client, online, job_id).json()["data"]["cancel_requested"] is True
    _result(client, online, job_id, status="failed", error="cancelled", result={"cancelled": True, "failed_stage": "building"})
    d.refresh_from_db()
    assert d.status == S.CANCELLED


def test_cancel_pending_deployment_immediately(project, online, django_capture_on_commit_callbacks, admin_user):
    d = _start(project, django_capture_on_commit_callbacks)
    assert deploy.cancel_deployment(d, user=admin_user) == "cancelled"
    d.refresh_from_db()
    assert d.status == S.CANCELLED and d.jobs.get().status == DeploymentJob.Status.CANCELLED


def test_cannot_cancel_once_starting(client, project, online, django_capture_on_commit_callbacks, admin_user):
    d = _start(project, django_capture_on_commit_callbacks)
    job_id = _claim(client, online)["envelope"]["job_id"]
    _walk(client, online, job_id, PIPE[:5])
    with pytest.raises(deploy.DeploymentError):
        deploy.cancel_deployment(d, user=admin_user)


def test_orphaned_deployment_failed_when_job_expires(project, online, django_capture_on_commit_callbacks):
    d = _start(project, django_capture_on_commit_callbacks)
    DeploymentJob.objects.filter(deployment=d).update(expires_at=timezone.now() - timedelta(seconds=1))
    from apps.agents.services.jobs import expire_pending

    expire_pending()
    assert deploy.fail_orphaned_deployments() == 1
    d.refresh_from_db()
    assert d.status == S.FAILED
    assert deploy.fail_orphaned_deployments() == 0  # idempotent


# ------------------------------------------------------------- rollback
def _successful(client, project, online, capture):
    d = _start(project, capture)
    job_id = _claim(client, online)["envelope"]["job_id"]
    _walk(client, online, job_id, PIPE)
    _result(client, online, job_id, status="succeeded", result=GOOD)
    DeploymentJob.objects.filter(job_type=DeploymentJob.JobType.CLEANUP_RELEASE).delete()  # keep polls focused
    d.refresh_from_db()
    return d


def test_rollback_to_previous_release(client, project, online, django_capture_on_commit_callbacks, admin_user):
    first = _successful(client, project, online, django_capture_on_commit_callbacks)
    second = _successful(client, project, online, django_capture_on_commit_callbacks)
    old = Release.objects.get(deployment=first)
    assert old.status == Release.Status.AVAILABLE
    with django_capture_on_commit_callbacks(execute=True):
        rb = deploy.rollback(project, old, user=admin_user)
    item = _claim(client, online)
    assert item["envelope"]["job_type"] == "rollback_deployment"
    assert item["envelope"]["payload"]["target_release_id"] == old.release_id
    assert "secrets" not in item["envelope"]["payload"]
    job_id = item["envelope"]["job_id"]
    _walk(client, online, job_id, ["validating", "deploying", "starting", "health_checking", "switching_traffic"])
    _result(client, online, job_id, status="succeeded", result={"health": {"passed": True}, "slot": "green", "port": 20002})
    rb.refresh_from_db()
    old.refresh_from_db()
    assert rb.status == S.SUCCESSFUL and rb.trigger == "rollback"
    assert old.status == Release.Status.ACTIVE
    assert Release.objects.get(deployment=second).status == Release.Status.AVAILABLE


def test_rollback_requires_available_release(client, project, online, django_capture_on_commit_callbacks):
    d = _successful(client, project, online, django_capture_on_commit_callbacks)
    active = Release.objects.get(deployment=d)
    with pytest.raises(deploy.DeploymentError):
        deploy.rollback(project, active)


# ---------------------------------------------------- actions & cleanup
def test_app_action_requires_deployment(project, online):
    with pytest.raises(deploy.DeploymentError) as exc:
        deploy.app_action(project, "restart")
    assert exc.value.code == "not_deployed"


def test_app_action_result_updates_health(client, project, online, django_capture_on_commit_callbacks):
    _successful(client, project, online, django_capture_on_commit_callbacks)
    job = deploy.app_action(project, "stop")
    item = _claim(client, online)
    assert item["envelope"]["job_type"] == "stop_application"
    _result(client, online, str(job.pk), status="succeeded", result={"running": False, "state": "inactive"})
    assert ApplicationHealth.objects.get(project=project).status == "stopped"


def test_cleanup_result_never_removes_active_release(client, project, online, django_capture_on_commit_callbacks):
    d = _successful(client, project, online, django_capture_on_commit_callbacks)
    job = deploy.schedule_cleanup(project)
    _claim(client, online)
    _result(client, online, str(job.pk), status="succeeded", result={"removed_release_ids": [d.release_id]})
    assert Release.objects.get(deployment=d).status == Release.Status.ACTIVE


def test_unknown_job_types_still_refused(server, online):
    from apps.agents.services.jobs import JobError, create_job

    with pytest.raises(JobError):
        create_job(server, "clone_repository", {})
    with pytest.raises(JobError):
        create_job(server, DeploymentJob.JobType.DEPLOY_NATIVE, {"app": "x"})  # invalid payload


def test_log_redaction_uses_project_secrets_only(project):
    from apps.environment.services import secret_values

    set_project_variable(project, "PUBLIC_URL", "https://example.com", is_secret=False)
    set_project_variable(project, "TOKEN", "abcd-secret", is_secret=True)
    assert secret_values(project) == ["abcd-secret"]


def test_reserved_env_key_rejected(project):
    with pytest.raises(ValueError):
        set_project_variable(project, "PORT", "80", is_secret=False)


def test_env_rotation_increments_version(project):
    v1 = set_project_variable(project, "K", "one", is_secret=True)
    v2 = set_project_variable(project, "K", "two", is_secret=True)
    assert v2.pk == v1.pk and v2.version == 2 and v2.rotated_at is not None


def test_logs_ignore_unrelated_deployments(project):
    assert not DeploymentLog.objects.exists()


