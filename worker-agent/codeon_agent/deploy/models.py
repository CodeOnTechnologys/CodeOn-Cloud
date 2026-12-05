"""Deployment job payloads (agent side).

Independent copy of ``backend/apps/deployments/payloads.py``: the agent
re-validates every field and rejects unknown ones. The only addition is
``secrets``, which the Control Plane attaches at claim time inside the signed
envelope. Secrets are held in memory for the duration of the job, written
only into the release's root-owned 0640 env file on the server, and never
logged or persisted by the agent.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def _relative(value: str) -> str:
    if value.startswith("/") or ".." in value.split("/"):
        raise ValueError("must be a relative path without '..'")
    return value


def _not_option(value: str) -> str:
    if value.startswith("-"):
        raise ValueError("must not start with '-'")
    return value


Slug = Annotated[str, Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")]
ReleaseId = Annotated[str, Field(pattern=r"^[0-9]{8}T[0-9]{6}-[0-9a-f]{6}$")]
RelPath = Annotated[str, Field(max_length=255, pattern=r"^[A-Za-z0-9._/-]*$"), AfterValidator(_relative)]
Command = Annotated[str, Field(max_length=1000, pattern=r"^[^\r\n\x00]*$")]
Uuid = Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
Method = Literal["native", "docker", "podman"]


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
    compose_service: Annotated[str, Field(pattern=r"^([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?$")] = ""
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


class Secrets(_Model):
    env: dict[str, str] = Field(default_factory=dict)
    git_token: Annotated[str, Field(max_length=500)] | None = None

    @field_validator("env")
    @classmethod
    def _keys(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 200:
            raise ValueError("too many variables")
        for key, val in value.items():
            if not _ENV_KEY.match(key):
                raise ValueError(f"invalid variable name {key!r}")
            if len(val.encode()) > 32 * 1024:
                raise ValueError(f"{key} is too large")
        return value

    def values(self) -> list[str]:
        values = [v for v in self.env.values() if v]
        if self.git_token:
            values.append(self.git_token)
        return values


class DeployPayload(_Model):
    deployment_id: Uuid
    project_id: Uuid
    app: Slug
    release_id: ReleaseId
    method: Method
    framework: Annotated[str, Field(max_length=20)]
    source: SourceSpec
    build: BuildSpec
    run: RunSpec
    health: HealthSpec
    retention: Annotated[int, Field(ge=2, le=50)] = 5
    secrets: Secrets = Field(default_factory=Secrets)

    def manifest(self, commit_sha: str = "") -> dict[str, Any]:
        """Non-secret description of the release, stored root-owned on the
        server so rollbacks can recreate the instance exactly."""
        return {
            "method": self.method,
            "framework": self.framework,
            "start_command": self.run.start_command,
            "root_directory": self.build.root_directory,
            "static": self.run.static,
            "static_output_directory": self.build.static_output_directory,
            "memory_limit_mb": self.run.memory_limit_mb,
            "cpu_limit": self.run.cpu_limit,
            "app_port": self.run.app_port,
            "compose_file_path": self.build.compose_file_path,
            "compose_service": self.build.compose_service,
            "commit_sha": commit_sha,
        }


class RollbackPayload(_Model):
    deployment_id: Uuid
    app: Slug
    method: Method
    target_release_id: ReleaseId
    health: HealthSpec


class AppActionPayload(_Model):
    app: Slug
    method: Method


class CleanupPayload(_Model):
    app: Slug
    method: Method
    keep: Annotated[int, Field(ge=2, le=50)] = 5
    protect_release_ids: list[ReleaseId] = Field(default_factory=list, max_length=60)


DEPLOY_JOB_TYPES = {"deploy_native", "deploy_docker", "deploy_podman"}
ASYNC_JOB_MODELS: dict[str, type[_Model]] = {
    "deploy_native": DeployPayload,
    "deploy_docker": DeployPayload,
    "deploy_podman": DeployPayload,
    "rollback_deployment": RollbackPayload,
    "start_application": AppActionPayload,
    "stop_application": AppActionPayload,
    "restart_application": AppActionPayload,
    "cleanup_release": CleanupPayload,
}
