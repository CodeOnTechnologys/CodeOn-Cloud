from django.conf import settings
from django.urls import include, path

from apps.core.views import healthz

urlpatterns = [
    path("healthz", healthz, name="healthz"),
    path("accounts/", include("apps.accounts.urls")),
    path("audit/", include("apps.audit.urls")),
    path("servers/", include("apps.servers.urls")),
    path("projects/", include("apps.projects.urls")),
    path("api/v1/agents/", include("apps.agents.urls")),
    path("", include("apps.dashboard.urls")),
]

if getattr(settings, "CODEON_ENABLE_DJANGO_ADMIN", False):
    from django.contrib import admin

    urlpatterns.insert(0, path("django-admin/", admin.site.urls))
