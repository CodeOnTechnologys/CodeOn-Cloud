"""Presentation helpers shared by all templates."""

from __future__ import annotations

from django import template
from django.urls import NoReverseMatch, reverse

register = template.Library()

_STATUS_TONES = {
    # servers
    "online": "success",
    "offline": "danger",
    "pending_enrollment": "neutral",
    "maintenance": "warning",
    "error": "danger",
    # deployments
    "successful": "success",
    "failed": "danger",
    "cancelled": "neutral",
    "rolled_back": "warning",
    "rolling_back": "warning",
    "created": "neutral",
    # health
    "healthy": "success",
    "degraded": "warning",
    "unhealthy": "danger",
    "stopped": "neutral",
    "unknown": "neutral",
    # audit
    "info": "neutral",
    "warning": "warning",
    "critical": "danger",
}


@register.filter
def status_tone(status: str) -> str:
    """Map any CodeOn status value to a badge class suffix."""
    return _STATUS_TONES.get(str(status), "info")  # in-progress deployment states → info


@register.filter
def pct(value) -> str:
    if value is None:
        return "—"
    return f"{float(value):.0f}%"


@register.filter
def clamp_pct(value) -> int:
    try:
        return max(0, min(100, round(float(value))))
    except (TypeError, ValueError):
        return 0


@register.simple_tag(takes_context=True)
def nav_active(context, url_name: str) -> str:
    """Return the active nav class when the current URL is under ``url_name``."""
    request = context.get("request")
    if request is None:
        return ""
    try:
        target = reverse(url_name)
    except NoReverseMatch:
        return ""
    path = request.path
    if target == "/":
        return "nav-link-active" if path == "/" else ""
    return "nav-link-active" if path.startswith(target) else ""
