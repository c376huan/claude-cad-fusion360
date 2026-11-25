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
    app.registerCustomEvent.assert_called_once_with(module.EVENT_ID)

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


# ---------------------------------------------------------------- picking by kind, against a stand-in for Fusion

class _Event:
    def __init__(self):
        self.handlers = []

    def add(self, handler):
        self.handlers.append(handler)
        return True

    def remove(self, handler):
        self.handlers.remove(handler)


class _Box:
    """A selection box in the pick command's dialog."""

    def __init__(self):
        self.items, self.filters, self.hasFocus = [], [], False

    def clearSelectionFilter(self):
        self.filters = []
        return True

    def addSelectionFilter(self, name):
        self.filters.append(name)
        return True

    def setSelectionLimits(self, minimum, maximum=0):
        return True

    @property
    def selectionCount(self):
        return len(self.items)

    def selection(self, index):
        return types.SimpleNamespace(entity=self.items[index])

    def addSelection(self, entity):
        self.items.append(entity)
        return True

    def clearSelection(self):
        self.items = []
        return True


class _Inputs:
    def __init__(self):
        self.boxes = {}

    def addSelectionInput(self, input_id, name, prompt):
        self.boxes[input_id] = _Box()
        return self.boxes[input_id]

    def addTextBoxCommandInput(self, *args):
        return object()


class _Command:
    def __init__(self):
        self.commandInputs = _Inputs()
        self.activate, self.inputChanged, self.destroy = _Event(), _Event(), _Event()
        self.executed = False

    def doExecute(self, terminate):
        self.executed = True
        return True


class _Selections(list):
    @property
    def count(self):
        return len(self)

    def item(self, index):
        return types.SimpleNamespace(entity=self[index])

    def add(self, entity):
        self.append(entity)
        return True


def test_picking_by_kind(addin):
    from ClaudeCAD.lib import picking

    picking.adsk.core.CommandTerminationReason = types.SimpleNamespace(CompletedTerminationReason=1, CancelledTerminationReason=2)
    entity = lambda token, kind: types.SimpleNamespace(entityToken=token, objectType="adsk::fusion::" + kind)
    model = {e.entityToken: e for e in (entity("f1", "BRepFace"), entity("e1", "BRepEdge"), entity("v1", "BRepVertex"), entity("b1", "BRepBody"))}
    definition = types.SimpleNamespace(commandCreated=_Event(), runs=0)
    definition.execute = lambda *a: setattr(definition, "runs", definition.runs + 1) or True
    ui = types.SimpleNamespace(activeCommand="SelectCommand", activeSelections=_Selections([model["f1"]]),
                               commandDefinitions=types.SimpleNamespace(itemById=lambda i: definition))
    told = []
    tool = picking.PickTool(types.SimpleNamespace(userInterface=ui), lambda t: [model[t]] if t in model else [], lambda: told.append(1))
    tool.install()

    def fusion_runs_the_command():  # what Fusion does after definition.execute()
        command = _Command()
        tool.on_created(command)
        boxes = {k.replace("claudeCad_", ""): b for k, b in command.commandInputs.boxes.items()}
        ui.activeCommand = picking.CMD_ID
        tool.on_activate(tool._session)
        return command, boxes

    assert tool.start("edge") == {"picking": "edge"} and definition.runs == 1
    command, boxes = fusion_runs_the_command()
    assert {k: b.filters for k, b in boxes.items()} == {"face": ["Faces"], "edge": ["Edges"], "corner": ["Vertices"], "body": ["SolidBodies"]}
    assert [e.entityToken for e in boxes["face"].items] == ["f1"]  # what was selected comes along, in its own box
    assert boxes["edge"].hasFocus and told

    boxes["edge"].addSelection(model["e1"])  # the user clicks an edge
    tool.on_changed(tool._session)
    assert tool.tokens() == ["f1", "e1"]
    assert tool.start("corner") == {"picking": "corner"} and boxes["corner"].hasFocus and definition.runs == 1  # same dialog

    tool.finish()  # e.g. a note is about to be saved: Done is pressed for the user
    assert command.executed and not tool.running
    ui.activeCommand = "SelectCommand"
    ui.activeSelections.clear()
    tool.restore_selection()  # the picks become Fusion's ordinary selection
    assert [e.entityToken for e in ui.activeSelections] == ["f1", "e1"]

    ui.activeSelections.clear()
    tool.start("body")
    command, boxes = fusion_runs_the_command()
    boxes["body"].addSelection(model["b1"])
    tool.on_changed(tool._session)
    tool.on_destroyed(tool._session, 2)  # Esc: the picks are dropped
    ui.activeCommand = "SelectCommand"
    tool.restore_selection()
    assert not tool.running and list(ui.activeSelections) == []

    tool.start("corner")
    command, boxes = fusion_runs_the_command()
    boxes["corner"].addSelection(model["v1"])
    tool.on_changed(tool._session)
    boxes["corner"].clearSelection()  # every pick dropped again by clicking it
    tool.on_changed(tool._session)
    assert tool.tokens() == []
    boxes["corner"].addSelection(model["v1"])
    tool.clear()  # the panel's Clear empties the dialog but keeps it open
    assert tool.running and tool.tokens() == [] and boxes["corner"].items == []
    ui.activeCommand = "SomeoneElsesCommand"
    tool.finish()
    with pytest.raises(picking.AdapterError):
        tool.start("face")  # never interrupts a Fusion command the user has open
