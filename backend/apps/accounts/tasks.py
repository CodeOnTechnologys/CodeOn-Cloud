from celery import shared_task

from .services.sessions import purge_stale


@shared_task
def purge_stale_sessions() -> int:
    return purge_stale()
