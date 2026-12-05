"""Environment variables and secrets.

Values are always encrypted at rest (AES-256-GCM). ``is_secret`` controls
display: secret values are masked in the UI and never returned by ordinary
API responses; they are only resolved when building a signed agent job.

Scope precedence when resolving a deployment's environment (Phase 3):
group (in attach order) < project < deployment override.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from apps.core.fields import EncryptedTextField
from apps.core.models import TimeStampedModel
from apps.core.validators import validate_env_key


class EnvironmentGroup(TimeStampedModel):
    name = models.CharField(max_length=80, unique=True)
    description = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class EnvironmentVariable(TimeStampedModel):
    key = models.CharField(max_length=128, validators=[validate_env_key])
    value = EncryptedTextField(blank=True)
    is_secret = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1, help_text="Incremented on every value change (rotation).")
    rotated_at = models.DateTimeField(null=True, blank=True)

    # Exactly one scope must be set (enforced by a check constraint).
    project = models.ForeignKey("projects.Project", null=True, blank=True, on_delete=models.CASCADE, related_name="env_vars")
    group = models.ForeignKey(EnvironmentGroup, null=True, blank=True, on_delete=models.CASCADE, related_name="variables")
    deployment = models.ForeignKey(
        "deployments.Deployment", null=True, blank=True, on_delete=models.CASCADE, related_name="env_overrides"
    )

    class Meta:
        ordering = ["key"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(project__isnull=False, group__isnull=True, deployment__isnull=True)
                    | Q(project__isnull=True, group__isnull=False, deployment__isnull=True)
                    | Q(project__isnull=True, group__isnull=True, deployment__isnull=False)
                ),
                name="env_exactly_one_scope",
            ),
            models.UniqueConstraint(fields=["project", "key"], condition=Q(project__isnull=False), name="env_unique_project_key"),
            models.UniqueConstraint(fields=["group", "key"], condition=Q(group__isnull=False), name="env_unique_group_key"),
            models.UniqueConstraint(
                fields=["deployment", "key"], condition=Q(deployment__isnull=False), name="env_unique_deployment_key"
            ),
        ]

    def __str__(self) -> str:
        return self.key

    @property
    def masked_value(self) -> str:
        if not self.is_secret:
            return self.value
        return "••••••••" if self.value else ""
