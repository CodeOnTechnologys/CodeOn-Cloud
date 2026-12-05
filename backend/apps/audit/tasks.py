from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from .models import AuditEvent


@shared_task
def purge_old_audit_events() -> int:
    """Enforce CODEON_AUDIT_RETENTION_DAYS so the table cannot grow unbounded."""
    cutoff = timezone.now() - timedelta(days=settings.CODEON_AUDIT_RETENTION_DAYS)
    deleted, _ = AuditEvent.objects.filter(created_at__lt=cutoff).delete()
    return deleted
