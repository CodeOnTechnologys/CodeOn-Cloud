"""Per-job execution context: progress reporting, log streaming, cancellation.

Logs are buffered and shipped in batches through the signed
``jobs/<id>/progress/`` endpoint. Memory and volume are bounded:

* each line is at most 4000 characters;
* at most ``MAX_TOTAL_BYTES`` per job (then one truncation notice);
* at most ``MAX_PENDING_LINES`` wait while the Control Plane is unreachable
  (oldest dropped);
* every line is redacted (patterns plus this job's secret values) before it
  leaves the process.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any

from ..client import ApiError, RevokedError
from ..security.redaction import redact

logger = logging.getLogger("codeon_agent.deploy")

MAX_LINE = 4000
MAX_TOTAL_BYTES = 5 * 1024 * 1024
MAX_PENDING_LINES = 5000
FLUSH_EVERY_SECONDS = 1.0
FLUSH_EVERY_LINES = 200
MAX_BATCH_BYTES = 256 * 1024


class Cancelled(Exception):
    pass


class DeadlineExceeded(Exception):
    pass


class StepFailed(Exception):
    """A deployment step failed in ``stage``."""

    def __init__(self, message: str, stage: str = "") -> None:
        super().__init__(message)
        self.stage = stage


class DeployContext:
    def __init__(self, client, job_id: str, *, secret_values: list[str] | None = None, timeout_seconds: int = 3600,
                 clock=time.monotonic) -> None:
        self.client = client
        self.job_id = job_id
        self.secret_values = [s for s in (secret_values or []) if s and len(s) >= 4]
        self.clock = clock
        self.deadline = clock() + timeout_seconds
        self.stage_name = ""
        self.cancel_requested = False
        self.revoked = False
        self._pending: deque[dict[str, Any]] = deque(maxlen=MAX_PENDING_LINES)
        self._sequence = 0
        self._bytes = 0
        self._truncated = False
        self._last_flush = clock()
        self._lock = threading.Lock()
        self._stage_dirty = False
        self._message = ""

    # ---------------------------------------------------------------- logs
    def _redact(self, text: str) -> str:
        for value in sorted(self.secret_values, key=len, reverse=True):
            text = text.replace(value, "[REDACTED]")
        return redact(text)

    def log(self, message: str, level: str = "info", stream: str = "deploy") -> None:
        line = self._redact(str(message))[:MAX_LINE] or "-"
        with self._lock:
            if self._truncated:
                return
            if self._bytes + len(line) > MAX_TOTAL_BYTES:
                self._truncated = True
                line, level, stream = "Output limit reached; further output is discarded.", "warning", "system"
            self._bytes += len(line)
            self._sequence += 1
            self._pending.append({
                "sequence": self._sequence, "timestamp": int(time.time()), "level": level,
                "stream": stream, "stage": self.stage_name, "message": line,
            })
            due = len(self._pending) >= FLUSH_EVERY_LINES or self.clock() - self._last_flush >= FLUSH_EVERY_SECONDS
        if due:
            self.flush()

    def build_line(self, line: str) -> None:
        self.log(line, stream="build")

    # -------------------------------------------------------------- stages
    def stage(self, name: str, message: str = "") -> None:
        self.stage_name = name
        self._message = message or name.replace("_", " ").capitalize()
        self._stage_dirty = True
        self.log(self._message, stream="system")
        self.flush(force=True)

    def flush(self, force: bool = False) -> None:
        """Send pending lines and any stage change. Network errors never
        propagate: lines stay queued (bounded) and are retried next time."""
        with self._lock:
            batch, size = [], 0
            while self._pending and size < MAX_BATCH_BYTES and len(batch) < 500:
                item = self._pending.popleft()
                batch.append(item)
                size += len(item["message"])
            stage_dirty = self._stage_dirty
            self._last_flush = self.clock()
        if not batch and not stage_dirty and not force:
            return
        body: dict[str, Any] = {"logs": batch, "message": self._message[:300]}
        if stage_dirty:
            body["stage"] = self.stage_name
        try:
            response = self.client.post(f"jobs/{self.job_id}/progress/", body)
        except RevokedError:
            self.revoked = True
            return
        except ApiError as exc:
            logger.warning("progress report failed (%s); will retry", exc.code)
            with self._lock:
                for item in reversed(batch):
                    self._pending.appendleft(item)
            return
        if stage_dirty:
            self._stage_dirty = False
        if response.get("cancel_requested"):
            self.cancel_requested = True
        if self._pending:
            self.flush()

    # ------------------------------------------------------ cancel/deadline
    def check_cancel(self) -> None:
        self.flush(force=True)
        if self.revoked:
            raise Cancelled("agent revoked")
        if self.cancel_requested:
            raise Cancelled("cancelled by administrator")
        self.check_deadline()

    def check_deadline(self) -> None:
        if self.clock() > self.deadline:
            raise DeadlineExceeded("deployment exceeded its timeout")

    def remaining(self, cap: int) -> int:
        return max(30, min(cap, int(self.deadline - self.clock())))
