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
from claude_cad_core.locks import keepout_intrusions_by_box
from claude_cad_core.paths import state_dir

from .bridge import PROTOCOL_VERSION, BridgeError
from .picking import PickTool

ADDIN_VERSION = "0.2.0"
GROUP = "ClaudeCAD"
REC_PREFIX = "rec_"
PROJECT_ATTR = "project_id"
COPY_ATTR = "working_copy"
MM = 10.0
MAX_FACES_PER_BODY = 3000
HIGHLIGHT_RGB = [255, 170, 0]
TINT_OFFSET_CM = 0.003  # 0.03 mm: enough to sit cleanly on the surface, too little to see
CORNER_MARK_PX = 6.0  # corners are marked with a ball this many pixels in radius, at any zoom
DEFAULT_TIMEOUT_S = 30.0
SLOW_TIMEOUT_S = {"start_revision": 170.0, "export_step": 110.0, "import_step": 110.0, "interference": 110.0}


def _try(getter: Callable[[], Any], default: Any = None) -> Any:
    try:
        return getter()
    except Exception:  # noqa: BLE001 - many properties exist on some entity types only
        return default


def _short_type(entity: Any) -> str:
    return str(_try(lambda: entity.objectType, "Unknown")).split("::")[-1]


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
        self.picker = PickTool(app, self._find, lambda: notify("selection") if notify else None)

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
            self._settle()
            project_id = uuid.uuid4().hex
            design.rootComponent.attributes.add(GROUP, PROJECT_ATTR, project_id)
        copy = _try(lambda: json.loads(self._root_attr(COPY_ATTR) or "null"))
        info.update({"project_id": project_id, "is_working_copy": bool(copy),
                     "original": (copy or {}).get("original"),
                     "parametric": design.designType == adsk.fusion.DesignTypes.ParametricDesignType})
        return info

    def get_selection(self) -> Dict[str, Any]:
        document = _try(lambda: self._app.activeDocument.name)
        if self.picker.running:  # what the pick command holds
            items = [describe_entity(entity) for token in self.picker.tokens() for entity in self._find(token)[:1]]
            return {"document": document, "units": "mm", "count": len(items), "items": items, "picking": self.picker.level}
        self.picker.restore_selection()
        selections = self._ui.activeSelections
        items = []
        for index in range(selections.count):
            selection = selections.item(index)
            info = describe_entity(selection.entity)
            point = _try(lambda: selection.point)
            if point is not None:
                info["pick_point_mm"] = _pt(point)
            items.append(info)
        return {"document": document, "units": "mm", "count": len(items), "items": items, "picking": None}

    # Picking by kind: for the panel only, so not in ADAPTER_METHODS (see picking.py).
    def start_pick(self, level: str) -> Dict[str, Any]:
        return self.picker.start(level)

    def stop_pick(self) -> Dict[str, Any]:
        self.picker.finish()
        self.picker.restore_selection()
        return {"picking": None}

    def clear_selection(self) -> Dict[str, Any]:
        running = self.picker.running
        self.picker.clear()
        if not running:
            _try(lambda: self._ui.activeSelections.clear())
        return {"cleared": True}

    def _settle(self) -> None:
        """Close the pick command before writing to the design: a cancelled command would undo the write."""
        if self.picker.running:
            self.picker.finish()

    def describe(self, tokens: List[str]) -> List[Dict[str, Any]]:
        return [describe_entity(entity) for token in tokens for entity in self._find(token)[:1]]

    def highlight(self, tokens: List[str], rgb: Optional[List[int]] = None) -> Dict[str, Any]:
        """Show only these entities tinted, hiding the other tints while it lasts.

        Drawn as depth-correct graphics rather than by selecting, so nothing shows through
        the geometry in front of it and the user's own selection is left alone.
        """
        self._clear_focus()
        if not tokens:
            return {"highlighted": 0, "missing": []}
        colour = rgb if (isinstance(rgb, list) and len(rgb) == 3) else HIGHLIGHT_RGB
        group = self._design().rootComponent.customGraphicsGroups.add()
        self._focus_group = group
        effect = adsk.fusion.CustomGraphicsSolidColorEffect.create(adsk.core.Color.create(colour[0], colour[1], colour[2], 235))
        highlighted, missing = 0, []
        for token in tokens:
            drawn = False
            for entity in self._find(token)[:1]:
                drawn = self._tint(group, entity, effect)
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

    def _tint(self, group: Any, entity: Any, effect: Any) -> bool:
        """Draw one entity in a colour without it showing through nearer geometry.

        Faces and bodies are drawn as their own display mesh pushed out a hair along the
        surface normals, with ordinary depth testing. (Drawing "always on top" avoids
        flicker but makes hidden geometry bleed through whatever is in front.)
        """
        kind = _short_type(entity)
        graphic = None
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
        _try(lambda: setattr(graphic, "color", effect))
        _try(lambda: setattr(graphic, "weight", 4 if kind == "BRepEdge" else 3))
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
        self._settle()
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
        self._settle()
        attrs = self._record_attributes(REC_PREFIX + str(record_id))
        for attr in attrs:
            _try(lambda attr=attr: attr.deleteMe())
        return {"deleted": bool(attrs)}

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

    def keepout_intrusions(self, specs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """True solid intersection between each keepout volume and every other body."""
        manager = adsk.fusion.TemporaryBRepManager.get()
        bodies = self._solid_bodies()
        found = []
        for spec in specs:
            tool = None
            tokens = spec.get("tokens") or []
            if len(tokens) == 1:
                entities = self._find(tokens[0])
                if entities and _short_type(entities[0]) == "BRepBody":
                    tool = _try(lambda: manager.copy(entities[0]))
            if tool is None:
                x0, y0, z0, x1, y1, z1 = [v / MM for v in spec["box_mm"]]
                box = adsk.core.OrientedBoundingBox3D.create(
                    adsk.core.Point3D.create((x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2),
                    adsk.core.Vector3D.create(1, 0, 0), adsk.core.Vector3D.create(0, 1, 0), x1 - x0, y1 - y0, z1 - z0)
                tool = _try(lambda: manager.createBox(box))
            exempt = set(spec.get("exempt", []))
            for body in bodies:
                token = body.entityToken
                if token in exempt:
                    continue
                volume = None
                if tool is not None:
                    target = _try(lambda body=body: manager.copy(body))
                    if target is not None and _try(lambda: manager.booleanOperation(
                            target, tool, adsk.fusion.BooleanTypes.IntersectionBooleanType)):
                        volume = _try(lambda: target.volume * MM**3)
                if volume is None:  # fall back to a bounding-box test
                    hits = keepout_intrusions_by_box([spec], [{"token": token, "name": body.name, "bbox_mm": _bbox(body)}])
                    found.extend(hits)
                elif volume > 1e-6:
                    found.append({"id": spec["id"], "body_token": token, "body_name": body.name,
                                  "volume_mm3": round(volume, 4), "method": "solid intersection"})
        return found

    # ------------------------------------------------------------ documents

    def start_revision(self) -> Dict[str, Any]:
        """Save a copy and continue in it. The original is left exactly as it was."""
        self._settle()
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
        self._settle()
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
        self._settle()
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
        group = self._design().rootComponent.customGraphicsGroups.add()
        self._overlay_groups.append(group)
        drawn, seen = 0, set()
        for item in items:
            red, green, blue = item["rgb"]
            alpha = int(255 * float(item.get("opacity", 0.6)))
            effect = adsk.fusion.CustomGraphicsSolidColorEffect.create(adsk.core.Color.create(red, green, blue, alpha))
            for token in item.get("tokens", []):
                if token in seen:
                    continue  # one tint per entity: stacked tints muddy the colour
                for entity in self._find(token)[:1]:
                    if self._tint(group, entity, effect):
                        seen.add(token)
                        drawn += 1
        _try(lambda: self._app.activeViewport.refresh())
        return {"drawn": drawn}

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
