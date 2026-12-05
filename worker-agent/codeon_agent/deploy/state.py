"""Agent-side record of each app's slots, ports and active release.

Stored as ``<state_dir>/apps/<app>.json`` (0600, atomic writes). Ports for
the blue/green slots are allocated once from a private range, checked for
collisions with every other app and with listening sockets, then kept stable.
"""

from __future__ import annotations

import hashlib
import json
import socket
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..identity import secure_write
from ..privileged.naming import SLOTS, check_slot, check_slug, other_slot

PORT_RANGE = (20000, 29999)


@dataclass
class SlotState:
    port: int
    release: str | None = None


@dataclass
class AppState:
    app: str
    method: str = ""
    active_slot: str | None = None
    active_release: str | None = None
    slots: dict[str, SlotState] = field(default_factory=dict)

    @property
    def inactive_slot(self) -> str:
        return other_slot(self.active_slot) if self.active_slot else "blue"


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


class AppStateStore:
    _lock = threading.Lock()

    def __init__(self, state_dir: Path, port_free=_port_free) -> None:
        self.dir = state_dir / "apps"
        self.port_free = port_free

    def _path(self, app: str) -> Path:
        return self.dir / f"{check_slug(app)}.json"

    def load(self, app: str) -> AppState:
        path = self._path(app)
        if not path.exists():
            return AppState(app=app)
        data = json.loads(path.read_text(encoding="utf-8"))
        return AppState(
            app=app,
            method=data.get("method", ""),
            active_slot=data.get("active_slot"),
            active_release=data.get("active_release"),
            slots={k: SlotState(**v) for k, v in (data.get("slots") or {}).items() if k in SLOTS},
        )

    def save(self, state: AppState) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        secure_write(self._path(state.app), json.dumps(asdict(state), indent=2).encode("utf-8"))

    def _used_ports(self, exclude_app: str) -> set[int]:
        used: set[int] = set()
        if self.dir.exists():
            for f in self.dir.glob("*.json"):
                if f.stem == exclude_app:
                    continue
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    used |= {int(s["port"]) for s in (data.get("slots") or {}).values()}
                except (ValueError, KeyError, TypeError):
                    continue
        return used

    def ensure_slot_ports(self, state: AppState) -> AppState:
        """Give both slots a stable port (allocated on first use)."""
        with self._lock:
            used = self._used_ports(state.app) | {s.port for s in state.slots.values()}
            for slot in SLOTS:
                if slot in state.slots:
                    continue
                span = PORT_RANGE[1] - PORT_RANGE[0] + 1
                start = int(hashlib.sha256(f"{state.app}:{slot}".encode()).hexdigest(), 16) % span
                for i in range(span):
                    port = PORT_RANGE[0] + (start + i) % span
                    if port not in used and self.port_free(port):
                        state.slots[slot] = SlotState(port=port)
                        used.add(port)
                        break
                else:
                    raise RuntimeError("no free port in the CodeOn range")
            self.save(state)
        return state

    def activate(self, state: AppState, slot: str, release: str, method: str) -> None:
        check_slot(slot)
        state.slots[slot].release = release
        state.active_slot = slot
        state.active_release = release
        state.method = method
        self.save(state)
