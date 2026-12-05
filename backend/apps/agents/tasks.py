from celery import shared_task

from .services.jobs import reap_stale_jobs as _reap
from .services.logs import purge_old_logs


@shared_task
def reap_stale_jobs() -> dict:
    return _reap()


@shared_task
def purge_old_agent_logs() -> int:
    return purge_old_logs()
