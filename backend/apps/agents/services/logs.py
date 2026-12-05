"""Agent log ingestion and retention."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.utils import timezone

from apps.core.redaction import redact

from ..models import Agent, AgentLogEntry


def ingest_logs(agent: Agent, entries) -> int:
    now = timezone.now()
    skew = timedelta(seconds=settings.CODEON_AGENT_MAX_CLOCK_SKEW_SECONDS)
    oldest = now - timedelta(days=settings.CODEON_AGENT_LOG_RETENTION_DAYS)
    rows = []
    for e in entries:
        ts = datetime.fromtimestamp(e.timestamp, tz=UTC)
        ts = min(max(ts, oldest), now + skew)  # clamp: never trust agent clocks blindly
        rows.append(
            AgentLogEntry(
                server_id=agent.server_id,
                agent=agent,
                timestamp=ts,
                level=e.level,
                logger=e.logger[:100],
                message=redact(e.message)[:4000],  # defence in depth: agent already redacts
            )
        )
    AgentLogEntry.objects.bulk_create(rows, batch_size=200)
    return len(rows)


def purge_old_logs() -> int:
    cutoff = timezone.now() - timedelta(days=settings.CODEON_AGENT_LOG_RETENTION_DAYS)
    deleted, _ = AgentLogEntry.objects.filter(timestamp__lt=cutoff).delete()
    return deleted
