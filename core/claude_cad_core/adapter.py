"""The CAD adapter contract.

The workspace (``workspace.py``) holds every rule; an adapter only answers
questions about geometry and stores records. Fusion is one adapter (the add-in
implements these methods directly, and the MCP server reaches them over the
bridge). ``adapters/`` holds others.

All lengths are millimetres, areas mm^2, volumes mm^3, angles degrees.

Fingerprints are plain dicts describing an entity's shape. Two fingerprints of
an untouched entity must compare equal within tolerance. Common keys:
  type, area_mm2, length_mm, volume_mm3, bbox_mm [minx,miny,minz,maxx,maxy,maxz],
  centroid_mm, normal, point_mm (planes), axis, origin_mm, radius_mm, convex
  (cylinders).

Body dicts (``bodies``): token, name, component, volume_mm3, area_mm2, bbox_mm,
and with detail=True a ``faces`` list of {token, **fingerprint}.

Records are JSON dicts with at least {id, kind}. The adapter stores each record
on the entities given by ``tokens`` (or on the document when empty) and returns
them from ``list_records`` with current ``tokens`` and ``entities`` added.

Keep-out zones (``keepout_zone``, ``keepout_intrusions``, overlay items) use
the zone dicts described in ``locks.py``.

The panel may also call these on an adapter that has them. They are for the
person at the panel only and are not forwarded over the bridge:

- ``pick_whole_bodies(on)``, ``clear_selection()``: while whole-body picking
  is on, a picked face, edge or corner stands for its whole body (clicking
  otherwise picks faces, edges and corners as usual).
"""

from __future__ import annotations

# Methods the bridge will forward. Anything else is refused.
ADAPTER_METHODS = (
    "status",
    "get_selection",
    "describe",
    "highlight",
    "clear_highlight",
    "list_records",
    "put_record",
    "delete_record",
    "snapshot",
    "bodies",
    "measure",
    "parameters",
    "timeline",
    "interference",
    "keepout_zone",
    "keepout_intrusions",
    "start_revision",
    "export_step",
    "import_step",
    "insert_reference_box",
    "sketch_brief",
    "set_overlay",
    "show_stress_map",
    "notify_panel",
)


class AdapterError(Exception):
    """A failure that is safe to show to the user and the model."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message
