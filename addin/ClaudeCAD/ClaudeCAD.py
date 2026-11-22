"""Claude CAD add-in for Autodesk Fusion (Milestone 1: foundation).

- Starts the local bridge that the Claude CAD MCP server connects to.
- Adds a "Claude CAD" button that opens a basic panel: pin the current
  selection, then hover a pinned item to highlight it in the model.

No AI or network calls are made from here. The bridge listens on 127.0.0.1
only.
"""

from __future__ import annotations

import json
import os
import traceback

import adsk.core
import adsk.fusion

from .lib.bridge import BridgeError, BridgeServer
from .lib.fusion_host import FusionHost, MainThreadRunner

CMD_ID = "claudeCadShowPanel"
PALETTE_ID = "claudeCadPanel"
EVENT_ID = "claudeCadBridgeJob"
WORKSPACE_ID = "FusionSolidEnvironment"
PANEL_ID = "SolidScriptsAddinsPanel"

_app = None
_ui = None
_bridge = None
_runner = None
_host = None
_handlers = []  # keeps event handlers alive


def _palette_url() -> str:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "palette", "panel.html")
    return path.replace("\\", "/")


class _PaletteIncoming(adsk.core.HTMLEventHandler):
    """Messages from the panel. Runs on the main thread."""

    def notify(self, args):
        html_args = adsk.core.HTMLEventArgs.cast(args)
        try:
            params = json.loads(html_args.data) if html_args.data else {}
            if not isinstance(params, dict):
                params = {}
            action = html_args.action
            if action == "status":
                result = {"bridge_running": bool(_bridge and _bridge.running)}
            elif action in ("get_selection", "highlight", "clear_highlight"):
                result = _host.methods()[action](params)
            else:
                raise BridgeError("unknown_action", "Unknown panel action.")
            html_args.returnData = json.dumps({"ok": True, "result": result})
        except BridgeError as exc:
            html_args.returnData = json.dumps({"ok": False, "error": exc.message})
        except Exception:  # noqa: BLE001
            html_args.returnData = json.dumps({"ok": False, "error": "Add-in error."})


class _ShowPanelCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            _show_palette()
        except Exception:  # noqa: BLE001
            _ui.messageBox("Claude CAD could not open its panel:\n" + traceback.format_exc())


def _show_palette() -> None:
    palette = _ui.palettes.itemById(PALETTE_ID)
    if palette is None:
        palette = _ui.palettes.add(
            PALETTE_ID, "Claude CAD", _palette_url(), True, True, True, 320, 480, True
        )
        palette.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateRight
        incoming = _PaletteIncoming()
        palette.incomingFromHTML.add(incoming)
        _handlers.append(incoming)
    palette.isVisible = True


def run(context):
    global _app, _ui, _bridge, _runner, _host
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface

        _host = FusionHost(_app)
        _runner = MainThreadRunner(_app, EVENT_ID, _host.methods())
        _bridge = BridgeServer(_runner.dispatch)
        _bridge.start()

        definition = _ui.commandDefinitions.itemById(CMD_ID)
        if definition is None:
            definition = _ui.commandDefinitions.addButtonDefinition(
                CMD_ID, "Claude CAD", "Open the Claude CAD panel.", ""
            )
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
    global _bridge, _runner, _host
    try:
        if _bridge:
            _bridge.stop()
            _bridge = None
        if _runner:
            _runner.close()
            _runner = None
        _host = None
        if _ui:
            palette = _ui.palettes.itemById(PALETTE_ID)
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
