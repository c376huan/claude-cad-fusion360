"""Fusion-side handlers for bridge requests and palette actions.

Fusion's API may only be called on the main thread. Bridge requests arrive on
socket threads, so ``MainThreadRunner`` hands each one to the main thread
through a Fusion custom event and waits for the answer.

Lengths are in centimetres, areas in cm^2 and volumes in cm^3, which are
Fusion's internal units.
"""

from __future__ import annotations

import threading
import uuid
from typing import Any, Callable, Dict, List

import adsk.core
import adsk.fusion

from .bridge import PROTOCOL_VERSION, BridgeError

ADDIN_VERSION = "0.1.0"
MAX_TOKENS_PER_CALL = 200
MAIN_THREAD_TIMEOUT_S = 15.0


def _short_type(entity: Any) -> str:
    try:
        return str(entity.objectType).split("::")[-1]
    except Exception:  # noqa: BLE001
        return "Unknown"


def _try(getter: Callable[[], Any]) -> Any:
    try:
        return getter()
    except Exception:  # noqa: BLE001 - many properties exist on some types only
        return None


def describe_entity(entity: Any) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "token": _try(lambda: entity.entityToken),
        "type": _short_type(entity),
    }
    name = _try(lambda: entity.name)
    if isinstance(name, str) and name:
        info["name"] = name
    body_name = _try(lambda: entity.body.name)
    if isinstance(body_name, str) and body_name:
        info["body"] = body_name
    component_name = _try(lambda: entity.parentComponent.name) or _try(
        lambda: entity.body.parentComponent.name
    )
    if isinstance(component_name, str) and component_name:
        info["component"] = component_name
    for key, getter in (
        ("area_cm2", lambda: entity.area),
        ("length_cm", lambda: entity.length),
        ("volume_cm3", lambda: entity.volume),
    ):
        value = _try(getter)
        if isinstance(value, (int, float)):
            info[key] = round(float(value), 6)
    surface_type = _try(lambda: _short_type(entity.geometry))
    if surface_type and surface_type != "Unknown":
        info["geometry"] = surface_type
    return info


class FusionHost:
    """Everything here runs on Fusion's main thread."""

    def __init__(self, app: adsk.core.Application):
        self._app = app

    @property
    def _ui(self) -> adsk.core.UserInterface:
        return self._app.userInterface

    def _design(self) -> adsk.fusion.Design:
        design = adsk.fusion.Design.cast(self._app.activeProduct)
        if not design:
            raise BridgeError("no_design", "No Fusion design is active.")
        return design

    def ping(self, _params: dict) -> Dict[str, Any]:
        document = _try(lambda: self._app.activeDocument.name)
        return {
            "addin_version": ADDIN_VERSION,
            "protocol": PROTOCOL_VERSION,
            "fusion_version": _try(lambda: self._app.version),
            "document": document,
            "has_design": bool(adsk.fusion.Design.cast(self._app.activeProduct)),
        }

    def get_selection(self, _params: dict) -> Dict[str, Any]:
        selections = self._ui.activeSelections
        items: List[Dict[str, Any]] = []
        for index in range(selections.count):
            selection = selections.item(index)
            info = describe_entity(selection.entity)
            point = _try(lambda: selection.point)
            if point is not None:
                info["pick_point_cm"] = [round(point.x, 6), round(point.y, 6), round(point.z, 6)]
            items.append(info)
        return {
            "document": _try(lambda: self._app.activeDocument.name),
            "units": "cm",
            "count": len(items),
            "items": items,
        }

    def highlight(self, params: dict) -> Dict[str, Any]:
        tokens = params.get("tokens")
        if not isinstance(tokens, list) or not all(isinstance(t, str) for t in tokens):
            raise BridgeError("bad_request", "'tokens' must be a list of strings.")
        if len(tokens) > MAX_TOKENS_PER_CALL:
            raise BridgeError("bad_request", f"At most {MAX_TOKENS_PER_CALL} tokens per call.")
        design = self._design()
        selections = self._ui.activeSelections
        selections.clear()
        highlighted = 0
        missing: List[str] = []
        for token in tokens:
            entities = _try(lambda: design.findEntityByToken(token)) or []
            added = False
            for entity in entities:
                if _try(lambda: selections.add(entity)):
                    added = True
            if added:
                highlighted += 1
            else:
                missing.append(token)
        return {"highlighted": highlighted, "missing": missing}

    def clear_highlight(self, _params: dict) -> Dict[str, Any]:
        self._ui.activeSelections.clear()
        return {"cleared": True}

    def methods(self) -> Dict[str, Callable[[dict], Any]]:
        return {
            "ping": self.ping,
            "get_selection": self.get_selection,
            "highlight": self.highlight,
            "clear_highlight": self.clear_highlight,
        }


class _JobHandler(adsk.core.CustomEventHandler):
    def __init__(self, runner: "MainThreadRunner"):
        super().__init__()
        self._runner = runner

    def notify(self, args: adsk.core.CustomEventArgs) -> None:
        self._runner.run_job(args.additionalInfo)


class MainThreadRunner:
    """Runs bridge requests on Fusion's main thread."""

    def __init__(self, app: adsk.core.Application, event_id: str, methods: Dict[str, Callable]):
        self._app = app
        self._event_id = event_id
        self._methods = methods
        self._jobs: Dict[str, dict] = {}
        self._lock = threading.Lock()
        self._event = app.registerCustomEvent(event_id)
        self._handler = _JobHandler(self)
        self._event.add(self._handler)

    def close(self) -> None:
        try:
            self._event.remove(self._handler)
        except Exception:  # noqa: BLE001
            pass
        self._app.unregisterCustomEvent(self._event_id)

    def dispatch(self, method: str, params: dict) -> Any:
        """Called from a socket thread."""
        if method not in self._methods:
            raise BridgeError("unknown_method", "Unknown method.")
        job_id = uuid.uuid4().hex
        job = {"method": method, "params": params, "done": threading.Event()}
        with self._lock:
            self._jobs[job_id] = job
        try:
            self._app.fireCustomEvent(self._event_id, job_id)
            if not job["done"].wait(MAIN_THREAD_TIMEOUT_S):
                raise BridgeError(
                    "timeout", "Fusion did not respond in time (it may be busy in a command)."
                )
        finally:
            with self._lock:
                self._jobs.pop(job_id, None)
        if "error" in job:
            raise job["error"]
        return job.get("result")

    def run_job(self, job_id: str) -> None:
        """Called on the main thread by the custom event."""
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return
        try:
            job["result"] = self._methods[job["method"]](job["params"])
        except BridgeError as exc:
            job["error"] = exc
        except Exception as exc:  # noqa: BLE001
            job["error"] = BridgeError("internal", f"{type(exc).__name__} in Fusion handler.")
        finally:
            job["done"].set()
