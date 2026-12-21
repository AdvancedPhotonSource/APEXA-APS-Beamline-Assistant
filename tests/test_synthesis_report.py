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
