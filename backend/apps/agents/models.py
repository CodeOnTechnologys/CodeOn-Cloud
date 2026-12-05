"""Worker Agent identity and enrollment.

Authentication design (protocol implemented in Phase 2):

* An administrator creates an :class:`AgentEnrollment` for a server. The
  plaintext token is shown exactly once; only its SHA-256 hash is stored.
  Tokens are high-entropy (256 bits) so a fast hash is appropriate.
* During enrollment the agent generates an Ed25519 key pair locally and
  sends the public key. The Control Plane stores only public keys, so a
  database leak cannot be used to impersonate an agent.
* Every agent request is signed (method, path, timestamp, nonce, body
  hash). Timestamps outside a skew window and reused nonces are rejected.
* Rotation: the agent signs a new public key with its current key; the
  previous key stays valid for a short grace period.
"""

from __future__ import annotations

import hashlib

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.core.models import UUIDModel
from apps.servers.models import Server


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Agent(UUIDModel):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        REVOKED = "revoked", "Revoked"

    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name="agents")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE, db_index=True)
    version = models.CharField(max_length=40, blank=True)

    public_key = models.CharField(max_length=64)  # base64 raw Ed25519 public key (32 bytes)
    key_fingerprint = models.CharField(max_length=64, unique=True)  # sha256 hex of the raw key
    previous_public_key = models.CharField(max_length=64, blank=True)
    previous_key_valid_until = models.DateTimeField(null=True, blank=True)
    key_rotated_at = models.DateTimeField(null=True, blank=True)

    enrolled_at = models.DateTimeField(default=timezone.now)
    enrolled_from_ip = models.GenericIPAddressField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_seen_ip = models.GenericIPAddressField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_reason = models.CharField(max_length=200, blank=True)
    # Last self-reported lifecycle state (running/degraded/error/stopping).
    reported_state = models.CharField(max_length=12, blank=True)
    reported_state_message = models.CharField(max_length=300, blank=True)
    reported_state_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-enrolled_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["server"], condition=Q(status="active"), name="agents_one_active_agent_per_server"
            ),
        ]

    def __str__(self) -> str:
        return f"agent:{self.key_fingerprint[:12]} ({self.server})"

    @property
    def is_active(self) -> bool:
        return self.status == self.Status.ACTIVE


class AgentEnrollment(UUIDModel):
    """A short-lived, single-use enrollment token for a server."""

    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name="enrollments")
    token_hash = models.CharField(max_length=64, unique=True)
    token_hint = models.CharField(max_length=8, help_text="Last characters of the token, for identification.")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)
    used_from_ip = models.GenericIPAddressField(null=True, blank=True)
    agent = models.OneToOneField(Agent, null=True, blank=True, on_delete=models.SET_NULL, related_name="enrollment")
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"enrollment ...{self.token_hint} for {self.server}"

    @property
    def is_usable(self) -> bool:
        return self.used_at is None and self.revoked_at is None and self.expires_at > timezone.now()


class AgentLogEntry(models.Model):
    """Operational log lines shipped by an agent (already redacted agent-side
    and redacted again on ingest). Retained for CODEON_AGENT_LOG_RETENTION_DAYS."""

    class Level(models.TextChoices):
        DEBUG = "debug", "Debug"
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        ERROR = "error", "Error"
        CRITICAL = "critical", "Critical"

    id = models.BigAutoField(primary_key=True)
    server = models.ForeignKey(Server, on_delete=models.CASCADE, related_name="agent_logs")
    agent = models.ForeignKey(Agent, null=True, on_delete=models.SET_NULL, related_name="logs")
    timestamp = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)
    level = models.CharField(max_length=8, choices=Level.choices, default=Level.INFO)
    logger = models.CharField(max_length=100, blank=True)
    message = models.TextField(max_length=4000)

    class Meta:
        ordering = ["-timestamp", "-id"]
        indexes = [
            models.Index(fields=["server", "-timestamp"]),
            models.Index(fields=["server", "level", "-timestamp"]),
        ]

    def __str__(self) -> str:
        return f"[{self.level}] {self.message[:60]}"
