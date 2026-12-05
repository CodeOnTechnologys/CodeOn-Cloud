"""Structured logging with redaction, plus a bounded buffer for shipping
agent logs to the Control Plane."""

from __future__ import annotations

import json
import logging
import sys
import threading
from collections import deque
from datetime import UTC, datetime

from .security.redaction import redact

_LEVEL_NAMES = {"DEBUG": "debug", "INFO": "info", "WARNING": "warning", "ERROR": "error", "CRITICAL": "critical"}


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        redacted = redact(message)
        if redacted != message:
            record.msg, record.args = redacted, None
        if record.exc_info and record.exc_text is None:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_text:
            entry["exc"] = record.exc_text
        return json.dumps(entry, ensure_ascii=False)


class ShippingBuffer(logging.Handler):
    """Keeps the most recent INFO+ agent records for upload. Bounded: under a
    long outage the oldest entries are dropped, never memory growth."""

    def __init__(self, capacity: int = 1000) -> None:
        super().__init__(level=logging.INFO)
        self._items: deque[dict] = deque(maxlen=capacity)
        self._lock_items = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("codeon_agent.client"):
            return  # avoid feedback loops about shipping itself
        try:
            message = redact(record.getMessage())
            if record.exc_text:
                message += "\n" + record.exc_text
            item = {
                "timestamp": int(record.created),
                "level": _LEVEL_NAMES.get(record.levelname, "info"),
                "logger": record.name[:80],
                "message": message[:4000] or "-",
            }
        except Exception:  # noqa: BLE001
            return
        with self._lock_items:
            self._items.append(item)

    def take(self, limit: int = 200) -> list[dict]:
        with self._lock_items:
            batch = [self._items.popleft() for _ in range(min(limit, len(self._items)))]
        return batch

    def requeue(self, batch: list[dict]) -> None:
        with self._lock_items:
            for item in reversed(batch):
                if len(self._items) < (self._items.maxlen or 0):
                    self._items.appendleft(item)

    def __len__(self) -> int:
        return len(self._items)


def configure_logging(level: str = "INFO", fmt: str = "json") -> ShippingBuffer:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    root.setLevel(level)
    console = logging.StreamHandler(sys.stdout)
    console.addFilter(RedactFilter())
    console.setFormatter(JsonFormatter() if fmt == "json" else logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(console)
    shipping = ShippingBuffer()
    shipping.addFilter(RedactFilter())
    logging.getLogger("codeon_agent").addHandler(shipping)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return shipping
