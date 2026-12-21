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
        fh["exchange/data_dark"] = np.zeros((2, 4, 4))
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
