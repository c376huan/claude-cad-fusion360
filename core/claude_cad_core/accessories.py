"""Accessory library (design section 12).

Every value keeps every source it was ever given. The value that is used is
chosen by trust, not by date:

  measured by the TPM  >  manufacturer CAD  >  datasheet  >  mentioned in chat

A measured value always wins. Datasheet and chat values are unconfirmed until
the TPM approves them. Community entries ship in the repo (``library/``);
anything the user adds or measures is written to their local state folder
only, layered on top.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .paths import state_dir
from .store import now, read_json, safe_name, write_json

SOURCES = ["measured", "manufacturer_cad", "datasheet", "chat"]
SOURCE_ICONS = {"measured": "📏", "manufacturer_cad": "📦", "datasheet": "📄", "chat": "💬"}
TRUSTED_WITHOUT_APPROVAL = {"measured", "manufacturer_cad"}
GROUPS = ("dimensions", "specs")


class AccessoryError(Exception):
    pass


def community_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "library" / "accessories"


def effective(entries: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The entry to use: best source first, newest within a source."""
    usable = [e for e in entries if e.get("source") in SOURCES and e.get("value") is not None]
    if not usable:
        return None
    best = min(usable, key=lambda e: (SOURCES.index(e["source"]), _newest_first(e)))
    chosen = dict(best)
    chosen["confirmed"] = best["source"] in TRUSTED_WITHOUT_APPROVAL or bool(best.get("approved"))
    chosen["icon"] = SOURCE_ICONS[best["source"]]
    return chosen


def _newest_first(entry: Dict[str, Any]) -> str:
    # ISO timestamps sort as text; invert so newer sorts first.
    stamp = entry.get("updated", "")
    return "".join(chr(255 - ord(c)) if ord(c) < 256 else c for c in stamp)


class AccessoryLibrary:
    def __init__(self, local_dir: Optional[Path] = None, community: Optional[Path] = None):
        self.local_dir = Path(local_dir) if local_dir else state_dir() / "accessories"
        self.community = Path(community) if community else community_dir()

    def _load(self, folder: Path, accessory_id: str) -> Optional[Dict[str, Any]]:
        return read_json(folder / f"{safe_name(accessory_id)}.json")

    def _ids(self) -> List[str]:
        ids = set()
        for folder in (self.community, self.local_dir):
            if folder.is_dir():
                ids.update(p.stem for p in folder.glob("*.json"))
        return sorted(ids)

    def get(self, accessory_id: str) -> Dict[str, Any]:
        base = self._load(self.community, accessory_id)
        local = self._load(self.local_dir, accessory_id)
        if base is None and local is None:
            raise AccessoryError(f"No accessory with id '{accessory_id}'.")
        merged: Dict[str, Any] = dict(base or {})
        merged["origin"] = "community" if base else "local"
        for key, value in (local or {}).items():
            if key in GROUPS:
                continue
            merged[key] = value
        for group in GROUPS:
            values: Dict[str, List[Dict[str, Any]]] = {}
            for source in (base or {}, local or {}):
                for name, entries in (source.get(group) or {}).items():
                    values.setdefault(name, []).extend(entries)
            merged[group] = values
        merged["id"] = safe_name(accessory_id)
        merged.setdefault("name", accessory_id)
        for key in ("keepouts", "interfaces", "used_in"):
            merged.setdefault(key, [])
        return merged

    def view(self, accessory_id: str) -> Dict[str, Any]:
        """The accessory with the value in use picked out for each field."""
        accessory = self.get(accessory_id)
        for group in GROUPS:
            accessory[group] = {
                name: {"use": effective(entries), "all": entries}
                for name, entries in accessory[group].items()
            }
        unconfirmed = [
            f"{group}.{name}"
            for group in GROUPS
            for name, value in accessory[group].items()
            if value["use"] and not value["use"]["confirmed"]
        ]
        accessory["unconfirmed"] = unconfirmed
        return accessory

    def list(self, query: str = "") -> List[Dict[str, Any]]:
        needle = query.lower().strip()
        found = []
        for accessory_id in self._ids():
            accessory = self.get(accessory_id)
            text = " ".join(str(accessory.get(k, "")) for k in ("id", "name", "category", "description")).lower()
            if needle and needle not in text:
                continue
            found.append(
                {
                    "id": accessory["id"],
                    "name": accessory["name"],
                    "category": accessory.get("category", ""),
                    "origin": accessory["origin"],
                    "envelope_mm": self.envelope(accessory),
                }
            )
        return found

    def value(self, accessory: Dict[str, Any], group: str, name: str) -> Optional[float]:
        entry = effective((accessory.get(group) or {}).get(name, []))
        return entry["value"] if entry else None

    def envelope(self, accessory: Dict[str, Any]) -> Optional[List[float]]:
        size = [self.value(accessory, "dimensions", k) for k in ("length", "width", "height")]
        return size if all(isinstance(v, (int, float)) for v in size) else None

    def _local(self, accessory_id: str) -> Dict[str, Any]:
        return self._load(self.local_dir, accessory_id) or {}

    def _save_local(self, accessory_id: str, data: Dict[str, Any]) -> None:
        write_json(self.local_dir / f"{safe_name(accessory_id)}.json", data)

    def save(self, accessory_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
        """Create or update descriptive fields (not values; use set_value)."""
        allowed = ("name", "category", "description", "keepouts", "interfaces", "hole_pattern", "model")
        local = self._local(accessory_id)
        local.update({k: v for k, v in fields.items() if k in allowed and v is not None})
        self._save_local(accessory_id, local)
        return self.get(accessory_id)

    def set_value(
        self,
        accessory_id: str,
        group: str,
        name: str,
        value: float,
        unit: str,
        source: str,
        source_ref: str = "",
        actor: str = "claude",
    ) -> Dict[str, Any]:
        if group not in GROUPS:
            raise AccessoryError(f"Group must be one of {GROUPS}.")
        if source not in SOURCES:
            raise AccessoryError(f"Source must be one of {SOURCES}.")
        if source == "measured" and actor != "tpm":
            raise AccessoryError(
                "Only the TPM can record a measured value (in the Accessories tab). "
                "Save it with source 'chat' and they can confirm it there."
            )
        local = self._local(accessory_id)
        entries = local.setdefault(group, {}).setdefault(name, [])
        entries.append(
            {
                "value": value,
                "unit": unit,
                "source": source,
                "source_ref": source_ref,
                "approved": False,
                "by": actor,
                "updated": now(),
            }
        )
        self._save_local(accessory_id, local)
        return effective(self.get(accessory_id)[group][name])  # type: ignore[return-value]

    def approve(self, accessory_id: str, group: str, name: str, as_measured: bool = False) -> Dict[str, Any]:
        """TPM only: approve the value in use, or confirm it as their own measurement."""
        current = effective(self.get(accessory_id)[group].get(name, []))
        if current is None:
            raise AccessoryError("No value to approve.")
        local = self._local(accessory_id)
        entries = local.setdefault(group, {}).setdefault(name, [])
        entry = {k: current[k] for k in ("value", "unit", "source", "source_ref") if k in current}
        entry.update({"approved": True, "by": "tpm", "updated": now()})
        if as_measured:
            entry["source"] = "measured"
        entries.append(entry)
        self._save_local(accessory_id, local)
        return effective(self.get(accessory_id)[group][name])  # type: ignore[return-value]

    def add_used_in(self, accessory_id: str, document: str) -> None:
        local = self._local(accessory_id)
        used = local.setdefault("used_in", [])
        if document and document not in used:
            used.append(document)
            self._save_local(accessory_id, local)
