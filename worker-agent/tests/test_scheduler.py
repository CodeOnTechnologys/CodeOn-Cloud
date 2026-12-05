"""Scheduler: backoff, jitter, reconnect, buffering, revocation, shutdown."""

from __future__ import annotations

import random
import threading

import pytest

from codeon_agent.client import RevokedError, TransientError
from codeon_agent.jobs.dispatcher import JobDispatcher, ProcessedJobs
from codeon_agent.scheduler import EXIT_REVOKED, AgentRuntime, Backoff

from .conftest import make_envelope, sign_job


# ------------------------------------------------------------------ backoff
def test_backoff_doubles_and_caps_without_jitter():
    b = Backoff(base=2, cap=60, jitter=0)
    assert [b.next() for _ in range(7)] == [2, 4, 8, 16, 32, 60, 60]
    b.reset()
    assert b.next() == 2


def test_backoff_jitter_stays_within_bounds():
    b = Backoff(base=2, cap=60, jitter=0.2, rng=random.Random(42))
    delays = [b.next() for _ in range(10)]
    expected = [2, 4, 8, 16, 32, 60, 60, 60, 60, 60]
    for d, e in zip(delays, expected, strict=True):
        assert e * 0.8 - 1e-9 <= d <= min(60, e * 1.2)
    assert len({round(d, 6) for d in delays}) > 5  # actually randomized


def test_jitter_desynchronizes_agents():
    a = Backoff(rng=random.Random(1))
    b = Backoff(rng=random.Random(2))
    assert [a.next() for _ in range(4)] != [b.next() for _ in range(4)]


# ------------------------------------------------------------- test doubles
class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail_with: Exception | None = None
        self.jobs: list[dict] = []
        self.results: dict[str, dict] = {}
        self.metrics_batches: list[list] = []

    def _call(self, name):
        self.calls.append(name)
        if self.fail_with is not None:
            raise self.fail_with

    def heartbeat(self, payload):
        self._call("heartbeat")
        return {"heartbeat_interval": 30}

    def send_metrics(self, samples):
        self._call("metrics")
        self.metrics_batches.append(list(samples))
        return {}

    def report_status(self, state, message=""):
        self._call(f"status:{state}")
        return {}

    def poll_jobs(self, max_jobs=5):
        self._call("poll")
        jobs, self.jobs = self.jobs, []
        return jobs

    def submit_result(self, job_id, result):
        self._call("result")
        self.results[job_id] = result
        return {}

    def ship_logs(self, entries):
        self._call("logs")
        return {}


class FakeCollector:
    disk_path = "/"

    def __init__(self) -> None:
        self.n = 0

    def collect(self):
        self.n += 1
        return {"timestamp": 1700000000 + self.n}

    def system_info(self):
        return {"hostname": "h", "os_name": "Linux"}


class FakeDetector:
    def detect(self, force=False):
        return {"runtimes": {}, "docker": {"available": False}, "podman": {"available": False}}


@pytest.fixture
def runtime_factory(config, store, identity, tmp_path):
    def make(client=None, handlers=None):
        client = client or FakeClient()
        clock = FakeClock()
        dispatcher = JobDispatcher(
            identity, handlers or {"report_agent_status": lambda p: {"ok": 1}}, ProcessedJobs(tmp_path / "p.json")
        )
        rt = AgentRuntime(
            config, client, store, identity, FakeCollector(), FakeDetector(), dispatcher,
            clock=clock, rng=random.Random(0),
        )
        rt.backoff.jitter = 0  # deterministic delays for assertions
        return rt, client, clock

    return make


def test_first_cycle_runs_all_tasks(runtime_factory):
    rt, client, _ = runtime_factory()
    rt.run_once()
    assert {"heartbeat", "metrics", "poll"} <= set(client.calls)


def test_reconnect_with_exponential_backoff(runtime_factory):
    rt, client, clock = runtime_factory()
    client.fail_with = TransientError("network_error", "down")
    delays = []
    real_next = rt.backoff.next
    rt.backoff.next = lambda: delays.append(real_next()) or delays[-1]
    for _ in range(7):
        clock.now = max(clock.now, rt.blocked_until)  # wake exactly at the retry deadline
        rt.run_once()
    assert delays == [2, 4, 8, 16, 32, 60, 60]  # capped at max_backoff
    # Network comes back: the next probe succeeds and backoff resets.
    client.fail_with = None
    clock.now = rt.blocked_until
    rt.run_once()
    assert rt.consecutive_failures == 0 and rt.backoff.attempt == 0 and rt.blocked_until == 0


def test_heartbeat_retries_at_backoff_deadline_not_interval(runtime_factory):
    rt, client, clock = runtime_factory()
    client.fail_with = TransientError("timeout", "t")
    wait = rt.run_once()
    assert wait <= 2.0 + 1e-6  # not the 30s heartbeat interval


def test_metrics_are_buffered_while_offline_and_flushed(runtime_factory):
    rt, client, clock = runtime_factory()
    client.fail_with = TransientError("network_error", "down")
    for _ in range(4):
        task = next(t for t in rt.tasks if t.name == "metrics")
        task.next_due = clock.now
        rt.blocked_until = 0  # let the send attempt happen each round
        rt.run_once()
        clock.now += 30
    assert len(rt.metrics_buffer) == 4
    client.fail_with = None
    rt.blocked_until = 0
    for t in rt.tasks:
        t.next_due = clock.now
    rt.run_once()
    assert client.metrics_batches[-1] and len(client.metrics_batches[-1]) == 5
    assert len(rt.metrics_buffer) == 0


def test_metrics_buffer_is_bounded(runtime_factory, config):
    rt, client, clock = runtime_factory()
    client.fail_with = TransientError("x", "y")
    for _ in range(config.max_buffered_samples + 50):
        rt._metrics()
        rt.blocked_until = 0
    assert len(rt.metrics_buffer) == config.max_buffered_samples


def test_revocation_stops_agent(runtime_factory):
    rt, client, _ = runtime_factory()
    client.fail_with = RevokedError("agent_revoked", "revoked", 403)
    rt.run_once()
    assert rt.stopped and rt.exit_code == EXIT_REVOKED


def test_jobs_executed_and_results_reported(runtime_factory, identity, cp_key):
    rt, client, _ = runtime_factory()
    env = make_envelope(identity)
    client.jobs = [sign_job(cp_key, env)]
    rt.run_once()
    assert client.results[env["job_id"]]["status"] == "succeeded"


def test_rejected_job_reported_as_failed(runtime_factory, identity, cp_key):
    rt, client, _ = runtime_factory()
    env = make_envelope(identity, job_type="run_shell")
    client.jobs = [sign_job(cp_key, env)]
    rt.run_once()
    assert client.results[env["job_id"]]["status"] == "failed"


def test_forged_job_not_reported_or_run(runtime_factory, identity):
    from codeon_agent.security import signing

    rt, client, _ = runtime_factory()
    env = make_envelope(identity)
    client.jobs = [sign_job(signing.generate_private_key(), env)]
    rt.run_once()
    assert env["job_id"] not in client.results


def test_server_supplied_intervals_are_bounded(runtime_factory):
    rt, _, _ = runtime_factory()
    rt._apply_intervals({"heartbeat_interval": 1, "metrics_interval": 45, "job_poll_interval": 10**9})
    assert rt.intervals["heartbeat_interval"] == 30 and rt.intervals["metrics_interval"] == 45
    assert rt.intervals["job_poll_interval"] == 10


def test_graceful_shutdown_reports_stopping(runtime_factory):
    rt, client, _ = runtime_factory()
    rt.clock = __import__("time").monotonic  # real time for the threaded loop
    thread = threading.Thread(target=rt.run)
    thread.start()
    rt.stop()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert client.calls[0] == "status:running" and client.calls[-1] == "status:stopping"
    assert rt.exit_code == 0


def test_key_rotation_success(runtime_factory, store, identity):
    from codeon_agent.security import signing

    class RotatingClient(FakeClient):
        def rotate_key(self, new_key):
            self._call("rotate")
            return {"agent_id": identity.agent_id}

    rt, client, _ = runtime_factory(RotatingClient())
    old = signing.public_key_b64(identity.private_key)
    assert rt.rotate_key()
    loaded = store.load()
    assert signing.public_key_b64(loaded.private_key) != old and loaded.pending_private_key is None


def test_key_rotation_unknown_outcome_keeps_pending(runtime_factory, store):
    class FlakyClient(FakeClient):
        def rotate_key(self, new_key):
            raise TransientError("timeout", "lost response")

    rt, _, _ = runtime_factory(FlakyClient())
    assert not rt.rotate_key()
    assert store.pending_path.exists()
