"""WebSocket consumer for live dashboard events."""

from __future__ import annotations

from channels.generic.websocket import AsyncJsonWebsocketConsumer

from .realtime import DASHBOARD_GROUP


class DashboardConsumer(AsyncJsonWebsocketConsumer):
    """Pushes pre-rendered (server-escaped) HTML fragments to the dashboard.

    Only authenticated staff sessions may connect; the socket is read-only
    from the client's perspective (incoming messages are ignored).
    """

    async def connect(self) -> None:
        user = self.scope.get("user")
        if user is None or not user.is_authenticated or not user.is_active:
            await self.close(code=4401)
            return
        await self.channel_layer.group_add(DASHBOARD_GROUP, self.channel_name)
        await self.accept()

    async def disconnect(self, code: int) -> None:
        await self.channel_layer.group_discard(DASHBOARD_GROUP, self.channel_name)

    async def receive_json(self, content, **kwargs) -> None:
        return  # read-only channel

    async def dashboard_event(self, message: dict) -> None:
        await self.send_json({"type": "event", "html": message["html"]})
