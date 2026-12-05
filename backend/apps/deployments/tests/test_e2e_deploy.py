"""End-to-end deployment: Control Plane ↔ real Worker Agent ↔ root helper.

Real: Django views and services, signed agent protocol, AgentRuntime,
DeploymentRunner (worker thread), NativeAdapter, HelperOps (file layout,
unit/env/upstream rendering), health checks over real TCP/HTTP sockets.

Simulated (``worker-agent/tests/fakesystem.py``): the Linux commands
themselves (useradd, systemd, nginx, git). This is the closest to a full
deployment that can run on the Windows development machine; it does NOT
replace running the same flow on Ubuntu/Debian.
"""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

import httpx
import pytest
from django.core.handlers.wsgi import WSGIHandler

AGENT_DIR = Path(__file__).resolve().parents[4] / "worker-agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

from codeon_agent.client import ControlPlaneClient  # noqa: E402
from codeon_agent.config import AgentConfig  # noqa: E402
from codeon_agent.deploy.adapters.native import NativeAdapter  # noqa: E402
from codeon_agent.deploy.runner import DeploymentRunner  # noqa: E402
from codeon_agent.deploy.state import AppStateStore  # noqa: E402
from codeon_agent.enrollment import enroll  # noqa: E402
from codeon_agent.identity import IdentityStore  # noqa: E402
from codeon_agent.jobs.dispatcher import JobDispatcher, ProcessedJobs  # noqa: E402
from codeon_agent.privileged.ipc import LocalHelperClient  # noqa: E402
from codeon_agent.privileged.ops import HelperConfig, HelperOps  # noqa: E402
from codeon_agent.scheduler import AgentRuntime  # noqa: E402
from tests.fakesystem import FakeSystem  # noqa: E402  (worker-agent/tests)
from tests.test_scheduler import FakeCollector, FakeDetector  # noqa: E402

from apps.agents.services.identity import create_enrollment  # noqa: E402
from apps.deployments.models import Deployment, DeploymentJob, Release  # noqa: E402
from apps.deployments.state_machine import DeploymentStatus as S  # noqa: E402
from apps.monitoring.models import ApplicationHealth  # noqa: E402
from apps.projects.models import Project  # noqa: E402
from apps.servers.models import Server  # noqa: E402

pytestmark = pytest.mark.django_db(transaction=True)


def _serving(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


class RealCollector(FakeCollector):
    """Heartbeats need valid system facts for the Control Plane schema."""

    def system_info(self):
        return {"hostname": "e2e", "os_name": "Ubuntu", "os_version": "24.04", "kernel_version": "6.8",
                "architecture": "x86_64", "python_version": "3.12.3", "cpu_count": 2,
                "memory_total_bytes": 2 * 1024**3, "disk_total_bytes": 20 * 1024**3,
                "boot_time": int(time.time()) - 100, "uptime_seconds": 100, "network_interfaces": []}

    def collect(self):
        now = int(time.time())
        return {"timestamp": now, "cpu_percent": 5.0, "memory_total_bytes": 100, "memory_used_bytes": 50,
                "memory_available_bytes": 50, "memory_percent": 50.0, "disk_total_bytes": 100, "disk_used_bytes": 10,
                "disk_free_bytes": 90, "disk_percent": 10.0}


@pytest.fixture
def stack(tmp_path, admin_user):
    server = Server.objects.create(name="e2e-vps")
    config = AgentConfig(control_plane_url="https://testserver", state_dir=tmp_path / "agent")
    store = IdentityStore(config.state_dir)
    client = ControlPlaneClient(config, store, transport=httpx.WSGITransport(app=WSGIHandler()))
    identity = enroll(client, store, create_enrollment(server, user=admin_user).token)
    client.identity = identity

    fake = FakeSystem(tmp_path / "root")
    (tmp_path / "root").mkdir()
    ops = HelperOps(HelperConfig(fs_prefix=str(tmp_path / "root")), runner=fake, which=fake.which)
    helper = LocalHelperClient(ops)
    native = NativeAdapter(helper, AppStateStore(config.state_dir), health_sleep=lambda _s: None)
    processed = ProcessedJobs(config.state_dir / "processed.json")
    runner = DeploymentRunner(client, {"native": native}, processed, max_workers=1)
    dispatcher = JobDispatcher(identity, {}, processed, async_types=runner.job_types)
    runtime = AgentRuntime(config, client, store, identity, RealCollector(), FakeDetector(), dispatcher, runner=runner)
    runtime._heartbeat()  # online, via a real signed heartbeat
    server.refresh_from_db()
    assert server.effective_status == "online"

    project = Project.objects.create(
        name="Shop", slug="shop", server=server, framework="flask",
        repository_url="https://github.com/example/shop.git", branch="main",
        install_command="pip install -r requirements.txt", start_command="gunicorn -b 127.0.0.1:$PORT app:app",
        health_check_path="/health", health_check_retries=3, health_check_interval_seconds=1,
    )
    yield type("Stack", (), {"server": server, "project": project, "runtime": runtime, "runner": runner, "fake": fake,
                              "native": native, "client": client})
    fake.shutdown()
    runner.shutdown(wait=True)


def _drive(stack, deployment_id=None, timeout=30):
    """Let the agent claim work, then wait until its runner is idle."""
    for t in stack.runtime.tasks:
        t.next_due = 0
    stack.runtime.run_once()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not stack.runner.busy_apps:
            break
        time.sleep(0.05)
    assert not stack.runner.busy_apps, "agent did not finish in time"
    if deployment_id:
        return Deployment.objects.get(pk=deployment_id)
    return None


def test_full_deployment_lifecycle(auth_client, stack):
    project = stack.project

    # 1-4. Trigger from the UI → signed job → agent executes off-thread.
    response = auth_client.post(f"/projects/{project.pk}/deploy/")
    first = Deployment.objects.get(project=project)
    assert response.status_code == 302 and first.status == S.QUEUED
    first = _drive(stack, first.pk)

    # 5-9. Progress reported, health check passed, traffic switched, success.
    assert first.status == S.SUCCESSFUL, first.error_message
    assert first.commit_sha == "a" * 40 and first.health_check_result["passed"] is True
    stages = list(first.logs.filter(stream="system").values_list("stage", flat=True).distinct())
    assert {"cloning", "building", "health_checking", "switching_traffic"} <= set(stages)
    assert first.logs.filter(stream="build").exists()
    release1 = Release.objects.get(deployment=first)
    assert release1.status == Release.Status.ACTIVE and _serving(release1.artifact["port"])
    assert ApplicationHealth.objects.get(project=project).status == "healthy"
    assert f"127.0.0.1:{release1.artifact['port']};" in (stack.fake.root / "etc/nginx/codeon/upstreams/shop.conf").read_text()

    # Cleanup job scheduled by the success is processed by the agent too.
    _drive(stack)
    assert DeploymentJob.objects.filter(job_type="cleanup_release", status="succeeded").exists()

    # Second deployment: blue/green, previous release kept for rollback.
    auth_client.post(f"/projects/{project.pk}/deploy/")
    second = _drive(stack, Deployment.objects.filter(project=project).order_by("-number").first().pk)
    assert second.status == S.SUCCESSFUL
    release2 = Release.objects.get(deployment=second)
    release1.refresh_from_db()
    assert release1.status == Release.Status.AVAILABLE and release2.status == Release.Status.ACTIVE
    assert release2.artifact["slot"] != release1.artifact["slot"]
    assert _serving(release2.artifact["port"]) and not _serving(release1.artifact["port"])
    _drive(stack)  # cleanup

    # 10. Rollback through the UI.
    auth_client.post(f"/projects/{project.pk}/rollback/", {"release": str(release1.pk)})
    rollback = _drive(stack, Deployment.objects.get(project=project, trigger="rollback").pk)
    assert rollback.status == S.SUCCESSFUL, rollback.error_message
    release1.refresh_from_db()
    release2.refresh_from_db()
    assert release1.status == Release.Status.ACTIVE and release2.status == Release.Status.AVAILABLE
    state = stack.native.states.load("shop")
    assert state.active_release == release1.release_id and _serving(state.slots[state.active_slot].port)

    # A broken release is rolled back automatically; the current one keeps serving.
    stack.fake.unhealthy = True
    auth_client.post(f"/projects/{project.pk}/deploy/")
    broken = _drive(stack, Deployment.objects.filter(project=project).order_by("-number").first().pk)
    assert broken.status == S.ROLLED_BACK and broken.failed_stage == "health_checking", broken.error_message
    release1.refresh_from_db()
    assert release1.status == Release.Status.ACTIVE and _serving(state.slots[state.active_slot].port)

    # App actions round-trip.
    stack.fake.unhealthy = False
    auth_client.post(f"/projects/{project.pk}/actions/stop/")
    _drive(stack)
    assert ApplicationHealth.objects.get(project=project).status == "stopped"
    auth_client.post(f"/projects/{project.pk}/actions/start/")
    _drive(stack)
    assert ApplicationHealth.objects.get(project=project).status == "healthy"


def test_build_failure_reported_with_logs(auth_client, stack):
    stack.fake.fail_build_on = "pip install"
    auth_client.post(f"/projects/{stack.project.pk}/deploy/")
    d = _drive(stack, Deployment.objects.get(project=stack.project).pk)
    assert d.status == S.FAILED and d.failed_stage == "building"
    assert d.logs.filter(message__contains="build step failed").exists()
    assert not Release.objects.filter(project=stack.project, status="active").exists()


def test_cancel_during_build(auth_client, stack):
    stack.fake.build_delay = 1.0
    auth_client.post(f"/projects/{stack.project.pk}/deploy/")
    d = Deployment.objects.get(project=stack.project)
    for t in stack.runtime.tasks:
        t.next_due = 0
    stack.runtime.run_once()
    deadline = time.monotonic() + 10
    while Deployment.objects.get(pk=d.pk).status != S.BUILDING and time.monotonic() < deadline:
        time.sleep(0.05)
    auth_client.post(f"/projects/{stack.project.pk}/deployments/{d.pk}/cancel/")
    d = _drive(stack, d.pk)
    assert d.status == S.CANCELLED
    assert not any(a[:2] == ["systemctl", "start"] for a in stack.fake.argv_log)
