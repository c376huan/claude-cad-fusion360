"""Lock and keepout rules (design section 7).

Before an edit: a plan that names locked geometry is refused.
After an edit: every locked entity is compared with its fingerprint from
before the edit. Any difference is a violation, whatever caused it, which is
how indirect changes through references and dependencies are caught.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .geometry import bbox_overlap_volume, bbox_union, fingerprint_diff


def active_locks(records: List[Dict[str, Any]], mode: Optional[str] = None) -> List[Dict[str, Any]]:
    """Locks that are enforced. Suggested locks count until the TPM rejects them."""
    return [
        r
        for r in records
        if r.get("kind") == "lock"
        and r.get("status") != "rejected"
        and (mode is None or r.get("mode", "lock") == mode)
    ]


def check_plan(touching: List[str], records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Locked geometry that a planned edit says it will touch."""
    touching_set = set(touching)
    conflicts = []
    for lock in active_locks(records, "lock"):
        hit = sorted(touching_set & set(lock.get("tokens", [])))
        if hit:
            conflicts.append({"lock_id": lock["id"], "reason": lock.get("reason", ""), "tokens": hit})
    return conflicts


def compare_snapshots(
    before: Dict[str, Optional[Dict[str, Any]]],
    after: Dict[str, Optional[Dict[str, Any]]],
    lock_of: Dict[str, str],
    skip_locks: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Violations: locked entities that are gone or no longer the same shape."""
    skipped = set(skip_locks or [])
    violations = []
    for token, old in before.items():
        lock_id = lock_of.get(token, "")
        if lock_id in skipped or old is None:
            continue
        new = after.get(token)
        if new is None:
            violations.append({"token": token, "lock_id": lock_id, "change": "removed", "fields": []})
            continue
        fields = fingerprint_diff(old, new)
        if fields:
            violations.append({"token": token, "lock_id": lock_id, "change": "changed", "fields": fields})
    return violations


def keepout_specs(records: List[Dict[str, Any]], snapshot: Dict[str, Optional[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """What the adapter needs to test each keepout volume."""
    specs = []
    for lock in active_locks(records, "keepout"):
        tokens = lock.get("tokens", [])
        box = lock.get("box_mm") or bbox_union([(snapshot.get(t) or {}).get("bbox_mm") for t in tokens])
        if not box:
            continue
        specs.append(
            {
                "id": lock["id"],
                "box_mm": box,
                "tokens": [] if lock.get("box_mm") else tokens,
                "exempt": sorted(set(tokens) | set(lock.get("exempt_tokens", []))),
            }
        )
    return specs


def keepout_intrusions_by_box(specs: List[Dict[str, Any]], bodies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Bounding-box keepout test for adapters that cannot do a solid intersection."""
    found = []
    for spec in specs:
        exempt = set(spec.get("exempt", []))
        for body in bodies:
            if body["token"] in exempt or not body.get("bbox_mm"):
                continue
            volume = bbox_overlap_volume(spec["box_mm"], body["bbox_mm"])
            if volume > 1e-6:
                found.append(
                    {
                        "id": spec["id"],
                        "body_token": body["token"],
                        "body_name": body.get("name"),
                        "volume_mm3": round(volume, 3),
                        "method": "bounding box",
                    }
                )
    return found
