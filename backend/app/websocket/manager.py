"""
WebSocket connection manager.

Maintains a registry of active connections keyed by:
  tenant_schema → channel → list[WebSocket]

Example channels:
  "shankar:queue:update"
  "shankar:visit:update"
"""

import asyncio
import json
import logging
from collections import defaultdict
from typing import DefaultDict

from fastapi import WebSocket

logger = logging.getLogger(__name__)

ALLOWED_EVENT_CHANNELS = frozenset({
    "queue:update",
    "appointment:update",
    "visit:update",
    "pharmacy:update",
    "lab:update",
    "pos:payment",
    "indent:update",
})

# Staff roles allowed on each channel, mirroring who may read that data over REST. Events are mostly ids and
# statuses, but they still reveal activity; ``pos:payment`` carries payment amounts and order ids.
# Kiosk devices and the display token have their own, narrower rules (see app.websocket.router).
_FRONT_DESK = {"hospital_admin", "receptionist", "nurse", "doctor", "operations_manager"}
STAFF_CHANNEL_ROLES: dict[str, frozenset[str]] = {
    "queue:update": frozenset(_FRONT_DESK),
    "appointment:update": frozenset(_FRONT_DESK),
    "visit:update": frozenset(_FRONT_DESK | {"billing_officer", "pharmacist", "lab_technician"}),
    "pharmacy:update": frozenset({"hospital_admin", "pharmacist", "nurse"}),
    "lab:update": frozenset({"hospital_admin", "lab_technician", "doctor"}),
    "indent:update": frozenset({"hospital_admin", "receptionist", "nurse", "doctor", "pharmacist", "lab_technician",
                                "store_manager", "operations_manager"}),
    "pos:payment": frozenset({"hospital_admin", "receptionist", "billing_officer"}),
}
assert set(STAFF_CHANNEL_ROLES) == ALLOWED_EVENT_CHANNELS


class WebSocketManager:
    def __init__(self):
        # { tenant_schema: { channel: [WebSocket, ...] } }
        self._connections: DefaultDict[str, DefaultDict[str, list[WebSocket]]] = defaultdict(
            lambda: defaultdict(list)
        )
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket, tenant: str, channel: str) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections[tenant][channel].append(websocket)

    async def disconnect(self, websocket: WebSocket, tenant: str, channel: str) -> None:
        async with self._lock:
            conns = self._connections[tenant][channel]
            if websocket in conns:
                conns.remove(websocket)

    async def broadcast(self, tenant: str, channel: str, message: dict) -> None:
        """Publish an event through Redis, with local delivery fallback."""
        self._validate_route(tenant, channel)
        from app.websocket.redis_bridge import publish_event

        try:
            await publish_event(tenant, channel, message)
        except Exception:
            logger.exception("Redis event publish failed; delivering locally")
            await self.broadcast_local(tenant, channel, message)

    async def broadcast_local(self, tenant: str, channel: str, message: dict) -> None:
        """Send an already-published event to this process's subscribers."""
        self._validate_route(tenant, channel)
        payload = json.dumps(message)
        dead: list[WebSocket] = []
        async with self._lock:
            conns = list(self._connections[tenant][channel])

        for ws in conns:
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)

        # Clean up dead connections
        if dead:
            async with self._lock:
                for ws in dead:
                    try:
                        self._connections[tenant][channel].remove(ws)
                    except ValueError:
                        pass

    @staticmethod
    def _validate_route(tenant: str, channel: str) -> None:
        if not tenant or not tenant.replace("_", "").isalnum():
            raise ValueError("Invalid tenant event namespace")
        if channel not in ALLOWED_EVENT_CHANNELS:
            raise ValueError("Invalid event channel")


# Singleton instance used across the application
ws_manager = WebSocketManager()
