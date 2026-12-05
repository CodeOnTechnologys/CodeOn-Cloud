"""Project and deployment views. Thin: all work is in apps.deployments.services."""

from __future__ import annotations

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.audit.services import record_event
from apps.core.auth import admin_required
from apps.core.redaction import redact
from apps.deployments import services as deploy
from apps.deployments.models import Deployment, DeploymentJob, DeploymentLog, Release
from apps.deployments.state_machine import ACTIVE
from apps.environment.services import set_project_variable
from apps.monitoring.models import ApplicationHealth

from .forms import ConfirmProjectNameForm, EnvVarForm, ProjectForm
from .models import Project

ACTIVE_VALUES = [s.value for s in ACTIVE]


def _project(pk) -> Project:
    return get_object_or_404(Project.objects.select_related("server", "git_credential"), pk=pk)


@admin_required
@require_GET
def project_list(request: HttpRequest) -> HttpResponse:
    qs = Project.objects.select_related("server", "current_deployment", "health").order_by("name")
    q = request.GET.get("q", "").strip()[:100]
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(slug__icontains=q) | Q(repository_url__icontains=q))
    method = request.GET.get("method", "")
    if method:
        qs = qs.filter(deployment_method=method)
    projects = list(qs)
    active = dict(
        Deployment.objects.filter(project__in=projects, status__in=ACTIVE_VALUES).values_list("project_id", "status")
    )
    for p in projects:
        p.active_status = active.get(p.pk)
    template = "projects/_rows.html" if request.headers.get("HX-Request") else "projects/list.html"
    return render(request, template, {"projects": projects, "q": q, "method": method})


@admin_required
@require_http_methods(["GET", "POST"])
def project_create(request: HttpRequest) -> HttpResponse:
    form = ProjectForm(request.POST or None, initial={"server": request.GET.get("server")})
    if request.method == "POST" and form.is_valid():
        project = form.save()
        record_event("project.created", request=request, target=project)
        messages.success(request, f"Project “{project.name}” created. Add environment variables, then deploy.")
        return redirect("projects:detail", pk=project.pk)
    return render(request, "projects/form.html", {"form": form, "creating": True}, status=400 if form.errors else 200)


@admin_required
@require_http_methods(["GET", "POST"])
def project_edit(request: HttpRequest, pk) -> HttpResponse:
    project = _project(pk)
    form = ProjectForm(request.POST or None, instance=project)
    if request.method == "POST" and form.is_valid():
        changed = list(form.changed_data)
        form.save()
        record_event("project.updated", request=request, target=project, metadata={"fields": ", ".join(changed)[:400]})
        messages.success(request, "Project updated. Changes apply to the next deployment.")
        return redirect("projects:detail", pk=project.pk)
    return render(request, "projects/form.html", {"form": form, "project": project, "creating": False},
                  status=400 if form.errors else 200)


@admin_required
@require_GET
def project_detail(request: HttpRequest, pk) -> HttpResponse:
    project = _project(pk)
    deployments = Paginator(project.deployments.select_related("triggered_by").order_by("-created_at"), 15).get_page(
        request.GET.get("page")
    )
    active_release = project.releases.filter(status=Release.Status.ACTIVE).first()
    context = {
        "project": project,
        "deployments": deployments,
        "active_deployment": project.deployments.filter(status__in=ACTIVE_VALUES).first(),
        "active_release": active_release,
        "rollback_releases": project.releases.filter(status=Release.Status.AVAILABLE).select_related("deployment")[:20],
        "health": ApplicationHealth.objects.filter(project=project).first(),
        "env_vars": project.env_vars.order_by("key"),
        "env_form": EnvVarForm(),
        "latest_logs": DeploymentLog.objects.filter(deployment=project.current_deployment).order_by("-sequence")[:30][::-1]
        if project.current_deployment_id else [],
        "recent_actions": DeploymentJob.objects.filter(
            server=project.server, payload__app=project.slug, deployment__isnull=True
        ).order_by("-created_at")[:5],
        "server_methods": project.server.supported_deployment_methods,
    }
    return render(request, "projects/detail.html", context)


@admin_required
@require_http_methods(["GET", "POST"])
def project_delete(request: HttpRequest, pk) -> HttpResponse:
    project = _project(pk)
    blocked = ""
    if project.deployments.filter(status__in=ACTIVE_VALUES).exists():
        blocked = "A deployment is in progress. Wait for it to finish or cancel it."
    elif project.releases.filter(status=Release.Status.ACTIVE).exists():
        health = ApplicationHealth.objects.filter(project=project).first()
        if health is None or health.status != ApplicationHealth.Status.STOPPED:
            blocked = "The application is deployed and may be running. Stop it first so nothing is left serving traffic."
    form = ConfirmProjectNameForm(request.POST or None, expected=project.name)
    if request.method == "POST" and not blocked and form.is_valid():
        name = project.name
        record_event("project.deleted", request=request, target=project, metadata={"slug": project.slug})
        project.delete()
        messages.success(
            request,
            f"Project “{name}” deleted. Release files and persistent data under /opt/codeon/apps/ on the server were left in place.",
        )
        return redirect("projects:list")
    status = 409 if (request.method == "POST" and blocked) else (400 if form.errors else 200)
    return render(request, "projects/delete.html", {"project": project, "form": form, "blocked": blocked}, status=status)


# --------------------------------------------------------------- actions
def _run(request: HttpRequest, fn, success: str):
    try:
        result = fn()
    except deploy.DeploymentError as exc:
        messages.error(request, exc.message)
        return None
    except Exception as exc:  # validation errors from full_clean
        from django.core.exceptions import ValidationError

        if isinstance(exc, ValidationError):
            messages.error(request, "Project configuration is invalid: " + "; ".join(exc.messages))
            return None
        raise
    messages.success(request, success)
    return result


@admin_required
@require_POST
def project_deploy(request: HttpRequest, pk) -> HttpResponse:
    project = _project(pk)
    deployment = _run(request, lambda: deploy.start_deployment(project, user=request.user, request=request), "Deployment queued.")
    if deployment:
        return redirect("projects:deployment", pk=project.pk, deployment_id=deployment.pk)
    return redirect("projects:detail", pk=project.pk)


@admin_required
@require_POST
def deployment_redeploy(request: HttpRequest, pk, deployment_id) -> HttpResponse:
    project = _project(pk)
    source = get_object_or_404(Deployment, pk=deployment_id, project=project)
    if not source.commit_sha:
        messages.error(request, "That deployment has no recorded commit to redeploy.")
        return redirect("projects:deployment", pk=project.pk, deployment_id=source.pk)
    deployment = _run(
        request,
        lambda: deploy.start_deployment(
            project, user=request.user, trigger=Deployment.Trigger.REDEPLOY, commit=source.commit_sha, request=request
        ),
        f"Redeploying commit {source.commit_sha[:7]}.",
    )
    target = deployment or source
    return redirect("projects:deployment", pk=project.pk, deployment_id=target.pk)


@admin_required
@require_POST
def deployment_cancel(request: HttpRequest, pk, deployment_id) -> HttpResponse:
    project = _project(pk)
    deployment = get_object_or_404(Deployment, pk=deployment_id, project=project)
    outcome = _run(request, lambda: deploy.cancel_deployment(deployment, user=request.user, request=request), "Cancellation sent.")
    if outcome == "cancelled":
        messages.info(request, "The deployment was cancelled before the agent started it.")
    return redirect("projects:deployment", pk=project.pk, deployment_id=deployment.pk)


@admin_required
@require_POST
def project_rollback(request: HttpRequest, pk) -> HttpResponse:
    project = _project(pk)
    release = get_object_or_404(Release, project=project, pk=request.POST.get("release"))
    deployment = _run(
        request, lambda: deploy.rollback(project, release, user=request.user, request=request),
        f"Rolling back to release {release.release_id}.",
    )
    if deployment:
        return redirect("projects:deployment", pk=project.pk, deployment_id=deployment.pk)
    return redirect("projects:detail", pk=project.pk)


@admin_required
@require_POST
def project_action(request: HttpRequest, pk, action: str) -> HttpResponse:
    project = _project(pk)
    _run(request, lambda: deploy.app_action(project, action, user=request.user, request=request),
         f"{action.capitalize()} requested; the agent applies it on its next poll.")
    return redirect("projects:detail", pk=project.pk)


@admin_required
@require_POST
def env_set(request: HttpRequest, pk) -> HttpResponse:
    project = _project(pk)
    form = EnvVarForm(request.POST)
    if form.is_valid():
        from django.core.exceptions import ValidationError

        try:
            set_project_variable(project, form.cleaned_data["key"], form.cleaned_data["value"], is_secret=form.cleaned_data["is_secret"])
        except (ValueError, ValidationError) as exc:
            detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, f"Variable not saved: {detail}")
        else:
            record_event("project.env_set", request=request, target=project, metadata={"key": form.cleaned_data["key"]})
            messages.success(request, f"{form.cleaned_data['key']} saved. It applies to the next deployment.")
    else:
        messages.error(request, "Invalid variable: " + "; ".join(e for errs in form.errors.values() for e in errs))
    return redirect("projects:detail", pk=project.pk)


@admin_required
@require_POST
def env_delete(request: HttpRequest, pk, var_id: int) -> HttpResponse:
    project = _project(pk)
    var = get_object_or_404(project.env_vars, pk=var_id)
    key = var.key
    var.delete()
    record_event("project.env_deleted", request=request, target=project, metadata={"key": key})
    messages.success(request, f"{key} deleted.")
    return redirect("projects:detail", pk=project.pk)


# ---------------------------------------------------------- deployments
@admin_required
@require_GET
def deployment_detail(request: HttpRequest, pk, deployment_id) -> HttpResponse:
    project = _project(pk)
    deployment = get_object_or_404(
        Deployment.objects.select_related("triggered_by", "previous_release", "rollback_target"), pk=deployment_id, project=project
    )
    context = {
        "project": project,
        "deployment": deployment,
        "release": Release.objects.filter(deployment=deployment).first(),
        "job": deployment.jobs.order_by("created_at").first(),
        "can_cancel": deployment.status in deploy.CANCELLABLE,
        "can_redeploy": deployment.is_terminal and bool(deployment.commit_sha) and deployment.trigger != Deployment.Trigger.ROLLBACK,
        "stages": [s for s in ("queued", "validating", "cloning", "building", "deploying", "starting", "health_checking",
                               "switching_traffic", "successful")],
    }
    return render(request, "projects/deployment.html", context)


@admin_required
@require_GET
def deployment_logs(request: HttpRequest, pk, deployment_id) -> HttpResponse:
    """Paginated/searchable log view (HTMX) and JSON tail for polling fallback."""
    deployment = get_object_or_404(Deployment, pk=deployment_id, project_id=pk)
    qs = deployment.logs.order_by("sequence")
    if request.GET.get("format") == "json":
        after = int(request.GET.get("after", -1)) if request.GET.get("after", "").lstrip("-").isdigit() else -1
        lines = list(qs.filter(sequence__gt=after)[:500].values("sequence", "timestamp", "level", "stream", "message"))
        deployment.refresh_from_db()
        return JsonResponse({
            "lines": [{**l, "timestamp": l["timestamp"].isoformat()} for l in lines],
            "status": deployment.status, "label": deployment.get_status_display(),
            "message": deployment.progress_message, "terminal": deployment.is_terminal,
        })
    q = request.GET.get("q", "").strip()[:100]
    level = request.GET.get("level", "")
    if q:
        qs = qs.filter(message__icontains=q)
    if level in DeploymentLog.Level.values:
        qs = qs.filter(level=level)
    page = Paginator(qs, 500).get_page(request.GET.get("page"))
    return render(request, "projects/_log_page.html", {"page": page, "q": q, "level": level, "deployment": deployment})


@admin_required
@require_GET
def deployment_logs_download(request: HttpRequest, pk, deployment_id) -> HttpResponse:
    deployment = get_object_or_404(Deployment.objects.select_related("project"), pk=deployment_id, project_id=pk)
    lines = [
        f"{l.timestamp:%Y-%m-%dT%H:%M:%S}Z [{l.level.upper()}] [{l.stream}] {redact(l.message)}"
        for l in deployment.logs.order_by("sequence").iterator()
    ]
    response = HttpResponse("\n".join(lines) + "\n", content_type="text/plain; charset=utf-8")
    name = f"{deployment.project.slug}-deployment-{deployment.number}-{timezone.now():%Y%m%d%H%M}.log"
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    record_event("deployment.logs_downloaded", request=request, target=deployment.project, metadata={"deployment": str(deployment.pk)})
    return response
