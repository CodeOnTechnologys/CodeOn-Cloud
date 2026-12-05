"""In-app notifications (deployment results, servers going offline, expiring certificates)."""

from __future__ import annotations

from django.conf import settings
from django.db import models


class Notification(models.Model):
    class Level(models.TextChoices):
        INFO = "info", "Info"
        SUCCESS = "success", "Success"
        WARNING = "warning", "Warning"
        ERROR = "error", "Error"

    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    level = models.CharField(max_length=8, choices=Level.choices, default=Level.INFO)
    event_type = models.CharField(max_length=60)  # e.g. "deployment.failed"
    title = models.CharField(max_length=140)
    message = models.CharField(max_length=500, blank=True)
    link = models.CharField(max_length=300, blank=True, help_text="Relative URL inside CodeOn.")
    read_at = models.DateTimeField(null=True, blank=True)
    # Groups repeated events (e.g. the same server flapping) into one notification.
    dedupe_key = models.CharField(max_length=120, blank=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["recipient", "read_at", "-created_at"])]

    def __str__(self) -> str:
        return self.title
