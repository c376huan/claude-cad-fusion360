"""Where Claude CAD keeps per-user local state (never inside the repo).

The Fusion add-in cannot import this package, so it carries an identical copy
of ``state_dir`` in ``addin/ClaudeCAD/lib/bridge.py``. A test keeps the two in
step.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

STATE_DIR_ENV = "CLAUDE_CAD_STATE_DIR"
BRIDGE_FILE_NAME = "bridge.json"


def state_dir() -> Path:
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


def bridge_file() -> Path:
    return state_dir() / BRIDGE_FILE_NAME
