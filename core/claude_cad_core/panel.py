"""What the Fusion panel can ask for. Every call here acts as the TPM.

Kept in core (not in the add-in) so it is tested without Fusion. The panel
sends {method, args}; only the methods listed here exist.
"""

from __future__ import annotations

from typing import Any, Dict, List

from .adapter import AdapterError
from .workspace import Workspace, WorkspaceError

TPM = "tpm"


class PanelApi:
    def __init__(self, workspace: Workspace):
        self.ws = workspace

    def call(self, method: str, args: Dict[str, Any]) -> Any:
        handler = getattr(self, "do_" + str(method), None)
        if handler is None:
            raise WorkspaceError("unknown_action", "Unknown panel action.")
        return handler(args if isinstance(args, dict) else {})

    def _tokens(self, args: Dict[str, Any], need: int = 1) -> List[str]:
        """Geometry for an action: given explicitly, or whatever is selected in the model."""
        tokens = args.get("tokens")
        if not tokens:
            tokens = [i["token"] for i in self.ws.adapter.get_selection().get("items", []) if i.get("token")]
        if len(tokens) < need:
            raise WorkspaceError("no_selection", "Pick part of your model first: a face, edge, corner or body." if need == 1
                                 else f"Pick {need} things in your model first (hold Shift or Cmd to pick more than one).")
        return tokens

    def _used(self, a: Dict[str, Any]) -> None:
        """A note was made from the selection: clear it, as a finished Fusion command does."""
        if a.get("tokens"):
            return
        whole = getattr(self.ws.adapter, "pick_whole_bodies", None)
        if whole is not None:
            whole(False)
        clear = getattr(self.ws.adapter, "clear_selection", None)
        if clear is not None:
            clear()

    # --- picking: Fusion's own clicking picks faces, edges and corners; whole bodies are a mode
    def do_whole_body(self, a):
        whole = getattr(self.ws.adapter, "pick_whole_bodies", None)
        if whole is None:
            raise WorkspaceError("unsupported", "Picking whole bodies works inside Fusion.")
        return whole(bool(a.get("on")))

    def do_clear_selection(self, a):
        clear = getattr(self.ws.adapter, "clear_selection", None)
        return clear() if clear is not None else {"cleared": False}

    # --- state
    def do_state(self, a):
        return self.ws.state()

    def do_activity(self, a):
        return self.ws.activity()

    def do_decide_proposal(self, a):
        return self.ws.decide_proposal(a["id"], bool(a.get("approve")), TPM)

    def do_selection(self, a):
        """What is picked, with the names the TPM gave it, for the panel's selection line."""
        selection = self.ws.adapter.get_selection()
        items = selection.get("items", [])
        try:
            named = self.ws.names_at([i["token"] for i in items if i.get("token")])
        except (WorkspaceError, AdapterError):
            named = {}  # names are a nicety: the selection itself always comes back
        for item in items:
            entry = named.get(item.get("token"))
            if entry:
                item["names"], item["named_on"] = entry["names"], entry["on"]
        return selection

    def do_highlight(self, a):
        if a.get("zones"):
            return self.ws.adapter.highlight(a.get("tokens", []), a.get("rgb"), a["zones"])
        return self.ws.adapter.highlight(a.get("tokens", []), a.get("rgb"))

    def do_clear_highlight(self, a):
        return self.ws.adapter.clear_highlight()

    def do_refresh_overlay(self, a):
        return {"drawn": len(self.ws.refresh_overlay())}

    def do_parameters(self, a):
        return self.ws.adapter.parameters()

    # --- brief
    def do_add_note(self, a):
        return self.ws.add_annotation([] if a.get("whole") else self._tokens(a), a.get("text", ""), TPM)

    def do_annotate(self, a):
        tokens = [] if a.get("whole") else self._tokens(a)
        result = self.ws.annotate(tokens, a.get("kind", "note"), a.get("text", ""),
                                  {"accessory": a.get("accessory"), "fit_class": a.get("fit_class"),
                                   "clear_mm": a.get("clear_mm")}, TPM)
        if tokens:
            self._used(a)
        return result

    def do_measure(self, a):
        tokens = self._tokens(a, 2)
        return self.ws.add_measurement(tokens[0], tokens[1], a.get("text", ""), TPM)

    def do_add_parameter_rule(self, a):
        return self.ws.add_parameter_rule(a.get("parameter", ""), a.get("text", ""), TPM)

    def do_confirm(self, a):
        return self.ws.confirm(a["id"], TPM)

    def do_reject(self, a):
        return self.ws.reject(a["id"], TPM)

    def do_correct(self, a):
        return self.ws.correct(a["id"], a.get("fields", {}), TPM)

    def do_resolve(self, a):
        return self.ws.resolve(a["id"], a.get("note", ""), TPM)

    def do_delete(self, a):
        return self.ws.delete(a["id"], TPM)

    def do_ask_claude(self, a):
        return self.ws.ask_claude(a.get("kind", ""), a.get("note", ""), TPM)

    # --- locks
    def do_add_lock(self, a):
        mode = a.get("mode", "lock")
        box = a.get("box_mm")
        tokens = a.get("tokens") or ([] if box else self._tokens(a))
        result = self.ws.add_lock(tokens, a.get("reason", ""), mode, box, TPM, a.get("clear_mm"))
        if tokens:
            self._used(a)
        return result

    def do_remove_lock(self, a):
        return self.ws.remove_lock(a["id"], TPM)

    def do_accept_lock_change(self, a):
        return self.ws.accept_lock_change(a["id"], TPM)

    def do_verify_locks(self, a):
        return self.ws.verify_locks()

    def do_decide_override(self, a):
        return self.ws.decide_override(a["id"], bool(a.get("approve")), TPM)

    # --- regions
    def do_detect_regions(self, a):
        return self.ws.detect_regions(TPM)

    def do_save_region(self, a):
        return self.ws.save_region(self._tokens(a), a.get("fields", {}), TPM)

    # --- accessories
    def do_accessory_list(self, a):
        return self.ws.accessory_list(a.get("query", ""))

    def do_accessory_get(self, a):
        return self.ws.accessory_get(a["id"])

    def do_accessory_save(self, a):
        return self.ws.accessory_save(a["id"], a.get("fields", {}), TPM)

    def do_accessory_set_value(self, a):
        """The caliper form: a value typed in here is the TPM's own measurement by default."""
        return self.ws.accessory_set_value(a["id"], a.get("group", "dimensions"), a["name"], float(a["value"]),
                                           a.get("unit", "mm"), a.get("source", "measured"), a.get("source_ref", ""), TPM)

    def do_accessory_approve(self, a):
        return self.ws.accessory_approve(a["id"], a.get("group", "dimensions"), a["name"], bool(a.get("as_measured")), TPM)

    def do_accessory_insert(self, a):
        return self.ws.accessory_insert(a["id"], TPM)

    # --- profile and settings
    def do_update_settings(self, a):
        return self.ws.update_settings(a.get("changes", {}), TPM)

    def do_calibration_coupon(self, a):
        return self.ws.calibration_coupon()

    def do_record_calibration(self, a):
        return self.ws.record_calibration({k: float(v) for k, v in a.get("offsets", {}).items()}, TPM)

    def do_print_measurement(self, a):
        return self.ws.record_print_measurement(float(a["designed_mm"]), float(a["measured_mm"]), TPM)

    def do_fit_feedback(self, a):
        return self.ws.fit_feedback(a["fit_class"], a["feedback"], TPM)

    def do_add_rule(self, a):
        return self.ws.add_rule(a.get("text", ""), TPM)

    def do_decide_rule(self, a):
        return self.ws.decide_rule(a["id"], bool(a.get("keep")), TPM)

    # --- review
    def do_start_revision(self, a):
        return self.ws.start_revision(TPM)

    def do_compare(self, a):
        return self.ws.compare_revision()

    def do_run_checks(self, a):
        return self.ws.run_checks()

    def do_add_review_comment(self, a):
        tokens = a.get("tokens") or [i["token"] for i in self.ws.adapter.get_selection().get("items", []) if i.get("token")]
        comment = self.ws.add_review_comment(tokens, a.get("severity", "needs_change"), a.get("text", ""), TPM)
        if a.get("save_as_rule") and a.get("text"):
            self.ws.add_rule(a["text"], TPM)
        if tokens:
            self._used(a)
        return comment

    def do_close_review_comment(self, a):
        return self.ws.close_review_comment(a["id"], bool(a.get("reopen")), TPM)

    def do_decide_review(self, a):
        return self.ws.decide_review(bool(a.get("approve")), TPM)

    def do_log_test(self, a):
        return self.ws.log_test(a.get("description", ""), a.get("outcome", ""), TPM)
