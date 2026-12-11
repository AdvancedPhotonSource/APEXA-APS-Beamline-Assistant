"""Pattern classification on synthetic calibrated frames (J. Almer's decision tree)."""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apexa_pattern_classify as C  # noqa: E402

WL, LSD, PX, N = 0.173, 700_000.0, 200.0, 1024
NI = {"name": "Ni", "space_group": 225, "lattice": [3.524]}


def _geometry():
    yy, xx = np.mgrid[0:N, 0:N].astype(float)
    dy, dz = xx - N / 2, yy - N / 2
    return np.hypot(dy, dz), np.degrees(np.arctan2(dz, dy))


def _r(tth):
    return LSD * math.tan(math.radians(tth)) / PX


def _frame(kind, seed=0):
    rng = np.random.default_rng(seed)
    R, eta = _geometry()
    img = 100.0 + rng.normal(0, 3, R.shape)
    if kind == "below":
        return img, R, eta
    if kind == "amorphous":
        img += 60 * np.exp(-0.5 * ((R - 300) / 60) ** 2)
        return img, R, eta
    for rg in C.ring_list(225, [3.524], WL, 12.0):
        r0 = _r(rg["two_theta_deg"])
        radial = np.exp(-0.5 * ((R - r0) / 1.2) ** 2)
        if kind == "smooth":
            img += 80 * radial
        elif kind == "textured":
            img += 80 * radial * (1 + 0.8 * np.cos(np.radians(2 * eta)))
        elif kind == "spotty":
            for e0 in rng.uniform(-180, 180, 6):
                d = np.angle(np.exp(1j * np.radians(eta - e0)), deg=True)
                img += 600 * radial * np.exp(-0.5 * (d / 0.5) ** 2)
    return img, R, eta


def _run(kind, **kw):
    img, R, eta = _frame(kind)
    return C.classify(img, R, eta, np.ones_like(img, bool), wavelength_A=WL, lsd_um=LSD,
                      px_um=PX, phases=[NI], **kw)


def test_ring_list_fcc_and_hcp():
    ni = C.ring_list(225, [3.524], WL, 12.0)
    assert [r["hkl"] for r in ni[:3]] == [(1, 1, 1), (2, 0, 0), (2, 2, 0)]
    assert [r["multiplicity"] for r in ni[:3]] == [8, 6, 12]
    ti = C.ring_list(194, [2.95, 2.95, 4.686, 90, 90, 120], WL, 8.0)
    hkls = [r["hkl"] for r in ti]
    assert (0, 0, 1) not in hkls and (0, 0, 2) in hkls       # hcp extinction


def test_below_threshold_and_amorphous():
    assert _run("below")["category"] == "below_threshold"
    assert _run("amorphous")["category"] == "amorphous"


def test_smooth_textured_spotty():
    assert _run("smooth")["phases"][0]["class"] == "smooth"
    assert _run("textured")["phases"][0]["class"] == "textured"
    sp = _run("spotty", beam_um=(100, 25), thickness_um=1000, omega_range_deg=1.0)
    ph = sp["phases"][0]
    assert ph["class"] == "spotty" and "HEDM" in sp["recommendation"]
    ring = next(r for r in ph["rings"] if r["class"] == "spotty")
    assert 4 <= ring["n_spots"] <= 8 and ring["grain_estimate"]["grain_diameter_um"] > 0


def test_parse_phases():
    p = C.parse_phases("Ni:225:3.52; Ti:194:2.95,4.686")
    assert p[1]["lattice"] == [2.95, 2.95, 4.686, 90.0, 90.0, 120.0]


def test_tool_end_to_end_with_report(tmp_path):
    import asyncio, json
    tifffile = __import__("pytest").importorskip("tifffile")
    img, _, _ = _frame("spotty")
    raw = tmp_path / "raw"; raw.mkdir()
    tifffile.imwrite(raw / "LSHR_000045.tif", img.astype("float32"))
    pf = tmp_path / "params.txt"
    pf.write_text(f"Lsd {LSD}\nBC {N/2} {N/2}\npx {PX}\nWavelength {WL}\nImTransOpt 0\n")
    import midas_comprehensive_server as srv
    fn = getattr(srv.classify_diffraction_pattern, "__wrapped__", srv.classify_diffraction_pattern)
    out = json.loads(asyncio.run(fn(str(raw / "LSHR_000045.tif"), str(pf), str(tmp_path / "cls"),
                                    phases="Ni:225:3.524", beam_h_um=100, beam_v_um=25,
                                    thickness_um=1000, omega_range_deg=1.0)))
    assert out["status"] == "success" and out["phases"][0]["class"] == "spotty"
    assert "APPROXIMATE" in out["geometry"] or "MIDAS" in out["geometry"]
    rep = getattr(srv.generate_run_report, "__wrapped__", srv.generate_run_report)
    r = json.loads(asyncio.run(rep(str(tmp_path / "cls"))))
    assert r["figures"] >= 4 and {"cls_raw", "cls_cake", "cls_radial", "cls_rings"} <= set(r["plates"])


def test_missing_ring_listed_and_shared_rings_marked():
    """internal_dec18 LSHR: a predicted ring with no peak was dropped silently, and a
    gamma-prime (Pm-3m) phase was 'spotty' only through the matrix rings it shares."""
    img, R, eta = _frame("spotty")
    gp = {"name": "gp", "space_group": 221, "lattice": [3.524]}
    res = C.classify(img, R, eta, np.ones_like(img, bool), wavelength_A=WL, lsd_um=LSD,
                     px_um=PX, phases=[NI, gp])
    ni, g = res["phases"]
    assert ni["class"] == "spotty"
    assert all("shared_with" not in r for r in ni["rings"])
    shared = [r for r in g["rings"] if r.get("shared_with") == "Ni"]
    assert shared and g["class"].startswith("not detected")
    assert any(r["class"] == "not found" for r in g["rings"])      # (100), (110), ... listed
    assert g["matched_rings"] == 0


def test_beamstop_hump_and_oversubtracted_dark_are_not_amorphous():
    img, R, eta = _frame("spotty")
    q_small_r = _r(1.2)                                              # Q ~ 0.76 1/A
    img = img + 40 * np.exp(-0.5 * ((R - q_small_r) / 60) ** 2)
    res = C.classify(img, R, eta, np.ones_like(img, bool), wavelength_A=WL, lsd_um=LSD,
                     px_um=PX, phases=[NI])
    assert res["category"] == "crystalline" and res["small_angle_features"]
    res = C.classify(img - 130, R, eta, np.ones_like(img, bool), wavelength_A=WL, lsd_um=LSD,
                     px_um=PX, phases=[NI])
    assert any("over-" in w for w in res["warnings"]) and "amorphous" not in res["category"]


def test_peak_with_noise_wiggle_on_its_flank_is_found():
    """internal_dec18 file 45: a noise wiggle on the rising flank of 111 was taken
    as the summit, the width came out too wide, and the strongest ring was skipped."""
    r = np.arange(200) + 0.5
    prof = np.ones(200)
    prof[93:106] = [1.07, 1.06, 1.09, 1.12, 1.2, 1.7, 4, 25, 54, 36, 16, 5, 1.5]
    pk = C.find_peaks(r, prof, 0.7, 5.0, np.full(200, 4000))
    assert any(abs(p["r_px"] - 101.5) < 1 and p["height"] > 40 for p in pk)


def test_wiggle_on_falling_flank_terminates_and_keeps_the_peak():
    r = np.arange(200) + 0.5
    prof = np.ones(200)
    prof[95:110] = [1.5, 4, 25, 54, 36, 16, 5, 1.5, 1.2, 1.1, 1.13, 1.08, 1.06, 1.04, 1.02]
    pk = C.find_peaks(r, prof, 0.7, 5.0, np.full(200, 4000))
    assert sum(abs(p["r_px"] - 98.5) < 1 for p in pk) == 1
