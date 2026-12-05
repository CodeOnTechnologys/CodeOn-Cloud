"""VPS management views (thin; logic lives in services)."""

from __future__ import annotations

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.agents.models import Agent, AgentEnrollment, AgentLogEntry
from apps.agents.services import identity
from apps.agents.services.jobs import JobError, cancel_job, create_job
from apps.audit.services import record_event
from apps.core.auth import admin_required
from apps.deployments.models import Deployment, DeploymentJob
from apps.deployments.state_machine import ACTIVE
from apps.monitoring.services import latest_metrics_by_server, server_history

from .forms import ConfirmNameForm, EnrollmentForm, JobForm, ServerForm
from .models import Server, ServerTag

STATUS_FILTERS = ["online", "offline", "pending_enrollment", "maintenance", "error"]


def _filtered_servers(request: HttpRequest):
    qs = Server.objects.prefetch_related("tags", "agents").order_by("-is_control_plane", "name")
    q = request.GET.get("q", "").strip()[:100]
    if q:
        qs = qs.filter(
            Q(name__icontains=q) | Q(hostname__icontains=q) | Q(location__icontains=q)
            | Q(reported_hostname__icontains=q) | Q(ip_address__icontains=q)
        )
    tag = request.GET.get("tag", "")
    if tag:
        qs = qs.filter(tags__name=tag)
    status = request.GET.get("status", "")
    servers = list(qs.distinct())
    if status in STATUS_FILTERS:  # effective status is computed, so filter in Python (small lists)
        servers = [s for s in servers if s.effective_status == status]
    latest = latest_metrics_by_server([s.pk for s in servers])
    for s in servers:
        s.latest_metric = latest.get(s.pk) if s.effective_status == Server.Status.ONLINE else None
        s.active_agent = next((a for a in s.agents.all() if a.status == Agent.Status.ACTIVE), None)
    return servers, {"q": q, "status": status, "tag": tag}


@admin_required
@require_GET
def server_list(request: HttpRequest) -> HttpResponse:
    servers, filters = _filtered_servers(request)
    context = {"servers": servers, **filters, "statuses": Server.Status.choices, "tags": ServerTag.objects.all()}
    if request.headers.get("HX-Request"):
        return render(request, "servers/_rows.html", context)
    return render(request, "servers/list.html", context)


@admin_required
@require_http_methods(["GET", "POST"])
def server_create(request: HttpRequest) -> HttpResponse:
    form = ServerForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        server = form.save()
        record_event("server.created", request=request, target=server)
        messages.success(request, f"Server “{server.name}” created. Generate an enrollment token to connect its agent.")
        return redirect("servers:enrollment", pk=server.pk)
    return render(request, "servers/form.html", {"form": form, "creating": True}, status=400 if form.errors else 200)


def _server(pk) -> Server:
    return get_object_or_404(Server.objects.prefetch_related("tags"), pk=pk)


def _detail_context(server: Server, tab: str) -> dict:
    return {
        "server": server,
        "tab": tab,
        "agent": server.agents.filter(status=Agent.Status.ACTIVE).first(),
    }


@admin_required
@require_GET
def server_detail(request: HttpRequest, pk) -> HttpResponse:
    server = _server(pk)
    ctx = _detail_context(server, "overview")
    latest = latest_metrics_by_server([server.pk]).get(server.pk)
    ctx.update(
        latest_metric=latest,
        revoked_agents=server.agents.exclude(status=Agent.Status.ACTIVE)[:5],
        recent_jobs=server.jobs.order_by("-created_at")[:5],
        active_deployments=Deployment.objects.filter(server=server, status__in=[s.value for s in ACTIVE]).count(),
        project_count=server.projects.count(),
    )
    return render(request, "servers/detail.html", ctx)


@admin_required
@require_http_methods(["GET", "POST"])
def server_edit(request: HttpRequest, pk) -> HttpResponse:
    server = _server(pk)
    form = ServerForm(request.POST or None, instance=server)
    if request.method == "POST" and form.is_valid():
        changed = list(form.changed_data)
        form.save()
        record_event("server.updated", request=request, target=server, metadata={"fields": ", ".join(changed)})
        messages.success(request, "Server updated.")
        return redirect("servers:detail", pk=server.pk)
    return render(
        request, "servers/form.html", {"form": form, "server": server, "creating": False}, status=400 if form.errors else 200
    )


@admin_required
@require_http_methods(["GET", "POST"])
def server_delete(request: HttpRequest, pk) -> HttpResponse:
    server = _server(pk)
    active = Deployment.objects.filter(server=server, status__in=[s.value for s in ACTIVE]).count()
    projects = list(server.projects.values_list("name", flat=True)[:20])
    has_history = Deployment.objects.filter(server=server).exists()
    blocked_reason = ""
    if active:
        blocked_reason = f"{active} deployment(s) are in progress on this server. Wait for them to finish or cancel them."
    elif projects:
        blocked_reason = "Projects still target this server. Move or delete them first: " + ", ".join(projects)
    elif has_history:
        blocked_reason = "This server has deployment history. Delete the related projects first."
    form = ConfirmNameForm(request.POST or None, expected=server.name)
    if request.method == "POST" and not blocked_reason and form.is_valid():
        name = server.name
        with transaction.atomic():
            identity.revoke_agent(server, user=request.user, reason="Server deleted", request=request)
            record_event("server.deleted", request=request, target=server, metadata={"name": name})
            server.delete()
        messages.success(request, f"Server “{name}” was removed and its agent revoked.")
        return redirect("servers:list")
    return render(
        request,
        "servers/delete.html",
        {"server": server, "form": form, "blocked_reason": blocked_reason},
        status=409 if (request.method == "POST" and blocked_reason) else (400 if form.errors else 200),
    )


def _control_plane_url(request: HttpRequest) -> str:
    return (settings.CODEON_PUBLIC_URL or request.build_absolute_uri("/")).rstrip("/")


@admin_required
@require_http_methods(["GET", "POST"])
def server_enrollment(request: HttpRequest, pk) -> HttpResponse:
    server = _server(pk)
    form = EnrollmentForm(request.POST or None)
    issued = None
    if request.method == "POST" and form.is_valid():
        issued = identity.create_enrollment(
            server, user=request.user, ttl_seconds=form.cleaned_data["ttl_minutes"] * 60, request=request
        )
        # Rendered directly (no redirect) so the token never lands in a URL,
        # session or log. The page is served with Cache-Control: no-store.
    ctx = _detail_context(server, "enrollment")
    ctx.update(
        form=form,
        issued=issued,
        control_plane_url=_control_plane_url(request),
        enrollments=AgentEnrollment.objects.filter(server=server).select_related("created_by", "agent")[:10],
    )
    return render(request, "servers/enrollment.html", ctx)


@admin_required
@require_POST
def server_revoke(request: HttpRequest, pk) -> HttpResponse:
    server = _server(pk)
    form = ConfirmNameForm(request.POST, expected=server.name)
    if not form.is_valid():
        messages.error(request, "Revocation not confirmed: type the server name exactly.")
        return redirect("servers:detail", pk=server.pk)
    count = identity.revoke_agent(server, user=request.user, reason=form.cleaned_data.get("reason", ""), request=request)
    if count:
        messages.success(request, "Agent revoked. Its credentials are no longer accepted; re-enroll to reconnect.")
    else:
        messages.warning(request, "This server had no active agent.")
    return redirect("servers:detail", pk=server.pk)


@admin_required
@require_POST
def server_maintenance(request: HttpRequest, pk) -> HttpResponse:
    server = _server(pk)
    enable = request.POST.get("enable") == "1"
    Server.objects.filter(pk=server.pk).update(maintenance_mode=enable)
    record_event("server.maintenance_enabled" if enable else "server.maintenance_disabled", request=request, target=server)
    messages.success(request, "Maintenance mode enabled." if enable else "Maintenance mode disabled.")
    return redirect("servers:detail", pk=server.pk)


@admin_required
@require_GET
def server_metrics(request: HttpRequest, pk) -> HttpResponse:
    server = _server(pk)
    try:
        hours = int(request.GET.get("hours", 6))
    except ValueError:
        hours = 6
    hours = hours if hours in (1, 6, 24, 168, 720) else 6
    ctx = _detail_context(server, "metrics")
    ctx.update(hours=hours, ranges=[(1, "1h"), (6, "6h"), (24, "24h"), (168, "7d"), (720, "30d")],
               latest_metric=latest_metrics_by_server([server.pk]).get(server.pk))
    return render(request, "servers/metrics.html", ctx)


@admin_required
@require_GET
def server_metrics_json(request: HttpRequest, pk) -> JsonResponse:
    server = _server(pk)
    try:
        hours = max(1, min(int(request.GET.get("hours", 6)), 24 * 90))
    except ValueError:
        hours = 6
    return JsonResponse(server_history(server, hours))


@admin_required
@require_http_methods(["GET", "POST"])
def server_jobs(request: HttpRequest, pk) -> HttpResponse:
    server = _server(pk)
    form = JobForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            create_job(server, form.cleaned_data["job_type"], form.payload(), user=request.user, request=request)
            messages.success(request, "Job queued. The agent picks it up on its next poll.")
            return redirect("servers:jobs", pk=server.pk)
        except JobError as exc:
            messages.error(request, exc.message)
    jobs = Paginator(server.jobs.select_related("created_by").order_by("-created_at"), 25).get_page(request.GET.get("page"))
    ctx = _detail_context(server, "jobs")
    ctx.update(form=form, jobs=jobs)
    if request.headers.get("HX-Request") and request.method == "GET":
        return render(request, "servers/_job_rows.html", ctx)
    return render(request, "servers/jobs.html", ctx)


@admin_required
@require_POST
def server_job_cancel(request: HttpRequest, pk, job_id) -> HttpResponse:
    job = get_object_or_404(DeploymentJob, pk=job_id, server_id=pk)
    if cancel_job(job, user=request.user, request=request):
        messages.success(request, "Job cancelled.")
    else:
        messages.error(request, "Only pending jobs can be cancelled.")
    return redirect("servers:jobs", pk=pk)


@admin_required
@require_GET
def server_logs(request: HttpRequest, pk) -> HttpResponse:
    server = _server(pk)
    qs = AgentLogEntry.objects.filter(server=server)
    level = request.GET.get("level", "")
    q = request.GET.get("q", "").strip()[:100]
    if level in AgentLogEntry.Level.values:
        qs = qs.filter(level=level)
    if q:
        qs = qs.filter(message__icontains=q)
    page = Paginator(qs, 100).get_page(request.GET.get("page"))
    ctx = _detail_context(server, "logs")
    ctx.update(page=page, level=level, q=q, levels=AgentLogEntry.Level.choices)
    if request.headers.get("HX-Request"):
        return render(request, "servers/_log_rows.html", ctx)
    return render(request, "servers/logs.html", ctx)
