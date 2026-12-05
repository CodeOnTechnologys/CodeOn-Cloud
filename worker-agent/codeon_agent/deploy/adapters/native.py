"""Native deployments: per-release directories, sandboxed builds, systemd
blue/green slots, Nginx upstream switching.

Layout on the server (created and owned by the root helper)::

    /opt/codeon/apps/<app>/
      current -> releases/<release>     (repointed only after a healthy switch)
      releases/<release>/                (checkout + build output, app-user owned)
      shared/{logs,storage,uploads,.home} (persistent, never deleted by CodeOn)
      config/<release>.env|.json         (root:app 0640; per release, so rollbacks
                                          restore that release's environment)

Process apps run as ``codeon-app-<app>-{blue,green}.service`` with
``PORT`` set to the slot's port. Static sites (static / React builds) have no
process: the release is verified (index.html present) and ``current`` is
switched atomically; Nginx serves ``current/<output>``.
"""

from __future__ import annotations

from typing import Any

from ..context import DeployContext, StepFailed
from ..models import AppActionPayload, CleanupPayload, DeployPayload, RollbackPayload
from ..state import AppState
from .base import DeploymentAdapter, Instance


class NativeAdapter(DeploymentAdapter):
    method = "native"

    def validate(self, spec: DeployPayload, ctx: DeployContext) -> None:
        caps = self.call(ctx, "capabilities", "validating")
        missing = [tool for tool in ("git", "systemd-run", "systemctl", "useradd") if not caps.get(tool)]
        if missing:
            raise StepFailed(f"server is missing required tools: {', '.join(missing)}", "validating")
        if not spec.run.static and not spec.run.start_command:
            raise StepFailed("a start command is required", "validating")
        if not caps.get("nginx"):
            ctx.log("Nginx is not installed: the release will be started and health-checked, "
                    "but public routing is deferred until a proxy is configured.", "warning", "system")

    def prepare(self, spec: DeployPayload, ctx: DeployContext) -> None:
        self.call(ctx, "app_setup", "validating", app=spec.app)
        self.call(ctx, "release_prepare", "validating", app=spec.app, release=spec.release_id)
        # Environment and manifest are written before the build so build steps
        # (e.g. NEXT_PUBLIC_* variables) can read them through EnvironmentFile.
        self.call(ctx, "write_release_config", "validating", app=spec.app, release=spec.release_id,
                  env=spec.secrets.env, manifest=spec.manifest())

    def clone_repository(self, spec: DeployPayload, ctx: DeployContext) -> str:
        sha = super().clone_repository(spec, ctx)
        self.call(ctx, "write_release_config", "cloning", app=spec.app, release=spec.release_id,
                  env=spec.secrets.env, manifest=spec.manifest(sha))
        return sha

    def build(self, spec: DeployPayload, ctx: DeployContext) -> None:
        for label, command in (("install", spec.build.install_command), ("build", spec.build.build_command)):
            if not command:
                continue
            ctx.log(f"$ {command}", stream="system")
            self.call(
                ctx, "run_build", "building", app=spec.app, release=spec.release_id, command=command,
                workdir=spec.build.root_directory, timeout=ctx.remaining(spec.build.timeout_seconds),
                memory_mb=spec.run.memory_limit_mb, cpu=spec.run.cpu_limit,
            )
            ctx.log(f"{label} step finished", stream="system")

    def configure(self, spec: DeployPayload, ctx: DeployContext, state: AppState) -> Instance:
        if spec.run.static:
            output = "/".join(p for p in (spec.build.root_directory, spec.build.static_output_directory) if p)
            data = self.call(ctx, "static_check", "deploying", app=spec.app, release=spec.release_id, output_dir=output)
            ctx.log(f"Static output verified at {data['path']}", stream="system")
            return Instance(slot=state.inactive_slot, port=None, release=spec.release_id, extra={"path": data["path"]})
        slot = state.inactive_slot
        port = state.slots[slot].port
        self.call(ctx, "install_service", "deploying", app=spec.app, slot=slot, release=spec.release_id, port=port)
        ctx.log(f"Installed service for the {slot} slot on port {port}", stream="system")
        return Instance(slot=slot, port=port, release=spec.release_id)

    def prepare_rollback(self, payload: RollbackPayload, manifest: dict[str, Any], state: AppState, ctx: DeployContext) -> Instance:
        if manifest.get("static"):
            output = "/".join(p for p in (manifest.get("root_directory", ""), manifest.get("static_output_directory", "")) if p)
            data = self.call(ctx, "static_check", "deploying", app=payload.app, release=payload.target_release_id, output_dir=output)
            return Instance(slot=state.inactive_slot, port=None, release=payload.target_release_id,
                            extra={"path": data["path"], "static": True})
        slot = state.inactive_slot
        port = state.slots[slot].port
        self.call(ctx, "install_service", "deploying", app=payload.app, slot=slot, release=payload.target_release_id, port=port)
        return Instance(slot=slot, port=port, release=payload.target_release_id)

    def start(self, app: str, instance: Instance, ctx: DeployContext) -> None:
        self.call(ctx, "service", "starting", app=app, slot=instance.slot, action="start")

    def process_running(self, app: str, instance: Instance) -> bool:
        if instance.port is None:  # static: no process
            return True
        try:
            return bool(self.call(None, "service", app=app, slot=instance.slot, action="status").get("running"))
        except StepFailed:
            return False

    def health_check(self, app, health, instance, ctx):
        if instance.port is None:
            # Static releases were verified in configure (index.html present).
            from ..health import HealthResult

            return HealthResult(passed=True, type="static", attempts=1, detail="index.html present")
        return super().health_check(app, health, instance, ctx)

    def switch_traffic(self, app: str, instance: Instance, ctx: DeployContext) -> dict[str, Any]:
        routing: dict[str, Any] = {}
        if instance.port is not None:
            result = self.call(ctx, "switch_upstream", "switching_traffic", app=app, port=instance.port)
            if not result.get("switched"):
                ctx.log(result.get("reason", "routing not switched"), "warning", "system")
            routing["routing"] = "nginx" if result.get("switched") else "deferred"
            self.call(ctx, "service", "switching_traffic", app=app, slot=instance.slot, action="enable")
        self.call(ctx, "set_current", "switching_traffic", app=app, release=instance.release)
        routing["path"] = f"releases/{instance.release}"
        return routing

    def stop_instance(self, app: str, slot: str, ctx: DeployContext | None) -> None:
        self.call(ctx, "service", "switching_traffic", app=app, slot=slot, action="stop")
        self.call(ctx, "service", "switching_traffic", app=app, slot=slot, action="disable")

    def app_action(self, payload: AppActionPayload, action: str) -> dict[str, Any]:
        state = self.states.load(payload.app)
        if not state.active_slot:
            raise StepFailed("the application has no active release on this server")
        manifest = self.call(None, "read_manifest", app=payload.app, release=state.active_release)
        if manifest.get("static"):
            return {"running": True, "state": "static", "note": "static sites have no process"}
        self.call(None, "service", app=payload.app, slot=state.active_slot, action=action)
        status = self.call(None, "service", app=payload.app, slot=state.active_slot, action="status")
        return {"running": status.get("running", False), "state": status.get("state", ""), "slot": state.active_slot}

    def cleanup(self, payload: CleanupPayload) -> dict[str, Any]:
        remove, keep = self.releases_to_remove(payload)
        removed = []
        for release in remove:
            try:
                self.call(None, "remove_release", app=payload.app, release=release, protect=keep)
                removed.append(release)
            except StepFailed:
                continue
        self.call(None, "cleanup_tmp")
        return {"removed_release_ids": removed, "kept_release_ids": keep}
