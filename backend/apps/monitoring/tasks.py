from celery import shared_task

from .services import rollup_and_prune


@shared_task
def rollup_and_prune_metrics() -> dict:
    return rollup_and_prune()
