"""The workspace: every rule of the TPM-to-engineer workflow, in one place.

Both sides call this same class with a different ``actor``:

- the Fusion panel acts as ``"tpm"`` (the person directing the work)
- the MCP server acts as ``"claude"`` (the engineer)

Things only the TPM may do (confirm, approve, unlock, record a measurement)
are refused for Claude here, so the rule holds however the call arrives.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import colors, locks, profiles, regions
from .accessories import AccessoryError, AccessoryLibrary
from .adapter import AdapterError
from .geometry import diff_bodies
from .profiles import ProfileError, ProfileLibrary
from .store import ProjectStore, new_id, now

DEFAULT_SETTINGS = {
    "profile": "bambu-a1-mini-pla",
    "print_up": [0, 0, 1],
    "safety_factor": 2.0,
    "colors": {},
    "markups": True,  # colour the model by its notes, locks and keep-outs; off shows the plain model
}
SEVERITIES = ("wrong", "needs_change", "question", "approved")
RECENT_CALL_S = 25          # a tool call this recent means Claude is mid-task
WORKING_FLAG_TIMEOUT_S = 240  # an explicit "working" status is trusted this long without new calls
CHECKLIST_STATUS = ("met", "not_met", "unclear")
TASK_TYPES = ("change", "question")  # readings that ask for something to be done; the others stay in force
MAX_FLAGS = 12                       # name flags shown at once, so a big selection does not bury the model
MAX_FLAG_CHARS = 48
MAX_LABELS = 40                      # flags in markups view, one per annotation
# What a flag in markups view says before the note's text, so it never relies on colour alone.
FLAG_PREFIX = {"change": "Change", "question": "Question", "interface": "Part fits", "fit": "Fit",
               "intent": "Intent", "lock": "Don't touch", "keepout": "Keep out", "review": "Review"}
DEFAULT_TEXTS = ("", "Do not change", "Keep this space empty")


def flag_text(kind: str, text: Any) -> str:
    """The words on a flag: a name as it is, anything else after its kind, cut to fit."""
    text = " ".join(str(text or "").split())
    prefix = FLAG_PREFIX.get(kind)
    if prefix:
        text = prefix if text in DEFAULT_TEXTS else f"{prefix}: {text}"
    return text if len(text) <= MAX_FLAG_CHARS else text[:MAX_FLAG_CHARS - 1].rstrip() + "…"
BUILD_PROMPT = (
    "Build a first version of a part from my description below. It is saved as a design-wide note, so treat it "
    "as the requirements. If it is, or must fit, hold or mount to, a real existing object, research that object "
    "on the web first (published dimensions, its mounting and interface details, straight-on reference images) "
    "and model from that evidence, matching its features one for one. "
    "Tell me your plan: overall dimensions and where each came from, how it will be made, which components "
    "and fits it involves (use the parts library and fit_dimension, never a guessed clearance), your assumptions, "
    "and anything you need me to answer. Wait for my go-ahead. Then start_revision, begin_edit, model it through "
    "the Fusion MCP with named parameters and a clean feature history, finish_edit with a decision for every "
    "dimension you chose, name the main features with save_region, and submit_for_review. For an original part, "
    "keep it simple: a sound starting point I can annotate and refine.")
ASK_PROMPTS = {
    "label": "Label this part: read my Fusion selection (get_selection) and the context bundle, then "
             "suggest named regions with save_region. I will confirm them in the panel.",
    "check": "Check my annotations: read the context bundle, interpret every note that has no "
             "interpretation yet (save_interpretation), and ask me about anything unclear before building.",
    "review": "Review changes: run compare_revision and run_checks, tell me what changed and why, then "
              "address each open review item (respond_to_review).",
}


def _summarise(per_body: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One line per check instead of one per body: a design with many bodies stays readable.

    Bodies that pass are counted; only the ones that do not are named and returned for highlighting.
    """
    order = {"fail": 0, "warn": 1, "unclear": 2, "pass": 3}
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for result in per_body:
        grouped.setdefault(result["check"], []).append(result)
    summary = []
    for check, results in grouped.items():
        if len(results) == 1:
            summary.append(results[0])
            continue
        problems = sorted((r for r in results if r["status"] != "pass"), key=lambda r: order.get(r["status"], 9))
        if not problems:
            summary.append({"check": check, "status": "pass", "detail": f"All {len(results)} bodies pass", "tokens": []})
        else:
            shown = "; ".join(r["detail"] for r in problems[:4]) + (f"; and {len(problems) - 4} more" if len(problems) > 4 else "")
            summary.append({"check": check, "status": problems[0]["status"],
                            "detail": f"{len(problems)} of {len(results)} bodies: {shown}",
                            "tokens": sorted({t for r in problems for t in r["tokens"]})[:60]})
    return summary


def request_done(annotation: Dict[str, Any], parses: List[Dict[str, Any]]) -> bool:
    """A request is done when it was resolved, or when every reading of it that asked for work has been.

    Claude often resolves the change request it read from a note rather than the note itself, and
    the parts of a note that stay in force (a lock, a name, a fit) never need resolving.
    """
    if annotation.get("status") == "resolved":
        return True
    live = [p for p in parses if p.get("status") != "rejected"]
    tasks = [p for p in live if p.get("type") in TASK_TYPES] or live
    return bool(tasks) and all(p.get("status") == "resolved" for p in tasks)


def _names(records: List[Dict[str, Any]]) -> List[str]:
    """The confirmed names among the records on one entity: named regions, and notes read as a name."""
    names: List[str] = []
    for record in records:
        if record.get("status") != "confirmed":
            continue
        if record.get("kind") == "region":
            name = record.get("name")
        elif record.get("kind") == "parse" and record.get("type") == "label":
            name = record.get("text")
        else:
            continue
        name = str(name or "").strip()
        if name and name not in names:
            names.append(name)
    return names


class WorkspaceError(Exception):
    """A refusal or failure that is safe to show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _tpm_only(actor: str, what: str) -> None:
    if actor != "tpm":
        raise WorkspaceError("tpm_only", f"Only the TPM can {what}. They do this in the Claude CAD panel in Fusion.")


class Workspace:
    def __init__(
        self,
        adapter: Any,
        state_root: Optional[Path] = None,
        accessories: Optional[AccessoryLibrary] = None,
        profile_library: Optional[ProfileLibrary] = None,
    ):
        self.adapter = adapter
        self._state_root = Path(state_root) if state_root else None
        self.accessories = accessories or AccessoryLibrary(
            local_dir=(self._state_root / "accessories") if self._state_root else None
        )
        self.profile_library = profile_library or ProfileLibrary(
            local_dir=(self._state_root / "profiles") if self._state_root else None
        )

    # ------------------------------------------------------------ basics

    def status(self) -> Dict[str, Any]:
        return self.adapter.status()

    def store(self) -> ProjectStore:
        project_id = self.status().get("project_id")
        if not project_id:
            raise WorkspaceError("no_design", "No design is open.")
        return ProjectStore(project_id, self._state_root)

    def settings(self) -> Dict[str, Any]:
        merged = dict(DEFAULT_SETTINGS)
        merged.update(self.store().get("settings", {}))
        return merged

    def records(self, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        found = self.adapter.list_records()
        return [r for r in found if kind is None or r.get("kind") == kind]

    def _record(self, record_id: str) -> Dict[str, Any]:
        for record in self.records():
            if record.get("id") == record_id:
                return record
        raise WorkspaceError("not_found", f"No record with id '{record_id}'.")

    def _put(self, record: Dict[str, Any], tokens: Optional[List[str]] = None) -> Dict[str, Any]:
        tokens = list(record.get("tokens", [])) if tokens is None else list(tokens)
        clean = {k: v for k, v in record.items() if k not in ("tokens", "entities")}
        self.adapter.put_record(clean, tokens)
        clean["tokens"] = tokens
        return clean

    def _changed(self) -> None:
        """Repaint colours and tell the panel to reload. Never fails the caller."""
        try:
            self.refresh_overlay()
            self.adapter.notify_panel("refresh")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ annotations

    def add_annotation(self, tokens: List[str], text: str, actor: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not text.strip():
            raise WorkspaceError("bad_request", "Type your note first.")
        record = {"id": new_id(), "kind": "annotation", "text": text.strip(), "author": actor,
                  "status": "open", "created": now()}
        record.update(extra or {})
        saved = self._put(record, tokens)
        self._changed()
        return saved

    def annotate(self, tokens: List[str], kind: str, text: str, extra: Optional[Dict[str, Any]], actor: str) -> Dict[str, Any]:
        """One call for every kind of annotation: a plain note, or a note already classified by its author.

        kind is 'note' (unclassified), 'keepout', or one of the colour kinds (change, lock, interface, fit,
        label, intent, question). A classified annotation made by the TPM is confirmed at once; a lock or
        keep-out is enforced at once.
        """
        if kind == "note":
            return self.add_annotation(tokens, text, actor)
        parse_type = "lock" if kind == "keepout" else kind
        if parse_type not in colors.KINDS:
            raise WorkspaceError("bad_request", f"Unknown annotation type '{kind}'.")
        if parse_type == "lock" and not tokens:
            raise WorkspaceError("no_selection", "Pick the geometry to protect first." if kind == "lock" else
                                 "Pick a face (the space in front of it stays empty) or a body (the space it fills).")
        if kind == "keepout":
            self._keepout_zones(tokens, (extra or {}).get("clear_mm"))  # refuse a bad pick before anything is saved
        text = text.strip() or {"lock": "Do not change", "keepout": "Keep this space empty"}.get(kind, "")
        if not text:
            raise WorkspaceError("bad_request", "Type the annotation text first.")
        note = self.add_annotation(tokens, text, actor)
        parse = {"type": parse_type, "text": text}
        if kind == "keepout":
            parse["mode"] = "keepout"
        for key in ("accessory", "fit_class", "clear_mm"):
            if (extra or {}).get(key):
                parse[key] = extra[key]
        saved = self.save_interpretation(note["id"], [parse], actor)
        return dict(note, parses=saved["parses"], read_as=saved["read_as"])

    def add_measurement(self, token_a: str, token_b: str, note: str, actor: str, save: bool = True) -> Dict[str, Any]:
        result = self.adapter.measure(token_a, token_b)
        if save:
            text = note.strip() or "Measured " + ", ".join(
                f"{label} {result[key]:g} {unit}" for key, label, unit in
                (("distance_mm", "distance", "mm"), ("angle_deg", "angle", "deg")) if result.get(key) is not None)
            result["annotation"] = self.add_annotation([token_a, token_b], text, actor, {"measure": dict(result)})
        return result

    def add_parameter_rule(self, parameter: str, text: str, actor: str) -> Dict[str, Any]:
        names = [p["name"] for p in self.adapter.parameters()]
        if parameter not in names:
            raise WorkspaceError("not_found", f"No parameter named '{parameter}'.")
        return self.add_annotation([], text, actor, {"rule": {"parameter": parameter}})

    def save_interpretation(self, annotation_id: str, parses: List[Dict[str, Any]], actor: str) -> Dict[str, Any]:
        """Claude's reading of one note. Saved so it is never recomputed."""
        annotation = self._record(annotation_id)
        if annotation.get("kind") != "annotation":
            raise WorkspaceError("bad_request", "That id is not a note.")
        for parse in parses:
            if parse.get("type") not in colors.KINDS:
                raise WorkspaceError("bad_request", f"Parse type must be one of {list(colors.KINDS)}.")
        tokens = annotation.get("tokens", [])
        for old in self.records("parse"):
            # A new reading replaces the same author's earlier one; it never removes the other party's.
            if old.get("annotation_id") == annotation_id and old.get("by") == actor:
                self._delete_with_links(old["id"])
        # Reading the TPM's own note is not a proposal, so it needs no approval (they can still
        # correct it). Only things Claude adds on its own initiative wait for an OK.
        status = "confirmed" if actor == "tpm" or annotation.get("author") == "tpm" else "suggested"
        saved = []
        for parse in parses:
            record = {"id": new_id(), "kind": "parse", "annotation_id": annotation_id, "type": parse["type"],
                      "text": str(parse.get("text", "")), "status": status, "by": actor, "created": now()}
            for key in ("accessory", "fit_class", "confidence", "mode", "clear_mm"):
                if parse.get(key):
                    record[key] = parse[key]
            saved.append(self._put(record, tokens))
            if parse["type"] == "lock" and tokens:
                self._add_lock(tokens, record["text"] or annotation["text"], parse.get("mode", "lock"),
                               None, actor, parse_id=record["id"], status=status, clear_mm=parse.get("clear_mm"))
        self._changed()
        return {"annotation_id": annotation_id, "parses": saved, "read_as": colors.describe_parses(saved)}

    def confirm(self, record_id: str, actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "confirm a suggestion")
        record = self._record(record_id)
        record["status"] = "confirmed"
        saved = self._put(record)
        for linked in self.records("lock"):
            if linked.get("parse_id") == record_id:
                linked["status"] = "confirmed"
                self._put(linked)
        self._changed()
        return saved

    def reject(self, record_id: str, actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "reject a suggestion")
        if self._delete_with_links(record_id):
            self.verify_locks()
        self._changed()
        return {"rejected": record_id}

    def correct(self, record_id: str, fields: Dict[str, Any], actor: str) -> Dict[str, Any]:
        """Fix a misread: change the type or text of one parse, or rename a region."""
        _tpm_only(actor, "correct an interpretation")
        record = self._record(record_id)
        allowed = ("type", "text", "accessory", "fit_class", "name", "role", "function", "constraints", "reason")
        record.update({k: v for k, v in fields.items() if k in allowed})
        if record.get("kind") == "parse" and record.get("type") not in colors.KINDS:
            raise WorkspaceError("bad_request", f"Parse type must be one of {list(colors.KINDS)}.")
        record["status"] = "confirmed"
        saved = self._put(record)
        self._changed()
        return saved

    def resolve(self, record_id: str, note: str, actor: str) -> Dict[str, Any]:
        """Mark a change request, question or note as dealt with. It leaves the request queue for its history."""
        record = self._record(record_id)
        if record.get("kind") not in ("parse", "annotation"):
            raise WorkspaceError("bad_request", "Only notes, change requests and questions can be resolved.")
        saved = self._resolve(record, note, actor)
        self._changed()
        return saved

    def _resolve(self, record: Dict[str, Any], note: str, actor: str) -> Dict[str, Any]:
        record.update({"status": "resolved", "resolution": note, "resolved_by": actor, "resolved": now()})
        return self._put(record)

    def delete(self, record_id: str, actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "delete a record")
        if self._delete_with_links(record_id):
            self.verify_locks()  # the last check may have reported the lock or keep-out just removed
        self._changed()
        return {"deleted": record_id}

    def _delete_with_links(self, record_id: str) -> bool:
        """Delete a record and everything made from it. True if a lock or keep-out went with it."""
        store = self.store()
        removed_lock = False
        for record in self.records():
            linked = record.get("annotation_id") == record_id or record.get("parse_id") == record_id
            if record.get("id") == record_id or linked:
                if record.get("id") != record_id:
                    removed_lock = self._delete_with_links(record["id"]) or removed_lock
                    continue
                self.adapter.delete_record(record_id)
                if record.get("kind") == "lock":
                    removed_lock = True
                    store.update("lock_baselines", {}, lambda b: b.pop(record_id, None) and None)
        return removed_lock

    # ------------------------------------------------------------ locks and edits

    def _keepout_zones(self, tokens: List[str], clear_mm: Optional[float]) -> List[Dict[str, Any]]:
        """The space a keep-out reserves in front of each picked face. Picked bodies need no zone:
        the space they fill is the zone. Edges and corners have no space to reserve."""
        kinds = {d.get("token"): locks.entity_kind(d.get("type")) for d in self.adapter.describe(tokens)}
        if any(kinds.get(t) in ("edge", "corner") for t in tokens):
            raise WorkspaceError("bad_selection", "A keep-out zone is a space, so it is made from a face (the space in front "
                                 "of it) or a body (the space it fills). To freeze an edge or corner, use Don't touch.")
        faces = [t for t in tokens if kinds.get(t) == "face"]
        if not faces:
            return []
        try:
            depth = float(clear_mm or 0)
        except (TypeError, ValueError):
            depth = 0.0
        if not 0 < depth <= 10000:
            raise WorkspaceError("bad_request", "Say how far in front of the face must stay empty, in mm.")
        try:
            return [self.adapter.keepout_zone(t, depth) for t in faces]
        except AdapterError as exc:
            raise WorkspaceError(exc.code, exc.message) from None

    def _add_lock(self, tokens, reason, mode, box_mm, actor, parse_id=None, exempt=None, status=None,
                  clear_mm=None) -> Dict[str, Any]:
        if mode not in ("lock", "keepout"):
            raise WorkspaceError("bad_request", "mode must be 'lock' or 'keepout'.")
        if not tokens and not box_mm:
            raise WorkspaceError("bad_request", "A lock needs geometry, or a keepout box [minx,miny,minz,maxx,maxy,maxz] in mm.")
        record = {"id": new_id(), "kind": "lock", "mode": mode, "reason": reason, "by": actor, "created": now(),
                  "status": status or ("confirmed" if actor == "tpm" else "suggested")}
        if box_mm:
            if len(box_mm) != 6:
                raise WorkspaceError("bad_request", "box_mm must be six numbers.")
            record["box_mm"] = [float(v) for v in box_mm]
        if mode == "keepout" and tokens and not box_mm:
            zones = self._keepout_zones(tokens, clear_mm)
            if zones:
                record.update(zones=zones, clear_mm=float(clear_mm))
        if parse_id:
            record["parse_id"] = parse_id
        if exempt:
            record["exempt_tokens"] = list(exempt)
        saved = self._put(record, tokens)
        if mode == "lock":
            snapshot = self.adapter.snapshot(tokens)
            self.store().update("lock_baselines", {}, lambda b: b.__setitem__(
                record["id"], {"reason": reason, "fingerprints": snapshot, "captured": now()}))
        else:
            try:  # a space that is not empty now is reported at once, not blamed on Claude's next edit
                self.verify_locks()
            except AdapterError:
                pass  # it is checked again after every edit
        return saved

    def add_lock(self, tokens: List[str], reason: str, mode: str, box_mm: Optional[List[float]], actor: str,
                 clear_mm: Optional[float] = None) -> Dict[str, Any]:
        """Lock geometry ('lock': Don't touch) or reserve empty space ('keepout'). Claude's are enforced at
        once and shown as suggested."""
        saved = self._add_lock(tokens, reason, mode, box_mm, actor, clear_mm=clear_mm)
        self._changed()
        return saved

    def remove_lock(self, lock_id: str, actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "remove a lock")
        if self._record(lock_id).get("kind") != "lock":
            raise WorkspaceError("bad_request", "That id is not a lock.")
        self._delete_with_links(lock_id)
        self.verify_locks()
        self._changed()
        return {"removed": lock_id}

    def accept_lock_change(self, lock_id: str, actor: str) -> Dict[str, Any]:
        """TPM accepts the locked geometry as it is now; it becomes the new reference."""
        _tpm_only(actor, "accept a change to locked geometry")
        store = self.store()
        lock = next((r for r in self.records("lock") if r["id"] == lock_id), None)
        if lock is None:
            store.update("lock_baselines", {}, lambda b: b.pop(lock_id, None) and None)
        else:
            snapshot = self.adapter.snapshot(lock.get("tokens", []))
            store.update("lock_baselines", {}, lambda b: b.__setitem__(
                lock_id, {"reason": lock.get("reason", ""), "fingerprints": snapshot, "captured": now()}))
        result = self.verify_locks()
        self._changed()
        return result

    def verify_locks(self) -> Dict[str, Any]:
        """Compare every locked entity with how it was when locked; test every keepout."""
        store = self.store()
        records = self.records()
        active = {l["id"]: l for l in locks.active_locks(records, "lock")}
        baselines: Dict[str, Any] = store.get("lock_baselines", {})
        for lock_id, lock in active.items():
            if lock_id not in baselines:
                baselines[lock_id] = {"reason": lock.get("reason", ""), "captured": now(),
                                      "fingerprints": self.adapter.snapshot(lock.get("tokens", []))}
        store.set("lock_baselines", baselines)

        before: Dict[str, Any] = {}
        lock_of: Dict[str, str] = {}
        for lock_id, baseline in baselines.items():
            for token, fingerprint in baseline["fingerprints"].items():
                before[token] = fingerprint
                lock_of[token] = lock_id
        after = self.adapter.snapshot(sorted(before)) if before else {}
        violations = locks.compare_snapshots(before, after, lock_of)
        for violation in violations:
            violation["reason"] = baselines[violation["lock_id"]].get("reason", "")

        keepouts = locks.active_locks(records, "keepout")
        keepout_tokens = sorted({t for k in keepouts for t in k.get("tokens", [])})
        specs = locks.keepout_specs(records, self.adapter.snapshot(keepout_tokens) if keepout_tokens else {})
        intrusions = self.adapter.keepout_intrusions(specs) if specs else []
        reasons = {k["id"]: k.get("reason", "") for k in keepouts}
        for intrusion in intrusions:
            intrusion["reason"] = reasons.get(intrusion["id"], "")

        result = {"time": now(), "ok": not violations and not intrusions, "locks_checked": len(baselines),
                  "keepouts_checked": len(specs), "violations": violations, "keepout_intrusions": intrusions}
        store.set("last_verify", result)
        return result

    def start_revision(self, actor: str) -> Dict[str, Any]:
        """Make a working copy. Edits are only ever allowed on a copy."""
        info = self.adapter.start_revision()
        store = self.store()
        store.set("baseline", {"time": now(), "bodies": self.adapter.bodies(True)})
        store.set("review", {"state": "none"})
        store.set("edit", None)
        self.verify_locks()
        self._changed()
        return info

    def begin_edit(self, description: str, touching: List[str], actor: str) -> Dict[str, Any]:
        """Required before any modelling. Refuses a plan that touches locked geometry."""
        status = self.status()
        if not status.get("is_working_copy"):
            raise WorkspaceError("not_a_copy", "This is the user's original. Call start_revision first; edits happen on a copy.")
        store = self.store()
        if store.get("edit"):
            raise WorkspaceError("edit_open", "An edit is already open. Call finish_edit first.")
        records = self.records()
        conflicts = locks.check_plan(touching, records)
        overridden: List[str] = []
        if conflicts:
            needed = sorted(c["lock_id"] for c in conflicts)
            overrides = store.get("overrides", [])
            approved = next((o for o in overrides if o["status"] == "approved" and set(needed) <= set(o["lock_ids"])), None)
            if approved is None:
                pending = next((o for o in overrides if o["status"] == "pending" and o["lock_ids"] == needed), None)
                if pending is None:
                    pending = {"id": new_id(), "lock_ids": needed, "description": description,
                               "status": "pending", "requested": now()}
                    store.append("overrides", pending)
                    self._changed()
                raise WorkspaceError(
                    "locked",
                    "Refused: this plan touches locked geometry (" + "; ".join(c["reason"] or c["lock_id"] for c in conflicts)
                    + f"). Approval request {pending['id']} is waiting for the TPM in the panel. "
                    "Change the plan to avoid the locked geometry, or wait for their decision.")
            approved["status"] = "used"
            store.set("overrides", overrides)
            overridden = needed
        before = self.verify_locks()
        edit = {"id": new_id(), "description": description, "touching": touching,
                "overridden_locks": overridden, "started": now(), "by": actor}
        store.set("edit", edit)
        self._changed()
        return {"edit_id": edit["id"], "locks_checked": before["locks_checked"], "locks_ok_before": before["ok"],
                "overridden_locks": overridden,
                "next": "Model through the Fusion MCP, then call finish_edit. Do not touch locked geometry."}

    def finish_edit(self, decisions: List[Dict[str, Any]], actor: str) -> Dict[str, Any]:
        """Required after modelling. Verifies locks and keepouts, and logs the decisions."""
        store = self.store()
        edit = store.get("edit")
        if not edit:
            raise WorkspaceError("no_edit", "No edit is open. Call begin_edit before modelling.")
        for lock_id in edit.get("overridden_locks", []):
            lock = next((r for r in self.records("lock") if r["id"] == lock_id), None)
            if lock:
                snapshot = self.adapter.snapshot(lock.get("tokens", []))
                store.update("lock_baselines", {}, lambda b: b.__setitem__(
                    lock_id, {"reason": lock.get("reason", ""), "fingerprints": snapshot, "captured": now()}))
        result = self.verify_locks()
        for decision in decisions or []:
            self._log_decision(decision, actor, edit["id"])
        store.set("edit", None)
        store.append("edits", {**edit, "finished": now(), "ok": result["ok"]})
        self._changed()
        out = {"edit_id": edit["id"], **result}
        if not result["ok"]:
            out["action_required"] = ("Locked geometry changed or a keepout is occupied. Undo or repair it in a new "
                                      "edit. The revision cannot be approved until verification passes.")
        return out

    def decide_override(self, override_id: str, approve: bool, actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "approve a plan that touches locked geometry")
        store = self.store()
        overrides = store.get("overrides", [])
        for override in overrides:
            if override["id"] == override_id and override["status"] == "pending":
                override.update({"status": "approved" if approve else "denied", "decided": now()})
                store.set("overrides", overrides)
                self._changed()
                return override
        raise WorkspaceError("not_found", "No pending approval request with that id.")

    # ------------------------------------------------------------ regions

    def _accessory_facts(self) -> List[Dict[str, Any]]:
        facts = []
        for summary in self.accessories.list():
            accessory = self.accessories.get(summary["id"])
            accessory["envelope_mm"] = summary["envelope_mm"]
            facts.append(accessory)
        return facts

    def _bodies(self, detail: bool = True) -> List[Dict[str, Any]]:
        bodies = self.adapter.bodies(detail)
        reference = {t for r in self.records("accessory_ref") for t in r.get("tokens", [])}
        for body in bodies:
            body["reference"] = body["token"] in reference
        return bodies

    def detect_regions(self, actor: str) -> List[Dict[str, Any]]:
        """Rule-based suggestions. No AI involved."""
        profile = self.profile()
        found = regions.detect(self._bodies(), self._accessory_facts(), profile.get("min_wall_mm") or 1.2)
        existing = {(r.get("name"), tuple(sorted(r.get("tokens", [])))) for r in self.records("region")}
        saved = []
        for suggestion in found:
            if (suggestion["name"], tuple(suggestion["tokens"])) in existing:
                continue
            tokens = suggestion.pop("tokens")
            record = {"id": new_id(), "kind": "region", "status": "suggested", "source": "rule", "created": now(), **suggestion}
            saved.append(self._put(record, tokens))
        self._changed()
        return saved

    def save_region(self, tokens: List[str], fields: Dict[str, Any], actor: str) -> Dict[str, Any]:
        if not tokens:
            raise WorkspaceError("bad_request", "A region needs geometry.")
        if not str(fields.get("name", "")).strip():
            raise WorkspaceError("bad_request", "Type a name for this area first.")
        record = {"id": new_id(), "kind": "region", "created": now(), "source": actor,
                  "status": "confirmed" if actor == "tpm" else "suggested"}
        for key in ("name", "role", "function", "constraints", "accessory", "fit_class", "confidence"):
            if fields.get(key):
                record[key] = fields[key]
        saved = self._put(record, tokens)
        self._changed()
        return saved

    # ------------------------------------------------------------ accessories

    def accessory_list(self, query: str = "") -> List[Dict[str, Any]]:
        return self.accessories.list(query)

    def accessory_get(self, accessory_id: str) -> Dict[str, Any]:
        return self._wrap(lambda: self.accessories.view(accessory_id))

    def accessory_save(self, accessory_id: str, fields: Dict[str, Any], actor: str) -> Dict[str, Any]:
        result = self._wrap(lambda: self.accessories.save(accessory_id, fields))
        self._changed()
        return result

    def accessory_set_value(self, accessory_id, group, name, value, unit, source, source_ref, actor) -> Dict[str, Any]:
        result = self._wrap(lambda: self.accessories.set_value(accessory_id, group, name, value, unit, source, source_ref, actor))
        self._changed()
        return {"in_use": result}

    def accessory_approve(self, accessory_id: str, group: str, name: str, as_measured: bool, actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "approve an accessory value")
        result = self._wrap(lambda: self.accessories.approve(accessory_id, group, name, as_measured))
        self._changed()
        return {"in_use": result}

    def accessory_insert(self, accessory_id: str, actor: str) -> Dict[str, Any]:
        """Add the accessory as a reference body, with its keepouts and interfaces."""
        status = self.status()
        if not status.get("is_working_copy"):
            raise WorkspaceError("not_a_copy", "Call start_revision first; an accessory is inserted into a copy.")
        accessory = self._wrap(lambda: self.accessories.get(accessory_id))
        model = accessory.get("model") or {}
        envelope = self.accessories.envelope(accessory)
        if model.get("step_path"):
            placed = self.adapter.import_step(model["step_path"], f"REF {accessory['name']}")
        elif envelope:
            placed = self.adapter.insert_reference_box(f"REF {accessory['name']}", envelope)
        else:
            raise WorkspaceError("no_model", "This part has no 3D model and no length, width and height yet.")
        tokens = placed.get("tokens", [])
        self._put({"id": new_id(), "kind": "accessory_ref", "accessory": accessory["id"], "name": accessory["name"],
                   "created": now()}, tokens)
        for keepout in accessory.get("keepouts", []):
            if keepout.get("box_mm"):
                self._add_lock([], f"{accessory['name']}: {keepout.get('name', 'keepout')}. {keepout.get('reason', '')}".strip(),
                               "keepout", keepout["box_mm"], actor, exempt=tokens, status="confirmed")
        for interface in accessory.get("interfaces", []):
            self._put({"id": new_id(), "kind": "region", "status": "confirmed", "source": "accessory", "created": now(),
                       "name": f"{accessory['name']}: {interface.get('name', 'interface')}", "role": "interface",
                       "function": interface.get("description", ""), "accessory": accessory["id"],
                       "fit_class": interface.get("fit_class", "")}, tokens)
        self.accessories.add_used_in(accessory["id"], status.get("document") or "")
        self._changed()
        return {"placed": placed, "keepouts": len(accessory.get("keepouts", [])),
                "interfaces": len(accessory.get("interfaces", [])),
                "note": "Placed at the origin. Box keepouts are in model coordinates and do not follow the body if it is moved."}

    def _wrap(self, call):
        try:
            return call()
        except (AccessoryError, ProfileError) as exc:
            raise WorkspaceError("bad_request", str(exc)) from None

    # ------------------------------------------------------------ hardware profile

    def profile(self) -> Dict[str, Any]:
        return self._wrap(lambda: self.profile_library.get(self.settings()["profile"]))

    def update_settings(self, changes: Dict[str, Any], actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "change project settings")
        allowed = {k: v for k, v in changes.items() if k in DEFAULT_SETTINGS}
        if "profile" in allowed:
            self._wrap(lambda: self.profile_library.get(allowed["profile"]))
        self.store().update("settings", {}, lambda s: s.update(allowed))
        self._changed()
        return self.settings()

    def fit_dimension(self, nominal_mm: float, fit_class: str, feature: str, what: str, request_id: str, actor: str) -> Dict[str, Any]:
        """The size to model for a fit. Logged, so the dimension is traceable."""
        result = self._wrap(lambda: profiles.apply_fit(self.profile(), nominal_mm, fit_class, feature))
        self._log_decision({"what": what or f"{feature} for {nominal_mm:g} mm part", "value": result["target_mm"], "unit": "mm",
                            "reason": f"{fit_class} fit: nominal {nominal_mm:g} mm {'+' if feature == 'hole' else '-'} "
                                      f"{result['offset_mm']:g} mm offset from profile {result['profile']}"
                                      + ("" if result["calibrated"] else " (placeholder, not calibrated)"),
                            "request_id": request_id}, actor)
        return result

    def calibration_coupon(self) -> Dict[str, Any]:
        return profiles.calibration_coupon(self.profile())

    def record_calibration(self, offsets: Dict[str, float], actor: str) -> Dict[str, Any]:
        profile = self._wrap(lambda: profiles.record_calibration(self.profile(), offsets))
        self.profile_library.save(profile)
        self._log_decision({"what": "fit offsets", "value": offsets, "reason": "calibration print results"}, actor)
        self._changed()
        return profile

    def record_print_measurement(self, designed_mm: float, measured_mm: float, actor: str) -> Dict[str, Any]:
        """Calibrate every fit from one printed hole: its designed size and its measured size."""
        profile = self.profile()
        result = self._wrap(lambda: profiles.apply_print_measurement(profile, designed_mm, measured_mm))
        self.profile_library.save(profile)
        self._log_decision({"what": "fit offsets", "value": result["offset_change_mm"], "unit": "mm",
                            "reason": f"printed hole designed {designed_mm:g} mm measured {measured_mm:g} mm "
                                      f"(error {result['error_mm']:+g} mm)"}, actor)
        self._changed()
        return dict(result, fits=profile["fits"])

    def fit_feedback(self, fit_class: str, feedback: str, actor: str) -> Dict[str, Any]:
        profile = self._wrap(lambda: profiles.fit_feedback(self.profile(), fit_class, feedback))
        self.profile_library.save(profile)
        self._log_decision({"what": f"{fit_class} fit offset", "value": profile["fits"][fit_class]["offset_mm"], "unit": "mm",
                            "reason": f"print feedback: {feedback}"}, actor)
        self._changed()
        return profile["fits"][fit_class]

    # ------------------------------------------------------------ decisions and rules

    def _log_decision(self, decision: Dict[str, Any], actor: str, edit_id: str = "") -> Dict[str, Any]:
        entry = {"id": new_id(), "time": now(), "by": actor, "edit_id": edit_id}
        entry.update({k: decision.get(k) for k in ("what", "value", "unit", "reason", "request_id") if decision.get(k) is not None})
        if not entry.get("what") or not entry.get("reason"):
            raise WorkspaceError("bad_request", "A decision needs 'what' and 'reason'.")
        return self.store().append("decisions", entry)

    def log_decision(self, decision: Dict[str, Any], actor: str) -> Dict[str, Any]:
        edit = self.store().get("edit") or {}
        return self._log_decision(decision, actor, edit.get("id", ""))

    def decisions(self) -> List[Dict[str, Any]]:
        return self.store().get("decisions", [])

    def add_rule(self, text: str, actor: str) -> Dict[str, Any]:
        """A standing project rule. Claude's are proposals until the TPM confirms."""
        if not text.strip():
            raise WorkspaceError("bad_request", "Type the instruction first.")
        rule = {"id": new_id(), "text": text.strip(), "by": actor, "time": now(),
                "status": "active" if actor == "tpm" else "proposed"}
        self.store().append("rules", rule)
        self._changed()
        return rule

    def decide_rule(self, rule_id: str, keep: bool, actor: str) -> List[Dict[str, Any]]:
        _tpm_only(actor, "confirm or remove a project rule")

        def change(rules):
            kept = []
            for rule in rules:
                if rule["id"] == rule_id:
                    if not keep:
                        continue
                    rule["status"] = "active"
                kept.append(rule)
            return kept

        rules = self.store().update("rules", [], change)
        self._changed()
        return rules

    def log_test(self, description: str, outcome: str, actor: str) -> Dict[str, Any]:
        """Record a physical test or an analysis result, so it is not lost."""
        if not description.strip():
            raise WorkspaceError("bad_request", "A test record needs a description.")
        return self.store().append("tests", {"id": new_id(), "time": now(), "by": actor,
                                             "description": description.strip(), "outcome": outcome})

    # ------------------------------------------------------------ review

    def compare_revision(self) -> Dict[str, Any]:
        baseline = self.store().get("baseline")
        if not baseline:
            raise WorkspaceError("no_baseline", "There is nothing to compare yet: no copy has been made for Claude to work on.")
        result = diff_bodies(baseline["bodies"], self.adapter.bodies(True))
        result["baseline_time"] = baseline["time"]
        self.store().set("last_compare", {k: result[k] for k in ("bodies_added", "bodies_removed", "bodies_changed",
                                                                 "changed_tokens", "unchanged")})
        return result

    def run_checks(self) -> List[Dict[str, Any]]:
        """Automatic checks: fits, printability, locks and keepouts, walls, interference."""
        settings = self.settings()
        records = self.records()
        results: List[Dict[str, Any]] = []

        needs_fit = [r for r in records if r.get("status") != "rejected" and (
            (r.get("kind") == "parse" and r.get("type") in ("interface", "fit"))
            or (r.get("kind") == "region" and r.get("accessory")))]
        missing = [r for r in needs_fit if not r.get("fit_class")]
        results.append({"check": "fit classes", "status": "fail" if missing else "pass",
                        "detail": (f"{len(missing)} part fit(s) do not say how tight: "
                                   + ", ".join(str(r.get("name") or r.get("text") or r["id"]) for r in missing[:5]))
                        if missing else f"{len(needs_fit)} part fit(s), each with a fit chosen",
                        "tokens": sorted({t for r in missing for t in r.get("tokens", [])})})

        verify = self.verify_locks()
        results.append({"check": "locks", "status": "pass" if not verify["violations"] else "fail",
                        "detail": f"{verify['locks_checked']} lock(s) checked, {len(verify['violations'])} violation(s)",
                        "tokens": [v["token"] for v in verify["violations"]]})
        results.append({"check": "keepouts", "status": "pass" if not verify["keepout_intrusions"] else "fail",
                        "detail": f"{verify['keepouts_checked']} keepout(s) checked, {len(verify['keepout_intrusions'])} intrusion(s)",
                        "tokens": [i["body_token"] for i in verify["keepout_intrusions"]]})

        try:
            results.extend(_summarise(profiles.printability(self.profile(), self._bodies(), settings["print_up"])))
        except WorkspaceError as exc:
            results.append({"check": "printability", "status": "unclear", "detail": exc.message, "tokens": []})

        try:
            clashes = self.adapter.interference()
            results.append({"check": "interference", "status": "fail" if clashes else "pass",
                            "detail": "; ".join(f"{c.get('a_name')} overlaps {c.get('b_name')} by {c.get('volume_mm3', 0):g} mm³"
                                                for c in clashes[:5]) or "No bodies overlap",
                            "tokens": sorted({t for c in clashes for t in (c.get("a"), c.get("b")) if t})})
        except AdapterError as exc:
            results.append({"check": "interference", "status": "unclear", "detail": exc.message, "tokens": []})

        self.store().set("last_checks", {"time": now(), "results": results})
        return results

    def submit_for_review(self, summary: str, checklist: List[Dict[str, Any]], actor: str) -> Dict[str, Any]:
        """Claude hands the revision over. Each requirement is met / not_met / unclear, with notes."""
        store = self.store()
        if store.get("edit"):
            raise WorkspaceError("edit_open", "Call finish_edit before submitting for review.")
        for item in checklist:
            if item.get("status") not in CHECKLIST_STATUS or not item.get("requirement"):
                raise WorkspaceError("bad_request", f"Each checklist item needs a requirement and a status in {CHECKLIST_STATUS}.")
        review = {"state": "in_review", "summary": summary, "submitted": now(),
                  "checklist": [{k: i.get(k, "") for k in ("requirement", "status", "notes", "request_id")} for i in checklist]}
        store.set("review", review)
        store.update("proposals", [], lambda items: [dict(p, status="done") if p["status"] == "approved" else p for p in items])
        self.touch("submit_for_review", working=False, label="")
        checks = self.run_checks()
        try:
            compare = self.compare_revision()
        except WorkspaceError:
            compare = None
        self._changed()
        if compare:  # counts, not token lists: the panel has the detail, the model only needs the shape of it
            compare = {"bodies_added": len(compare["bodies_added"]), "bodies_removed": len(compare["bodies_removed"]),
                       "bodies_changed": [{k: (len(v) if isinstance(v, list) and k.startswith("faces_") else v)
                                           for k, v in b.items() if k != "token"} for b in compare["bodies_changed"][:20]],
                       "unchanged": compare["unchanged"]}
        return {"review": review, "checks": checks, "compare": compare}

    def add_review_comment(self, tokens: List[str], severity: str, text: str, actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "add a review comment")
        if severity not in SEVERITIES:
            raise WorkspaceError("bad_request", f"severity must be one of {SEVERITIES}.")
        record = {"id": new_id(), "kind": "review", "severity": severity, "text": text.strip(), "by": actor,
                  "created": now(), "status": "closed" if severity == "approved" else "open"}
        saved = self._put(record, tokens)
        self._changed()
        return saved

    def respond_to_review(self, record_id: str, response: str, actor: str) -> Dict[str, Any]:
        """Claude says how an item was addressed. Only the TPM can close it."""
        record = self._record(record_id)
        if record.get("kind") != "review":
            raise WorkspaceError("bad_request", "That id is not a review comment.")
        record.update({"response": response, "responded": now()})
        if record.get("status") == "open":
            record["status"] = "addressed"
        saved = self._put(record)
        self._changed()
        return saved

    def close_review_comment(self, record_id: str, reopen: bool, actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "close or reopen a review comment")
        record = self._record(record_id)
        record["status"] = "open" if reopen else "closed"
        saved = self._put(record)
        self._changed()
        return saved

    def decide_review(self, approve: bool, actor: str) -> Dict[str, Any]:
        """Approve the revision, or send it back so open comments become the next task."""
        _tpm_only(actor, "approve or send back a revision")
        store = self.store()
        review = store.get("review") or {"state": "none"}
        if approve:
            blockers = []
            if store.get("edit"):
                blockers.append("Claude is still in the middle of a change")
            verify = self.verify_locks()
            if verify["violations"]:
                blockers.append(f"{len(verify['violations'])} protected item(s) were changed (see the Check tab)")
            if verify["keepout_intrusions"]:
                blockers.append(f"{len(verify['keepout_intrusions'])} space(s) that must stay empty have something in them")
            wrong = [r for r in self.records("review") if r.get("severity") == "wrong" and r.get("status") != "closed"]
            if wrong:
                blockers.append(f"{len(wrong)} comment(s) marked Wrong are still open")
            if blockers:
                raise WorkspaceError("blocked", "Can't approve yet: " + "; ".join(blockers) + ".")
            # Approving accepts what Claude said it met: those requests are done and move to the history.
            met = {i.get("request_id") for i in review.get("checklist", []) if i.get("status") == "met" and i.get("request_id")}
            for record in self.records():
                if record.get("id") in met and record.get("kind") in ("annotation", "parse") and record.get("status") != "resolved":
                    self._resolve(record, "Met, and approved in review", actor)
        review.update({"state": "approved" if approve else "sent_back", "decided": now()})
        store.set("review", review)
        self._changed()
        return review

    # ------------------------------------------------------------ sketches

    def sketch_brief(self, token: str, actor: str) -> Dict[str, Any]:
        """A rough sketch and the intent tagged on it. The original is locked so it is preserved."""
        brief = self.adapter.sketch_brief(token)
        if not any(token in l.get("tokens", []) for l in locks.active_locks(self.records(), "lock")):
            self._add_lock([token], "Original rough sketch (preserved)", "lock", None, actor, status="confirmed")
        curve_tokens = {c["token"] for c in brief.get("curves", [])} | {token}
        brief["notes"] = [self._with_parses(a) for a in self.records("annotation") if curve_tokens & set(a.get("tokens", []))]
        self._changed()
        return brief

    def register_refined_sketch(self, original: str, refined: str, changes: List[Dict[str, Any]], actor: str) -> Dict[str, Any]:
        """Link the refined sketch to the original and list every change with its reason."""
        for change in changes:
            if not change.get("what") or not change.get("why"):
                raise WorkspaceError("bad_request", "Each change needs 'what' and 'why'.")
        record = {"id": new_id(), "kind": "refine", "original": original, "refined": refined, "created": now(),
                  "changes": [{k: c.get(k, "") for k in ("what", "from", "to", "why")} for c in changes]}
        saved = self._put(record, [original, refined])
        self._changed()
        return saved

    # ------------------------------------------------------------ what Claude is doing

    def touch(self, tool: str = "", working: Optional[bool] = None, label: Optional[str] = None) -> None:
        """Record that Claude just did something, so the panel can show it is working."""
        def change(activity):
            activity["last"] = now()
            if tool:
                activity["tool"] = tool
            if working is not None:
                activity["working"] = working
                # An explicit stop is not itself activity; the next tool call after it is.
                activity["idle_since"] = activity["last"] if not working else ""
            else:
                activity["idle_since"] = ""
            if label is not None:
                activity["label"] = label
        self.store().update("activity", {}, change)

    def activity(self) -> Dict[str, Any]:
        """Cheap to call often: is Claude working, waiting for the TPM, or idle?"""
        store = self.store()
        activity = store.get("activity", {})
        age = None
        if activity.get("last"):
            then = datetime.strptime(activity["last"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            age = max(0, int((datetime.now(timezone.utc) - then).total_seconds()))
        edit = store.get("edit")
        stopped = bool(activity.get("idle_since")) and activity.get("idle_since") == activity.get("last")
        recent = not stopped and age is not None and age < (WORKING_FLAG_TIMEOUT_S if activity.get("working") else RECENT_CALL_S)
        return {"working": bool(edit) or recent, "age_s": age, "label": activity.get("label") or "",
                "tool": activity.get("tool") or "", "editing": (edit or {}).get("description", ""),
                "inbox_unread": len([i for i in store.get("inbox", []) if not i.get("read")]),
                "stamp": activity.get("last", "")}

    def mark_seen(self) -> None:
        """Claude has read the brief: every current note has now been through Claude."""
        ids = [r["id"] for r in self.records("annotation")]
        self.store().update("seen", [], lambda seen: sorted(set(seen) | set(ids)))

    # ------------------------------------------------------------ Claude asks before it changes things

    def propose_change(self, summary: str, steps: List[str], actor: str) -> Dict[str, Any]:
        """Claude's plan, put to the TPM for a go-ahead before any modelling."""
        if not summary.strip():
            raise WorkspaceError("bad_request", "A proposal needs a summary.")
        proposal = {"id": new_id(), "summary": summary.strip(), "steps": [str(s) for s in (steps or [])][:12],
                    "status": "pending", "by": actor, "time": now()}
        def change(items):
            return [p for p in items if p["status"] != "pending"] + [proposal]  # one open proposal at a time
        self.store().update("proposals", [], change)
        self._changed()
        return proposal

    def decide_proposal(self, proposal_id: str, approve: bool, actor: str) -> Dict[str, Any]:
        _tpm_only(actor, "approve a proposed change")
        store = self.store()
        proposals = store.get("proposals", [])
        for proposal in proposals:
            if proposal["id"] == proposal_id and proposal["status"] == "pending":
                proposal.update({"status": "approved" if approve else "declined", "decided": now()})
                store.set("proposals", proposals)
                self._changed()
                return proposal
        raise WorkspaceError("not_found", "No pending proposal with that id.")

    def require_go_ahead(self, description: str, approved_in_chat: bool, actor: str) -> Dict[str, Any]:
        """Before modelling: the TPM must have approved a proposal in the panel, or said so in chat."""
        proposals = self.store().get("proposals", [])
        approved = next((p for p in reversed(proposals) if p["status"] == "approved"), None)
        if approved:
            return {"approved": "panel", "proposal_id": approved["id"]}
        if approved_in_chat:
            self._log_decision({"what": "go-ahead", "value": "approved in chat", "reason": f"TPM approved in chat: {description}"}, actor)
            return {"approved": "chat"}
        pending = next((p for p in proposals if p["status"] == "pending"), None)
        raise WorkspaceError("needs_go_ahead",
            ("Your proposal is still waiting for the TPM's OK in the panel." if pending else
             "Ask before changing the model: call propose_change with your plan and wait for the TPM's OK in the panel.")
            + " If they have already told you to go ahead in chat, pass approved_in_chat=true.")

    # ------------------------------------------------------------ Claude <-> panel

    def ask_claude(self, kind: str, note: str, actor: str) -> Dict[str, Any]:
        """An 'Ask Claude' button: queues a prepared request for the Claude session."""
        _tpm_only(actor, "queue a request")
        if kind == "build":
            if not note.strip():
                raise WorkspaceError("bad_request", "Describe the part you want first.")
            self.add_annotation([], note.strip(), actor, {"origin": "description"})
            prompt = BUILD_PROMPT + "\n\nDescription: " + note.strip()
        else:
            prompt = ASK_PROMPTS.get(kind, "")
            if note.strip():
                prompt = (prompt + " " + note.strip()).strip()
        if not prompt:
            raise WorkspaceError("bad_request", "Nothing to ask.")
        selection = [item.get("token") for item in self.adapter.get_selection().get("items", [])]
        item = {"id": new_id(), "kind": kind, "prompt": prompt, "selection": selection, "time": now(), "read": False}
        self.store().append("inbox", item)
        return item

    def read_inbox(self, actor: str) -> List[Dict[str, Any]]:
        store = self.store()
        unread = [i for i in store.get("inbox", []) if not i.get("read")]
        if unread and actor == "claude":
            store.update("inbox", [], lambda items: [dict(i, read=True) for i in items])
            self.touch("get_inbox", working=True, label="Reading your request")
            self._changed()
        return unread

    def set_status(self, text: str, actor: str) -> Dict[str, Any]:
        status = {"text": text[:200], "time": now(), "by": actor}
        self.store().set("status", status)
        if actor == "claude":
            self.touch("set_status", working=bool(text.strip()), label=text[:200])
        try:
            self.adapter.notify_panel("refresh")
        except Exception:  # noqa: BLE001
            pass
        return status

    def highlight_record(self, record_id: str) -> Dict[str, Any]:
        record = self._record(record_id)
        zones = list(record.get("zones") or []) + ([locks.box_zone(record["box_mm"])] if record.get("box_mm") else [])
        if zones:  # a keep-out: show the space, not the face it was taken from
            return self.adapter.highlight([], None, zones)
        return self.adapter.highlight(record.get("tokens", []))

    # ------------------------------------------------------------ names on the model

    def names_at(self, tokens: List[str]) -> Dict[str, Dict[str, Any]]:
        """What the TPM has called each of these entities: the confirmed names on it, or else on its body.

        For the name flag in the model and the selection line in the panel. Only the records stored on
        these entities are read (the adapter's records_on), so it is quick enough to run on every click.
        """
        reader = getattr(self.adapter, "records_on", None)
        if reader is None or not tokens:
            return {}
        found: Dict[str, Dict[str, Any]] = {}
        for entry in reader(tokens):
            own = _names(entry.get("records", []))
            body = [] if own else _names(entry.get("body_records", []))
            if own or body:
                found[entry["token"]] = {"names": own or body, "on": "body" if body else "self"}
        return found

    def flag_selection(self) -> List[Dict[str, Any]]:
        """Fly a flag with its name over each picked thing that has one, and take down the flags of
        things no longer picked. Called by the add-in whenever the selection changes. In markups
        view every name already has its flag, so a click adds none."""
        show = getattr(self.adapter, "show_flags", None)
        if show is None:
            return []
        items = self.adapter.get_selection().get("items", [])
        named = self.names_at([i["token"] for i in items if i.get("token")])
        flags: List[Dict[str, Any]] = []
        for item in items:
            entry = named.get(item.get("token"))
            if not entry:
                continue
            text = flag_text("label", " · ".join(entry["names"]))
            if any(f["text"] == text for f in flags):
                continue  # several picked faces of one named feature get one flag
            flags.append({"token": item["token"], "text": text, "point_mm": item.get("pick_point_mm")})
        flags = flags[:MAX_FLAGS]
        if flags:  # only a design already in use has names, so reading its settings writes nothing to it
            settings = self.settings()
            if settings.get("markups", True):
                flags = []
            rgb = colors.palette(settings.get("colors"))["kinds"]["label"]["rgb"]
            for flag in flags:
                flag["rgb"] = rgb
        show(flags)
        return flags

    # ------------------------------------------------------------ colours

    def refresh_overlay(self) -> List[Dict[str, Any]]:
        """Colour the model by its markups, or show it plain when the TPM has switched markups off."""
        settings = self.settings()
        if not settings.get("markups", True):
            self.adapter.set_overlay([])
            return []
        table = colors.palette(settings.get("colors"))
        records = self.records()
        parses_by_note: Dict[str, List[Dict[str, Any]]] = {}
        for parse in records:
            if parse.get("kind") == "parse" and parse.get("status") != "rejected":
                parses_by_note.setdefault(parse["annotation_id"], []).append(parse)
        items = []
        labels = [MAX_LABELS]  # flags left to hand out: a crowded model stays readable

        def flagged(item, label):
            """Markups view flags each annotation with its text, so what is marked can be read on the model."""
            if label and labels[0] > 0:
                item["label"] = label
                labels[0] -= 1
            return item

        def add(record, rgb, state, label=None):
            if record.get("tokens"):
                # When several records share geometry the adapter shows one tint: the most important first.
                rank = {"lock": 0, "review": 1, "annotation": 2, "region": 3}.get(record.get("kind"), 4)
                items.append(flagged({"tokens": record["tokens"], "rgb": rgb, "opacity": table["opacity"].get(state, 0.6),
                                      "record_id": record["id"], "rank": rank}, label))

        for record in records:
            kind, state = record.get("kind"), record.get("status", "confirmed")
            if kind == "annotation":
                parses = parses_by_note.get(record["id"], [])
                done = request_done(record, parses)
                if parses:
                    top = min(parses, key=lambda p: colors.PRIORITY.index(p["type"]))
                    colour = "keepout" if top.get("mode") == "keepout" else top["type"]
                    state = "resolved" if done else "suggested" if top["status"] == "suggested" else "confirmed"
                    name = next((p.get("text") for p in parses if p["type"] == "label" and p.get("text")), "")
                    label = flag_text("label", name) if colour == "label" and name else flag_text(colour, record.get("text"))
                    add(record, table["kinds"][colour]["rgb"], state, None if done else label)
                else:
                    add(record, table["note"]["rgb"], state, None if done else flag_text("note", record.get("text")))
            elif kind == "region":
                if state != "suggested" or record.get("source") != "rule":  # untinted until confirmed: rule guesses are numerous
                    add(record, table["kinds"]["interface" if record.get("accessory") else "label"]["rgb"], state,
                        flag_text("label", record.get("name")) if state == "confirmed" else None)
            elif kind == "lock" and record.get("mode") == "keepout":
                # Drawn as the space itself, see-through, so it reads as empty room rather than as a part.
                zones = list(record.get("zones") or []) + ([locks.box_zone(record["box_mm"])] if record.get("box_mm") else [])
                rgb = table["kinds"]["keepout"]["rgb"]
                label = None if record.get("parse_id") else flag_text("keepout", record.get("reason"))  # else its note has it
                opacity = 0.3 if state != "suggested" else 0.15
                if zones:
                    item = {"zones": zones, "rgb": rgb, "opacity": opacity, "record_id": record["id"], "rank": 0}
                    if record.get("tokens"):
                        item["label_token"] = record["tokens"][0]
                    else:  # a typed box: flag its middle
                        box = locks.zone_bbox(zones[0])
                        item["label_point_mm"] = [(box[i] + box[i + 3]) / 2 for i in range(3)]
                    items.append(flagged(item, label))
                elif record.get("tokens"):  # the space a body fills
                    items.append(flagged({"tokens": record["tokens"], "rgb": rgb, "opacity": opacity,
                                          "record_id": record["id"], "rank": 0}, label))
            elif kind == "lock":
                add(record, table["kinds"]["lock"]["rgb"], state,
                    None if record.get("parse_id") else flag_text("lock", record.get("reason")))
            elif kind == "review" and record.get("status") != "closed":
                add(record, table["review"][record["severity"]]["rgb"], "confirmed", flag_text("review", record.get("text")))
        items.sort(key=lambda item: item["rank"])
        self.adapter.set_overlay(items)
        return items

    # ------------------------------------------------------------ the full picture

    def _with_parses(self, annotation: Dict[str, Any], parses: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        if parses is None:
            parses = [p for p in self.records("parse") if p.get("annotation_id") == annotation["id"]]
        out = dict(annotation)
        out["parses"] = parses
        out["read_as"] = colors.describe_parses(parses)
        return out

    def state(self) -> Dict[str, Any]:
        """Everything about the project. The panel shows it; the context bundle is built from it."""
        status = self.status()
        store = self.store()
        records = self.records()
        by_kind: Dict[str, List[Dict[str, Any]]] = {}
        for record in records:
            by_kind.setdefault(record.get("kind", ""), []).append(record)
        parses = by_kind.get("parse", [])
        seen = set(store.get("seen", []))
        annotations = []
        for a in by_kind.get("annotation", []):
            own = [p for p in parses if p.get("annotation_id") == a["id"]]
            annotations.append(dict(self._with_parses(a, own), seen=a["id"] in seen, done=request_done(a, own)))
        note_text = {a["id"]: a["text"] for a in annotations}
        open_parses = [dict(p, note=note_text.get(p.get("annotation_id"), "")) for p in parses
                       if p.get("status") in ("suggested", "confirmed")]
        reviews = by_kind.get("review", [])
        open_reviews = [r for r in reviews if r.get("status") != "closed"]
        review = store.get("review") or {"state": "none"}
        tasks = [p for p in open_parses if p["type"] == "change"]
        if review.get("state") == "sent_back":
            tasks += [dict(r, type="review") for r in open_reviews if r.get("severity") in ("wrong", "needs_change")]
        try:
            profile = self.profile()
        except WorkspaceError as exc:
            profile = {"error": exc.message}
        return {
            "status": status,
            "status_text": store.get("status"),
            "settings": self.settings(),
            "colors": colors.palette(self.settings().get("colors")),
            "annotations": annotations,
            "tasks": tasks,
            "questions": [p for p in open_parses if p["type"] == "question"]
                         + [dict(r, type="review") for r in open_reviews if r.get("severity") == "question"],
            "regions": by_kind.get("region", []),
            "locks": by_kind.get("lock", []),
            "lock_approvals": [o for o in store.get("overrides", []) if o["status"] == "pending"],
            "last_verify": store.get("last_verify"),
            "edit": store.get("edit"),
            "accessories_in_design": by_kind.get("accessory_ref", []),
            "profile": profile,
            "profiles": self.profile_library.list(),
            "rules": store.get("rules", []),
            "review": review,
            "review_comments": reviews,
            "last_checks": store.get("last_checks"),
            "last_compare": store.get("last_compare"),
            "refinements": by_kind.get("refine", []),
            "decisions": store.get("decisions", [])[-50:],
            "tests": store.get("tests", [])[-20:],
            "inbox_unread": len([i for i in store.get("inbox", []) if not i.get("read")]),
            "proposals": [p for p in store.get("proposals", []) if p["status"] in ("pending", "approved")],
        }

    def context_bundle(self) -> Dict[str, Any]:
        """What Claude needs before planning: the brief, the context and the open review."""
        self.mark_seen()
        state = self.state()
        for key in ("colors", "profiles", "last_compare", "last_checks"):
            state.pop(key, None)
        state["selection"] = self.adapter.get_selection()
        rule_parameters = {a["rule"]["parameter"] for a in state["annotations"] if a.get("rule")}
        if rule_parameters:
            state["rule_parameters"] = [p for p in self.adapter.parameters() if p["name"] in rule_parameters]
        state["accessories"] = [self.accessories.view(ref["accessory"]) for ref in state["accessories_in_design"]
                                if ref.get("accessory")]
        state["workflow"] = (
            "1 Brief: read this bundle. 2 Plan: restate your understanding, the dimensions and fit classes you will "
            "use, assumptions and questions, and wait for the TPM to agree. 3 Build: start_revision, then begin_edit, "
            "model through the Fusion MCP, finish_edit. 4 Review: submit_for_review. 5 Revise: address each open "
            "review comment, then submit again.")
        return state
