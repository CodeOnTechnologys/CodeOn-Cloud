"""Deployment lifecycle state machine.

Kept free of Django imports so both the Control Plane and tests can reason
about it directly. The Deployment model enforces these transitions with a
row lock (see ``Deployment.transition_to``).
"""

from __future__ import annotations

from enum import StrEnum


class DeploymentStatus(StrEnum):
    CREATED = "created"
    QUEUED = "queued"
    VALIDATING = "validating"
    CLONING = "cloning"
    BUILDING = "building"
    DEPLOYING = "deploying"
    STARTING = "starting"
    HEALTH_CHECKING = "health_checking"
    SWITCHING_TRAFFIC = "switching_traffic"
    SUCCESSFUL = "successful"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"

    @property
    def label(self) -> str:
        return self.value.replace("_", " ").title()


S = DeploymentStatus

# The forward pipeline. Each in-progress stage may also fail or be cancelled.
PIPELINE: tuple[DeploymentStatus, ...] = (
    S.CREATED,
    S.QUEUED,
    S.VALIDATING,
    S.CLONING,
    S.BUILDING,
    S.DEPLOYING,
    S.STARTING,
    S.HEALTH_CHECKING,
    S.SWITCHING_TRAFFIC,
    S.SUCCESSFUL,
)

TERMINAL: frozenset[DeploymentStatus] = frozenset({S.SUCCESSFUL, S.FAILED, S.CANCELLED, S.ROLLED_BACK})

# States in which a deployment holds the per-project deployment lock.
ACTIVE: frozenset[DeploymentStatus] = frozenset(set(DeploymentStatus) - TERMINAL)

# Before the new release is started nothing on the server has changed, so a
# failure there needs no rollback. From STARTING onward a failed health check
# or traffic switch triggers an automatic rollback.
_ROLLBACK_ELIGIBLE = {S.STARTING, S.HEALTH_CHECKING, S.SWITCHING_TRAFFIC}
_CANCELLABLE = {S.CREATED, S.QUEUED, S.VALIDATING, S.CLONING, S.BUILDING}


def _build_transitions() -> dict[DeploymentStatus, frozenset[DeploymentStatus]]:
    t: dict[DeploymentStatus, set[DeploymentStatus]] = {s: set() for s in DeploymentStatus}
    for current, nxt in zip(PIPELINE, PIPELINE[1:], strict=False):
        t[current].add(nxt)
    for state in ACTIVE - {S.ROLLING_BACK}:
        t[state].add(S.FAILED)
    for state in _CANCELLABLE:
        t[state].add(S.CANCELLED)
    for state in _ROLLBACK_ELIGIBLE:
        t[state].add(S.ROLLING_BACK)
    # Manual rollback is modelled as a *new* deployment (trigger=ROLLBACK)
    # that re-activates an earlier release, so history is never rewritten.
    t[S.ROLLING_BACK] |= {S.ROLLED_BACK, S.FAILED}
    return {k: frozenset(v) for k, v in t.items()}


TRANSITIONS = _build_transitions()


class InvalidTransition(Exception):
    def __init__(self, current: str, target: str) -> None:
        super().__init__(f"Illegal deployment transition {current} -> {target}")
        self.current, self.target = current, target


def can_transition(current: str, target: str) -> bool:
    return DeploymentStatus(target) in TRANSITIONS[DeploymentStatus(current)]


def assert_transition(current: str, target: str) -> None:
    if not can_transition(current, target):
        raise InvalidTransition(current, target)
