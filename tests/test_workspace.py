"""The workflow rules, run against the in-memory adapter."""

from __future__ import annotations

import pytest

from claude_cad_core import colors, locks, profiles, regions
from claude_cad_core.accessories import AccessoryError, AccessoryLibrary, effective
from claude_cad_core.adapters.memory import MemoryAdapter, box_body
from claude_cad_core.geometry import diff_bodies, fingerprint_diff, thin_walls
from claude_cad_core.workspace import Workspace, WorkspaceError


def make(tmp_path, bodies=None):
    adapter = MemoryAdapter(bodies if bodies is not None else [box_body("b1", "Bracket", [0, 0, 0, 40, 20, 10])])
    return Workspace(adapter, state_root=tmp_path), adapter


def refuse(code):
    return pytest.raises(WorkspaceError, check=lambda e: e.code == code)


# ---------------------------------------------------------------- annotations

def test_note_is_neutral_until_interpreted(tmp_path):
    ws, adapter = make(tmp_path)
    note = ws.add_annotation(["b1/f2+"], "servo sits here, slip fit, don't touch the top", "tpm")
    assert adapter.overlay[0]["rgb"] == colors.NEUTRAL["rgb"]

    out = ws.save_interpretation(note["id"], [
        {"type": "label", "text": "servo pocket"},
        {"type": "interface", "text": "MG996R", "accessory": "mg996r-servo", "fit_class": "slip"},
        {"type": "lock", "text": "top face"},
    ], "claude")
    assert out["read_as"].startswith("Read as: ⛔ top face")
    # reading the TPM's own note needs no approval
    assert all(p["status"] == "confirmed" for p in out["parses"])
    note_item = next(i for i in adapter.overlay if i["record_id"] == note["id"])
    assert note_item["rgb"] == colors.KINDS["lock"]["rgb"]  # lock outranks the other readings for colour
    assert note_item["opacity"] == colors.OPACITY["confirmed"]
    # a lock reading creates an enforced lock straight away
    assert [l["status"] for l in ws.state()["locks"]] == ["confirmed"]
    assert "refresh" in adapter.panel_events


def test_claude_cannot_confirm_reject_or_delete(tmp_path):
    ws, _ = make(tmp_path)
    note = ws.add_annotation(["b1"], "make this thicker", "tpm")
    parse = ws.save_interpretation(note["id"], [{"type": "change", "text": "thicken"}], "claude")["parses"][0]
    for call in (lambda: ws.confirm(parse["id"], "claude"), lambda: ws.reject(parse["id"], "claude"),
                 lambda: ws.delete(note["id"], "claude"), lambda: ws.correct(parse["id"], {"type": "intent"}, "claude")):
        with refuse("tpm_only"):
            call()
    assert parse["status"] == "confirmed"
    assert [t["text"] for t in ws.state()["tasks"]] == ["thicken"]
    ws.resolve(parse["id"], "now 3 mm", "claude")
    assert ws.state()["tasks"] == []


def test_reinterpreting_replaces_suggestions_and_tpm_can_correct(tmp_path):
    ws, _ = make(tmp_path)
    note = ws.add_annotation(["b1"], "why is this here?", "tpm")
    ws.save_interpretation(note["id"], [{"type": "change", "text": "remove"}], "claude")
    parse = ws.save_interpretation(note["id"], [{"type": "intent", "text": "wondering"}], "claude")["parses"][0]
    assert len(ws.records("parse")) == 1  # Claude's new reading replaces its earlier one
    fixed = ws.correct(parse["id"], {"type": "question"}, "tpm")
    assert fixed["type"] == "question" and fixed["status"] == "confirmed"
    assert len(ws.state()["questions"]) == 1
    # a reading of Claude's own note is a proposal, so it does wait for an OK, and re-reading replaces it
    own = ws.add_annotation(["b1"], "I think this wall is thin", "claude")
    ws.save_interpretation(own["id"], [{"type": "question", "text": "thin?"}], "claude")
    again = ws.save_interpretation(own["id"], [{"type": "intent", "text": "thin wall"}], "claude")["parses"]
    assert again[0]["status"] == "suggested"
    assert len([p for p in ws.records("parse") if p["annotation_id"] == own["id"]]) == 1


def test_measurement_and_parameter_rule(tmp_path):
    ws, adapter = make(tmp_path)
    adapter.params = [{"name": "wall", "expression": "2 mm", "value": 2.0, "unit": "mm"}]
    result = ws.add_measurement("b1/f0-", "b1/f0+", "", "tpm")
    assert result["distance_mm"] == 40
    assert result["annotation"]["measure"]["distance_mm"] == 40
    ws.add_parameter_rule("wall", "must stay ≥ 2 mm", "tpm")
    with refuse("not_found"):
        ws.add_parameter_rule("nope", "x", "tpm")
    assert ws.context_bundle()["rule_parameters"][0]["name"] == "wall"


# ---------------------------------------------------------------- locks

def test_edits_only_on_a_copy_and_plan_touching_lock_is_refused(tmp_path):
    ws, _ = make(tmp_path)
    ws.add_lock(["b1/f2+"], "do not touch the top", "lock", None, "tpm")
    with refuse("not_a_copy"):
        ws.begin_edit("thicken", ["b1/f1+"], "claude")
    ws.start_revision("claude")
    with refuse("locked"):
        ws.begin_edit("shave the top", ["b1/f2+"], "claude")
    assert len(ws.state()["lock_approvals"]) == 1
    # asking again does not pile up requests
    with refuse("locked"):
        ws.begin_edit("shave the top", ["b1/f2+"], "claude")
    assert len(ws.state()["lock_approvals"]) == 1
    assert ws.begin_edit("thicken the side", ["b1/f1+"], "claude")["locks_ok_before"]
    with refuse("edit_open"):
        ws.begin_edit("another", [], "claude")


def test_changed_locked_geometry_is_a_violation_even_if_indirect(tmp_path):
    ws, adapter = make(tmp_path)
    ws.add_lock(["b1/f2+"], "top face", "lock", None, "tpm")
    ws.start_revision("claude")
    ws.begin_edit("lengthen the part", ["b1/f0+"], "claude")
    # lengthening the body also stretches the locked top face: an indirect change
    adapter.model[0] = box_body("b1", "Bracket", [0, 0, 0, 50, 20, 10])
    result = ws.finish_edit([{"what": "length", "value": 50, "unit": "mm", "reason": "requested"}], "claude")
    assert result["ok"] is False
    assert result["violations"][0]["token"] == "b1/f2+"
    assert "area_mm2" in result["violations"][0]["fields"]
    assert "action_required" in result
    ws.submit_for_review("done", [{"requirement": "longer", "status": "met"}], "claude")
    with refuse("blocked"):
        ws.decide_review(True, "tpm")
    # putting it back clears the violation
    adapter.model[0] = box_body("b1", "Bracket", [0, 0, 0, 40, 20, 10])
    assert ws.verify_locks()["ok"]
    assert ws.decide_review(True, "tpm")["state"] == "approved"


def test_deleted_locked_geometry_is_a_violation(tmp_path):
    ws, adapter = make(tmp_path)
    ws.add_lock(["b1"], "keep this body", "lock", None, "tpm")
    adapter.model.clear()
    result = ws.verify_locks()
    assert result["violations"][0]["change"] == "removed"
    assert result["violations"][0]["reason"] == "keep this body"


def test_tpm_approval_lets_a_locked_edit_through_once(tmp_path):
    ws, adapter = make(tmp_path)
    lock = ws.add_lock(["b1/f2+"], "top", "lock", None, "tpm")
    ws.start_revision("claude")
    with refuse("locked"):
        ws.begin_edit("raise the top", ["b1/f2+"], "claude")
    request = ws.state()["lock_approvals"][0]
    with refuse("tpm_only"):
        ws.decide_override(request["id"], True, "claude")
    ws.decide_override(request["id"], True, "tpm")
    assert ws.begin_edit("raise the top", ["b1/f2+"], "claude")["overridden_locks"] == [lock["id"]]
    adapter.model[0] = box_body("b1", "Bracket", [0, 0, 0, 40, 20, 12])
    assert ws.finish_edit([], "claude")["ok"]  # the approved change is the new reference
    with refuse("locked"):
        ws.begin_edit("raise it again", ["b1/f2+"], "claude")


def test_only_tpm_removes_locks_and_claude_locks_are_enforced(tmp_path):
    ws, _ = make(tmp_path)
    lock = ws.add_lock(["b1/f0-"], "mating face", "lock", None, "claude")
    assert lock["status"] == "suggested"
    with refuse("tpm_only"):
        ws.remove_lock(lock["id"], "claude")
    ws.start_revision("claude")
    with refuse("locked"):
        ws.begin_edit("x", ["b1/f0-"], "claude")
    ws.remove_lock(lock["id"], "tpm")
    assert ws.begin_edit("x", ["b1/f0-"], "claude")["edit_id"]


def test_keepout_box_and_body(tmp_path):
    ws, adapter = make(tmp_path)
    ws.add_lock([], "wire path", "keepout", [100, 0, 0, 110, 10, 10], "tpm")
    assert ws.verify_locks()["ok"]
    adapter.model.append(box_body("b2", "Clip", [105, 0, 0, 120, 5, 5]))
    result = ws.verify_locks()
    assert result["keepout_intrusions"][0]["body_name"] == "Clip"
    assert result["keepout_intrusions"][0]["reason"] == "wire path"
    with pytest.raises(WorkspaceError):
        ws.add_lock([], "nothing", "keepout", None, "tpm")
    # a keepout drawn as a body does not collide with itself
    ws2, adapter2 = make(tmp_path / "two", [box_body("k", "Keepout", [0, 0, 0, 5, 5, 5])])
    adapter2.project_id = "two"
    ws2.add_lock(["k"], "keep empty", "keepout", None, "tpm")
    assert ws2.verify_locks()["ok"]


def test_keepout_from_a_face_reserves_the_space_in_front_of_it(tmp_path):
    ws, adapter = make(tmp_path)  # the bracket is 40 x 20 x 10
    ws.annotate(["b1/f2+"], "keepout", "lid swings here", {"clear_mm": 15}, "tpm")
    lock = [l for l in ws.state()["locks"] if l["mode"] == "keepout"][0]
    assert lock["clear_mm"] == 15 and lock["zones"][0]["shape"] == "box"
    assert locks.zone_bbox(lock["zones"][0]) == pytest.approx([0, 0, 10.05, 40, 20, 25.05])
    assert ws.verify_locks()["ok"]  # the bracket itself is not inside: the space starts just off its face
    adapter.model.append(box_body("b2", "Cable clip", [5, 5, 12, 10, 10, 14]))
    hits = ws.verify_locks()["keepout_intrusions"]
    assert [(i["body_name"], i["reason"]) for i in hits] == [("Cable clip", "lid swings here")]
    adapter.model[1] = box_body("b2", "Cable clip", [5, 5, 30, 10, 10, 34])  # beyond the reserved 15 mm
    assert ws.verify_locks()["ok"]
    # one keep-out on two faces: something between their two spaces is in neither
    ws.annotate(["b1/f0-", "b1/f0+"], "keepout", "", {"clear_mm": 5}, "tpm")
    adapter.model[1] = box_body("b2", "Insert", [10, 5, 2, 30, 10, 8])
    assert ws.verify_locks()["ok"]
    adapter.model[1] = box_body("b2", "Insert", [42, 5, 2, 44, 10, 8])
    assert [i["body_name"] for i in ws.verify_locks()["keepout_intrusions"]] == ["Insert"]


def test_keepout_needs_a_face_with_a_distance_or_a_body(tmp_path):
    ws, adapter = make(tmp_path)
    adapter.extra["e1"] = {"type": "BRepEdge", "body": "Bracket", "length_mm": 40.0}
    adapter.extra["v1"] = {"type": "BRepVertex", "body": "Bracket", "point_mm": [0, 0, 0]}
    for token in ("e1", "v1"):
        with refuse("bad_selection"):  # an edge or a corner holds no space
            ws.annotate([token], "keepout", "", {"clear_mm": 5}, "tpm")
    with refuse("bad_request"):  # how far in front of the face?
        ws.annotate(["b1/f2+"], "keepout", "", None, "tpm")
    assert ws.state()["annotations"] == []  # a refused keep-out leaves nothing half made
    ws.annotate(["e1", "v1"], "lock", "", None, "tpm")  # edges and corners can be frozen instead
    assert [l["mode"] for l in ws.state()["locks"]] == ["lock"]
    # Claude reserves space the same way: a suggestion, enforced at once
    ws.add_lock(["b1/f0+"], "connector access", "keepout", None, "claude", clear_mm=8)
    mine = [l for l in ws.state()["locks"] if l["mode"] == "keepout"][0]
    assert mine["status"] == "suggested" and mine["zones"] and mine["clear_mm"] == 8


def test_keepout_is_drawn_as_its_space_in_its_own_colour(tmp_path):
    ws, adapter = make(tmp_path)
    ws.annotate(["b1/f2+"], "keepout", "", {"clear_mm": 5}, "tpm")
    ws.annotate(["b1/f0-"], "lock", "", None, "tpm")
    spaces = [i for i in adapter.overlay if i.get("zones")]
    assert len(spaces) == 1 and spaces[0]["rgb"] == colors.KEEPOUT["rgb"] != colors.KINDS["lock"]["rgb"]
    tints = {tuple(i["tokens"]): i["rgb"] for i in adapter.overlay if i.get("tokens")}
    assert tints[("b1/f0-",)] == colors.KINDS["lock"]["rgb"] and tints[("b1/f2+",)] == colors.KEEPOUT["rgb"]
    keepout = [l for l in ws.state()["locks"] if l["mode"] == "keepout"][0]
    ws.highlight_record(keepout["id"])  # shows the reserved space, not the face it was taken from
    assert adapter.highlight_zones == keepout["zones"] and adapter.highlighted == []
    assert colors.KEEPOUT["icon"] in ws.state()["annotations"][0]["read_as"]


def test_zone_boxes():
    half = 2 ** -0.5
    turned = {"shape": "box", "center_mm": [0, 0, 0], "x_dir": [half, half, 0], "y_dir": [-half, half, 0], "size_mm": [20, 10, 5]}
    assert locks.zone_bbox(turned) == pytest.approx([-10.607, -10.607, -2.5, 10.607, 10.607, 2.5], abs=1e-3)
    bore = {"shape": "cylinder", "start_mm": [0, 0, 0], "end_mm": [0, 0, 30], "radius_mm": 5}
    assert locks.zone_bbox(bore) == pytest.approx([-5, -5, 0, 5, 5, 30])
    assert locks.zone_bbox(locks.box_zone([1, 2, 3, 4, 6, 8])) == pytest.approx([1, 2, 3, 4, 6, 8])
    floor = {"shape": "prism", "outline_mm": [[0, 0, 10], [4, 0, 10], [4, 2, 10], [0, 2, 10]], "normal": [0, 0, 1],
             "depth_mm": 5, "holes_mm": [[[1, 1, 10], [2, 1, 10], [2, 1.5, 10]]]}
    assert locks.zone_bbox(floor) == pytest.approx([0, 0, 10, 4, 2, 15])
    assert locks.zone_bbox({"shape": "blob"}) is None
    assert [locks.entity_kind(t) for t in ("BRepFace", "plane", "BRepEdge", "BRepVertex", "BRepBody", "body", "Sketch")] == \
        ["face", "face", "edge", "corner", "body", "body", "other"]


def test_picking_a_named_thing_shows_its_name(tmp_path):
    from claude_cad_core.panel import PanelApi
    ws, adapter = make(tmp_path, [box_body("b1", "Bracket", [0, 0, 0, 40, 20, 10]), box_body("b2", "Lid", [0, 0, 20, 40, 20, 22])])
    api = PanelApi(ws)
    ws.annotate(["b1/f2+"], "label", "servo pocket", None, "tpm")
    ws.save_region(["b2"], {"name": "Lid"}, "tpm")
    ws.save_region(["b1/f0-"], {"name": "Claude's guess"}, "claude")  # a suggestion, not a name yet
    ws.annotate(["b1/f0+"], "change", "make this longer", None, "tpm")

    adapter.selection = ["b1/f2+"]
    assert api.call("selection", {})["items"][0]["names"] == ["servo pocket"]   # the selection line in the panel
    assert ws.flag_selection() == []            # markups view already flags every name: a click adds none
    ws.update_settings({"markups": False}, "tpm")
    flags = ws.flag_selection()                                                   # the flag in the plain model
    assert [(f["token"], f["text"]) for f in flags] == [("b1/f2+", "servo pocket")]
    assert adapter.flags[0]["rgb"] == colors.KINDS["label"]["rgb"]

    adapter.selection = ["b2/f1+", "b1/f0-", "b1/f0+"]  # a face of a named body; a suggestion; an ordinary note
    items = api.call("selection", {})["items"]
    assert (items[0]["names"], items[0]["named_on"]) == (["Lid"], "body")
    assert "names" not in items[1] and "names" not in items[2]
    assert [f["text"] for f in ws.flag_selection()] == ["Lid"]

    adapter.selection = []
    assert ws.flag_selection() == [] and adapter.flags == []                     # nothing picked: flags come down


def test_request_queue_knows_when_a_request_is_done(tmp_path):
    from claude_cad_core.workspace import request_done
    ws, _ = make(tmp_path)
    note = ws.add_annotation(["b1/f0+"], "make it 5 mm longer and keep the top", "tpm")
    change, lock = ws.save_interpretation(note["id"], [{"type": "change", "text": "lengthen 5 mm"},
                                                       {"type": "lock", "text": "top"}], "claude")["parses"]
    def done():
        return next(a["done"] for a in ws.state()["annotations"] if a["id"] == note["id"])

    assert not done()
    ws.resolve(change["id"], "now 45 mm", "claude")  # Claude resolved what it read, not the note
    assert done()                                     # the lock stays in force; it never needs resolving
    assert request_done({"status": "open"}, []) is False                        # not read yet
    assert request_done({"status": "open"}, [{"type": "interface", "status": "confirmed"}]) is False
    assert request_done({"status": "open"}, [{"type": "interface", "status": "resolved"}]) is True
    assert request_done({"status": "resolved"}, []) is True

    # approving a revision completes every request Claude said it met
    other = ws.annotate(["b1/f1+"], "change", "fillet this edge 1 mm", None, "tpm")
    unmet = ws.annotate(["b1/f1-"], "change", "add a slot", None, "tpm")
    ws.start_revision("claude")
    ws.submit_for_review("filleted", [{"requirement": "fillet 1 mm", "status": "met", "request_id": other["id"]},
                                      {"requirement": "slot", "status": "not_met", "request_id": unmet["id"]}], "claude")
    ws.decide_review(True, "tpm")
    states = {a["id"]: a["done"] for a in ws.state()["annotations"]}
    assert states[other["id"]] is True and states[unmet["id"]] is False


def test_panel_picks_whole_bodies_and_uses_a_pick_once(tmp_path):
    from claude_cad_core.panel import PanelApi
    ws, adapter = make(tmp_path)
    api = PanelApi(ws)
    adapter.selection = ["b1/f2+", "b1/f0-"]
    assert api.call("selection", {})["whole_body"] is False
    assert api.call("whole_body", {"on": True}) == {"whole_body": True}
    picked = api.call("selection", {})
    assert [i["token"] for i in picked["items"]] == ["b1"] and picked["whole_body"]  # a picked face stands for its body
    api.call("annotate", {"kind": "lock", "text": ""})
    assert ws.state()["locks"][0]["tokens"] == ["b1"]
    assert adapter.selection == [] and adapter.whole_body is False  # like a finished Fusion command
    adapter.selection = ["b1/f1+"]
    api.call("annotate", {"kind": "keepout", "text": "", "clear_mm": 12})
    assert [l.get("clear_mm") for l in ws.state()["locks"] if l["mode"] == "keepout"] == [12.0]
    zone = locks.box_zone([0, 0, 0, 1, 1, 1])
    api.call("highlight", {"tokens": [], "zones": [zone]})
    assert adapter.highlight_zones == [zone]


# ---------------------------------------------------------------- accessories

def test_measured_value_always_wins(tmp_path):
    lib = AccessoryLibrary(local_dir=tmp_path / "acc")
    assert lib.view("mg996r-servo")["dimensions"]["length"]["use"]["value"] == 40.7
    assert "dimensions.length" in lib.view("mg996r-servo")["unconfirmed"]
    lib.set_value("mg996r-servo", "dimensions", "length", 40.2, "mm", "measured", actor="tpm")
    # later, lower-trust values do not displace the measurement
    lib.set_value("mg996r-servo", "dimensions", "length", 41.0, "mm", "manufacturer_cad")
    lib.set_value("mg996r-servo", "dimensions", "length", 40.9, "mm", "chat")
    use = lib.view("mg996r-servo")["dimensions"]["length"]["use"]
    assert (use["value"], use["source"], use["confirmed"]) == (40.2, "measured", True)
    assert len(lib.view("mg996r-servo")["dimensions"]["length"]["all"]) == 4


def test_trust_order_and_claude_cannot_claim_a_measurement(tmp_path):
    entries = [{"value": 1, "source": "chat"}, {"value": 2, "source": "datasheet"}, {"value": 3, "source": "manufacturer_cad"}]
    assert effective(entries)["value"] == 3
    assert effective(entries[:2])["value"] == 2 and effective(entries[:2])["confirmed"] is False
    assert effective([]) is None
    lib = AccessoryLibrary(local_dir=tmp_path / "acc")
    with pytest.raises(AccessoryError):
        lib.set_value("x", "dimensions", "length", 1, "mm", "measured", actor="claude")
    lib.set_value("x", "dimensions", "length", 12.5, "mm", "chat", actor="claude")
    assert lib.view("x")["dimensions"]["length"]["use"]["confirmed"] is False
    assert lib.approve("x", "dimensions", "length", as_measured=True)["source"] == "measured"


def test_local_values_never_touch_the_community_library(tmp_path):
    lib = AccessoryLibrary(local_dir=tmp_path / "acc")
    before = (lib.community / "mg996r-servo.json").read_text()
    lib.set_value("mg996r-servo", "dimensions", "length", 40.2, "mm", "measured", actor="tpm")
    assert (lib.community / "mg996r-servo.json").read_text() == before
    assert (tmp_path / "acc" / "mg996r-servo.json").exists()


def test_insert_accessory_brings_keepouts_and_interfaces(tmp_path):
    ws, adapter = make(tmp_path)
    with refuse("not_a_copy"):
        ws.accessory_insert("mg996r-servo", "claude")
    ws.start_revision("claude")
    out = ws.accessory_insert("mg996r-servo", "claude")
    assert out["keepouts"] == 1 and out["interfaces"] == 2
    state = ws.state()
    assert state["accessories_in_design"][0]["accessory"] == "mg996r-servo"
    assert [l["mode"] for l in state["locks"]] == ["keepout"]
    assert {r["fit_class"] for r in state["regions"]} == {"slip", "clearance"}
    assert ws.verify_locks()["ok"]  # the reference body is exempt from its own keepout
    assert ws.context_bundle()["accessories"][0]["id"] == "mg996r-servo"
    with refuse("tpm_only"):
        ws.accessory_approve("mg996r-servo", "dimensions", "length", True, "claude")


# ---------------------------------------------------------------- profiles

def test_fit_offsets_come_from_the_profile_and_are_logged(tmp_path):
    ws, _ = make(tmp_path)
    pocket = ws.fit_dimension(40.7, "slip", "hole", "servo pocket length", "", "claude")
    assert pocket["target_mm"] == 40.85 and pocket["calibrated"] is False and pocket["warning"]
    assert ws.fit_dimension(8.0, "press", "hole", "", "", "claude")["target_mm"] == 7.95
    assert ws.fit_dimension(8.0, "clearance", "shaft", "", "", "claude")["target_mm"] == 7.8
    with refuse("bad_request"):
        ws.fit_dimension(4.0, "heat_set", "hole", "", "", "claude")  # no number: ask, never guess
    with refuse("bad_request"):
        ws.fit_dimension(4.0, "snug", "hole", "", "", "claude")
    log = ws.decisions()
    assert log[0]["what"] == "servo pocket length" and "slip fit" in log[0]["reason"] and "placeholder" in log[0]["reason"]


def test_calibration_and_feedback_stay_local(tmp_path):
    ws, _ = make(tmp_path)
    shared = (ws.profile_library.community / "bambu-a1-mini-pla.json").read_text()
    coupon = ws.calibration_coupon()
    assert len(coupon["holes"]) == len(profiles.COUPON_DELTAS_MM)
    ws.record_calibration({"slip": 0.1}, "tpm")
    assert ws.fit_dimension(10, "slip", "hole", "", "", "claude")["calibrated"] is True
    assert ws.fit_feedback("slip", "too tight", "claude")["offset_mm"] == 0.15
    assert ws.fit_feedback("slip", "too loose", "claude")["offset_mm"] == 0.1
    assert (ws.profile_library.community / "bambu-a1-mini-pla.json").read_text() == shared


def test_printability_checks(tmp_path):
    profile = Workspace(MemoryAdapter(), state_root=tmp_path).profile_library.get("bambu-a1-mini-pla")
    big = box_body("big", "Too big", [0, 0, 0, 200, 20, 10])
    thin = box_body("thin", "Fin", [0, 0, 0, 30, 0.8, 20])
    results = profiles.printability(profile, [big, thin])
    by = {(r["check"], r["tokens"][0] if r["tokens"] else ""): r["status"] for r in results}
    assert by[("build volume", "big")] == "fail"
    assert by[("build volume", "thin")] == "pass"
    assert any(r["check"] == "minimum wall" and r["status"] == "warn" and "0.8" in r["detail"] for r in results)
    # a ceiling above the build plate is an overhang; the face on the plate is not
    raised = box_body("r", "Raised", [0, 0, 5, 10, 10, 15])
    floor_only = profiles.printability(profile, [raised])
    assert all(r["status"] == "pass" for r in floor_only if r["check"] == "overhangs")
    tilted = dict(raised, faces=raised["faces"] + [{"token": "c", "type": "plane", "normal": [0, 0, -1],
                                                     "point_mm": [5, 5, 12], "bbox_mm": [2, 2, 12, 8, 8, 12]}])
    assert any(r["check"] == "overhangs" and r["status"] == "warn" for r in profiles.printability(profile, [tilted]))


# ---------------------------------------------------------------- regions

def hole(token, x, y, radius=1.7):
    return {"token": token, "type": "cylinder", "convex": False, "radius_mm": radius, "axis": [0, 0, 1],
            "origin_mm": [x, y, 0], "bbox_mm": [x - radius, y - radius, 0, x + radius, y + radius, 10]}


def test_rule_based_region_detection(tmp_path):
    body = box_body("p", "Plate", [0, 0, 0, 80, 40, 10])
    body["faces"] += [hole("h1", 10, 10), hole("h2", 59.5, 10), hole("h3", 10, 20), hole("h4", 59.5, 20)]
    ws, _ = make(tmp_path, [body])
    names = [r["name"] for r in ws.detect_regions("tpm")]
    assert "M3 clearance hole pattern ×4 (Plate)" in names
    assert "MG996R servo mounting pattern (Plate)" in names
    assert any(n.startswith("Mounting face") for n in names)
    assert all(r["status"] == "suggested" and r["source"] == "rule" for r in ws.state()["regions"])
    assert ws.detect_regions("tpm") == []  # running again adds nothing new
    region = ws.state()["regions"][0]
    assert ws.confirm(region["id"], "tpm")["status"] == "confirmed"
    assert ws.correct(region["id"], {"name": "Servo screws"}, "tpm")["name"] == "Servo screws"


def test_pocket_matching_an_accessory():
    # two facing pairs with gaps 19.85 and 40.85: an MG996R body with a slip fit
    def wall(token, axis, sign, at):
        normal = [0, 0, 0]
        normal[axis] = sign
        point = [20, 10, 5]
        point[axis] = at
        box = [0, 0, 0, 40.85, 19.85, 10]
        box[axis] = box[axis + 3] = at
        return {"token": token, "type": "plane", "normal": normal, "point_mm": point, "bbox_mm": box}
    faces = [wall("x0", 0, 1, 0), wall("x1", 0, -1, 40.85), wall("y0", 1, 1, 0), wall("y1", 1, -1, 19.85)]
    body = {"token": "h", "name": "Housing", "faces": faces, "bbox_mm": [-5, -5, 0, 46, 25, 10]}
    servo = {"id": "mg996r-servo", "name": "MG996R servo", "envelope_mm": [40.7, 19.7, 42.9]}
    found = regions.detect([body], [servo])
    pocket = next(r for r in found if r["role"] == "pocket")
    assert pocket["accessory"] == "mg996r-servo" and set(pocket["tokens"]) == {"x0", "x1", "y0", "y1"}


def test_manual_grouping_and_claude_suggestions(tmp_path):
    ws, _ = make(tmp_path)
    mine = ws.save_region(["b1/f0-", "b1/f0+"], {"name": "End caps", "role": "cover"}, "tpm")
    theirs = ws.save_region(["b1/f2+"], {"name": "Lid seat", "confidence": "medium"}, "claude")
    assert (mine["status"], theirs["status"]) == ("confirmed", "suggested")
    with refuse("bad_request"):
        ws.save_region(["b1"], {"name": " "}, "tpm")


# ---------------------------------------------------------------- review

def test_review_cycle(tmp_path):
    ws, adapter = make(tmp_path)
    ws.start_revision("claude")
    ws.begin_edit("lengthen", ["b1/f0+"], "claude")
    with refuse("edit_open"):
        ws.submit_for_review("x", [], "claude")
    adapter.model[0] = box_body("b1", "Bracket", [0, 0, 0, 45, 20, 10])
    ws.finish_edit([{"what": "length", "value": 45, "unit": "mm", "reason": "note asked for +5 mm"}], "claude")
    with refuse("bad_request"):
        ws.submit_for_review("x", [{"requirement": "r", "status": "done"}], "claude")
    out = ws.submit_for_review("Lengthened by 5 mm", [{"requirement": "5 mm longer", "status": "met", "notes": "40 to 45"}], "claude")
    changed = out["compare"]["bodies_changed"][0]
    assert changed["volume_change_mm3"] == 1000 and changed["faces_changed"] > 0
    assert "b1/f0+" in ws.compare_revision()["bodies_changed"][0]["faces_changed"]  # full detail on request
    assert {c["check"] for c in out["checks"]} >= {"fit classes", "locks", "keepouts", "build volume", "interference"}

    with refuse("tpm_only"):
        ws.add_review_comment(["b1"], "wrong", "x", "claude")
    comment = ws.add_review_comment(["b1/f0+"], "wrong", "should be 50 not 45", "tpm")
    with refuse("blocked"):
        ws.decide_review(True, "tpm")
    assert ws.decide_review(False, "tpm")["state"] == "sent_back"
    assert ws.context_bundle()["tasks"][0]["text"] == "should be 50 not 45"  # open comments become the next task

    assert ws.respond_to_review(comment["id"], "now 50 mm", "claude")["status"] == "addressed"
    with refuse("tpm_only"):
        ws.close_review_comment(comment["id"], False, "claude")
    ws.close_review_comment(comment["id"], False, "tpm")
    with refuse("tpm_only"):
        ws.decide_review(True, "claude")
    assert ws.decide_review(True, "tpm")["state"] == "approved"


def test_rules_decisions_inbox_and_status(tmp_path):
    ws, adapter = make(tmp_path)
    assert ws.add_rule("always chamfer the bottom edge", "claude")["status"] == "proposed"
    rule = ws.add_rule("M3 everywhere", "tpm")
    assert rule["status"] == "active"
    with refuse("tpm_only"):
        ws.decide_rule(rule["id"], False, "claude")
    proposed = ws.state()["rules"][0]
    assert ws.decide_rule(proposed["id"], True, "tpm")[0]["status"] == "active"
    assert len(ws.decide_rule(rule["id"], False, "tpm")) == 1
    with refuse("bad_request"):
        ws.log_decision({"what": "wall"}, "claude")

    adapter.selection = ["b1/f2+"]
    with refuse("tpm_only"):
        ws.ask_claude("label", "", "claude")
    ws.ask_claude("label", "focus on the top", "tpm")
    assert ws.state()["inbox_unread"] == 1
    inbox = ws.read_inbox("claude")
    assert inbox[0]["selection"] == ["b1/f2+"] and "focus on the top" in inbox[0]["prompt"]
    assert ws.read_inbox("claude") == []
    assert ws.set_status("Building revision 2…", "claude")["text"] == "Building revision 2…"
    with refuse("tpm_only"):
        ws.update_settings({"safety_factor": 1.0}, "claude")
    assert ws.update_settings({"safety_factor": 3, "bogus": 1}, "tpm")["safety_factor"] == 3


def test_rough_sketch_is_locked_and_refinement_is_recorded(tmp_path):
    ws, adapter = make(tmp_path)
    adapter.extra = {"sk": {"type": "sketch", "name": "Rough", "curve_count": 2}, "sk2": {"type": "sketch", "name": "Refined"},
                     "c1": {"type": "line", "length_mm": 41}}
    adapter.sketches["sk"] = {"token": "sk", "name": "Rough", "curves": [{"token": "c1", "type": "line", "length_mm": 41}]}
    ws.add_annotation(["c1"], "rectangle = MG996R pocket", "tpm")
    brief = ws.sketch_brief("sk", "claude")
    assert brief["notes"][0]["text"] == "rectangle = MG996R pocket"
    ws.start_revision("claude")
    with refuse("locked"):
        ws.begin_edit("tidy the rough sketch", ["sk"], "claude")
    with refuse("bad_request"):
        ws.register_refined_sketch("sk", "sk2", [{"what": "length"}], "claude")
    ws.register_refined_sketch("sk", "sk2", [{"what": "pocket length", "from": "41", "to": "40.85", "why": "MG996R + slip fit"}], "claude")
    assert ws.state()["refinements"][0]["changes"][0]["to"] == "40.85"
    adapter.extra["sk"]["curve_count"] = 3  # someone edits the original
    assert ws.verify_locks()["violations"][0]["token"] == "sk"


# ---------------------------------------------------------------- geometry

def test_fingerprint_and_body_diff():
    a = {"area_mm2": 100.0, "bbox_mm": [0, 0, 0, 10, 10, 0], "type": "plane", "name": "x"}
    assert fingerprint_diff(a, dict(a, area_mm2=100.0000001, name="renamed")) == []
    assert fingerprint_diff(a, dict(a, area_mm2=100.5)) == ["area_mm2"]
    assert fingerprint_diff(a, {k: v for k, v in a.items() if k != "type"}) == ["type"]
    old, new = box_body("b", "B", [0, 0, 0, 10, 10, 10]), box_body("b", "B", [0, 0, 0, 10, 10, 10])
    assert diff_bodies([old], [new])["unchanged"]
    extra = box_body("c", "C", [20, 0, 0, 30, 10, 10])
    diff = diff_bodies([old], [new, extra])
    assert diff["bodies_added"][0]["token"] == "c" and "c" in diff["changed_tokens"]
    assert diff_bodies([old], [])["bodies_removed"][0]["token"] == "b"


def test_thin_wall_needs_material_between_and_overlap():
    plate = box_body("p", "P", [0, 0, 0, 30, 30, 1])["faces"]
    assert thin_walls(plate, 1.2)[0]["thickness_mm"] == 1
    assert thin_walls(plate, 0.8) == []
    # two faces 1 mm apart that face each other are a gap, not a wall
    facing = [{"token": "a", "type": "plane", "normal": [0, 0, 1], "point_mm": [0, 0, 0], "bbox_mm": [0, 0, 0, 5, 5, 0]},
              {"token": "b", "type": "plane", "normal": [0, 0, -1], "point_mm": [0, 0, 1], "bbox_mm": [0, 0, 1, 5, 5, 1]}]
    assert thin_walls(facing, 2) == []


def test_calibration_from_a_measured_hole(tmp_path):
    ws, _ = make(tmp_path)
    # a 5.00 mm hole printed at 4.85 mm: holes come out 0.15 mm small, so every gap grows by 0.15
    out = ws.record_print_measurement(5.0, 4.85, "tpm")
    assert out["error_mm"] == -0.15 and out["offset_change_mm"] == 0.15
    assert out["fits"]["slip"]["offset_mm"] == 0.3 and out["fits"]["press"]["offset_mm"] == 0.1
    assert out["fits"]["slip"]["calibrated"] and out["fits"]["heat_set"]["offset_mm"] is None
    assert "error -0.15 mm" in ws.decisions()[-1]["reason"]
    with refuse("bad_request"):
        ws.record_print_measurement(5.0, 50.0, "tpm")


def test_start_from_a_description(tmp_path):
    ws, _ = make(tmp_path, [])  # an empty design
    with refuse("bad_request"):
        ws.ask_claude("build", "  ", "tpm")
    with refuse("tpm_only"):
        ws.ask_claude("build", "a bracket", "claude")
    ws.ask_claude("build", "bracket for an MG996R servo, 3 mm walls, two M3 holes", "tpm")
    note = ws.state()["annotations"][0]
    assert note["text"].startswith("bracket for an MG996R") and note["tokens"] == [] and note["origin"] == "description"
    request = ws.read_inbox("claude")[0]
    assert request["kind"] == "build" and "Wait for my go-ahead" in request["prompt"]
    assert request["prompt"].endswith("Description: bracket for an MG996R servo, 3 mm walls, two M3 holes")


def test_one_call_annotates_any_kind(tmp_path):
    ws, adapter = make(tmp_path)
    assert ws.annotate(["b1"], "note", "look at this", None, "tpm").get("parses") is None
    lock = ws.annotate(["b1/f2+"], "lock", "", None, "tpm")  # one click, no text needed
    assert lock["text"] == "Do not change" and lock["parses"][0]["status"] == "confirmed"
    assert [(l["mode"], l["status"]) for l in ws.state()["locks"]] == [("lock", "confirmed")]
    ws.start_revision("claude")
    with refuse("locked"):
        ws.begin_edit("x", ["b1/f2+"], "claude")
    fit = ws.annotate(["b1/f0+"], "interface", "servo seats here", {"accessory": "mg996r-servo", "fit_class": "slip"}, "tpm")
    assert (fit["parses"][0]["accessory"], fit["parses"][0]["fit_class"]) == ("mg996r-servo", "slip")
    assert ws.annotate(["b1"], "keepout", "", None, "tpm")["parses"][0]["mode"] == "keepout"
    assert sorted(l["mode"] for l in ws.state()["locks"]) == ["keepout", "lock"]
    assert ws.annotate([], "change", "make it 5 mm longer", None, "tpm")["tokens"] == []
    assert len(ws.state()["tasks"]) == 1
    for bad in (lambda: ws.annotate(["b1"], "change", " ", None, "tpm"), lambda: ws.annotate([], "lock", "", None, "tpm"),
                lambda: ws.annotate(["b1"], "bogus", "x", None, "tpm")):
        with pytest.raises(WorkspaceError):
            bad()
    # deleting the annotation removes the lock it created
    ws.delete(lock["id"], "tpm")
    assert [l["mode"] for l in ws.state()["locks"]] == ["keepout"]
    # Claude's classified annotations are suggestions; its locks are still enforced
    theirs = ws.annotate(["b1/f1+"], "lock", "", None, "claude")
    assert theirs["parses"][0]["status"] == "suggested" and len(ws.state()["locks"]) == 2


def test_markups_view_flags_every_annotation_with_its_text(tmp_path):
    from claude_cad_core.workspace import MAX_FLAG_CHARS, flag_text
    ws, adapter = make(tmp_path)
    ws.annotate(["b1/f2+"], "label", "servo pocket", None, "tpm")
    ws.annotate(["b1/f2+"], "change", "fillet this 2 mm", None, "tpm")       # a second flag on the same face
    ws.annotate(["b1/f1+"], "lock", "", None, "tpm")
    ws.add_lock([], "cable runs here", "keepout", [0, 0, 20, 10, 10, 30], "tpm")
    done = ws.annotate(["b1/f0-"], "change", "already done", None, "tpm")
    ws.resolve(done["id"], "done", "claude")
    labels = sorted(i["label"] for i in adapter.overlay if i.get("label"))
    assert labels == ["Change: fillet this 2 mm", "Don't touch", "Keep out: cable runs here", "servo pocket"]
    box = next(i for i in adapter.overlay if i.get("label", "").startswith("Keep out"))
    assert box["label_point_mm"] == [5.0, 5.0, 25.0]                          # a typed box is flagged at its middle
    assert len(flag_text("note", "x" * 200)) == MAX_FLAG_CHARS
    ws.update_settings({"markups": False}, "tpm")
    assert adapter.overlay == []                                               # the plain model has no flags


def test_markups_can_be_switched_off_and_stay_off(tmp_path):
    ws, adapter = make(tmp_path)
    ws.annotate(["b1/f2+"], "lock", "", None, "tpm")
    drawn = len(adapter.overlay)
    assert drawn and ws.settings()["markups"] is True              # coloured by default
    ws.update_settings({"markups": False}, "tpm")
    assert adapter.overlay == []                                   # the plain model
    ws.annotate(["b1/f1+"], "change", "round this", None, "tpm")
    assert adapter.overlay == []                                   # and it stays plain as notes change
    ws.update_settings({"markups": True}, "tpm")
    assert len(adapter.overlay) == drawn + 1


def test_overlay_puts_locks_first_and_hover_passes_its_colour(tmp_path):
    from claude_cad_core.panel import PanelApi
    ws, adapter = make(tmp_path)
    ws.save_region(["b1/f2+"], {"name": "Top"}, "tpm")
    ws.add_annotation(["b1/f2+"], "a note", "tpm")
    ws.add_lock(["b1/f2+"], "keep", "lock", None, "tpm")
    assert [i["rank"] for i in adapter.overlay] == [0, 2, 3]  # the lock's red wins on shared geometry
    assert adapter.overlay[0]["rgb"] == colors.KINDS["lock"]["rgb"]
    api = PanelApi(ws)
    adapter.selection = ["b1/f0-"]
    api.call("highlight", {"tokens": ["b1/f2+"], "rgb": [1, 2, 3]})
    assert adapter.highlighted == ["b1/f2+"] and adapter.highlight_rgb == [1, 2, 3]
    assert adapter.selection == ["b1/f0-"]  # highlighting never changes what the user has selected


def test_claude_asks_before_changing_and_notes_show_when_claude_has_read_them(tmp_path):
    ws, _ = make(tmp_path)
    ws.add_annotation(["b1"], "make it longer", "tpm")
    assert ws.state()["annotations"][0]["seen"] is False      # red light
    ws.context_bundle()
    assert ws.state()["annotations"][0]["seen"] is True       # green light
    ws.add_annotation(["b1"], "and wider", "tpm")
    assert [a["seen"] for a in ws.state()["annotations"]] == [True, False]

    with refuse("needs_go_ahead"):
        ws.require_go_ahead("lengthen", False, "claude")
    proposal = ws.propose_change("Lengthen the bracket by 5 mm", ["40 -> 45 mm"], "claude")
    assert ws.state()["proposals"][0]["status"] == "pending"
    with pytest.raises(WorkspaceError, match="still waiting"):
        ws.require_go_ahead("lengthen", False, "claude")
    with refuse("tpm_only"):
        ws.decide_proposal(proposal["id"], True, "claude")
    ws.decide_proposal(proposal["id"], True, "tpm")
    assert ws.require_go_ahead("lengthen", False, "claude")["approved"] == "panel"
    ws.submit_for_review("done", [], "claude")
    assert ws.state()["proposals"] == []                       # one approval covers one piece of work
    with refuse("needs_go_ahead"):
        ws.require_go_ahead("more", False, "claude")
    assert ws.require_go_ahead("more", True, "claude")["approved"] == "chat"
    assert "approved in chat" in ws.decisions()[-1]["reason"].lower()
    # a new proposal replaces an unanswered one, and a declined one does not allow work
    ws.propose_change("first idea", [], "claude")
    second = ws.propose_change("second idea", [], "claude")
    assert [p["summary"] for p in ws.state()["proposals"]] == ["second idea"]
    ws.decide_proposal(second["id"], False, "tpm")
    with refuse("needs_go_ahead"):
        ws.require_go_ahead("x", False, "claude")


def test_activity_shows_when_claude_is_working(tmp_path):
    ws, _ = make(tmp_path)
    assert ws.activity()["working"] is False and ws.activity()["age_s"] is None
    ws.touch("get_selection")
    assert ws.activity()["working"] is True and ws.activity()["tool"] == "get_selection"
    ws.set_status("Building the cube", "claude")
    assert ws.activity()["label"] == "Building the cube"
    ws.set_status("", "claude")
    assert ws.activity()["working"] is False                   # saying it has stopped takes effect at once
    ws.touch("measure")
    assert ws.activity()["working"] is True                    # and the next tool call shows it working again
    ws.store().update("activity", {}, lambda a: a.__setitem__("last", "2020-01-01T00:00:00Z"))
    assert ws.activity()["working"] is False                   # stale: no calls for a long time
    ws.ask_claude("check", "", "tpm")
    assert ws.activity()["inbox_unread"] == 1
    ws.read_inbox("claude")
    assert ws.activity()["working"] is True and ws.activity()["label"] == "Reading your request"
    ws.start_revision("claude")
    ws.store().update("activity", {}, lambda a: a.update({"last": "2020-01-01T00:00:00Z", "working": False}))
    ws.begin_edit("lengthen", [], "claude")
    assert ws.activity()["working"] is True and ws.activity()["editing"] == "lengthen"   # an open edit always counts


def test_checks_stay_short_for_many_identical_bodies(tmp_path):
    bodies = [box_body(f"c{i}", f"Cubie {i}", [i * 20, 0, 0, i * 20 + 18, 18, 18]) for i in range(27)]
    bodies.append(box_body("big", "Too long", [0, 100, 0, 300, 110, 10]))
    ws, _ = make(tmp_path, bodies)
    checks = ws.run_checks()
    assert len(checks) <= 8                                   # one line per check, not one per body
    volume = next(c for c in checks if c["check"] == "build volume")
    assert volume["status"] == "fail" and volume["detail"].startswith("1 of 28 bodies") and volume["tokens"] == ["big"]
    assert next(c for c in checks if c["check"] == "overhangs")["detail"] == "All 28 bodies pass"
    assert "last_checks" not in ws.context_bundle()           # the brief does not carry old check output
