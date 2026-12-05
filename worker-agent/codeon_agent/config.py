"""Agent configuration.

Sources, lowest to highest precedence:
1. Built-in defaults.
2. TOML file (``/etc/codeon-agent/config.toml`` on Linux,
   ``%PROGRAMDATA%\\CodeOnAgent\\config.toml`` on Windows, or ``--config``).
3. Environment variables ``CODEON_AGENT_<FIELD>`` (upper-case field name).

The configuration never contains secrets: the private key lives in the
state directory and enrollment tokens are read from stdin only.
"""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path, PurePath
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def default_config_path() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "CodeOnAgent" / "config.toml"
    return Path("/etc/codeon-agent/config.toml")


def default_state_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "CodeOnAgent" / "state"
    return Path("/var/lib/codeon-agent")


def default_disk_path() -> str:
    if os.name == "nt":
        return os.environ.get("SystemDrive", "C:") + "\\"
    return "/"


class ConfigError(Exception):
    pass


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    control_plane_url: str
    state_dir: Path = Field(default_factory=default_state_dir)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["json", "text"] = "json"
    heartbeat_interval: int = Field(30, ge=5, le=3600)
    metrics_interval: int = Field(30, ge=5, le=3600)
    job_poll_interval: int = Field(10, ge=2, le=600)
    log_ship_interval: int = Field(15, ge=5, le=600)
    base_backoff: float = Field(2.0, ge=0.5, le=60)
    max_backoff: float = Field(60.0, ge=5, le=3600)
    request_timeout: float = Field(15.0, ge=2, le=120)
    disk_path: str = Field(default_factory=default_disk_path)
    key_rotation_days: int = Field(30, ge=0, le=365)
    max_buffered_samples: int = Field(120, ge=1, le=1000)
    ca_bundle: Path | None = None
    allow_insecure_http: bool = False
    helper_socket: str = "/run/codeon-helper.sock"
    max_concurrent_deployments: int = Field(2, ge=1, le=8)

    @field_validator("control_plane_url")
    @classmethod
    def _url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        parsed = urlparse(value)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ValueError("control_plane_url must be an absolute http(s) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("control_plane_url must not contain credentials, query or fragment")
        if ".." in parsed.path.split("/"):
            raise ValueError("control_plane_url path must not contain '..'")
        return value

    @field_validator("state_dir", "ca_bundle")
    @classmethod
    def _safe_path(cls, value: Path | None) -> Path | None:
        if value is None:
            return value
        if not value.is_absolute():
            raise ValueError("path must be absolute")
        if any(part == ".." for part in PurePath(value).parts):
            raise ValueError("path must not contain '..'")
        return value

    @model_validator(mode="after")
    def _https_required(self) -> AgentConfig:
        parsed = urlparse(self.control_plane_url)
        if parsed.scheme == "http" and not (self.allow_insecure_http and parsed.hostname in LOCAL_HOSTS):
            raise ValueError(
                "control_plane_url must use https:// (plain http is only allowed for localhost "
                "with allow_insecure_http = true, for development)"
            )
        if self.base_backoff > self.max_backoff:
            raise ValueError("base_backoff must not exceed max_backoff")
        return self


_ENV_PREFIX = "CODEON_AGENT_"


def load_config(path: Path | None = None, environ: dict[str, str] | None = None) -> AgentConfig:
    environ = dict(os.environ if environ is None else environ)
    path = path or Path(environ.get(_ENV_PREFIX + "CONFIG", "") or default_config_path())
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"Cannot read config file {path}: {exc}") from exc
    for name in AgentConfig.model_fields:
        env_value = environ.get(_ENV_PREFIX + name.upper())
        if env_value is not None:
            data[name] = env_value
    if isinstance(data.get("allow_insecure_http"), str):
        data["allow_insecure_http"] = data["allow_insecure_http"].lower() in ("1", "true", "yes")
    try:
        return AgentConfig.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'config'}: {e['msg']}" for e in exc.errors())
        raise ConfigError(f"Invalid agent configuration: {problems}") from exc


def is_windows() -> bool:
    return sys.platform.startswith("win")
