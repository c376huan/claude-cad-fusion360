"""Hand calculations, and the FEA solver checked against beam theory."""

from __future__ import annotations

import math

import pytest

from claude_cad_analysis import handcalc


def test_cantilever_beam_matches_the_textbook():
    out = handcalc.run("beam", {"force_n": 10, "length_mm": 100, "width_mm": 10, "height_mm": 10, "material": "PLA"}, 2.0)
    inertia = 10 * 10**3 / 12
    assert out["results"]["max_stress_mpa"] == pytest.approx(10 * 100 * 5 / inertia, rel=1e-3)
    assert out["results"]["deflection_mm"] == pytest.approx(10 * 100**3 / (3 * 2300 * inertia), rel=1e-3)
    assert out["safety_factor"] == pytest.approx(35 / 6, abs=0.01) and out["passes"]
    assert any("along the layers" in a for a in out["assumptions"]) and out["caveats"]


def test_cross_layer_load_halves_pla_strength_and_can_fail():
    base = {"force_n": 40, "length_mm": 100, "width_mm": 10, "height_mm": 10, "material": "PLA"}
    along = handcalc.run("beam", base, 2.0)
    across = handcalc.run("beam", dict(base, cross_layer=True), 2.0)
    assert across["safety_factor"] == pytest.approx(along["safety_factor"] / 2, abs=0.01)
    assert not across["passes"]


def test_other_calcs():
    force = handcalc.run("torque_to_force", {"torque_kg_cm": 11, "arm_mm": 20})
    assert force["results"]["force_n"] == pytest.approx(11 * 9.80665 * 10 / 20, rel=1e-3)
    shear = handcalc.run("bolt_shear", {"force_n": 500, "thread_mm": 3, "count": 2, "grade": "8.8"})
    assert shear["results"]["shear_stress_mpa"] == pytest.approx(500 / (2 * 5.03), rel=1e-3) and shear["caveats"] == []
    pull = handcalc.run("thread_pullout", {"force_n": 100, "thread_mm": 3, "engagement_mm": 6})
    assert pull["results"]["shear_area_mm2"] == pytest.approx(0.5 * math.pi * 3 * 6, rel=1e-3)
    assert any("crosses layer" in a for a in pull["assumptions"])  # pull-out is assumed cross-layer
    assert handcalc.run("insert_pullout", {"force_n": 100, "insert_diameter_mm": 4, "insert_length_mm": 5})["safety_factor"] > 0
    hoop = handcalc.run("boss_hoop", {"interference_mm": 0.05, "inner_diameter_mm": 8, "outer_diameter_mm": 14})
    assert hoop["results"]["hoop_stress_mpa"] > hoop["results"]["contact_pressure_mpa"]


def test_bad_inputs_are_refused():
    for kind, inputs in (("beam", {"force_n": -1, "length_mm": 10, "width_mm": 1, "height_mm": 1}),
                         ("beam", {"force_n": 1, "length_mm": 10, "width_mm": 1, "height_mm": 1, "material": "unobtainium"}),
                         ("bolt_shear", {"force_n": 1, "thread_mm": 7}),
                         ("boss_hoop", {"interference_mm": 0.1, "inner_diameter_mm": 8, "outer_diameter_mm": 6}),
                         ("nope", {})):
        with pytest.raises(handcalc.CalcError):
            handcalc.run(kind, inputs)


@pytest.fixture(scope="module")
def fea():
    from claude_cad_analysis import fea as module
    try:
        module._deps()
    except module.FeaError as exc:
        pytest.skip(str(exc))
    return module


def test_fea_cantilever_agrees_with_beam_theory(fea):
    length, width, height, force, e = 100.0, 10.0, 10.0, 10.0, 2300.0
    mesh = fea.mesh_box([length, width, height], 4.0)

    def face_at_x(x):
        return next(tag for tag, s in mesh.surfaces.items()
                    if abs(s["centroid"][0] - x) < 1e-6 and abs(s["area"] - width * height) < 1e-6)

    result = fea.solve(mesh, e, 0.35, [face_at_x(0)], [{"surface": face_at_x(length), "force_n": [0, 0, -force]}])
    inertia = width * height**3 / 12
    theory = force * length**3 / (3 * e * inertia)
    assert result["max_displacement_mm"] == pytest.approx(theory, rel=0.05)
    assert result["max_displacement_at_mm"][0] == pytest.approx(length, abs=1e-6)
    bending = force * length * (height / 2) / inertia
    assert 0.6 * bending < result["p99_von_mises_mpa"] < 1.6 * bending
    assert result["max_von_mises_at_mm"][0] < length / 4  # peak stress is at the fixed end


def test_fea_matches_cad_faces_and_needs_supports(fea):
    mesh = fea.mesh_box([20, 10, 5], 5.0)
    tag = fea.match_surface(mesh, {"centroid_mm": [20, 5, 2.5], "area_mm2": 50})
    assert mesh.surfaces[tag]["centroid"][0] == pytest.approx(20)
    with pytest.raises(fea.FeaError):
        fea.match_surface(mesh, {"centroid_mm": [99, 5, 2.5], "area_mm2": 50})
    with pytest.raises(fea.FeaError):
        fea.solve(mesh, 2300, 0.35, [], [{"surface": tag, "force_n": [0, 0, 1]}])
