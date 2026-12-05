"""Server and application metrics.

Storage strategy (bounded growth):
* RAW samples arrive with each heartbeat and are kept for a short window
  (default 48h).
* A periodic task (Phase 6) rolls RAW samples up into HOURLY averages,
  kept for 90 days, then deletes the raw rows.
Queries always filter by (entity, resolution, timestamp), which is indexed.
"""

from __future__ import annotations

from django.db import models


class Resolution(models.TextChoices):
    RAW = "raw", "Raw"
    HOURLY = "hourly", "Hourly"


class ServerMetric(models.Model):
    id = models.BigAutoField(primary_key=True)
    server = models.ForeignKey("servers.Server", on_delete=models.CASCADE, related_name="metrics")
    timestamp = models.DateTimeField()
    resolution = models.CharField(max_length=6, choices=Resolution.choices, default=Resolution.RAW)

    cpu_percent = models.FloatField()
    memory_percent = models.FloatField()
    memory_used_bytes = models.BigIntegerField()
    memory_available_bytes = models.BigIntegerField(null=True, blank=True)
    memory_total_bytes = models.BigIntegerField(null=True, blank=True)
    disk_percent = models.FloatField()
    disk_used_bytes = models.BigIntegerField()
    disk_free_bytes = models.BigIntegerField(null=True, blank=True)
    disk_total_bytes = models.BigIntegerField(null=True, blank=True)
    net_sent_bytes_per_sec = models.FloatField(default=0)
    net_recv_bytes_per_sec = models.FloatField(default=0)
    net_bytes_sent_total = models.BigIntegerField(null=True, blank=True)  # cumulative counters since boot
    net_bytes_recv_total = models.BigIntegerField(null=True, blank=True)
    load_1 = models.FloatField(null=True, blank=True)
    load_5 = models.FloatField(null=True, blank=True)
    load_15 = models.FloatField(null=True, blank=True)
    uptime_seconds = models.BigIntegerField(null=True, blank=True)
    process_count = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["-timestamp"]
        indexes = [models.Index(fields=["server", "resolution", "-timestamp"])]
        constraints = [
            models.UniqueConstraint(fields=["server", "resolution", "timestamp"], name="servermetric_unique_sample"),
        ]


class ApplicationMetric(models.Model):
    id = models.BigAutoField(primary_key=True)
    project = models.ForeignKey("projects.Project", on_delete=models.CASCADE, related_name="metrics")
    timestamp = models.DateTimeField()
    resolution = models.CharField(max_length=6, choices=Resolution.choices, default=Resolution.RAW)

    is_running = models.BooleanField()
    cpu_percent = models.FloatField(null=True, blank=True)
    memory_bytes = models.BigIntegerField(null=True, blank=True)
    response_time_ms = models.FloatField(null=True, blank=True)
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    restart_count = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["-timestamp"]
        indexes = [models.Index(fields=["project", "resolution", "-timestamp"])]
        constraints = [
            models.UniqueConstraint(fields=["project", "resolution", "timestamp"], name="appmetric_unique_sample"),
        ]


class ApplicationHealth(models.Model):
    """Current health state per project (one row, updated in place)."""

    class Status(models.TextChoices):
        UNKNOWN = "unknown", "Unknown"
        HEALTHY = "healthy", "Healthy"
        DEGRADED = "degraded", "Degraded"
        UNHEALTHY = "unhealthy", "Unhealthy"
        STOPPED = "stopped", "Stopped"

    project = models.OneToOneField("projects.Project", on_delete=models.CASCADE, related_name="health")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.UNKNOWN, db_index=True)
    process_state = models.CharField(max_length=40, blank=True, help_text="systemd/container state as reported.")
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    response_time_ms = models.FloatField(null=True, blank=True)
    restart_count = models.PositiveIntegerField(default=0)
    consecutive_failures = models.PositiveIntegerField(default=0)
    message = models.CharField(max_length=300, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    status_changed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"{self.project}: {self.status}"
