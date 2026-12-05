"""Deployment adapter interface and the shared, health-gated pipeline.

Every adapter implements the same lifecycle; ``DeploymentAdapter.deploy``
runs it in a fixed order and owns the safety rules:

* Nothing that serves traffic is touched before ``start`` (the new instance
  runs in the *inactive* blue/green slot).
* ``switch_traffic`` only runs after ``health_check`` passed.
* Any failure after ``start`` triggers ``recover``: stop the new instance,
  restore the previous routing if it was switched. The previous release
  keeps serving throughout.
* Cancellation is honoured only up to and including ``configure`` (before
  anything starts), at which point it is always safe.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from ...privileged.ipc import HelperError
from ..context import Cancelled, DeadlineExceeded, DeployContext, StepFailed
from ..health import HealthResult, run_health_check
from ..models import AppActionPayload, CleanupPayload, DeployPayload, HealthSpec, RollbackPayload
from ..state import AppState, AppStateStore

logger = logging.getLogger("codeon_agent.deploy")


@dataclass
class Instance:
    """The new (not yet serving) instance of a release."""

    slot: str
    port: int | None
    release: str
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class DeployOutcome:
    succeeded: bool
    result: dict[str, Any]
    error: str = ""


class DeploymentAdapter(ABC):
    method: str = ""

    def __init__(self, helper, state_store: AppStateStore, *, health_sleep=None) -> None:
        self.helper = helper
        self.states = state_store
        self.health_sleep = health_sleep  # injectable for tests

    # ---------------------------------------------------------- helper call
    def call(self, ctx: DeployContext | None, op: str, stage: str = "", **args) -> dict[str, Any]:
        try:
            return self.helper.call(op, args, on_line=(ctx.build_line if ctx else None))
        except HelperError as exc:
            raise StepFailed(exc.message, stage) from exc

    # ------------------------------------------------------------ lifecycle
    @abstractmethod
    def validate(self, spec: DeployPayload, ctx: DeployContext) -> None: ...

    @abstractmethod
    def prepare(self, spec: DeployPayload, ctx: DeployContext) -> None: ...

    def clone_repository(self, spec: DeployPayload, ctx: DeployContext) -> str:
        data = self.call(
            ctx, "git_checkout", "cloning", app=spec.app, release=spec.release_id, url=spec.source.repository_url,
            ref=spec.source.ref, commit=spec.source.commit, token=spec.secrets.git_token,
        )
        sha = data["commit_sha"]
        ctx.log(f"Checked out {sha}")
        return sha

    @abstractmethod
    def build(self, spec: DeployPayload, ctx: DeployContext) -> None: ...

    @abstractmethod
    def configure(self, spec: DeployPayload, ctx: DeployContext, state: AppState) -> Instance: ...

    @abstractmethod
    def start(self, app: str, instance: Instance, ctx: DeployContext) -> None: ...

    @abstractmethod
    def process_running(self, app: str, instance: Instance) -> bool: ...

    def health_check(self, app: str, health: HealthSpec, instance: Instance, ctx: DeployContext) -> HealthResult:
        kwargs = {"sleep": self.health_sleep} if self.health_sleep else {}
        return run_health_check(
            health, port=instance.port, process_running=lambda: self.process_running(app, instance),
            log=lambda m: ctx.log(m, stream="system"), should_abort=lambda: ctx.revoked, **kwargs,
        )

    @abstractmethod
    def switch_traffic(self, app: str, instance: Instance, ctx: DeployContext) -> dict[str, Any]: ...

    @abstractmethod
    def stop_instance(self, app: str, slot: str, ctx: DeployContext | None) -> None: ...

    def restore_traffic(self, app: str, previous_port: int, ctx: DeployContext) -> None:
        """Default: re-point the upstream at the previous port."""
        self.call(ctx, "switch_upstream", "switching_traffic", app=app, port=previous_port)

    @abstractmethod
    def app_action(self, payload: AppActionPayload, action: str) -> dict[str, Any]: ...

    @abstractmethod
    def cleanup(self, payload: CleanupPayload) -> dict[str, Any]: ...

    # -------------------------------------------------------------- pipeline
    def deploy(self, spec: DeployPayload, ctx: DeployContext) -> DeployOutcome:
        state = self.states.ensure_slot_ports(self.states.load(spec.app))
        previous_slot, previous_release = state.active_slot, state.active_release
        commit = ""
        instance: Instance | None = None
        switched = False
        stage = "validating"
        try:
            ctx.stage("validating", "Validating configuration and server runtime")
            self.validate(spec, ctx)
            self.prepare(spec, ctx)
            ctx.check_cancel()

            stage = "cloning"
            ctx.stage("cloning", f"Fetching {spec.source.commit or spec.source.ref}")
            commit = self.clone_repository(spec, ctx)
            ctx.check_cancel()

            stage = "building"
            ctx.stage("building", "Building release")
            self.build(spec, ctx)
            ctx.check_cancel()

            stage = "deploying"
            ctx.stage("deploying", "Configuring the new instance")
            instance = self.configure(spec, ctx, state)
            ctx.check_cancel()  # last point at which cancellation is honoured
        except Cancelled as exc:
            ctx.log(f"Cancelled ({exc}); nothing was started. The current release is untouched.", "warning", "system")
            return DeployOutcome(False, {"cancelled": True, "failed_stage": stage, "commit_sha": commit}, str(exc))
        except (StepFailed, DeadlineExceeded, HelperError) as exc:
            return self._failed(ctx, stage, exc, commit, rolled_back=False)

        started = False
        try:
            if not spec.run.static:
                stage = "starting"
                ctx.stage("starting", f"Starting release in the {instance.slot} slot")
                self.start(spec.app, instance, ctx)
                started = True
            stage = "health_checking"
            ctx.stage("health_checking", "Verifying the new release")
            health = self.health_check(spec.app, spec.health, instance, ctx)
            if not health.passed:
                raise StepFailed(f"Health check failed: {health.detail}", stage)
            stage = "switching_traffic"
            ctx.stage("switching_traffic", "Switching traffic to the new release")
            routing = self.switch_traffic(spec.app, instance, ctx)
            switched = True
            self.states.activate(state, instance.slot, spec.release_id, self.method)
            if previous_slot and previous_slot != instance.slot and not spec.run.static:
                try:
                    self.stop_instance(spec.app, previous_slot, ctx)
                    ctx.log(f"Stopped previous release {previous_release} ({previous_slot} slot)", stream="system")
                except StepFailed as exc:
                    ctx.log(f"Could not stop the previous instance: {exc}", "warning", "system")
        except (StepFailed, DeadlineExceeded, HelperError) as exc:
            self._recover(spec.app, ctx, instance, started, switched, state, previous_slot)
            return self._failed(ctx, stage, exc, commit, rolled_back=started or switched)

        ctx.log(f"Release {spec.release_id} is live.", stream="system")
        return DeployOutcome(True, {
            "release_id": spec.release_id, "previous_release_id": previous_release, "commit_sha": commit,
            "health": health.as_dict(), "slot": instance.slot, "port": instance.port, **routing, **instance.extra,
        })

    def _recover(self, app, ctx, instance, started, switched, state, previous_slot) -> None:
        ctx.log("Recovering: keeping the previous release in service", "warning", "system")
        if switched and previous_slot and state.slots.get(previous_slot):
            try:
                self.restore_traffic(app, state.slots[previous_slot].port, ctx)
                ctx.log("Previous routing restored", "warning", "system")
            except StepFailed as exc:
                ctx.log(f"Could not restore routing: {exc}", "error", "system")
        if started and instance is not None:
            try:
                self.stop_instance(app, instance.slot, ctx)
                ctx.log(f"Stopped the failed instance ({instance.slot} slot)", "warning", "system")
            except StepFailed as exc:
                ctx.log(f"Could not stop the failed instance: {exc}", "error", "system")

    def _failed(self, ctx, stage, exc, commit, *, rolled_back: bool) -> DeployOutcome:
        message = str(exc) or type(exc).__name__
        ctx.log(f"Deployment failed during {stage}: {message}", "error", "system")
        return DeployOutcome(False, {"failed_stage": stage, "rolled_back": rolled_back, "commit_sha": commit}, message)

    # -------------------------------------------------------------- rollback
    def rollback(self, payload: RollbackPayload, ctx: DeployContext) -> DeployOutcome:
        """Re-activate an earlier release through the same health-gated path."""
        state = self.states.ensure_slot_ports(self.states.load(payload.app))
        previous_slot = state.active_slot
        stage = "validating"
        instance = None
        started = switched = False
        try:
            ctx.stage("validating", f"Checking release {payload.target_release_id} on the server")
            manifest = self.call(ctx, "read_manifest", stage, app=payload.app, release=payload.target_release_id)
            if manifest.get("method") != self.method:
                raise StepFailed("release was built with a different deployment method", stage)
            if payload.target_release_id == state.active_release:
                raise StepFailed("that release is already active", stage)
            stage = "deploying"
            ctx.stage("deploying", "Preparing the previous release")
            instance = self.prepare_rollback(payload, manifest, state, ctx)
            if not manifest.get("static"):
                stage = "starting"
                ctx.stage("starting", f"Starting release {payload.target_release_id} in the {instance.slot} slot")
                self.start(payload.app, instance, ctx)
                started = True
            stage = "health_checking"
            ctx.stage("health_checking", "Verifying the restored release")
            health = self.health_check(payload.app, payload.health, instance, ctx)
            if not health.passed:
                raise StepFailed(f"Health check failed: {health.detail}", stage)
            stage = "switching_traffic"
            ctx.stage("switching_traffic", "Switching traffic back")
            routing = self.switch_traffic(payload.app, instance, ctx)
            switched = True
            self.states.activate(state, instance.slot, payload.target_release_id, self.method)
            if previous_slot and previous_slot != instance.slot and not manifest.get("static"):
                try:
                    self.stop_instance(payload.app, previous_slot, ctx)
                except StepFailed as exc:
                    ctx.log(f"Could not stop the replaced instance: {exc}", "warning", "system")
        except (StepFailed, DeadlineExceeded, HelperError) as exc:
            if instance is not None:
                self._recover(payload.app, ctx, instance, started, switched, state, previous_slot)
            return self._failed(ctx, stage, exc, "", rolled_back=False)
        ctx.log(f"Release {payload.target_release_id} restored.", stream="system")
        return DeployOutcome(True, {"release_id": payload.target_release_id, "health": health.as_dict(),
                                    "slot": instance.slot, "port": instance.port, **routing})

    @abstractmethod
    def prepare_rollback(self, payload: RollbackPayload, manifest: dict[str, Any], state: AppState, ctx: DeployContext) -> Instance: ...

    # ---------------------------------------------------------- cleanup util
    def releases_to_remove(self, payload: CleanupPayload) -> tuple[list[str], list[str]]:
        """(remove, keep). Keeps: protected, current, slot-referenced and the newest ``keep``."""
        disk = self.call(None, "app_state", app=payload.app)
        releases = sorted(disk.get("releases", []))
        state = self.states.load(payload.app)
        keep = set(payload.protect_release_ids) | set(releases[-payload.keep:])
        keep |= {r for r in (disk.get("current"), state.active_release, *disk.get("slot_releases", {}).values()) if r}
        keep |= {s.release for s in state.slots.values() if s.release}
        return [r for r in releases if r not in keep], sorted(keep)
