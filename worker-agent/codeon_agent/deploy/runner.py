"""Executes deployment jobs off the agent's main loop.

* Long jobs run in a small worker pool, so heartbeats, metrics and job
  polling continue while an application builds.
* Jobs for the same app are serialized (per-app lock): e.g. a deployment
  claimed together with that app's cleanup job waits for the cleanup to
  finish. The Control Plane separately guarantees one deployment per project.
* Every outcome is persisted (``ProcessedJobs``) *before* it is reported, so
  a deployment that finished during a network outage or agent restart is
  re-reported later instead of being re-executed.
"""

from __future__ import annotations

import concurrent.futures
import logging
import threading
from typing import Any

from ..client import ApiError
from ..jobs.dispatcher import ProcessedJobs
from ..jobs.models import Envelope
from .adapters.base import DeploymentAdapter
from .context import DeployContext, StepFailed
from .models import ASYNC_JOB_MODELS, DEPLOY_JOB_TYPES, DeployPayload

logger = logging.getLogger("codeon_agent.deploy")
APP_ACTIONS = {"start_application": "start", "stop_application": "stop", "restart_application": "restart"}


class DeploymentRunner:
    job_types = frozenset(ASYNC_JOB_MODELS)

    def __init__(self, client, adapters: dict[str, DeploymentAdapter], processed: ProcessedJobs, max_workers: int = 2) -> None:
        self.client = client
        self.adapters = adapters
        self.processed = processed
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="codeon-deploy")
        self._pending: dict[str, int] = {}  # app -> queued + running jobs
        self._app_locks: dict[str, threading.Lock] = {}
        self._in_flight: set[str] = set()
        self._lock = threading.Lock()

    # ------------------------------------------------------------- submit
    def submit(self, envelope: Envelope, payload: Any) -> concurrent.futures.Future | None:
        app = payload.app
        with self._lock:
            if envelope.job_id in self._in_flight:
                return None  # already queued or running
            self._in_flight.add(envelope.job_id)
            self._pending[app] = self._pending.get(app, 0) + 1
            self._app_locks.setdefault(app, threading.Lock())
        return self._pool.submit(self._execute, envelope, payload)

    @property
    def busy_apps(self) -> list[str]:
        with self._lock:
            return sorted(app for app, n in self._pending.items() if n > 0)

    def shutdown(self, wait: bool = False) -> None:
        self._pool.shutdown(wait=wait, cancel_futures=False)

    # ------------------------------------------------------------ execute
    def _execute(self, envelope: Envelope, payload: Any) -> dict[str, Any]:
        outcome: dict[str, Any]
        try:
            with self._app_locks[payload.app]:  # one job per app at a time, in claim order
                try:
                    outcome = self._run(envelope, payload)
                except Exception as exc:  # noqa: BLE001 - every job must end with a reported outcome
                    logger.exception("deployment job %s crashed", envelope.job_id)
                    outcome = {"status": "failed", "error": f"agent error: {type(exc).__name__}",
                               "result": {"failed_stage": "validating"}}
                self._finish(envelope.job_id, outcome)
        finally:
            with self._lock:
                self._pending[payload.app] -= 1
                self._in_flight.discard(envelope.job_id)
        return outcome

    def _run(self, envelope: Envelope, payload: Any) -> dict[str, Any]:
        adapter = self.adapters.get(payload.method)
        if adapter is None:
            return {"status": "failed", "error": f"deployment method {payload.method} is not supported by this agent",
                    "result": {"failed_stage": "validating"}}
        job_type = envelope.job_type
        if job_type in DEPLOY_JOB_TYPES or job_type == "rollback_deployment":
            secrets = payload.secrets.values() if isinstance(payload, DeployPayload) else []
            ctx = DeployContext(self.client, envelope.job_id, secret_values=secrets, timeout_seconds=envelope.timeout_seconds)
            try:
                if isinstance(payload, DeployPayload):
                    result = adapter.deploy(payload, ctx)
                else:
                    result = adapter.rollback(payload, ctx)
            finally:
                ctx.flush(force=True)
            return {"status": "succeeded" if result.succeeded else "failed", "result": result.result, "error": result.error}
        try:
            if job_type in APP_ACTIONS:
                data = adapter.app_action(payload, APP_ACTIONS[job_type])
            elif job_type == "cleanup_release":
                data = adapter.cleanup(payload)
            else:
                return {"status": "failed", "error": f"unsupported job type {job_type}", "result": {}}
        except StepFailed as exc:
            return {"status": "failed", "error": str(exc), "result": {}}
        return {"status": "succeeded", "result": data}

    # ------------------------------------------------------------- report
    def _finish(self, job_id: str, outcome: dict[str, Any]) -> None:
        record = {**outcome, "unsent": True}
        self.processed.add(job_id, record)
        self.report(job_id)

    def report(self, job_id: str) -> bool:
        record = self.processed.get(job_id)
        if not record or not record.get("unsent"):
            return True
        body = {k: v for k, v in record.items() if k in ("status", "result", "error") and v not in (None, "")}
        try:
            self.client.submit_result(job_id, body)
        except ApiError as exc:
            logger.warning("could not report result of %s (%s); will retry", job_id, exc.code)
            return False
        self.processed.add(job_id, {**record, "unsent": False})
        return True

    def resend_unsent(self) -> int:
        """Called periodically by the scheduler; returns how many were delivered."""
        delivered = 0
        for job_id, record in list(self.processed.items()):
            if record.get("unsent") and self.report(job_id):
                delivered += 1
        return delivered
