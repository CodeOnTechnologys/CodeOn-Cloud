"""Create in-app notifications for administrators, with de-duplication."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db import transaction

from .models import Notification


def notify_admins(
    *, event_type: str, title: str, message: str = "", link: str = "", level: str = Notification.Level.INFO,
    dedupe_key: str = "",
) -> int:
    """Notify every active staff user. If an *unread* notification with the
    same ``dedupe_key`` already exists for a user, nothing new is created —
    a flapping server produces one notification, not one per check."""
    created = 0
    User = get_user_model()
    with transaction.atomic():
        for user in User.objects.filter(is_active=True, is_staff=True):
            if dedupe_key and Notification.objects.filter(recipient=user, dedupe_key=dedupe_key, read_at__isnull=True).exists():
                continue
            Notification.objects.create(
                recipient=user, event_type=event_type, title=title[:140], message=message[:500],
                link=link[:300], level=level, dedupe_key=dedupe_key[:120],
            )
            created += 1
    return created
