"""Picking geometry of one kind for a note: faces, edges, corners or whole bodies.

The panel's pick buttons run a small Fusion command with one selection box per
kind. Each box accepts only its kind, so hovering highlights only what can be
picked, as in Fusion's own Fillet or Press Pull. Picks of different kinds can
be combined. When picking ends with Done, the picks become Fusion's ordinary
selection, which is what the panel attaches a note to.

Fusion holds an undo transaction open while any command runs, and cancelling
the command rolls back whatever was written meanwhile. So the add-in always
closes the pick command (as if Done was pressed) before it writes anything to
the design.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

import adsk.core

from claude_cad_core.adapter import AdapterError

CMD_ID = "claudeCadPick"
IDLE_COMMAND = "SelectCommand"  # Fusion's active command when no command is running
RESELECT_WINDOW_S = 10.0
# level: (selection box label, selection filters to try in order, prompt)
LEVELS: Dict[str, Any] = {
    "face": ("Faces", ("Faces",), "Click faces to pick them"),
    "edge": ("Edges", ("Edges",), "Click edges to pick them"),
    "corner": ("Corners", ("Vertices",), "Click corners (vertices) to pick them"),
    "body": ("Whole bodies", ("SolidBodies", "Bodies"), "Click a body to pick all of it"),
}
LEVEL_OF_TYPE = {"BRepFace": "face", "BRepEdge": "edge", "BRepVertex": "corner", "BRepBody": "body"}
HELP = "Click to pick, click again to drop. Then write your note in the Claude CAD panel and add it."


def _try(getter: Callable[[], Any], default: Any = None) -> Any:
    try:
        return getter()
    except Exception:  # noqa: BLE001 - Fusion objects go stale when a command ends
        return default


def _type(entity: Any) -> str:
    return str(_try(lambda: entity.objectType, "")).split("::")[-1]


class PickTool:
    def __init__(self, app: Any, find: Callable[[str], List[Any]], notify: Callable[[], None]):
        self._app = app
        self._find = find  # token -> entities
        self._notify = notify  # tells the panel that what is picked changed
        self._definition: Any = None
        self._created: Any = None
        self._handlers: List[Any] = []  # keeps the running command's event handlers alive
        self._command: Any = None
        self._boxes: Dict[str, Any] = {}
        self._session = 0
        self.level: Optional[str] = None  # the kind being picked while the command runs
        self._carry: List[str] = []  # loaded into the pick command when it starts
        self._live: List[str] = []  # what the running pick command holds
        self._reselect: Optional[List[str]] = None  # handed to Fusion's selection once nothing is running
        self._reselect_at = 0.0

    @property
    def _ui(self) -> Any:
        return self._app.userInterface

    @property
    def running(self) -> bool:
        return self._command is not None

    # ------------------------------------------------------------ set-up

    def install(self) -> None:
        definition = self._ui.commandDefinitions.itemById(CMD_ID)
        if definition is None:
            definition = self._ui.commandDefinitions.addButtonDefinition(
                CMD_ID, "Pick for Claude CAD", "Pick faces, edges, corners or whole bodies for a Claude CAD note.", "")
        self._created = _Created(self)
        definition.commandCreated.add(self._created)
        self._definition = definition

    def uninstall(self) -> None:
        self.finish()
        if self._definition is not None:
            _try(lambda: self._definition.commandCreated.remove(self._created))
            _try(lambda: self._definition.deleteMe())
        self._definition = None

    # ------------------------------------------------------------ used by the host

    def start(self, level: str) -> Dict[str, Any]:
        if level not in LEVELS:
            raise AdapterError("bad_request", "Pick faces, edges, corners or whole bodies.")
        if self.running:
            box = self._boxes.get(level)
            if box is not None and _try(lambda: setattr(box, "hasFocus", True) or True, False):
                self.level = level
                return {"picking": level}
            self.finish()  # could not switch boxes in place: start again, keeping what is picked
        if self._definition is None:
            raise AdapterError("unavailable", "Picking is not set up. Stop and run the Claude CAD add-in again.")
        if _try(lambda: self._ui.activeCommand) not in (IDLE_COMMAND, CMD_ID, None):
            raise AdapterError("busy", "Finish or cancel the Fusion command that is open, then pick again.")
        self._carry = self._pending() or self._selected_now()
        self._reselect = None
        self.level = level
        if not _try(lambda: self._definition.execute(), False):
            self.level = None
            raise AdapterError("busy", "Fusion could not start picking. Close any open command and try again.")
        return {"picking": level}

    def finish(self) -> None:
        """End the pick command as if Done was pressed, keeping the picks (see the module notes)."""
        command = self._command
        if command is None:
            return
        self._live = self._read()
        self._hand_over(list(self._live))
        self._session += 1  # the command's own destroy event is now stale
        self._drop_command()
        if not _try(lambda: command.doExecute(True), False):
            _try(lambda: self._ui.terminateActiveCommand())

    def clear(self) -> None:
        """Drop every pick. A running pick command stays open, empty."""
        for box in self._boxes.values():
            _try(lambda box=box: box.clearSelection())
        self._reselect, self._carry, self._live = None, [], []

    def tokens(self) -> List[str]:
        """What the running pick command holds."""
        if self.running:
            self._live = self._read()
        return list(self._live)

    def restore_selection(self) -> None:
        """Once nothing is running, make the finished picks Fusion's ordinary selection."""
        tokens = self._pending()
        if not tokens or _try(lambda: self._ui.activeCommand) != IDLE_COMMAND:
            return
        self._reselect = None
        selections = self._ui.activeSelections
        _try(lambda: selections.clear())
        for token in tokens:
            for entity in self._find(token)[:1]:
                _try(lambda entity=entity: selections.add(entity))

    # ------------------------------------------------------------ the command's events

    def on_created(self, command: Any) -> None:
        self._session += 1
        session = self._session
        self._command, self._boxes, self._live = command, {}, []
        for name, value in (("okButtonText", "Done"), ("isRepeatable", False), ("isExecutedWhenPreEmpted", True)):
            _try(lambda name=name, value=value: setattr(command, name, value))
        inputs = command.commandInputs
        for level, (label, filters, prompt) in LEVELS.items():
            box = inputs.addSelectionInput("claudeCad_" + level, label, prompt)
            box.clearSelectionFilter()
            for name in filters:
                if _try(lambda box=box, name=name: box.addSelectionFilter(name), False):
                    break
            box.setSelectionLimits(0, 0)
            self._boxes[level] = box
        _try(lambda: inputs.addTextBoxCommandInput("claudeCad_help", "", HELP, 2, True))
        # Keep recent sessions' handlers too: a finished command can still fire its last events.
        self._handlers = self._handlers[-9:]
        for event, handler in ((command.activate, _Activate(self, session)), (command.inputChanged, _Changed(self, session)),
                               (command.destroy, _Destroyed(self, session))):
            event.add(handler)
            self._handlers.append(handler)

    def on_activate(self, session: int) -> None:
        if session != self._session:
            return
        present = set(self._read())
        for token in self._carry:
            if token in present:
                continue  # Fusion already loaded it from the selection
            for entity in self._find(token)[:1]:
                box = self._boxes.get(LEVEL_OF_TYPE.get(_type(entity), ""))
                if box is not None:
                    _try(lambda box=box, entity=entity: box.addSelection(entity))
        self._carry = []
        focus = self._boxes.get(self.level or "")
        if focus is not None:
            _try(lambda: setattr(focus, "hasFocus", True))
        self._live = self._read()
        self._notify()

    def on_changed(self, session: int) -> None:
        if session == self._session:
            self._live = self._read()
            self._notify()

    def on_destroyed(self, session: int, reason: Any) -> None:
        if session != self._session:
            return  # ended by finish(), which already kept the picks
        done = reason == adsk.core.CommandTerminationReason.CompletedTerminationReason
        self._hand_over(list(self._live) if done else None)  # Esc, or another command took over: drop them
        self._drop_command()
        self._notify()

    # ------------------------------------------------------------ helpers

    def _read(self) -> List[str]:
        tokens: List[str] = []
        for box in self._boxes.values():
            for index in range(_try(lambda box=box: box.selectionCount, 0) or 0):
                token = _try(lambda box=box, index=index: box.selection(index).entity.entityToken)
                if token and token not in tokens:
                    tokens.append(token)
        return tokens

    def _selected_now(self) -> List[str]:
        selections = self._ui.activeSelections
        tokens = []
        for index in range(_try(lambda: selections.count, 0) or 0):
            token = _try(lambda index=index: selections.item(index).entity.entityToken)
            if token:
                tokens.append(token)
        return tokens

    def _pending(self) -> Optional[List[str]]:
        if self._reselect is not None and time.monotonic() - self._reselect_at > RESELECT_WINDOW_S:
            self._reselect = None  # too old: the user has moved on
        return self._reselect

    def _hand_over(self, tokens: Optional[List[str]]) -> None:
        self._reselect, self._reselect_at = tokens, time.monotonic()

    def _drop_command(self) -> None:
        self._command, self._boxes, self.level = None, {}, None


class _Created(adsk.core.CommandCreatedEventHandler):
    def __init__(self, tool: PickTool):
        super().__init__()
        self._tool = tool

    def notify(self, args):
        try:
            self._tool.on_created(adsk.core.CommandCreatedEventArgs.cast(args).command)
        except Exception:  # noqa: BLE001 - never let an add-in error escape into Fusion
            pass


class _Activate(adsk.core.CommandEventHandler):
    def __init__(self, tool: PickTool, session: int):
        super().__init__()
        self._tool, self._session = tool, session

    def notify(self, args):
        try:
            self._tool.on_activate(self._session)
        except Exception:  # noqa: BLE001
            pass


class _Changed(adsk.core.InputChangedEventHandler):
    def __init__(self, tool: PickTool, session: int):
        super().__init__()
        self._tool, self._session = tool, session

    def notify(self, args):
        try:
            self._tool.on_changed(self._session)
        except Exception:  # noqa: BLE001
            pass


class _Destroyed(adsk.core.CommandEventHandler):
    def __init__(self, tool: PickTool, session: int):
        super().__init__()
        self._tool, self._session = tool, session

    def notify(self, args):
        try:
            reason = adsk.core.CommandEventArgs.cast(args).terminationReason
            self._tool.on_destroyed(self._session, reason)
        except Exception:  # noqa: BLE001
            pass
