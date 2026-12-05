"""Celery application. Start a worker with:

    Linux:   celery -A config worker -l info
    Windows: celery -A config worker -l info --pool=solo
"""

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

app = Celery("codeon")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
