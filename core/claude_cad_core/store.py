"""Local JSON storage in the per-user state folder (never inside the repo).

Used for things that are per user or per project rather than attached to
geometry: hardware profiles, project rules, the decision log, edit sessions,
review state, the inbox.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .paths import state_dir


def new_id() -> str:
    return uuid.uuid4().hex[:10]


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(text)).strip("-.")[:80] or "unnamed"


class ProjectStore:
    """One folder of JSON files per project."""

    def __init__(self, project_id: str, root: Optional[Path] = None):
        self.dir = (Path(root) if root else state_dir()) / "projects" / safe_name(project_id)

    def get(self, name: str, default: Any = None) -> Any:
        return read_json(self.dir / f"{safe_name(name)}.json", default)

    def set(self, name: str, value: Any) -> None:
        write_json(self.dir / f"{safe_name(name)}.json", value)

    def update(self, name: str, default: Any, change: Callable[[Any], Any]) -> Any:
        value = self.get(name, default)
        result = change(value)
        value = value if result is None else result
        self.set(name, value)
        return value

    def append(self, name: str, item: Any) -> Any:
        self.update(name, [], lambda items: items + [item])
        return item
