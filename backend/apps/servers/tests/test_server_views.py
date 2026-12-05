from __future__ import annotations

import pytest
from django.test import Client

from apps.agents.models import Agent, AgentEnrollment, hash_token
from apps.agents.tests.helpers import enroll_agent, heartbeat_payload, signed_post
from apps.audit.models import AuditEvent
from apps.deployments.models import Deployment, DeploymentJob
from apps.servers.models import Server
from conftest import PASSWORD

pytestmark = pytest.mark.django_db


def test_anonymous_redirected_to_login(client, server):
    for url in ("/servers/", f"/servers/{server.pk}/", "/servers/new/"):
        assert client.get(url).status_code == 302


def test_non_staff_user_forbidden(django_user_model, server):
    django_user_model.objects.create_user("viewer", password=PASSWORD)
    c = Client()
    c.post("/accounts/login/", {"username": "viewer", "password": PASSWORD})
    assert c.get("/servers/").status_code == 403
    assert c.post(f"/servers/{server.pk}/enrollment/", {"ttl_minutes": 15}).status_code == 403
    assert not AgentEnrollment.objects.exists()


def test_create_server(auth_client):
    response = auth_client.post(
        "/servers/new/",
        {"name": "web-9", "hostname": "web-9.example.com", "ip_address": "203.0.113.9", "location": "FRA", "tags_text": "prod, eu"},
    )
    server = Server.objects.get(name="web-9")
    assert response.status_code == 302 and response["Location"] == f"/servers/{server.pk}/enrollment/"
    assert server.status == Server.Status.PENDING_ENROLLMENT
    assert sorted(t.name for t in server.tags.all()) == ["eu", "prod"]
    assert AuditEvent.objects.filter(action="server.created").exists()


def test_create_server_validation(auth_client):
    response = auth_client.post("/servers/new/", {"name": "bad<name>", "tags_text": "UPPER CASE"})
    assert response.status_code == 400 and not Server.objects.exists()


def test_list_shows_status_and_metrics(auth_client, server, client):
    response = auth_client.get("/servers/")
    assert response.status_code == 200 and b"web-1" in response.content
    assert auth_client.get("/servers/?status=online", HTTP_HX_REQUEST="true").content.count(b"web-1") == 0


def test_edit_server_audited(auth_client, server):
    response = auth_client.post(f"/servers/{server.pk}/edit/", {"name": "web-1", "location": "Paris", "tags_text": ""})
    assert response.status_code == 302
    server.refresh_from_db()
    assert server.location == "Paris"
    assert AuditEvent.objects.filter(action="server.updated").exists()


def test_enrollment_token_shown_once_and_not_stored(auth_client, server):
    response = auth_client.post(f"/servers/{server.pk}/enrollment/", {"ttl_minutes": 15})
    assert response.status_code == 200
    content = response.content.decode()
    enrollment = AgentEnrollment.objects.get()
    token = next(word for word in content.replace("<", " ").replace(">", " ").split() if word.startswith("coe_"))
    assert hash_token(token) == enrollment.token_hash
    assert response["Cache-Control"] == "no-store"
    # Revisiting the page never shows it again.
    assert token not in auth_client.get(f"/servers/{server.pk}/enrollment/").content.decode()


def test_detail_pages_render(auth_client, server, client):
    agent, key = enroll_agent(client, server)
    signed_post(client, "/api/v1/agents/heartbeat/", heartbeat_payload(), key, str(agent.pk))
    for suffix in ("", "metrics/", "jobs/", "logs/", "enrollment/"):
        response = auth_client.get(f"/servers/{server.pk}/{suffix}")
        assert response.status_code == 200, suffix
    detail = auth_client.get(f"/servers/{server.pk}/").content.decode()
    assert "Ubuntu" in detail and str(agent.pk) in detail
    data = auth_client.get(f"/servers/{server.pk}/metrics.json?hours=6").json()
    assert data["resolution"] == "raw"


def test_revoke_requires_name_confirmation(auth_client, server, client):
    agent, _ = enroll_agent(client, server)
    auth_client.post(f"/servers/{server.pk}/revoke/", {"confirm_name": "wrong"})
    agent.refresh_from_db()
    assert agent.status == Agent.Status.ACTIVE
    auth_client.post(f"/servers/{server.pk}/revoke/", {"confirm_name": "web-1", "reason": "compromised"})
    agent.refresh_from_db()
    server.refresh_from_db()
    assert agent.status == Agent.Status.REVOKED and agent.revoked_reason == "compromised"
    assert server.effective_status == Server.Status.PENDING_ENROLLMENT
    assert AuditEvent.objects.filter(action="agent.revoked").exists()


def test_maintenance_toggle(auth_client, server):
    auth_client.post(f"/servers/{server.pk}/maintenance/", {"enable": "1"})
    server.refresh_from_db()
    assert server.maintenance_mode and server.effective_status == Server.Status.MAINTENANCE


def test_queue_diagnostic_job_from_ui(auth_client, server, client):
    enroll_agent(client, server)
    response = auth_client.post(f"/servers/{server.pk}/jobs/", {"job_type": "health_check", "url": "http://127.0.0.1:8000/health"})
    assert response.status_code == 302
    job = DeploymentJob.objects.get()
    assert job.payload["url"] == "http://127.0.0.1:8000/health" and job.payload["expected_status"] == 200
    assert job.created_by is not None
    bad = auth_client.post(f"/servers/{server.pk}/jobs/", {"job_type": "health_check", "url": "http://metadata.internal/"})
    assert bad.status_code == 200 and DeploymentJob.objects.count() == 1


def test_delete_requires_confirmation(auth_client, server):
    auth_client.post(f"/servers/{server.pk}/delete/", {"confirm_name": "nope"})
    assert Server.objects.filter(pk=server.pk).exists()
    response = auth_client.post(f"/servers/{server.pk}/delete/", {"confirm_name": "web-1"})
    assert response.status_code == 302 and not Server.objects.filter(pk=server.pk).exists()
    assert AuditEvent.objects.filter(action="server.deleted").exists()


def test_delete_blocked_with_active_deployment(auth_client, server, project):
    Deployment.objects.create(project=project, server=server, number=1, status="building", method="native", branch="main")
    response = auth_client.post(f"/servers/{server.pk}/delete/", {"confirm_name": "web-1"})
    assert response.status_code == 409 and Server.objects.filter(pk=server.pk).exists()
    assert b"in progress" in response.content


def test_delete_blocked_with_projects(auth_client, server, project):
    response = auth_client.post(f"/servers/{server.pk}/delete/", {"confirm_name": "web-1"})
    assert response.status_code == 409 and Server.objects.filter(pk=server.pk).exists()
