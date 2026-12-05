"""Environment variable resolution and management."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from .models import EnvironmentVariable

# Names the platform itself sets for the application; projects may not override them.
RESERVED_KEYS = {"PORT", "CODEON_RELEASE", "CODEON_APP"}
MAX_VARIABLES = 200
MAX_VALUE_BYTES = 32 * 1024


def resolve_for_deployment(project, deployment=None) -> dict[str, str]:
    """Merged plaintext environment: groups (attach order) < project < deployment.

    Only called when building a signed agent job; the result is never stored
    or logged.
    """
    env: dict[str, str] = {}
    for group in project.environment_groups.order_by("name"):
        for var in group.variables.all():
            env[var.key] = var.value
    for var in project.env_vars.all():
        env[var.key] = var.value
    if deployment is not None:
        for var in deployment.env_overrides.all():
            env[var.key] = var.value
    for key in RESERVED_KEYS:
        env.pop(key, None)
    return env


def secret_values(project) -> list[str]:
    """Values to redact from build/deploy logs for this project."""
    values = [v.value for v in project.env_vars.filter(is_secret=True)]
    for group in project.environment_groups.all():
        values += [v.value for v in group.variables.filter(is_secret=True)]
    if project.git_credential_id:
        values.append(project.git_credential.token)
    return [v for v in values if v]


def set_project_variable(project, key: str, value: str, *, is_secret: bool) -> EnvironmentVariable:
    if key in RESERVED_KEYS:
        raise ValueError(f"{key} is reserved by CodeOn.")
    if len(value.encode()) > MAX_VALUE_BYTES:
        raise ValueError("Value is too large (max 32 KiB).")
    if "\x00" in value:
        raise ValueError("Value contains a NUL byte.")
    with transaction.atomic():
        var = EnvironmentVariable.objects.select_for_update().filter(project=project, key=key).first()
        if var is None:
            if project.env_vars.count() >= MAX_VARIABLES:
                raise ValueError(f"At most {MAX_VARIABLES} variables per project.")
            var = EnvironmentVariable(project=project, key=key)
        elif var.value != value:
            var.version += 1
            var.rotated_at = timezone.now()
        var.value = value
        var.is_secret = is_secret
        var.full_clean()
        var.save()
    return var
