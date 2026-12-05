"""Single entry point for writing audit events."""

from __future__ import annotations

import logging
from typing import Any

from django.db import models, transaction
from django.http import HttpRequest

from apps.core.net import client_ip, user_agent
from apps.core.redaction import redact

from .models import AuditEvent

logger = logging.getLogger("codeon.audit")


def _default_severity(action: str) -> str:
    if action.endswith("blocked"):
        return AuditEvent.Severity.CRITICAL
    if action.endswith(("failed", "revoked", "deleted", "removed")):
        return AuditEvent.Severity.WARNING
    return AuditEvent.Severity.INFO


def _clean_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Redact string values; audit metadata must never hold secrets."""
    cleaned: dict[str, Any] = {}
    for key, value in (metadata or {}).items():
        cleaned[str(key)[:64]] = redact(value)[:500] if isinstance(value, str) else value
    return cleaned


def record_event(
    action: str,
    *,
    request: HttpRequest | None = None,
    actor: Any = None,
    actor_type: str | None = None,
    actor_label: str = "",
    target: models.Model | None = None,
    severity: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    user = getattr(request, "user", None) if request is not None else None
    if actor is None and user is not None and user.is_authenticated:
        actor = user
    if actor_type is None:
        actor_type = AuditEvent.ActorType.USER if actor is not None else AuditEvent.ActorType.ANONYMOUS

    event = AuditEvent.objects.create(
        action=action,
        severity=severity or _default_severity(action),
        actor_type=actor_type,
        actor=actor,
        actor_label=(actor_label or (actor.get_username() if actor is not None else ""))[:150],
        target_type=target._meta.label_lower if target is not None else "",
        target_id=str(target.pk) if target is not None else "",
        target_repr=str(target)[:200] if target is not None else "",
        ip_address=client_ip(request) if request is not None else None,
        user_agent=user_agent(request) if request is not None else "",
        metadata=_clean_metadata(metadata),
    )
    logger.info("audit action=%s actor=%s target=%s", action, event.actor_label or actor_type, event.target_repr)

    # Push to live dashboards once the surrounding transaction commits.
    from apps.dashboard.realtime import broadcast_event

    transaction.on_commit(lambda: broadcast_event(event))
    return event
