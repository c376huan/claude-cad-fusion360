"""The add-in's start/stop wiring, run against a stand-in for Fusion's API.

This cannot show that the Fusion API calls are right (only Fusion can), but it
does catch import errors, bad wiring and anything that would stop the add-in
loading at all.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from claude_cad_core import paths

ROOT = Path(__file__).resolve().parents[1]


class _Meta(type):
    def __getattr__(cls, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return MagicMock(name=f"{cls.__name__}.{name}")


def _stub_module(name: str) -> types.ModuleType:
    module = types.ModuleType(name)
    cache: dict = {}

    def getattr_(attr):
        if attr.startswith("__"):
            raise AttributeError(attr)
        return cache.setdefault(attr, _Meta(attr, (), {}))

    module.__getattr__ = getattr_  # type: ignore[attr-defined]
    return module


@pytest.fixture
def addin(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.STATE_DIR_ENV, str(tmp_path))
    adsk = _stub_module("adsk")
    adsk.core, adsk.fusion = _stub_module("adsk.core"), _stub_module("adsk.fusion")
    for name, module in (("adsk", adsk), ("adsk.core", adsk.core), ("adsk.fusion", adsk.fusion)):
        monkeypatch.setitem(sys.modules, name, module)
    app = MagicMock(name="app")
    app.userInterface.palettes.itemById.return_value = None
    app.userInterface.commandDefinitions.itemById.return_value = None
    adsk.core.Application.get = MagicMock(return_value=app)

    folder = ROOT / "addin" / "ClaudeCAD"
    spec = importlib.util.spec_from_file_location("ClaudeCAD", folder / "ClaudeCAD.py", submodule_search_locations=[str(folder)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "ClaudeCAD", module)
    spec.loader.exec_module(module)
    yield module, app
    for name in [n for n in sys.modules if n.startswith("ClaudeCAD")]:
        monkeypatch.delitem(sys.modules, name, raising=False)


def test_addin_starts_the_bridge_and_stops_cleanly(addin, tmp_path):
    module, app = addin
    module.run(None)
    app.userInterface.messageBox.assert_not_called()  # no start-up error was reported
    assert module._bridge.running
    assert (tmp_path / paths.BRIDGE_FILE_NAME).exists()
    app.registerCustomEvent.assert_any_call(module.EVENT_ID)

    from ClaudeCAD.lib.bridge import BridgeError
    with pytest.raises(BridgeError) as excinfo:
        module._runner.dispatch("_design", {})  # private methods are not reachable over the bridge
    assert excinfo.value.code == "unknown_method"

    module.stop(None)
    app.userInterface.messageBox.assert_not_called()
    assert module._bridge is None and not (tmp_path / paths.BRIDGE_FILE_NAME).exists()


def test_host_implements_the_adapter_contract(addin):
    from ClaudeCAD.lib import fusion_host
    from claude_cad_core.adapter import ADAPTER_METHODS
    from claude_cad_core.adapters.memory import MemoryAdapter
    import inspect

    for name in ADAPTER_METHODS:
        mine = list(inspect.signature(getattr(fusion_host.FusionHost, name)).parameters)
        reference = list(inspect.signature(getattr(MemoryAdapter, name)).parameters)
        assert mine == reference, f"{name}: parameter names must match the reference adapter"


def test_addin_only_writes_exports_inside_its_state_folder(addin, tmp_path):
    from ClaudeCAD.lib import fusion_host
    from claude_cad_core.adapter import AdapterError

    assert fusion_host._under_state_dir(str(tmp_path / "fea" / "x.step")).endswith("x.step")
    for bad in ("/etc/passwd", str(tmp_path / ".." / "elsewhere.step"), str(tmp_path) + "-other/x.step"):
        with pytest.raises(AdapterError):
            fusion_host._under_state_dir(bad)


def test_fill_colours_are_corrected_for_fusions_tone_mapping(addin):
    from ClaudeCAD.lib import fusion_host

    assert fusion_host.fill_rgb([220, 38, 38]) == [149, 3, 3]  # measured: shows as the panel's Don't touch red
    custom = fusion_host.fill_rgb([200, 100, 0])               # not measured: estimated one channel at a time
    assert custom[0] < 200 and custom[1] < 100 and custom[2] == 0
    assert fusion_host.fill_rgb([255, 255, 255]) == [255, 255, 255] and fusion_host.fill_rgb([0, 0, 0]) == [0, 0, 0]


def test_names_are_read_from_the_entity_and_flagged(addin):
    import json
    from ClaudeCAD.lib import fusion_host

    def holder(records):
        attrs = [types.SimpleNamespace(name="rec_" + r["id"], value=json.dumps(r)) for r in records]
        attrs.append(types.SimpleNamespace(name="project_id", value="not a record"))
        return types.SimpleNamespace(itemsByGroup=lambda group: attrs if group == fusion_host.GROUP else [])

    body = types.SimpleNamespace(objectType="adsk::fusion::BRepBody", attributes=holder([{"id": "2", "kind": "region", "name": "Lid"}]))
    face = types.SimpleNamespace(objectType="adsk::fusion::BRepFace", body=body, pointOnFace=MagicMock(name="point"),
                                 attributes=holder([{"id": "1", "kind": "parse", "type": "label", "text": "pocket", "_loose": []}]))
    app = MagicMock(name="app")
    app.userInterface.activeCommand = "SelectCommand"
    host = fusion_host.FusionHost(app)
    host._find = lambda token: {"f1": [face], "b1": [body]}.get(token, [])
    assert host.records_on(["f1", "gone"]) == [{"token": "f1", "records": [{"id": "1", "kind": "parse", "type": "label", "text": "pocket"}],
                                                "body_records": [{"id": "2", "kind": "region", "name": "Lid"}]}]
    assert host.records_on(["b1"])[0]["body_records"] == []  # a body is not part of another body

    shown = host.show_flags([{"token": "f1", "text": "pocket", "rgb": [1, 2, 3], "point_mm": [1, 2, 3]}, {"token": "f1", "text": "no point"},
                             {"token": "gone", "text": "nowhere"}, {"token": "f1", "text": ""}])
    assert shown == {"shown": 2} and host._flag_group is not None
    assert host._flag_group.isSelectable is False  # clicks go through to the model, never to a flag
    assert host.show_flags([]) == {"shown": 0} and host._flag_group is None
    host.set_overlay([{"tokens": ["f1"], "rgb": [1, 2, 3], "opacity": 0.8, "label": "pocket"},
                      {"zones": [], "rgb": [4, 5, 6], "opacity": 0.3, "label": "Keep out", "label_point_mm": [1, 2, 3]}])
    assert host._overlay_groups and host._overlay_groups[0].isSelectable is False  # nor to a tint
    app.userInterface.activeCommand = "FilletCommand"  # one of Fusion's own commands is open: no flags
    assert host.show_flags([{"token": "f1", "text": "pocket"}]) == {"shown": 0} and host._flag_group is None


# ---------------------------------------------------------------- whole-body picking, against a stand-in for Fusion

class _Selections(list):
    """Fusion's active selection."""

    @property
    def count(self):
        return len(self)

    def item(self, index):
        return types.SimpleNamespace(entity=self[index])

    def add(self, entity):
        self.append(entity)
        return True


def test_whole_body_picking_swaps_parts_for_their_bodies(addin):
    from ClaudeCAD.lib import fusion_host

    body, other = types.SimpleNamespace(name="Bracket"), types.SimpleNamespace(name="Lid")
    face, edge = types.SimpleNamespace(body=body), types.SimpleNamespace(body=body)
    sketch_line = types.SimpleNamespace()  # not part of a body: left as it is
    app = MagicMock(name="app")
    app.userInterface.activeSelections = _Selections([face, edge, other, sketch_line])
    host = fusion_host.FusionHost(app)

    assert not host.parts_of_bodies_picked()  # off: Fusion's own clicking is left alone
    assert host.pick_whole_bodies(True) == {"whole_body": True}
    assert list(app.userInterface.activeSelections) == [body, other, sketch_line]  # one entry per body
    assert not host.parts_of_bodies_picked() and not host.select_whole_bodies()

    app.userInterface.activeSelections.add(types.SimpleNamespace(body=other))  # the user clicks a face of the lid
    assert host.parts_of_bodies_picked() and host.select_whole_bodies()
    assert list(app.userInterface.activeSelections) == [body, other, sketch_line]
    assert host.get_selection()["whole_body"] is True
    host.pick_whole_bodies(False)
    assert host.clear_selection() == {"cleared": True}
