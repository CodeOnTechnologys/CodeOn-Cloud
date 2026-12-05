"""Job validation and execution.

A job is executed only if ALL of these hold:
1. The envelope signature verifies against the Control Plane public key
   received at enrollment (so a compromised TLS path or a tampered response
   cannot inject jobs).
2. The envelope is addressed to this agent and server.
3. It has not expired (agent clock) and was not issued in the future.
4. The job type is allowlisted and the payload passes its strict schema.
5. The job id has not been processed before (persisted, so restarts do not
   cause re-execution); a duplicate gets its stored outcome re-reported.
Execution is bounded by the envelope's timeout.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..identity import Identity, secure_write
from ..security.redaction import redact
from ..security.verification import verify_envelope
from .models import PAYLOAD_MODELS, Envelope, Outcome

logger = logging.getLogger("codeon_agent.jobs")

MAX_FUTURE_SKEW = 120


class JobRejected(Exception):
    def __init__(self, reason: str, job_id: str | None = None, reportable: bool = False) -> None:
        super().__init__(reason)
        self.reason, self.job_id, self.reportable = reason, job_id, reportable


class ProcessedJobs:
    """Bounded, persisted record of processed job ids and their outcomes."""

    def __init__(self, path: Path, limit: int = 500) -> None:
        self.path, self.limit = path, limit
        self._items: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()  # shared by the main loop and deployment threads
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                for job_id, outcome in data.items():
                    self._items[job_id] = outcome
            except (OSError, ValueError):
                logger.warning("processed job store unreadable; starting empty")

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._items.get(job_id)

    def items(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            return list(self._items.items())

    def add(self, job_id: str, outcome: dict[str, Any]) -> None:
        with self._lock:
            self._items[job_id] = outcome
            while len(self._items) > self.limit:
                self._items.popitem(last=False)
            snapshot = json.dumps(self._items).encode("utf-8")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                secure_write(self.path, snapshot)
            except OSError:
                logger.warning("could not persist processed job store", exc_info=True)


class JobDispatcher:
    def __init__(
        self,
        identity: Identity,
        handlers: dict[str, Callable[[Any], dict[str, Any]]],
        processed: ProcessedJobs,
        clock: Callable[[], float] = time.time,
        async_types: frozenset[str] | set[str] = frozenset(),
    ) -> None:
        self.identity = identity
        self.handlers = handlers
        self.async_types = frozenset(async_types)
        self.processed = processed
        self.clock = clock
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="codeon-job")

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def validate(self, item: dict[str, Any]) -> tuple[Envelope, Any]:
        envelope_raw = item.get("envelope")
        signature = item.get("signature")
        if not isinstance(envelope_raw, dict) or not isinstance(signature, str):
            raise JobRejected("malformed job item")
        if not verify_envelope(self.identity.control_plane_public_key, envelope_raw, signature):
            raise JobRejected("invalid job signature")
        try:
            envelope = Envelope.model_validate(envelope_raw)
        except ValidationError as exc:
            raise JobRejected(f"invalid envelope: {exc.error_count()} error(s)") from exc
        if envelope.agent_id != self.identity.agent_id or envelope.server_id != self.identity.server_id:
            raise JobRejected("job addressed to a different agent", envelope.job_id)
        now = self.clock()
        if envelope.expires_at <= now:
            raise JobRejected("job expired", envelope.job_id, reportable=True)
        if envelope.issued_at > now + MAX_FUTURE_SKEW:
            raise JobRejected("job issued in the future (clock skew?)", envelope.job_id, reportable=True)
        model = PAYLOAD_MODELS.get(envelope.job_type)
        if model is None or (envelope.job_type not in self.handlers and envelope.job_type not in self.async_types):
            raise JobRejected(f"job type {envelope.job_type!r} is not allowed", envelope.job_id, reportable=True)
        try:
            payload = model.model_validate(envelope.payload)
        except ValidationError as exc:
            raise JobRejected(f"invalid payload: {exc.error_count()} error(s)", envelope.job_id, reportable=True) from exc
        return envelope, payload

    def execute(self, envelope: Envelope, payload: Any) -> tuple[Outcome, bool]:
        """Run the job (or return the stored outcome for a duplicate). Returns (outcome, duplicate)."""
        previous = self.processed.get(envelope.job_id)
        if previous is not None:
            logger.info("duplicate job %s; re-reporting stored outcome", envelope.job_id)
            return Outcome.model_validate(previous), True
        started = int(self.clock())
        handler = self.handlers[envelope.job_type]
        future = self._pool.submit(handler, payload)
        try:
            result = future.result(timeout=envelope.timeout_seconds)
            outcome = Outcome(status="succeeded", result=result, started_at=started, finished_at=int(self.clock()))
        except concurrent.futures.TimeoutError:
            future.cancel()
            outcome = Outcome(
                status="failed", error=f"timed out after {envelope.timeout_seconds}s",
                started_at=started, finished_at=int(self.clock()),
            )
        except Exception as exc:  # noqa: BLE001 - any handler error becomes a reported failure
            outcome = Outcome(
                status="failed", error=redact(f"{type(exc).__name__}: {exc}")[:4000],
                started_at=started, finished_at=int(self.clock()),
            )
        self.processed.add(envelope.job_id, outcome.model_dump())
        logger.info("job %s type=%s status=%s", envelope.job_id, envelope.job_type, outcome.status)
        return outcome, False
