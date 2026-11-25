"""The add-in's bridge, the server's client, and the MCP tools end to end.

A memory adapter stands in for Fusion behind the real socket bridge, so every
tool call here crosses the same wire it does in use.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from claude_cad_core import PROTOCOL_VERSION, paths
from claude_cad_core.adapter import ADAPTER_METHODS, AdapterError
from claude_cad_core.adapters.memory import MemoryAdapter, box_body
from claude_cad_core.panel import PanelApi
from claude_cad_core.workspace import Workspace, WorkspaceError
from claude_cad_server import bridge_client, server

ROOT = Path(__file__).resolve().parents[1]


def _load_addin_bridge():
    spec = importlib.util.spec_from_file_location("addin_bridge", ROOT / "addin" / "ClaudeCAD" / "lib" / "bridge.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


addin_bridge = _load_addin_bridge()


def dispatcher(adapter):
    """What the add-in's MainThreadRunner does, minus Fusion's main thread."""
    def dispatch(method, params):
        if method == "boom":
            raise ValueError("secret detail that must not leak")
        if method not in ADAPTER_METHODS:
            raise addin_bridge.BridgeError("unknown_method", "Unknown method.")
        try:
            return getattr(adapter, method)(**params)
        except AdapterError as exc:
            raise addin_bridge.BridgeError(exc.code, exc.message) from None
        except TypeError:
            raise addin_bridge.BridgeError("bad_request", "Wrong parameters for that method.") from None
    return dispatch


@pytest.fixture
def fusion(tmp_path, monkeypatch):
    """A fake Fusion: memory adapter behind the real bridge, in a private state folder."""
    monkeypatch.setenv(paths.STATE_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(server, "_workspace", None)
    adapter = MemoryAdapter([box_body("b1", "Bracket", [0, 0, 0, 40, 20, 10])], document="fixture-doc")
    bridge = addin_bridge.BridgeServer(dispatcher(adapter))
    bridge.start()
    adapter.bridge = bridge
    yield adapter
    bridge.stop()


def _raw(port, payload: bytes) -> dict:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(payload)
        return json.loads(sock.makefile("rb").readline())


# ---------------------------------------------------------------- bridge security

def test_binds_loopback_only_with_owner_only_token_file(fusion):
    assert fusion.bridge._sock.getsockname()[0] == "127.0.0.1"
    if os.name != "nt":
        assert fusion.bridge.bridge_file.stat().st_mode & 0o777 == 0o600


def test_wrong_or_missing_token_and_bad_json_are_rejected(fusion):
    port = fusion.bridge.port
    request = {"id": 1, "token": "wrong", "method": "status", "params": {}}
    assert _raw(port, (json.dumps(request) + "\n").encode())["error"]["code"] == "unauthorized"
    assert _raw(port, b'{"id": 1, "method": "status"}\n')["error"]["code"] == "unauthorized"
    assert _raw(port, b"not json\n")["error"]["code"] == "bad_request"


def test_token_never_appears_in_responses(fusion):
    token = json.loads(fusion.bridge.bridge_file.read_text())["token"]
    request = {"id": 1, "token": token, "method": "status", "params": {}}
    with socket.create_connection(("127.0.0.1", fusion.bridge.port), timeout=5) as sock:
        sock.sendall((json.dumps(request) + "\n").encode())
        line = sock.makefile("rb").readline()
    assert json.loads(line)["ok"] and token.encode() not in line


def test_errors_cross_the_bridge_without_details(fusion):
    with pytest.raises(bridge_client.BridgeCallError) as excinfo:
        bridge_client.call("boom")
    assert excinfo.value.code == "internal" and "secret detail" not in str(excinfo.value)
    with pytest.raises(bridge_client.BridgeCallError) as excinfo:
        bridge_client.call("_records")  # only adapter methods are reachable
    assert excinfo.value.code == "unknown_method"
    with pytest.raises(bridge_client.BridgeCallError) as excinfo:
        bridge_client.call("snapshot", {"nope": 1})
    assert excinfo.value.code == "bad_request"


def test_stopped_addin_and_protocol_mismatch(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.STATE_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(server, "_workspace", None)
    bridge = addin_bridge.BridgeServer(dispatcher(MemoryAdapter()))
    bridge.start()
    bridge.stop()
    assert not bridge.bridge_file.exists()
    with pytest.raises(ToolError, match="not running"):
        server.get_selection()
    (tmp_path / paths.BRIDGE_FILE_NAME).write_text(json.dumps({"protocol": 999, "port": 1, "token": "fake"}))
    with pytest.raises(bridge_client.BridgeUnavailable, match="protocol"):
        bridge_client.call("status")


def test_addin_and_core_agree_on_state_dir_and_protocol(monkeypatch):
    assert addin_bridge.PROTOCOL_VERSION == PROTOCOL_VERSION
    assert addin_bridge.BRIDGE_FILE_NAME == paths.BRIDGE_FILE_NAME
    monkeypatch.delenv(paths.STATE_DIR_ENV, raising=False)
    assert addin_bridge.state_dir() == paths.state_dir()


def test_memory_adapter_implements_the_whole_contract():
    assert all(callable(getattr(MemoryAdapter, name, None)) for name in ADAPTER_METHODS)


# ---------------------------------------------------------------- MCP tools, end to end

def test_tools_label_cad_content_untrusted(fusion):
    fusion.selection = ["b1/f2+"]
    result = server.get_selection()
    assert result["trust"] == "untrusted" and result["data"]["items"][0]["token"] == "b1/f2+"
    assert server.fusion_status()["data"]["document"] == "fixture-doc"
    assert server.highlight_entities(["b1/f2+", "gone"]) == {"highlighted": 1, "missing": ["gone"]}
    with pytest.raises(ToolError):
        server.highlight_entities(["t"] * (server.MAX_TOKENS_PER_CALL + 1))


def test_the_whole_workflow_through_the_tools(fusion):
    tpm = PanelApi(Workspace(fusion))  # the panel, acting as the TPM, inside "Fusion"

    # Brief
    fusion.selection = ["b1/f0+"]
    note = tpm.call("add_note", {"text": "make this end 5 mm longer, slip fit for the servo. top face is done, leave it"})
    tpm.call("add_lock", {"tokens": ["b1/f2+"], "reason": "top face is done"})
    bundle = server.get_context_bundle()["data"]
    assert bundle["annotations"][0]["text"].startswith("make this end") and len(bundle["locks"]) == 1

    # Interpret
    read = server.save_interpretation(note["id"], [{"type": "change", "text": "lengthen +5 mm"},
                                                   {"type": "fit", "text": "servo", "fit_class": "slip"}])["data"]
    assert "✏️ lengthen +5 mm" in read["read_as"]
    change = read["parses"][0]
    assert change["status"] == "confirmed"  # their own note: no approval step

    # Build: refused on the original, refused on locked geometry, allowed otherwise
    with pytest.raises(ToolError, match="propose_change"):
        server.begin_edit("lengthen", ["b1/f0+"])           # Claude must ask first
    proposal = server.propose_change("Lengthen the end by 5 mm", ["40 -> 45 mm, slip fit pocket"])["data"]
    with pytest.raises(ToolError, match="still waiting"):
        server.begin_edit("lengthen", ["b1/f0+"])
    tpm.call("decide_proposal", {"id": proposal["id"], "approve": True})
    with pytest.raises(ToolError, match="start_revision"):
        server.begin_edit("lengthen", ["b1/f0+"])
    server.start_revision()
    with pytest.raises(ToolError, match="locked geometry"):
        server.begin_edit("trim the top", ["b1/f2+"])
    server.begin_edit("lengthen", ["b1/f0+"])
    assert tpm.call("activity", {})["working"] is True
    target = server.fit_dimension(40.7, "slip", "hole", "pocket length", change["id"])
    assert target["target_mm"] == 40.85
    fusion.model[0] = box_body("b1", "Bracket", [0, 0, 0, 45, 20, 10])  # "modelling": also stretches the locked top
    done = server.finish_edit([{"what": "length", "value": 45, "unit": "mm", "reason": "note", "request_id": change["id"]}])["data"]
    assert done["ok"] is False and done["violations"][0]["token"] == "b1/f2+"

    # The TPM sees the violation and cannot approve; they accept the change instead
    with pytest.raises(WorkspaceError):
        tpm.call("decide_review", {"approve": True})
    violated = tpm.call("state", {})["last_verify"]["violations"][0]["lock_id"]
    tpm.call("accept_lock_change", {"id": violated})

    # Review
    server.resolve_item(change["id"], "now 45 mm")
    review = server.submit_for_review("Lengthened", [{"requirement": "+5 mm", "status": "met", "notes": "40→45"}])["data"]
    assert review["compare"]["bodies_changed"][0]["volume_change_mm3"] == 1000
    comment = tpm.call("add_review_comment", {"tokens": ["b1/f0+"], "severity": "needs_change", "text": "chamfer it", "save_as_rule": True})
    assert server.respond_to_review(comment["id"], "added 0.5 mm chamfer")["data"]["status"] == "addressed"
    assert tpm.call("state", {})["rules"][0]["text"] == "chamfer it"
    assert tpm.call("decide_review", {"approve": True})["state"] == "approved"
    log = server.get_decision_log()["data"]["decisions"]
    assert [d["what"] for d in log] == ["pocket length", "length"] and log[1]["request_id"] == change["id"]


def test_accessory_tools_enforce_trust(fusion):
    assert any(a["id"] == "mg996r-servo" for a in server.list_accessories("servo")["data"]["accessories"])
    with pytest.raises(ToolError, match="Only the TPM"):
        server.set_accessory_value("mg996r-servo", "dimensions", "length", 40.2, "mm", "measured")
    server.set_accessory_value("mg996r-servo", "dimensions", "length", 40.4, "mm", "chat", "said in chat")
    use = server.get_accessory("mg996r-servo")["data"]["dimensions"]["length"]["use"]
    assert use["value"] == 40.7 and use["source"] == "datasheet"  # chat does not outrank the datasheet
    tpm = PanelApi(Workspace(fusion))
    tpm.call("accessory_set_value", {"id": "mg996r-servo", "name": "length", "value": "40.2"})
    use = server.get_accessory("mg996r-servo")["data"]["dimensions"]["length"]["use"]
    assert (use["value"], use["source"]) == (40.2, "measured")


def test_hand_calc_and_inbox_tools(fusion):
    out = server.hand_calc("beam", {"force_n": 10, "length_mm": 100, "width_mm": 10, "height_mm": 10})
    assert out["passes"] and out["required_safety_factor"] == 2.0
    with pytest.raises(ToolError, match="Unknown calculation"):
        server.hand_calc("nope", {})
    PanelApi(Workspace(fusion)).call("ask_claude", {"kind": "check"})
    assert "Check my annotations" in server.get_inbox()["data"]["requests"][0]["prompt"]
    assert server.get_inbox()["data"]["requests"] == []


def test_panel_api_uses_the_selection_and_refuses_unknown_actions(fusion):
    tpm = PanelApi(Workspace(fusion))
    with pytest.raises(WorkspaceError, match="Click part of your model"):
        tpm.call("add_note", {"text": "x"})
    with pytest.raises(WorkspaceError, match="Click 2 things"):
        tpm.call("measure", {})
    assert tpm.call("add_note", {"text": "about the whole design", "whole": True})["tokens"] == []
    fusion.selection = ["b1/f0-", "b1/f0+"]
    assert tpm.call("measure", {})["distance_mm"] == 40
    assert tpm.call("save_region", {"fields": {"name": "Ends"}})["status"] == "confirmed"
    with pytest.raises(WorkspaceError):
        tpm.call("__init__", {})
    with pytest.raises(WorkspaceError):
        tpm.call("ws", {})
