"""apexa_synthesis_report: the report states where its temperature axis came from."""
import h5py
import apexa_synthesis_report as R


def _man(tmp_path, src):
    with h5py.File(tmp_path / "processed_x.h5", "w") as g:
        g.attrs["temperature_source"] = src
    fit = tmp_path / "fit"
    fit.mkdir()
    return {"h5": "processed_x.h5", "_dir": str(fit), "scans": [0, 1], "TC": [500.0, 505.0],
            "recipe": {"phases": ["A"]}, "transparency": {"per_scan_Rp": [0.1, 0.1]}}


def test_estimated_temperature_is_flagged(tmp_path):
    man = _man(tmp_path, "log:furnace_T_ESTIMATED_sam01.csv:furnace_temp_ESTIMATED_C")
    verdict, note, F, A = R.findings(man)
    assert verdict == "look" and "estimated" in note
    assert any(f.title == "Temperature axis is an estimate" for f in F)
    assert "ESTIMATED furnace ramp" in R._temperature_label(R._temperature_source(man))


def test_measured_log_is_not_flagged(tmp_path):
    man = _man(tmp_path, "log:ci94_temperature_log.csv:ci94_temp_C")
    _, _, F, _ = R.findings(man)
    assert not any("estimate" in f.title for f in F)
    assert R._temperature_label(R._temperature_source(man)).endswith(
        "a furnace log (ci94_temperature_log.csv)")


def test_relative_outputs_resolve_from_any_cwd(tmp_path, monkeypatch):
    import json
    run = tmp_path / "sam01"
    fit = run / "fit_from_scan81"
    fit.mkdir(parents=True)
    (fit / "fit_arrays_x.npz").write_bytes(b"x")
    (fit / R.MANIFEST).write_text(json.dumps(
        {"outputs": {"arrays_npz": "fit_from_scan81/fit_arrays_x.npz"}}))
    monkeypatch.chdir(tmp_path)            # not the directory the fit ran in
    man = R._load(str(fit))
    assert man["outputs"]["arrays_npz"] == str((fit / "fit_arrays_x.npz").resolve())


def _drift_man(tmp_path, constraints=None, record=None):
    """A fit whose NaFePO4 b-axis drifts 5 % over 100 K, CIFs in a folder with cooling.json."""
    import json
    cal = tmp_path / "cal"
    cal.mkdir()
    (cal / "NaFePO4.cif").write_text("data_x")
    (cal / "cooling.json").write_text(json.dumps({"Phase-1": "NaFePO4", "a1_0": 9.0}))
    fit = tmp_path / "fit"
    fit.mkdir()
    rows = ["TC,weight1,a1,b1,c1"] + [f"{500 + 10*i},1,9.0,{6.9 * (1 + 0.005*i)},5.05" for i in range(11)]
    (fit / "table.csv").write_text("\n".join(rows))
    tr = {"per_scan_Rp": [0.3] * 11, "constraint_frozen_phases": []}
    if record is not None:
        tr["unused_constraints"] = record
    return {"_dir": str(fit), "scans": list(range(11)), "TC": [500 + 10*i for i in range(11)],
            "recipe": {"phases": ["NaFePO4"], "constraints": constraints,
                       "cif_files": {"NaFePO4": str(cal / "NaFePO4.cif")}},
            "transparency": tr, "outputs": {"table_csv": str(fit / "table.csv")}}


def test_lattice_drift_names_the_unused_constraints_file(tmp_path):
    man = _drift_man(tmp_path)
    with h5py.File(tmp_path / "processed_x.h5", "w") as g:     # estimated T adds an action too
        g.attrs["temperature_source"] = "log:furnace_T_ESTIMATED.csv:furnace_temp_ESTIMATED_C"
    man["h5"] = str(tmp_path / "processed_x.h5")
    verdict, note, F, A = R.findings(man)
    assert verdict == "look"
    assert A[0].label == "Re-fit with the lattice constraints in cooling.json"
    assert str(tmp_path / "cal" / "cooling.json") in A[0].instruction


def test_constrained_fit_gets_no_constraints_lever(tmp_path):
    man = _drift_man(tmp_path, constraints={"file": "x.json", "phases": ["NaFePO4"]})
    _, _, F, A = R.findings(man)
    assert not any("lattice constraints in" in a.label for a in A)
    assert not any(f.title == "Lattice constraints available but not used" for f in F)


def test_is_hold_detects_a_long_plateau_only():
    assert R._is_hold([660] * 30 + list(range(400, 650, 10)))
    assert not R._is_hold(list(range(300, 660, 5)))
    assert not R._is_hold([480, 480])


def _track(tmp_path, decline=False):
    import csv, json
    import numpy as np
    t = np.arange(60, dtype=float)
    a = 400 * (1 - np.exp(-(t / 20.0) ** 2))
    if decline:
        a[45:] *= 0.6
    b = 0.7 * a
    p = tmp_path / "track_exp011_hold.csv"
    with open(p, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["scan", "TC", "t_min", "I_NFPP_011", "I_NFPP_534"])
        for i in range(60):
            w.writerow([100 + i, 480.0, 100.0 + t[i], a[i], b[i]])
    lines = [{"name": "NFPP_011", "d_A": 5.603, "noise_sigma": 10.0, "noise_source": "MAD",
              "onset": {"scan": 104, "TC": 480.0, "t_min": 104.0},
              "plateau": {"scan": 130, "TC": 480.0, "t_min": 130.0},
              "declines_after_max": decline},
             {"name": "NFPP_534", "d_A": 5.34, "noise_sigma": 12.0, "noise_source": "MAD",
              "onset": {"scan": 105, "TC": 480.0, "t_min": 105.0}, "plateau": None}]
    js = {"status": "success", "tool": "synth_track_reflection", "sample": "exp011",
          "h5": str(tmp_path / "processed_exp011.h5"), "scans": [100, 159], "x_axis": "time",
          "threshold": "> 5σ for 3 consecutive scans", "lines": lines,
          "ratio": {"lines": "NFPP_011/NFPP_534", "first3_median": 1.43, "last3_median": 1.43,
                    "n_scans": 50, "note": ""},
          "temperature_source": "log:/x/ci94_temperature_log.csv:ci94_temp_C", "csv": str(p)}
    (tmp_path / "track_exp011_hold.json").write_text(json.dumps(js))
    return js


def test_track_only_report_with_kinetics_overlay(tmp_path):
    import json
    import numpy as np
    _track(tmp_path)
    t = np.arange(60, dtype=float)
    alpha = np.exp(-(t / 20.0) ** 2)
    (tmp_path / "kinetics_I_NFPP_011.json").write_text(json.dumps({
        "status": "success", "phase_col": "I_NFPP_011", "direction": "growth", "model": "time",
        "n": 2.0, "n_err": 0.05, "lnk_ref": float(np.log(1 / 20.0)), "rms_residual": 0.01,
        "alpha": alpha.tolist(), "alpha_fit": alpha.tolist(), "t_s": t.tolist(),
        "T_C": [480.0] * 60, "normalisation": {"reference": 400.0, "direction": "growth"},
        "params_at_bounds": []}))
    out = R.write_report(str(tmp_path))
    assert out["mode"] == "reflection tracking only" and out["verdict"] == "pass"
    spec = out["report_spec"]
    assert [p["key"] for p in spec["plates"]] == ["synth_reflections"]   # no h5 → no map
    assert any("JMAK n" in t["key"] for t in spec["tiles"])
    assert any(f["title"] == "Isothermal kinetics (JMAK)" for f in spec["findings"])
    assert __import__("pathlib").Path(out["report"]).is_file()


def test_track_report_looks_when_line_declines(tmp_path):
    _track(tmp_path, decline=True)
    out = R.write_report(str(tmp_path))
    assert out["verdict"] == "look" and "declines" in out["summary"]


def test_report_without_fit_or_track_still_refuses(tmp_path):
    import pytest
    with pytest.raises(FileNotFoundError):
        R.write_report(str(tmp_path))


def test_heatmap_reads_h5_without_pytables_and_uses_time_on_hold(tmp_path):
    import h5py
    import numpy as np
    n = 40
    h5 = tmp_path / "processed_hold.h5"
    with h5py.File(h5, "w") as g:
        g["d"] = np.linspace(3.6, 6.0, 200)
        for i in range(n):
            g.create_group(f"scan{i}")["y"] = np.full(200, 5.0) + i
        tb = g.create_group("table")
        tb["block1_items"] = np.array([b"t", b"TC"])
        T = np.r_[np.linspace(300, 480, 10), np.full(n - 10, 480.0)]
        tb["block1_values"] = np.c_[60.0 * np.arange(n), T]
    d, Y, TC, tmin = R._h5_series(str(h5))
    assert Y.shape == (n, 200) and TC[-1] == 480 and tmin[1] == 1.0
    pl = R._heatmap_plate(str(h5), {"scans": list(range(10, n)),
                                    "weights": {"A": [0.3] * (n - 10), "B": [0.7] * (n - 10)}},
                          [{"d_A": 5.603}])
    assert pl.key == "synth_heatmap" and "elapsed time" in pl.subtitle and pl.png_b64
    assert R._heatmap_plate(str(tmp_path / "missing.h5")) is None
