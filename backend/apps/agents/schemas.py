"""Pydantic schemas for the agent API (v1).

Every model forbids unknown fields and bounds every string, list and number,
so a compromised or buggy agent cannot push oversized or unexpected data.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Str40 = Annotated[str, StringConstraints(max_length=40, strip_whitespace=True)]
Str80 = Annotated[str, StringConstraints(max_length=80, strip_whitespace=True)]
Str120 = Annotated[str, StringConstraints(max_length=120, strip_whitespace=True)]
Str253 = Annotated[str, StringConstraints(max_length=253, strip_whitespace=True)]
PublicKeyB64 = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9+/]{43}=$")]
RuntimeName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_.-]{0,31}$")]
UnixTs = Annotated[int, Field(ge=1_500_000_000, le=4_102_444_800)]  # 2017 .. 2100
NonNegInt = Annotated[int, Field(ge=0, le=2**62)]
Percent = Annotated[float, Field(ge=0, le=100)]
NonNegFloat = Annotated[float, Field(ge=0, le=1e15)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_max_length=4000)


# ------------------------------------------------------------- enrollment
class EnrollRequest(Strict):
    token: Annotated[str, StringConstraints(min_length=20, max_length=200, pattern=r"^[A-Za-z0-9_\-]+$")]
    public_key: PublicKeyB64
    agent_version: Str40
    hostname: Str253 = ""


# --------------------------------------------------------------- heartbeat
class ContainerEngine(Strict):
    available: bool = False
    version: Str40 = ""
    rootless: bool | None = None


class NetworkInterface(Strict):
    name: Str80
    addresses: list[Str80] = Field(default_factory=list, max_length=16)
    is_up: bool = True
    speed_mbps: Annotated[int, Field(ge=0, le=10_000_000)] | None = None


class HeartbeatRequest(Strict):
    timestamp: UnixTs
    agent_version: Str40
    hostname: Str253
    os_name: Str80
    os_version: Str80 = ""
    kernel_version: Str120 = ""
    architecture: Str40 = ""
    python_version: Str40 = ""
    cpu_count: Annotated[int, Field(ge=1, le=4096)] | None = None
    memory_total_bytes: NonNegInt | None = None
    disk_total_bytes: NonNegInt | None = None
    boot_time: UnixTs | None = None
    uptime_seconds: NonNegInt | None = None
    runtimes: dict[RuntimeName, Str80] = Field(default_factory=dict, max_length=32)
    docker: ContainerEngine = Field(default_factory=ContainerEngine)
    podman: ContainerEngine = Field(default_factory=ContainerEngine)
    network_interfaces: list[NetworkInterface] = Field(default_factory=list, max_length=32)


# ----------------------------------------------------------------- metrics
class MetricSample(Strict):
    timestamp: UnixTs
    cpu_percent: Percent
    cpu_count: Annotated[int, Field(ge=1, le=4096)] | None = None
    load_1: NonNegFloat | None = None
    load_5: NonNegFloat | None = None
    load_15: NonNegFloat | None = None
    memory_total_bytes: NonNegInt
    memory_used_bytes: NonNegInt
    memory_available_bytes: NonNegInt
    memory_percent: Percent
    disk_total_bytes: NonNegInt
    disk_used_bytes: NonNegInt
    disk_free_bytes: NonNegInt
    disk_percent: Percent
    net_bytes_sent_total: NonNegInt | None = None
    net_bytes_recv_total: NonNegInt | None = None
    net_sent_bytes_per_sec: NonNegFloat = 0
    net_recv_bytes_per_sec: NonNegFloat = 0
    uptime_seconds: NonNegInt | None = None
    process_count: Annotated[int, Field(ge=0, le=10_000_000)] | None = None


class MetricsRequest(Strict):
    samples: list[MetricSample] = Field(min_length=1, max_length=120)


# ------------------------------------------------------------------ status
class StatusRequest(Strict):
    state: Literal["running", "degraded", "error", "stopping"]
    message: Annotated[str, StringConstraints(max_length=300)] = ""


# -------------------------------------------------------------------- jobs
class JobPollRequest(Strict):
    max_jobs: Annotated[int, Field(ge=1, le=10)] = 5


class JobResultRequest(Strict):
    status: Literal["succeeded", "failed"]
    result: dict[str, Any] = Field(default_factory=dict)
    error: Annotated[str, StringConstraints(max_length=4000)] = ""
    started_at: UnixTs | None = None
    finished_at: UnixTs | None = None

    @field_validator("result")
    @classmethod
    def _bounded_result(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(value) > 100:
            raise ValueError("result has too many keys")
        return value


# -------------------------------------------------------------------- logs
class LogEntry(Strict):
    timestamp: UnixTs
    level: Literal["debug", "info", "warning", "error", "critical"]
    logger: Str80 = ""
    message: Annotated[str, StringConstraints(min_length=1, max_length=4000)]


class LogsRequest(Strict):
    entries: list[LogEntry] = Field(min_length=1, max_length=200)


# ------------------------------------------------------------ key rotation
class RotateKeyRequest(Strict):
    new_public_key: PublicKeyB64
    proof: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9+/]{86}==$")]


# ------------------------------------------------------ deployment progress
class DeployLogLine(Strict):
    sequence: Annotated[int, Field(ge=0, le=999_999_998)]
    timestamp: UnixTs
    level: Literal["debug", "info", "warning", "error"] = "info"
    stream: Literal["system", "build", "deploy", "app"] = "deploy"
    stage: Annotated[str, StringConstraints(max_length=20)] = ""
    message: Annotated[str, StringConstraints(max_length=4000)]


class ProgressRequest(Strict):
    stage: Literal[
        "validating", "cloning", "building", "deploying", "starting",
        "health_checking", "switching_traffic", "rolling_back",
    ] | None = None
    message: Annotated[str, StringConstraints(max_length=300)] = ""
    logs: list[DeployLogLine] = Field(default_factory=list, max_length=500)
