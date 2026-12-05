"""Deployments, the typed jobs dispatched to Worker Agents, and their logs."""

from __future__ import annotations

from django.conf import settings
from django.db import models, transaction
from django.db.models import Max, Q
from django.utils import timezone

from apps.core.models import UUIDModel

from .state_machine import ACTIVE, TERMINAL, DeploymentStatus, assert_transition

STATUS_CHOICES = [(s.value, s.label) for s in DeploymentStatus]
_ACTIVE_VALUES = sorted(s.value for s in ACTIVE)


class Deployment(UUIDModel):
    class Trigger(models.TextChoices):
        MANUAL = "manual", "Manual"
        WEBHOOK = "webhook", "Git push"
        REDEPLOY = "redeploy", "Redeploy"
        ROLLBACK = "rollback", "Rollback"

    project = models.ForeignKey("projects.Project", on_delete=models.CASCADE, related_name="deployments")
    server = models.ForeignKey("servers.Server", on_delete=models.PROTECT, related_name="deployments")
    number = models.PositiveIntegerField(help_text="Sequential per project.")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=DeploymentStatus.CREATED, db_index=True)
    trigger = models.CharField(max_length=10, choices=Trigger.choices, default=Trigger.MANUAL)
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    method = models.CharField(max_length=10)  # snapshot of project.deployment_method

    branch = models.CharField(max_length=200)
    commit_sha = models.CharField(max_length=40, blank=True)
    commit_message = models.CharField(max_length=300, blank=True)
    # Non-secret config snapshot so history shows exactly what was deployed.
    config_snapshot = models.JSONField(default=dict, blank=True)
    release_id = models.CharField(max_length=40, blank=True, help_text="Release directory / image tag on the server.")
    rollback_target = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="rollbacks"
    )

    queued_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    timeout_at = models.DateTimeField(null=True, blank=True)
    cancel_requested_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True, max_length=4000)

    # Progress as reported by the agent (never synthesized by the Control Plane).
    progress_message = models.CharField(max_length=300, blank=True)
    failed_stage = models.CharField(max_length=20, blank=True)
    previous_release = models.ForeignKey(
        "deployments.Release", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    health_check_result = models.JSONField(default=dict, blank=True)
    log_bytes = models.PositiveIntegerField(default=0)
    log_truncated = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["project", "number"], name="deploy_unique_number_per_project"),
            # Concurrent deployment protection: at most one in-flight deployment per project.
            models.UniqueConstraint(
                fields=["project"], condition=Q(status__in=_ACTIVE_VALUES), name="deploy_one_active_per_project"
            ),
        ]
        indexes = [
            models.Index(fields=["project", "-created_at"]),
            models.Index(fields=["status", "-created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.project} #{self.number}"

    @property
    def is_terminal(self) -> bool:
        return DeploymentStatus(self.status) in TERMINAL

    @property
    def is_active(self) -> bool:
        return DeploymentStatus(self.status) in ACTIVE

    @property
    def duration(self):
        if self.started_at is None:
            return None
        return (self.finished_at or timezone.now()) - self.started_at

    def get_status_display(self) -> str:  # type: ignore[override]
        return DeploymentStatus(self.status).label

    @staticmethod
    def next_number(project_id) -> int:
        current = Deployment.objects.filter(project_id=project_id).aggregate(m=Max("number"))["m"]
        return (current or 0) + 1

    def transition_to(self, target: str, *, error: str = "") -> None:
        """Atomically move to ``target`` if the state machine allows it.

        Locks the row so concurrent agent reports cannot race each other.
        Raises :class:`InvalidTransition` otherwise.
        """
        with transaction.atomic():
            locked = Deployment.objects.select_for_update().get(pk=self.pk)
            assert_transition(locked.status, target)
            now = timezone.now()
            locked.status = target
            fields = ["status", "updated_at"]
            if target == DeploymentStatus.QUEUED and locked.queued_at is None:
                locked.queued_at = now
                fields.append("queued_at")
            if target == DeploymentStatus.VALIDATING and locked.started_at is None:
                locked.started_at = now
                fields.append("started_at")
            if DeploymentStatus(target) in TERMINAL:
                locked.finished_at = now
                fields.append("finished_at")
            if error:
                locked.error_message = error[:4000]
                fields.append("error_message")
            locked.save(update_fields=fields)
        for field in fields:
            setattr(self, field, getattr(locked, field))


class DeploymentJob(UUIDModel):
    """A typed, allowlisted operation for a Worker Agent.

    The agent never receives shell commands from the Control Plane: it
    receives one of these job types plus a validated payload, signs its
    reports, and refuses expired or already-processed jobs.
    """

    class JobType(models.TextChoices):
        CLONE_REPOSITORY = "clone_repository", "Clone repository"
        BUILD_APPLICATION = "build_application", "Build application"
        DEPLOY_NATIVE = "deploy_native", "Deploy native application"
        DEPLOY_DOCKER = "deploy_docker", "Deploy Docker application"
        DEPLOY_PODMAN = "deploy_podman", "Deploy Podman application"
        RESTART_APPLICATION = "restart_application", "Restart application"
        STOP_APPLICATION = "stop_application", "Stop application"
        START_APPLICATION = "start_application", "Start application"
        HEALTH_CHECK = "health_check", "Health check"
        COLLECT_METRICS = "collect_metrics", "Collect metrics"
        REPORT_AGENT_STATUS = "report_agent_status", "Report agent status"
        RUNTIME_DETECTION = "runtime_detection", "Detect runtimes"
        ROLLBACK_DEPLOYMENT = "rollback_deployment", "Roll back deployment"
        CLEANUP_RELEASE = "cleanup_release", "Clean up release"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CLAIMED = "claimed", "Claimed by agent"
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        EXPIRED = "expired", "Expired"
        CANCELLED = "cancelled", "Cancelled"

    server = models.ForeignKey("servers.Server", on_delete=models.CASCADE, related_name="jobs")
    deployment = models.ForeignKey(Deployment, null=True, blank=True, on_delete=models.CASCADE, related_name="jobs")
    job_type = models.CharField(max_length=24, choices=JobType.choices)
    # Non-secret payload. Secrets (env values, Git token) are resolved and
    # attached only at claim time, inside the signed response to the agent.
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    idempotency_key = models.CharField(max_length=100, unique=True)
    priority = models.SmallIntegerField(default=0)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=1)
    timeout_seconds = models.PositiveIntegerField(default=300, help_text="Execution limit enforced by the agent.")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    claimed_by = models.ForeignKey("agents.Agent", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    claimed_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    result = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True, max_length=4000)

    class Meta:
        ordering = ["-priority", "created_at"]
        indexes = [models.Index(fields=["server", "status", "-priority", "created_at"])]

    def __str__(self) -> str:
        return f"{self.get_job_type_display()} on {self.server_id}"

    @property
    def is_expired(self) -> bool:
        return self.expires_at <= timezone.now()


class DeploymentLog(models.Model):
    """Ordered log lines for a deployment. Redacted before being stored."""

    class Level(models.TextChoices):
        DEBUG = "debug", "Debug"
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        ERROR = "error", "Error"

    class Stream(models.TextChoices):
        SYSTEM = "system", "CodeOn"
        BUILD = "build", "Build"
        DEPLOY = "deploy", "Deploy"
        APP = "app", "Application"

    id = models.BigAutoField(primary_key=True)
    deployment = models.ForeignKey(Deployment, on_delete=models.CASCADE, related_name="logs")
    sequence = models.PositiveIntegerField()
    timestamp = models.DateTimeField(default=timezone.now)
    level = models.CharField(max_length=8, choices=Level.choices, default=Level.INFO)
    stream = models.CharField(max_length=8, choices=Stream.choices, default=Stream.SYSTEM)
    stage = models.CharField(max_length=20, blank=True)
    message = models.TextField(max_length=8000)

    class Meta:
        ordering = ["deployment", "sequence"]
        constraints = [
            # Agents resend log batches after reconnects; duplicates are dropped.
            models.UniqueConstraint(fields=["deployment", "sequence"], name="deploylog_unique_sequence"),
        ]

    def __str__(self) -> str:
        return f"[{self.level}] {self.message[:60]}"


class Release(UUIDModel):
    """An immutable build of a project on a server (a release directory or an
    image tag). Successful releases stay available for rollback until cleanup
    removes them according to the project's retention."""

    class Status(models.TextChoices):
        BUILDING = "building", "Building"
        ACTIVE = "active", "Active (serving traffic)"
        AVAILABLE = "available", "Available for rollback"
        FAILED = "failed", "Failed"
        REMOVED = "removed", "Removed from server"

    project = models.ForeignKey("projects.Project", on_delete=models.CASCADE, related_name="releases")
    server = models.ForeignKey("servers.Server", on_delete=models.PROTECT, related_name="releases")
    deployment = models.OneToOneField(Deployment, on_delete=models.CASCADE, related_name="release")
    release_id = models.CharField(max_length=40)  # e.g. 20261206T120000-3fa2c1 (dir name / image tag)
    method = models.CharField(max_length=10)
    commit_sha = models.CharField(max_length=40, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.BUILDING, db_index=True)
    artifact = models.JSONField(default=dict, blank=True)  # {"path": ..., "image": ..., "slot": ..., "port": ...}
    activated_at = models.DateTimeField(null=True, blank=True)
    removed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["project", "release_id"], name="release_unique_id_per_project"),
            models.UniqueConstraint(fields=["project"], condition=Q(status="active"), name="release_one_active_per_project"),
        ]
        indexes = [models.Index(fields=["project", "status", "-created_at"])]

    def __str__(self) -> str:
        return f"{self.project} @ {self.release_id}"

    @property
    def can_rollback_to(self) -> bool:
        return self.status == self.Status.AVAILABLE
