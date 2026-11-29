"""An adapter that holds geometry facts in memory.

It is the reference implementation of the adapter contract, the base for the
build123d adapter, and what the tests run the workspace against.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

from ..adapter import AdapterError
from ..geometry import norm, sub
from ..locks import ZONE_GAP_MM, box_zone, keepout_intrusions_by_box


def box_body(token: str, name: str, box: List[float]) -> Dict[str, Any]:
    """A rectangular body with its six planar faces."""
    x0, y0, z0, x1, y1, z1 = box
    size = [x1 - x0, y1 - y0, z1 - z0]
    centre = [(x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2]
    faces = []
    for axis in range(3):
        for sign, value in ((-1, box[axis]), (1, box[axis + 3])):
            normal = [0.0, 0.0, 0.0]
            normal[axis] = float(sign)
            point = list(centre)
            point[axis] = value
            face_box = list(box)
            face_box[axis] = face_box[axis + 3] = value
            others = [size[i] for i in range(3) if i != axis]
            faces.append({"token": f"{token}/f{axis}{'+' if sign > 0 else '-'}", "type": "plane", "normal": normal,
                          "point_mm": point, "centroid_mm": point, "bbox_mm": face_box,
                          "area_mm2": others[0] * others[1]})
    return {"token": token, "name": name, "component": "root", "bbox_mm": list(box),
            "volume_mm3": size[0] * size[1] * size[2],
            "area_mm2": 2 * (size[0] * size[1] + size[1] * size[2] + size[0] * size[2]), "faces": faces}


class MemoryAdapter:
    def __init__(self, bodies: Optional[List[Dict[str, Any]]] = None, document: str = "untitled", project_id: str = "memory"):
        self.model: List[Dict[str, Any]] = bodies or []
        self.document = document
        self.project_id = project_id
        self.is_working_copy = False
        self.extra: Dict[str, Dict[str, Any]] = {}  # other entities by token (sketches, curves)
        self.sketches: Dict[str, Dict[str, Any]] = {}
        self.params: List[Dict[str, Any]] = []
        self.selection: List[str] = []
        self.whole_body = False
        self.highlighted: List[str] = []
        self.highlight_zones: List[Dict[str, Any]] = []
        self.overlay: List[Dict[str, Any]] = []
        self.flags: List[Dict[str, Any]] = []
        self.panel_events: List[str] = []
        self._records: Dict[str, Dict[str, Any]] = {}

    # --- entities

    def _entities(self) -> Dict[str, Dict[str, Any]]:
        found = dict(self.extra)
        for body in self.model:
            found[body["token"]] = {k: v for k, v in body.items() if k != "faces"}
            found[body["token"]].setdefault("type", "body")
            for face in body.get("faces", []):
                found[face["token"]] = dict(face, body=body.get("name"))
        return found

    def status(self) -> Dict[str, Any]:
        return {"adapter": "memory", "document": self.document, "project_id": self.project_id,
                "has_design": True, "is_working_copy": self.is_working_copy}

    def describe(self, tokens: List[str]) -> List[Dict[str, Any]]:
        entities = self._entities()
        return [dict(entities[t], token=t) for t in tokens if t in entities]

    def get_selection(self) -> Dict[str, Any]:
        if self.whole_body:  # as in Fusion, a picked face stands for its whole body
            body_of = {face["token"]: body["token"] for body in self.model for face in body.get("faces", [])}
            self.selection = list(dict.fromkeys(body_of.get(t, t) for t in self.selection))
        items = self.describe(self.selection)
        return {"document": self.document, "units": "mm", "count": len(items), "items": items, "whole_body": self.whole_body}

    # Picking whole bodies (panel only).
    def pick_whole_bodies(self, on: bool) -> Dict[str, Any]:
        self.whole_body = bool(on)
        return {"whole_body": self.whole_body}

    def clear_selection(self) -> Dict[str, Any]:
        self.selection = []
        return {"cleared": True}

    def highlight(self, tokens: List[str], rgb: Optional[List[int]] = None,
                  zones: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        entities = self._entities()
        self.highlighted = [t for t in tokens if t in entities]
        self.highlight_rgb = rgb
        self.highlight_zones = list(zones or [])
        return {"highlighted": len(self.highlighted) + len(self.highlight_zones), "missing": [t for t in tokens if t not in entities]}

    def clear_highlight(self) -> Dict[str, Any]:
        self.highlighted = []
        return {"cleared": True}

    # --- records

    def list_records(self) -> List[Dict[str, Any]]:
        entities = self._entities()
        found = []
        for stored in self._records.values():
            tokens = [t for t in stored["tokens"] if t in entities]
            if stored["tokens"] and not tokens:
                continue  # like CAD attributes, a record goes when its geometry goes
            record = copy.deepcopy(stored["record"])
            record["tokens"] = tokens
            record["entities"] = [{k: v for k, v in (("token", t), ("type", entities[t].get("type")), ("name", entities[t].get("name")),
                                                     ("body", entities[t].get("body"))) if v is not None} for t in tokens]
            found.append(record)
        return found

    def put_record(self, record: Dict[str, Any], tokens: List[str]) -> Dict[str, Any]:
        self._records[record["id"]] = {"record": copy.deepcopy(record), "tokens": list(tokens)}
        return {"id": record["id"]}

    def delete_record(self, record_id: str) -> Dict[str, Any]:
        return {"deleted": self._records.pop(record_id, None) is not None}

    def records_on(self, tokens: List[str]) -> List[Dict[str, Any]]:
        """The records stored on each entity, and on the body it is part of (panel only)."""
        entities = self._entities()
        body_of = {face["token"]: body["token"] for body in self.model for face in body.get("faces", [])}

        def stored_on(token: str) -> List[Dict[str, Any]]:
            return [copy.deepcopy(s["record"]) for s in self._records.values() if token in s["tokens"]]

        return [{"token": t, "records": stored_on(t), "body_records": stored_on(body_of[t]) if t in body_of else []}
                for t in tokens if t in entities]

    # --- geometry

    def snapshot(self, tokens: List[str]) -> Dict[str, Any]:
        entities = self._entities()
        return {t: ({k: v for k, v in entities[t].items() if k != "token"} if t in entities else None) for t in tokens}

    def bodies(self, detail: bool = False) -> List[Dict[str, Any]]:
        bodies = copy.deepcopy(self.model)
        if not detail:
            for body in bodies:
                body.pop("faces", None)
        return bodies

    def measure(self, token_a: str, token_b: str) -> Dict[str, Any]:
        entities = self._entities()
        try:
            a, b = entities[token_a], entities[token_b]
        except KeyError:
            raise AdapterError("not_found", "One of the entities no longer exists.") from None

        def centre(e):
            box = e.get("bbox_mm")
            return e.get("centroid_mm") or ([(box[i] + box[i + 3]) / 2 for i in range(3)] if box else [0, 0, 0])

        return {"distance_mm": round(norm(sub(centre(a), centre(b))), 4), "angle_deg": None,
                "method": "between centres (approximate)"}

    def parameters(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(self.params)

    def timeline(self) -> List[Dict[str, Any]]:
        return []

    def interference(self) -> List[Dict[str, Any]]:
        return []

    def keepout_zone(self, token: str, clear_mm: float) -> Dict[str, Any]:
        """The space in front of a flat, axis-aligned face (the only kind this adapter models)."""
        face = self._entities().get(token)
        if face is None:
            raise AdapterError("not_found", "That geometry no longer exists.")
        normal, box = face.get("normal"), face.get("bbox_mm")
        if face.get("type") != "plane" or not normal or not box:
            raise AdapterError("unsupported", "This adapter makes keep-out zones from flat faces only.")
        axis = max(range(3), key=lambda i: abs(normal[i]))
        sign = 1.0 if normal[axis] > 0 else -1.0
        zone = list(box)
        near, far = box[axis] + sign * ZONE_GAP_MM, box[axis] + sign * (ZONE_GAP_MM + float(clear_mm))
        zone[axis], zone[axis + 3] = min(near, far), max(near, far)
        return box_zone(zone)

    def keepout_intrusions(self, specs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return keepout_intrusions_by_box(specs, self.model)

    # --- documents

    def start_revision(self) -> Dict[str, Any]:
        self.is_working_copy = True
        return {"document": self.document, "original": self.document, "is_working_copy": True}

    def export_step(self, path: str) -> Dict[str, Any]:
        raise AdapterError("unsupported", "This adapter cannot export STEP.")

    def import_step(self, path: str, name: str) -> Dict[str, Any]:
        raise AdapterError("unsupported", "This adapter cannot import STEP.")

    def insert_reference_box(self, name: str, size_mm: List[float]) -> Dict[str, Any]:
        token = f"ref{len(self.model)}"
        self.model.append(box_body(token, name, [0, 0, 0, *size_mm]))
        return {"tokens": [token], "name": name}

    def sketch_brief(self, token: str) -> Dict[str, Any]:
        if token not in self.sketches:
            raise AdapterError("not_found", "That is not a sketch.")
        return copy.deepcopy(self.sketches[token])

    # --- display

    def set_overlay(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        self.overlay = items
        return {"drawn": len(items)}

    def show_flags(self, flags: List[Dict[str, Any]]) -> Dict[str, Any]:
        self.flags = copy.deepcopy(flags)
        return {"shown": len(self.flags)}

    def show_stress_map(self, path: str) -> Dict[str, Any]:
        return {"shown": False, "reason": "This adapter has no display."}

    def notify_panel(self, event: str) -> Dict[str, Any]:
        self.panel_events.append(event)
        return {"ok": True}
