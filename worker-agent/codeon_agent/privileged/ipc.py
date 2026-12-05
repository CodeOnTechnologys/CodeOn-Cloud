"""Agent ↔ helper IPC over a local Unix socket.

Wire format: newline-delimited JSON.
  request  : {"op": "<operation>", "args": {...}}            (one line, ≤ 1 MiB)
  response : {"type": "line", "line": "..."}                   (zero or more, streamed)
             {"type": "result", "ok": true, "data": {...}}     (exactly one, last)
             {"type": "result", "ok": false, "code": "...", "message": "..."}

Security:
* The socket is created by systemd (``codeon-helper.socket``) as
  root:codeon-agent 0660, so only root and the agent can connect.
* The server additionally checks the peer's uid with SO_PEERCRED and
  rejects anyone but root and the configured agent user.
* Only operations in ``ops.OPERATIONS`` exist; arguments are validated there.
* Mutating operations on the same app are serialized by a per-app lock.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import struct
import threading
from collections.abc import Callable
from typing import Any

from .ops import HelperOpError, HelperOps

logger = logging.getLogger("codeon_agent.helper")
MAX_REQUEST = 1024 * 1024
READ_ONLY_OPS = {"capabilities", "app_state", "read_manifest", "static_check"}


class HelperError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


LineCallback = Callable[[str], None]


class HelperClient:
    """Talks to the root helper through its Unix socket."""

    def __init__(self, socket_path: str = "/run/codeon-helper.sock", timeout: float = 4 * 3600) -> None:
        self.socket_path = socket_path
        self.timeout = timeout

    def available(self) -> bool:
        return hasattr(socket, "AF_UNIX") and os.path.exists(self.socket_path)

    def call(self, op: str, args: dict[str, Any] | None = None, on_line: LineCallback | None = None) -> dict[str, Any]:
        if not hasattr(socket, "AF_UNIX"):
            raise HelperError("unsupported", "the privileged helper requires a POSIX system")
        request = json.dumps({"op": op, "args": args or {}}).encode() + b"\n"
        if len(request) > MAX_REQUEST:
            raise HelperError("too_large", "request too large")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self.timeout)
            try:
                sock.connect(self.socket_path)
            except OSError as exc:
                raise HelperError("unavailable", f"helper socket {self.socket_path} unavailable: {exc}") from exc
            sock.sendall(request)
            with sock.makefile("r", encoding="utf-8", errors="replace") as stream:
                for raw in stream:
                    try:
                        message = json.loads(raw)
                    except ValueError:
                        continue
                    if message.get("type") == "line":
                        if on_line is not None:
                            on_line(str(message.get("line", "")))
                    elif message.get("type") == "result":
                        if message.get("ok"):
                            return message.get("data") or {}
                        raise HelperError(str(message.get("code", "error")), str(message.get("message", "")))
        raise HelperError("protocol_error", "helper closed the connection without a result")


class LocalHelperClient:
    """Same interface, executing ``HelperOps`` in-process (tests, and the
    single-user development mode on non-Linux machines)."""

    def __init__(self, ops: HelperOps) -> None:
        self.ops = ops
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def available(self) -> bool:
        return True

    def call(self, op: str, args: dict[str, Any] | None = None, on_line: LineCallback | None = None) -> dict[str, Any]:
        args = dict(args or {})
        self.calls.append((op, {k: ("***" if k == "token" else v) for k, v in args.items()}))
        try:
            return self.ops.dispatch(op, args, on_line)
        except HelperOpError as exc:
            raise HelperError(exc.code, exc.message) from exc


# ----------------------------------------------------------------- server
def peer_uid(conn: socket.socket) -> int | None:
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None:
        return None
    creds = conn.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


class HelperServer:
    def __init__(self, ops: HelperOps, allowed_uids: set[int]) -> None:
        self.ops = ops
        self.allowed_uids = allowed_uids
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._stop = threading.Event()

    def _app_lock(self, app: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(app, threading.Lock())

    def handle(self, conn: socket.socket) -> None:
        with conn:
            uid = peer_uid(conn)
            send_lock = threading.Lock()

            def send(obj: dict[str, Any]) -> None:
                data = (json.dumps(obj) + "\n").encode()
                with send_lock:
                    conn.sendall(data)

            if uid is None or uid not in self.allowed_uids:
                logger.warning("helper: rejected connection from uid %s", uid)
                send({"type": "result", "ok": False, "code": "forbidden", "message": "caller not allowed"})
                return
            buffer = b""
            while b"\n" not in buffer:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buffer += chunk
                if len(buffer) > MAX_REQUEST:
                    send({"type": "result", "ok": False, "code": "too_large", "message": "request too large"})
                    return
            try:
                request = json.loads(buffer.split(b"\n", 1)[0])
                op, args = request["op"], request.get("args") or {}
                if not isinstance(op, str) or not isinstance(args, dict):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                send({"type": "result", "ok": False, "code": "bad_request", "message": "malformed request"})
                return
            logger.info("helper: op=%s app=%s uid=%s", op, args.get("app", "-"), uid)
            app = args.get("app") if isinstance(args.get("app"), str) else None
            lock = self._app_lock(app) if app and op not in READ_ONLY_OPS else None
            try:
                if lock:
                    lock.acquire()
                data = self.ops.dispatch(op, args, on_line=lambda line: send({"type": "line", "line": line}))
                send({"type": "result", "ok": True, "data": data})
            except HelperOpError as exc:
                send({"type": "result", "ok": False, "code": exc.code, "message": exc.message})
            except Exception:  # noqa: BLE001 - never leak tracebacks to the caller
                logger.exception("helper: op %s crashed", op)
                send({"type": "result", "ok": False, "code": "internal_error", "message": "helper operation failed"})
            finally:
                if lock:
                    lock.release()

    def serve(self, listener: socket.socket) -> None:
        listener.settimeout(1.0)
        while not self._stop.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                if self._stop.is_set():
                    return
                raise
            conn.settimeout(None)
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def stop(self) -> None:
        self._stop.set()


def listener_from_systemd_or_path(path: str) -> socket.socket:
    """Use the socket passed by systemd (LISTEN_FDS), else bind ``path`` (0660)."""
    if os.environ.get("LISTEN_PID") == str(os.getpid()) and int(os.environ.get("LISTEN_FDS", "0")) >= 1:
        return socket.socket(fileno=3)
    if os.path.exists(path):
        os.unlink(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o117)
    try:
        sock.bind(path)
    finally:
        os.umask(old_umask)
    sock.listen(16)
    return sock
