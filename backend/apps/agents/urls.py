from django.urls import path

from . import api

app_name = "agent_api"

urlpatterns = [
    path("enroll/", api.enroll, name="enroll"),
    path("heartbeat/", api.heartbeat, name="heartbeat"),
    path("metrics/", api.metrics, name="metrics"),
    path("status/", api.status, name="status"),
    path("jobs/poll/", api.jobs_poll, name="jobs_poll"),
    path("jobs/<uuid:job_id>/result/", api.job_result, name="job_result"),
    path("jobs/<uuid:job_id>/progress/", api.job_progress, name="job_progress"),
    path("logs/", api.agent_logs, name="logs"),
    path("rotate-key/", api.rotate_key, name="rotate_key"),
]
