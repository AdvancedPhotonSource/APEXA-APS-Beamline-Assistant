"""Calibration plates: MIDAS geometry only, explicit BC order, and a guard that
refuses to show a recreated number that contradicts the calibration's own.

The incident behind these tests: a hand-written report put the beam centre at
(BC_z, BC_y), drew plain circles (no tilts, no distortion, no ImTransOpt), and
presented a recreated ±3 px ring residual next to a calibration whose own ring
check said 0.013 px. Each test pins one of those failure modes shut.

MIDAS itself is not needed: the geometry subprocess is replaced by stubs that
write the same arrays/JSON the real runner does.
"""
from __future__ import annotations

import io
import json
import math
import sys
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import apexa_calib_plates as C
import apexa_report as R
import _report_geometry_runner as G

BCY, BCZ = 1002.46, 962.83          # the incident's GE5 beam centre


# ── MIDAS convention: BC_y is a column, BC_z a row ───────────────────────────
def _midas_like_pixel_to_REta(Y, Z, spec):
    """MIDAS lattice_to_phys (cartesian), untilted: Yc=(BC_y-Y)px, Zc=(Z-BC_z)px."""
    Yc = (-Y + spec.BC_y) * spec.pxY
    Zc = (Z - spec.BC_z) * spec.pxY
    R_px = (Yc ** 2 + Zc ** 2).sqrt() / spec.pxY
    eta = np.degrees(1.0) * __import__("torch").atan2(-Yc, Zc)
    return types.SimpleNamespace(R_px=R_px, eta_deg=eta)


def test_runner_grid_passes_columns_as_Y_and_rows_as_Z():
    torch = pytest.importorskip("torch")
    spec = types.SimpleNamespace(BC_y=torch.tensor(BCY, dtype=torch.float64),
                                 BC_z=torch.tensor(BCZ, dtype=torch.float64),
                                 pxY=200.0)
    R_px, _ = G.eval_geometry(spec, (2048, 2048), _midas_like_pixel_to_REta, torch)
    row, col = np.unravel_index(np.argmin(R_px), R_px.shape)
    assert (row, col) == (round(BCZ), round(BCY))     # (963, 1002), not swapped
    # and the exact point (row=962.83, col=1002.46) is R = 0
    out = _midas_like_pixel_to_REta(torch.tensor(BCY, dtype=torch.float64),
                                    torch.tensor(BCZ, dtype=torch.float64), spec)
    assert float(out.R_px) == pytest.approx(0.0, abs=1e-9)
    Y, Z = G.pixel_grid(4, 6, torch)
    assert Y.shape == (4, 6) and float(Y[0, 5]) == 5.0 and float(Z[3, 0]) == 3.0


def test_im_trans_codes_parse_like_the_calibration():
    assert G.parse_codes("2") == (2,)
    assert G.parse_codes("[1, 3]") == (1, 3)
    assert G.parse_codes("0") == ()
    with pytest.raises(ValueError):
        G.parse_codes("4")


def _fake_midas(monkeypatch, calls, image):
    """Install stub midas modules so the runner's main() runs without MIDAS."""
    torch = pytest.importorskip("torch")

    def read_image(path, *, data_loc="exchange/data", skip_frame=0, im_trans=(),
                   return_mask=False, frame_reduce="mean"):
        calls.append(tuple(im_trans))
        a = image
        for c in im_trans:                     # 1 flip Y, 2 flip Z, 3 transpose
            a = a[:, ::-1] if c == 1 else a[::-1, :] if c == 2 else a.T
        a = np.ascontiguousarray(a, dtype=float)
        return (a, np.zeros(a.shape, bool)) if return_mask else a

    def spec_from_v1_paramstest(path):
        return types.SimpleNamespace(
            NrPixelsY=image.shape[1], NrPixelsZ=image.shape[0], pxY=200.0, pxZ=200.0,
            Lsd=torch.tensor(1e6, dtype=torch.float64),
            BC_y=torch.tensor(20.4, dtype=torch.float64),
            BC_z=torch.tensor(30.6, dtype=torch.float64),
            tx=torch.tensor(0.0), ty=torch.tensor(0.0), tz=torch.tensor(0.0),
            Wavelength=torch.tensor(0.17), TransOpt=[2, 2])   # must be IGNORED

    mods = {
        "midas_calibrate_v2": types.ModuleType("midas_calibrate_v2"),
        "midas_calibrate_v2.io": types.ModuleType("midas_calibrate_v2.io"),
        "midas_calibrate_v2.io.readers": types.ModuleType("midas_calibrate_v2.io.readers"),
        "midas_integrate_v2": types.ModuleType("midas_integrate_v2"),
        "midas_integrate_v2.compat": types.ModuleType("midas_integrate_v2.compat"),
        "midas_integrate_v2.compat.from_v1": types.ModuleType("midas_integrate_v2.compat.from_v1"),
        "midas_integrate_v2.forward": types.ModuleType("midas_integrate_v2.forward"),
        "midas_integrate_v2.forward.pixels": types.ModuleType("midas_integrate_v2.forward.pixels"),
    }
    mods["midas_calibrate_v2.io.readers"].read_image = read_image
    mods["midas_integrate_v2.compat.from_v1"].spec_from_v1_paramstest = spec_from_v1_paramstest
    mods["midas_integrate_v2.forward.pixels"].pixel_to_REta_from_spec = _midas_like_pixel_to_REta
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)


def test_runner_applies_im_trans_once_and_ignores_the_param_file_copy(tmp_path, monkeypatch):
    raw = np.arange(48 * 64, dtype=float).reshape(48, 64)
    (tmp_path / "f.tif").write_bytes(b"")
    (tmp_path / "p.txt").write_text("Wavelength 0.17\n")      # no lattice: no rings
    calls = []
    _fake_midas(monkeypatch, calls, raw)
    buf = io.StringIO()
    monkeypatch.setattr(G, "_REAL_STDOUT", buf)
    before = sys.stdout
    oriented = np.ascontiguousarray(raw[::-1, :], dtype=float)
    import hashlib
    sha = hashlib.sha256(oriented.tobytes(order="C")).hexdigest()
    rc = G.main(["--params", str(tmp_path / "p.txt"), "--image", str(tmp_path / "f.tif"),
                 "--im-trans", "2", "--expect-sha256", sha,
                 "--out-dir", str(tmp_path / "o")])
    out = json.loads(buf.getvalue())
    assert rc == 0 and out["status"] == "success"
    assert calls == [(2,)]                       # one read, one application
    assert out["frame_matches_calibration"] is True
    assert out["BC_y"] == pytest.approx(20.4) and out["BC_z"] == pytest.approx(30.6)
    with np.load(out["arrays"]) as z:
        assert np.array_equal(z["image"], oriented.astype("float32"))
        r, c = np.unravel_index(np.argmin(z["R_px"]), z["R_px"].shape)
        assert (r, c) == (31, 20)                # row = BC_z, col = BC_y
    assert sys.stdout is before                  # the stderr redirect does not leak


def test_runner_reports_midas_unavailable(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "midas_calibrate_v2", None)
    buf = io.StringIO()
    monkeypatch.setattr(G, "_REAL_STDOUT", buf)
    with pytest.raises(SystemExit):
        G.main(["--params", "p", "--image", "i", "--out-dir", str(tmp_path)])
    out = json.loads(buf.getvalue())
    assert out["midas_unavailable"] is True


# ── synthetic geometry stub (what the runner writes) ─────────────────────────
N = 256
SBCY, SBCZ = 120.4, 131.7


def _rings():
    # 2θ consistent with R at Lsd = 1 m, px = 200 µm
    return [{"two_theta_deg": round(math.degrees(math.atan(r * 200 / 1e6)), 4),
             "R_pred_px": r, "hkl": [1, 0, 0], "d_A": 1.0}
            for r in (30.0, 55.0, 80.0, 100.0)]


def _stub(ring_check, *, frame_matches=None, calls=None):
    def geometry(manifest, wd):
        if calls is not None:
            calls.append(manifest)
        rows, cols = np.indices((N, N))
        Rm = np.hypot(cols - SBCY, rows - SBCZ)
        img = 10.0 + sum(1000 * np.exp(-0.5 * ((Rm - r["R_pred_px"]) / 1.0) ** 2)
                         for r in _rings())
        p = Path(wd) / "geometry.npz"
        np.savez(p, image=img.astype("float32"), R_px=Rm.astype("float32"),
                 eta_deg=np.zeros_like(Rm, dtype="float32"), mask=np.zeros((N, N), bool))
        return {"status": "success", "arrays": str(p), "shape": [N, N],
                "BC_y": SBCY, "BC_z": SBCZ, "Lsd_um": 1e6, "px_um": 200.0,
                "im_trans_applied": [2], "frame_matches_calibration": frame_matches,
                "rings": _rings(), "ring_check": ring_check}
    return geometry


def _rc(median, per=None):
    per = per or {str(r["two_theta_deg"]): median for r in _rings()}
    return {"verdict": "PASS", "median_px": median, "p95_px": median, "max_px": median,
            "n_fits": 40, "n_cells_expected": 40, "n_rings_used": 4, "scale": 1.0,
            "per_ring_median_px": per, "reasons": []}


def _manifest(tmp_path, **gate):
    (tmp_path / "frame.tif").write_bytes(b"x")
    (tmp_path / "refined_MIDAS_params_v2.txt").write_text("BC 120.4 131.7\n")
    return {"tool": "midas_auto_calibrate", "status": "success",
            "image_file": str(tmp_path / "frame.tif"),
            "refined_param_file": str(tmp_path / "refined_MIDAS_params_v2.txt"),
            "im_trans_applied": [2], "gate": dict(gate),
            "calibrated_parameters": {"bc_y": BCY, "bc_x": BCZ, "lsd": 1e6},
            "convergence_metrics": {}}


# ── the guard ─────────────────────────────────────────────────────────────────
def test_guard_px_consistent_and_inconsistent():
    geo = {"rings": _rings(), "ring_check": _rc(0.02)}
    auth = {"kind": "px", "value": 0.013, "label": "gate.median_px"}
    assert C.check_consistency(auth, geo)["consistent"] is True
    bad = C.check_consistency(auth, {"rings": _rings(), "ring_check": _rc(3.0)})
    assert bad["consistent"] is False
    assert "0.013" in bad["text"] and "3" in bad["text"]          # both numbers
    assert bad["tolerance"] == pytest.approx(0.25)                # max(0.25, 10x)


def test_guard_strain_kind_uses_ring_radius():
    auth = {"kind": "uE", "value": 30.0, "label": "stage4_strain_uE_test"}
    # 0.002 px / ~65 px median ring ≈ 30 µε -> fine; 3 px ≈ 46000 µε -> not
    assert C.check_consistency(auth, {"rings": _rings(), "ring_check": _rc(0.002)})["consistent"]
    assert C.check_consistency(auth, {"rings": _rings(), "ring_check": _rc(3.0)})["consistent"] is False


def test_guard_frame_hash_mismatch_is_inconsistent():
    auth = {"kind": "px", "value": 0.013, "label": "gate.median_px"}
    out = C.check_consistency(auth, {"rings": _rings(), "ring_check": _rc(0.01),
                                     "frame_matches_calibration": False})
    assert out["consistent"] is False and "hash" in out["text"]


def test_authoritative_prefers_gate_median_px():
    m = {"gate": {"median_px": 0.013, "stage4_strain_uE_test": 50}}
    assert C.authoritative_ring_check(m)["kind"] == "px"
    m = {"gate": {"stage4_strain_uE_test": 50}}
    assert C.authoritative_ring_check(m) == {"kind": "uE", "value": 50.0,
                                             "label": "stage4_strain_uE_test"}
    assert C.authoritative_ring_check({}) is None


# ── end to end through build_report ──────────────────────────────────────────
def test_consistent_run_renders_overlay_and_labelled_residual(tmp_path):
    m = _manifest(tmp_path, median_px=0.013, verdict="PASS", passed=True)
    spec = R.build_report(m, run_dir=str(tmp_path), geometry=_stub(_rc(0.01)))
    keys = [p.key for p in spec.plates]
    assert "ring_overlay" in keys and "ring_residual" in keys
    assert "detector" not in keys            # no orientation-less raw plate as well
    res = next(p for p in spec.plates if p.key == "ring_residual")
    assert "recreated" in (res.title + res.subtitle).lower()
    assert any(f.tag == "consistency" and f.severity == "solid" for f in spec.findings)
    assert spec.verdict == "pass"


def test_inconsistent_run_withholds_plates_and_says_so_in_red(tmp_path):
    m = _manifest(tmp_path, median_px=0.013, verdict="PASS", passed=True)
    spec = R.build_report(m, run_dir=str(tmp_path), geometry=_stub(_rc(3.0)))
    keys = [p.key for p in spec.plates]
    assert "ring_overlay" not in keys and "ring_residual" not in keys
    f = next(f for f in spec.findings if f.tag == "consistency")
    assert f.severity == "bad" and "not shown" in f.title
    assert "0.013" in f.body and "3" in f.body
    assert spec.verdict == "look"
    html = R.render_html(spec)
    assert 'class="find bad"' in html


def test_midas_unavailable_skips_with_a_note_and_draws_no_circles(tmp_path):
    m = _manifest(tmp_path, median_px=0.013, verdict="PASS", passed=True)
    spec = R.build_report(m, run_dir=str(tmp_path),
                          geometry=lambda man, wd: {"status": "unavailable",
                                                    "why": "no midas here"})
    assert not any(p.key in ("ring_overlay", "ring_residual") for p in spec.plates)
    f = next(f for f in spec.findings if f.tag == "plates")
    assert "MIDAS geometry unavailable" in f.title and "no midas here" in f.body


def test_run_geometry_without_an_interpreter_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "geometry_interpreter", lambda: (None, "probed: none"))
    out = C.run_geometry(_manifest(tmp_path), str(tmp_path))
    assert out == {"status": "unavailable", "why": "probed: none"}


def test_run_geometry_passes_the_manifest_im_trans_once(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return types.SimpleNamespace(stdout=json.dumps({"status": "success"}),
                                     stderr="", returncode=0)
    monkeypatch.setattr(C.subprocess, "run", fake_run)
    m = _manifest(tmp_path)
    m["frame_selection"] = {"data_loc": "exchange/data", "skip_frame": 1,
                            "oriented_frame_sha256": "abc"}
    C.run_geometry(m, str(tmp_path), interpreter="/x/python")
    cmd = seen["cmd"]
    assert cmd.count("--im-trans") == 1 and cmd[cmd.index("--im-trans") + 1] == "2"
    assert cmd[cmd.index("--expect-sha256") + 1] == "abc"
    assert cmd[cmd.index("--skip-frame") + 1] == "1"


def test_beam_centre_tile_reads_column_then_row(tmp_path):
    spec = R.build_report(_manifest(tmp_path), with_plates=False)
    t = next(t for t in spec.tiles if t.key == "Beam centre")
    assert t.value == "1,002.46, 962.83" and "column" in t.sub and "row" in t.sub


# ── cake ─────────────────────────────────────────────────────────────────────
def _write_cake(path, wobble_px=0.0):
    h5py = pytest.importorskip("h5py")
    nR, nE = 200, 72
    Rb = np.arange(nR) + 0.5
    tth = np.degrees(np.arctan(Rb * 200 / 1e6))
    eta = -177.5 + 5 * np.arange(nE)
    I = np.full((nR, nE), 10.0)
    for r in (30.0, 55.0, 80.0, 100.0):
        shift = wobble_px * np.sin(np.radians(eta))
        I += 1000 * np.exp(-0.5 * ((Rb[:, None] - (r + shift[None, :])) / 1.2) ** 2)
    remap = np.stack([np.repeat(Rb[:, None], nE, 1), np.repeat(tth[:, None], nE, 1),
                      np.repeat(eta[None, :], nR, 0), np.ones((nR, nE))])
    with h5py.File(path, "w") as f:
        f["REtaMap"] = remap
        f["IntegrationResult/FrameNr_0"] = I


def test_straight_cake_is_shown(tmp_path):
    _write_cake(tmp_path / "frame.tif.caked.hdf", 0.0)
    m = _manifest(tmp_path, median_px=0.013, verdict="PASS", passed=True)
    spec = R.build_report(m, run_dir=str(tmp_path), geometry=_stub(_rc(0.01)))
    cake = next(p for p in spec.plates if p.key == "cake")
    assert "not re-integrated" in cake.subtitle


def test_wavy_cake_is_withheld(tmp_path):
    _write_cake(tmp_path / "frame.tif.caked.hdf", 3.0)
    m = _manifest(tmp_path, median_px=0.013, verdict="PASS", passed=True)
    spec = R.build_report(m, run_dir=str(tmp_path), geometry=_stub(_rc(0.01)))
    assert "cake" not in [p.key for p in spec.plates]
    f = next(f for f in spec.findings if f.title.startswith("Cake inconsistent"))
    assert f.severity == "bad" and "0.013" in f.body


# ── optional: the real MIDAS forward model, when this interpreter has it ──────
def test_real_midas_round_trip_bc_order_and_single_im_trans(tmp_path):
    """Synthesize a tilted, distorted LaB6 frame with MIDAS, store it flipped
    (ImTransOpt 2), and check the runner recovers it: BC at (row=BC_z,
    col=BC_y) and a sub-pixel recreated ring check. Omitting the transform must
    break the check -- proof it is applied, and applied once."""
    torch = pytest.importorskip("torch")
    pytest.importorskip("midas_integrate_v2")
    pytest.importorskip("midas_hkls")
    tifffile = pytest.importorskip("tifffile")
    import subprocess
    from midas_integrate_v2.compat.from_v1 import spec_from_v1_paramstest
    from midas_integrate_v2.forward.pixels import pixel_to_REta_from_spec
    n, bcy, bcz = 512, 251.37, 233.81
    par = tmp_path / "refined_MIDAS_params_v2.txt"
    par.write_text(f"NrPixelsY {n}\nNrPixelsZ {n}\npx 200\nLsd 400000\nBC {bcy} {bcz}\n"
                   "tx 0\nty 0.31\ntz -0.42\np0 0.0004\np2 0.0006\np3 30\n"
                   "RhoD 70000\nWavelength 0.172979\nSpaceGroup 221\n"
                   "LatticeConstant 4.15689 4.15689 4.15689 90 90 90\nImTransOpt 2\n")
    spec = spec_from_v1_paramstest(str(par))
    Y, Z = G.pixel_grid(n, n, torch)
    with torch.no_grad():
        Rm = pixel_to_REta_from_spec(Y, Z, spec).R_px.numpy()
    rings = G.ring_table(221, [4.15689] * 3 + [90.0] * 3, 0.172979)
    img = np.full((n, n), 50.0)
    for r in rings:
        rp = 4e5 * math.tan(math.radians(r["two_theta_deg"])) / 200
        img += 2000 * np.exp(-0.5 * ((Rm - rp) / 1.2) ** 2)
    tifffile.imwrite(str(tmp_path / "raw.tif"), img[::-1, :].astype("float32"))

    def run(codes):
        p = subprocess.run([sys.executable, str(G.__file__), "--params", str(par),
                            "--image", str(tmp_path / "raw.tif"), "--im-trans", codes,
                            "--out-dir", str(tmp_path / f"o{codes}")],
                           capture_output=True, text=True, timeout=300)
        return json.loads(p.stdout)
    good = run("2")
    assert good["status"] == "success"
    with np.load(good["arrays"]) as z:
        r, c = np.unravel_index(np.argmin(z["R_px"]), z["R_px"].shape)
    assert (r, c) == (round(bcz), round(bcy))
    assert good["ring_check"]["median_px"] < 0.05
    wrong = run("0")
    assert (wrong["ring_check"] or {}).get("median_px", 99) > 0.25 or \
        wrong["ring_check"]["verdict"] == "FAIL"


def test_cake_is_recreated_from_the_geometry_with_straight_rings():
    """No integrator output: the cake is re-binned from the frame with the refined
    geometry, and a ring at a fixed R is a straight line (wobble ~0)."""
    n = 600
    y, x = np.mgrid[0:n, 0:n].astype(float)
    R = np.hypot(x - n / 2, y - n / 2)
    eta = np.degrees(np.arctan2(y - n / 2, x - n / 2))
    img = 10 + 100 * np.exp(-0.5 * ((R - 200) / 1.5) ** 2)
    arrays = {"image": img, "R_px": R, "eta_deg": eta, "mask": np.zeros((n, n), bool)}
    cake = C.cake_from_arrays(arrays, {"Lsd_um": 1e6, "px_um": 150.0})
    assert cake is not None and "refined MIDAS geometry" in cake["source"]
    tth = float(np.degrees(np.arctan(200 * 150 / 1e6)))
    wob = C.cake_wobble_px(cake, [tth])
    assert wob["median_px"] is not None and wob["median_px"] < 0.1
    assert C.cake_from_arrays(dict(arrays, eta_deg=np.zeros_like(eta)),
                               {"Lsd_um": 1e6, "px_um": 150.0}) is None


def test_embedded_dark_is_found_from_the_manifest(tmp_path):
    img = tmp_path / "ceo2.h5"
    img.write_bytes(b"x")
    m = {"image_file": str(img), "dark_file": None,
         "notes": ["dark read from exchange/data_dark inside the image file"]}
    assert C._dark_inputs(m) == {"dark": str(img), "dark_loc": "exchange/data_dark"}
    m2 = {"image": str(img), "dark": f"{img}:exchange/data_dark"}
    assert C._dark_inputs(m2) == {"dark": str(img), "dark_loc": "exchange/data_dark"}
    assert C._dark_inputs({"image": str(img)})["dark"] is None
