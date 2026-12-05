import pytest
from django.db import IntegrityError, transaction

from apps.deployments.models import Deployment
from apps.deployments.state_machine import (
    ACTIVE,
    PIPELINE,
    TERMINAL,
    TRANSITIONS,
    DeploymentStatus as S,
    InvalidTransition,
    can_transition,
)


def test_happy_path_is_allowed():
    for current, nxt in zip(PIPELINE, PIPELINE[1:], strict=False):
        assert can_transition(current, nxt)


def test_terminal_states_have_no_exits():
    for state in TERMINAL:
        assert TRANSITIONS[state] == frozenset(), state


def test_cannot_skip_health_check():
    assert not can_transition(S.STARTING, S.SWITCHING_TRAFFIC)
    assert not can_transition(S.BUILDING, S.SUCCESSFUL)
    assert not can_transition(S.STARTING, S.SUCCESSFUL)


def test_rollback_only_after_new_release_started():
    assert can_transition(S.HEALTH_CHECKING, S.ROLLING_BACK)
    assert can_transition(S.SWITCHING_TRAFFIC, S.ROLLING_BACK)
    assert not can_transition(S.BUILDING, S.ROLLING_BACK)
    assert can_transition(S.ROLLING_BACK, S.ROLLED_BACK)


def test_cancellation_only_before_release_starts():
    assert can_transition(S.BUILDING, S.CANCELLED)
    assert not can_transition(S.HEALTH_CHECKING, S.CANCELLED)


def test_every_active_state_can_reach_terminal():
    for state in ACTIVE:
        seen, frontier = set(), {state}
        while frontier:
            nxt = set().union(*(TRANSITIONS[s] for s in frontier)) - seen
            seen |= nxt
            frontier = nxt
        assert seen & TERMINAL, state


def _make(project, number=None, status=S.CREATED):
    return Deployment.objects.create(
        project=project,
        server=project.server,
        number=number or Deployment.next_number(project.pk),
        status=status,
        method=project.deployment_method,
        branch=project.branch,
    )


@pytest.mark.django_db
def test_model_transition_sets_timestamps(project):
    d = _make(project)
    d.transition_to(S.QUEUED)
    d.transition_to(S.VALIDATING)
    assert d.queued_at and d.started_at
    d.transition_to(S.FAILED, error="boom")
    d.refresh_from_db()
    assert d.status == S.FAILED and d.finished_at and d.error_message == "boom"


@pytest.mark.django_db
def test_model_rejects_illegal_transition(project):
    d = _make(project)
    with pytest.raises(InvalidTransition):
        d.transition_to(S.SUCCESSFUL)
    d.refresh_from_db()
    assert d.status == S.CREATED


@pytest.mark.django_db
def test_only_one_active_deployment_per_project(project):
    _make(project)
    with pytest.raises(IntegrityError), transaction.atomic():
        _make(project)


@pytest.mark.django_db
def test_new_deployment_allowed_after_previous_finished(project):
    first = _make(project)
    first.transition_to(S.CANCELLED)
    second = _make(project)
    assert second.number == 2
