"""The Fusion adapter as seen from the MCP server: every call goes over the bridge."""

from __future__ import annotations

import inspect
from typing import Any

from claude_cad_core.adapter import ADAPTER_METHODS, AdapterError
from claude_cad_core.adapters.memory import MemoryAdapter

from . import bridge_client

# Calls that can take Fusion a while (document copy, STEP export, big models).
SLOW = {"start_revision": 180.0, "export_step": 120.0, "import_step": 120.0, "bodies": 60.0,
        "interference": 120.0, "keepout_intrusions": 60.0, "list_records": 60.0}


class BridgeAdapter:
    def __getattr__(self, name: str) -> Any:
        if name not in ADAPTER_METHODS:
            raise AttributeError(name)
        # The memory adapter is the reference for each method's parameter names.
        signature = inspect.signature(getattr(MemoryAdapter, name))

        def call(*args: Any, **kwargs: Any) -> Any:
            bound = signature.bind(None, *args, **kwargs)
            params = {k: v for k, v in bound.arguments.items() if k != "self"}
            try:
                return bridge_client.call(name, params, timeout=SLOW.get(name, 20.0))
            except bridge_client.BridgeUnavailable as exc:
                raise AdapterError("unavailable", str(exc)) from None
            except bridge_client.BridgeCallError as exc:
                raise AdapterError(exc.code, exc.message) from None

        return call
