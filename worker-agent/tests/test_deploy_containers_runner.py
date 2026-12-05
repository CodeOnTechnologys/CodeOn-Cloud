"""Docker/Podman adapters and the asynchronous deployment runner."""

from __future__ import annotations

import socket
import threading
import time
import uuid

import pytest

from codeon_agent.client import TransientError
from codeon_agent.deploy.models import AppActionPayload, CleanupPayload
from codeon_agent.deploy.runner import DeploymentRunner
from codeon_agent.jobs.dispatcher import ProcessedJobs
from codeon_agent.jobs.models import Envelope

from .deploy_helpers import Env, payload


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.fake.shutdown()


def _serving(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


# ------------------------------------------------------------- docker
def test_docker_deploy_builds_tagged_image_and_runs_on_loopback(env):
    spec = payload("docker")
    outcome = env.docker.deploy(spec, env.ctx())
    assert outcome.succeeded, outcome.error
    build = next(a for a in env.fake.argv_log if a[:2] == ["docker", "build"])
    assert f"codeon/demo:{spec.release_id}" in build and f"codeon.app=demo" in build
    run = next(a for a in env.fake.argv_log if a[:2] == ["docker", "run"])
    assert f"127.0.0.1:{outcome.result['port']}:8000" in run
    assert "no-new-privileges" in run and "--env-file" in run and "--privileged" not in run
    assert not any("/var/run/docker.sock" in arg for arg in run)
    assert _serving(outcome.result["port"])


def test_docker_second_release_blue_green_and_cleanup_only_own_images(env):
    first = env.docker.deploy(payload("docker"), env.ctx()).result
    second = env.docker.deploy(payload("docker"), env.ctx()).result
    assert second["slot"] != first["slot"] and not _serving(first["port"]) and _serving(second["port"])
    env.fake.docker_images.add("someoneelse/app:latest")
    env.docker.deploy(payload("docker"), env.ctx())
    env.docker.deploy(payload("docker"), env.ctx())
    result = env.docker.cleanup(CleanupPayload(app="demo", method="docker", keep=2))
    assert "someoneelse/app:latest" in env.fake.docker_images
    assert first["release_id"] in result["removed_images"]


def test_docker_unhealthy_container_is_stopped_old_keeps_serving(env):
    first = env.docker.deploy(payload("docker"), env.ctx()).result
    env.fake.unhealthy = True
    outcome = env.docker.deploy(payload("docker"), env.ctx())
    assert not outcome.succeeded and outcome.result["rolled_back"]
    assert _serving(first["port"])


def test_docker_unavailable_is_reported(env):
    env.fake.missing_tools = {"docker"}
    outcome = env.docker.deploy(payload("docker"), env.ctx())
    assert not outcome.succeeded and "docker is not available" in outcome.error


def test_compose_deploy_uses_validated_rewritten_file(env):
    env.fake.compose_config = {"services": {"web": {"image": "w"}, "worker": {"image": "w"}}, "volumes": {"data": {}}}
    spec = payload("docker", build={"compose_file_path": "compose.yaml", "compose_service": "web", "dockerfile_path": ""})
    outcome = env.docker.deploy(spec, env.ctx())
    assert outcome.succeeded, outcome.error
    up = next(a for a in env.fake.argv_log if a[:2] == ["docker", "compose"] and "up" in a)
    assert up[up.index("-p") + 1].startswith("codeon-demo-")
    rewritten = env.path(f"/opt/codeon/apps/demo/config/{spec.release_id}.compose.json").read_text()
    assert '"host_ip": "127.0.0.1"' in rewritten and '"codeon-demo-data"' in rewritten


def test_compose_with_privileged_service_rejected(env):
    env.fake.compose_config = {"services": {"web": {"image": "w", "privileged": True}}}
    spec = payload("docker", build={"compose_file_path": "compose.yaml", "compose_service": "web", "dockerfile_path": ""})
    outcome = env.docker.deploy(spec, env.ctx())
    assert not outcome.succeeded and "forbidden" in outcome.error and outcome.result["failed_stage"] == "building"
    assert not any(a[:2] == ["docker", "compose"] and "up" in a for a in env.fake.argv_log)


# ------------------------------------------------------------- podman
def test_podman_runs_rootless_as_app_user(env):
    outcome = env.podman.deploy(payload("podman"), env.ctx())
    assert outcome.succeeded, outcome.error
    run = next(a for a in env.fake.argv_log if a[0] == "runuser" and "run" in a)
    assert run[:3] == ["runuser", "-u", "codeon-app-demo"] and "podman" in run
    assert any(arg.startswith("XDG_RUNTIME_DIR=/run/user/") for arg in run)
    assert any(a[0] == "loginctl" and "enable-linger" in a for a in env.fake.argv_log)
    assert any(a[0] == "usermod" and "--add-subuids" in a for a in env.fake.argv_log)
    assert not any(a[0] == "docker" and a[1] in ("build", "run") for a in env.fake.argv_log)  # never via the Docker daemon


def test_container_app_actions(env):
    env.docker.deploy(payload("docker"), env.ctx())
    action = AppActionPayload(app="demo", method="docker")
    assert env.docker.app_action(action, "stop")["running"] is False


# ------------------------------------------------------------- runner
def _envelope(job_type: str, timeout: int = 600) -> Envelope:
    now = int(time.time())
    return Envelope(version=1, job_id=str(uuid.uuid4()), job_type=job_type, agent_id="a", server_id="s", payload={},
                    issued_at=now, expires_at=now + 600, timeout_seconds=timeout, attempt=1, idempotency_key="k")


def test_runner_executes_off_thread_and_reports(env, tmp_path):
    runner = DeploymentRunner(env.client, {"native": env.native}, ProcessedJobs(tmp_path / "p.json"))
    env_ = _envelope("deploy_native")
    future = runner.submit(env_, payload())
    assert future is not None
    future.result(timeout=30)
    assert env.client.results[env_.job_id]["status"] == "succeeded"
    assert runner.processed.get(env_.job_id)["unsent"] is False


def test_heartbeat_continues_during_long_deployment(env, tmp_path):
    """The main loop keeps running while a slow build is in progress."""
    env.fake.build_delay = 1.5
    runner = DeploymentRunner(env.client, {"native": env.native}, ProcessedJobs(tmp_path / "p.json"))
    future = runner.submit(_envelope("deploy_native"), payload())
    beats = []
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        beats.append(time.monotonic())  # stands in for scheduler.run_once() on the main thread
        time.sleep(0.1)
    assert not future.done() and len(beats) >= 8
    assert runner.busy_apps == ["demo"]
    future.result(timeout=30)
    assert runner.busy_apps == []


def test_jobs_for_same_app_are_serialized_not_rejected(env, tmp_path):
    """A cleanup and a deployment claimed together run one after the other."""
    env.fake.build_delay = 0.5
    runner = DeploymentRunner(env.client, {"native": env.native}, ProcessedJobs(tmp_path / "p.json"), max_workers=2)
    first_env, second_env = _envelope("deploy_native"), _envelope("deploy_native")
    first = runner.submit(first_env, payload())
    second = runner.submit(second_env, payload())
    assert runner.busy_apps == ["demo"]
    first.result(timeout=30)
    second.result(timeout=30)
    assert env.client.results[first_env.job_id]["status"] == "succeeded"
    assert env.client.results[second_env.job_id]["status"] == "succeeded"
    slots = {env.client.results[j]["result"]["slot"] for j in (first_env.job_id, second_env.job_id)}
    assert slots == {"blue", "green"}  # sequential blue/green, never overlapping
    assert runner.busy_apps == []


def test_duplicate_submission_ignored(env, tmp_path):
    env.fake.build_delay = 0.5
    runner = DeploymentRunner(env.client, {"native": env.native}, ProcessedJobs(tmp_path / "p.json"))
    envelope = _envelope("deploy_native")
    first = runner.submit(envelope, payload())
    assert runner.submit(envelope, payload()) is None
    first.result(timeout=30)


def test_result_persisted_and_resent_after_network_failure(env, tmp_path):
    class Flaky(type(env.client)):
        def __init__(self):
            super().__init__()
            self.fail = True

        def submit_result(self, job_id, body):
            if self.fail:
                raise TransientError("network_error", "down")
            return super().submit_result(job_id, body)

    client = Flaky()
    env.native.helper = env.helper
    runner = DeploymentRunner(client, {"native": env.native}, ProcessedJobs(tmp_path / "p.json"))
    envelope = _envelope("deploy_native")
    runner.submit(envelope, payload()).result(timeout=30)
    assert envelope.job_id not in client.results and runner.processed.get(envelope.job_id)["unsent"] is True
    # After a restart the stored outcome is still there and gets delivered.
    client.fail = False
    restarted = DeploymentRunner(client, {"native": env.native}, ProcessedJobs(tmp_path / "p.json"))
    assert restarted.resend_unsent() == 1
    assert client.results[envelope.job_id]["status"] == "succeeded"


def test_unsupported_method_fails_cleanly(env, tmp_path):
    runner = DeploymentRunner(env.client, {"native": env.native}, ProcessedJobs(tmp_path / "p.json"))
    envelope = _envelope("deploy_docker")
    runner.submit(envelope, payload("docker")).result(timeout=10)
    assert env.client.results[envelope.job_id]["status"] == "failed"


def test_progress_reports_are_batched_and_bounded(env):
    from codeon_agent.deploy import context as ctx_module

    env.fake.build_lines = [f"line {i}" for i in range(1000)]
    env.native.deploy(payload(), env.ctx())
    sizes = [len(p.get("logs", [])) for p in env.client.posts]
    assert max(sizes) <= 500 and sum(sizes) >= 1000
    assert all(len(line["message"]) <= ctx_module.MAX_LINE for p in env.client.posts for line in p.get("logs", []))


def test_scheduler_routes_deploy_jobs_to_runner(env, tmp_path, identity, cp_key, config, store):
    """End-to-end on the agent: signed deploy envelope → dispatcher validation →
    runner → result, while run_once returns immediately."""
    from codeon_agent.jobs.dispatcher import JobDispatcher
    from codeon_agent.scheduler import AgentRuntime

    from .conftest import make_envelope, sign_job
    from .test_scheduler import FakeClient, FakeCollector, FakeDetector

    spec = payload()
    body = spec.model_dump()
    envelope = make_envelope(identity, job_type="deploy_native", payload=body, timeout_seconds=600)
    client = FakeClient()
    client.jobs = [sign_job(cp_key, envelope)]
    client.post = env.client.post
    processed = ProcessedJobs(tmp_path / "proc.json")
    runner = DeploymentRunner(client, {"native": env.native}, processed)
    dispatcher = JobDispatcher(identity, {}, processed, async_types=runner.job_types)
    rt = AgentRuntime(config, client, store, identity, FakeCollector(), FakeDetector(), dispatcher, runner=runner)
    started = time.monotonic()
    rt.run_once()
    assert time.monotonic() - started < 5  # did not wait for the deployment
    for _ in range(100):
        if envelope["job_id"] in client.results:
            break
        time.sleep(0.1)
    assert client.results[envelope["job_id"]]["status"] == "succeeded"
    assert "s3cret-value-123" not in str(processed.get(envelope["job_id"]))  # secrets never persisted
