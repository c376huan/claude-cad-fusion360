"""Client for the add-in's local bridge (see addin/ClaudeCAD/lib/bridge.py).

Reads the port and session token from bridge.json in the per-user state
folder. The token is only ever sent to 127.0.0.1 and is never logged, put in
an error message, or returned to the model.
"""

from __future__ import annotations

import itertools
import json
import socket
from pathlib import Path
from typing import Any, Optional

from claude_cad_core import PROTOCOL_VERSION
from claude_cad_core.paths import bridge_file

MAX_LINE_BYTES = 4_000_000
_ids = itertools.count(1)


class BridgeUnavailable(Exception):
    """The add-in is not reachable. The message is safe to show."""


class BridgeCallError(Exception):
    """The add-in answered with an error. The message is safe to show."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


_NOT_RUNNING = (
    "The Claude CAD add-in is not running. In Fusion, open Utilities > Add-Ins, "
    "run 'ClaudeCAD', then try again."
)


def _read_bridge_info(path: Path) -> dict:
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise BridgeUnavailable(_NOT_RUNNING) from None
    except (OSError, ValueError):
        raise BridgeUnavailable("The add-in's bridge file could not be read.") from None
    if (
        not isinstance(info, dict)
        or not isinstance(info.get("port"), int)
        or not isinstance(info.get("token"), str)
    ):
        raise BridgeUnavailable("The add-in's bridge file is malformed.")
    if info.get("protocol") != PROTOCOL_VERSION:
        raise BridgeUnavailable(
            "The add-in and the MCP server use different bridge protocol versions. "
            "Update both to the same release."
        )
    return info


def call(
    method: str,
    params: Optional[dict] = None,
    *,
    timeout: float = 20.0,
    path: Optional[Path] = None,
) -> Any:
    info = _read_bridge_info(path or bridge_file())
    request_id = next(_ids)
    request = {
        "id": request_id,
        "token": info["token"],
        "method": method,
        "params": params or {},
    }
    try:
        # Always loopback: the host in the file is ignored on purpose.
        with socket.create_connection(("127.0.0.1", info["port"]), timeout=timeout) as sock:
            sock.sendall((json.dumps(request) + "\n").encode("utf-8"))
            line = sock.makefile("rb").readline(MAX_LINE_BYTES + 1)
    except ConnectionRefusedError:
        raise BridgeUnavailable(_NOT_RUNNING) from None
    except (socket.timeout, TimeoutError):
        raise BridgeUnavailable("Fusion did not answer in time. It may be busy.") from None
    except OSError:
        raise BridgeUnavailable("Could not reach the Claude CAD add-in.") from None

    if not line or len(line) > MAX_LINE_BYTES:
        raise BridgeUnavailable("The add-in closed the connection or sent too much data.")
    try:
        response = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BridgeUnavailable("The add-in sent an unreadable response.") from None
    if not isinstance(response, dict) or response.get("id") != request_id:
        raise BridgeUnavailable("The add-in sent an unexpected response.")
    if not response.get("ok"):
        error = response.get("error") or {}
        raise BridgeCallError(
            str(error.get("code", "error")), str(error.get("message", "Add-in error."))
        )
    return response.get("result")
