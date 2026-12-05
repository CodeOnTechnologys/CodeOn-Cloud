from django.urls import path

from apps.dashboard.consumers import DashboardConsumer
from apps.deployments.consumers import DeploymentConsumer

websocket_urlpatterns = [
    path("ws/dashboard/", DashboardConsumer.as_asgi()),
    path("ws/deployments/<str:deployment_id>/", DeploymentConsumer.as_asgi()),
]
