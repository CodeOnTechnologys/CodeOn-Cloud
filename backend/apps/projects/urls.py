from django.urls import path

from . import views

app_name = "projects"

urlpatterns = [
    path("", views.project_list, name="list"),
    path("new/", views.project_create, name="create"),
    path("<uuid:pk>/", views.project_detail, name="detail"),
    path("<uuid:pk>/edit/", views.project_edit, name="edit"),
    path("<uuid:pk>/delete/", views.project_delete, name="delete"),
    path("<uuid:pk>/deploy/", views.project_deploy, name="deploy"),
    path("<uuid:pk>/rollback/", views.project_rollback, name="rollback"),
    path("<uuid:pk>/actions/<str:action>/", views.project_action, name="action"),
    path("<uuid:pk>/env/", views.env_set, name="env_set"),
    path("<uuid:pk>/env/<int:var_id>/delete/", views.env_delete, name="env_delete"),
    path("<uuid:pk>/deployments/<uuid:deployment_id>/", views.deployment_detail, name="deployment"),
    path("<uuid:pk>/deployments/<uuid:deployment_id>/redeploy/", views.deployment_redeploy, name="redeploy"),
    path("<uuid:pk>/deployments/<uuid:deployment_id>/cancel/", views.deployment_cancel, name="cancel"),
    path("<uuid:pk>/deployments/<uuid:deployment_id>/logs/", views.deployment_logs, name="logs"),
    path("<uuid:pk>/deployments/<uuid:deployment_id>/logs/download/", views.deployment_logs_download, name="logs_download"),
]
