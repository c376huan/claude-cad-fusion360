"""The colour system (design section 6).

The user's own notes are one neutral colour. Colours belong to Claude's
interpretation, so the TPM can see at a glance how a note was read. Every
colour has an icon and a text label so it never relies on colour alone.
"""

from __future__ import annotations

from typing import Any, Dict, List

NEUTRAL = {"rgb": [0, 165, 165], "icon": "🗒", "label": "Note"}

# Parse types, in the order used when one piece of geometry has several.
KINDS: Dict[str, Dict[str, Any]] = {
    "lock": {"rgb": [220, 38, 38], "icon": "⛔", "label": "Don't touch"},
    "change": {"rgb": [234, 120, 20], "icon": "✏️", "label": "Change request"},
    "question": {"rgb": [234, 190, 8], "icon": "❓", "label": "Question"},
    "interface": {"rgb": [22, 163, 74], "icon": "🔗", "label": "Part fits here"},  # a mating part goes here
    "fit": {"rgb": [130, 130, 130], "icon": "📏", "label": "Fit / tolerance"},
    "label": {"rgb": [37, 99, 235], "icon": "🏷", "label": "Label / identity"},
    "intent": {"rgb": [147, 51, 234], "icon": "💡", "label": "Intent / rationale"},
}
PRIORITY: List[str] = list(KINDS)

# A keep-out zone is enforced like a lock, but it protects empty space rather than geometry, so it has
# its own colour and is drawn as a see-through volume instead of a tint on the faces.
KEEPOUT = {"rgb": [219, 39, 119], "icon": "🚫", "label": "Keep-out zone"}

REVIEW: Dict[str, Dict[str, Any]] = {
    "violation": {"rgb": [220, 38, 38], "icon": "⛔", "label": "Lock violation"},
    "wrong": {"rgb": [220, 38, 38], "icon": "🔴", "label": "Wrong"},
    "needs_change": {"rgb": [234, 120, 20], "icon": "🟠", "label": "Needs change"},
    "question": {"rgb": [234, 190, 8], "icon": "🟡", "label": "Question"},
    "approved": {"rgb": [22, 163, 74], "icon": "🟢", "label": "Approved"},
}

# Solid = confirmed by the TPM, lighter = suggested by Claude, faded = resolved. Strong enough to read
# on a dark part: markups can be switched off for the plain model.
OPACITY = {"confirmed": 0.8, "suggested": 0.4, "resolved": 0.12, "open": 0.8}


def palette(overrides: Dict[str, List[int]] | None = None) -> Dict[str, Any]:
    """The colour table, with the user's configured colours applied."""
    kinds = {k: dict(v) for k, v in KINDS.items()}
    kinds["keepout"] = dict(KEEPOUT)  # a colour, not a parse type: a keep-out is a lock with mode 'keepout'
    neutral = dict(NEUTRAL)
    for key, rgb in (overrides or {}).items():
        if not (isinstance(rgb, list) and len(rgb) == 3):
            continue
        if key == "note":
            neutral["rgb"] = rgb
        elif key in kinds:
            kinds[key]["rgb"] = rgb
    return {"note": neutral, "kinds": kinds, "review": REVIEW, "opacity": OPACITY}


def describe_parses(parses: List[Dict[str, Any]]) -> str:
    """One line such as: Read as: 🏷 servo pocket · 🔗 MG996R · 📏 slip fit."""
    parts = []
    for parse in sorted(parses, key=lambda p: PRIORITY.index(p["type"]) if p.get("type") in PRIORITY else 99):
        if parse.get("status") == "rejected":
            continue
        kind = KEEPOUT if parse.get("mode") == "keepout" else KINDS.get(parse.get("type", ""), {"icon": "•"})
        text = parse.get("text") or kind.get("label", "")
        extra = [str(parse[k]) for k in ("accessory", "fit_class") if parse.get(k)]
        if extra:
            text += " (" + ", ".join(extra) + ")"
        parts.append(f"{kind['icon']} {text}")
    return "Read as: " + " · ".join(parts) if parts else ""
