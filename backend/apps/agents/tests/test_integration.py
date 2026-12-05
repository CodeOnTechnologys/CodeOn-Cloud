"""End-to-end: the real Worker Agent package talking to the real Control Plane.

httpx.WSGITransport routes the agent's HTTP requests into Django in-process,
so every byte goes through the production code paths on both sides
(canonicalization, Ed25519 signing/verification, nonce store, Pydantic
schemas, services, job envelope signing). No network or mocks in between.
"""

from __future__ import annotations

import time

import httpx
import pytest
from django.core.handlers.wsgi import WSGIHandler

from codeon_agent.client import ControlPlaneClient, RevokedError
from codeon_agent.config import AgentConfig, default_disk_path
from codeon_agent.enrollment import enroll
from codeon_agent.heartbeat import build_heartbeat
from codeon_agent.identity import IdentityStore
from codeon_agent.jobs.dispatcher import JobDispatcher, ProcessedJobs
from codeon_agent.jobs.handlers import HandlerContext, build_handlers
from codeon_agent.metrics.collector import MetricsCollector
from codeon_agent.runtime.detection import RuntimeDetector
from codeon_agent.scheduler import EXIT_REVOKED, AgentRuntime

from apps.agents.models import Agent, AgentLogEntry
from apps.agents.services import identity as identity_service
from apps.agents.services import jobs as job_service
from apps.deployments.models import DeploymentJob
from apps.monitoring.models import ServerMetric
from apps.servers.models import Server

pytestmark = pytest.mark.django_db


@pytest.fixture
def agent_env(tmp_path):
    config = AgentConfig(control_plane_url="https://testserver", state_dir=tmp_path / "agent-state")
    store = IdentityStore(config.state_dir)
    transport = httpx.WSGITransport(app=WSGIHandler())

    def make_client():
        return ControlPlaneClient(config, store, transport=transport)

    return config, store, make_client


def test_full_agent_lifecycle(auth_client, agent_env):
    config, store, make_client = agent_env

    # 1. Administrator creates a server through the UI.
    auth_client.post("/servers/new/", {"name": "integration-vps", "location": "Test"})
    server = Server.objects.get(name="integration-vps")
    assert server.effective_status == Server.Status.PENDING_ENROLLMENT

    # 2. Administrator generates an enrollment token (shown once).
    issued = identity_service.create_enrollment(server, user=None, ttl_seconds=300)

    # 3. The agent enrolls: key generated locally, proof-of-possession signed.
    client = make_client()
    identity = enroll(client, store, issued.token)
    agent = Agent.objects.get(pk=identity.agent_id)
    assert agent.server == server and agent.status == Agent.Status.ACTIVE
    server.refresh_from_db()
    assert server.effective_status == Server.Status.OFFLINE  # not online until a heartbeat

    # A restart reuses the same identity.
    reloaded = IdentityStore(config.state_dir).load()
    assert reloaded.agent_id == identity.agent_id

    # 4. Signed heartbeat with real system facts from this machine.
    collector = MetricsCollector(default_disk_path())
    detector = RuntimeDetector()
    client.identity = reloaded
    response = client.heartbeat(build_heartbeat(collector, detector))
    assert response["server_status"] == "online"
    server.refresh_from_db()
    assert server.effective_status == Server.Status.ONLINE and server.os_name

    # 5. Real metrics sample stored.
    time.sleep(0.2)
    assert client.send_metrics([collector.collect()])["accepted"] == 1
    assert ServerMetric.objects.filter(server=server).count() == 1

    # 6. Dashboard reflects the verified status.
    dashboard = auth_client.get("/")
    assert b"integration-vps" in dashboard.content and b"Online" in dashboard.content

    # 7. Job round-trip: CP signs, agent verifies, executes, reports.
    job = job_service.create_job(server, DeploymentJob.JobType.REPORT_AGENT_STATUS)
    dispatcher = JobDispatcher(
        reloaded,
        build_handlers(HandlerContext(collector, detector, config.state_dir, time.time(), lambda: {"note": "it"})),
        ProcessedJobs(config.state_dir / "processed.json"),
    )
    items = client.poll_jobs()
    assert len(items) == 1
    envelope, payload = dispatcher.validate(items[0])
    outcome, _ = dispatcher.execute(envelope, payload)
    client.submit_result(envelope.job_id, outcome.model_dump(exclude_none=True))
    job.refresh_from_db()
    assert job.status == DeploymentJob.Status.SUCCEEDED and job.result["note"] == "it"

    # 8. Logs shipped.
    client.ship_logs([{"timestamp": int(time.time()), "level": "info", "logger": "codeon_agent", "message": "hello"}])
    assert AgentLogEntry.objects.filter(server=server, message="hello").exists()

    # 9. Key rotation via the real client and server.
    from codeon_agent.security import signing

    new_key = signing.generate_private_key()
    store.save_pending(new_key)
    reloaded.pending_private_key = new_key
    client.rotate_key(new_key)
    store.promote_pending(reloaded)
    agent.refresh_from_db()
    assert agent.public_key == signing.public_key_b64(new_key)
    client.heartbeat(build_heartbeat(collector, detector))  # signed with the new key

    # 10. Administrator revokes; every subsequent request is rejected.
    auth_client.post(f"/servers/{server.pk}/revoke/", {"confirm_name": "integration-vps"})
    with pytest.raises(RevokedError):
        client.heartbeat(build_heartbeat(collector, detector))
    server.refresh_from_db()
    assert server.effective_status == Server.Status.PENDING_ENROLLMENT


def test_runtime_loop_against_real_control_plane(agent_env, server):
    """AgentRuntime.run_once with real components: heartbeat, metrics, job
    poll and execution all succeed; revocation stops the loop."""
    config, store, make_client = agent_env
    issued = identity_service.create_enrollment(server, user=None)
    client = make_client()
    identity = enroll(client, store, issued.token)
    client.identity = identity
    collector, detector = MetricsCollector(default_disk_path()), RuntimeDetector()
    holder = {}
    dispatcher = JobDispatcher(
        identity,
        build_handlers(HandlerContext(collector, detector, config.state_dir, time.time(), lambda: holder["rt"].status_snapshot())),
        ProcessedJobs(config.state_dir / "processed.json"),
    )
    rt = AgentRuntime(config, client, store, identity, collector, detector, dispatcher)
    holder["rt"] = rt
    job = job_service.create_job(server, DeploymentJob.JobType.HEALTH_CHECK)

    rt.run_once()
    server.refresh_from_db()
    job.refresh_from_db()
    assert server.effective_status == Server.Status.ONLINE
    assert ServerMetric.objects.filter(server=server).exists()
    assert job.status == DeploymentJob.Status.SUCCEEDED, job.error_message
    assert job.result["healthy"] is True

    identity_service.revoke_agent(server, user=None)
    for t in rt.tasks:
        t.next_due = 0
    rt.run_once()
    assert rt.stopped and rt.exit_code == EXIT_REVOKED


def test_enrollment_with_wrong_token_via_real_client(agent_env, server):
    from codeon_agent.client import AuthError

    _, store, make_client = agent_env
    identity_service.create_enrollment(server, user=None)
    with pytest.raises(AuthError):
        enroll(make_client(), store, "coe_" + "w" * 43)
    assert not store.exists()
