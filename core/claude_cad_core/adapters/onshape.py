"""Onshape adapter: not implemented yet.

Onshape's API is metered per year, and calls made through any MCP server count
against that allowance, so this adapter is deferred (design section 2).

Rules it must follow when it is written (CLAUDE.md rule 3):
- API keys live in the OS keychain only, never in the repo, an env file that is
  committed, a log, or the model's context.
- Every result is cached locally, and nothing is fetched twice.
- Edits happen in a new workspace or version, never the user's original.
- Document, workspace and element ids are personal data and stay local.
"""

from __future__ import annotations

from ..adapter import AdapterError


class OnshapeAdapter:
    def __init__(self, *args, **kwargs):
        raise AdapterError("not_implemented", "The Onshape adapter is not implemented yet. Use Fusion or build123d.")
