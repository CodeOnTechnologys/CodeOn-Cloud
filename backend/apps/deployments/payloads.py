"""Typed payloads for deployment jobs (Control Plane side).

The Worker Agent validates the same shapes independently with its own copy
(``worker-agent/codeon_agent/deploy/models.py``); unknown fields are rejected
on both sides. Secrets are NEVER part of these models: they are attached at
claim time under ``secrets`` (see ``apps.agents.services.jobs.claim_jobs``),
travel only inside the signed envelope over TLS, and are never stored in the
job row.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

Slug = Annotated[str, Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")]
ReleaseId = Annotated[str, Field(pattern=r"^[0-9]{8}T[0-9]{6}-[0-9a-f]{6}$")]


def _relative(value: str) -> str:
    if value.startswith("/") or ".." in value.split("/"):
        raise ValueError("must be a relative path without '..'")
    return value


def _not_option(value: str) -> str:
    if value.startswith("-"):
        raise ValueError("must not start with '-'")
    return value


RelPath = Annotated[str, Field(max_length=255, pattern=r"^[A-Za-z0-9._/-]*$"), AfterValidator(_relative)]
Command = Annotated[str, Field(max_length=1000, pattern=r"^[^\r\n\x00]*$")]
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceSpec(_Model):
    repository_url: Annotated[str, Field(max_length=500, pattern=r"^https://[^\s@?#]+$")]
    ref: Annotated[str, Field(max_length=200, pattern=r"^[A-Za-z0-9._/\-]+$"), AfterValidator(_not_option)]
    commit: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{7,40}$")] | None = None
    uses_credential: bool = False


class BuildSpec(_Model):
    root_directory: RelPath = ""
    install_command: Command = ""
    build_command: Command = ""
    static_output_directory: RelPath = ""
    dockerfile_path: RelPath = ""
    compose_file_path: RelPath = ""
    compose_service: Slug | Literal[""] = ""
    timeout_seconds: Annotated[int, Field(ge=60, le=4 * 3600)] = 1800


class RunSpec(_Model):
    start_command: Command = ""
    app_port: Annotated[int, Field(ge=1, le=65535)] | None = None
    cpu_limit: Annotated[float, Field(gt=0, le=64)] | None = None
    memory_limit_mb: Annotated[int, Field(ge=32, le=262144)] | None = None
    static: bool = False


class HealthSpec(_Model):
    type: Literal["http", "tcp", "process"] = "http"
    path: Annotated[str, Field(max_length=255, pattern=r"^/[A-Za-z0-9._~!$&'()*+,;=:@/%-]*$")] = "/"
    expected_status: Annotated[int, Field(ge=100, le=599)] = 200
    expected_content: Annotated[str, Field(max_length=200)] = ""
    timeout_seconds: Annotated[int, Field(ge=1, le=60)] = 5
    retries: Annotated[int, Field(ge=1, le=60)] = 10
    interval_seconds: Annotated[int, Field(ge=1, le=60)] = 3


class DeployPayload(_Model):
    deployment_id: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
    project_id: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
    app: Slug
    release_id: ReleaseId
    method: Literal["native", "docker", "podman"]
    framework: Annotated[str, Field(max_length=20)]
    source: SourceSpec
    build: BuildSpec
    run: RunSpec
    health: HealthSpec
    retention: Annotated[int, Field(ge=2, le=50)] = 5


class RollbackPayload(_Model):
    deployment_id: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
    app: Slug
    method: Literal["native", "docker", "podman"]
    target_release_id: ReleaseId
    health: HealthSpec


class AppActionPayload(_Model):
    app: Slug
    method: Literal["native", "docker", "podman"]


class CleanupPayload(_Model):
    app: Slug
    method: Literal["native", "docker", "podman"]
    keep: Annotated[int, Field(ge=2, le=50)] = 5
    protect_release_ids: list[ReleaseId] = Field(default_factory=list, max_length=60)
