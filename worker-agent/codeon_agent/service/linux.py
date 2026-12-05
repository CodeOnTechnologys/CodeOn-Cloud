"""systemd integration (sd_notify) — a no-op on platforms without it."""

from __future__ import annotations

import os
import socket


def sd_notify(state: str) -> bool:
    """Send a state string ("READY=1", "WATCHDOG=1", "STOPPING=1") to systemd.

    Returns False when not running under systemd (NOTIFY_SOCKET unset) or on
    platforms without AF_UNIX datagram sockets (e.g. Windows).
    """
    address = os.environ.get("NOTIFY_SOCKET")
    if not address or not hasattr(socket, "AF_UNIX"):
        return False
    if address.startswith("@"):  # abstract namespace
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(state.encode("utf-8"))
        return True
    except OSError:
        return False
