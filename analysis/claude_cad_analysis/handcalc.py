"""Hand calculations with the assumptions shown (design section 14.1).

Units: mm, N, MPa. Every result lists its inputs, formulas and assumptions so
the TPM can check the reasoning, and compares a safety factor with the
project's required one.

Printed parts are weaker across layers than along them, and their properties
vary with settings. The material values here are deliberately conservative.
Results guide design; a physical test confirms.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Dict, List

G = 9.80665

# Conservative values for solid-ish FDM prints. cross_layer scales strength
# when the load pulls layers apart.
MATERIALS: Dict[str, Dict[str, float]] = {
    "PLA": {"E_mpa": 2300, "strength_mpa": 35, "cross_layer": 0.5, "nu": 0.35},
    "PETG": {"E_mpa": 1700, "strength_mpa": 30, "cross_layer": 0.6, "nu": 0.38},
    "ABS": {"E_mpa": 1800, "strength_mpa": 28, "cross_layer": 0.6, "nu": 0.35},
    "steel": {"E_mpa": 200000, "strength_mpa": 250, "cross_layer": 1.0, "nu": 0.3},
    "aluminium": {"E_mpa": 69000, "strength_mpa": 240, "cross_layer": 1.0, "nu": 0.33},
}
# Tensile stress area of coarse metric threads, mm^2.
THREAD_STRESS_AREA = {2: 2.07, 2.5: 3.39, 3: 5.03, 4: 8.78, 5: 14.2, 6: 20.1, 8: 36.6}
BOLT_YIELD_MPA = {"4.8": 340, "8.8": 640, "10.9": 940, "12.9": 1100, "A2-70": 450}

PRINT_CAVEATS = [
    "Printed parts are anisotropic: strength across layers is much lower than along them.",
    "Infill, wall count and print quality change the real strength; values assume a near-solid print.",
    "Use this to guide the design and confirm with a physical test.",
]


class CalcError(Exception):
    pass


def material(name: str) -> Dict[str, float]:
    for key, value in MATERIALS.items():
        if key.lower() == str(name).lower():
            return dict(value, name=key)
    raise CalcError(f"Unknown material '{name}'. Known: {sorted(MATERIALS)}.")


def _need(inputs: Dict[str, Any], *names: str) -> List[float]:
    values = []
    for name in names:
        value = inputs.get(name)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            raise CalcError(f"'{name}' must be a positive number.")
        values.append(float(value))
    return values


def _allowable(inputs: Dict[str, Any], assumptions: List[str]) -> Dict[str, float]:
    mat = material(inputs.get("material", "PLA"))
    strength = mat["strength_mpa"]
    if inputs.get("cross_layer"):
        strength *= mat["cross_layer"]
        assumptions.append(f"Load crosses layer lines: strength reduced to {mat['cross_layer']:g} x in-plane.")
    else:
        assumptions.append("Load is carried along the layers (not pulling them apart).")
    assumptions.append(f"{mat['name']}: E = {mat['E_mpa']:g} MPa, strength = {mat['strength_mpa']:g} MPa (conservative).")
    return {"strength": strength, "E": mat["E_mpa"], "nu": mat["nu"], "printed": mat["cross_layer"] < 1}


def _finish(kind, inputs, results, assumptions, stress, strength, required, printed=True) -> Dict[str, Any]:
    factor = strength / stress if stress > 0 else math.inf
    return {
        "kind": kind,
        "inputs": inputs,
        "results": {k: round(v, 4) if isinstance(v, float) else v for k, v in results.items()},
        "assumptions": assumptions,
        "safety_factor": round(factor, 2),
        "required_safety_factor": required,
        "passes": factor >= required,
        "caveats": PRINT_CAVEATS if printed else [],
    }


def torque_to_force(inputs: Dict[str, Any], required: float) -> Dict[str, Any]:
    """Servo torque (kg·cm) acting at an arm length (mm) -> force (N)."""
    torque, arm = _need(inputs, "torque_kg_cm", "arm_mm")
    torque_nmm = torque * G * 10
    return {"kind": "torque_to_force", "inputs": inputs,
            "results": {"torque_nmm": round(torque_nmm, 2), "force_n": round(torque_nmm / arm, 3)},
            "assumptions": ["1 kg·cm = 98.07 N·mm.", "Force acts square to the arm at its end."],
            "safety_factor": None, "required_safety_factor": required, "passes": None, "caveats": []}


def beam(inputs: Dict[str, Any], required: float) -> Dict[str, Any]:
    """Bending of a beam: support 'cantilever' (load at the tip) or 'simple' (load at mid-span)."""
    force, length = _need(inputs, "force_n", "length_mm")
    assumptions = ["Slender straight beam, small deflection, load applied statically."]
    allow = _allowable(inputs, assumptions)
    if inputs.get("diameter_mm"):
        (d,) = _need(inputs, "diameter_mm")
        inertia, c = math.pi * d**4 / 64, d / 2
        assumptions.append("Solid round section.")
    else:
        b, h = _need(inputs, "width_mm", "height_mm")
        inertia, c = b * h**3 / 12, h / 2
        assumptions.append("Solid rectangular section; height is the dimension in the load direction.")
    support = inputs.get("support", "cantilever")
    if support == "cantilever":
        moment, deflection = force * length, force * length**3 / (3 * allow["E"] * inertia)
        assumptions.append("Cantilever: M = F·L, deflection = F·L³ / (3·E·I).")
    elif support == "simple":
        moment, deflection = force * length / 4, force * length**3 / (48 * allow["E"] * inertia)
        assumptions.append("Simply supported, load at mid-span: M = F·L/4, deflection = F·L³ / (48·E·I).")
    else:
        raise CalcError("support must be 'cantilever' or 'simple'.")
    stress = moment * c / inertia
    return _finish("beam", inputs, {"max_moment_nmm": moment, "second_moment_mm4": inertia, "max_stress_mpa": stress,
                                    "deflection_mm": deflection}, assumptions, stress, allow["strength"], required, allow["printed"])


def bolt_shear(inputs: Dict[str, Any], required: float) -> Dict[str, Any]:
    """Shear of the bolts themselves."""
    force, size = _need(inputs, "force_n", "thread_mm")
    count = int(inputs.get("count", 1))
    grade = str(inputs.get("grade", "8.8"))
    if size not in THREAD_STRESS_AREA or grade not in BOLT_YIELD_MPA or count < 1:
        raise CalcError(f"thread_mm must be one of {sorted(THREAD_STRESS_AREA)}, grade one of {sorted(BOLT_YIELD_MPA)}, count >= 1.")
    area = THREAD_STRESS_AREA[size]
    stress = force / (count * area)
    strength = 0.577 * BOLT_YIELD_MPA[grade]
    assumptions = [f"Shear plane through the threads: stress area {area} mm² per M{size:g} bolt.",
                   f"Load shared equally by {count} bolt(s).",
                   f"Shear yield = 0.577 x {BOLT_YIELD_MPA[grade]} MPa (grade {grade})."]
    return _finish("bolt_shear", inputs, {"shear_stress_mpa": stress, "shear_strength_mpa": strength},
                   assumptions, stress, strength, required, printed=False)


def thread_pullout(inputs: Dict[str, Any], required: float) -> Dict[str, Any]:
    """Stripping of a thread cut or formed directly in the part."""
    force, d, engagement = _need(inputs, "force_n", "thread_mm", "engagement_mm")
    assumptions = ["Internal thread strips in shear over area 0.5·π·d·Le."]
    allow = _allowable(dict(inputs, cross_layer=inputs.get("cross_layer", True)), assumptions)
    area = 0.5 * math.pi * d * engagement
    stress, strength = force / area, 0.577 * allow["strength"]
    assumptions.append("Shear strength = 0.577 x tensile strength.")
    return _finish("thread_pullout", inputs, {"shear_area_mm2": area, "shear_stress_mpa": stress, "shear_strength_mpa": strength},
                   assumptions, stress, strength, required, allow["printed"])


def insert_pullout(inputs: Dict[str, Any], required: float) -> Dict[str, Any]:
    """Pull-out of a heat-set insert: the plastic around it shears."""
    force, d, length = _need(inputs, "force_n", "insert_diameter_mm", "insert_length_mm")
    assumptions = ["Plastic shears on a cylinder at the insert's outer diameter: area π·D·L.",
                   "Knurl grip counted at 50% to stay conservative. The insert maker's pull-out figure, if known, is better."]
    allow = _allowable(dict(inputs, cross_layer=inputs.get("cross_layer", True)), assumptions)
    area = 0.5 * math.pi * d * length
    stress, strength = force / area, 0.577 * allow["strength"]
    return _finish("insert_pullout", inputs, {"shear_area_mm2": area, "shear_stress_mpa": stress, "shear_strength_mpa": strength},
                   assumptions, stress, strength, required, allow["printed"])


def boss_hoop(inputs: Dict[str, Any], required: float) -> Dict[str, Any]:
    """Hoop stress in a boss around a pressed-in pin, bearing or insert."""
    interference, inner, outer = _need(inputs, "interference_mm", "inner_diameter_mm", "outer_diameter_mm")
    if outer <= inner:
        raise CalcError("outer_diameter_mm must be larger than inner_diameter_mm.")
    assumptions = ["Rigid insert in an elastic thick-walled boss (Lamé).", "interference_mm is diametral."]
    allow = _allowable(inputs, assumptions)
    ratio = (outer**2 + inner**2) / (outer**2 - inner**2)
    pressure = (interference / inner) * allow["E"] / (ratio + allow["nu"])
    stress = pressure * ratio
    assumptions.append("p = (δ/d)·E / [(D²+d²)/(D²−d²) + ν]; hoop stress at the bore = p·(D²+d²)/(D²−d²).")
    assumptions.append("Plastics creep: the real stress relaxes over time, and so does the grip.")
    return _finish("boss_hoop", inputs, {"contact_pressure_mpa": pressure, "hoop_stress_mpa": stress},
                   assumptions, stress, allow["strength"], required, allow["printed"])


CALCS: Dict[str, Callable[[Dict[str, Any], float], Dict[str, Any]]] = {
    "torque_to_force": torque_to_force,
    "beam": beam,
    "bolt_shear": bolt_shear,
    "thread_pullout": thread_pullout,
    "insert_pullout": insert_pullout,
    "boss_hoop": boss_hoop,
}


def run(kind: str, inputs: Dict[str, Any], required_safety_factor: float = 2.0) -> Dict[str, Any]:
    if kind not in CALCS:
        raise CalcError(f"Unknown calculation '{kind}'. Known: {sorted(CALCS)}.")
    return CALCS[kind](dict(inputs), required_safety_factor)
