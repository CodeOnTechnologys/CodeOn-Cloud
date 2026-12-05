"""Server lifecycle services: heartbeat processing and liveness transitions."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.audit.services import record_event
from apps.notifications.models import Notification
from apps.notifications.services import notify_admins

from .models import Server, ServerQuerySet

logger = logging.getLogger("codeon.servers")


def _ts(value: int | None) -> datetime | None:
    return datetime.fromtimestamp(value, tz=UTC) if value else None


def apply_heartbeat(server_id, *, agent_label: str, data) -> Server:
    """Persist facts from a verified heartbeat and handle OFFLINE → ONLINE.

    ``data`` is a validated ``HeartbeatRequest``. Only verified heartbeats
    reach this function; it is the only code path that sets ONLINE.
    """
    now = timezone.now()
    with transaction.atomic():
        server = Server.objects.select_for_update().get(pk=server_id)
        was_effectively_online = server.status == Server.Status.ONLINE and server.heartbeat_is_fresh
        server.last_heartbeat_at = now
        server.reported_hostname = data.hostname
        server.os_name = data.os_name
        server.os_version = data.os_version
        server.kernel_version = data.kernel_version
        server.architecture = data.architecture
        server.python_version = data.python_version
        server.cpu_count = data.cpu_count
        server.memory_total_bytes = data.memory_total_bytes
        server.disk_total_bytes = data.disk_total_bytes
        server.boot_time = _ts(data.boot_time)
        server.runtimes = dict(data.runtimes)
        server.docker_available = data.docker.available
        server.docker_version = data.docker.version
        server.podman_available = data.podman.available
        server.podman_version = data.podman.version
        server.network_interfaces = [i.model_dump() for i in data.network_interfaces]
        # ERROR is cleared by the agent reporting state "running", not by heartbeats.
        if server.status in (Server.Status.OFFLINE, Server.Status.PENDING_ENROLLMENT, Server.Status.ONLINE):
            server.status = Server.Status.ONLINE
            if server.status_message in ("Agent heartbeat lost", "Agent stopped"):
                server.status_message = ""
        server.save()

    if not was_effectively_online and server.status == Server.Status.ONLINE and not server.maintenance_mode:
        record_event(
            "server.online",
            actor_type=AuditEvent.ActorType.AGENT,
            actor_label=agent_label,
            target=server,
        )
    return server


def mark_silent_servers_offline() -> list[str]:
    """Flip ONLINE servers with stale heartbeats to OFFLINE. Idempotent.

    Each flip uses a conditional UPDATE, so concurrent runs (or repeated
    beat ticks) produce exactly one audit event and one notification.
    """
    cutoff = ServerQuerySet.heartbeat_cutoff()
    flipped: list[str] = []
    for server in Server.objects.filter(status=Server.Status.ONLINE, last_heartbeat_at__lt=cutoff):
        updated = Server.objects.filter(
            pk=server.pk, status=Server.Status.ONLINE, last_heartbeat_at=server.last_heartbeat_at
        ).update(status=Server.Status.OFFLINE, status_message="Agent heartbeat lost", updated_at=timezone.now())
        if not updated:
            continue
        flipped.append(server.name)
        logger.warning("server offline name=%s last_heartbeat=%s", server.name, server.last_heartbeat_at)
        record_event(
            "server.offline",
            actor_type=AuditEvent.ActorType.SYSTEM,
            actor_label="heartbeat-monitor",
            target=server,
            severity=AuditEvent.Severity.WARNING,
            metadata={"last_heartbeat_at": server.last_heartbeat_at.isoformat() if server.last_heartbeat_at else ""},
        )
        if not server.maintenance_mode:
            notify_admins(
                event_type="server.offline",
                title=f"{server.name} is offline",
                message="No heartbeat received from its agent within the configured threshold.",
                link=reverse("servers:detail", args=[server.pk]),
                level=Notification.Level.ERROR,
                dedupe_key=f"server-offline:{server.pk}",
            )
    return flipped


def apply_agent_state(server_id, *, agent, state: str, message: str, agent_label: str) -> None:
    """Record an agent's self-reported lifecycle state."""
    now = timezone.now()
    with transaction.atomic():
        server = Server.objects.select_for_update().get(pk=server_id)
        type(agent).objects.filter(pk=agent.pk).update(
            reported_state=state, reported_state_message=message[:300], reported_state_at=now
        )
        previous = server.status
        if state == "error":
            server.status = Server.Status.ERROR
            server.status_message = (message or "Agent reported an error")[:300]
        elif state == "stopping":
            # Graceful shutdown: no need to wait for the heartbeat timeout.
            if server.status in (Server.Status.ONLINE, Server.Status.ERROR):
                server.status = Server.Status.OFFLINE
            server.status_message = "Agent stopped"
        elif server.status == Server.Status.ERROR:  # running / degraded clear an error
            server.status = Server.Status.ONLINE if server.heartbeat_is_fresh else Server.Status.OFFLINE
            server.status_message = message[:300] if state == "degraded" else ""
        elif state == "degraded":
            server.status_message = (message or "Agent degraded")[:300]
        server.save(update_fields=["status", "status_message", "updated_at"])
    if previous != server.status or state in ("error", "stopping"):
        record_event(
            f"agent.state_{state}",
            actor_type=AuditEvent.ActorType.AGENT,
            actor_label=agent_label,
            target=server,
            metadata={"message": message[:300]},
        )
