"""Dashboard statistics — every number comes from the database.

When there is no data (no servers enrolled, no metrics yet) the values are
``None``/empty and the template renders an explicit empty state instead of
inventing numbers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db.models import Avg, Count, OuterRef, Subquery
from django.db.models.functions import TruncHour
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.deployments.models import Deployment
from apps.deployments.state_machine import ACTIVE, DeploymentStatus
from apps.monitoring.models import ApplicationHealth, Resolution, ServerMetric
from apps.projects.models import Project
from apps.servers.models import Server


@dataclass
class ResourceUsage:
    cpu_percent: float | None = None
    memory_percent: float | None = None
    disk_percent: float | None = None
    sampled_servers: int = 0


@dataclass
class DashboardStats:
    servers_total: int = 0
    servers_online: int = 0
    servers_offline: int = 0
    servers_pending: int = 0
    servers_maintenance: int = 0
    projects_total: int = 0
    apps_running: int = 0
    deployments_failed_24h: int = 0
    deployments_pending: int = 0
    health: dict[str, int] = field(default_factory=dict)
    usage: ResourceUsage = field(default_factory=ResourceUsage)


def _latest_usage() -> ResourceUsage:
    """Average of the most recent sample of each *online* server."""
    online = Server.objects.online()
    latest_id = (
        ServerMetric.objects.filter(server=OuterRef("pk"), resolution=Resolution.RAW)
        .order_by("-timestamp")
        .values("pk")[:1]
    )
    ids = [i for i in online.annotate(latest=Subquery(latest_id)).values_list("latest", flat=True) if i]
    if not ids:
        return ResourceUsage()
    agg = ServerMetric.objects.filter(pk__in=ids).aggregate(
        cpu=Avg("cpu_percent"), mem=Avg("memory_percent"), disk=Avg("disk_percent")
    )
    return ResourceUsage(agg["cpu"], agg["mem"], agg["disk"], len(ids))


def get_stats() -> DashboardStats:
    servers = Server.objects.all()
    since = timezone.now() - timedelta(hours=24)
    health_counts = dict(ApplicationHealth.objects.values_list("status").annotate(n=Count("pk")))
    return DashboardStats(
        servers_total=servers.count(),
        servers_online=servers.online().count(),
        servers_offline=servers.offline().count(),
        servers_pending=servers.filter(status=Server.Status.PENDING_ENROLLMENT, maintenance_mode=False).count(),
        servers_maintenance=servers.filter(maintenance_mode=True).count(),
        projects_total=Project.objects.count(),
        apps_running=health_counts.get(ApplicationHealth.Status.HEALTHY, 0)
        + health_counts.get(ApplicationHealth.Status.DEGRADED, 0),
        deployments_failed_24h=Deployment.objects.filter(
            status=DeploymentStatus.FAILED, finished_at__gte=since
        ).count(),
        deployments_pending=Deployment.objects.filter(status__in=[s.value for s in ACTIVE]).count(),
        health=health_counts,
        usage=_latest_usage(),
    )


def recent_deployments(limit: int = 8):
    return Deployment.objects.select_related("project", "server").order_by("-created_at")[:limit]


def recent_events(limit: int = 10):
    return AuditEvent.objects.order_by("-created_at")[:limit]


def server_overview(limit: int = 6):
    return Server.objects.prefetch_related("tags").order_by(
        "-is_control_plane", "name"
    )[:limit]


def usage_history(hours: int = 24) -> dict:
    """Hourly fleet averages for the resource chart. Empty lists if no data."""
    since = timezone.now() - timedelta(hours=hours)
    # One resolution only: mixing RAW and HOURLY would double-count hours
    # that have been rolled up but whose raw rows are not yet pruned.
    resolution = Resolution.RAW if hours <= settings.CODEON_METRICS_RAW_RETENTION_HOURS else Resolution.HOURLY
    rows = (
        ServerMetric.objects.filter(timestamp__gte=since, resolution=resolution)
        .annotate(bucket=TruncHour("timestamp"))
        .values("bucket")
        .annotate(cpu=Avg("cpu_percent"), mem=Avg("memory_percent"), disk=Avg("disk_percent"))
        .order_by("bucket")
    )
    return {
        "labels": [r["bucket"].isoformat() for r in rows],
        "cpu": [round(r["cpu"], 1) for r in rows],
        "memory": [round(r["mem"], 1) for r in rows],
        "disk": [round(r["disk"], 1) for r in rows],
    }
