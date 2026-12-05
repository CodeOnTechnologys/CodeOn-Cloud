from django.conf import settings
from django.http import HttpRequest


def codeon(request: HttpRequest) -> dict:
    return {"CODEON_VERSION": settings.CODEON_VERSION}
