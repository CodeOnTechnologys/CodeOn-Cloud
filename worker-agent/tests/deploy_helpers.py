"""Shared fixtures for deployment tests."""

from __future__ import annotations

import uuid
from pathlib import Path

from codeon_agent.deploy.adapters.container import DockerAdapter, PodmanAdapter
from codeon_agent.deploy.adapters.native import NativeAdapter
from codeon_agent.deploy.context import DeployContext
from codeon_agent.deploy.models import DeployPayload
from codeon_agent.deploy.state import AppStateStore
from codeon_agent.privileged.ipc import LocalHelperClient
from codeon_agent.privileged.ops import HelperConfig, HelperOps

from .fakesystem import FakeSystem

_counter = [0]


def release_id() -> str:
    _counter[0] += 1
    return f"20261206T1200{_counter[0]:02d}-{_counter[0]:06x}"


class ProgressClient:
    """Captures progress posts; can request cancellation."""

    def __init__(self) -> None:
        self.posts: list[dict] = []
        self.cancel = False
        self.results: dict[str, dict] = {}

    def post(self, endpoint: str, body: dict) -> dict:
        self.posts.append({"endpoint": endpoint, **body})
        return {"cancel_requested": self.cancel}

    def submit_result(self, job_id: str, body: dict) -> dict:
        self.results[job_id] = body
        return {}

    @property
    def stages(self) -> list[str]:
        return [p["stage"] for p in self.posts if p.get("stage")]

    @property
    def log_text(self) -> str:
        return "\n".join(line["message"] for p in self.posts for line in p.get("logs", []))


class Env:
    def __init__(self, tmp: Path) -> None:
        self.fake = FakeSystem(tmp / "root")
        (tmp / "root").mkdir()
        self.ops = HelperOps(
            HelperConfig(fs_prefix=str(tmp / "root")), runner=self.fake, which=self.fake.which
        )
        self.ops.runner.default_env = {"PATH": "/usr/bin"}
        self.helper = LocalHelperClient(self.ops)
        self.states = AppStateStore(tmp / "agent-state")
        fast = lambda _s: None  # noqa: E731 - no real sleeping between health attempts
        self.native = NativeAdapter(self.helper, self.states, health_sleep=fast)
        self.docker = DockerAdapter(self.helper, self.states, health_sleep=fast)
        self.podman = PodmanAdapter(self.helper, self.states, health_sleep=fast)
        self.client = ProgressClient()

    def ctx(self, secrets=None, timeout=600) -> DeployContext:
        return DeployContext(self.client, str(uuid.uuid4()), secret_values=secrets or [], timeout_seconds=timeout)

    def path(self, posix: str) -> Path:
        return self.fake.p(posix)


def payload(method: str = "native", **overrides) -> DeployPayload:
    data = {
        "deployment_id": str(uuid.uuid4()),
        "project_id": str(uuid.uuid4()),
        "app": "demo",
        "release_id": release_id(),
        "method": method,
        "framework": "flask",
        "source": {"repository_url": "https://github.com/example/demo.git", "ref": "main", "commit": None, "uses_credential": False},
        "build": {"install_command": "pip install -r requirements.txt", "build_command": "", "timeout_seconds": 600,
                  "dockerfile_path": "Dockerfile" if method != "native" else "", "root_directory": "",
                  "static_output_directory": "", "compose_file_path": "", "compose_service": ""},
        "run": {"start_command": "gunicorn -b 127.0.0.1:$PORT app:app", "app_port": 8000 if method != "native" else None,
                "cpu_limit": None, "memory_limit_mb": 256, "static": False},
        "health": {"type": "http", "path": "/health", "expected_status": 200, "expected_content": "",
                   "timeout_seconds": 2, "retries": 3, "interval_seconds": 1},
        "retention": 3,
        "secrets": {"env": {"DATABASE_PASSWORD": "s3cret-value-123"}, "git_token": None},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key] = {**data[key], **value}
        else:
            data[key] = value
    return DeployPayload.model_validate(data)
