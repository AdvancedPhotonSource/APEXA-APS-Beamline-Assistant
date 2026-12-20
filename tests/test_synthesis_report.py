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
