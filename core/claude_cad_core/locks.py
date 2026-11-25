"""Lock and keepout rules (design section 7).

Two different protections:
- A lock ("Don't touch") freezes geometry that exists: faces, edges, corners
  or bodies. Before an edit, a plan that names locked geometry is refused.
  After an edit, every locked entity is compared with its fingerprint from
  before the edit. Any difference is a violation, whatever caused it, which is
  how indirect changes through references and dependencies are caught.
- A keep-out zone reserves empty space: no body may have material in it. The
  space is the volume a body fills, a box, or the space in front of a face up
  to a clearance distance. Zones are fixed in space when they are made, so
  they stay put even if the face they were taken from is later changed.

Zones (millimetres), as stored on a keepout record and passed to adapters:
  {"shape": "box", "center_mm": [x,y,z], "x_dir": [..], "y_dir": [..], "size_mm": [along x, along y, along x cross y]}
  {"shape": "cylinder", "start_mm": [x,y,z], "end_mm": [x,y,z], "radius_mm": r}
  {"shape": "prism", "outline_mm": [[x,y,z], ...], "normal": [..], "depth_mm": d}
    (a flat face's outline, counter-clockwise seen from in front, swept d along normal)
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from .geometry import bbox_overlap_volume, bbox_union, cross, fingerprint_diff, norm, sub

# A zone made from a face starts this far off it, so the part the face belongs to never counts as inside.
ZONE_GAP_MM = 0.05

_KIND_OF_TYPE = {"BRepFace": "face", "BRepEdge": "edge", "BRepVertex": "corner", "BRepBody": "body", "body": "body"}
_FACE_SURFACES = {"plane", "cylinder", "cone", "sphere", "torus", "other"}  # how the memory and build123d adapters type faces


def entity_kind(entity_type: Optional[str]) -> str:
    """'face', 'edge', 'corner', 'body' or 'other', whichever adapter described the entity."""
    if entity_type in _KIND_OF_TYPE:
        return _KIND_OF_TYPE[entity_type]
    return "face" if entity_type in _FACE_SURFACES else "other"


def box_zone(box_mm: List[float]) -> Dict[str, Any]:
    """A zone for an axis-aligned box [minx, miny, minz, maxx, maxy, maxz]."""
    lo, hi = box_mm[:3], box_mm[3:]
    return {"shape": "box", "center_mm": [(a + b) / 2 for a, b in zip(lo, hi)], "x_dir": [1.0, 0.0, 0.0],
            "y_dir": [0.0, 1.0, 0.0], "size_mm": [b - a for a, b in zip(lo, hi)]}


def zone_bbox(zone: Dict[str, Any]) -> Optional[List[float]]:
    """The axis-aligned box around a zone, for adapters that test by bounding box."""
    try:
        if zone.get("shape") == "box":
            centre, size = zone["center_mm"], zone["size_mm"]
            axes = [zone["x_dir"], zone["y_dir"], cross(zone["x_dir"], zone["y_dir"])]
            half = [sum(abs(axes[k][i]) * size[k] / 2 for k in range(3)) for i in range(3)]
            return [centre[i] - half[i] for i in range(3)] + [centre[i] + half[i] for i in range(3)]
        if zone.get("shape") == "cylinder":
            start, end, radius = zone["start_mm"], zone["end_mm"], float(zone["radius_mm"])
            axis = sub(end, start)
            length = norm(axis) or 1.0
            spread = [radius * math.sqrt(max(0.0, 1.0 - (axis[i] / length) ** 2)) for i in range(3)]
            return [min(start[i], end[i]) - spread[i] for i in range(3)] + [max(start[i], end[i]) + spread[i] for i in range(3)]
        if zone.get("shape") == "prism" and zone["outline_mm"]:
            lift = [c * float(zone["depth_mm"]) for c in zone["normal"]]
            points = list(zone["outline_mm"]) + [[p[i] + lift[i] for i in range(3)] for p in zone["outline_mm"]]
            return [min(p[i] for p in points) for i in range(3)] + [max(p[i] for p in points) for i in range(3)]
    except (KeyError, TypeError, IndexError, ValueError):
        return None
    return None


def active_locks(records: List[Dict[str, Any]], mode: Optional[str] = None) -> List[Dict[str, Any]]:
    """Locks that are enforced. Suggested locks count until the TPM rejects them."""
    return [
        r
        for r in records
        if r.get("kind") == "lock"
        and r.get("status") != "rejected"
        and (mode is None or r.get("mode", "lock") == mode)
    ]


def check_plan(touching: List[str], records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Locked geometry that a planned edit says it will touch."""
    touching_set = set(touching)
    conflicts = []
    for lock in active_locks(records, "lock"):
        hit = sorted(touching_set & set(lock.get("tokens", [])))
        if hit:
            conflicts.append({"lock_id": lock["id"], "reason": lock.get("reason", ""), "tokens": hit})
    return conflicts


def compare_snapshots(
    before: Dict[str, Optional[Dict[str, Any]]],
    after: Dict[str, Optional[Dict[str, Any]]],
    lock_of: Dict[str, str],
    skip_locks: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Violations: locked entities that are gone or no longer the same shape."""
    skipped = set(skip_locks or [])
    violations = []
    for token, old in before.items():
        lock_id = lock_of.get(token, "")
        if lock_id in skipped or old is None:
            continue
        new = after.get(token)
        if new is None:
            violations.append({"token": token, "lock_id": lock_id, "change": "removed", "fields": []})
            continue
        fields = fingerprint_diff(old, new)
        if fields:
            violations.append({"token": token, "lock_id": lock_id, "change": "changed", "fields": fields})
    return violations


def keepout_specs(records: List[Dict[str, Any]], snapshot: Dict[str, Optional[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """What the adapter needs to test each keepout volume."""
    specs = []
    for lock in active_locks(records, "keepout"):
        tokens = lock.get("tokens", [])
        zones = list(lock.get("zones") or [])
        if lock.get("box_mm"):
            zones.append(box_zone(lock["box_mm"]))
        box = bbox_union([zone_bbox(z) for z in zones]) if zones else None
        if not zones:  # the space a body fills
            box = bbox_union([(snapshot.get(t) or {}).get("bbox_mm") for t in tokens])
        if not box:
            continue
        specs.append(
            {
                "id": lock["id"],
                "box_mm": box,
                "zones": zones,
                "tokens": [] if zones else tokens,
                "exempt": sorted(set(tokens) | set(lock.get("exempt_tokens", []))),
            }
        )
    return specs


def keepout_intrusions_by_box(specs: List[Dict[str, Any]], bodies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Bounding-box keepout test for adapters that cannot do a solid intersection."""
    found = []
    for spec in specs:
        exempt = set(spec.get("exempt", []))
        boxes = [b for b in (zone_bbox(z) for z in spec.get("zones") or []) if b] or [spec["box_mm"]]
        for body in bodies:
            if body["token"] in exempt or not body.get("bbox_mm"):
                continue
            volume = sum(bbox_overlap_volume(box, body["bbox_mm"]) for box in boxes)
            if volume > 1e-6:
                found.append(
                    {
                        "id": spec["id"],
                        "body_token": body["token"],
                        "body_name": body.get("name"),
                        "volume_mm3": round(volume, 3),
                        "method": "bounding box",
                    }
                )
    return found
