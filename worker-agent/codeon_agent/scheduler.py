"""The agent's main loop.

A single thread runs periodic tasks (heartbeat, metrics, job polling, log
shipping, key rotation). Network failures put *all* network tasks into a
shared exponential backoff with jitter (2s, 4s, 8s … capped), so a dead
Control Plane is probed gently and thousands of agents do not reconnect in
lock-step. Metrics keep being collected while offline into a bounded buffer
and are uploaded in a batch once the connection returns.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .client import AuthError, ControlPlaneClient, ProtocolError, RevokedError, TransientError
from .config import AgentConfig
from .heartbeat import build_heartbeat
from .identity import Identity, IdentityStore
from .jobs.dispatcher import JobDispatcher, JobRejected
from .logging_config import ShippingBuffer
from .metrics.collector import MetricsCollector
from .runtime.detection import RuntimeDetector
from .security import signing
from .service.linux import sd_notify

logger = logging.getLogger("codeon_agent.scheduler")

EXIT_OK = 0
EXIT_REVOKED = 3


class Backoff:
    """Capped exponential backoff with ±jitter: base·2^n, never above ``cap``."""

    def __init__(self, base: float = 2.0, cap: float = 60.0, jitter: float = 0.2, rng: random.Random | None = None) -> None:
        self.base, self.cap, self.jitter = base, cap, jitter
        self.rng = rng or random.Random()
        self.attempt = 0

    def next(self) -> float:
        delay = min(self.cap, self.base * (2**self.attempt))
        self.attempt = min(self.attempt + 1, 32)
        spread = delay * self.jitter
        return max(self.base / 2, min(self.cap, delay + self.rng.uniform(-spread, spread)))

    def reset(self) -> None:
        self.attempt = 0


@dataclass
class _Task:
    name: str
    interval: Callable[[], float]
    run: Callable[[], None]
    next_due: float = 0.0


class AgentRuntime:
    def __init__(
        self,
        config: AgentConfig,
        client: ControlPlaneClient,
        store: IdentityStore,
        identity: Identity,
        collector: MetricsCollector,
        detector: RuntimeDetector,
        dispatcher: JobDispatcher,
        log_buffer: ShippingBuffer | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        runner: Any = None,
    ) -> None:
        self.config = config
        self.client = client
        self.store = store
        self.identity = identity
        self.collector = collector
        self.detector = detector
        self.dispatcher = dispatcher
        self.log_buffer = log_buffer
        self.runner = runner  # DeploymentRunner: long jobs run off this loop
        self.clock = clock
        self.stop_event = threading.Event()
        self.backoff = Backoff(config.base_backoff, config.max_backoff, rng=rng)
        self.blocked_until = 0.0
        self.metrics_buffer: deque[dict] = deque(maxlen=config.max_buffered_samples)
        self.exit_code = EXIT_OK
        self.consecutive_failures = 0
        self.last_error = ""
        self.intervals = {
            "heartbeat_interval": float(config.heartbeat_interval),
            "metrics_interval": float(config.metrics_interval),
            "job_poll_interval": float(config.job_poll_interval),
        }
        self.tasks = [
            _Task("heartbeat", lambda: self.intervals["heartbeat_interval"], self._heartbeat),
            _Task("metrics", lambda: self.intervals["metrics_interval"], self._metrics),
            _Task("jobs", lambda: self.intervals["job_poll_interval"], self._jobs),
            _Task("logs", lambda: float(config.log_ship_interval), self._ship_logs),
            _Task("key_rotation", lambda: 6 * 3600.0, self._maybe_rotate_key),
            _Task("resend_results", lambda: 30.0, self._resend_results),
        ]

    # ------------------------------------------------------------ control
    def stop(self) -> None:
        self.stop_event.set()

    @property
    def stopped(self) -> bool:
        return self.stop_event.is_set()

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "buffered_metric_samples": len(self.metrics_buffer),
            "buffered_log_entries": len(self.log_buffer) if self.log_buffer is not None else 0,
            "consecutive_network_failures": self.consecutive_failures,
            "last_error": self.last_error,
            "network_backoff_active": self.clock() < self.blocked_until,
            "deployments_running": self.runner.busy_apps if self.runner is not None else [],
        }

    # -------------------------------------------------------------- loop
    def run(self) -> int:
        logger.info("agent starting agent_id=%s server=%s", self.identity.agent_id, self.identity.server_name)
        self._network("startup_status", lambda: self.client.report_status("running"))
        sd_notify("READY=1")
        try:
            while not self.stopped:
                wait = self.run_once()
                sd_notify("WATCHDOG=1")
                self.stop_event.wait(timeout=max(0.2, wait))
        finally:
            self.shutdown()
        return self.exit_code

    def run_once(self) -> float:
        """Run every due task once; return seconds until the next one is due."""
        now = self.clock()
        for task in self.tasks:
            if self.stopped:
                break
            if task.next_due <= now:
                task.run()
                after = self.clock()
                task.next_due = after + task.interval()
                # The heartbeat is the reconnect probe: while backing off it
                # retries at the backoff deadline (2s, 4s, 8s … capped) rather
                # than its normal interval. Other tasks keep their cadence.
                if task.name == "heartbeat" and self.blocked_until > after:
                    task.next_due = min(task.next_due, self.blocked_until)
        upcoming = min(t.next_due for t in self.tasks)
        return max(0.0, upcoming - self.clock())

    def shutdown(self) -> None:
        sd_notify("STOPPING=1")
        if self.exit_code != EXIT_REVOKED:
            try:
                self.client.report_status("stopping", "Agent shutting down")
            except Exception:  # noqa: BLE001 - best effort on the way out
                pass
            try:
                self._flush_logs()
            except Exception:  # noqa: BLE001
                pass
        self.dispatcher.shutdown()
        if self.runner is not None:
            if self.runner.busy_apps:
                logger.warning("stopping while jobs run for %s; the Control Plane will mark them failed "
                               "and the previous releases keep serving", ", ".join(self.runner.busy_apps))
            self.runner.shutdown(wait=False)
        logger.info("agent stopped exit_code=%s", self.exit_code)

    # ------------------------------------------------------ network guard
    def _network(self, name: str, fn: Callable[[], Any]) -> bool:
        """Run a network call under the shared backoff. Returns True on success."""
        now = self.clock()
        if now < self.blocked_until:
            return False
        try:
            fn()
        except RevokedError as exc:
            logger.error("agent access revoked by the Control Plane (%s); stopping. Re-enroll to reconnect.", exc.code)
            self.exit_code = EXIT_REVOKED
            self.stop()
            return False
        except (TransientError, AuthError) as exc:
            delay = self.backoff.next()
            self.blocked_until = self.clock() + delay
            self.consecutive_failures += 1
            self.last_error = f"{name}: {exc.code}"
            level = logging.WARNING if self.consecutive_failures < 5 else logging.ERROR
            logger.log(level, "%s failed (%s); retrying in %.1fs", name, exc.code, delay)
            return False
        except ProtocolError as exc:
            self.last_error = f"{name}: {exc.code}"
            logger.error("%s rejected by Control Plane: %s", name, exc.message)
            return False
        if self.consecutive_failures:
            logger.info("connection to Control Plane restored after %d failure(s)", self.consecutive_failures)
        self.backoff.reset()
        self.consecutive_failures = 0
        self.blocked_until = 0.0
        return True

    # -------------------------------------------------------------- tasks
    def _apply_intervals(self, data: dict[str, Any]) -> None:
        for key in self.intervals:
            value = data.get(key)
            if isinstance(value, int | float) and 5 <= value <= 3600:
                self.intervals[key] = float(value)

    def _heartbeat(self) -> None:
        def call() -> None:
            response = self.client.heartbeat(build_heartbeat(self.collector, self.detector))
            self._apply_intervals(response)

        self._network("heartbeat", call)

    def _metrics(self) -> None:
        try:
            self.metrics_buffer.append(self.collector.collect())
        except Exception:  # noqa: BLE001 - a failing probe must not kill the loop
            logger.exception("metrics collection failed")
        if not self.metrics_buffer:
            return
        batch = list(self.metrics_buffer)[:120]

        def call() -> None:
            self.client.send_metrics(batch)
            for _ in batch:
                self.metrics_buffer.popleft()

        self._network("metrics", call)

    def _jobs(self) -> None:
        items: list[dict] = []

        def poll() -> None:
            items.extend(self.client.poll_jobs())

        if not self._network("job_poll", poll):
            return
        for item in items:
            if self.stopped:
                return
            try:
                envelope, payload = self.dispatcher.validate(item)
            except JobRejected as rejected:
                logger.warning("job rejected: %s", rejected.reason)
                if rejected.reportable and rejected.job_id:
                    failure = {"status": "failed", "error": f"Rejected by agent: {rejected.reason}"}
                    self.dispatcher.processed.add(rejected.job_id, failure)
                    self._network("job_result", lambda jid=rejected.job_id: self.client.submit_result(jid, failure))
                continue
            if self.runner is not None and envelope.job_type in self.runner.job_types:
                previous = self.dispatcher.processed.get(envelope.job_id)
                if previous is not None:
                    # Already executed (e.g. result lost): re-report, never re-run.
                    self.dispatcher.processed.add(envelope.job_id, {**previous, "unsent": True})
                    self.runner.report(envelope.job_id)
                else:
                    self.runner.submit(envelope, payload)
                continue
            outcome, _duplicate = self.dispatcher.execute(envelope, payload)
            body = outcome.model_dump(exclude_none=True)
            self._network("job_result", lambda jid=envelope.job_id: self.client.submit_result(jid, body))

    def _resend_results(self) -> None:
        if self.runner is not None and self.clock() >= self.blocked_until:
            self.runner.resend_unsent()

    def _ship_logs(self) -> None:
        if self.log_buffer is None or not len(self.log_buffer):
            return
        batch = self.log_buffer.take(200)
        if not self._network("logs", lambda: self.client.ship_logs(batch)):
            self.log_buffer.requeue(batch)

    def _flush_logs(self) -> None:
        if self.log_buffer is None:
            return
        for _ in range(5):
            batch = self.log_buffer.take(200)
            if not batch:
                return
            self.client.ship_logs(batch)

    def _maybe_rotate_key(self) -> None:
        days = self.config.key_rotation_days
        if days <= 0:
            return
        if self.identity.pending_private_key is not None:
            # A previous rotation's outcome is unknown. A signed request
            # resolves it: the client promotes the pending key if the
            # current one is rejected; if the current key works, the
            # server never accepted the rotation and pending is discarded.
            if self._network("rotation_probe", lambda: self.client.report_status("running")):
                if self.identity.pending_private_key is not None:
                    self.store.clear_pending()
                    self.identity.pending_private_key = None
            return
        if self.identity.key_age_days() < days:
            return
        self.rotate_key()

    def rotate_key(self) -> bool:
        new_key = signing.generate_private_key()
        self.store.save_pending(new_key)  # persisted first: survives a crash mid-rotation
        self.identity.pending_private_key = new_key
        try:
            self.client.rotate_key(new_key)
        except ProtocolError as exc:
            logger.error("key rotation rejected: %s", exc.message)
            self.store.clear_pending()
            self.identity.pending_private_key = None
            return False
        except (TransientError, AuthError) as exc:
            logger.warning("key rotation outcome unknown (%s); will reconcile", exc.code)
            self.blocked_until = self.clock() + self.backoff.next()
            return False
        except RevokedError:
            self.exit_code = EXIT_REVOKED
            self.stop()
            return False
        self.store.promote_pending(self.identity)
        logger.info("agent key rotated; new fingerprint %s", signing.public_key_fingerprint(self.identity.private_key)[:16])
        return True
