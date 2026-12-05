"""Managed VPS servers.

Online/offline is never stored as a free-form flag: it is derived from the
time of the last *verified* agent heartbeat (see :meth:`Server.effective_status`
and :meth:`ServerQuerySet.online`).
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.core.models import UUIDModel


class ServerTag(models.Model):
    name = models.CharField(max_length=40, unique=True)
    color = models.CharField(
        max_length=12,
        default="slate",
        choices=[(c, c.title()) for c in ("slate", "blue", "green", "amber", "red", "violet", "pink", "cyan")],
    )

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class ServerQuerySet(models.QuerySet):
    @staticmethod
    def heartbeat_cutoff():
        return timezone.now() - timedelta(seconds=settings.CODEON_HEARTBEAT_OFFLINE_AFTER_SECONDS)

    def _enrolled(self):
        return self.filter(maintenance_mode=False, status__in=[Server.Status.ONLINE, Server.Status.OFFLINE])

    def online(self):
        """Stored ONLINE (set only by verified heartbeats) *and* heartbeat still fresh."""
        return self._enrolled().filter(status=Server.Status.ONLINE, last_heartbeat_at__gte=self.heartbeat_cutoff())

    def offline(self):
        """Enrolled servers whose agent is not currently reporting."""
        return self._enrolled().filter(
            Q(status=Server.Status.OFFLINE)
            | Q(last_heartbeat_at__lt=self.heartbeat_cutoff())
            | Q(last_heartbeat_at__isnull=True)
        )


class Server(UUIDModel):
    class Status(models.TextChoices):
        PENDING_ENROLLMENT = "pending_enrollment", "Pending Enrollment"
        ONLINE = "online", "Online"
        OFFLINE = "offline", "Offline"
        MAINTENANCE = "maintenance", "Maintenance"
        ERROR = "error", "Error"

    name = models.CharField(max_length=80, unique=True)
    hostname = models.CharField(max_length=253, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    location = models.CharField(max_length=80, blank=True)
    notes = models.TextField(blank=True, max_length=5000)
    tags = models.ManyToManyField(ServerTag, blank=True, related_name="servers")
    is_control_plane = models.BooleanField(
        default=False, help_text="This server also hosts the CodeOn Control Plane (local agent)."
    )

    # ONLINE/OFFLINE here is the last state recorded by the heartbeat
    # service; effective_status re-derives it from heartbeat age.
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PENDING_ENROLLMENT, db_index=True)
    maintenance_mode = models.BooleanField(default=False)
    status_message = models.CharField(max_length=300, blank=True)
    last_heartbeat_at = models.DateTimeField(null=True, blank=True, db_index=True)

    # Facts reported by the agent (never user-editable).
    os_name = models.CharField(max_length=80, blank=True)
    os_version = models.CharField(max_length=80, blank=True)
    kernel_version = models.CharField(max_length=120, blank=True)
    architecture = models.CharField(max_length=20, blank=True)
    cpu_count = models.PositiveSmallIntegerField(null=True, blank=True)
    memory_total_bytes = models.BigIntegerField(null=True, blank=True)
    disk_total_bytes = models.BigIntegerField(null=True, blank=True)
    boot_time = models.DateTimeField(null=True, blank=True)
    reported_hostname = models.CharField(max_length=253, blank=True)
    python_version = models.CharField(max_length=40, blank=True)
    network_interfaces = models.JSONField(default=list, blank=True)  # [{"name", "addresses", "is_up", "speed_mbps"}]
    runtimes = models.JSONField(default=dict, blank=True)  # {"python": "3.12.3", "node": "20.11.0", ...}
    docker_available = models.BooleanField(default=False)
    docker_version = models.CharField(max_length=40, blank=True)
    podman_available = models.BooleanField(default=False)
    podman_version = models.CharField(max_length=40, blank=True)

    objects = ServerQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @property
    def heartbeat_is_fresh(self) -> bool:
        if self.last_heartbeat_at is None:
            return False
        age = timezone.now() - self.last_heartbeat_at
        return age <= timedelta(seconds=settings.CODEON_HEARTBEAT_OFFLINE_AFTER_SECONDS)

    @property
    def effective_status(self) -> str:
        if self.maintenance_mode:
            return self.Status.MAINTENANCE
        if self.status in (self.Status.PENDING_ENROLLMENT, self.Status.ERROR):
            return self.status
        if self.status == self.Status.ONLINE and self.heartbeat_is_fresh:
            return self.Status.ONLINE
        return self.Status.OFFLINE

    def get_effective_status_display(self) -> str:
        return self.Status(self.effective_status).label

    @property
    def supported_deployment_methods(self) -> list[str]:
        methods = ["native"]
        if self.docker_available:
            methods.append("docker")
        if self.podman_available:
            methods.append("podman")
        return methods
