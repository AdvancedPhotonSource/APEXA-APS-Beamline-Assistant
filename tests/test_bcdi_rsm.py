"""Reciprocal-space reflection map (apexa_bcdi_rsm): the conventions round-trip
(an hkl placed on the detector by MIDAS geometry maps back to B·hkl) and a synthetic
scan set maps, indexes and writes the ParaView / HTML / plate outputs."""
import asyncio
import json
import math

import numpy as np
import pytest

import apexa_bcdi as B
import apexa_bcdi_rsm as RSM

_LAT = (3.9056, 3.9051, 3.9051, 89.99, 90.01, 90.0)
_ZERO = {"tower_mm": [-353.98, -230.00], "pixel_yx": [40.0, 30.0],
         "axes": {"row": "+y", "col": "+x"}}
_L, _E = 13922.0, 42.0017
_LAM = 12.398419843320026 / _E


def _rot(a, b, c):
    ca, sa, cb, sb, cc, sc = (f(t) for t in (a, b, c) for f in (math.cos, math.sin))
    Rz = np.array([[ca, -sa, 0], [sa, ca, 0], [0, 0, 1]])
    Ry = np.array([[cb, 0, sb], [0, 1, 0], [-sb, 0, cb]])
    Rx = np.array([[1, 0, 0], [0, cc, -sc], [0, sc, cc]])
    return Rz @ Ry @ Rx


_O = _rot(0.7, -0.4, 1.1)


def _diffract(hkl, O=_O):
    """ω (deg) and lab (Y, Z) mm on the detector at which hkl diffracts, MIDAS conventions."""
    g_s = O @ RSM.b_matrix(*_LAT) @ np.asarray(hkl, float)
    gg = g_s @ g_s
    target = -_LAM * gg / 2                       # Ewald: g_lab·x̂ = −λ|g|²/2
    r, phi = math.hypot(g_s[0], g_s[1]), math.atan2(g_s[1], g_s[0])
    for w in (math.acos(target / r) - phi, -math.acos(target / r) - phi):
        c, s = math.cos(w), math.sin(w)
        g_l = np.array([c * g_s[0] - s * g_s[1], s * g_s[0] + c * g_s[1], g_s[2]])
        k = np.array([1.0, 0, 0]) + _LAM * g_l
        if k[0] > 0:
            return math.degrees(w), _L * k[1] / k[0], _L * k[2] / k[0]
    raise AssertionError("no forward solution")


def _aimed_tower(Y, Z, z):
    """The tower a calculator sets so the spot lands on the zero pixel."""
    return {"x": Y + z["tower_mm"][0], "y": Z + z["tower_mm"][1]}


def test_q_crystal_inverts_midas_geometry():
    z, err = B.detector_zero_check(_ZERO, "Lambda")
    assert not err
    Bm = RSM.b_matrix(*_LAT)
    for hkl in ((1, 0, 1), (0, -1, 1), (1, 1, 0), (-1, 0, 2)):
        w, Y, Z = _diffract(hkl)
        tower = _aimed_tower(Y, Z, z)
        q = RSM.q_crystal(z, tower, [40.0], [30.0], [w], _L, _LAM, _O)[0]
        assert q == pytest.approx(Bm @ hkl, abs=1e-9)
        assert np.linalg.solve(Bm, q) == pytest.approx(hkl, abs=1e-6)


def _scan(d, num, hkl, z, doubled=False):
    h5py = pytest.importorskip("h5py")
    d.mkdir(parents=True, exist_ok=True)
    w0, Y, Z = _diffract(hkl)
    tower = _aimed_tower(Y, Z, z)
    n, H, W = 21, 80, 64
    rng = np.random.default_rng(num)
    yy, xx = np.mgrid[:H, :W]
    fr = rng.poisson(1, (n, H, W)).astype(np.float32)
    for k in range(n):
        fr[k] += 5000 * np.exp(-((yy - 40) ** 2 / 6.0 + (xx - 30) ** 2 / 4.0 + (k - 10) ** 2 / 5.0))
        if doubled:   # a second, unpaired crystallite next to the first
            fr[k] += 2500 * np.exp(-((yy - 40) ** 2 / 6.0 + (xx - 39) ** 2 / 4.0 + (k - 12) ** 2 / 5.0))
    with h5py.File(d / f"gr_s{num}_{num:06d}.lmd.h5", "w") as h:
        h["exchange/data"] = fr.astype(np.uint32)
        h["instrument/SMS/E/HR/samRy"] = w0 + 0.003 * (np.arange(n) - 10)
        h["instrument/HEM/Energy"] = [_E]
        h["instrument/DMS/D4_1/x"] = [tower["x"]] * 3
        h["instrument/DMS/D4_1/y"] = [tower["y"]] * 3
    return str(d / f"gr_s{num}_{num:06d}.lmd.h5")


def _grains(path, gid=73583):
    cols = ["GrainID"] + [f"O{r}{c}" for r in (1, 2, 3) for c in (1, 2, 3)] + \
        ["X", "Y", "Z", "a", "b", "c", "alpha", "beta", "gamma"]
    vals = [gid, *_O.ravel(), 0, 0, 0, *_LAT]
    path.write_text("%NumGrains 1\n%" + "\t".join(cols) + "\n" + "\t".join(f"{v:.9f}" for v in vals) + "\n")
    return str(path)


def test_reflection_map_indexes_compares_and_writes_outputs(tmp_path):
    z, _ = B.detector_zero_check(_ZERO, "Lambda")
    scans = [_scan(tmp_path / f"r{i}", 100 + i, hkl, z, doubled=(i == 2))
             for i, hkl in enumerate(((1, 0, 1), (0, -1, 1), (1, 1, 0)))]
    gcsv = _grains(tmp_path / "Grains.csv")
    m = RSM.reflection_map(scans, gcsv, 73583, _ZERO, _L, half_px=16)
    assert m["status"] == "success" and m["n_mapped"] == 3, json.dumps(RSM.summary(m))[:2000]
    got = {tuple(r["hkl"]): r for r in m["reflections"]}
    assert set(got) == {(1, 0, 1), (0, -1, 1), (1, 1, 0)}
    for r in got.values():
        assert r["indexed"] and r["offset_from_lattice_rel"] < 1e-3
    assert got[(1, 1, 0)]["extra_clusters"] or got[(1, 1, 0)]["voxels"] > got[(1, 0, 1)]["voxels"]
    assert not got[(1, 0, 1)]["flags"]            # Poisson specks are not a second crystal

    import bcdi_server as S
    out = tmp_path / "map"
    res = json.loads(asyncio.run(S.map_bcdi_reflections(scans, gcsv, 73583, _ZERO, _L, str(out), half_px=16)))
    assert res["status"] == "success" and res["n_mapped"] == 3
    for k in ("json", "html", "vtp", "png"):
        assert (out / f"reflection_map.{k}").is_file(), res["files"]
    assert (out / "reflection_map.svg").is_file() and (out / "reflection_map.pdf").is_file()
    assert "points" not in json.dumps(res["reflections"])
    vtp = (out / "reflection_map.vtp").read_text()
    assert 'Name="intensity"' in vtp and 'Name="reflection"' in vtp and "<Verts>" in vtp


def test_reflection_map_refuses_a_bad_zero(tmp_path):
    m = RSM.reflection_map([], _grains(tmp_path / "G.csv"), 73583,
                           dict(_ZERO, axes={"row": "+y", "col": "+y"}), _L)
    assert m["status"] == "error"
