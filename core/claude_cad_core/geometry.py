"""Pure geometry helpers on fingerprints and bounding boxes (millimetres)."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence

TOL_MM = 1e-3
IGNORED_KEYS = {"token", "name", "component", "body"}

Box = Sequence[float]  # [minx, miny, minz, maxx, maxy, maxz]


def dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def sub(a: Sequence[float], b: Sequence[float]) -> List[float]:
    return [x - y for x, y in zip(a, b)]


def norm(a: Sequence[float]) -> float:
    return math.sqrt(dot(a, a))


def cross(a: Sequence[float], b: Sequence[float]) -> List[float]:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def bbox_size(box: Box) -> List[float]:
    return [box[3] - box[0], box[4] - box[1], box[5] - box[2]]


def bbox_union(boxes: Sequence[Box]) -> Optional[List[float]]:
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return [min(b[i] for b in boxes) for i in range(3)] + [max(b[i] for b in boxes) for i in range(3, 6)]


def bbox_overlap(a: Box, b: Box, grow: float = 0.0) -> List[float]:
    """Overlap extent per axis (negative when apart)."""
    return [min(a[i + 3], b[i + 3]) - max(a[i], b[i]) + grow for i in range(3)]


def bbox_intersects(a: Box, b: Box, tol: float = TOL_MM) -> bool:
    return all(extent > tol for extent in bbox_overlap(a, b))


def bbox_overlap_volume(a: Box, b: Box) -> float:
    extents = bbox_overlap(a, b)
    return extents[0] * extents[1] * extents[2] if all(e > 0 for e in extents) else 0.0


def _differs(a: Any, b: Any, tol: float) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a != b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) > tol + 1e-6 * max(abs(a), abs(b))
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) != len(b) or any(_differs(x, y, tol) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return bool(fingerprint_diff(a, b, tol))
    return a != b


def fingerprint_diff(before: Dict[str, Any], after: Dict[str, Any], tol: float = TOL_MM) -> List[str]:
    """Names of the fields that changed between two fingerprints."""
    changed = []
    for key in sorted(set(before) | set(after)):
        if key in IGNORED_KEYS:
            continue
        if key not in before or key not in after or _differs(before[key], after[key], tol):
            changed.append(key)
    return changed


def diff_bodies(baseline: List[Dict[str, Any]], current: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Before/after comparison of two ``bodies(detail=True)`` results."""
    old = {b["token"]: b for b in baseline}
    new = {b["token"]: b for b in current}
    result: Dict[str, Any] = {
        "bodies_added": [{"token": t, "name": new[t].get("name")} for t in new if t not in old],
        "bodies_removed": [{"token": t, "name": old[t].get("name")} for t in old if t not in new],
        "bodies_changed": [],
    }
    for token in old:
        if token not in new:
            continue
        before, after = old[token], new[token]
        old_faces = {f["token"]: f for f in before.get("faces", [])}
        new_faces = {f["token"]: f for f in after.get("faces", [])}
        faces_changed = [t for t in old_faces if t in new_faces and fingerprint_diff(old_faces[t], new_faces[t])]
        entry = {
            "token": token,
            "name": after.get("name"),
            "fields": [k for k in fingerprint_diff(before, after) if k != "faces"],
            "faces_added": [t for t in new_faces if t not in old_faces],
            "faces_removed": [t for t in old_faces if t not in new_faces],
            "faces_changed": faces_changed,
        }
        if before.get("volume_mm3") is not None and after.get("volume_mm3") is not None:
            entry["volume_change_mm3"] = round(after["volume_mm3"] - before["volume_mm3"], 3)
        if entry["fields"] or entry["faces_added"] or entry["faces_removed"] or faces_changed:
            result["bodies_changed"].append(entry)
    result["changed_tokens"] = sorted(
        {t for b in result["bodies_changed"] for t in b["faces_added"] + b["faces_changed"]}
        | {b["token"] for b in result["bodies_added"]}
    )
    result["unchanged"] = not (result["bodies_added"] or result["bodies_removed"] or result["bodies_changed"])
    return result


def _planar(faces: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [f for f in faces if f.get("type") == "plane" and f.get("normal") and f.get("point_mm") and f.get("bbox_mm")]


def _facing_pairs(faces: List[Dict[str, Any]], limit: int = 400):
    """Pairs of parallel planar faces with opposite normals whose extents overlap.

    Yields (face_a, face_b, signed): signed < 0 means material lies between
    them (a wall of thickness -signed); signed > 0 means a gap (slot or pocket).
    """
    planar = _planar(faces)[:limit]
    for i, a in enumerate(planar):
        for b in planar[i + 1:]:
            if dot(a["normal"], b["normal"]) > -0.999:
                continue
            signed = dot(sub(b["point_mm"], a["point_mm"]), a["normal"])
            if abs(signed) < TOL_MM:
                continue
            overlap = bbox_overlap(a["bbox_mm"], b["bbox_mm"])
            axis = max(range(3), key=lambda k: abs(a["normal"][k]))
            if all(overlap[k] > TOL_MM for k in range(3) if k != axis):
                yield a, b, signed


def thin_walls(faces: List[Dict[str, Any]], min_wall_mm: float) -> List[Dict[str, Any]]:
    walls = []
    for a, b, signed in _facing_pairs(faces):
        if signed < 0 and -signed < min_wall_mm - TOL_MM:
            walls.append({"tokens": [a["token"], b["token"]], "thickness_mm": round(-signed, 3)})
    return sorted(walls, key=lambda w: w["thickness_mm"])


def gaps(faces: List[Dict[str, Any]], max_gap_mm: float = 200.0) -> List[Dict[str, Any]]:
    """Slots and pocket widths: facing planar pairs with empty space between."""
    found = []
    for a, b, signed in _facing_pairs(faces):
        if 0 < signed <= max_gap_mm:
            axis = max(range(3), key=lambda k: abs(a["normal"][k]))
            found.append({"tokens": [a["token"], b["token"]], "gap_mm": round(signed, 3), "axis": axis})
    return found


def overhangs(faces: List[Dict[str, Any]], up: Sequence[float], max_deg: float, floor: float) -> List[Dict[str, Any]]:
    """Downward faces steeper than the printer allows. 0 deg = vertical wall, 90 = flat ceiling."""
    found = []
    for face in _planar(faces):
        down = -dot(face["normal"], up)
        if down <= 0:
            continue
        angle = math.degrees(math.asin(min(1.0, down)))
        height = dot(face["point_mm"], up)
        if angle > max_deg + 0.5 and height > floor + 0.05:
            found.append({"token": face["token"], "angle_deg": round(angle, 1), "area_mm2": face.get("area_mm2")})
    return found
