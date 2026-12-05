from __future__ import annotations

import time
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.agents.models import AgentLogEntry
from apps.agents.services import jobs as job_service
from apps.audit.models import AuditEvent
from apps.deployments.models import DeploymentJob
from apps.monitoring.models import Resolution, ServerMetric
from apps.monitoring.services import rollup_and_prune
from apps.notifications.models import Notification
from apps.servers.models import Server
from apps.servers.services import mark_silent_servers_offline

from .helpers import enroll_agent, heartbeat_payload, metric_sample, signed_post

pytestmark = pytest.mark.django_db


@pytest.fixture
def enrolled(client, server):
    return enroll_agent(client, server)


def _post(client, endpoint, payload, enrolled):
    agent, key = enrolled
    return signed_post(client, f"/api/v1/agents/{endpoint}", payload, key, str(agent.pk))


# --------------------------------------------------------------- heartbeat
def test_heartbeat_updates_facts_and_marks_online(client, server, enrolled):
    response = _post(client, "heartbeat/", heartbeat_payload(), enrolled)
    data = response.json()["data"]
    assert data["server_status"] == "online" and data["heartbeat_interval"] == 30
    server.refresh_from_db()
    assert server.effective_status == Server.Status.ONLINE
    assert server.os_name == "Ubuntu" and server.docker_available and not server.podman_available
    assert server.runtimes["node"] == "20.11.1" and server.network_interfaces[0]["name"] == "eth0"
    assert AuditEvent.objects.filter(action="server.online").count() == 1
    _post(client, "heartbeat/", heartbeat_payload(), enrolled)
    assert AuditEvent.objects.filter(action="server.online").count() == 1  # no event per heartbeat


def test_agent_cannot_choose_its_server(client, server, enrolled):
    """Facts land on the server bound to the authenticated key, whatever the body says."""
    other = Server.objects.create(name="victim")
    _post(client, "heartbeat/", heartbeat_payload(hostname="spoof"), enrolled)
    other.refresh_from_db()
    assert other.last_heartbeat_at is None and other.reported_hostname == ""


def test_offline_detection_is_idempotent_and_notifies_once(client, server, enrolled, admin_user):
    _post(client, "heartbeat/", heartbeat_payload(), enrolled)
    Server.objects.filter(pk=server.pk).update(last_heartbeat_at=timezone.now() - timedelta(minutes=5))
    assert mark_silent_servers_offline() == [server.name]
    assert mark_silent_servers_offline() == []  # second run: no duplicate
    server.refresh_from_db()
    assert server.status == Server.Status.OFFLINE
    assert AuditEvent.objects.filter(action="server.offline").count() == 1
    assert Notification.objects.filter(event_type="server.offline", recipient=admin_user).count() == 1
    # Flaps back online then offline again while the notification is unread: still one notification.
    _post(client, "heartbeat/", heartbeat_payload(), enrolled)
    Server.objects.filter(pk=server.pk).update(last_heartbeat_at=timezone.now() - timedelta(minutes=5))
    mark_silent_servers_offline()
    assert Notification.objects.filter(event_type="server.offline").count() == 1
    assert AuditEvent.objects.filter(action="server.offline").count() == 2


def test_fresh_servers_not_marked_offline(client, server, enrolled):
    _post(client, "heartbeat/", heartbeat_payload(), enrolled)
    assert mark_silent_servers_offline() == []


def test_maintenance_server_is_not_online(client, server, enrolled):
    Server.objects.filter(pk=server.pk).update(maintenance_mode=True)
    _post(client, "heartbeat/", heartbeat_payload(), enrolled)
    server.refresh_from_db()
    assert server.effective_status == Server.Status.MAINTENANCE


def test_status_error_and_recovery(client, server, enrolled):
    _post(client, "heartbeat/", heartbeat_payload(), enrolled)
    _post(client, "status/", {"state": "error", "message": "disk full"}, enrolled)
    server.refresh_from_db()
    assert server.effective_status == Server.Status.ERROR and server.status_message == "disk full"
    _post(client, "heartbeat/", heartbeat_payload(), enrolled)  # heartbeats do not clear ERROR
    server.refresh_from_db()
    assert server.effective_status == Server.Status.ERROR
    _post(client, "status/", {"state": "running"}, enrolled)
    server.refresh_from_db()
    assert server.effective_status == Server.Status.ONLINE


def test_graceful_stop_marks_offline_immediately(client, server, enrolled):
    _post(client, "heartbeat/", heartbeat_payload(), enrolled)
    _post(client, "status/", {"state": "stopping"}, enrolled)
    server.refresh_from_db()
    assert server.effective_status == Server.Status.OFFLINE and server.last_heartbeat_at is not None


# ----------------------------------------------------------------- metrics
def test_metrics_stored(client, server, enrolled):
    now = int(time.time())
    samples = [metric_sample(timestamp=now - 60), metric_sample(timestamp=now)]
    data = _post(client, "metrics/", {"samples": samples}, enrolled).json()["data"]
    assert data == {"accepted": 2, "rejected": 0}
    m = ServerMetric.objects.filter(server=server).order_by("-timestamp").first()
    assert m.disk_free_bytes == 60 * 1024**3 and m.memory_available_bytes == 6 * 1024**3
    assert m.resolution == Resolution.RAW


def test_resent_metrics_are_deduplicated(client, server, enrolled):
    sample = metric_sample()
    _post(client, "metrics/", {"samples": [sample]}, enrolled)
    _post(client, "metrics/", {"samples": [sample]}, enrolled)
    assert ServerMetric.objects.filter(server=server).count() == 1


def test_out_of_window_samples_rejected(client, server, enrolled):
    now = int(time.time())
    samples = [metric_sample(timestamp=now + 3600), metric_sample(timestamp=now - 72 * 3600), metric_sample()]
    data = _post(client, "metrics/", {"samples": samples}, enrolled).json()["data"]
    assert data == {"accepted": 1, "rejected": 2}


@pytest.mark.parametrize("field,value", [("cpu_percent", 150), ("memory_percent", -1), ("disk_used_bytes", -5)])
def test_invalid_metric_values_rejected(client, enrolled, field, value):
    assert _post(client, "metrics/", {"samples": [metric_sample(**{field: value})]}, enrolled).status_code == 400


def test_too_many_samples_rejected(client, enrolled):
    assert _post(client, "metrics/", {"samples": [metric_sample()] * 121}, enrolled).status_code == 400


def test_rollup_and_retention(server):
    now = timezone.now().replace(minute=30, second=0, microsecond=0)
    base = now - timedelta(hours=3)
    for i, cpu in enumerate([10, 20, 30]):
        ServerMetric.objects.create(
            server=server, timestamp=base.replace(minute=i * 10), cpu_percent=cpu, memory_percent=50,
            memory_used_bytes=100, disk_percent=10, disk_used_bytes=1,
        )
    ServerMetric.objects.create(  # beyond raw retention
        server=server, timestamp=now - timedelta(hours=72), cpu_percent=1, memory_percent=1, memory_used_bytes=1,
        disk_percent=1, disk_used_bytes=1,
    )
    ServerMetric.objects.create(  # beyond hourly retention
        server=server, timestamp=now - timedelta(days=200), resolution=Resolution.HOURLY, cpu_percent=1,
        memory_percent=1, memory_used_bytes=1, disk_percent=1, disk_used_bytes=1,
    )
    result = rollup_and_prune(now)
    hourly = ServerMetric.objects.filter(resolution=Resolution.HOURLY, timestamp__gt=now - timedelta(days=1))
    bucket = hourly.get(timestamp=base.replace(minute=0))
    assert bucket.cpu_percent == pytest.approx(20)
    assert result["raw_deleted"] == 1 and result["hourly_deleted"] == 1
    # Idempotent: a second run creates nothing new.
    assert rollup_and_prune(now)["hourly_created"] == 0


# -------------------------------------------------------------------- jobs
def test_only_allowlisted_jobs_can_be_created(server, enrolled):
    with pytest.raises(job_service.JobError):
        job_service.create_job(server, DeploymentJob.JobType.DEPLOY_NATIVE)
    with pytest.raises(job_service.JobError):
        job_service.create_job(server, "run_shell")
    with pytest.raises(job_service.JobError):
        job_service.create_job(server, DeploymentJob.JobType.HEALTH_CHECK, {"url": "http://10.0.0.1/"})


def test_job_poll_returns_signed_envelopes_the_agent_accepts(client, server, enrolled):
    from codeon_agent.security.verification import verify_envelope

    from apps.agents import protocol

    job = job_service.create_job(server, DeploymentJob.JobType.RUNTIME_DETECTION)
    items = _post(client, "jobs/poll/", {"max_jobs": 5}, enrolled).json()["data"]["jobs"]
    assert len(items) == 1
    item = items[0]
    assert item["envelope"]["job_id"] == str(job.pk)
    assert verify_envelope(protocol.control_plane_public_key_b64(), item["envelope"], item["signature"])
    job.refresh_from_db()
    assert job.status == DeploymentJob.Status.CLAIMED and job.attempts == 1
    # Already-claimed jobs are not handed out twice.
    assert _post(client, "jobs/poll/", {}, enrolled).json()["data"]["jobs"] == []


def test_expired_jobs_are_not_dispatched(client, server, enrolled):
    job = job_service.create_job(server, DeploymentJob.JobType.COLLECT_METRICS)
    DeploymentJob.objects.filter(pk=job.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert _post(client, "jobs/poll/", {}, enrolled).json()["data"]["jobs"] == []
    job.refresh_from_db()
    assert job.status == DeploymentJob.Status.EXPIRED


def test_job_result_is_idempotent_and_applies_side_effects(client, server, enrolled):
    job = job_service.create_job(server, DeploymentJob.JobType.RUNTIME_DETECTION)
    _post(client, "jobs/poll/", {}, enrolled)
    result = {"status": "succeeded", "result": {"runtimes": {"php": "8.3.6"}, "docker": {"available": False}, "podman": {"available": True, "version": "4.9.3"}}}
    first = _post(client, f"jobs/{job.pk}/result/", result, enrolled).json()["data"]
    second = _post(client, f"jobs/{job.pk}/result/", result, enrolled).json()["data"]
    assert first["duplicate"] is False and second["duplicate"] is True
    server.refresh_from_db()
    assert server.runtimes == {"php": "8.3.6"} and server.podman_available


def test_failed_job_is_retried_then_fails(client, server, enrolled):
    job = job_service.create_job(server, DeploymentJob.JobType.HEALTH_CHECK, max_attempts=2)
    for expected in ("pending", "failed"):
        _post(client, "jobs/poll/", {}, enrolled)
        data = _post(client, f"jobs/{job.pk}/result/", {"status": "failed", "error": "nope"}, enrolled).json()["data"]
        assert data["status"] == expected


def test_agent_cannot_report_other_servers_job(client, server, enrolled):
    other = Server.objects.create(name="web-2")
    other_agent = enroll_agent(client, other)
    job = job_service.create_job(other, DeploymentJob.JobType.COLLECT_METRICS)
    signed_post(client, "/api/v1/agents/jobs/poll/", {}, other_agent[1], str(other_agent[0].pk))
    response = _post(client, f"jobs/{job.pk}/result/", {"status": "succeeded"}, enrolled)
    assert response.status_code == 404


def test_job_result_secrets_are_redacted(client, server, enrolled):
    job = job_service.create_job(server, DeploymentJob.JobType.HEALTH_CHECK)
    _post(client, "jobs/poll/", {}, enrolled)
    _post(client, f"jobs/{job.pk}/result/", {"status": "succeeded", "result": {"note": "DB_PASSWORD=hunter2"}}, enrolled)
    job.refresh_from_db()
    assert "hunter2" not in str(job.result)


def test_reaper_retries_and_fails_stale_claims(client, server, enrolled):
    job = job_service.create_job(server, DeploymentJob.JobType.COLLECT_METRICS, max_attempts=1, timeout_seconds=10)
    _post(client, "jobs/poll/", {}, enrolled)
    DeploymentJob.objects.filter(pk=job.pk).update(claimed_at=timezone.now() - timedelta(minutes=10))
    assert job_service.reap_stale_jobs()["failed"] == 1
    job.refresh_from_db()
    assert job.status == DeploymentJob.Status.FAILED


def test_revocation_cancels_pending_jobs(client, server, enrolled):
    from apps.agents.services.identity import revoke_agent

    job = job_service.create_job(server, DeploymentJob.JobType.COLLECT_METRICS)
    revoke_agent(server, user=None)
    job.refresh_from_db()
    assert job.status == DeploymentJob.Status.CANCELLED


# -------------------------------------------------------------------- logs
def test_agent_logs_ingested_and_redacted(client, server, enrolled):
    entries = [{"timestamp": int(time.time()), "level": "info", "logger": "codeon_agent", "message": "token coe_" + "x" * 40 + " DB_PASSWORD=abc"}]
    assert _post(client, "logs/", {"entries": entries}, enrolled).json()["data"]["accepted"] == 1
    entry = AgentLogEntry.objects.get()
    assert "abc" not in entry.message.split("DB_PASSWORD=")[1] and entry.server == server


def test_agent_log_level_validated(client, enrolled):
    entries = [{"timestamp": int(time.time()), "level": "shell", "message": "x"}]
    assert _post(client, "logs/", {"entries": entries}, enrolled).status_code == 400


@override_settings(CODEON_AGENT_LOG_RETENTION_DAYS=1)
def test_agent_log_retention(server):
    from apps.agents.services.logs import purge_old_logs

    AgentLogEntry.objects.create(server=server, timestamp=timezone.now() - timedelta(days=2), message="old")
    AgentLogEntry.objects.create(server=server, timestamp=timezone.now(), message="new")
    assert purge_old_logs() == 1
