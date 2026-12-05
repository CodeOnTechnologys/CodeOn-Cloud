from __future__ import annotations

import pytest
from django.test import Client

from apps.agents.tests.helpers import enroll_agent, heartbeat_payload, signed_post
from apps.audit.models import AuditEvent
from apps.deployments.models import Deployment, DeploymentLog
from apps.monitoring.models import ApplicationHealth
from apps.projects.models import Project
from conftest import PASSWORD

pytestmark = pytest.mark.django_db


def _form(server, **overrides):
    data = {
        "name": "Shop", "slug": "shop", "description": "", "server": str(server.pk), "deployment_method": "native",
        "framework": "flask", "repository_url": "https://github.com/example/shop.git", "branch": "main",
        "pinned_commit": "", "root_directory": "", "install_command": "", "build_command": "", "start_command": "",
        "static_output_directory": "", "app_port": "", "dockerfile_path": "Dockerfile", "compose_file_path": "",
        "compose_service": "web", "health_check_type": "http", "health_check_path": "/health",
        "health_check_expected_status": 200, "health_check_expected_content": "", "health_check_timeout_seconds": 30,
        "health_check_retries": 5, "health_check_interval_seconds": 2, "deploy_timeout_seconds": 1800,
        "release_retention": 5, "cpu_limit": "", "memory_limit_mb": "",
    }
    data.update(overrides)
    return data


def test_non_staff_forbidden(django_user_model, project):
    django_user_model.objects.create_user("viewer", password=PASSWORD)
    c = Client()
    c.post("/accounts/login/", {"username": "viewer", "password": PASSWORD})
    assert c.get("/projects/").status_code == 403
    assert c.post(f"/projects/{project.pk}/deploy/").status_code == 403


def test_create_project_applies_framework_preset(auth_client, server):
    response = auth_client.post("/projects/new/", _form(server))
    assert response.status_code == 302, response.content
    p = Project.objects.get(slug="shop")
    assert p.start_command == ".venv/bin/gunicorn --bind 127.0.0.1:$PORT app:app"
    assert "pip install" in p.install_command
    assert AuditEvent.objects.filter(action="project.created").exists()


def test_create_rejects_method_not_reported_by_server(auth_client, server):
    response = auth_client.post("/projects/new/", _form(server, deployment_method="docker", app_port=8000))
    assert response.status_code == 400 and not Project.objects.exists()


def test_create_rejects_malicious_inputs(auth_client, server):
    for overrides in (
        {"repository_url": "file:///etc/passwd"},
        {"repository_url": "https://user:pw@github.com/a/b"},
        {"branch": "--upload-pack=id"},
        {"root_directory": "../../etc"},
        {"start_command": "run\nExecStartPre=/bin/sh"},
        {"health_check_path": "//evil.example/"},
        {"slug": "Bad Slug"},
    ):
        response = auth_client.post("/projects/new/", _form(server, **overrides))
        assert response.status_code == 400, overrides
    assert not Project.objects.exists()


def test_slug_is_immutable(auth_client, server, project):
    data = _form(server, name="Renamed", slug="other-slug", start_command="x $PORT")
    auth_client.post(f"/projects/{project.pk}/edit/", data)
    project.refresh_from_db()
    assert project.slug == "demo" and project.name == "Renamed"


def test_detail_and_deploy_flow(auth_client, client, server, project, django_capture_on_commit_callbacks):
    agent, key = enroll_agent(client, server)
    signed_post(client, "/api/v1/agents/heartbeat/", heartbeat_payload(), key, str(agent.pk))
    assert auth_client.get(f"/projects/{project.pk}/").status_code == 200
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(f"/projects/{project.pk}/deploy/")
    d = Deployment.objects.get()
    assert response["Location"] == f"/projects/{project.pk}/deployments/{d.pk}/"
    page = auth_client.get(response["Location"])
    assert page.status_code == 200 and b"data-deployment-live" in page.content
    # Second click while running is refused with a message, not a crash.
    auth_client.post(f"/projects/{project.pk}/deploy/")
    assert Deployment.objects.count() == 1


def test_deploy_to_offline_server_shows_error(auth_client, project):
    response = auth_client.post(f"/projects/{project.pk}/deploy/", follow=True)
    assert b"has no enrolled agent" in response.content and not Deployment.objects.exists()


def test_logs_json_download_and_search(auth_client, project):
    d = Deployment.objects.create(project=project, server=project.server, number=1, method="native", branch="main", status="failed")
    DeploymentLog.objects.create(deployment=d, sequence=1, message="Installing")
    DeploymentLog.objects.create(deployment=d, sequence=2, message="ERROR: boom", level="error")
    data = auth_client.get(f"/projects/{project.pk}/deployments/{d.pk}/logs/?format=json&after=1").json()
    assert [l["message"] for l in data["lines"]] == ["ERROR: boom"] and data["terminal"] is True
    search = auth_client.get(f"/projects/{project.pk}/deployments/{d.pk}/logs/?q=boom")
    assert b"ERROR: boom" in search.content and b"Installing" not in search.content
    download = auth_client.get(f"/projects/{project.pk}/deployments/{d.pk}/logs/download/")
    assert download["Content-Disposition"].startswith("attachment;") and b"[ERROR]" in download.content


def test_env_var_ui_masks_secret(auth_client, project):
    auth_client.post(f"/projects/{project.pk}/env/", {"key": "API_KEY", "value": "topsecret-123", "is_secret": "on"})
    page = auth_client.get(f"/projects/{project.pk}/").content.decode()
    assert "API_KEY" in page and "topsecret-123" not in page
    response = auth_client.post(f"/projects/{project.pk}/env/", {"key": "PORT", "value": "80"}, follow=True)
    assert b"reserved" in response.content


def test_delete_requires_stopped_app_and_confirmation(auth_client, project):
    from apps.deployments.models import Release

    d = Deployment.objects.create(project=project, server=project.server, number=1, method="native", branch="main", status="successful")
    Release.objects.create(project=project, server=project.server, deployment=d, release_id="20261206T120000-aaaaaa",
                           method="native", status="active")
    response = auth_client.post(f"/projects/{project.pk}/delete/", {"confirm_name": "Demo"})
    assert response.status_code == 409 and Project.objects.filter(pk=project.pk).exists()
    ApplicationHealth.objects.create(project=project, status="stopped")
    auth_client.post(f"/projects/{project.pk}/delete/", {"confirm_name": "wrong"})
    assert Project.objects.filter(pk=project.pk).exists()
    auth_client.post(f"/projects/{project.pk}/delete/", {"confirm_name": "Demo"})
    assert not Project.objects.filter(pk=project.pk).exists()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_deployment_websocket_requires_staff(project):
    from channels.testing import WebsocketCommunicator

    from config.asgi import application

    communicator = WebsocketCommunicator(application, "/ws/deployments/00000000-0000-4000-8000-000000000000/",
                                         headers=[(b"origin", b"http://testserver")])
    connected, _ = await communicator.connect()
    assert not connected
    await communicator.disconnect()


def test_list_and_form_pages_render(auth_client, server, project):
    listing = auth_client.get("/projects/")
    assert listing.status_code == 200 and b"Demo" in listing.content
    assert auth_client.get("/projects/?q=nomatch", HTTP_HX_REQUEST="true").content.count(b"No projects match") == 1
    form = auth_client.get("/projects/new/")
    assert form.status_code == 200 and b"data-server-select" in form.content and b'data-methods=' in form.content
    assert auth_client.get(f"/projects/{project.pk}/edit/").status_code == 200
