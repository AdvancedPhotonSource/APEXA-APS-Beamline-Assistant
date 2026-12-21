"""Texture vs graininess around one Debye ring (apexa_phase_fractions.ring_texture)."""
import math

import numpy as np

import apexa_phase_fractions as PF

N = 800
R0, HW = 300.0, 3.0


def _grid():
    y, x = np.mgrid[0:N, 0:N].astype(float)
    dx, dy = x - N / 2, y - N / 2
    return np.hypot(dx, dy), np.degrees(np.arctan2(dy, dx))


def _ring(azimuthal, seed=0, noise=1.0):
    R, eta = _grid()
    rng = np.random.default_rng(seed)
    prof = np.exp(-0.5 * ((R - R0) / 1.2) ** 2)
    img = 100.0 + 50.0 * prof * azimuthal(eta) + rng.normal(0, noise, R.shape)
    return img, R, eta, np.ones_like(img, bool)


def _tex(img, R, eta, valid):
    return PF.ring_texture(img, R, eta, valid, R0, HW, pixel_sigma=1.0)


def test_uniform_ring_is_random_powder():
    t = _tex(*_ring(lambda e: np.ones_like(e)))
    assert t["texture_class"] == "uniform (random powder)"
    assert t["texture_strength"] < 0.05


def test_two_fold_texture_is_textured_with_maxima_at_eta_and_eta_plus_180():
    t = _tex(*_ring(lambda e: 1 + 0.5 * np.cos(np.radians(2 * e))))
    assert t["texture_class"] == "textured"
    assert t["friedel_corr"] > 0.9
    assert 0.3 < t["texture_strength"] < 0.45
    assert any(abs(m) < 10 for m in t["maxima_eta_deg"])
    assert any(abs(abs(m) - 180) < 10 for m in t["maxima_eta_deg"])


def test_random_spots_are_grainy_not_textured():
    rng = np.random.default_rng(3)
    centres = rng.uniform(-180, 180, 25)

    def spots(e):
        out = np.full_like(e, 0.05)
        for c in centres:
            d = (e - c + 180) % 360 - 180
            out += 8.0 * np.exp(-0.5 * (d / 0.8) ** 2)
        return out
    t = _tex(*_ring(spots))
    assert t["texture_class"].startswith("grainy")
    assert abs(t["friedel_corr"]) < 0.4


def test_ring_mostly_off_the_detector_is_not_measurable():
    img, R, eta, valid = _ring(lambda e: np.ones_like(e))
    valid &= eta > 0                                   # half the ring gone
    assert _tex(img, R, eta, valid)["texture_class"] == "not measurable"


def test_same_pattern_on_rings_of_two_phases_is_flagged():
    prof = [round(1 + 0.4 * math.cos(math.radians(2 * (-180 + (i + .5) * 5))), 4) for i in range(72)]
    mk = lambda ph, hkl, tth: {"phases": [ph], "two_theta_deg": tth,
                               "members": [{"phase": ph, "hkl": hkl}],
                               "texture": {"texture_strength": 0.3, "smooth_profile": prof}}
    pairs = PF.texture_correlations([mk("Fe", (1, 1, 0), 5.7), mk("NbC", (1, 1, 1), 4.6)])
    assert pairs and pairs[0]["corr"] > 0.99 and not pairs[0]["same_phase"]


def test_ring_ratio_against_random_powder():
    pr = [{"hkl": [(1, 1, 0)], "two_theta_deg": 5.7, "power": 1000.0, "sigma": 10.0, "R": 10.0,
           "significance": 100.0},
          {"hkl": [(2, 0, 0)], "two_theta_deg": 8.1, "power": 100.0, "sigma": 5.0, "R": 2.0,
           "significance": 20.0}]
    r = PF.ring_ratios(pr)[0]
    assert (r["I1"], r["I2"]) == ("110", "200")
    assert r["measured"] == 10.0 and r["random_powder"] == 5.0 and r["measured_over_random"] == 2.0


def test_azimuthal_outputs_write_csv_and_three_figure_formats(tmp_path):
    img, R, eta, valid = _ring(lambda e: 1 + 0.5 * np.cos(np.radians(2 * e)))
    t = PF.ring_texture(img, R, eta, valid, R0, HW, pixel_sigma=1.0)
    res = {"phases": [{"name": "Fe", "detected": True}],
           "rings": [{"power": 1e4, "sigma": 10.0, "phases": ["Fe"], "two_theta_deg": 5.7,
                      "members": [{"phase": "Fe", "hkl": (1, 1, 0)}], "texture": t}]}
    out = PF.write_azimuthal_outputs(res, str(tmp_path), "test")
    assert (tmp_path / "azimuthal_profiles.csv").read_text().count("\n") == 361
    for ext in ("pdf", "png", "svg"):
        assert (tmp_path / f"azimuthal_profiles.{ext}").stat().st_size > 0
    assert "<text" in (tmp_path / "azimuthal_profiles.svg").read_text()
    assert "figure_error" not in out


def test_embedded_dark_is_found_in_each_file(tmp_path):
    h5py = __import__("pytest").importorskip("h5py")
    f = tmp_path / "s.vrx.h5"
    with h5py.File(f, "w") as fh:
        fh["exchange/data"] = np.ones((2, 4, 4))
        fh["exchange/data_dark"] = np.full((2, 4, 4), 5.0)  # an all-zero dark is skipped
    assert PF.embedded_dark(str(f)) == "exchange/data_dark"
    assert PF.embedded_dark(str(f), "none") == ""
    assert PF.embedded_dark(str(f), "exchange/missing") == ""
    assert PF.embedded_dark(str(tmp_path / "x.tif")) == ""


def test_transform_comes_from_the_calibration_manifest(tmp_path):
    import json
    import apexa_pattern_classify as PC
    p = tmp_path / "refined_MIDAS_params_v2.txt"
    p.write_text("Lsd 1\nBC 1 1\nWavelength 0.2\npx 150\n")
    (tmp_path / "APEXA_calibration.json").write_text(json.dumps(
        {"refined_param_file": str(p), "im_trans_applied": [2]}))
    assert PC.calibration_transform(str(p)) == ["2"]


def test_nearby_rings_pick_the_strongest_and_number_the_others(tmp_path):
    img, R, eta, valid = _ring(lambda e: 1.0 + 0.6 * np.cos(np.radians(2 * e)))
    tex = _tex(img, R, eta, valid)

    def ring(tt, power, phase, hkl):
        return {"two_theta_deg": tt, "power": power, "sigma": 1.0, "texture": tex,
                "members": [{"phase": phase, "hkl": hkl}], "contributions": {phase: 1.0}}

    rings = [ring(3.00, 100.0, "Fe", (1, 1, 0)), ring(3.20, 20.0, "TiC", (2, 0, 0)),
             ring(5.00, 50.0, "TiC", (1, 1, 1)), ring(3.10, 2.0, "M23C6", (5, 1, 1))]
    cl = PF.ring_clusters(rings)
    # 3.00 and 3.20 are 0.2 deg apart, one neighbourhood; the 3.10 ring is below 3 sigma
    assert [c["strongest"]["two_theta_deg"] for c in cl] == [3.0, 5.0]
    near = cl[0]["others"]
    assert len(near) == 1 and near[0]["ring"].startswith("TiC 200")
    assert abs(near[0]["relative_to_strongest"] - 0.2) < 1e-9
    assert cl[0]["strongest"]["texture_index"] > 1.5
    out = PF.write_ring_clusters({"ring_clusters": cl}, str(tmp_path), title="t")
    assert "figure_error" not in out
    for k in ("csv", "figure_png", "figure_pdf", "figure_svg"):
        assert (tmp_path / out[k].split("/")[-1]).exists()
    assert len((tmp_path / "ring_clusters.csv").read_text().strip().splitlines()) == 4


def _h5_at(path, detx, detz):
    import h5py
    with h5py.File(path, "w") as h:
        h["exchange/data"] = np.zeros((1, 8, 8), "float32")
        h["instrument/DMS/DetX"] = [detx]
        h["instrument/DMS/DetZ"] = [detz]
        h["instrument/DMS/DetBSX"] = [5.0]          # beamstop: not a detector position


def _calibration(tmp_path, cal_image):
    import json
    cdir = tmp_path / "cal"
    cdir.mkdir()
    par = cdir / "refined_MIDAS_params_v2.txt"
    par.write_text("Lsd 1000000\n")
    (cdir / "APEXA_calibration.json").write_text(json.dumps(
        {"image_file": str(cal_image), "refined_param_file": str(par)}))
    return str(par)


def test_detector_position_guard(tmp_path):
    import apexa_pattern_classify as C
    _h5_at(tmp_path / "ceo2.h5", 0.0, 1100.0)
    _h5_at(tmp_path / "same.h5", 0.0, 1100.0001)
    _h5_at(tmp_path / "pdf.h5", -205.0, 570.0)
    par = _calibration(tmp_path, tmp_path / "ceo2.h5")
    assert C.detector_position(str(tmp_path / "pdf.h5")) == {
        "instrument/DMS/DetX": -205.0, "instrument/DMS/DetZ": 570.0}
    assert C.check_detector_position(str(tmp_path / "same.h5"), par)["status"] == "ok"
    bad = C.check_detector_position(str(tmp_path / "pdf.h5"), par)
    assert bad["status"] == "mismatch" and {d["key"].split("/")[-1] for d in bad["differences"]} == {"DetX", "DetZ"}
    assert "calibrate" in bad["message"]
    # no manifest naming the file -> not checked, never a refusal
    other = tmp_path / "other_params.txt"
    other.write_text("Lsd 1\n")
    assert C.check_detector_position(str(tmp_path / "pdf.h5"), str(other))["status"] == "not_checked"
    # the fraction batch refuses the moved file and runs nothing for it
    out = PF.run_on_files([str(tmp_path / "pdf.h5")], par, str(tmp_path / "out"), phases="")
    r = out["files"][0]
    assert r["status"] == "error" and r["nothing_was_run"] and r["detector_position"]["status"] == "mismatch"


def test_summary_heatmap(tmp_path):
    files = [
        {"image_file": "/d/s1.h5", "phases": [
            {"name": "Fe", "detected": True, "volume_fraction": 0.95, "volume_fraction_sigma": 0.01,
             "texture_index": 1.2, "texture": {"summary": "uniform (random powder)"}},
            {"name": "TiC", "detected": True, "volume_fraction": 0.005, "volume_fraction_sigma": 0.001,
             "texture_index": 2.5},
            {"name": "NbN", "detected": False, "volume_fraction_upper_3sigma": 0.002}]},
        {"image_file": "/d/s2.h5", "status": "error", "error": "moved",
         "detector_position": {"status": "mismatch"}}]
    out = PF.write_summary_heatmap(files, str(tmp_path))
    assert "figure_error" not in out
    for k in ("figure_png", "figure_pdf", "figure_svg", "csv"):
        assert (tmp_path / out[k].split("/")[-1]).exists()
    lines = (tmp_path / "summary_heatmap.csv").read_text().strip().splitlines()
    assert len(lines) == 1 + 2 * 3 and lines[1].startswith("s1,Fe,")
    page = PF.write_html_report(files, str(tmp_path), heatmap=out)
    assert "summary heatmap" in open(page).read()


def test_transform_source_and_mask(tmp_path):
    import tifffile
    import apexa_pattern_classify as C
    par = tmp_path / "copy_of_calibration.txt"
    par.write_text("Lsd 1000000\n")
    codes, src = C.calibration_transform_source(str(par))
    assert codes == [] and src == ""
    par.write_text("Lsd 1000000\nImTransOpt 2\n")
    assert C.calibration_transform_source(str(par)) == (["2"], "parameter file")
    m = np.zeros((4, 5), "uint8")
    m[1, 2] = 1
    tifffile.imwrite(tmp_path / "m.tif", m)
    got = C.read_mask(str(tmp_path / "m.tif"), (4, 5))
    assert got.dtype == bool and got.sum() == 1 and got[1, 2]
    import pytest
    with pytest.raises(ValueError):
        C.read_mask(str(tmp_path / "m.tif"), (5, 4))


def test_window_is_measured_peak_plus_minus_fwhm_and_ti_is_max_over_min():
    # ring at R0 with sigma 1.2 px (FWHM 2.83) and a two-fold texture 1 +/- 0.6
    img, R, eta, valid = _ring(lambda e: 1.0 + 0.6 * np.cos(np.radians(2 * e)))
    w = PF.peak_window(img, R, valid, R0 + 1.5, 4.0)          # start off-centre
    assert w["measured"] and abs(w["centre_px"] - R0) < 0.3
    assert abs(w["fwhm_px"] - 2.355 * 1.2) < 0.4
    t = PF.ring_texture(img, R, eta, valid, R0 + 1.5, 4.0, pixel_sigma=1.0)
    assert t["window"]["fwhm_px"] is not None and abs(t["window"]["centre_px"] - R0) < 0.3
    # raw 1-degree bins (no smoothing, the default): 1 +/- 0.6 cos(2 eta) gives
    # I2/I1 near 1.6/0.4 = 4, a little above it from bin noise
    assert 3.5 < t["texture_index"] < 6.5
    assert abs(t["I1_integrated"] - t["I1_1deg"]) < 1e-6 * abs(t["I1_1deg"]) + 1e-9
    assert abs(t["I2_eta_deg"]) < 10 or abs(abs(t["I2_eta_deg"]) - 180) < 10


def test_optional_running_average_is_closer_to_the_smooth_ratio(monkeypatch):
    img, R, eta, valid = _ring(lambda e: 1.0 + 0.6 * np.cos(np.radians(2 * e)))
    monkeypatch.setattr(PF, "TI_AVERAGE_DEG", 10.0)
    t = PF.ring_texture(img, R, eta, valid, R0, 4.0, pixel_sigma=1.0)
    assert 3.3 < t["texture_index"] < 4.3


def test_texture_at_chosen_two_theta_counts_every_peak_in_the_band(tmp_path):
    img, R, eta, valid = _ring(lambda e: 1.0 + 0.6 * np.cos(np.radians(2 * e)))
    lsd, px = 1.0e6, 150.0
    tth0 = np.degrees(np.arctan(R0 * px / lsd))
    res = {"texture_peaks": [{"two_theta_deg": round(float(tth0), 4), "centre_px": R0,
                              "fwhm_px": 2.8, "height": 50.0,
                              "assigned": [{"phase": "A", "hkl": "110"}]}]}
    rows = PF.texture_at_two_theta(img, R, eta, valid, f"{tth0:.4f}", lsd_um=lsd, px_um=px,
                                   half_width_deg=0.05, res=res)
    assert len(rows) == 1 and rows[0]["phase"] == "A"
    assert rows[0]["window"]["rule"].startswith("chosen 2theta")
    assert abs(rows[0]["window"]["centre_px"] - R0) < 0.5      # not moved to the peak fit
    assert rows[0]["nearby"][0]["ring"].startswith("A 110")
    assert 3.5 < rows[0]["texture_index"] < 6.5
    out = PF.write_texture_figure(res, str(tmp_path), rows=rows, stem="texture_selected")
    assert "figure_error" not in out, out.get("figure_traceback")
    for k in ("csv", "bins_csv", "figure_png", "figure_svg"):
        assert (tmp_path / out[k].split("/")[-1]).exists()
    assert PF.parse_two_theta_list("5.7, 8.1 9.9") == [5.7, 8.1, 9.9]


def test_texture_figure_from_measured_peaks(tmp_path):
    img, R, eta, valid = _ring(lambda e: 1.0 + 0.6 * np.cos(np.radians(2 * e)))
    t = PF.ring_texture(img, R, eta, valid, R0, 4.0, pixel_sigma=1.0)
    res = {"phase_ids": ["A"], "texture_peaks": [
        {"two_theta_deg": 5.0, "centre_px": R0, "fwhm_px": 2.8, "height": 50.0,
         "assigned": [{"phase": "A", "hkl": "110", "lattice_offset_percent": 0.1}], "texture": t},
        {"two_theta_deg": 5.2, "centre_px": R0 + 20, "fwhm_px": 2.8, "height": 5.0,
         "assigned": [], "texture": t}]}
    rows = PF.texture_rings(res)
    assert [r["phase"] for r in rows] == ["A", "?"]
    assert rows[0]["nearby"][0]["ring"].startswith("unidentified")
    out = PF.write_texture_figure(res, str(tmp_path), title="t")
    assert "figure_error" not in out, out.get("figure_traceback")
    for k in ("figure_png", "figure_pdf", "figure_svg", "csv"):
        assert (tmp_path / out[k].split("/")[-1]).exists()
