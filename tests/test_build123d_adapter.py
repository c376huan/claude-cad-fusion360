"""The workspace running headless on build123d geometry."""

from __future__ import annotations

import pytest

b3d = pytest.importorskip("build123d")

from claude_cad_core.adapters.build123d import Build123dAdapter  # noqa: E402
from claude_cad_core.workspace import Workspace  # noqa: E402


def plate(length=60.0, hole=3.4):
    part = b3d.Box(length, 30, 6)
    for x in (-20, 20):
        part -= b3d.Pos(x, 0, 0) * b3d.Cylinder(hole / 2, 6)
    return part


def test_facts_and_region_detection(tmp_path):
    adapter = Build123dAdapter(plate(), records_path=str(tmp_path / "records.json"))
    body = adapter.bodies(True)[0]
    assert body["volume_mm3"] == pytest.approx(60 * 30 * 6 - 2 * 3.14159265 * 1.7**2 * 6, rel=1e-4)
    holes = [f for f in body["faces"] if f["type"] == "cylinder"]
    assert len(holes) == 2 and all(h["convex"] is False and h["radius_mm"] == pytest.approx(1.7) for h in holes)
    ws = Workspace(adapter, state_root=tmp_path)
    names = [r["name"] for r in ws.detect_regions("tpm")]
    assert any(n.startswith("M3 clearance hole pattern ×2") for n in names)


def test_lock_survives_reload_and_catches_a_change(tmp_path):
    records = str(tmp_path / "records.json")
    adapter = Build123dAdapter(plate(), records_path=records)
    ws = Workspace(adapter, state_root=tmp_path)
    top = next(f for f in adapter.bodies(True)[0]["faces"] if f["type"] == "plane" and f.get("normal") == [0, 0, 1])
    ws.add_lock([top["token"]], "top face is the mating surface", "lock", None, "tpm")

    # the same geometry loaded again (a new session) keeps its tokens and its records
    again = Build123dAdapter(plate(), records_path=records)
    ws2 = Workspace(again, state_root=tmp_path)
    assert ws2.state()["locks"][0]["reason"] == "top face is the mating surface"
    assert ws2.verify_locks()["ok"]

    # an edit that changes the locked face is caught
    again.load(plate(length=70.0))
    result = ws2.verify_locks()
    assert not result["ok"] and result["violations"][0]["change"] == "removed"


def test_keepout_uses_a_real_solid_intersection(tmp_path):
    adapter = Build123dAdapter(plate(), records_path=str(tmp_path / "r.json"))
    ws = Workspace(adapter, state_root=tmp_path)
    # a box inside one of the holes: inside the plate's bounding box, but touching no material
    ws.add_lock([], "screw path", "keepout", [19.5, -0.5, -3, 20.5, 0.5, 3], "tpm")
    assert ws.verify_locks()["ok"]
    ws.add_lock([], "must stay empty", "keepout", [0, 0, -3, 5, 5, 3], "tpm")
    intrusion = ws.verify_locks()["keepout_intrusions"][0]
    assert intrusion["method"] == "solid intersection" and intrusion["volume_mm3"] == pytest.approx(150, rel=1e-3)


def test_step_round_trip_and_measure(tmp_path):
    adapter = Build123dAdapter(plate())
    path = tmp_path / "plate.step"
    adapter.export_step(str(path))
    loaded = Build123dAdapter(step_path=str(path))
    assert loaded.bodies()[0]["volume_mm3"] == pytest.approx(adapter.bodies()[0]["volume_mm3"], rel=1e-6)
    planes = [f for f in loaded.bodies(True)[0]["faces"] if f["type"] == "plane" and abs(f["normal"][0]) == 1]
    assert loaded.measure(planes[0]["token"], planes[1]["token"])["distance_mm"] == pytest.approx(60)


def test_run_fea_tool_end_to_end(tmp_path, monkeypatch):
    """The run_fea tool: STEP export, face matching, mesh, solve, against beam theory."""
    pytest.importorskip("gmsh")
    from claude_cad_core import paths
    from claude_cad_server import server
    from test_bridge import addin_bridge, dispatcher

    monkeypatch.setenv(paths.STATE_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(server, "_workspace", None)
    adapter = Build123dAdapter(b3d.Pos(50, 5, 5) * b3d.Box(100, 10, 10), records_path=str(tmp_path / "r.json"))
    bridge = addin_bridge.BridgeServer(dispatcher(adapter))
    bridge.start()
    try:
        body = adapter.bodies(True)[0]
        ends = sorted((f for f in body["faces"] if f["type"] == "plane" and abs(f["normal"][0]) == 1),
                      key=lambda f: f["centroid_mm"][0])
        result = server.run_fea(body["token"], [ends[0]["token"]], [{"token": ends[1]["token"], "force_n": [0, 0, -10]}],
                                "PLA", False, 4.0)
    finally:
        bridge.stop()
    theory = 10 * 100**3 / (3 * 2300 * (10 * 10**3 / 12))
    assert result["max_displacement_mm"] == pytest.approx(theory, rel=0.06)
    assert result["passes"] and result["safety_factor_p99"] > 2
    assert result["stress_map"]["shown"] is False  # no display in this adapter
    assert not list((tmp_path / "fea").glob("*.step"))  # the exported model is cleaned up
    assert "result_file" not in result  # local paths are not sent to the model
