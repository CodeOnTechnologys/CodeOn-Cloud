from django.urls import path

from . import views

app_name = "servers"

urlpatterns = [
    path("", views.server_list, name="list"),
    path("new/", views.server_create, name="create"),
    path("<uuid:pk>/", views.server_detail, name="detail"),
    path("<uuid:pk>/edit/", views.server_edit, name="edit"),
    path("<uuid:pk>/delete/", views.server_delete, name="delete"),
    path("<uuid:pk>/enrollment/", views.server_enrollment, name="enrollment"),
    path("<uuid:pk>/revoke/", views.server_revoke, name="revoke"),
    path("<uuid:pk>/maintenance/", views.server_maintenance, name="maintenance"),
    path("<uuid:pk>/metrics/", views.server_metrics, name="metrics"),
    path("<uuid:pk>/metrics.json", views.server_metrics_json, name="metrics_json"),
    path("<uuid:pk>/jobs/", views.server_jobs, name="jobs"),
    path("<uuid:pk>/jobs/<uuid:job_id>/cancel/", views.server_job_cancel, name="job_cancel"),
    path("<uuid:pk>/logs/", views.server_logs, name="logs"),
]
