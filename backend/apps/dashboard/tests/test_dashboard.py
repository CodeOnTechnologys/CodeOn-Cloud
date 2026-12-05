from datetime import timedelta

import pytest
from channels.testing import WebsocketCommunicator
from django.utils import timezone

from apps.audit.services import record_event
from apps.monitoring.models import ServerMetric
from apps.servers.models import Server
from apps.dashboard import services
from config.asgi import application

pytestmark = pytest.mark.django_db


def _metric(server, cpu, minutes_ago=1):
    return ServerMetric.objects.create(
        server=server,
        timestamp=timezone.now() - timedelta(minutes=minutes_ago),
        cpu_percent=cpu,
        memory_percent=50,
        memory_used_bytes=1,
        disk_percent=20,
        disk_used_bytes=1,
    )


def test_server_without_heartbeat_is_not_online(server):
    assert server.effective_status == Server.Status.OFFLINE
    assert services.get_stats().servers_online == 0


def test_status_derived_from_heartbeat_age(server):
    server.last_heartbeat_at = timezone.now()
    server.save()
    assert server.effective_status == Server.Status.ONLINE
    server.last_heartbeat_at = timezone.now() - timedelta(minutes=10)
    server.save()
    assert server.effective_status == Server.Status.OFFLINE
    stats = services.get_stats()
    assert (stats.servers_online, stats.servers_offline) == (0, 1)


def test_pending_and_maintenance_never_count_as_online(db):
    now = timezone.now()
    Server.objects.create(name="p", status=Server.Status.PENDING_ENROLLMENT, last_heartbeat_at=now)
    Server.objects.create(name="m", status=Server.Status.ONLINE, maintenance_mode=True, last_heartbeat_at=now)
    stats = services.get_stats()
    assert stats.servers_online == 0
    assert stats.servers_pending == 1 and stats.servers_maintenance == 1


def test_usage_only_from_online_servers(db):
    now = timezone.now()
    fresh = Server.objects.create(name="a", status=Server.Status.ONLINE, last_heartbeat_at=now)
    stale = Server.objects.create(name="b", status=Server.Status.ONLINE, last_heartbeat_at=now - timedelta(hours=1))
    _metric(fresh, 40, minutes_ago=5)
    _metric(fresh, 60, minutes_ago=1)  # latest sample wins
    _metric(stale, 99)
    usage = services.get_stats().usage
    assert usage.cpu_percent == 60 and usage.sampled_servers == 1


def test_empty_dashboard_shows_empty_states(auth_client):
    response = auth_client.get("/")
    assert response.status_code == 200
    content = response.content.decode()
    assert "No servers registered yet." in content
    assert "No deployments yet." in content
    assert "—" in content  # no fake usage percentages


def test_usage_history_endpoint(auth_client, server):
    _metric(server, 30)
    data = auth_client.get("/dashboard/usage.json").json()
    assert data["cpu"] == [30.0] and len(data["labels"]) == 1


def test_stats_partial(auth_client):
    response = auth_client.get("/dashboard/stats/")
    assert response.status_code == 200 and b"dashboard-stats" in response.content


def test_audit_list_filters(auth_client):
    record_event("server.created", metadata={"x": "1"})
    response = auth_client.get("/audit/?q=server.created")
    assert b"server.created" in response.content
    response = auth_client.get("/audit/?q=nomatch", HTTP_HX_REQUEST="true")
    assert b"No events match" in response.content


def test_audit_metadata_is_redacted(db):
    event = record_event("git.credential_added", metadata={"note": "token ghp_" + "z" * 36})
    assert "ghp_" not in event.metadata["note"]


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_websocket_streams_events_to_authenticated_user(admin_user):
    from asgiref.sync import sync_to_async
    from django.test import Client

    from conftest import PASSWORD

    def login_cookie():
        c = Client()
        c.post("/accounts/login/", {"username": "admin", "password": PASSWORD})
        return c.cookies["codeon_session"].value

    session = await sync_to_async(login_cookie)()
    communicator = WebsocketCommunicator(
        application,
        "/ws/dashboard/",
        headers=[(b"origin", b"http://testserver"), (b"cookie", f"codeon_session={session}".encode())],
    )
    connected, _ = await communicator.connect()
    assert connected
    await sync_to_async(record_event)("server.created", actor_label="tester")
    message = await communicator.receive_json_from(timeout=2)
    assert message["type"] == "event" and "server.created" in message["html"]
    await communicator.disconnect()


@pytest.mark.asyncio
async def test_websocket_rejects_anonymous():
    communicator = WebsocketCommunicator(application, "/ws/dashboard/", headers=[(b"origin", b"http://testserver")])
    connected, code = await communicator.connect()
    assert not connected
    await communicator.disconnect()
