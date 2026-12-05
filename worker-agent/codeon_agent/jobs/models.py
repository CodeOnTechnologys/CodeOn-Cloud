"""Typed job definitions accepted by the agent.

Only the job types in ``PAYLOAD_MODELS`` are executable. Unknown types are
rejected *before* any handler runs. There is deliberately no job type that
carries a shell command.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    job_id: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
    job_type: Annotated[str, Field(max_length=40)]
    agent_id: Annotated[str, Field(max_length=36)]
    server_id: Annotated[str, Field(max_length=36)]
    payload: dict[str, Any]
    issued_at: int
    expires_at: int
    timeout_seconds: Annotated[int, Field(ge=1, le=4 * 3600)]
    attempt: Annotated[int, Field(ge=0, le=100)]
    idempotency_key: Annotated[str, Field(max_length=100)]


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmptyPayload(_Payload):
    pass


class HealthCheckPayload(_Payload):
    url: Annotated[str, Field(max_length=300)] | None = None
    expected_status: Annotated[int, Field(ge=100, le=599)] = 200
    timeout_seconds: Annotated[int, Field(ge=1, le=30)] = 5

    @field_validator("url")
    @classmethod
    def _local_only(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("health check URL must target the local host")
        if parsed.username or parsed.password:
            raise ValueError("credentials are not allowed in health check URLs")
        return value


PAYLOAD_MODELS: dict[str, type[BaseModel]] = {
    "collect_metrics": EmptyPayload,
    "health_check": HealthCheckPayload,
    "report_agent_status": EmptyPayload,
    "runtime_detection": EmptyPayload,
}


def _register_deployment_models() -> None:
    from ..deploy.models import ASYNC_JOB_MODELS

    PAYLOAD_MODELS.update(ASYNC_JOB_MODELS)


_register_deployment_models()


class Outcome(BaseModel):
    status: Literal["succeeded", "failed"]
    result: dict[str, Any] = Field(default_factory=dict)
    error: str = ""
    started_at: int | None = None
    finished_at: int | None = None
