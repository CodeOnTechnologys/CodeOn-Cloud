from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from .models import AuditEvent


@login_required
@require_GET
def event_list(request: HttpRequest) -> HttpResponse:
    qs = AuditEvent.objects.select_related("actor")
    q = request.GET.get("q", "").strip()[:100]
    severity = request.GET.get("severity", "")
    actor_type = request.GET.get("actor_type", "")
    if q:
        qs = qs.filter(Q(action__icontains=q) | Q(target_repr__icontains=q) | Q(actor_label__icontains=q))
    if severity in AuditEvent.Severity.values:
        qs = qs.filter(severity=severity)
    if actor_type in AuditEvent.ActorType.values:
        qs = qs.filter(actor_type=actor_type)

    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    context = {
        "page": page,
        "q": q,
        "severity": severity,
        "actor_type": actor_type,
        "severities": AuditEvent.Severity.choices,
        "actor_types": AuditEvent.ActorType.choices,
    }
    template = "audit/_event_rows.html" if request.headers.get("HX-Request") else "audit/event_list.html"
    return render(request, template, context)
