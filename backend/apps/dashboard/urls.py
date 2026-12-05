from django.urls import path

from . import views

app_name = "dashboard"

urlpatterns = [
    path("", views.index, name="index"),
    path("dashboard/stats/", views.stats_partial, name="stats"),
    path("dashboard/usage.json", views.usage_history, name="usage_history"),
]
