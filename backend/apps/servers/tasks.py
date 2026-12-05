from celery import shared_task

from . import services


@shared_task
def mark_silent_servers_offline() -> list[str]:
    """Beat task (every 30s). Idempotent: see services.mark_silent_servers_offline."""
    return services.mark_silent_servers_offline()
