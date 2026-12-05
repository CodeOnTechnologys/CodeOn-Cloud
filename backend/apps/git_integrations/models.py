"""Git credentials, per-project webhook integration and delivery tracking."""

from __future__ import annotations

from django.db import models

from apps.core.fields import EncryptedTextField
from apps.core.models import UUIDModel


class GitProvider(models.TextChoices):
    GITHUB = "github", "GitHub"
    GENERIC = "generic", "Generic HTTPS Git"


class GitCredential(UUIDModel):
    """A Personal Access Token for private repositories (encrypted at rest).

    The token is never returned by APIs or written to logs; it is delivered
    to a Worker Agent only inside an authenticated, signed clone job and is
    passed to git through an askpass helper rather than the URL.
    """

    name = models.CharField(max_length=80, unique=True)
    provider = models.CharField(max_length=12, choices=GitProvider.choices, default=GitProvider.GITHUB)
    username = models.CharField(max_length=100, blank=True, help_text="Optional; GitHub accepts any username for PATs.")
    token = EncryptedTextField()
    token_hint = models.CharField(max_length=8, blank=True)
    expires_at = models.DateField(null=True, blank=True, help_text="Token expiry, if known (for rotation reminders).")
    last_used_at = models.DateTimeField(null=True, blank=True)
    rotated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    def set_token(self, token: str) -> None:
        self.token = token
        self.token_hint = token[-4:] if len(token) >= 8 else ""


class GitIntegration(UUIDModel):
    """Webhook-driven automation for one project."""

    project = models.OneToOneField("projects.Project", on_delete=models.CASCADE, related_name="git_integration")
    provider = models.CharField(max_length=12, choices=GitProvider.choices, default=GitProvider.GITHUB)
    webhook_secret = EncryptedTextField()
    webhook_enabled = models.BooleanField(default=False)
    auto_deploy = models.BooleanField(default=False, help_text="Deploy automatically on push to the tracked branch.")
    last_delivery_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"{self.get_provider_display()} integration for {self.project}"


class WebhookDelivery(models.Model):
    """Every received webhook, keyed by provider delivery id (replay/duplicate guard)."""

    class Outcome(models.TextChoices):
        ACCEPTED = "accepted", "Accepted — deployment queued"
        IGNORED = "ignored", "Ignored"
        REJECTED = "rejected", "Rejected"
        DUPLICATE = "duplicate", "Duplicate"

    integration = models.ForeignKey(
        GitIntegration, null=True, blank=True, on_delete=models.SET_NULL, related_name="deliveries"
    )
    delivery_id = models.CharField(max_length=100)
    provider = models.CharField(max_length=12, choices=GitProvider.choices)
    event = models.CharField(max_length=50)
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)
    outcome = models.CharField(max_length=10, choices=Outcome.choices)
    reason = models.CharField(max_length=200, blank=True)
    ref = models.CharField(max_length=255, blank=True)
    commit_sha = models.CharField(max_length=40, blank=True)
    deployment = models.ForeignKey(
        "deployments.Deployment", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-received_at"]
        constraints = [
            models.UniqueConstraint(fields=["provider", "delivery_id"], name="git_unique_webhook_delivery"),
        ]

    def __str__(self) -> str:
        return f"{self.provider}:{self.delivery_id} ({self.outcome})"
