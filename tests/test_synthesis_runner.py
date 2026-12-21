"""Tests for _synthesis_runner.py (in-situ synthesis XRD).

Pure pieces (control-step port, replay, JMAK, residual metrics) import only numpy/scipy
and run in APEXA's own .venv. The HDF5 round trip needs pandas+tables, which live in the
synthesis env, so it runs the real runner CLI under APEXA_SYNTH_PYTHON and is skipped
where that env is absent. Fixtures are generated here — never the collaborator's data.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import _synthesis_runner as R  # noqa: E402

SYNTH_PY = os.environ.get("APEXA_SYNTH_PYTHON",
                          str(Path.home() / ".apexa" / "envs" / "synth" / "bin" / "python"))


# ── control step: faithful port of XRD_control.control_step_box ─────────────────
def test_control_step_quiet_trajectory_strides_to_max():
    x = np.arange(0, 60, 10.0)                 # 6 scans, flat scores
    scores = np.tile([0.3, -0.1], (6, 1))
    d, *_ = R.control_step_box(x, scores, nt=6, box=5, change=2, dmin=2, dmax=20)
    assert d == 20.0                           # nothing changes → dmax


def test_control_step_is_first_grid_point_over_threshold():
    x = np.arange(0, 60, 10.0)
    scores = np.column_stack([np.linspace(0, 1, 6) ** 2, np.linspace(1, 0, 6)])
    for change in (2, 50):
        d, _, _, _, D, ds = R.control_step_box(x, scores, nt=6, box=5, change=change,
                                               dmin=2, dmax=20)
        first = ds[np.flatnonzero(D >= 0.01 * change)[0]]
        assert d == pytest.approx(max(first, 2))
    # his setting (2%) on a steep trajectory: the first nonzero grid point, 20/5 = 4
    d2, *_ = R.control_step_box(x, scores, nt=6, box=5, change=2, dmin=2, dmax=20)
    assert d2 == pytest.approx(4.0)


def test_control_step_grid_quirk_is_faithful():
    # his :202 overwrites n with len(scores): the step is quantised to dmax/(n-1)
    x = np.arange(0, 70, 10.0)
    scores = np.column_stack([np.linspace(0, 0.05, 7), np.zeros(7)])
    d, _, xs, _, _, ds = R.control_step_box(x, scores, nt=7, box=5, change=2, dmin=2, dmax=20)
    assert len(ds) == 7 and ds[1] == pytest.approx(20 / 6)
    d2, _, _, _, _, ds2 = R.control_step_box(x, scores, nt=7, box=5, change=2, dmin=2,
                                             dmax=20, grid=101)
    assert len(ds2) == 101                     # opt-in fixed grid


def test_control_step_never_below_dmin():
    x = np.arange(0, 60, 10.0)
    scores = np.column_stack([np.linspace(0, 10, 6) ** 3, np.zeros(6)])
    d, *_ = R.control_step_box(x, scores, nt=6, box=5, change=0.001, dmin=2, dmax=20)
    assert d >= 2


def test_replay_shape_and_leading_nans():
    rng = np.random.default_rng(0)
    X = rng.random((12, 50)) + np.linspace(0, 1, 12)[:, None]
    x = np.linspace(100, 320, 12)
    out = R.replay_control(X, x, box=5, change=2, dmin=2, dmax=20)
    assert len(out["steps"]) == 12
    assert out["steps"][:5] == [None] * 5
    assert all(2 <= s <= 20 for s in out["steps"][5:])
    assert out["last"]["x_next"] == pytest.approx(x[-1] + out["steps"][-1])


def test_replay_too_short():
    out = R.replay_control(np.ones((3, 10)), [1, 2, 3], box=5)
    assert out.get("too_short") is True


def test_svd_unit_scores_are_unit_norm():
    rng = np.random.default_rng(1)
    U = R.svd_unit_scores(rng.random((9, 40)), 2)
    assert U.shape == (9, 2)
    assert np.allclose(np.linalg.norm(U, axis=0), 1.0)


def test_smart_norm_divides_by_largest_magnitude():
    v = R.smart_norm(np.array([0.2, -4.0, 1.0]))
    assert v[1] == 1.0 and v[0] == pytest.approx(-0.05)


# ── JMAK kinetics ──────────────────────────────────────────────────────────────
def test_jmak_recovers_known_parameters():
    t = np.linspace(0, 5400, 30)               # 15 °C per 3 min ramp
    T_C = 465 + t / 180 * 15
    T_K = T_C + 273.15
    Tref = T_K.mean()
    lnk, Ea, n = np.log(4e-4), 60.0, 3.0
    frac = 0.17 * R.jmak_model(t, T_K, lnk, Ea, n, Tref)
    out = R.jmak_fit(t, T_C, frac, n_norm=1)
    assert out["status"] == "success" and out["rms_residual"] < 1e-5
    assert out["Ea_kJ_mol"] == pytest.approx(Ea, rel=2e-2)
    assert out["n"] == pytest.approx(n, rel=2e-2)
    fixed = R.jmak_fit(t, T_C, frac, n_fixed=3.0, n_norm=1)
    assert fixed["Ea_kJ_mol"] == pytest.approx(Ea, rel=2e-2) and fixed["n_fixed"] is True


def test_jmak_normalises_by_plateau_not_edge_outlier():
    t = np.linspace(0, 3000, 12)
    f = np.array([0.235] + [0.17] * 11)        # Sample16-like edge outlier
    out = R.jmak_fit(t, 470 + t / 60, f, n_fixed=2.0)
    assert out["normalisation"]["reference"] == pytest.approx(0.17)


# The collaborator's published Igor fit (crystals.pxp, Sample16 phase 1): his stored
# parameters WA and his fitted wave f1 at his temperatures. The recovered form must
# reproduce his curve — this pins `shkrob_avrami` to his `fit_alpha`.
_HIS_T = [479.9317, 494.1702, 509.2552, 523.4118, 537.5287, 552.4844, 566.5194, 581.388,
          595.341, 609.2543, 623.1278, 637.8249, 651.6165, 665.3684, 679.9362, 693.6061,
          701.278]
_HIS_F1 = [1.0, 0.9998, 0.9981, 0.9931, 0.9823, 0.9609, 0.9275, 0.8738, 0.8029, 0.7112,
           0.6008, 0.4698, 0.3445, 0.2296, 0.1313, 0.067, 0.0427]


def test_shkrob_form_reproduces_his_igor_curve():
    # Fitting the recovered form to his own fitted curve must give back his parameters.
    # (Forward evaluation at his WA agrees only to ~1e-3: his coefficients were single
    # precision and Igor's R / 0 °C offset live in the unshared .ipf; on his
    # full-precision wave the inverse fit is exact to rms 3e-7.)
    out = R.jmak_fit(None, np.array(_HIS_T), np.array(_HIS_F1), model="shkrob",
                     n_fixed=3.0, n_norm=1)
    assert out["rms_residual"] < 1e-4                    # his wave is printed to 4 d.p.
    assert out["Ea_kJ_mol"] == pytest.approx(25.094, rel=1e-2)
    assert out["A"] == pytest.approx(0.21524, rel=3e-2)


def test_shkrob_fit_converges_below_a_stalled_start():
    T = np.array(_HIS_T)
    truth = R.shkrob_avrami(T, np.log(1.6), 40.0, 3.0)
    out = R.jmak_fit(None, T, 0.15 * truth, model="shkrob", n_fixed=3.0, n_norm=1)
    assert out["status"] == "success" and out["rms_residual"] < 1e-6
    assert out["Ea_kJ_mol"] == pytest.approx(40.0, rel=1e-2)
    assert min(p["chi2"] for p in out["chi2_profile_Ea"]) >= out["chi2"] - 1e-12


def test_scheme_alpha_matches_his_fraction2alpha():
    # Avrami kinetics.ipf: alpha2 = x2/(n1+n2-x1) for (1) -> (2) + 2(3)
    T = np.array(_HIS_T)
    x1 = np.linspace(4.5e-4, 1e-5, len(T))
    x2 = np.linspace(5.0e-3, 8e-4, len(T))
    out = R.jmak_fit(None, T, x2, model="shkrob", n_fixed=1.5, parent=x1)
    assert np.allclose(out["alpha"], x2 / (x1[0] + x2[0] - x1))
    assert "scheme" in out["normalisation"]


def test_jmak_needs_points():
    assert R.jmak_fit([0, 1, 2], [400, 410, 420], [1, .9, .8])["status"] == "error"


def test_residual_metrics_perfect_and_bad():
    X = np.abs(np.random.default_rng(2).random((4, 30))) + 1
    assert np.allclose(R.residual_metrics(X, X)["Rp"], 0)
    assert np.allclose(R.residual_metrics(X, np.zeros_like(X))["Rp"], 1)


def test_cif_shim_resolves_case_insensitively(tmp_path):
    (tmp_path / "variants").mkdir()
    (tmp_path / "variants" / "nfpp.cif").write_text("data_x\n")
    (tmp_path / "NaFePO4.Cif").write_text("data_y\n")
    shim = tmp_path / "shim"
    shim.mkdir()
    found = R._cif_shim(tmp_path, ["NFPP", "NaFePO4"], shim)
    assert (shim / "NFPP.CIF").resolve() == (tmp_path / "variants" / "nfpp.cif").resolve()
    assert set(found) == {"NFPP", "NaFePO4"}
    with pytest.raises(FileNotFoundError):
        R._cif_shim(tmp_path, ["Missing"], shim)


# ── runner CLI round trip on a synthetic processed_*.h5 (synth env only) ───────
_MAKE_H5 = r"""
import sys, h5py, numpy as np, pandas as pd
f = sys.argv[1]
d = np.linspace(2.0, 6.0, 400)
T = np.linspace(40, 700, 12)
peaks = lambda c, w: np.exp(-0.5 * ((d - c) / w) ** 2)
with h5py.File(f, "w") as g:
    g.attrs["lambda"] = 1.54059
    g.create_dataset("d", data=d)
    g.create_dataset("t2", data=np.rad2deg(2 * np.arcsin(1.54059 / (2 * d))))
    for i, t in enumerate(T):
        a = 1 - i / 11
        y = 100 * a * peaks(3.0, .02) + 100 * (1 - a) * peaks(4.5, .02) + 2
        g.create_group(f"scan{i}").create_dataset("y", data=y)
pd.DataFrame({"t": np.arange(12) * 180.0, "TC": T}).to_hdf(f, key="table", mode="a")
"""


@pytest.mark.skipif(not Path(SYNTH_PY).exists(), reason="APEXA_SYNTH_PYTHON env not present")
def test_runner_cli_inspect_pca_recommend(tmp_path):
    h5 = tmp_path / "processed_Synthetic.h5"
    subprocess.run([SYNTH_PY, "-I", "-c", _MAKE_H5, str(h5)], check=True)

    def run(*args):
        p = subprocess.run([SYNTH_PY, "-I", str(ROOT / "_synthesis_runner.py"), *args],
                           capture_output=True, text=True, timeout=120)
        line = [l for l in p.stdout.splitlines() if l.startswith("{")][-1]
        return json.loads(line)

    ins = run("inspect", "--h5", str(h5), "--output-dir", str(tmp_path))
    assert ins["status"] == "success" and ins["n_scans"] == 12 and ins["sample"] == "Synthetic"
    assert max(ins["n_peaks"]) >= 1
    pca = run("pca", "--h5", str(h5), "--output-dir", str(tmp_path), "--n-pcs", "2")
    assert pca["status"] == "success" and len(pca["scores"]) == 2
    rec = run("recommend", "--signal", "pca", "--h5", str(h5), "--replay", "--d-min", "2")
    assert rec["status"] == "success" and rec["actuated"] is False
    assert 2 <= rec["recommended_dT_C"] <= 20
    assert len(rec["replay"]["steps"]) == 12
    bad = run("inspect", "--h5", str(tmp_path / "nope.h5"))
    assert bad["status"] == "error"


# ── live endpoint rule (shadow mode) ───────────────────────────────────────────
def test_endpoint_rule_declines_on_absolute_not_fraction():
    rule = R.EndpointRule(target=0, criterion="decline", drop=0.05, persist=2)
    # target amount keeps rising while a faster competitor makes its FRACTION fall
    seq = [([1.0, 1.0, 0.1], False), ([1.2, 2.0, 0.1], False), ([1.3, 2.4, 0.2], False),
           ([1.1, 2.4, 0.5], False), ([1.0, 2.3, 0.8], True)]
    for amt, expect in seq:
        d = R.EndpointRule.update(rule, amt, 0.3, 500.0)
        assert d["valid"] and d["endpoint"] is expect


def test_endpoint_rule_never_decides_on_invalid_fit_or_out_of_range():
    rule = R.EndpointRule(target=0, persist=1, T_range=(463, 701))
    assert not rule.update([1, 1, 1], 0.75, 500)["valid"]          # amorphous / poor fit
    assert not rule.update([1, 1, 1], 0.3, 440)["valid"]           # outside calibration
    ok = R.EndpointRule(target=0, persist=1, T_range=(463, 701), allow_extrapolation=True)
    assert ok.update([1, 1, 1], 0.3, 440)["valid"]


def test_endpoint_rule_impurity_guard_and_reached():
    g = R.EndpointRule(target=0, persist=2, impurity_limits={2: 0.3})
    g.update([1, 1, 1.0], 0.3, 500)
    assert g.update([1, 1, 1.5], 0.3, 510)["trigger"] == "impurity_limit"
    r = R.EndpointRule(target=0, criterion="reached", target_abs=2.0, persist=1)
    assert not r.update([1.5, 1, 1], 0.3, 500)["endpoint"]
    assert r.update([2.1, 1, 1], 0.3, 510)["endpoint"]
    with pytest.raises(ValueError):
        R.EndpointRule(criterion="reached")


def test_furnace_write_refused_without_host_enable(monkeypatch):
    monkeypatch.delenv("APEXA_FURNACE_WRITE", raising=False)
    import argparse
    a = argparse.Namespace(action="cool", prefix="X:", target_C=25, ramp_rate=30, max_ramp=100,
                           verify_s=0, command_id="", ledger="")
    out = R.cmd_furnace(a)
    assert out["status"] == "error" and "Nothing was sent" in out["error"]
    monkeypatch.setenv("APEXA_FURNACE_WRITE", "1")
    a.ramp_rate = 500
    assert "out of bounds" in R.cmd_furnace(a)["error"]


# ── position map on a synthetic motor_cam file ──────────────────────────────
def _motor_cam(path, positions, n_ch=200, partial_last=False):
    lines = ["#COMMAND: motor_cam zprof_syn yr 1 3 3 20\n"]
    for k, y in enumerate(positions):
        lines += [f"#Scan {k} Fri Dec 18 17:35:{10 + k:02d} 2026\n",
                  "#At end of scan, time, counts: 1 1 1 1 0 1\n",
                  f"#xr yr zr ksamx ksamz ksamrx ksamrz preci tiltx I1 = 0 {y} 0 0 0 0 0 0 0 2\n"]
        n = n_ch // 3 if (partial_last and k == len(positions) - 1) else n_ch
        for c in range(1, n + 1):
            counts = 50 if c == 100 + 10 * k else 1          # one peak that moves with yr
            lines.append(f"{c} {counts} 0\n")
    path.write_text("".join(lines))


def test_position_map_reads_positions_sorts_and_drops_partial(tmp_path):
    pytest.importorskip("matplotlib")
    import argparse
    xy = tmp_path / "zprof_syn.xy"
    _motor_cam(xy, [3.0, 1.0, 2.0, 4.0], partial_last=True)
    (tmp_path / "zprof_syn-001.xy").write_text("1 0 0\n2 0 0\n")   # header-less split file
    a = argparse.Namespace(xy=[str(tmp_path)], p0=0.1, p1=0.5, p2=0.0, two_theta=2.4, column=1,
                           motor="", d_min=0.1, d_max=50.0, normalize_ic=False, phases="",
                           cif_dir="", top=12, name="", output_dir=str(tmp_path / "out"))
    r = R.cmd_posmap(a)
    assert r["status"] == "success" and r["motor"] == "yr"
    assert r["n_scans"] == 3                                   # half-written 4th scan dropped
    assert r["position_range"] == [1.0, 3.0]
    for ext in ("pdf", "png", "svg"):
        assert Path(r["figures"][ext]).stat().st_size > 0
    svg = Path(r["figures"]["svg"]).read_text()
    assert "<text" in svg                                      # editable text, not outlines
    m = np.load(r["data"]["npz"])
    assert list(m["position"]) == [1.0, 2.0, 3.0]
    assert np.all(np.diff(m["d"]) > 0)                         # ascending d
    # scan at yr=1 was recorded second (k=1): its peak is at channel 110
    d_peak = R.edxrd_d_axis(200, 0.1, 0.5, 0.0, 2.4)[109]
    assert abs(m["d"][m["counts"][0].argmax()] - d_peak) < 1e-9


def test_position_map_refuses_headerless_only(tmp_path):
    import argparse
    (tmp_path / "x-001.xy").write_text("1 0 0\n")
    a = argparse.Namespace(xy=[str(tmp_path)], p0=0.1, p1=0.5, p2=0.0, two_theta=2.4, column=1,
                           motor="", d_min=0.1, d_max=50.0, normalize_ic=False, phases="",
                           cif_dir="", top=12, name="", output_dir=str(tmp_path / "out"))
    with pytest.raises(ValueError, match="combined motor_cam file"):
        R.cmd_posmap(a)


# ── J(t) objective (Phase I plan) ────────────────────────────────────────────
def test_objective_default_and_override():
    ph = ["NFPP", "Na2FeP2O7", "NaFePO4"]
    w = R.objective_weights(ph, "NFPP")
    assert w == {"NFPP": 1.0, "Na2FeP2O7": -1.0, "NaFePO4": -1.0}
    assert R.objective_score([0.7, 0.2, 0.1], ph, w) == pytest.approx(0.4)
    w2 = R.objective_weights(ph, "NFPP", "NaFePO4:-0.5")
    assert R.objective_score([0.7, 0.2, 0.1], ph, w2) == pytest.approx(0.45)
    assert R.objective_score(None, ph, w) is None
    assert R.objective_score([np.nan, 0.5, 0.5], ph, w) is None
    with pytest.raises(ValueError):
        R.objective_weights(ph, "NFPP", "Carbon:1")


# ── temperature from a logged CSV (tiltx not recorded) ──────────────────────
def test_temperature_from_log_interpolates_and_refuses_gaps(tmp_path):
    log = tmp_path / "ci94.csv"
    log.write_text("epoch_s,iso_time,ci94_temp_C,setLimit_C,setRate_C_per_min,status\n"
                   "100,x,20,660,5.5,Heating\n105,x,,660,5.5,Heating\n110,x,30,660,5.5,Heating\n"
                   "200,x,100,660,5.5,Heating\n")
    r = R.temperature_from_log(str(log), [105, 110, 150, 400, 50])
    assert r["column"] == "ci94_temp_C" and r["n_log"] == 3           # blank read skipped
    assert r["T"][0] == pytest.approx(25.0) and r["T"][1] == pytest.approx(30.0)
    assert np.isnan(r["T"][2])                                       # 40 s from any reading
    assert np.isnan(r["T"][3]) and np.isnan(r["T"][4])               # outside the log
    assert r["n_unmatched"] == 3
    with pytest.raises(ValueError):
        R.temperature_from_log(str(log), [100], column="nope")


def test_constraint_candidates_finds_the_calibration_json(tmp_path):
    """A calibration folder ships CIFs + cooling.json; a fit that used the CIFs but not
    the constraints must be told (6-BM sam01: NaFePO4 drifted 4-11 % without it)."""
    (tmp_path / "cooling.json").write_text(json.dumps(
        {"<T>, C": 279.2, "Phase-1": "Na2FeP2O7", "a1_0": 6.5, "Phase-2": "NaFePO4", "a2_0": 9.0}))
    (tmp_path / "other.json").write_text(json.dumps({"Phase-1": "NFPP"}))      # no lattice keys
    (tmp_path / "broken.json").write_text("{not json")
    got = R.constraint_candidates(tmp_path, ["NFPP", "Na2FeP2O7", "NaFePO4"])
    assert got == [{"file": str(tmp_path / "cooling.json"), "phases": ["Na2FeP2O7", "NaFePO4"]}]
    assert R.constraint_candidates(tmp_path, ["NFPP"]) == []


# ── reflection tracking + phase identification ───────────────────────────────
def _gauss(d, c, h, s=0.006):
    return h * np.exp(-0.5 * ((d - c) / s) ** 2)


def test_track_line_finds_onset_and_plateau():
    rng = np.random.default_rng(0)
    d = np.linspace(5.4, 5.8, 400)
    amp = np.r_[np.zeros(20), np.linspace(0, 40, 10), np.full(15, 40.0)]   # appears at 20
    X = np.array([_gauss(d, 5.603, a) + 2.0 + rng.normal(0, 0.5, d.size) for a in amp])
    sig, cen = R.track_line(d, X, 5.603, 0.02)
    sigma = float(np.std(sig[:20]))
    ev = R.onset_and_plateau(sig, sigma, 5.0, 3)
    assert 20 <= ev["onset_index"] <= 23
    assert 27 <= ev["plateau_index"] <= 31 and ev["declines_after_max"] is False
    assert abs(np.nanmedian(cen[25:]) - 5.603) < 0.002
    assert abs(sig[:20].mean()) < 5 * sigma            # flat background is removed locally


def test_track_line_no_onset_on_noise_and_refuses_edge():
    rng = np.random.default_rng(1)
    d = np.linspace(5.4, 5.8, 400)
    X = 3.0 + rng.normal(0, 0.5, (30, d.size))
    sig, _ = R.track_line(d, X, 5.603, 0.02)
    assert R.onset_and_plateau(sig, R._noise_sigma(sig), 5.0, 3) == {"onset_index": None}
    with pytest.raises(ValueError):
        R.track_line(d, X, 5.79, 0.02)                 # no room for the background band


def test_identify_score_ranks_the_right_phase_and_scale():
    d = np.linspace(3.6, 6.0, 2000)
    true = [{"d": 4.50, "I_rel": 100}, {"d": 3.71, "I_rel": 60}, {"d": 5.09, "I_rel": 40}]
    wrong = [{"d": 4.30, "I_rel": 100}, {"d": 5.50, "I_rel": 50}]
    D = sum(_gauss(d, r["d"] * 1.01, r["I_rel"], 0.012) for r in true)
    scales = np.arange(0.985, 1.025 + 1e-9, 0.0005)
    cc_t, s_t = R.identify_score(d, D, true, scales, 0.03)
    cc_w, _ = R.identify_score(d, D, wrong, scales, 0.03)
    assert cc_t > 0.9 > cc_w and abs(s_t - 1.01) < 0.002
