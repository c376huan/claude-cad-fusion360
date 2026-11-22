"""build123d adapter: run the workspace on a STEP file or a build123d shape.

No CAD application is needed, so locks, keepouts, checks and region detection
can run headless (in a script or in CI). Needs the optional ``build123d``
extra.

build123d has no persistent entity ids, so a token is a hash of the entity's
shape. An untouched face keeps its token; a face that changed gets a new one,
which the lock check reports as the locked face being gone. Records are kept
in a JSON file beside the model, since there are no attributes to hold them.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..adapter import AdapterError
from ..locks import keepout_intrusions_by_box
from ..store import read_json, write_json
from .memory import MemoryAdapter

_TYPES = {"PLANE": "plane", "CYLINDER": "cylinder", "CONE": "cone", "SPHERE": "sphere", "TORUS": "torus"}


def _b3d():
    try:
        import build123d
    except Exception as exc:  # noqa: BLE001
        raise AdapterError("unavailable", f"The build123d adapter needs the optional 'build123d' extra ({type(exc).__name__}).") from None
    return build123d


def _vec(v) -> List[float]:
    return [round(float(v.X), 5), round(float(v.Y), 5), round(float(v.Z), 5)]


def _box(shape) -> List[float]:
    box = shape.bounding_box()
    return _vec(box.min) + _vec(box.max)


def _token(prefix: str, facts: Dict[str, Any]) -> str:
    rounded = json.dumps({k: _round(v) for k, v in sorted(facts.items())}, sort_keys=True)
    return prefix + hashlib.sha1(rounded.encode()).hexdigest()[:12]


def _round(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 3) + 0.0
    if isinstance(value, list):
        return [_round(v) for v in value]
    return value


def _common_volume(a: Any, b: Any) -> float:
    """Volume shared by two shapes. intersect() may return one shape, a list, or None."""
    try:
        common = a.intersect(b)
    except Exception:  # noqa: BLE001
        return 0.0
    if common is None:
        return 0.0
    parts = common if isinstance(common, (list, tuple)) else [common]
    return float(sum(getattr(part, "volume", 0.0) or 0.0 for part in parts))


class Build123dAdapter(MemoryAdapter):
    def __init__(self, shape: Any = None, step_path: Optional[str] = None, records_path: Optional[str] = None,
                 document: str = "", project_id: str = ""):
        name = document or (Path(step_path).stem if step_path else "build123d")
        super().__init__([], document=name, project_id=project_id or name)
        self._records_path = Path(records_path) if records_path else (Path(step_path).with_suffix(".claudecad.json") if step_path else None)
        if self._records_path:
            self._records = read_json(self._records_path, {}) or {}
        self._shapes: Dict[str, Any] = {}
        self.is_working_copy = True  # a script or STEP file is never the user's live original
        if step_path:
            shape = _b3d().import_step(str(step_path))
        if shape is not None:
            self.load(shape)

    def load(self, shape: Any) -> None:
        """Read (or re-read after an edit) the geometry facts from a build123d shape."""
        self._shape = shape
        self.model, self._shapes = [], {}
        for solid in shape.solids():
            faces = [self._face(face) for face in solid.faces()]
            facts = {"bbox_mm": _box(solid), "volume_mm3": float(solid.volume), "area_mm2": float(solid.area),
                     "centroid_mm": _vec(solid.center())}
            token = _token("b_", facts)
            self._shapes[token] = solid
            self.model.append({"token": token, "name": f"Solid {len(self.model) + 1}", "component": "root", "faces": faces, **facts})

    def _face(self, face: Any) -> Dict[str, Any]:
        kind = _TYPES.get(getattr(face.geom_type, "name", str(face.geom_type)), "other")
        centre = face.center()
        facts: Dict[str, Any] = {"type": kind, "area_mm2": float(face.area), "bbox_mm": _box(face), "centroid_mm": _vec(centre)}
        try:
            if kind == "plane":
                facts["normal"] = _vec(face.normal_at(centre))
                facts["point_mm"] = _vec(centre)
            elif kind == "cylinder":
                axis = face.axis_of_rotation
                facts["radius_mm"] = round(float(face.radius), 5)
                facts["axis"] = _vec(axis.direction)
                facts["origin_mm"] = _vec(axis.position)
                on_face = face.position_at(0.5, 0.5)
                normal = face.normal_at(on_face)
                radial = on_face - axis.position
                radial = radial - axis.direction * radial.dot(axis.direction)
                facts["convex"] = bool(normal.dot(radial) > 0)
        except Exception:  # noqa: BLE001 - keep the basic facts if a detail is unavailable
            pass
        token = _token("f_", facts)
        self._shapes[token] = face
        return {"token": token, **facts}

    def status(self) -> Dict[str, Any]:
        return dict(super().status(), adapter="build123d")

    def put_record(self, record: Dict[str, Any], tokens: List[str]) -> Dict[str, Any]:
        result = super().put_record(record, tokens)
        self._persist()
        return result

    def delete_record(self, record_id: str) -> Dict[str, Any]:
        result = super().delete_record(record_id)
        self._persist()
        return result

    def _persist(self) -> None:
        if self._records_path:
            write_json(self._records_path, self._records)

    def measure(self, token_a: str, token_b: str) -> Dict[str, Any]:
        try:
            a, b = self._shapes[token_a], self._shapes[token_b]
        except KeyError:
            raise AdapterError("not_found", "One of the entities no longer exists.") from None
        return {"distance_mm": round(float(a.distance_to(b)), 4), "angle_deg": None, "method": "minimum distance"}

    def interference(self) -> List[Dict[str, Any]]:
        found = []
        for i, first in enumerate(self.model):
            for second in self.model[i + 1:]:
                volume = _common_volume(self._shapes[first["token"]], self._shapes[second["token"]])
                if volume > 1e-6:
                    found.append({"a": first["token"], "b": second["token"], "a_name": first["name"],
                                  "b_name": second["name"], "volume_mm3": round(volume, 3)})
        return found

    def keepout_intrusions(self, specs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        b3d = _b3d()
        found = []
        for spec in specs:
            x0, y0, z0, x1, y1, z1 = spec["box_mm"]
            try:
                tool = b3d.Pos((x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2) * b3d.Box(x1 - x0, y1 - y0, z1 - z0)
            except Exception:  # noqa: BLE001
                return keepout_intrusions_by_box(specs, self.model)
            for body in self.model:
                if body["token"] in spec.get("exempt", []):
                    continue
                volume = _common_volume(self._shapes[body["token"]], tool)
                if volume > 1e-6:
                    found.append({"id": spec["id"], "body_token": body["token"], "body_name": body["name"],
                                  "volume_mm3": round(volume, 3), "method": "solid intersection"})
        return found

    def export_step(self, path: str) -> Dict[str, Any]:
        _b3d().export_step(self._shape, str(path))
        return {"path": str(path), "bodies": len(self.model)}

    def insert_reference_box(self, name: str, size_mm: List[float]) -> Dict[str, Any]:
        raise AdapterError("unsupported", "Add reference bodies in the build123d script, then call load() again.")
