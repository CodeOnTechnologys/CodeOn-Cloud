from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from . import services
from .models import DeploymentLog


@shared_task(acks_late=True)
def dispatch_deployment(deployment_id: str) -> str | None:
    """Create the signed agent job for a queued deployment (idempotent)."""
    job = services.dispatch(deployment_id)
    return str(job.pk) if job else None


@shared_task
def fail_orphaned_deployments() -> int:
    return services.fail_orphaned_deployments()


@shared_task
def purge_old_deployment_logs() -> int:
    """Delete log lines of deployments finished more than the retention ago (deployment rows are kept)."""
    cutoff = timezone.now() - timedelta(days=settings.CODEON_DEPLOY_LOG_RETENTION_DAYS)
    deleted, _ = DeploymentLog.objects.filter(deployment__finished_at__lt=cutoff).delete()
    return deleted
