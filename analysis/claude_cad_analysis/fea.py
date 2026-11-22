"""Local linear-static FEA (design section 14.2): free, unlimited, offline.

STEP file -> gmsh tetrahedral mesh (10-node) -> a small built-in linear
elastic solver (numpy / scipy) -> displacement and von Mises stress.

Needs the optional ``fea`` extra (gmsh, numpy, scipy). Units: mm, N, MPa.

Limits to keep in mind: isotropic material, small deflections, bonded single
body, static load. Stress right at a fixed face or a sharp corner is a
numerical peak, so the 99th-percentile stress is reported next to the maximum.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

MAX_ELEMENTS = 60000


class FeaError(Exception):
    pass


def _deps():
    try:
        import gmsh  # noqa: F401
        import numpy as np
        import scipy.sparse as sp
        import scipy.sparse.linalg as spla
    except Exception as exc:  # noqa: BLE001 - ImportError, or OSError from gmsh's native library
        raise FeaError(f"FEA needs the optional 'fea' extra (gmsh, numpy, scipy): {type(exc).__name__}. "
                       "Install with: uv sync --extra fea") from None
    return gmsh, np, sp, spla


@dataclass
class Mesh:
    nodes: Any  # (N, 3) mm
    tets: Any  # (M, 10) node indices
    surfaces: Dict[int, Dict[str, Any]] = field(default_factory=dict)  # tag -> tris (K, 6), area, centroid
    scale: float = 1.0  # factor applied to bring the STEP file's units to mm


UNIT_SCALES = (1.0, 10.0, 1000.0, 25.4, 0.1, 0.001)


def _keep_one_body(gmsh, np, keep_bbox_mm: Sequence[float]) -> float:
    """Remove every solid except the one matching the bounding box. Returns the unit scale."""
    want = np.array(keep_bbox_mm, dtype=float)
    diagonal = float(np.linalg.norm(want[3:] - want[:3]))
    volumes = gmsh.model.getEntities(3)
    for scale in UNIT_SCALES:
        for dim, tag in volumes:
            box = np.array(gmsh.model.getBoundingBox(dim, tag)) * scale
            if np.max(np.abs(box - want)) <= 0.01 * diagonal + 1e-3:
                others = [v for v in volumes if v != (dim, tag)]
                if others:
                    gmsh.model.occ.remove(others, recursive=True)
                    gmsh.model.occ.synchronize()
                return scale
    raise FeaError("Could not find that body in the exported STEP model.")


def _build_mesh(build: Callable[[Any], None], size_mm: Optional[float], keep_bbox_mm: Optional[Sequence[float]] = None) -> Mesh:
    gmsh, np, _, _ = _deps()
    gmsh.initialize()
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add("part")
        build(gmsh)
        gmsh.model.occ.synchronize()
        if not gmsh.model.getEntities(3):
            raise FeaError("The STEP file contains no solid body.")
        scale = 1.0
        if keep_bbox_mm is not None:
            scale = _keep_one_body(gmsh, np, keep_bbox_mm)
        elif len(gmsh.model.getEntities(3)) > 1:
            raise FeaError("The model has several bodies. Say which body to analyse.")
        if size_mm:
            size_mm = size_mm / scale
        box = gmsh.model.getBoundingBox(-1, -1)
        diagonal = float(np.linalg.norm(np.array(box[3:]) - np.array(box[:3])))
        size = size_mm or diagonal / 18
        gmsh.option.setNumber("Mesh.MeshSizeMax", size)
        gmsh.option.setNumber("Mesh.MeshSizeMin", size / 4)
        gmsh.model.mesh.generate(3)
        gmsh.model.mesh.setOrder(2)

        tags, coords, _ = gmsh.model.mesh.getNodes()
        index = {int(t): i for i, t in enumerate(tags)}
        nodes = np.array(coords, dtype=float).reshape(-1, 3)
        lookup = np.vectorize(index.__getitem__)

        types, _, node_tags = gmsh.model.mesh.getElements(3)
        tets = [lookup(np.array(n, dtype=np.int64)).reshape(-1, 10) for t, n in zip(types, node_tags) if t == 11]
        if not tets:
            raise FeaError("Meshing produced no tetrahedra.")
        tets = np.vstack(tets)
        if len(tets) > MAX_ELEMENTS:
            raise FeaError(f"Mesh has {len(tets)} elements (limit {MAX_ELEMENTS}). Use a larger mesh_size_mm.")

        surfaces = {}
        for _, tag in gmsh.model.getEntities(2):
            types, _, node_tags = gmsh.model.mesh.getElements(2, tag)
            tris = [lookup(np.array(n, dtype=np.int64)).reshape(-1, 6) for t, n in zip(types, node_tags) if t == 9]
            if not tris:
                continue
            tris = np.vstack(tris)
            a, b, c = nodes[tris[:, 0]], nodes[tris[:, 1]], nodes[tris[:, 2]]
            areas = 0.5 * np.linalg.norm(np.cross(b - a, c - a), axis=1)
            centroid = ((a + b + c) / 3 * areas[:, None]).sum(axis=0) / areas.sum()
            surfaces[int(tag)] = {"tris": tris, "areas": areas * scale**2, "area": float(areas.sum()) * scale**2,
                                  "centroid": centroid * scale}
        return Mesh(nodes * scale, tets, surfaces, scale)
    finally:
        gmsh.finalize()


def mesh_step(step_path: str, size_mm: Optional[float] = None, keep_bbox_mm: Optional[Sequence[float]] = None) -> Mesh:
    if not Path(step_path).is_file():
        raise FeaError("STEP file not found.")
    return _build_mesh(lambda g: g.model.occ.importShapes(str(step_path)), size_mm, keep_bbox_mm)


def mesh_box(size: Sequence[float], size_mm: Optional[float] = None) -> Mesh:
    """A rectangular block from the origin; used to validate the solver."""
    return _build_mesh(lambda g: g.model.occ.addBox(0, 0, 0, *size), size_mm)


def match_surface(mesh: Mesh, fingerprint: Dict[str, Any], scale: float = 1.0) -> int:
    """The mesh surface that corresponds to a CAD face fingerprint (centroid and area)."""
    _, np, _, _ = _deps()
    centroid = fingerprint.get("centroid_mm")
    area = fingerprint.get("area_mm2")
    if centroid is None or area is None:
        raise FeaError("Loads and supports must be placed on faces.")
    best, best_distance = None, None
    for tag, surface in mesh.surfaces.items():
        if abs(surface["area"] * scale**2 - area) > 0.05 * area + 1e-6:
            continue
        distance = float(np.linalg.norm(surface["centroid"] * scale - np.array(centroid)))
        if best_distance is None or distance < best_distance:
            best, best_distance = tag, distance
    size = float(np.sqrt(area))
    if best is None or best_distance > 0.05 * size + 0.05:
        raise FeaError("Could not find that face in the exported STEP model.")
    return best


def _edge_pairs(np, nodes, tet) -> List[tuple]:
    """Which corner pair each mid-edge node of a 10-node tet sits between."""
    pairs = []
    for mid in tet[4:]:
        best = min(((i, j) for i in range(4) for j in range(i + 1, 4)),
                   key=lambda p: np.linalg.norm((nodes[tet[p[0]]] + nodes[tet[p[1]]]) / 2 - nodes[mid]))
        pairs.append(best)
    return pairs


def _shape_gradients(np, bary, pairs):
    """dN/d(xi, eta, zeta) for the 10 nodes at one barycentric point."""
    dL = np.array([[-1.0, -1.0, -1.0], [1, 0, 0], [0, 1, 0], [0, 0, 1]])
    grads = np.zeros((10, 3))
    for i in range(4):
        grads[i] = (4 * bary[i] - 1) * dL[i]
    for k, (a, b) in enumerate(pairs):
        grads[4 + k] = 4 * (bary[b] * dL[a] + bary[a] * dL[b])
    return grads


def _strain_matrices(np, nodes, tets, bary, pairs):
    grads = _shape_gradients(np, bary, pairs)
    coords = nodes[tets]  # (M, 10, 3)
    jac = np.einsum("ni,enj->eij", grads, coords)
    det = np.linalg.det(jac)
    if np.any(det <= 0):
        raise FeaError("The mesh contains inverted elements. Try a different mesh_size_mm.")
    dn = np.einsum("eji,ni->enj", np.linalg.inv(jac), grads)  # (M, 10, 3) dN/dx
    b = np.zeros((len(tets), 6, 30))
    b[:, 0, 0::3] = dn[:, :, 0]
    b[:, 1, 1::3] = dn[:, :, 1]
    b[:, 2, 2::3] = dn[:, :, 2]
    b[:, 3, 0::3], b[:, 3, 1::3] = dn[:, :, 1], dn[:, :, 0]
    b[:, 4, 1::3], b[:, 4, 2::3] = dn[:, :, 2], dn[:, :, 1]
    b[:, 5, 0::3], b[:, 5, 2::3] = dn[:, :, 2], dn[:, :, 0]
    return b, det


def solve(mesh: Mesh, e_mpa: float, nu: float, fixed: Sequence[int], loads: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """fixed: surface tags held in all directions. loads: [{surface: tag, force_n: [fx, fy, fz]}]."""
    _, np, sp, spla = _deps()
    nodes, tets = mesh.nodes, mesh.tets
    if not fixed:
        raise FeaError("At least one fixed face is needed, or the part is free to fly away.")
    if not loads:
        raise FeaError("At least one load is needed.")
    pairs = _edge_pairs(np, nodes, tets[0])

    lam = e_mpa * nu / ((1 + nu) * (1 - 2 * nu))
    mu = e_mpa / (2 * (1 + nu))
    d = np.zeros((6, 6))
    d[:3, :3] = lam
    d[np.arange(3), np.arange(3)] += 2 * mu
    d[np.arange(3, 6), np.arange(3, 6)] = mu

    a, bb = 0.5854101966249685, 0.1381966011250105
    ke = np.zeros((len(tets), 30, 30))
    for point in ([a, bb, bb, bb], [bb, a, bb, bb], [bb, bb, a, bb], [bb, bb, bb, a]):
        b, det = _strain_matrices(np, nodes, tets, point, pairs)
        ke += np.einsum("eki,kl,elj,e->eij", b, d, b, det / 24.0, optimize=True)

    dofs = (3 * tets[:, :, None] + np.arange(3)).reshape(len(tets), 30)
    rows = np.repeat(dofs, 30, axis=1).ravel()
    cols = np.tile(dofs, (1, 30)).ravel()
    n = 3 * len(nodes)
    k = sp.coo_matrix((ke.ravel(), (rows, cols)), shape=(n, n)).tocsr()

    f = np.zeros(n)
    for load in loads:
        surface = mesh.surfaces[load["surface"]]
        force = np.array(load["force_n"], dtype=float)
        share = surface["areas"] / surface["area"]
        # A uniform traction on a 6-node triangle puts a third of its force on each mid-side node.
        for column in (3, 4, 5):
            for axis in range(3):
                np.add.at(f, 3 * surface["tris"][:, column] + axis, share * force[axis] / 3)

    held = np.unique(np.concatenate([mesh.surfaces[tag]["tris"].ravel() for tag in fixed]))
    fixed_dofs = (3 * held[:, None] + np.arange(3)).ravel()
    free = np.setdiff1d(np.arange(n), fixed_dofs)
    u = np.zeros(n)
    u[free] = spla.spsolve(k[free][:, free].tocsc(), f[free])
    if not np.all(np.isfinite(u)):
        raise FeaError("The solve failed. Check that the fixed faces hold the part in every direction.")

    # Stress at each element's corner nodes, averaged at shared nodes.
    total = np.zeros((len(nodes), 6))
    count = np.zeros(len(nodes))
    ue = u[dofs]
    for corner in range(4):
        bary = [0.0, 0.0, 0.0, 0.0]
        bary[corner] = 1.0
        b, _ = _strain_matrices(np, nodes, tets, bary, pairs)
        stress = np.einsum("kl,eli,ei->ek", d, b, ue, optimize=True)
        np.add.at(total, tets[:, corner], stress)
        np.add.at(count, tets[:, corner], 1)
    used = count > 0
    s = total[used] / count[used][:, None]
    von_mises = np.zeros(len(nodes))
    von_mises[used] = np.sqrt(0.5 * ((s[:, 0] - s[:, 1]) ** 2 + (s[:, 1] - s[:, 2]) ** 2 + (s[:, 2] - s[:, 0]) ** 2)
                              + 3 * (s[:, 3] ** 2 + s[:, 4] ** 2 + s[:, 5] ** 2))
    displacement = np.linalg.norm(u.reshape(-1, 3), axis=1)
    peak, far = int(np.argmax(von_mises)), int(np.argmax(displacement))
    return {
        "nodes": len(nodes), "elements": len(tets),
        "max_displacement_mm": float(displacement[far]), "max_displacement_at_mm": nodes[far].tolist(),
        "max_von_mises_mpa": float(von_mises[peak]), "max_von_mises_at_mm": nodes[peak].tolist(),
        "p99_von_mises_mpa": float(np.percentile(von_mises[used], 99)),
        "_u": u.reshape(-1, 3), "_von_mises": von_mises,
    }


def run(step_path: str, fixed_faces: List[Dict[str, Any]], loads: List[Dict[str, Any]], e_mpa: float, nu: float,
        mesh_size_mm: Optional[float] = None, body_bbox_mm: Optional[Sequence[float]] = None,
        result_path: Optional[str] = None) -> Dict[str, Any]:
    """fixed_faces: face fingerprints. loads: [{face: fingerprint, force_n: [fx, fy, fz]}].
    body_bbox_mm picks one body out of a multi-body STEP file."""
    _, np, _, _ = _deps()
    mesh = mesh_step(step_path, mesh_size_mm, body_bbox_mm)
    scale = mesh.scale
    fixed = [match_surface(mesh, fp) for fp in fixed_faces]
    matched = [{"surface": match_surface(mesh, load["face"]), "force_n": load["force_n"]} for load in loads]
    result = solve(mesh, e_mpa, nu, fixed, matched)
    u, von_mises = result.pop("_u"), result.pop("_von_mises")
    result["unit_scale_applied"] = scale
    if result_path:
        triangles = np.vstack([s["tris"][:, :3] for s in mesh.surfaces.values()])
        Path(result_path).parent.mkdir(parents=True, exist_ok=True)
        Path(result_path).write_text(json.dumps({
            "units": {"length": "mm", "stress": "MPa"},
            "nodes": np.round(mesh.nodes, 4).tolist(),
            "triangles": triangles.tolist(),
            "von_mises": np.round(von_mises, 4).tolist(),
            "displacement": np.round(u, 6).tolist(),
            "max_von_mises_mpa": result["max_von_mises_mpa"],
        }))
        result["result_file"] = str(result_path)
    return result
