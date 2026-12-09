"""Calibrant lineout postcondition (apexa_integration_check).

Incident (1-ID, Dec 2026, GE5, LaB6): an excellent calibration was followed by a
FLAT integrated lineout (throwaway frame integrated) that nothing flagged; the
agent then peak-fitted it and reported fits railed at their window edges as
"offsets". These tests pin that a flat lineout is NO_SIGNAL (not an offset),
that railed fits are UNRELIABLE (not measurements), and that the check reaches
the midas_integrate_2d_to_1d payload. Synthetic data only; no MIDAS, no network.
"""
import asyncio
import json
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import apexa_integration_check as C  # noqa: E402

WL, A, SG, LSD, PX = 0.238449, 4.156826, 221, 754026.0, 200.0
X = np.arange(2.0, 20.0, 0.004)


@pytest.fixture
def params(tmp_path):
    p = tmp_path / "refined_MIDAS_params_LaB6.txt"
    p.write_text(f"Wavelength {WL}\nLatticeConstant {A} {A} {A} 90 90 90\n"
                 f"SpaceGroup {SG}\nLsd {LSD}\npx {PX}\nBC 1024 1024\n"
                 "RBinSize 0.25\nEtaBinSize 5\n")
    return p


def _lineout(tmp_path, shift=0.0, peaks=True, seed=0, name="LaB6_lineout.xy"):
    rng = np.random.default_rng(seed)
    y = 2500.0 + 10.0 * (X - 2.0)
    if peaks:
        for r in C.predicted_rings(WL, A, SG, 20.0):
            y = y + 3000.0 / np.sqrt(r["N"]) * C._pseudo_voigt(
                X, r["two_theta_deg"] + shift, 0.02, 0.3)
    y = rng.poisson(y).astype(float)
    f = tmp_path / name
    np.savetxt(f, np.c_[X, y], header="2theta_deg  intensity")
    return f


# ── ring prediction ────────────────────────────────────────────────────────
def test_lab6_first_ring_and_primitive_has_all_n():
    rings = C.predicted_rings(WL, A, SG, 20.0)
    assert rings[0]["hkl"] == "100"
    d = A
    assert rings[0]["two_theta_deg"] == pytest.approx(
        2 * np.degrees(np.arcsin(WL / (2 * d))), abs=1e-9)
    ns = [r["N"] for r in rings]
    assert ns[:6] == [1, 2, 3, 4, 5, 6]
    assert 7 not in ns                       # not a sum of three squares


@pytest.mark.parametrize("sg,first", [(225, [3, 4, 8, 11, 12]),
                                      (227, [3, 8, 11, 16, 19]),
                                      (229, [2, 4, 6, 8, 10])])
def test_cubic_extinctions(sg, first):
    ns = [r["N"] for r in C.predicted_rings(0.2, 5.0, sg, 30.0)]
    assert ns[:5] == first


# ── verdicts ───────────────────────────────────────────────────────────────
def test_peaks_at_prediction_pass(tmp_path, params):
    r = C.check_calibrant_lineout(str(_lineout(tmp_path)), str(params))
    assert r["verdict"] == "PASS", r["message"]
    assert r["rings_checked"] >= 20
    assert r["rings_with_signal"] == r["rings_checked"]
    assert r["rings_edge_railed"] == 0
    assert r["median_abs_offset_px"] < 0.25


def test_flat_lineout_is_no_signal_not_offset(tmp_path, params):
    r = C.check_calibrant_lineout(str(_lineout(tmp_path, peaks=False)), str(params))
    assert r["verdict"] == "NO_SIGNAL"
    assert r["median_abs_offset_px"] is None     # no offset is reported
    assert r["rings_fitted"] == 0
    msg = r["message"].lower()
    assert "not a geometry error" in msg
    assert "frame" in msg and "dark" in msg and "data location" in msg


def test_shifted_peaks_offset(tmp_path, params):
    r = C.check_calibrant_lineout(str(_lineout(tmp_path, shift=0.05)), str(params))
    assert r["verdict"] == "OFFSET", r["message"]
    # 0.05 deg near 2theta ~5-20 deg at Lsd 754 mm, 200 um pixels is ~3.3-3.6 px
    assert 2.5 < r["median_abs_offset_px"] < 4.5
    assert all(p["offset_deg"] == pytest.approx(0.05, abs=0.005)
               for p in r["per_ring"] if p["fitted"])


def test_window_forcing_edge_railing_is_unreliable(tmp_path, params):
    # Peaks 0.08 deg off in 0.1 deg half-windows: every centre lands in the
    # outer quarter -- the incident's "offset == window half-width" pattern.
    r = C.check_calibrant_lineout(str(_lineout(tmp_path, shift=0.08)), str(params),
                                  window_halfwidth_deg=0.1)
    assert r["verdict"] == "UNRELIABLE"
    assert r["rings_edge_railed"] > r["rings_fitted"] // 2
    assert all(p["edge_railed"] for p in r["per_ring"] if p["fitted"])
    assert "not offset measurements" in r["message"]


def test_param_file_without_lattice_not_checked(tmp_path):
    p = tmp_path / "p.txt"
    p.write_text("Wavelength 0.2\nLsd 1000000\npx 200\n")
    r = C.check_calibrant_lineout(str(_lineout(tmp_path)), str(p))
    assert r["verdict"] == "NOT_CHECKED"
    assert not C.has_calibrant_lattice(p)


def test_never_raises_on_bad_input(tmp_path, params):
    r = C.check_calibrant_lineout(str(tmp_path / "missing.xy"), str(params))
    assert r["verdict"] == "ERROR"


# ── server wiring ──────────────────────────────────────────────────────────
@pytest.fixture
def M():
    import midas_comprehensive_server as M
    return M


def test_calibrant_name_is_token_bounded(M):
    assert M._calibrant_in_name("/d/LaB6_000012.ge5") == "LaB6"
    assert M._calibrant_in_name("CeO2_61keV.tif") == "CeO2"
    assert M._calibrant_in_name("Si640_001.tif") == "Si"
    assert M._calibrant_in_name("tension_sample_001.tif") is None
    assert M._calibrant_in_name("Aug_scan.tif") is None


def _patch_native(monkeypatch, tmp_path, lineout_src):
    import apexa_midas_native as nat

    def fake_native(image_file, calibration_file, result_folder, **kw):
        out = tmp_path / "integration"
        out.mkdir(exist_ok=True)
        dst = out / (os.path.basename(image_file) + ".analysis.MIDAS_lineout.xy")
        dst.write_text(open(lineout_src).read())
        return {"tool": "midas_integrate_2d_to_1d", "status": "success",
                "lineout_xy": str(dst), "message": "Integration complete."}

    monkeypatch.delenv("APEXA_USE_NATIVE_MIDAS", raising=False)
    monkeypatch.setattr(nat, "native_integrate_2d_to_1d", fake_native)


def _integrate(M, tmp_path, params, image_name):
    img = tmp_path / image_name
    img.write_bytes(b"\0")
    return json.loads(asyncio.run(M.midas_integrate_2d_to_1d(
        image_file=str(img), calibration_file=str(params),
        result_folder=str(tmp_path / "integration"))))


def test_explicit_native_override_reaches_engine(M, monkeypatch, tmp_path, params):
    import apexa_midas_native as native
    seen = {}
    def run(**kwargs):
        seen.update(kwargs)
        return {"status": "success", "engine": "native"}
    monkeypatch.delenv("APEXA_USE_NATIVE_MIDAS", raising=False)
    monkeypatch.setattr(native, "native_integrate_2d_to_1d", run)
    image = tmp_path / "image.tif"
    image.write_bytes(b"fixture")
    result = json.loads(asyncio.run(M.midas_integrate_2d_to_1d(
        str(image), str(params), result_folder=str(tmp_path / "out"), force_native=True)))
    assert result["status"] == "success" and seen["force_native"] is True


def test_explicit_native_failure_does_not_switch_engines(M, monkeypatch, tmp_path, params):
    import apexa_midas_native as native
    def run(**kwargs):
        raise ValueError("invalid geometry fixture")
    monkeypatch.delenv("APEXA_USE_NATIVE_MIDAS", raising=False)
    monkeypatch.setattr(native, "native_integrate_2d_to_1d", run)
    image = tmp_path / "image.tif"
    image.write_bytes(b"fixture")
    result = json.loads(asyncio.run(M.midas_integrate_2d_to_1d(
        str(image), str(params), result_folder=str(tmp_path / "out"), force_native=True)))
    assert result["status"] == "error" and result["engine"] == "native"
    assert "invalid geometry fixture" in result["error"]


def test_native_package_in_separate_solver_environment(M, monkeypatch, tmp_path, params):
    import apexa_midas_native as native
    from types import SimpleNamespace
    seen = {}
    def missing(**kwargs):
        raise native.MidasEngineUnavailable("midas_integrate", "missing in MCP environment")
    async def worker(command, **kwargs):
        seen.update(command=command, **kwargs)
        return SimpleNamespace(returncode=0, stdout=json.dumps(
            {"status": "success", "engine": "native", "interpreter": "/solver/bin/python"}))
    monkeypatch.delenv("APEXA_USE_NATIVE_MIDAS", raising=False)
    monkeypatch.setenv("APEXA_MIDAS_PYTHON", "/solver/bin/python")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/incompatible/native/libraries")
    monkeypatch.setattr(native, "native_integrate_2d_to_1d", missing)
    monkeypatch.setattr(M, "run_subprocess", worker)
    image = tmp_path / "image.tif"
    image.write_bytes(b"fixture")
    result = json.loads(asyncio.run(M.midas_integrate_2d_to_1d(
        str(image), str(params), result_folder=str(tmp_path / "out"), n_cpus=3, force_native=True)))
    assert result["interpreter"] == seen["command"][0] == "/solver/bin/python"
    request = json.loads(seen["input"])
    assert request["force_native"] is True and request["calibration_file"] == str(params)
    assert seen["env"]["OMP_NUM_THREADS"] == "3" and "LD_LIBRARY_PATH" not in seen["env"]


def test_flat_calibrant_integration_payload_is_warning(M, monkeypatch, tmp_path, params):
    _patch_native(monkeypatch, tmp_path, _lineout(tmp_path, peaks=False, name="src.xy"))
    d = _integrate(M, tmp_path, params, "LaB6_000001.ge5")
    assert d["postcondition"]["verdict"] == "NO_SIGNAL"
    assert d["status"] == "warning"
    assert d["message"].startswith("POSTCONDITION NO_SIGNAL")


def test_good_calibrant_integration_payload_passes(M, monkeypatch, tmp_path, params):
    _patch_native(monkeypatch, tmp_path, _lineout(tmp_path, name="src.xy"))
    d = _integrate(M, tmp_path, params, "LaB6_000001.ge5")
    assert d["postcondition"]["verdict"] == "PASS"
    assert d["status"] == "success"


def test_sample_integration_has_no_postcondition(M, monkeypatch, tmp_path, params):
    _patch_native(monkeypatch, tmp_path, _lineout(tmp_path, peaks=False, name="src.xy"))
    d = _integrate(M, tmp_path, params, "steel_000001.ge5")
    assert "postcondition" not in d
    assert d["status"] == "success"


def test_postcondition_fails_open(M, monkeypatch, tmp_path, params):
    import apexa_integration_check as ic
    _patch_native(monkeypatch, tmp_path, _lineout(tmp_path, name="src.xy"))

    def boom(*a, **k):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(ic, "check_calibrant_lineout", boom)
    d = _integrate(M, tmp_path, params, "LaB6_000001.ge5")
    assert d["status"] == "success"
    assert d["postcondition"]["verdict"] == "ERROR"
    assert "postcondition_note" in d


def test_verify_calibrant_integration_tool(M, tmp_path, params):
    f = _lineout(tmp_path, peaks=False)
    d = json.loads(asyncio.run(M.verify_calibrant_integration(str(f), str(params))))
    assert d["tool"] == "verify_calibrant_integration"
    assert d["verdict"] == "NO_SIGNAL" and d["status"] == "warning"
    import skill_registry
    assert skill_registry.SKILL_FOR_TOOL["verify_calibrant_integration"] == "midas-integrate"
