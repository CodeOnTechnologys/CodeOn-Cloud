"""Projects: a Git repository deployed to one target VPS with one method."""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from apps.core import validators as v
from apps.core.models import UUIDModel


class DeploymentMethod(models.TextChoices):
    NATIVE = "native", "Native (systemd + Nginx)"
    DOCKER = "docker", "Docker"
    PODMAN = "podman", "Podman"


class Framework(models.TextChoices):
    DJANGO = "django", "Django"
    FLASK = "flask", "Flask"
    FASTAPI = "fastapi", "FastAPI"
    PYTHON = "python", "Python (generic)"
    NODEJS = "nodejs", "Node.js"
    REACT = "react", "React (static build)"
    NEXTJS = "nextjs", "Next.js"
    STATIC = "static", "Static site"
    PHP = "php", "PHP"
    LARAVEL = "laravel", "Laravel"
    CUSTOM = "custom", "Custom"


# Frameworks that produce static files served directly by the reverse proxy
# (no long-running process, so no start command / app port required).
STATIC_FRAMEWORKS = {Framework.STATIC, Framework.REACT}


def _default_timeout() -> int:
    return settings.CODEON_DEFAULT_DEPLOY_TIMEOUT_SECONDS


class Project(UUIDModel):
    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=63, unique=True, validators=[v.validate_slug_name])
    description = models.CharField(max_length=300, blank=True)
    server = models.ForeignKey("servers.Server", on_delete=models.PROTECT, related_name="projects")
    deployment_method = models.CharField(max_length=10, choices=DeploymentMethod.choices, default=DeploymentMethod.NATIVE)
    framework = models.CharField(max_length=12, choices=Framework.choices, default=Framework.CUSTOM)

    # Source
    repository_url = models.CharField(max_length=500, validators=[v.validate_repository_url])
    branch = models.CharField(max_length=200, default="main", validators=[v.validate_git_ref])
    pinned_commit = models.CharField(
        max_length=40, blank=True, validators=[v.validate_commit_sha], help_text="Deploy this commit instead of HEAD."
    )
    git_credential = models.ForeignKey(
        "git_integrations.GitCredential", null=True, blank=True, on_delete=models.PROTECT, related_name="projects"
    )

    # Build & run (commands run on the target VPS inside the project's build env)
    root_directory = models.CharField(max_length=255, blank=True, validators=[v.validate_relative_path])
    install_command = models.CharField(max_length=1000, blank=True, validators=[v.validate_command])
    build_command = models.CharField(max_length=1000, blank=True, validators=[v.validate_command])
    start_command = models.CharField(max_length=1000, blank=True, validators=[v.validate_command])
    app_port = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1024), MaxValueValidator(65535)]
    )
    health_check_path = models.CharField(max_length=255, default="/", blank=True)
    health_check_timeout_seconds = models.PositiveSmallIntegerField(
        default=60, validators=[MinValueValidator(5), MaxValueValidator(600)]
    )
    dockerfile_path = models.CharField(
        max_length=255, blank=True, default="Dockerfile", validators=[v.validate_relative_path]
    )
    compose_file_path = models.CharField(max_length=255, blank=True, validators=[v.validate_relative_path])
    deploy_timeout_seconds = models.PositiveIntegerField(
        default=_default_timeout, validators=[MinValueValidator(60), MaxValueValidator(4 * 3600)]
    )

    # Container resource limits (Docker/Podman). Native uses systemd equivalents.
    cpu_limit = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True, help_text="CPUs, e.g. 1.5")
    memory_limit_mb = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(32)])

    environment_groups = models.ManyToManyField("environment.EnvironmentGroup", blank=True, related_name="projects")
    is_paused = models.BooleanField(default=False, help_text="Paused projects reject new deployments.")

    current_deployment = models.ForeignKey(
        "deployments.Deployment", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["server", "name"])]

    def __str__(self) -> str:
        return self.name

    @property
    def is_static(self) -> bool:
        return self.framework in STATIC_FRAMEWORKS

    def clean(self) -> None:
        errors: dict[str, str] = {}
        if self.health_check_path and not self.health_check_path.startswith("/"):
            errors["health_check_path"] = "Health check path must start with '/'."
        if self.deployment_method == DeploymentMethod.NATIVE and not self.is_static:
            if not self.start_command:
                errors["start_command"] = "A start command is required for native, non-static applications."
            if not self.app_port:
                errors["app_port"] = "An application port is required for native, non-static applications."
        if self.deployment_method in (DeploymentMethod.DOCKER, DeploymentMethod.PODMAN):
            if not (self.dockerfile_path or self.compose_file_path):
                errors["dockerfile_path"] = "Provide a Dockerfile path or a Compose file path."
            if not self.compose_file_path and not self.app_port:
                errors["app_port"] = "Container port is required when deploying from a Dockerfile."
        if self.server_id and self.deployment_method != DeploymentMethod.NATIVE:
            server = self.server
            if self.deployment_method not in server.supported_deployment_methods:
                errors["deployment_method"] = (
                    f"{self.get_deployment_method_display()} is not available on {server.name} "
                    "(as reported by its agent)."
                )
        if errors:
            raise ValidationError(errors)
