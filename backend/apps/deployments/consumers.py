"""Live deployment status and log streaming."""

from __future__ import annotations

import uuid

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer


class DeploymentConsumer(AsyncJsonWebsocketConsumer):
    """Pushes status changes and redacted log lines for one deployment.

    Staff-only and read-only; the payload is JSON that the browser renders
    with ``textContent`` (never as HTML).
    """

    async def connect(self) -> None:
        user = self.scope.get("user")
        if user is None or not user.is_authenticated or not user.is_active or not user.is_staff:
            await self.close(code=4401)
            return
        try:
            deployment_id = uuid.UUID(self.scope["url_route"]["kwargs"]["deployment_id"])
        except (KeyError, ValueError):
            await self.close(code=4404)
            return
        if not await self._exists(deployment_id):
            await self.close(code=4404)
            return
        self.group = f"deployment-{deployment_id}"
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()

    @database_sync_to_async
    def _exists(self, deployment_id) -> bool:
        from .models import Deployment

        return Deployment.objects.filter(pk=deployment_id).exists()

    async def disconnect(self, code: int) -> None:
        if hasattr(self, "group"):
            await self.channel_layer.group_discard(self.group, self.channel_name)

    async def receive_json(self, content, **kwargs) -> None:
        return

    async def push(self, message: dict) -> None:
        await self.send_json(message["payload"])
