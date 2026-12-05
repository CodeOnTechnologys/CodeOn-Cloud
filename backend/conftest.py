from __future__ import annotations

import pytest
from django.core.cache import cache

PASSWORD = "Correct-Horse-Battery-9"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def admin_user(django_user_model):
    return django_user_model.objects.create_superuser("admin", "admin@example.test", PASSWORD)


@pytest.fixture
def auth_client(client, admin_user):
    response = client.post("/accounts/login/", {"username": "admin", "password": PASSWORD})
    assert response.status_code == 302
    return client


@pytest.fixture
def server(db):
    from apps.servers.models import Server

    return Server.objects.create(name="web-1", status=Server.Status.ONLINE)


@pytest.fixture
def project(server):
    from apps.projects.models import Project

    return Project.objects.create(
        name="Demo",
        slug="demo",
        server=server,
        repository_url="https://github.com/example/demo.git",
        start_command="gunicorn app:app",
        app_port=8000,
    )
