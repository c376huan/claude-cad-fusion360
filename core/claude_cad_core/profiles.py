"""Hardware / fabrication profiles and fit classes (design section 13).

Every dimensioned interface gets a fit class, and the offset comes from the
profile, never from a guess. Offsets are placeholders until a calibration
print replaces them.

An offset is the amount added to a hole or pocket (and removed from a shaft or
peg) relative to the nominal size of the part it mates with.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .geometry import bbox_size, dot, overhangs, thin_walls
from .paths import state_dir
from .store import now, read_json, safe_name, write_json

FEEDBACK_STEP_MM = 0.05
COUPON_DELTAS_MM = [-0.10, -0.05, 0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40]


class ProfileError(Exception):
    pass


def community_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "library" / "profiles"


class ProfileLibrary:
    def __init__(self, local_dir: Optional[Path] = None, community: Optional[Path] = None):
        self.local_dir = Path(local_dir) if local_dir else state_dir() / "profiles"
        self.community = Path(community) if community else community_dir()

    def list(self) -> List[Dict[str, Any]]:
        ids = set()
        for folder in (self.community, self.local_dir):
            if folder.is_dir():
                ids.update(p.stem for p in folder.glob("*.json"))
        return [{"id": i, "name": self.get(i).get("name", i)} for i in sorted(ids)]

    def get(self, profile_id: str) -> Dict[str, Any]:
        name = f"{safe_name(profile_id)}.json"
        profile = read_json(self.local_dir / name) or read_json(self.community / name)
        if profile is None:
            raise ProfileError(f"No hardware profile with id '{profile_id}'.")
        profile["id"] = safe_name(profile_id)
        return profile

    def save(self, profile: Dict[str, Any]) -> Dict[str, Any]:
        """Always saved locally, so calibration never changes the shared library."""
        write_json(self.local_dir / f"{safe_name(profile['id'])}.json", profile)
        return profile


def apply_fit(profile: Dict[str, Any], nominal_mm: float, fit_class: str, feature: str = "hole") -> Dict[str, Any]:
    fits = profile.get("fits", {})
    if fit_class not in fits:
        raise ProfileError(f"Profile '{profile.get('id')}' has no fit class '{fit_class}'. Known: {sorted(fits)}.")
    if feature not in ("hole", "shaft"):
        raise ProfileError("feature must be 'hole' (hole, pocket, slot) or 'shaft' (peg, boss, tab).")
    fit = fits[fit_class]
    offset = fit.get("offset_mm")
    if offset is None:
        raise ProfileError(
            f"Fit class '{fit_class}' has no numeric offset in this profile ({fit.get('note', 'no note')}). "
            "Ask the TPM for the value."
        )
    target = nominal_mm + offset if feature == "hole" else nominal_mm - offset
    return {
        "target_mm": round(target, 4),
        "nominal_mm": nominal_mm,
        "offset_mm": offset,
        "fit_class": fit_class,
        "feature": feature,
        "profile": profile.get("id"),
        "calibrated": bool(fit.get("calibrated")),
        "warning": None if fit.get("calibrated") else "Placeholder offset: not yet calibrated on this printer.",
    }


def calibration_coupon(profile: Dict[str, Any], pin_mm: float = 5.0) -> Dict[str, Any]:
    """What to model for a calibration print, and how to read it."""
    return {
        "pin_mm": pin_mm,
        "holes": [{"label": f"{d:+.2f}", "diameter_mm": round(pin_mm + d, 3)} for d in COUPON_DELTAS_MM],
        "slots": [{"label": f"{d:+.2f}", "width_mm": round(pin_mm + d, 3)} for d in COUPON_DELTAS_MM],
        "peg_mm": pin_mm,
        "plate_thickness_mm": max(3.0, 2 * profile.get("min_wall_mm", 1.2)),
        "how_to_read": (
            "Print the plate and a peg (or use a real pin of the stated size). Try the peg in each "
            "hole. Record the label of the hole that drops in freely (clearance), slides with a light "
            "push (slip) and needs firm force (press). Those labels become the fit offsets."
        ),
    }


def record_calibration(profile: Dict[str, Any], offsets: Dict[str, float]) -> Dict[str, Any]:
    for fit_class, offset in offsets.items():
        if not isinstance(offset, (int, float)):
            raise ProfileError("Each offset must be a number in mm.")
        fit = profile.setdefault("fits", {}).setdefault(fit_class, {})
        fit.update({"offset_mm": round(float(offset), 3), "calibrated": True, "calibrated_on": now()})
    return profile


def apply_print_measurement(profile: Dict[str, Any], designed_mm: float, measured_mm: float) -> Dict[str, Any]:
    """Calibrate from one measured hole: designed diameter versus what the printer produced.

    A hole that prints small (the usual case) has a negative error, and every
    numeric fit offset is raised by that amount to compensate.
    """
    for value in (designed_mm, measured_mm):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            raise ProfileError("Designed and measured sizes must be positive numbers in mm.")
    error = round(float(measured_mm) - float(designed_mm), 3)
    if abs(error) > 2.0:
        raise ProfileError("That is more than 2 mm out. Check both numbers are for the same hole.")
    for fit in profile.get("fits", {}).values():
        if fit.get("offset_mm") is not None:
            fit.update({"offset_mm": round(fit["offset_mm"] - error, 3), "calibrated": True, "calibrated_on": now()})
    profile.setdefault("measurements", []).append(
        {"designed_mm": designed_mm, "measured_mm": measured_mm, "error_mm": error, "time": now()})
    return {"error_mm": error, "offset_change_mm": round(-error, 3)}


def fit_feedback(profile: Dict[str, Any], fit_class: str, feedback: str) -> Dict[str, Any]:
    """'too tight' loosens the fit by one step, 'too loose' tightens it."""
    fits = profile.get("fits", {})
    if fit_class not in fits or fits[fit_class].get("offset_mm") is None:
        raise ProfileError(f"No numeric fit class '{fit_class}' to adjust.")
    word = feedback.lower().replace("_", " ").strip()
    if word not in ("too tight", "too loose"):
        raise ProfileError("feedback must be 'too tight' or 'too loose'.")
    step = FEEDBACK_STEP_MM if word == "too tight" else -FEEDBACK_STEP_MM
    fit = fits[fit_class]
    fit["offset_mm"] = round(fit["offset_mm"] + step, 3)
    fit.setdefault("feedback", []).append({"feedback": word, "time": now(), "offset_mm": fit["offset_mm"]})
    return profile


def printability(profile: Dict[str, Any], bodies: List[Dict[str, Any]], up: Sequence[float] = (0, 0, 1)) -> List[Dict[str, Any]]:
    """Build volume, minimum wall and overhang checks for each body."""
    results = []
    volume = sorted(profile.get("build_volume_mm") or [])
    min_wall = profile.get("min_wall_mm")
    max_overhang = profile.get("max_overhang_deg")
    for body in bodies:
        if body.get("reference") or not body.get("bbox_mm"):
            continue
        name = body.get("name") or body["token"]
        size = sorted(bbox_size(body["bbox_mm"]))
        if volume:
            fits = all(s <= v + 1e-6 for s, v in zip(size, volume))
            results.append(
                {
                    "check": "build volume",
                    "status": "pass" if fits else "fail",
                    "detail": f"{name}: {size[2]:.1f} x {size[1]:.1f} x {size[0]:.1f} mm vs {volume[2]:g} x {volume[1]:g} x {volume[0]:g} mm",
                    "tokens": [body["token"]],
                }
            )
        faces = body.get("faces") or []
        if min_wall and faces:
            walls = thin_walls(faces, min_wall)
            results.append(
                {
                    "check": "minimum wall",
                    "status": "warn" if walls else "pass",
                    "detail": (
                        f"{name}: {len(walls)} wall(s) thinner than {min_wall} mm, thinnest {walls[0]['thickness_mm']} mm"
                        if walls
                        else f"{name}: no planar wall thinner than {min_wall} mm (curved walls are not checked)"
                    ),
                    "tokens": sorted({t for w in walls[:20] for t in w["tokens"]}),
                }
            )
        if max_overhang and faces:
            corners = body["bbox_mm"]
            floor = min(dot([corners[i], corners[j], corners[k]], up) for i in (0, 3) for j in (1, 4) for k in (2, 5))
            steep = overhangs(faces, up, max_overhang, floor)
            results.append(
                {
                    "check": "overhangs",
                    "status": "warn" if steep else "pass",
                    "detail": (
                        f"{name}: {len(steep)} face(s) overhang more than {max_overhang} deg in this print orientation"
                        if steep
                        else f"{name}: no planar overhang beyond {max_overhang} deg"
                    ),
                    "tokens": [s["token"] for s in steep[:20]],
                }
            )
    return results
