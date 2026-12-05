"""Metric ingestion, roll-up and retention."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Avg, Max
from django.db.models.functions import TruncHour
from django.utils import timezone

from apps.servers.models import Server

from .models import Resolution, ServerMetric

logger = logging.getLogger("codeon.monitoring")


@dataclass(frozen=True)
class IngestResult:
    accepted: int
    rejected: int


def ingest_server_metrics(server: Server, samples) -> IngestResult:
    """Store validated ``MetricSample`` objects as RAW rows.

    * Samples from the future (beyond clock skew) or older than the RAW
      retention window are rejected — they would be deleted immediately.
    * Re-sent samples (after reconnect) hit the unique constraint and are
      silently ignored, so retries are idempotent.
    """
    now = timezone.now()
    newest_allowed = now + timedelta(seconds=settings.CODEON_AGENT_MAX_CLOCK_SKEW_SECONDS)
    oldest_allowed = now - timedelta(hours=settings.CODEON_METRICS_RAW_RETENTION_HOURS)
    rows: list[ServerMetric] = []
    rejected = 0
    for s in samples:
        ts = datetime.fromtimestamp(s.timestamp, tz=UTC)
        if not (oldest_allowed <= ts <= newest_allowed):
            rejected += 1
            continue
        rows.append(
            ServerMetric(
                server=server,
                timestamp=ts,
                resolution=Resolution.RAW,
                cpu_percent=s.cpu_percent,
                memory_percent=s.memory_percent,
                memory_used_bytes=s.memory_used_bytes,
                memory_available_bytes=s.memory_available_bytes,
                memory_total_bytes=s.memory_total_bytes,
                disk_percent=s.disk_percent,
                disk_used_bytes=s.disk_used_bytes,
                disk_free_bytes=s.disk_free_bytes,
                disk_total_bytes=s.disk_total_bytes,
                net_sent_bytes_per_sec=s.net_sent_bytes_per_sec,
                net_recv_bytes_per_sec=s.net_recv_bytes_per_sec,
                net_bytes_sent_total=s.net_bytes_sent_total,
                net_bytes_recv_total=s.net_bytes_recv_total,
                load_1=s.load_1,
                load_5=s.load_5,
                load_15=s.load_15,
                uptime_seconds=s.uptime_seconds,
                process_count=s.process_count,
            )
        )
    if rows:
        ServerMetric.objects.bulk_create(rows, ignore_conflicts=True, batch_size=200)
        latest = max(samples, key=lambda x: x.timestamp)
        updates = {"memory_total_bytes": latest.memory_total_bytes, "disk_total_bytes": latest.disk_total_bytes}
        if latest.cpu_count:
            updates["cpu_count"] = latest.cpu_count
        Server.objects.filter(pk=server.pk).update(**updates)
    return IngestResult(accepted=len(rows), rejected=rejected)


_AVG_FIELDS = [
    "cpu_percent", "memory_percent", "memory_used_bytes", "memory_available_bytes", "disk_percent",
    "disk_used_bytes", "disk_free_bytes", "net_sent_bytes_per_sec", "net_recv_bytes_per_sec",
    "load_1", "load_5", "load_15", "process_count",
]
_MAX_FIELDS = ["memory_total_bytes", "disk_total_bytes", "net_bytes_sent_total", "net_bytes_recv_total", "uptime_seconds"]
_INT_FIELDS = {"memory_used_bytes", "memory_available_bytes", "disk_used_bytes", "disk_free_bytes", "process_count"}


def rollup_and_prune(now: datetime | None = None) -> dict[str, int]:
    """Aggregate completed hours of RAW samples into HOURLY rows, then apply retention.

    Idempotent: hours that already have an HOURLY row are skipped (unique
    constraint + explicit check), and deletes are bounded by cutoffs.
    """
    now = now or timezone.now()
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    raw_cutoff = now - timedelta(hours=settings.CODEON_METRICS_RAW_RETENTION_HOURS)
    hourly_cutoff = now - timedelta(days=settings.CODEON_METRICS_HOURLY_RETENTION_DAYS)

    aggregates = {f: Avg(f) for f in _AVG_FIELDS} | {f: Max(f) for f in _MAX_FIELDS}
    groups = (
        ServerMetric.objects.filter(resolution=Resolution.RAW, timestamp__lt=current_hour)
        .annotate(bucket=TruncHour("timestamp"))
        .values("server_id", "bucket")
        .annotate(**aggregates)
    )
    existing = set(
        ServerMetric.objects.filter(resolution=Resolution.HOURLY, timestamp__gte=raw_cutoff - timedelta(hours=1))
        .values_list("server_id", "timestamp")
    )
    hourly: list[ServerMetric] = []
    for g in groups:
        if (g["server_id"], g["bucket"]) in existing:
            continue
        values = {k: g[k] for k in _AVG_FIELDS + _MAX_FIELDS}
        for k in _INT_FIELDS:
            if values[k] is not None:
                values[k] = int(values[k])
        hourly.append(ServerMetric(server_id=g["server_id"], timestamp=g["bucket"], resolution=Resolution.HOURLY, **values))

    with transaction.atomic():
        if hourly:
            ServerMetric.objects.bulk_create(hourly, ignore_conflicts=True, batch_size=200)
        raw_deleted, _ = ServerMetric.objects.filter(resolution=Resolution.RAW, timestamp__lt=raw_cutoff).delete()
        hourly_deleted, _ = ServerMetric.objects.filter(resolution=Resolution.HOURLY, timestamp__lt=hourly_cutoff).delete()
    result = {"hourly_created": len(hourly), "raw_deleted": raw_deleted, "hourly_deleted": hourly_deleted}
    logger.info("metrics rollup %s", result)
    return result


def server_history(server: Server, hours: int) -> dict:
    """Series for the server metrics chart. RAW within the RAW window, HOURLY beyond it."""
    since = timezone.now() - timedelta(hours=hours)
    resolution = Resolution.RAW if hours <= settings.CODEON_METRICS_RAW_RETENTION_HOURS else Resolution.HOURLY
    rows = list(
        ServerMetric.objects.filter(server=server, resolution=resolution, timestamp__gte=since)
        .order_by("timestamp")
        .values("timestamp", "cpu_percent", "memory_percent", "disk_percent", "net_sent_bytes_per_sec", "net_recv_bytes_per_sec", "load_1")
    )
    # Down-sample to ≤ 500 points for the browser.
    step = max(1, len(rows) // 500)
    rows = rows[::step]
    return {
        "resolution": resolution,
        "labels": [r["timestamp"].isoformat() for r in rows],
        "cpu": [round(r["cpu_percent"], 1) for r in rows],
        "memory": [round(r["memory_percent"], 1) for r in rows],
        "disk": [round(r["disk_percent"], 1) for r in rows],
        "net_sent": [round(r["net_sent_bytes_per_sec"] or 0) for r in rows],
        "net_recv": [round(r["net_recv_bytes_per_sec"] or 0) for r in rows],
        "load_1": [r["load_1"] for r in rows],
    }


def latest_metrics_by_server(server_ids) -> dict:
    """Most recent RAW sample per server (one query per server; lists are small)."""
    result = {}
    for sid in server_ids:
        m = ServerMetric.objects.filter(server_id=sid, resolution=Resolution.RAW).order_by("-timestamp").first()
        if m is not None:
            result[sid] = m
    return result
