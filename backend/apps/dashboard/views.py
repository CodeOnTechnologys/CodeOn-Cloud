from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from . import services


@login_required
@require_GET
def index(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "dashboard/index.html",
        {
            "stats": services.get_stats(),
            "recent_deployments": services.recent_deployments(),
            "recent_events": services.recent_events(),
            "servers": services.server_overview(),
        },
    )


@login_required
@require_GET
def stats_partial(request: HttpRequest) -> HttpResponse:
    """HTMX-polled stat cards so counts stay current without a reload."""
    return render(request, "dashboard/_stats.html", {"stats": services.get_stats()})


@login_required
@require_GET
def usage_history(request: HttpRequest) -> JsonResponse:
    try:
        hours = max(1, min(int(request.GET.get("hours", 24)), 24 * 7))
    except ValueError:
        hours = 24
    return JsonResponse(services.usage_history(hours))
