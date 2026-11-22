"""Local socket bridge between the Fusion add-in and the Claude CAD MCP server.

Standard library only, with no Fusion imports, so it can be tested outside
Fusion. The add-in is the listening side:

- binds 127.0.0.1 on a random port (never any other interface)
- creates a fresh random token per session
- writes {port, token} to bridge.json in the per-user state folder, readable
  by the owner only, and removes it on stop

Wire format: one JSON object per line.
  request:  {"id": ..., "token": "...", "method": "...", "params": {...}}
  response: {"id": ..., "ok": true, "result": ...}
            {"id": ..., "ok": false, "error": {"code": "...", "message": "..."}}

The token is never logged and never echoed back.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Optional

PROTOCOL_VERSION = 1
STATE_DIR_ENV = "CLAUDE_CAD_STATE_DIR"
BRIDGE_FILE_NAME = "bridge.json"
MAX_LINE_BYTES = 1_000_000
IDLE_TIMEOUT_S = 300.0

Dispatch = Callable[[str, dict], Any]


class BridgeError(Exception):
    """An error that is safe to report to the caller."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def state_dir() -> Path:
    # Keep identical to claude_cad_core.paths.state_dir.
    override = os.environ.get(STATE_DIR_ENV)
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "ClaudeCAD"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "ClaudeCAD"
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "claude-cad"


def _write_private(path: Path, text: str) -> None:
    """Write a file that only the current user can read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class BridgeServer:
    def __init__(self, dispatch: Dispatch, state_directory: Optional[Path] = None):
        self._dispatch = dispatch
        self._state_dir = Path(state_directory) if state_directory else state_dir()
        self._token = ""
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stopping = threading.Event()
        self._conns: set = set()
        self._conns_lock = threading.Lock()
        self.port = 0

    @property
    def bridge_file(self) -> Path:
        return self._state_dir / BRIDGE_FILE_NAME

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stopping.clear()
        self._token = secrets.token_urlsafe(32)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.listen(8)
            self.port = sock.getsockname()[1]
            _write_private(
                self.bridge_file,
                json.dumps(
                    {
                        "protocol": PROTOCOL_VERSION,
                        "host": "127.0.0.1",
                        "port": self.port,
                        "token": self._token,
                        "pid": os.getpid(),
                    }
                ),
            )
        except BaseException:
            sock.close()
            raise
        self._sock = sock
        self._thread = threading.Thread(
            target=self._accept_loop, name="claude-cad-bridge", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        with self._conns_lock:
            conns = list(self._conns)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        try:
            self.bridge_file.unlink()
        except OSError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._token = ""

    def _accept_loop(self) -> None:
        sock = self._sock
        while not self._stopping.is_set() and sock is not None:
            try:
                conn, _addr = sock.accept()
            except OSError:
                break
            threading.Thread(
                target=self._serve, args=(conn,), name="claude-cad-conn", daemon=True
            ).start()

    def _serve(self, conn: socket.socket) -> None:
        with self._conns_lock:
            self._conns.add(conn)
        try:
            conn.settimeout(IDLE_TIMEOUT_S)
            reader = conn.makefile("rb")
            while not self._stopping.is_set():
                line = reader.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_LINE_BYTES:
                    self._send(conn, None, error=("too_large", "Request too large."))
                    break
                response = self._handle_line(line)
                conn.sendall(response)
        except OSError:
            pass
        finally:
            with self._conns_lock:
                self._conns.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _send(self, conn: socket.socket, request_id: Any, error: tuple) -> None:
        try:
            conn.sendall(_encode(request_id, error=error))
        except OSError:
            pass

    def _handle_line(self, line: bytes) -> bytes:
        try:
            request = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _encode(None, error=("bad_request", "Request was not valid JSON."))
        if not isinstance(request, dict):
            return _encode(None, error=("bad_request", "Request must be an object."))

        request_id = request.get("id")
        token = request.get("token")
        if not isinstance(token, str) or not hmac.compare_digest(
            token.encode("utf-8"), self._token.encode("utf-8")
        ):
            return _encode(request_id, error=("unauthorized", "Bad session token."))

        method = request.get("method")
        params = request.get("params") or {}
        if not isinstance(method, str) or not isinstance(params, dict):
            return _encode(request_id, error=("bad_request", "Bad method or params."))

        try:
            result = self._dispatch(method, params)
        except BridgeError as exc:
            return _encode(request_id, error=(exc.code, exc.message))
        except Exception as exc:  # noqa: BLE001 - never let a handler kill the bridge
            return _encode(
                request_id, error=("internal", f"{type(exc).__name__} in add-in handler.")
            )
        try:
            return _encode(request_id, result=result)
        except (TypeError, ValueError):
            return _encode(request_id, error=("internal", "Result was not serialisable."))


def _encode(request_id: Any, result: Any = None, error: Optional[tuple] = None) -> bytes:
    if error is not None:
        body = {"id": request_id, "ok": False, "error": {"code": error[0], "message": error[1]}}
    else:
        body = {"id": request_id, "ok": True, "result": result}
    return (json.dumps(body) + "\n").encode("utf-8")
