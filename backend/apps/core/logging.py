"""Logging helpers."""

from __future__ import annotations

import logging

from .redaction import redact


class RedactSecretsFilter(logging.Filter):
    """Redacts well-known credential patterns from every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never let logging crash the caller
            return True
        redacted = redact(message)
        if redacted != message:
            record.msg, record.args = redacted, None
        return True
