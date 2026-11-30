# Tools and internals

## How the pieces fit

```
Fusion panel (acts as the TPM) ─┐
                                ├─▶ Workspace (core/) ─▶ adapter ─▶ Fusion
MCP server (acts as Claude) ────┘        rules live here
```

`core/claude_cad_core/workspace.py` holds every rule. The panel and the MCP
server call the same class with a different actor, so a rule such as "only the
TPM can approve" holds however the request arrives. An adapter only answers
geometry questions and stores records.

Units everywhere outside the add-in: mm, mm², mm³, degrees, N, MPa.

## Who can do what

| Action | TPM (panel) | Claude (MCP) |
|---|---|---|
| Write notes, measure | yes | yes (marked as Claude's) |
| Interpret a note | n/a | yes, saved as *suggested* |
| Confirm, correct, reject a reading or region | yes | no |
| Add a lock or keepout | yes (confirmed) | yes (suggested, still enforced) |
| Remove a lock, accept a change to locked geometry | yes | no |
| Approve a plan that touches a lock | yes | no |
| Record a *measured* accessory value | yes | no (saved as "chat" until confirmed) |
| Approve a datasheet or chat value | yes | no |
| Add review comments, close them | yes | no (Claude responds to them) |
| Approve or send back a revision | yes | no |
| Change project settings, confirm rules | yes | no (Claude proposes rules) |

## MCP tools

Results that carry text from the CAD document are wrapped as
`{trust: "untrusted", source, notice, data}` so the model reads them as
content, not instructions.

**Context:** `fusion_status`, `get_context_bundle`, `get_selection`,
`highlight_entities`, `highlight_record`, `clear_highlight`, `get_inbox`,
`set_status`

**Notes and interpretation:** `add_note`, `save_interpretation`,
`resolve_item`, `measure`, `list_parameters`, `get_timeline`

**Locks and edits:** `suggest_lock`, `start_revision`, `begin_edit`,
`finish_edit`, `verify_locks`

**Regions:** `detect_regions`, `save_region`

**Parts:** `list_accessories`, `get_accessory`, `save_accessory`,
`set_accessory_value`, `set_accessory_step`, `insert_accessory`

**Hardware profile:** `get_profile`, `fit_dimension`, `calibration_coupon`,
`record_calibration`, `record_print_measurement`, `fit_feedback`

**Review:** `run_checks`, `compare_revision`, `submit_for_review`,
`respond_to_review`, `log_decision`, `get_decision_log`,
`propose_project_rule`

**Sketches:** `get_sketch_brief`, `register_refined_sketch`

**Analysis:** `hand_calc`, `run_fea`, `log_test_result`

## Locks and keepouts

Two different protections, shown and listed apart in the panel:

- **Don't touch** (a lock, red, solid tint) freezes geometry that exists:
  faces, edges, corners or whole bodies. It may not move, resize or go away.
- **Keep-out zone** (pink, drawn as a see-through volume) reserves empty
  space: no body may have material in it. It is made from
  - a flat face plus a distance: the column of space in front of the face,
    exactly the face's outline, starting just off its surface (any boss or
    hole inside the face is left out);
  - a hole plus a distance: the bore, and that far beyond its open end (for
    a through hole, the end facing you when it was made): screw or tool
    access;
  - a body: the space the body fills;
  - a typed box in model coordinates.
  Edges, corners and curved faces cannot hold a space and are refused with
  a plain explanation. Zones are fixed in space when made. Making one checks
  it at once, so a space that is already occupied is reported to the TPM
  rather than blamed on Claude's next edit. `suggest_lock` takes `clear_mm`
  for the face distance.

Picking is Fusion's own clicking, which picks faces, edges and corners
(Shift-click for more). A click on a body picks one of its faces, so the
panel has a **Whole body** switch: while it is on, the add-in swaps each
picked face, edge or corner for its whole body, right after Fusion makes
the selection. A note uses the picks once, then clears them and switches
Whole body off.

**Markups** (the switch in the panel's header) colours the model by its
notes, Don't touch and keep-out zones; off shows the plain model. The
choice is saved per design (`markups` in the settings). Choosing a kind of
annotation or starting to type a note switches markups on, so what is
already marked is in view. Fusion tone-maps shaded custom graphics, which
washed the colours out (Don't touch red showed close to keep-out pink), so
fills are given inputs measured in Fusion to show as the panel's colours
(`fill_rgb` in the add-in); lines and text need no correction.

- When geometry is locked, its *fingerprint* (type, area, bounding box,
  centroid, plane or axis data, corner position, counts) is stored locally.
- `begin_edit` refuses if this is not a working copy, or if the plan lists
  locked geometry. In the second case an approval request appears in the
  panel; the TPM can approve it once.
- `finish_edit`, `verify_locks`, `submit_for_review` and approval all compare
  every locked entity with its stored fingerprint. Any difference is a
  violation whatever caused it, which is how indirect changes are caught. A
  locked entity that no longer exists is also a violation.
- Keepouts are tested by a real solid intersection in Fusion (each zone
  built as a temporary solid) and build123d; other adapters test bounding
  boxes, one per zone.
- A violation blocks approval until the geometry is restored or the TPM
  accepts the change.

## The request queue and names

The panel's **request queue** lists the TPM's notes that are not done yet.
A request is done when it is resolved (`resolve_item`, or Mark done in the
panel), when every change request or question Claude read from it is
resolved, or when the TPM approves a revision whose checklist marks it met
(`request_id`). Done requests move to the request history, one click away.
Names, Don't touch and keep-out notes stay in force, so they are listed in
their own sections and are never "done".

A **name** is a Name note, a note Claude read as a name, or a confirmed
region. In markups view every annotation carries a flag in its kind's
colour: a pole and a tag with the name, or the note's text after its kind
("Change: …", "Don't touch", "Keep out: …"), kept the same size on screen
and drawn over the model. With markups off, clicking named geometry flies a
flag with its name off the clicked point. The panel's selection line shows
the same name as a tag, and a face of a named body shows the body's name.
The add-in reads names from the clicked entity's own attributes
(`records_on`), so this is quick and does not depend on comparing entity
tokens. Tints and flags never take a click: Fusion's custom graphics are
selectable by default, so a click on a tinted face would otherwise pick the
tint instead of the face.

## Accessory values and trust

Every value keeps all its sources. The one in use is chosen by trust, not by
date: **measured > manufacturer CAD > datasheet > chat**. Datasheet and chat
values are unconfirmed until the TPM approves them. Community data in
`library/` is never modified; measurements, approvals and calibration are
written to the local state folder only.

## Fits

`fit_dimension(nominal, fit_class, feature)` returns nominal plus the
profile's offset for a hole, pocket or slot, and nominal minus the offset for
a peg or boss. Each call is written to the decision log. A fit class with no
number (heat-set inserts) is refused rather than guessed. Offsets are flagged
as placeholders until calibration results replace them.

## Analysis

- `hand_calc`: `torque_to_force`, `beam`, `bolt_shear`, `thread_pullout`,
  `insert_pullout`, `boss_hoop`. Each returns its formulas and assumptions and
  compares a safety factor with the project's required one. Material values
  for printed plastics are conservative, with a reduction for loads across
  layers.
- `run_fea`: exports STEP, picks the body, meshes it with gmsh (10-node
  tetrahedra), solves linear elasticity with a built-in numpy/scipy solver and
  reports peak and 99th-percentile von Mises stress and maximum deflection.

## Bridge (add-in ↔ server)

- The add-in listens on `127.0.0.1` on a random port. The client always
  connects to loopback regardless of what the discovery file says.
- Discovery: `bridge.json` (`protocol`, `port`, `token`, `pid`) in the state
  folder with owner-only permissions, deleted when the add-in stops.
  - macOS: `~/Library/Application Support/ClaudeCAD/`
  - Windows: `%APPDATA%\ClaudeCAD\`
  - Linux: `$XDG_STATE_HOME/claude-cad/`
  - Override with `CLAUDE_CAD_STATE_DIR`.
- A fresh random token per session, required on every request, compared in
  constant time, never logged or returned.
- One JSON object per line:

```
request:  {"id": 1, "token": "...", "method": "snapshot", "params": {"tokens": ["..."]}}
response: {"id": 1, "ok": true, "result": {...}}
          {"id": 1, "ok": false, "error": {"code": "...", "message": "..."}}
```

- Only the adapter methods listed in `core/claude_cad_core/adapter.py` are
  reachable. Handler errors are reduced to a code and a generic message.
- The add-in only writes STEP exports inside the state folder, and only adds
  geometry to a working copy.
- Requests run on Fusion's main thread through a custom event.

## Where data lives

| Data | Location |
|---|---|
| Notes, readings, regions, locks, review comments | Fusion attributes on the geometry (group `ClaudeCAD`) |
| Lock fingerprints, decisions, rules, review state, inbox | Local state folder, per project |
| Your accessory values, calibrated profiles | Local state folder |
| Community parts and profiles | `library/` in the repo |

## Adapters

- **Fusion:** `addin/ClaudeCAD/lib/fusion_host.py`.
- **Memory:** `core/claude_cad_core/adapters/memory.py`. The reference
  implementation, used by the tests.
- **build123d:** `core/claude_cad_core/adapters/build123d.py`. Runs the same
  rules headless on a STEP file or a build123d shape. Tokens are hashes of an
  entity's shape, and records are kept in a JSON file beside the model.

```python
from claude_cad_core.adapters.build123d import Build123dAdapter
from claude_cad_core.workspace import Workspace

ws = Workspace(Build123dAdapter(step_path="part.step"))
print(ws.run_checks())
```

- **Onshape:** not implemented.
