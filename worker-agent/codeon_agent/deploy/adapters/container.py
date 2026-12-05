"""Docker and Podman deployments.

Both engines are driven only through the root helper's typed container
operations; the Control Plane never touches an engine socket and no engine
TCP API is used. Images are tagged ``codeon/<app>:<release>`` and labelled
``codeon.app=<app>`` so cleanup can never touch unrelated images.

* Dockerfile projects: the image is built, then a container for the new
  release runs in the inactive blue/green slot, published on 127.0.0.1 only.
* Compose projects: ``compose config`` normalizes the file, CodeOn's policy
  rejects privileged/host-namespace/foreign-bind-mount services, publishes
  only the web service, and pins named volumes so both slots share data.

Docker runs as root via the system daemon (root inside containers unless
the image sets USER). Podman runs **rootless as the per-app user**.
"""

from __future__ import annotations

from typing import Any

from ..context import DeployContext, StepFailed
from ..models import AppActionPayload, CleanupPayload, DeployPayload, RollbackPayload
from ..state import AppState
from .base import DeploymentAdapter, Instance


class ContainerAdapter(DeploymentAdapter):
    engine = "docker"
    method = "docker"

    def validate(self, spec: DeployPayload, ctx: DeployContext) -> None:
        caps = self.call(ctx, "capabilities", "validating")
        if not caps.get(self.engine):
            raise StepFailed(f"{self.engine} is not available on this server", "validating")
        if spec.build.compose_file_path and not caps.get(f"{self.engine}_compose"):
            raise StepFailed(f"{self.engine} compose support is not installed", "validating")
        if not spec.run.app_port:
            raise StepFailed("the container port is required", "validating")
        if not caps.get("nginx"):
            ctx.log("Nginx is not installed: routing is deferred until a proxy is configured.", "warning", "system")

    def prepare(self, spec: DeployPayload, ctx: DeployContext) -> None:
        self.call(ctx, "app_setup", "validating", app=spec.app, engine=self.engine)
        self.call(ctx, "release_prepare", "validating", app=spec.app, release=spec.release_id)
        self.call(ctx, "write_release_config", "validating", app=spec.app, release=spec.release_id,
                  env=spec.secrets.env, manifest=spec.manifest())

    def clone_repository(self, spec: DeployPayload, ctx: DeployContext) -> str:
        sha = super().clone_repository(spec, ctx)
        self.call(ctx, "write_release_config", "cloning", app=spec.app, release=spec.release_id,
                  env=spec.secrets.env, manifest=spec.manifest(sha))
        return sha

    def build(self, spec: DeployPayload, ctx: DeployContext) -> None:
        if spec.build.compose_file_path:
            data = self.call(ctx, "compose_validate", "building", app=spec.app, release=spec.release_id, engine=self.engine,
                             compose_file=self._compose_path(spec.build.root_directory, spec.build.compose_file_path),
                             service=spec.build.compose_service or "web")
            ctx.log(f"Compose file accepted; services: {', '.join(data['services'])}", stream="system")
            return  # compose builds happen during `up --build` in the new slot
        data = self.call(ctx, "container_build", "building", app=spec.app, release=spec.release_id, engine=self.engine,
                         dockerfile=self._compose_path(spec.build.root_directory, spec.build.dockerfile_path or "Dockerfile"),
                         context=spec.build.root_directory, timeout=ctx.remaining(spec.build.timeout_seconds))
        ctx.log(f"Built image {data['image']}", stream="system")

    @staticmethod
    def _compose_path(root: str, path: str) -> str:
        return "/".join(p for p in (root, path) if p)

    def configure(self, spec: DeployPayload, ctx: DeployContext, state: AppState) -> Instance:
        slot = state.inactive_slot
        return Instance(slot=slot, port=state.slots[slot].port, release=spec.release_id, extra={
            "compose_file": self._compose_path(spec.build.root_directory, spec.build.compose_file_path) if spec.build.compose_file_path else "",
            "service": spec.build.compose_service or "web",
            "container_port": spec.run.app_port,
            "memory_mb": spec.run.memory_limit_mb,
            "cpu": spec.run.cpu_limit,
        })

    def prepare_rollback(self, payload: RollbackPayload, manifest: dict[str, Any], state: AppState, ctx: DeployContext) -> Instance:
        slot = state.inactive_slot
        compose = manifest.get("compose_file_path") or ""
        return Instance(slot=slot, port=state.slots[slot].port, release=payload.target_release_id, extra={
            "compose_file": self._compose_path(manifest.get("root_directory", ""), compose) if compose else "",
            "service": manifest.get("compose_service") or "web",
            "container_port": manifest.get("app_port"),
            "memory_mb": manifest.get("memory_limit_mb"),
            "cpu": manifest.get("cpu_limit"),
        })

    def start(self, app: str, instance: Instance, ctx: DeployContext) -> None:
        x = instance.extra
        if x.get("compose_file"):
            self.call(ctx, "compose_up", "starting", app=app, release=instance.release, engine=self.engine, slot=instance.slot,
                      compose_file=x["compose_file"], service=x["service"], host_port=instance.port,
                      container_port=x["container_port"], timeout=ctx.remaining(1800))
        else:
            data = self.call(ctx, "container_run", "starting", app=app, release=instance.release, engine=self.engine,
                             slot=instance.slot, host_port=instance.port, container_port=x["container_port"],
                             memory_mb=x.get("memory_mb"), cpu=x.get("cpu"))
            instance.extra["container"] = data["container"]
            instance.extra["image"] = data["image"]

    def process_running(self, app: str, instance: Instance) -> bool:
        if instance.extra.get("compose_file"):
            return True  # compose health is judged through the published web service
        try:
            state = self.call(None, "container_action", app=app, engine=self.engine, slot=instance.slot, action="status")
        except StepFailed:
            return False
        # A container with its own HEALTHCHECK must also report healthy.
        return bool(state.get("running")) and state.get("health") in (None, "", "healthy")

    def switch_traffic(self, app: str, instance: Instance, ctx: DeployContext) -> dict[str, Any]:
        result = self.call(ctx, "switch_upstream", "switching_traffic", app=app, port=instance.port)
        if not result.get("switched"):
            ctx.log(result.get("reason", "routing not switched"), "warning", "system")
        self.call(ctx, "set_current", "switching_traffic", app=app, release=instance.release)
        return {"routing": "nginx" if result.get("switched") else "deferred"}

    def stop_instance(self, app: str, slot: str, ctx: DeployContext | None) -> None:
        state = self.states.load(app)
        release = state.slots.get(slot).release if state.slots.get(slot) else None
        manifest = self._manifest(app, release) if release else {}
        if manifest.get("compose_file_path"):
            self.call(ctx, "compose_action", "switching_traffic", app=app, release=release, engine=self.engine,
                      slot=slot, action="stop")
        else:
            try:
                self.call(ctx, "container_action", "switching_traffic", app=app, engine=self.engine, slot=slot, action="stop")
            except StepFailed:
                # A just-failed new instance may already be gone; that is fine.
                pass

    def _manifest(self, app: str, release: str | None) -> dict[str, Any]:
        if not release:
            return {}
        try:
            return self.call(None, "read_manifest", app=app, release=release)
        except StepFailed:
            return {}

    def app_action(self, payload: AppActionPayload, action: str) -> dict[str, Any]:
        state = self.states.load(payload.app)
        if not state.active_slot:
            raise StepFailed("the application has no active release on this server")
        manifest = self._manifest(payload.app, state.active_release)
        if manifest.get("compose_file_path"):
            self.call(None, "compose_action", app=payload.app, release=state.active_release, engine=self.engine,
                      slot=state.active_slot, action=action)
            return {"running": action != "stop", "state": "compose " + action, "slot": state.active_slot}
        data = self.call(None, "container_action", app=payload.app, engine=self.engine, slot=state.active_slot, action=action)
        return {"running": data.get("running", False), "state": data.get("state", ""), "slot": state.active_slot}

    def cleanup(self, payload: CleanupPayload) -> dict[str, Any]:
        remove, keep = self.releases_to_remove(payload)
        removed = []
        for release in remove:
            try:
                self.call(None, "remove_release", app=payload.app, release=release, protect=keep)
                removed.append(release)
            except StepFailed:
                continue
        images = self.call(None, "image_remove", app=payload.app, engine=self.engine, keep_releases=keep)
        self.call(None, "cleanup_tmp")
        return {"removed_release_ids": removed, "removed_images": images.get("removed_release_ids", []), "kept_release_ids": keep}


class DockerAdapter(ContainerAdapter):
    engine = "docker"
    method = "docker"


class PodmanAdapter(ContainerAdapter):
    """Rootless Podman as the per-app user (the helper sets up subuid/subgid
    ranges and lingering). The agent's own sandbox is unchanged."""

    engine = "podman"
    method = "podman"
