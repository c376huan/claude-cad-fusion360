"""The Fusion adapter: answers geometry questions and stores records in Fusion.

Implements the contract in ``claude_cad_core.adapter``. Everything here must
run on Fusion's main thread; ``MainThreadRunner`` brings bridge requests there.

Fusion works in centimetres internally. Every length that leaves this module
is converted to millimetres (areas mm^2, volumes mm^3, angles degrees).

Records live in Fusion attributes (group "ClaudeCAD") on the geometry they
describe, so they follow the model and travel with the document.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

import adsk.core
import adsk.fusion

from claude_cad_core.adapter import ADAPTER_METHODS, AdapterError
from claude_cad_core.geometry import bbox_overlap_volume
from claude_cad_core.locks import ZONE_GAP_MM, keepout_intrusions_by_box, zone_bbox
from claude_cad_core.paths import state_dir

from .bridge import PROTOCOL_VERSION, BridgeError

ADDIN_VERSION = "0.2.0"
IDLE_COMMAND = "SelectCommand"  # Fusion's active command when no command is open
GROUP = "ClaudeCAD"
REC_PREFIX = "rec_"
PROJECT_ATTR = "project_id"
COPY_ATTR = "working_copy"
MM = 10.0
MAX_FACES_PER_BODY = 3000
HIGHLIGHT_RGB = [255, 170, 0]
TINT_OFFSET_CM = 0.003  # 0.03 mm: enough to sit cleanly on the surface, too little to see
CORNER_MARK_PX = 6.0  # corners are marked with a ball this many pixels in radius, at any zoom
# A name flag, in view units (one unit showed as two pixels on a Retina Mac): a pole standing up from
# the picked point, with the name on a tag at its top.
FLAG_TEXT = 10.0
FLAG_PAD = 3.5
FLAG_DOT = 2.5
FLAG_LIFT_LINES = 2  # the name sits this many text lines above the point: that is the pole
FLAG_FONT = "Arial"
LABEL_RGB = [37, 99, 235]
DEFAULT_TIMEOUT_S = 30.0
SLOW_TIMEOUT_S = {"start_revision": 170.0, "export_step": 110.0, "import_step": 110.0, "interference": 110.0}

# Fusion tone-maps shaded custom graphics (meshes and bodies), which washes their colours out: Don't
# touch red (220, 38, 38) showed as (255, 126, 126), close to keep-out pink. Lines and text are not
# affected. These inputs were measured in Fusion to show as the panel's colours.
SHOWS_AS = {
    (0, 165, 165): (0, 70, 70), (220, 38, 38): (149, 3, 3), (234, 120, 20): (153, 35, 1),
    (234, 190, 8): (163, 102, 0), (22, 163, 74): (1, 69, 12), (130, 130, 130): (44, 44, 44),
    (37, 99, 235): (3, 26, 177), (147, 51, 234): (64, 6, 178), (219, 39, 119): (145, 3, 37),
    (255, 170, 0): (255, 81, 0),
}
# For other colours, one channel at a time: (shown, input), from the same measurements.
CHANNEL_CURVE = [(0, 0), (22, 1), (38, 3), (51, 6), (74, 12), (99, 26), (130, 44), (147, 60), (165, 70),
                 (190, 102), (220, 148), (234, 165), (255, 255)]


def _try(getter: Callable[[], Any], default: Any = None) -> Any:
    try:
        return getter()
    except Exception:  # noqa: BLE001 - many properties exist on some entity types only
        return default


def _short_type(entity: Any) -> str:
    return str(_try(lambda: entity.objectType, "Unknown")).split("::")[-1]


def fill_rgb(rgb: List[int]) -> List[int]:
    """The colour to give a shaded custom graphic (mesh or body) so that it shows as rgb."""
    key = tuple(int(c) for c in rgb)
    if key in SHOWS_AS:
        return list(SHOWS_AS[key])

    def channel(value: int) -> int:
        value = max(0, min(255, value))
        for k in range(1, len(CHANNEL_CURVE)):
            (s0, i0), (s1, i1) = CHANNEL_CURVE[k - 1], CHANNEL_CURVE[k]
            if value <= s1:
                return int(round(i0 + (i1 - i0) * (value - s0) / (s1 - s0)))
        return 255

    return [channel(c) for c in key]


def _inert(graphic: Any) -> Any:
    """Clicks go through to the model. Custom graphics are selectable by default, so a click on a
    tinted face would pick the tint (which has no notes or name) instead of the face."""
    if graphic is not None:
        _try(lambda: setattr(graphic, "isSelectable", False))
    return graphic


def _effects(rgb: List[int], alpha: int) -> Any:
    """Colour effects that show as rgb: (for meshes and bodies, for lines)."""
    red, green, blue = fill_rgb(rgb)
    return (adsk.fusion.CustomGraphicsSolidColorEffect.create(adsk.core.Color.create(red, green, blue, alpha)),
            adsk.fusion.CustomGraphicsSolidColorEffect.create(adsk.core.Color.create(rgb[0], rgb[1], rgb[2], alpha)))


def _pt(point: Any) -> List[float]:
    return [round(point.x * MM, 5), round(point.y * MM, 5), round(point.z * MM, 5)]


def _vec(vector: Any) -> List[float]:
    return [round(vector.x, 6), round(vector.y, 6), round(vector.z, 6)]


def _bbox(entity: Any) -> Optional[List[float]]:
    box = _try(lambda: entity.boundingBox)
    return (_pt(box.minPoint) + _pt(box.maxPoint)) if box else None


def _surface_kind(geometry: Any) -> str:
    types = adsk.core.SurfaceTypes
    names = {types.PlaneSurfaceType: "plane", types.CylinderSurfaceType: "cylinder", types.ConeSurfaceType: "cone",
             types.SphereSurfaceType: "sphere", types.TorusSurfaceType: "torus"}
    return names.get(_try(lambda: geometry.surfaceType), "other")


def _face_fingerprint(face: Any) -> Dict[str, Any]:
    geometry = face.geometry
    kind = _surface_kind(geometry)
    fp: Dict[str, Any] = {"type": kind, "area_mm2": round(face.area * MM * MM, 4), "bbox_mm": _bbox(face)}
    centroid = _try(lambda: face.centroid)
    if centroid:
        fp["centroid_mm"] = _pt(centroid)
    on_face = _try(lambda: face.pointOnFace)
    normal = None
    if on_face:
        result = _try(lambda: face.evaluator.getNormalAtPoint(on_face))
        if result and result[0]:
            normal = result[1]
    if kind == "plane" and on_face and normal:
        fp["normal"] = _vec(normal)
        fp["point_mm"] = _pt(on_face)
    elif kind == "cylinder":
        fp["radius_mm"] = round(geometry.radius * MM, 5)
        fp["axis"] = _vec(geometry.axis)
        fp["origin_mm"] = _pt(geometry.origin)
        if on_face and normal:
            radial = geometry.origin.vectorTo(on_face)
            along = radial.dotProduct(geometry.axis)
            radial = adsk.core.Vector3D.create(radial.x - along * geometry.axis.x, radial.y - along * geometry.axis.y,
                                               radial.z - along * geometry.axis.z)
            fp["convex"] = bool(normal.dotProduct(radial) > 0)
    return fp


def fingerprint(entity: Any) -> Dict[str, Any]:
    """A description of the entity's shape that only changes if the entity does."""
    kind = _short_type(entity)
    if kind == "BRepFace":
        return _face_fingerprint(entity)
    fp: Dict[str, Any] = {"type": kind}
    box = _bbox(entity)
    if box:
        fp["bbox_mm"] = box
    if kind == "BRepBody":
        fp.update({"volume_mm3": round(entity.volume * MM**3, 3), "area_mm2": round(entity.area * MM * MM, 3),
                   "face_count": entity.faces.count})
        centre = _try(lambda: entity.physicalProperties.centerOfMass)
        if centre:
            fp["centroid_mm"] = _pt(centre)
    elif kind == "BRepEdge":
        fp["length_mm"] = round(entity.length * MM, 5)
    elif kind == "BRepVertex":
        fp["point_mm"] = _pt(entity.geometry)
    elif kind == "Sketch":
        fp.update({"curve_count": entity.sketchCurves.count, "point_count": entity.sketchPoints.count,
                   "profile_count": _try(lambda: entity.profiles.count, 0),
                   "dimensions": [round(d.parameter.value, 6) for d in entity.sketchDimensions if _try(lambda d=d: d.parameter)]})
    elif kind.startswith("Sketch") and kind != "SketchPoint" and not kind.endswith("Dimension"):
        fp["length_mm"] = round(_try(lambda: entity.length, 0.0) * MM, 5)
        fp["construction"] = bool(_try(lambda: entity.isConstruction, False))
    elif kind == "SketchPoint":
        fp["point_mm"] = _pt(entity.worldGeometry)
    elif kind.endswith("Dimension"):
        fp["value"] = round(_try(lambda: entity.parameter.value, 0.0), 6)
        fp["expression"] = _try(lambda: entity.parameter.expression, "")
    elif kind.endswith("Feature"):
        faces = _try(lambda: list(entity.faces), []) or []
        fp.update({"face_count": len(faces), "area_mm2": round(sum(f.area for f in faces) * MM * MM, 3),
                   "suppressed": bool(_try(lambda: entity.isSuppressed, False)),
                   "healthy": _try(lambda: entity.healthState, 0) == 0})
        boxes = [b for b in (_bbox(f) for f in faces) if b]
        if boxes:
            fp["bbox_mm"] = [min(b[i] for b in boxes) for i in range(3)] + [max(b[i] for b in boxes) for i in range(3, 6)]
    elif kind == "Occurrence":
        fp["transform"] = [round(v, 6) for v in _try(lambda: entity.transform2.asArray(), [])]
    elif kind.endswith("Parameter"):
        fp["value"] = round(entity.value, 6)
        fp["expression"] = entity.expression
    return fp


def describe_entity(entity: Any) -> Dict[str, Any]:
    info: Dict[str, Any] = {"token": _try(lambda: entity.entityToken), "type": _short_type(entity)}
    for key, getter in (("name", lambda: entity.name), ("body", lambda: entity.body.name),
                        ("component", lambda: entity.parentComponent.name)):
        value = _try(getter)
        if isinstance(value, str) and value:
            info[key] = value
    if "component" not in info:
        value = _try(lambda: entity.body.parentComponent.name)
        if value:
            info["component"] = value
    shape = _try(lambda: fingerprint(entity), {})
    for key in ("area_mm2", "length_mm", "volume_mm3", "radius_mm", "bbox_mm"):
        if key in shape:
            info[key] = shape[key]
    if shape.get("type") and info["type"] == "BRepFace":
        info["geometry"] = shape["type"]
    if info["type"] == "BRepVertex" and "point_mm" in shape:
        info["point_mm"] = shape["point_mm"]
    return info


def _p(mm: List[float]) -> Any:
    return adsk.core.Point3D.create(mm[0] / MM, mm[1] / MM, mm[2] / MM)


def _v(direction: List[float]) -> Any:
    return adsk.core.Vector3D.create(direction[0], direction[1], direction[2])


def _unit(vector: List[float]) -> Optional[List[float]]:
    length = math.sqrt(sum(c * c for c in vector))
    return [c / length for c in vector] if length > 1e-9 else None


def _dot(a: List[float], b: List[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: List[float], b: List[float]) -> List[float]:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _zone_body(zone: Dict[str, Any]) -> Any:
    """A keep-out zone (mm, see claude_cad_core.locks) as a temporary solid."""
    manager = adsk.fusion.TemporaryBRepManager.get()
    if zone.get("shape") == "box":
        length, width, height = [max(float(s), 1e-3) / MM for s in zone["size_mm"]]
        box = adsk.core.OrientedBoundingBox3D.create(_p(zone["center_mm"]), _v(zone["x_dir"]), _v(zone["y_dir"]), length, width, height)
        return _try(lambda: manager.createBox(box))
    if zone.get("shape") == "cylinder":
        radius = float(zone["radius_mm"]) / MM
        return _try(lambda: manager.createCylinderOrCone(_p(zone["start_mm"]), radius, _p(zone["end_mm"]), radius))
    if zone.get("shape") == "prism":
        normal, depth = list(zone["normal"]), float(zone["depth_mm"]) / MM
        margin = ZONE_GAP_MM / MM  # hole cutters run this much past both ends, so a cut never leaves a skin
        body = _try(lambda: _prism_body([[c / MM for c in p] for p in zone["outline_mm"]], normal, depth))
        for hole in zone.get("holes_mm") or []:  # bosses and holes inside the face: not in front of it
            start = [[c / MM - normal[i] * margin for i, c in enumerate(p)] for p in hole]
            cutter = _try(lambda start=start: _prism_body(start, normal, depth + 2 * margin))
            if body is not None and cutter is not None:
                _try(lambda cutter=cutter: manager.booleanOperation(body, cutter, adsk.fusion.BooleanTypes.DifferenceBooleanType))
        return body
    return None


def _prism_body(points: List[List[float]], normal: List[float], depth: float) -> Any:
    """A solid made by sweeping a flat polygon (cm, counter-clockwise seen from normal) along normal by depth."""
    definition = adsk.fusion.BRepBodyDefinition.create()
    shell = definition.lumpDefinitions.add().shellDefinitions.add()
    count = len(points)
    bottom = [adsk.core.Point3D.create(*p) for p in points]
    top = [adsk.core.Point3D.create(*[p[i] + normal[i] * depth for i in range(3)]) for p in points]
    low = [definition.createVertexDefinition(p) for p in bottom]
    high = [definition.createVertexDefinition(p) for p in top]
    line = adsk.core.Line3D.create
    base = [definition.createEdgeDefinitionByCurve(low[i], low[(i + 1) % count], line(bottom[i], bottom[(i + 1) % count])) for i in range(count)]
    lid = [definition.createEdgeDefinitionByCurve(high[i], high[(i + 1) % count], line(top[i], top[(i + 1) % count])) for i in range(count)]
    rise = [definition.createEdgeDefinitionByCurve(low[i], high[i], line(bottom[i], top[i])) for i in range(count)]

    def face(origin: Any, outward: List[float], coedges: List[Any]) -> None:
        loop = shell.faceDefinitions.add(adsk.core.Plane.create(origin, _v(outward)), False).loopDefinitions.add()
        for edge, opposed in coedges:
            loop.bRepCoEdgeDefinitions.add(edge, opposed)

    # Each loop runs counter-clockwise seen from outside its face.
    face(bottom[0], [-c for c in normal], [(base[i], True) for i in reversed(range(count))])
    face(top[0], normal, [(lid[i], False) for i in range(count)])
    for i in range(count):
        j = (i + 1) % count
        side = [bottom[j].x - bottom[i].x, bottom[j].y - bottom[i].y, bottom[j].z - bottom[i].z]
        face(bottom[i], _unit(_cross(side, normal)) or normal, [(base[i], False), (rise[j], False), (lid[i], True), (rise[i], True)])
    return definition.createBody()


def _zone_outline(zone: Dict[str, Any], body: Any) -> List[Any]:
    """The lines that outline a zone: a prism's two ends and its corners (not every facet of a
    curved side); for a box or cylinder, the solid's own edges."""
    if zone.get("shape") != "prism":
        return [edge.geometry for edge in (_try(lambda: list(body.edges), []) or [])]
    lift = [c * float(zone["depth_mm"]) for c in zone["normal"]]
    curves = []
    for polygon in [zone["outline_mm"]] + list(zone.get("holes_mm") or []):
        low = [_p(p) for p in polygon]
        high = [_p([p[i] + lift[i] for i in range(3)]) for p in polygon]
        count = len(low)
        for i in range(count):
            j = (i + 1) % count
            curves += [adsk.core.Line3D.create(low[i], low[j]), adsk.core.Line3D.create(high[i], high[j])]
            before = _unit([low[i].x - low[i - 1].x, low[i].y - low[i - 1].y, low[i].z - low[i - 1].z])
            after = _unit([low[j].x - low[i].x, low[j].y - low[i].y, low[j].z - low[i].z])
            if before and after and _dot(before, after) < math.cos(math.radians(25)):
                curves.append(adsk.core.Line3D.create(low[i], high[i]))  # a real corner, not a facet of a curve
    return curves


def _loop_points(loop: Any) -> List[List[float]]:
    """A face boundary loop as an ordered polygon (cm). Curves are split finely enough to stay within 0.01 mm."""
    points: List[List[float]] = []
    for tolerance in (0.001, 0.01):  # coarser only if the fine outline is very long
        points = []
        for coedge in loop.coEdges:
            evaluator = coedge.edge.evaluator
            extents = evaluator.getParameterExtents()
            strokes = evaluator.getStrokes(extents[1], extents[2], tolerance) if extents[0] else (False, [])
            segment = [[p.x, p.y, p.z] for p in strokes[1]] if strokes[0] else []
            if coedge.isOpposedToEdge:
                segment.reverse()
            for point in segment:
                if not points or math.dist(points[-1], point) > 1e-6:
                    points.append(point)
        if len(points) > 1 and math.dist(points[0], points[-1]) <= 1e-6:
            points.pop()
        if len(points) <= 400:
            break
    return points


def _inset(polygon: List[List[float]], distance: float) -> List[List[float]]:
    """Move each corner of a counter-clockwise 2D polygon inwards, so its sides sit distance inside the original."""
    count, moved = len(polygon), []
    for i in range(count):
        a, b, c = polygon[i - 1], polygon[i], polygon[(i + 1) % count]
        first = _unit([b[0] - a[0], b[1] - a[1], 0.0]) or [1.0, 0.0, 0.0]
        second = _unit([c[0] - b[0], c[1] - b[1], 0.0]) or first
        left_a, left_b = [-first[1], first[0]], [-second[1], second[0]]
        k = 1 + left_a[0] * left_b[0] + left_a[1] * left_b[1]
        shift = [distance * left_b[0], distance * left_b[1]] if k < 0.25 else \
            [distance * (left_a[0] + left_b[0]) / k, distance * (left_a[1] + left_b[1]) / k]
        moved.append([b[0] + shift[0], b[1] + shift[1]])
    return moved


def _under_state_dir(path: str) -> str:
    """Files are only read from or written to Claude CAD's own state folder."""
    real = os.path.realpath(path)
    root = os.path.realpath(str(state_dir()))
    if not (real == root or real.startswith(root + os.sep)):
        raise AdapterError("bad_path", "That path is outside Claude CAD's state folder.")
    return real


class FusionHost:
    def __init__(self, app: adsk.core.Application, notify: Optional[Callable[[str], None]] = None):
        self._app = app
        self._notify = notify
        self._overlay_groups: List[Any] = []
        self._focus_group: Any = None
        self._flag_group: Any = None
        self.whole_body = False  # while on, a click on any part of a body picks the whole body

    # ------------------------------------------------------------ helpers

    @property
    def _ui(self) -> adsk.core.UserInterface:
        return self._app.userInterface

    def _design(self) -> adsk.fusion.Design:
        design = adsk.fusion.Design.cast(self._app.activeProduct)
        if not design:
            raise AdapterError("no_design", "No Fusion design is active.")
        return design

    def _find(self, token: str) -> List[Any]:
        return list(_try(lambda: self._design().findEntityByToken(token), []) or [])

    def _solid_bodies(self) -> List[Any]:
        bodies = []
        for component in self._design().allComponents:
            for body in component.bRepBodies:
                if _try(lambda body=body: body.isSolid, True):
                    bodies.append(body)
        return bodies

    def _root_attr(self, name: str) -> Optional[str]:
        attr = self._design().rootComponent.attributes.itemByName(GROUP, name)
        return attr.value if attr else None

    # ------------------------------------------------------------ status and selection

    def status(self) -> Dict[str, Any]:
        document = _try(lambda: self._app.activeDocument.name)
        design = adsk.fusion.Design.cast(self._app.activeProduct)
        info = {"adapter": "fusion", "addin_version": ADDIN_VERSION, "protocol": PROTOCOL_VERSION,
                "fusion_version": _try(lambda: self._app.version), "document": document, "has_design": bool(design)}
        if not design:
            return info
        project_id = self._root_attr(PROJECT_ATTR)
        if not project_id:
            project_id = uuid.uuid4().hex
            design.rootComponent.attributes.add(GROUP, PROJECT_ATTR, project_id)
        copy = _try(lambda: json.loads(self._root_attr(COPY_ATTR) or "null"))
        info.update({"project_id": project_id, "is_working_copy": bool(copy),
                     "original": (copy or {}).get("original"),
                     "parametric": design.designType == adsk.fusion.DesignTypes.ParametricDesignType})
        return info

    def get_selection(self) -> Dict[str, Any]:
        document = _try(lambda: self._app.activeDocument.name)
        selections = self._ui.activeSelections
        items = []
        for index in range(selections.count):
            selection = selections.item(index)
            info = describe_entity(selection.entity)
            point = _try(lambda: selection.point)
            if point is not None:
                info["pick_point_mm"] = _pt(point)
            items.append(info)
        return {"document": document, "units": "mm", "count": len(items), "items": items, "whole_body": self.whole_body}

    # Picking is Fusion's own clicking, which picks faces, edges and corners. Picking whole bodies is
    # a mode, because a click on a body picks one of its faces. For the panel only: not in ADAPTER_METHODS.
    def pick_whole_bodies(self, on: bool) -> Dict[str, Any]:
        """While on, anything clicked stands for its whole body."""
        self.whole_body = bool(on)
        if self.whole_body:
            self.select_whole_bodies()
        return {"whole_body": self.whole_body}

    def parts_of_bodies_picked(self) -> bool:
        """A face, edge or corner is picked while whole-body picking is on: it is to be swapped for its body."""
        if not self.whole_body:
            return False
        selections = self._ui.activeSelections
        return any(_try(lambda i=i: selections.item(i).entity.body) is not None for i in range(selections.count))

    def select_whole_bodies(self) -> bool:
        """Swap each picked face, edge or corner for its whole body. True if the selection changed."""
        selections = self._ui.activeSelections
        keep: List[Any] = []
        changed = False
        for entity in [selections.item(i).entity for i in range(selections.count)]:
            body = _try(lambda entity=entity: entity.body)
            changed = changed or body is not None
            target = body if body is not None else entity
            if not any(_try(lambda target=target, kept=kept: target == kept, False) for kept in keep):
                keep.append(target)
        if changed:
            selections.clear()
            for target in keep:
                _try(lambda target=target: selections.add(target))
        return changed

    def clear_selection(self) -> Dict[str, Any]:
        _try(lambda: self._ui.activeSelections.clear())
        return {"cleared": True}

    def describe(self, tokens: List[str]) -> List[Dict[str, Any]]:
        return [describe_entity(entity) for token in tokens for entity in self._find(token)[:1]]

    def highlight(self, tokens: List[str], rgb: Optional[List[int]] = None,
                  zones: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Show only these entities (or keep-out zones) tinted, hiding the other tints while it lasts.

        Drawn as depth-correct graphics rather than by selecting, so nothing shows through
        the geometry in front of it and the user's own selection is left alone.
        """
        self._clear_focus()
        if not tokens and not zones:
            return {"highlighted": 0, "missing": []}
        colour = rgb if (isinstance(rgb, list) and len(rgb) == 3) else HIGHLIGHT_RGB
        group = _inert(self._design().rootComponent.customGraphicsGroups.add())
        self._focus_group = group
        effects = _effects(colour, 235)
        highlighted, missing = 0, []
        for zone in zones or []:
            if self._draw_zone(group, zone, colour, 110):
                highlighted += 1
        for token in tokens:
            drawn = False
            for entity in self._find(token)[:1]:
                drawn = self._tint(group, entity, effects)
            if drawn:
                highlighted += 1
            else:
                missing.append(token)
        for base in self._overlay_groups:
            _try(lambda base=base: setattr(base, "isVisible", False))
        _try(lambda: self._app.activeViewport.refresh())
        return {"highlighted": highlighted, "missing": missing}

    def clear_highlight(self) -> Dict[str, Any]:
        self._clear_focus()
        _try(lambda: self._app.activeViewport.refresh())
        return {"cleared": True}

    def _clear_focus(self) -> None:
        if self._focus_group is not None:
            _try(lambda: self._focus_group.deleteMe())
            self._focus_group = None
        for base in self._overlay_groups:
            _try(lambda base=base: setattr(base, "isVisible", True))

    def _tint(self, group: Any, entity: Any, effects: Any) -> bool:
        """Draw one entity in a colour without it showing through nearer geometry.

        Faces and bodies are drawn as their own display mesh pushed out a hair along the
        surface normals, with ordinary depth testing. (Drawing "always on top" avoids
        flicker but makes hidden geometry bleed through whatever is in front.)
        effects: from _effects, one for shaded graphics and one for lines.
        """
        kind = _short_type(entity)
        graphic = None
        shaded = kind in ("BRepFace", "BRepBody", "BRepVertex")
        if kind in ("BRepFace", "BRepBody"):
            mesh = _try(lambda: entity.meshManager.displayMeshes.bestMesh)
            if mesh is None or not mesh.nodeCount:
                return False
            coords = list(mesh.nodeCoordinatesAsDouble)
            normals = list(mesh.normalVectorsAsDouble)
            for i in range(len(coords)):
                coords[i] += normals[i] * TINT_OFFSET_CM
            indices = list(mesh.nodeIndices)
            graphic = _try(lambda: group.addMesh(adsk.fusion.CustomGraphicsCoordinates.create(coords), indices, normals, indices))
        elif kind == "BRepEdge":
            graphic = _try(lambda: group.addCurve(entity.geometry))
        elif kind == "BRepVertex":
            # A corner has no size of its own: mark it with a ball that stays the same size on screen.
            point = _try(lambda: entity.geometry)
            ball = _try(lambda: adsk.fusion.TemporaryBRepManager.get().createSphere(point, 1.0)) if point else None
            graphic = _try(lambda: group.addBRepBody(ball)) if ball else None
            if graphic is not None:
                _try(lambda: setattr(graphic, "viewScale", adsk.fusion.CustomGraphicsViewScale.create(CORNER_MARK_PX, point)))
        elif kind.startswith("Sketch") and hasattr(entity, "worldGeometry"):
            graphic = _try(lambda: group.addCurve(entity.worldGeometry))
        if graphic is None:
            return False
        _inert(graphic)
        _try(lambda: setattr(graphic, "color", effects[0] if shaded else effects[1]))
        _try(lambda: setattr(graphic, "weight", 4 if kind == "BRepEdge" else 3))
        return True

    def _draw_zone(self, group: Any, zone: Dict[str, Any], rgb: List[int], alpha: int) -> bool:
        """A keep-out zone as a see-through volume with solid outlines, so it reads as reserved space."""
        body = _zone_body(zone)
        fill = _inert(_try(lambda: group.addBRepBody(body)) if body is not None else None)
        if fill is None:
            return False
        _try(lambda: setattr(fill, "color", _effects(rgb, max(30, min(alpha, 200)))[0]))
        outline = _effects(rgb, 255)[1]
        for curve in _zone_outline(zone, body):
            line = _inert(_try(lambda curve=curve: group.addCurve(curve)))
            if line is not None:
                _try(lambda line=line: setattr(line, "color", outline))
                _try(lambda line=line: setattr(line, "weight", 2))
        return True

    # ------------------------------------------------------------ records (attributes)

    def _record_attributes(self, name: Optional[str] = None) -> List[Any]:
        design = self._design()
        if name:
            return list(design.findAttributes(GROUP, name))
        found = _try(lambda: list(design.findAttributes(GROUP, "re:" + REC_PREFIX + ".*")))
        if found is None:
            found = [a for a in design.findAttributes(GROUP, "") if a.name.startswith(REC_PREFIX)]
        return found

    def list_records(self) -> List[Dict[str, Any]]:
        root = self._design().rootComponent
        grouped: Dict[str, Dict[str, Any]] = {}
        for attr in self._record_attributes():
            parent = _try(lambda attr=attr: attr.parent)
            if parent is None:
                continue  # the geometry it was on is gone
            data = _try(lambda attr=attr: json.loads(attr.value))
            if not isinstance(data, dict) or "id" not in data:
                continue
            entry = grouped.setdefault(data["id"], {"record": None, "entities": [], "doc": False, "loose": []})
            if parent == root and ("_doc" in data or "_loose" in data):
                entry["doc"] = entry["doc"] or bool(data.get("_doc"))
                entry["loose"] = data.get("_loose", [])
            else:
                entry["entities"].append(parent)
            entry["record"] = {k: v for k, v in data.items() if k not in ("_doc", "_loose")}
        records = []
        for entry in grouped.values():
            entities = list(entry["entities"])
            for token in entry["loose"]:
                entities.extend(self._find(token)[:1])
            if not entities and not entry["doc"]:
                continue  # all of its geometry was deleted
            record = entry["record"]
            described = [describe_entity(e) for e in entities]
            record["tokens"] = [d["token"] for d in described if d.get("token")]
            record["entities"] = [{k: d[k] for k in ("token", "type", "name", "body") if k in d} for d in described]
            records.append(record)
        return records

    def put_record(self, record: Dict[str, Any], tokens: List[str]) -> Dict[str, Any]:
        name = REC_PREFIX + str(record["id"])
        for attr in self._record_attributes(name):
            _try(lambda attr=attr: attr.deleteMe())
        value = json.dumps(record)
        loose = []
        for token in tokens:
            entities = self._find(token)
            if not entities or _try(lambda: entities[0].attributes.add(GROUP, name, value)) is None:
                loose.append(token)  # this kind of entity cannot hold attributes
        if not tokens or loose:
            marker = dict(record, _doc=not tokens, _loose=loose)
            self._design().rootComponent.attributes.add(GROUP, name, json.dumps(marker))
        return {"id": record["id"]}

    def delete_record(self, record_id: str) -> Dict[str, Any]:
        attrs = self._record_attributes(REC_PREFIX + str(record_id))
        for attr in attrs:
            _try(lambda attr=attr: attr.deleteMe())
        return {"deleted": bool(attrs)}

    # For the panel only (see the adapter contract), so not in ADAPTER_METHODS.
    def records_on(self, tokens: List[str]) -> List[Dict[str, Any]]:
        """The records stored on each entity, and on the body it is part of.

        Read straight from the entity's own attributes, without comparing tokens (Fusion can give one
        entity different tokens) or scanning every record, so it is quick enough for every click.
        """
        found = []
        for token in tokens:
            for entity in self._find(token)[:1]:
                body = _try(lambda entity=entity: entity.body)
                found.append({"token": token, "records": self._records_of(entity),
                              "body_records": self._records_of(body) if body is not None else []})
        return found

    def _records_of(self, entity: Any) -> List[Dict[str, Any]]:
        records = []
        for attr in _try(lambda: list(entity.attributes.itemsByGroup(GROUP)), []) or []:
            if not str(_try(lambda attr=attr: attr.name, "")).startswith(REC_PREFIX):
                continue
            data = _try(lambda attr=attr: json.loads(attr.value))
            if isinstance(data, dict) and "id" in data:
                records.append({k: v for k, v in data.items() if k not in ("_doc", "_loose")})
        return records

    # ------------------------------------------------------------ geometry

    def snapshot(self, tokens: List[str]) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for token in tokens:
            entities = self._find(token)
            result[token] = _try(lambda: fingerprint(entities[0])) if entities else None
        return result

    def bodies(self, detail: bool = False) -> List[Dict[str, Any]]:
        found = []
        for body in self._solid_bodies():
            info = {"token": body.entityToken, "name": body.name, "component": _try(lambda body=body: body.parentComponent.name),
                    "visible": bool(_try(lambda body=body: body.isVisible, True))}
            info.update({k: v for k, v in fingerprint(body).items() if k != "type"})
            if detail:
                faces = []
                if body.faces.count <= MAX_FACES_PER_BODY:
                    for face in body.faces:
                        shape = _try(lambda face=face: _face_fingerprint(face))
                        if shape:
                            faces.append(dict(shape, token=face.entityToken))
                info["faces"] = faces
            found.append(info)
        return found

    def measure(self, token_a: str, token_b: str) -> Dict[str, Any]:
        first, second = self._find(token_a), self._find(token_b)
        if not first or not second:
            raise AdapterError("not_found", "One of the entities no longer exists.")
        manager = self._app.measureManager
        try:
            distance = manager.measureMinimumDistance(first[0], second[0]).value * MM
        except Exception:  # noqa: BLE001
            raise AdapterError("cannot_measure", "Fusion could not measure between those two entities.") from None
        angle = _try(lambda: math.degrees(manager.measureAngle(first[0], second[0]).value))
        return {"distance_mm": round(distance, 5), "angle_deg": round(angle, 4) if angle is not None else None,
                "method": "minimum distance"}

    def parameters(self) -> List[Dict[str, Any]]:
        found = []
        for parameter in self._design().allParameters:
            unit = _try(lambda parameter=parameter: parameter.unit, "")
            entry = {"name": parameter.name, "expression": parameter.expression, "unit": unit,
                     "comment": _try(lambda parameter=parameter: parameter.comment, "")}
            if unit in ("mm", "cm", "m", "in", "ft"):
                entry["value_mm"] = round(parameter.value * MM, 5)
            elif unit in ("deg", "rad"):
                entry["value_deg"] = round(math.degrees(parameter.value), 5)
            else:
                entry["value"] = parameter.value
            found.append(entry)
        return found

    def timeline(self) -> List[Dict[str, Any]]:
        timeline = _try(lambda: self._design().timeline)
        if timeline is None:
            return []
        found = []
        for index in range(timeline.count):
            item = timeline.item(index)
            entity = _try(lambda item=item: item.entity)
            entry = {"index": index, "name": _try(lambda item=item: item.name, ""), "type": _short_type(entity) if entity else "",
                     "suppressed": bool(_try(lambda item=item: item.isSuppressed, False))}
            token = _try(lambda: entity.entityToken) if entity else None
            if token:
                entry["token"] = token
            found.append(entry)
        return found

    def interference(self) -> List[Dict[str, Any]]:
        bodies = [b for b in self._solid_bodies() if _try(lambda b=b: b.isVisible, True)]
        if len(bodies) < 2:
            return []
        collection = adsk.core.ObjectCollection.create()
        for body in bodies:
            collection.add(body)
        design = self._design()
        try:
            results = design.analyzeInterference(design.createInterferenceInput(collection))
        except Exception:  # noqa: BLE001
            raise AdapterError("interference_failed", "Fusion could not run the interference analysis.") from None
        found = []
        for result in results:
            one, two = result.entityOne, result.entityTwo
            found.append({"a": _try(lambda: one.entityToken), "b": _try(lambda: two.entityToken),
                          "a_name": _try(lambda: one.name), "b_name": _try(lambda: two.name),
                          "volume_mm3": round(_try(lambda: result.interferenceBody.volume, 0.0) * MM**3, 4)})
        return found

    def keepout_zone(self, token: str, clear_mm: float) -> Dict[str, Any]:
        """The space a keep-out reserves in front of a face, up to clear_mm away (zone dicts: see locks.py).

        A hole keeps its bore clear, plus clear_mm beyond its open end (for a through hole, the end
        facing the viewer): screw or tool access. A flat face keeps the column of space in front of it
        clear, exactly its own shape, starting just off its surface. Curved faces are refused.
        """
        entities = self._find(token)
        if not entities:
            raise AdapterError("not_found", "That geometry no longer exists.")
        face = entities[0]
        if _short_type(face) != "BRepFace":
            raise AdapterError("bad_request", "A keep-out zone is taken from a face.")
        anchor = _try(lambda: face.pointOnFace)
        if anchor is None:
            raise AdapterError("cannot_measure", "Fusion could not read that face.")
        depth, gap = float(clear_mm) / MM, ZONE_GAP_MM / MM
        body = face.body
        geometry = face.geometry

        def solid_at(point: List[float]) -> bool:
            where = _try(lambda: body.pointContainment(adsk.core.Point3D.create(*point)))
            return where == adsk.fusion.PointContainment.PointInsidePointContainment

        on = [anchor.x, anchor.y, anchor.z]
        if _surface_kind(geometry) == "cylinder":
            axis = _unit(_vec(geometry.axis))
            origin = [geometry.origin.x, geometry.origin.y, geometry.origin.z]
            rel = [on[i] - origin[i] for i in range(3)]
            radial = _unit([rel[i] - _dot(rel, axis) * axis[i] for i in range(3)]) if axis else None
            radius = geometry.radius
            nodes = self._face_nodes(face)
            if axis and radial and nodes and solid_at([on[i] + radial[i] * 0.05 for i in range(3)]):  # material outside it: a hole
                along = [_dot([n[i] - origin[i] for i in range(3)], axis) for n in nodes]
                low, high = min(along), max(along)

                def opens(t: float, sign: float) -> bool:  # nothing solid just past this end of the bore
                    return not any(solid_at([origin[i] + axis[i] * (t + sign * step) for i in range(3)])
                                   for step in (0.05, min(radius, depth)))

                low_open, high_open = opens(low, -1.0), opens(high, 1.0)
                eye = _try(lambda: self._app.activeViewport.camera.eye)
                if low_open and high_open and eye is not None:
                    # A through hole: keep clear the end facing you (where a screwdriver comes from),
                    # not the far side, which usually sits against the part it fastens to.
                    mid = [origin[i] + axis[i] * (low + high) / 2 for i in range(3)]
                    if _dot([eye.x - mid[0], eye.y - mid[1], eye.z - mid[2]], axis) >= 0:
                        low_open = False
                    else:
                        high_open = False
                low = low - depth if low_open else low + gap
                high = high + depth if high_open else high - gap
                start = [(origin[i] + axis[i] * low) * MM for i in range(3)]
                end = [(origin[i] + axis[i] * high) * MM for i in range(3)]
                return {"shape": "cylinder", "start_mm": start, "end_mm": end, "radius_mm": (radius - gap) * MM}

        if _surface_kind(geometry) != "plane":
            raise AdapterError("unsupported", "A keep-out zone is taken from a flat face or a hole. For a curved face, "
                               "pick a flat face or a hole next to the space, or a body that fills it.")
        normal = None
        result = _try(lambda: face.evaluator.getNormalAtPoint(anchor))
        if result and result[0]:
            normal = _unit(_vec(result[1]))
        if normal is None:
            raise AdapterError("cannot_measure", "Fusion could not find which way that face points.")
        if solid_at([on[i] + normal[i] * 0.05 for i in range(3)]):
            normal = [-c for c in normal]  # make sure it points out of the material
        # The exact outline of the face, swept out in front of it: a pocket floor of any shape keeps
        # only its own column of space, never a corner of the walls around it, and the space over a
        # boss or hole inside the face is left out.
        loops = list(face.loops)
        outer = next((l for l in loops if _try(lambda l=l: l.isOuter, False)), None)
        points = _loop_points(outer) if outer is not None else []
        if len(points) < 3:
            raise AdapterError("cannot_measure", "Fusion could not read the outline of that face.")
        world = min(([1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]), key=lambda w: abs(_dot(w, normal)))
        across = _unit([world[i] - _dot(world, normal) * normal[i] for i in range(3)]) or [1.0, 0, 0]
        up = _cross(normal, across)
        front = max(_dot([p[i] - on[i] for i in range(3)], normal) for p in points) + gap

        def lay_out(polygon: List[List[float]], inwards: float) -> List[List[float]]:
            flat = [[_dot([p[i] - on[i] for i in range(3)], across), _dot([p[i] - on[i] for i in range(3)], up)] for p in polygon]
            if sum(flat[i - 1][0] * flat[i][1] - flat[i][0] * flat[i - 1][1] for i in range(len(flat))) < 0:
                flat.reverse()  # counter-clockwise seen from in front
            return [[round((on[i] + across[i] * a + up[i] * b + normal[i] * front) * MM, 4) for i in range(3)]
                    for a, b in _inset(flat, inwards)]

        zone: Dict[str, Any] = {"shape": "prism", "outline_mm": lay_out(points, gap), "normal": [round(c, 7) for c in normal],
                                "depth_mm": float(clear_mm)}
        holes = [lay_out(hole, -gap) for hole in (_loop_points(l) for l in loops if l is not outer) if len(hole) >= 3]
        if holes:
            zone["holes_mm"] = holes
        return zone

    def _face_nodes(self, face: Any) -> List[List[float]]:
        """Points covering a face (cm): its display mesh, or a coarse mesh made for the purpose."""
        mesh = _try(lambda: face.meshManager.displayMeshes.bestMesh)
        if mesh is None or not _try(lambda: mesh.nodeCount, 0):
            calculator = _try(lambda: face.meshManager.createMeshCalculator())
            if calculator is not None:
                _try(lambda: calculator.setQuality(adsk.fusion.TriangleMeshQualityOptions.LowQualityTriangleMesh))
                mesh = _try(lambda: calculator.calculate())
        flat = list(_try(lambda: mesh.nodeCoordinatesAsDouble, []) or []) if mesh is not None else []
        return [flat[i:i + 3] for i in range(0, len(flat) - 2, 3)]

    def keepout_intrusions(self, specs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """True solid intersection between each keepout volume and every other body."""
        manager = adsk.fusion.TemporaryBRepManager.get()
        bodies = self._solid_bodies()
        found = []
        for spec in specs:
            zones = spec.get("zones") or []
            tools = [(tool, zone_bbox(zone)) for zone in zones for tool in [_zone_body(zone)] if tool is not None]
            if not zones:  # the space a body fills
                tokens = spec.get("tokens") or []
                entities = self._find(tokens[0]) if len(tokens) == 1 else []
                if entities and _short_type(entities[0]) == "BRepBody":
                    tool = _try(lambda: manager.copy(entities[0]))
                    if tool is not None:
                        tools = [(tool, spec["box_mm"])]
            exempt = set(spec.get("exempt", []))
            for body in bodies:
                token = body.entityToken
                if token in exempt:
                    continue
                box = _bbox(body)
                volume: Optional[float] = 0.0
                for tool, reach in tools:
                    if box and reach and bbox_overlap_volume(box, reach) <= 0:
                        continue  # nowhere near: no need for a boolean
                    target = _try(lambda body=body: manager.copy(body))
                    if target is None or not _try(lambda target=target, tool=tool: manager.booleanOperation(
                            target, tool, adsk.fusion.BooleanTypes.IntersectionBooleanType)):
                        volume = None
                        break
                    volume += _try(lambda target=target: target.volume, 0.0) * MM**3
                if not tools or volume is None:  # fall back to a bounding-box test
                    found.extend(keepout_intrusions_by_box([spec], [{"token": token, "name": body.name, "bbox_mm": box}]))
                elif volume > 1e-6:
                    found.append({"id": spec["id"], "body_token": token, "body_name": body.name,
                                  "volume_mm3": round(volume, 4), "method": "solid intersection"})
        return found

    # ------------------------------------------------------------ documents

    def start_revision(self) -> Dict[str, Any]:
        """Save a copy and continue in it. The original is left exactly as it was."""
        status = self.status()
        if status.get("is_working_copy"):
            return {"document": status["document"], "original": status.get("original"), "is_working_copy": True,
                    "note": "Already working in a copy."}
        document = self._app.activeDocument
        if not _try(lambda: document.isSaved, False) or _try(lambda: document.dataFile) is None:
            return self._adopt_empty_document(document)
        if _try(lambda: document.isModified, False):
            _try(lambda: document.save("Saved by Claude CAD before making a working copy"))
        base = re.sub(r"\s+v\d+$", "", document.name)
        base = re.sub(r"\s*\(Claude rev [^)]*\)$", "", base)  # a copy of a copy keeps the original's name
        name = f"{base} (Claude rev {time.strftime('%m%d-%H%M')})"
        try:
            document.saveAs(name, document.dataFile.parentFolder, "Claude CAD working copy", "")
        except Exception:  # noqa: BLE001
            raise AdapterError("copy_failed", "Fusion could not save a working copy of this design.") from None
        active = self._app.activeDocument
        if name not in _try(lambda: active.name, ""):
            # Never mark the original as a copy: that would let edits through on it.
            raise AdapterError("copy_failed", "The copy was saved but Fusion did not switch to it. Open it, then try again.")
        self._design().rootComponent.attributes.add(
            GROUP, COPY_ATTR, json.dumps({"original": base, "created": time.strftime("%Y-%m-%dT%H:%M:%S")}))
        # Save the marker with the copy. Unsaved, a crash would bring the copy back unmarked.
        saved = bool(_try(lambda: active.save("Marked as a Claude CAD working copy"), False))
        return {"document": active.name, "original": base, "is_working_copy": True, "marker_saved": saved}

    def _adopt_empty_document(self, document: Any) -> Dict[str, Any]:
        """A new, never-saved design with nothing in it has no original to protect, so it can
        simply be saved and used as the working copy. Anything with content must be saved by
        the user first, so their work exists untouched before Claude changes a copy of it."""
        root = self._design().rootComponent
        has_content = bool(self._solid_bodies()) or any(sk.sketchCurves.count for sk in root.sketches) or root.occurrences.count
        if has_content:
            raise AdapterError("unsaved", "Save this design to a Fusion project first, so a copy can be made of it.")
        folder = _try(lambda: self._app.data.activeProject.rootFolder)
        if folder is None:
            raise AdapterError("unsaved", "Save this design to a Fusion project first (there is no active project to save into).")
        name = f"Claude CAD part {time.strftime('%m%d-%H%M')}"
        try:
            document.saveAs(name, folder, "Created by Claude CAD from an empty design", "")
        except Exception:  # noqa: BLE001
            raise AdapterError("unsaved", "Fusion could not save the new design. Save it yourself (Cmd+S), then try again.") from None
        active = self._app.activeDocument
        if name not in _try(lambda: active.name, ""):
            raise AdapterError("copy_failed", "The design was saved but Fusion did not switch to it. Open it, then try again.")
        self._design().rootComponent.attributes.add(
            GROUP, COPY_ATTR, json.dumps({"original": None, "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "from_empty": True}))
        saved = bool(_try(lambda: active.save("Marked as a Claude CAD working copy"), False))
        return {"document": active.name, "original": None, "is_working_copy": True, "marker_saved": saved,
                "note": "The design was empty and unsaved, so it was saved and is used directly."}

    def export_step(self, path: str) -> Dict[str, Any]:
        real = _under_state_dir(path)
        os.makedirs(os.path.dirname(real), exist_ok=True)
        design = self._design()
        manager = design.exportManager
        if not manager.execute(manager.createSTEPExportOptions(real, design.rootComponent)):
            raise AdapterError("export_failed", "Fusion could not export a STEP file.")
        return {"path": real}

    def import_step(self, path: str, name: str) -> Dict[str, Any]:
        if not self.status().get("is_working_copy"):
            raise AdapterError("not_a_copy", "Geometry is only added to a working copy, never the original.")
        if not path.lower().endswith((".step", ".stp")) or not os.path.isfile(path):
            raise AdapterError("bad_path", "That is not a STEP file on this machine.")
        before = {b.entityToken for b in self._solid_bodies()}
        manager = self._app.importManager
        try:
            manager.importToTarget(manager.createSTEPImportOptions(path), self._design().rootComponent)
        except Exception:  # noqa: BLE001
            raise AdapterError("import_failed", "Fusion could not import that STEP file.") from None
        tokens = [b.entityToken for b in self._solid_bodies() if b.entityToken not in before]
        return {"tokens": tokens, "name": name}

    def insert_reference_box(self, name: str, size_mm: List[float]) -> Dict[str, Any]:
        """A translucent block the size of the accessory, with its minimum corner at the origin."""
        if not self.status().get("is_working_copy"):
            raise AdapterError("not_a_copy", "Geometry is only added to a working copy, never the original.")
        design = self._design()
        length, width, height = [float(v) / MM for v in size_mm]
        box = adsk.core.OrientedBoundingBox3D.create(
            adsk.core.Point3D.create(length / 2, width / 2, height / 2),
            adsk.core.Vector3D.create(1, 0, 0), adsk.core.Vector3D.create(0, 1, 0), length, width, height)
        solid = adsk.fusion.TemporaryBRepManager.get().createBox(box)
        occurrence = design.rootComponent.occurrences.addNewComponent(adsk.core.Matrix3D.create())
        component = occurrence.component
        component.name = name
        if design.designType == adsk.fusion.DesignTypes.ParametricDesignType:
            base = component.features.baseFeatures.add()
            base.startEdit()
            body = component.bRepBodies.add(solid, base)
            base.finishEdit()
        else:
            body = component.bRepBodies.add(solid)
        body.name = name
        _try(lambda: setattr(body, "opacity", 0.45))
        return {"tokens": [body.entityToken], "name": name}

    def sketch_brief(self, token: str) -> Dict[str, Any]:
        entities = self._find(token)
        if not entities or _short_type(entities[0]) != "Sketch":
            raise AdapterError("not_found", "That is not a sketch. Select the sketch in the browser.")
        sketch = entities[0]
        curves = []
        for curve in sketch.sketchCurves:
            entry = {"token": curve.entityToken, "type": _short_type(curve),
                     "length_mm": round(_try(lambda curve=curve: curve.length, 0.0) * MM, 4),
                     "construction": bool(_try(lambda curve=curve: curve.isConstruction, False)),
                     "bbox_mm": _bbox(curve)}
            radius = _try(lambda curve=curve: curve.radius)
            if radius:
                entry["radius_mm"] = round(radius * MM, 4)
            curves.append(entry)
        dimensions = []
        for dimension in sketch.sketchDimensions:
            parameter = _try(lambda dimension=dimension: dimension.parameter)
            if parameter:
                dimensions.append({"token": _try(lambda dimension=dimension: dimension.entityToken), "name": parameter.name,
                                   "expression": parameter.expression})
        return {"token": token, "name": sketch.name, "curves": curves, "dimensions": dimensions,
                "profile_count": _try(lambda: sketch.profiles.count, 0),
                "fully_constrained": _try(lambda: sketch.isFullyConstrained), "bbox_mm": _bbox(sketch)}

    # ------------------------------------------------------------ display

    def _clear_overlay(self) -> None:
        for group in self._overlay_groups:
            _try(lambda group=group: group.deleteMe())
        self._overlay_groups = []

    def set_overlay(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Tint geometry with custom graphics. Nothing in the design itself is changed."""
        self._clear_focus()
        self._clear_overlay()
        if not items:
            _try(lambda: self._app.activeViewport.refresh())
            return {"drawn": 0}
        group = _inert(self._design().rootComponent.customGraphicsGroups.add())
        self._overlay_groups.append(group)
        drawn, seen = 0, set()
        for item in items:
            alpha = int(255 * float(item.get("opacity", 0.6)))
            for zone in item.get("zones") or []:  # keep-out zones: the reserved space itself
                if self._draw_zone(group, zone, item["rgb"], alpha):
                    drawn += 1
            effects = _effects(item["rgb"], alpha)
            for token in item.get("tokens", []):
                if token in seen:
                    continue  # one tint per entity: stacked tints muddy the colour
                for entity in self._find(token)[:1]:
                    if self._tint(group, entity, effects):
                        seen.add(token)
                        drawn += 1
        # Markups view: each annotation's flag, stacked where several share one entity.
        stacked: Dict[str, int] = {}
        for item in items:
            if not item.get("label"):
                continue
            token = item.get("label_token") or (item.get("tokens") or [None])[0]
            point = _p(item["label_point_mm"]) if item.get("label_point_mm") else self._anchor(token) if token else None
            if point is None:
                continue
            key = token or str(item.get("label_point_mm"))
            lift = FLAG_LIFT_LINES + 2 * stacked.get(key, 0)
            if self._draw_flag(group, point, str(item["label"]), item["rgb"], lift):
                stacked[key] = stacked.get(key, 0) + 1
        _try(lambda: self._app.activeViewport.refresh())
        return {"drawn": drawn}

    # For the panel only (see the adapter contract), so not in ADAPTER_METHODS.
    def show_flags(self, flags: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Show each name on a small flag standing off its geometry, replacing the flags shown before.

        Flags are for clicking around the model: none are drawn while one of Fusion's own commands is open.
        """
        had = self._flag_group is not None
        self._clear_flags()
        shown = 0
        if flags and _try(lambda: self._ui.activeCommand) in (IDLE_COMMAND, None):
            group = _inert(self._design().rootComponent.customGraphicsGroups.add())
            self._flag_group = group
            for flag in flags:
                text = str(flag.get("text") or "").strip()
                point = _p(flag["point_mm"]) if flag.get("point_mm") else self._anchor(str(flag.get("token") or ""))
                rgb = flag.get("rgb") if isinstance(flag.get("rgb"), list) and len(flag["rgb"]) == 3 else LABEL_RGB
                if text and point is not None and self._draw_flag(group, point, text, rgb):
                    shown += 1
        if had or self._flag_group is not None:  # most clicks have nothing to flag: leave the view alone
            _try(lambda: self._app.activeViewport.refresh())
        return {"shown": shown}

    def _clear_flags(self) -> None:
        if self._flag_group is not None:
            _try(lambda: self._flag_group.deleteMe())
            self._flag_group = None

    def _anchor(self, token: str) -> Any:
        """Where a flag stands when there is no picked point: on the entity, facing the viewer for a body."""
        found = self._find(token)
        if not found:
            return None
        entity, point = found[0], None
        kind = _short_type(entity)
        if kind == "BRepFace":
            point = _try(lambda: entity.pointOnFace)
        elif kind == "BRepEdge":
            point = _try(lambda: entity.pointOnEdge)
        elif kind == "BRepVertex":
            point = _try(lambda: entity.geometry)
        elif kind == "BRepBody":
            eye = _try(lambda: self._app.activeViewport.camera.eye)
            faces = (_try(lambda: list(entity.faces), []) or [])[:300]
            points = [p for p in (_try(lambda face=face: face.pointOnFace) for face in faces) if p is not None]
            if points:
                point = min(points, key=lambda p: p.distanceTo(eye)) if eye is not None else points[0]
        box = None if point is not None else _try(lambda: entity.boundingBox)
        if box is not None:
            low, high = box.minPoint, box.maxPoint
            point = adsk.core.Point3D.create((low.x + high.x) / 2, (low.y + high.y) / 2, (low.z + high.z) / 2)
        return point

    def _draw_flag(self, group: Any, anchor: Any, text: str, rgb: List[int], lift: int = FLAG_LIFT_LINES) -> bool:
        """A pole standing up from the point with the name on a tag at its top, like a flag.

        Drawn in a group of its own placed at the point, laid out in view units around (0, 0, 0),
        turned to face the viewer and kept the same size at any zoom. (Fusion turns graphics about
        their own origin; a billboard's anchor point is retired.) A text's own offset would be taken
        in model space, so the name is lifted by ending it with blank lines instead: text grows
        upwards from its last line. Every part shows through the model, so nothing hides the flag.
        lift: how many text lines up the tag sits; a higher one stacks above another flag.
        """
        flag = _inert(_try(lambda: group.addGroup()))
        if flag is None:
            return False
        place = adsk.core.Matrix3D.create()
        place.translation = adsk.core.Vector3D.create(anchor.x, anchor.y, anchor.z)
        flag.transform = place
        flag.billBoarding = adsk.fusion.CustomGraphicsBillBoard.create(None)
        flag.viewScale = adsk.fusion.CustomGraphicsViewScale.create(1.0, adsk.core.Point3D.create(0, 0, 0))

        here = adsk.core.Matrix3D.create()
        probe = _try(lambda: flag.addText(text, FLAG_FONT, FLAG_TEXT, here))  # the name's own height
        name = _try(lambda: flag.addText(" " + text + "\n " * max(1, lift), FLAG_FONT, FLAG_TEXT, here))
        if probe is None or name is None:
            _try(lambda: flag.deleteMe())
            return False
        own = float(_try(lambda: probe.height, 0.0) or FLAG_TEXT)
        _try(lambda: probe.deleteMe())
        top_ink = float(_try(lambda: name.height, 0.0) or (lift * 1.1 + 1) * FLAG_TEXT)
        width = float(_try(lambda: name.width, 0.0) or 0.6 * FLAG_TEXT * (len(text) + 1))
        low, high, right = top_ink - own - FLAG_PAD, top_ink + FLAG_PAD, width + FLAG_PAD

        def at(x: float, y: float) -> Any:
            return adsk.core.Point3D.create(x, y, 0)

        tag = _try(lambda: flag.addMesh(adsk.fusion.CustomGraphicsCoordinates.create(
            [0, low, 0, right, low, 0, right, high, 0, 0, high, 0]), [0, 1, 2, 0, 2, 3], [], []))
        pole = _try(lambda: flag.addCurve(adsk.core.Line3D.create(at(0, 0), at(0, high))))
        dot = _try(lambda: flag.addBRepBody(adsk.fusion.TemporaryBRepManager.get().createSphere(at(0, 0), FLAG_DOT)))
        fill, line = _effects(rgb, 255)
        white = adsk.core.Color.create(255, 255, 255, 255)
        solid = adsk.core.Color.create(rgb[0], rgb[1], rgb[2], 255)
        for part, effect, through, priority in ((tag, fill, solid, 1), (pole, line, solid, 2), (dot, fill, solid, 2),
                                                (name, adsk.fusion.CustomGraphicsSolidColorEffect.create(white), white, 3)):
            if part is None:
                continue
            _inert(part)
            _try(lambda part=part, effect=effect: setattr(part, "color", effect))
            _try(lambda part=part, through=through: setattr(
                part, "showThrough", adsk.fusion.CustomGraphicsShowThroughColorEffect.create(through, 1.0)))
            _try(lambda part=part, priority=priority: setattr(part, "depthPriority", priority))
        _try(lambda: setattr(pole, "weight", 2))
        return True

    def show_stress_map(self, path: str) -> Dict[str, Any]:
        """Experimental: draw FEA von Mises stress as a coloured surface over the model."""
        real = _under_state_dir(path)
        try:
            with open(real, encoding="utf-8") as handle:
                data = json.load(handle)
            nodes, stress = data["nodes"], data["von_mises"]
            top = max(stress) or 1.0
            coords, colours = [], []
            for (x, y, z), value in zip(nodes, stress):
                coords.extend([x / MM, y / MM, z / MM])
                t = max(0.0, min(1.0, value / top))
                colours.extend([int(255 * min(1, 2 * t)), int(255 * min(1, 2 * (1 - t))), 0, 255])  # green -> yellow -> red
            points = adsk.fusion.CustomGraphicsCoordinates.create(coords)
            points.colors = colours
            group = self._design().rootComponent.customGraphicsGroups.add()
            self._overlay_groups.append(group)
            mesh = group.addMesh(points, [i for tri in data["triangles"] for i in tri], [], [])
            mesh.color = adsk.fusion.CustomGraphicsVertexColorEffect.create()
            _try(lambda: setattr(mesh, "depthPriority", 2))
            _try(lambda: self._app.activeViewport.refresh())
            return {"shown": True, "max_von_mises_mpa": top}
        except AdapterError:
            raise
        except Exception as exc:  # noqa: BLE001
            return {"shown": False, "reason": f"Could not draw the stress map ({type(exc).__name__})."}

    def notify_panel(self, event: str) -> Dict[str, Any]:
        if self._notify:
            _try(lambda: self._notify(str(event)))
        return {"ok": True}


class _JobHandler(adsk.core.CustomEventHandler):
    def __init__(self, runner: "MainThreadRunner"):
        super().__init__()
        self._runner = runner

    def notify(self, args: adsk.core.CustomEventArgs) -> None:
        self._runner.run_job(args.additionalInfo)


class MainThreadRunner:
    """Runs bridge requests on Fusion's main thread. Only adapter methods are reachable."""

    def __init__(self, app: adsk.core.Application, event_id: str, host: FusionHost):
        self._app = app
        self._event_id = event_id
        self._host = host
        self._jobs: Dict[str, dict] = {}
        self._lock = threading.Lock()
        self._event = app.registerCustomEvent(event_id)
        self._handler = _JobHandler(self)
        self._event.add(self._handler)

    def close(self) -> None:
        _try(lambda: self._event.remove(self._handler))
        self._app.unregisterCustomEvent(self._event_id)

    def dispatch(self, method: str, params: dict) -> Any:
        """Called from a socket thread."""
        if method not in ADAPTER_METHODS:
            raise BridgeError("unknown_method", "Unknown method.")
        job_id = uuid.uuid4().hex
        job = {"method": method, "params": params, "done": threading.Event()}
        with self._lock:
            self._jobs[job_id] = job
        try:
            self._app.fireCustomEvent(self._event_id, job_id)
            if not job["done"].wait(SLOW_TIMEOUT_S.get(method, DEFAULT_TIMEOUT_S)):
                raise BridgeError("timeout", "Fusion did not respond in time (it may be busy in a command).")
        finally:
            with self._lock:
                self._jobs.pop(job_id, None)
        if "error" in job:
            raise job["error"]
        return job.get("result")

    def run_job(self, job_id: str) -> None:
        """Called on the main thread by the custom event."""
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return
        try:
            job["result"] = getattr(self._host, job["method"])(**job["params"])
        except AdapterError as exc:
            job["error"] = BridgeError(exc.code, exc.message)
        except TypeError:
            job["error"] = BridgeError("bad_request", "Wrong parameters for that method.")
        except Exception as exc:  # noqa: BLE001
            job["error"] = BridgeError("internal", f"{type(exc).__name__} in Fusion handler.")
        finally:
            job["done"].set()
