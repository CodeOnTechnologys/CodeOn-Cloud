"""Server-side push to connected dashboards via the Channels layer."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.template.loader import render_to_string

if TYPE_CHECKING:
    from apps.audit.models import AuditEvent

logger = logging.getLogger(__name__)

DASHBOARD_GROUP = "dashboard"


def broadcast_event(event: AuditEvent) -> None:
    """Send a rendered event row to every authenticated dashboard socket.

    Failures are logged, never raised: live updates are best-effort and
    must not break the request that produced the event.
    """
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        html = render_to_string("dashboard/_event_item.html", {"event": event})
        async_to_sync(layer.group_send)(DASHBOARD_GROUP, {"type": "dashboard.event", "html": html})
    except Exception:  # noqa: BLE001
        logger.warning("dashboard broadcast failed", exc_info=True)


def send_to_group(group: str, message: dict) -> None:
    """Best-effort JSON push to a Channels group (``message`` must be JSON-safe)."""
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        async_to_sync(layer.group_send)(group, {"type": "push", "payload": message})
    except Exception:  # noqa: BLE001
        logger.warning("group broadcast failed group=%s", group, exc_info=True)
