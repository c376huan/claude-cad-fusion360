"""Rule-based region detection (design section 8, the free first pass).

Works only from geometry facts supplied by the adapter, with no AI. Every
result is a suggestion with a confidence level; the TPM confirms, renames or
rejects it.
"""

from __future__ import annotations

from itertools import combinations
from typing import Any, Dict, List, Optional, Sequence

from .geometry import dot, gaps, norm, sub, thin_walls

# Common metric fastener holes: (label, diameter mm).
FASTENER_HOLES = [
    ("M2 clearance", 2.4), ("M2.5 clearance", 2.9), ("M3 clearance", 3.4), ("M4 clearance", 4.5),
    ("M5 clearance", 5.5), ("M6 clearance", 6.6), ("M8 clearance", 9.0),
    ("M3 tap / self-thread", 2.5), ("M3 heat-set insert", 4.0), ("M4 heat-set insert", 5.6),
]
HOLE_TOL_MM = 0.15
MATCH_TOL_MM = 0.6


def _suggest(name: str, tokens: Sequence[str], confidence: str, role: str, **extra: Any) -> Dict[str, Any]:
    region = {"name": name, "tokens": sorted(set(tokens)), "confidence": confidence, "role": role}
    region.update({k: v for k, v in extra.items() if v})
    return region


def _holes(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        f for f in body.get("faces", [])
        if f.get("type") == "cylinder" and f.get("convex") is False and f.get("radius_mm") and f.get("axis") and f.get("origin_mm")
    ]


def _axis_point_2d(hole: Dict[str, Any]) -> List[float]:
    """Hole position with the component along its axis removed."""
    axis, origin = hole["axis"], hole["origin_mm"]
    along = dot(origin, axis)
    return [origin[i] - along * axis[i] for i in range(3)]


def _fastener(diameter: float) -> Optional[str]:
    best = min(FASTENER_HOLES, key=lambda f: abs(f[1] - diameter))
    return best[0] if abs(best[1] - diameter) <= HOLE_TOL_MM else None


def _pattern_match(holes: List[Dict[str, Any]], pattern: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """Four holes forming the accessory's rectangular mounting pattern."""
    want = sorted([pattern.get("spacing_x_mm", 0), pattern.get("spacing_y_mm", 0)])
    if not all(want) or len(holes) < 4:
        return None
    for group in combinations(holes[:16], 4):
        points = [_axis_point_2d(h) for h in group]
        distances = sorted(norm(sub(a, b)) for a, b in combinations(points, 2))
        diagonal = (want[0] ** 2 + want[1] ** 2) ** 0.5
        expected = sorted([want[0], want[0], want[1], want[1], diagonal, diagonal])
        if all(abs(d - e) <= MATCH_TOL_MM for d, e in zip(distances, expected)):
            return list(group)
    return None


def detect(
    bodies: List[Dict[str, Any]],
    accessories: Optional[List[Dict[str, Any]]] = None,
    min_wall_mm: float = 1.2,
) -> List[Dict[str, Any]]:
    """Suggest regions for each body. ``accessories`` are AccessoryLibrary.get results
    with an ``envelope_mm`` key added."""
    accessories = accessories or []
    found: List[Dict[str, Any]] = []
    for body in bodies:
        if body.get("reference"):
            continue
        faces = body.get("faces", [])
        holes = _holes(body)
        label = body.get("name") or "body"

        # Hole groups by diameter, named after the fastener they suit.
        by_diameter: Dict[float, List[Dict[str, Any]]] = {}
        for hole in holes:
            by_diameter.setdefault(round(hole["radius_mm"] * 2, 1), []).append(hole)
        for diameter, group in sorted(by_diameter.items()):
            fastener = _fastener(diameter)
            count = len({tuple(round(v, 2) for v in _axis_point_2d(h)) for h in group})
            name = f"{fastener} hole" if fastener else f"Ø{diameter:g} hole"
            if count > 1:
                name += f" pattern ×{count}"
            found.append(_suggest(f"{name} ({label})", [h["token"] for h in group], "high" if fastener else "medium",
                                  "fastener hole" if fastener else "hole", function="Fastening" if fastener else ""))

            # Accessory mounting patterns.
            for accessory in accessories:
                pattern = accessory.get("hole_pattern") or {}
                matched = _pattern_match(group, pattern)
                if matched:
                    found.append(_suggest(f"{accessory['name']} mounting pattern ({label})", [h["token"] for h in matched],
                                          "high", "interface", accessory=accessory["id"], function="Mounts the accessory"))

        # Mounting faces: a planar face that two or more holes run square into.
        for face in faces:
            if face.get("type") != "plane" or not face.get("normal"):
                continue
            square = [h for h in holes if abs(dot(h["axis"], face["normal"])) > 0.999 and _touches(h, face)]
            if len(square) >= 2:
                found.append(_suggest(f"Mounting face ({label})", [face["token"]], "medium", "mounting face",
                                      function=f"{len(square)} holes open onto this face"))

        # Screw bosses: a convex cylinder sharing its axis with a hole.
        for outer in faces:
            if outer.get("type") != "cylinder" or outer.get("convex") is not True or not outer.get("axis"):
                continue
            for hole in holes:
                coaxial = norm(sub(_axis_point_2d(outer), _axis_point_2d(hole))) < 0.05 and abs(dot(outer["axis"], hole["axis"])) > 0.999
                if coaxial and outer["radius_mm"] > hole["radius_mm"] and outer["radius_mm"] <= 12:
                    found.append(_suggest(f"Screw boss Ø{outer['radius_mm'] * 2:g} ({label})", [outer["token"], hole["token"]],
                                          "medium", "boss", function="Boss around a fastener hole"))

        # Slots and pockets, and pockets that match an accessory body.
        body_gaps = gaps(faces)
        for accessory in accessories:
            envelope = accessory.get("envelope_mm")
            if not envelope:
                continue
            for first, second in combinations(body_gaps, 2):
                if first["axis"] == second["axis"]:
                    continue
                pair = sorted([first["gap_mm"], second["gap_mm"]])
                for dims in combinations(sorted(envelope), 2):
                    if all(0 <= got - want <= MATCH_TOL_MM for got, want in zip(pair, dims)):
                        found.append(_suggest(
                            f"{accessory['name']} pocket ({label})", first["tokens"] + second["tokens"], "medium", "pocket",
                            accessory=accessory["id"],
                            function=f"Opening {pair[0]:g} × {pair[1]:g} mm matches the body {dims[0]:g} × {dims[1]:g} mm"))
                        break
        for gap in body_gaps:
            if gap["gap_mm"] <= 12:
                found.append(_suggest(f"Slot {gap['gap_mm']:g} mm ({label})", gap["tokens"], "low", "slot"))

        # Thin walls and ribs.
        for wall in thin_walls(faces, 2 * min_wall_mm)[:10]:
            thin = wall["thickness_mm"] < min_wall_mm
            found.append(_suggest(f"{'Thin wall' if thin else 'Rib / wall'} {wall['thickness_mm']:g} mm ({label})",
                                  wall["tokens"], "low", "thin wall" if thin else "rib",
                                  constraints=f"Below the {min_wall_mm} mm minimum wall" if thin else ""))

    return _dedupe(found)


def _touches(hole: Dict[str, Any], face: Dict[str, Any]) -> bool:
    box = hole.get("bbox_mm")
    if not box or not face.get("point_mm"):
        return False
    normal, point = face["normal"], face["point_mm"]
    low = dot(sub(box[:3], point), normal)
    high = dot(sub(box[3:], point), normal)
    return min(low, high) <= 0.05 and max(low, high) >= -0.05


def _dedupe(regions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen, unique = set(), []
    for region in regions:
        key = (region["name"], tuple(region["tokens"]))
        if key not in seen:
            seen.add(key)
            unique.append(region)
    return unique
