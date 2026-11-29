"""Claude CAD add-in for Autodesk Fusion.

- Runs the local bridge that the Claude CAD MCP server connects to.
- Adds a "Claude CAD" button that opens the panel: notes, regions, locks,
  accessories, hardware profile and review.
- Follows Fusion's selection: tells the panel what is picked, flags the names
  of named things, and in whole-body mode swaps a picked face, edge or corner
  for its whole body.

The panel acts as the TPM. No AI or network calls are made from here; the
bridge listens on 127.0.0.1 only.
"""

from __future__ import annotations

import json
import os
import sys
import traceback

import adsk.core
import adsk.fusion

_HERE = os.path.dirname(os.path.abspath(__file__))
# The shared core: bundled in ./vendor when installed, or straight from the repo.
for _candidate in (os.path.join(_HERE, "vendor"), os.path.normpath(os.path.join(_HERE, "..", "..", "core"))):
    if os.path.isdir(os.path.join(_candidate, "claude_cad_core")) and _candidate not in sys.path:
        sys.path.insert(0, _candidate)

if "pytest" not in sys.modules:
    # Fusion keeps imported modules between runs; drop ours so Stop then Run loads the current code.
    for _name, _module in list(sys.modules.items()):
        _file = getattr(_module, "__file__", None) or ""
        if _name.startswith("claude_cad_core") or _file.startswith(os.path.join(_HERE, "lib")):
            del sys.modules[_name]

from claude_cad_core.adapter import AdapterError  # noqa: E402
from claude_cad_core.panel import PanelApi  # noqa: E402
from claude_cad_core.workspace import Workspace, WorkspaceError  # noqa: E402

from .lib.bridge import BridgeServer  # noqa: E402
from .lib.fusion_host import FusionHost, MainThreadRunner  # noqa: E402

CMD_ID = "claudeCadShowPanel"
PALETTE_ID = "claudeCadPanel"
EVENT_ID = "claudeCadBridgeJob"
WHOLE_BODY_EVENT_ID = "claudeCadWholeBody"
WORKSPACE_ID = "FusionSolidEnvironment"
PANEL_ID = "SolidScriptsAddinsPanel"

_app = None
_ui = None
_bridge = None
_runner = None
_host = None
_api = None
_handlers = []  # keeps event handlers alive


def _palette():
    return _ui.palettes.itemById(PALETTE_ID) if _ui else None


def _send_to_panel(event: str, data: dict = None) -> None:
    palette = _palette()
    if palette and palette.isVisible:
        palette.sendInfoToHTML(event, json.dumps(data or {}))


def _notify(event: str, data: dict = None) -> None:
    """Events for the panel. When the selection changes, the name flags in the model follow it too."""
    if event == "selection" and _api is not None:
        try:
            _api.ws.flag_selection()
        except Exception:  # noqa: BLE001 - a flag is a nicety; it must never get in the way of selecting
            pass
    _send_to_panel(event, data)


class _PaletteIncoming(adsk.core.HTMLEventHandler):
    """Messages from the panel. Runs on the main thread."""

    def notify(self, args):
        html_args = adsk.core.HTMLEventArgs.cast(args)
        try:
            payload = json.loads(html_args.data) if html_args.data else {}
            if html_args.action == "status":
                result = {"bridge_running": bool(_bridge and _bridge.running)}
            elif html_args.action == "call":
                result = _api.call(payload.get("method"), payload.get("args") or {})
            else:
                raise WorkspaceError("unknown_action", "Unknown panel action.")
            html_args.returnData = json.dumps({"ok": True, "result": result})
        except (WorkspaceError, AdapterError) as exc:
            html_args.returnData = json.dumps({"ok": False, "error": exc.message})
        except Exception as exc:  # noqa: BLE001
            html_args.returnData = json.dumps({"ok": False, "error": f"Add-in error ({type(exc).__name__})."})


class _SelectionChanged(adsk.core.ActiveSelectionEventHandler):
    """Model -> panel: tell the panel what is selected so it can highlight matching entries,
    and flag the names of what was picked in the model."""

    def notify(self, args):
        try:
            if _host is not None and _host.parts_of_bodies_picked():
                # Whole-body mode: swap the picked faces for their bodies once Fusion has finished this
                # selection change. That change fires this event again, and the panel hears of it then.
                _app.fireCustomEvent(WHOLE_BODY_EVENT_ID)
                return
            tokens = []
            for selection in args.currentSelection:
                token = getattr(selection.entity, "entityToken", None)
                if token:
                    tokens.append(token)
            _notify("selection", {"tokens": tokens})
        except Exception:  # noqa: BLE001
            pass


class _WholeBodies(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            if _host is not None and not _host.select_whole_bodies():
                _notify("selection")  # nothing to swap after all: still tell the panel
        except Exception:  # noqa: BLE001
            pass


class _DocumentActivated(adsk.core.DocumentEventHandler):
    def notify(self, args):
        try:
            _send_to_panel("refresh")
        except Exception:  # noqa: BLE001
            pass


class _ShowPanelCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            _show_palette()
        except Exception:  # noqa: BLE001
            _ui.messageBox("Claude CAD could not open its panel:\n" + traceback.format_exc())


def _show_palette() -> None:
    palette = _palette()
    if palette is None:
        url = os.path.join(_HERE, "palette", "panel.html").replace("\\", "/")
        palette = _ui.palettes.add(PALETTE_ID, "Claude CAD", url, True, True, True, 360, 640, True)
        palette.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateRight
        incoming = _PaletteIncoming()
        palette.incomingFromHTML.add(incoming)
        _handlers.append(incoming)
    palette.isVisible = True


def run(context):
    global _app, _ui, _bridge, _runner, _host, _api
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface

        _host = FusionHost(_app, notify=_notify)
        _api = PanelApi(Workspace(_host))
        _runner = MainThreadRunner(_app, EVENT_ID, _host)
        _bridge = BridgeServer(_runner.dispatch)
        _bridge.start()

        events = [(_ui.activeSelectionChanged, _SelectionChanged()), (_app.documentActivated, _DocumentActivated())]
        try:
            events.append((_app.registerCustomEvent(WHOLE_BODY_EVENT_ID), _WholeBodies()))
        except Exception:  # noqa: BLE001 - only whole-body picking needs it
            pass
        for event, handler in events:
            try:
                event.add(handler)
                _handlers.append((event, handler))
            except Exception:  # noqa: BLE001 - the panel still works without live selection sync
                pass

        definition = _ui.commandDefinitions.itemById(CMD_ID)
        if definition is None:
            definition = _ui.commandDefinitions.addButtonDefinition(CMD_ID, "Claude CAD", "Open the Claude CAD panel.", "")
        created = _ShowPanelCreated()
        definition.commandCreated.add(created)
        _handlers.append(created)

        panel = _ui.workspaces.itemById(WORKSPACE_ID).toolbarPanels.itemById(PANEL_ID)
        if panel and panel.controls.itemById(CMD_ID) is None:
            panel.controls.addCommand(definition)
    except Exception:  # noqa: BLE001
        if _ui:
            _ui.messageBox("Claude CAD failed to start:\n" + traceback.format_exc())


def stop(context):
    global _bridge, _runner, _host, _api
    try:
        if _bridge:
            _bridge.stop()
            _bridge = None
        if _runner:
            _runner.close()
            _runner = None
        for item in _handlers:
            if isinstance(item, tuple):
                try:
                    item[0].remove(item[1])
                except Exception:  # noqa: BLE001
                    pass
        if _app:
            try:
                _app.unregisterCustomEvent(WHOLE_BODY_EVENT_ID)
            except Exception:  # noqa: BLE001
                pass
        if _host:
            for cleanup in (lambda: _host.set_overlay([]), lambda: _host.show_flags([])):
                try:
                    cleanup()
                except Exception:  # noqa: BLE001
                    pass
        _host = None
        _api = None
        if _ui:
            palette = _palette()
            if palette:
                palette.deleteMe()
            panel = _ui.workspaces.itemById(WORKSPACE_ID).toolbarPanels.itemById(PANEL_ID)
            control = panel.controls.itemById(CMD_ID) if panel else None
            if control:
                control.deleteMe()
            definition = _ui.commandDefinitions.itemById(CMD_ID)
            if definition:
                definition.deleteMe()
        _handlers.clear()
    except Exception:  # noqa: BLE001
        if _ui:
            _ui.messageBox("Claude CAD failed to stop cleanly:\n" + traceback.format_exc())
