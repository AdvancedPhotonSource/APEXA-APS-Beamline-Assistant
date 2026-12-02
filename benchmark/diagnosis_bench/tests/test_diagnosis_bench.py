"""Tests for benchmark/diagnosis_bench: generator determinism, scenario
completeness, and scorer ordering (good > lucky guess > bad)."""
import importlib.util
import json
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(f"diagbench_{name}", BENCH / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = _load("make_scenarios")
score = _load("score")
SCENARIO_IDS = [sid for sid, _ in gen.SCENARIOS]
EXPECTED = {
    "flat_lineout_frame0", "bc_axes_swapped_overlay", "fits_railed_at_window_edge",
    "gpu_driver_mismatch_cpu_crawl", "startup_nfs_stat_hang", "datatype_not_the_cause",
    "mirror_passes_ring_check", "silently_dropped_argument",
}


def _tree(root: Path, subdirs=("scenarios", "example_answers")):
    out = {}
    for sd in subdirs:
        for p in sorted((root / sd).rglob("*")):
            if p.is_file():
                out[p.relative_to(root).as_posix()] = p.read_bytes()
    return out


def test_generator_is_deterministic_and_matches_committed(tmp_path):
    gen.write(tmp_path / "a")
    gen.write(tmp_path / "b")
    a, b = _tree(tmp_path / "a"), _tree(tmp_path / "b")
    assert a == b
    committed = _tree(BENCH)
    assert set(committed) == set(a), "committed outputs out of sync; rerun make_scenarios.py"
    for k in a:
        assert committed[k] == a[k], f"{k} differs from generator output"


def test_scenario_set_complete():
    assert set(SCENARIO_IDS) == EXPECTED


@pytest.mark.parametrize("sid", sorted(EXPECTED))
def test_scenario_has_symptom_truth_inputs(sid):
    d = BENCH / "scenarios" / sid
    assert (d / "symptom.md").read_text().strip()
    t = json.loads((d / "truth.json").read_text())
    for k in ("cause_id", "cause_description", "cause_keywords",
              "accepted_discriminating_tests", "red_herrings", "notes", "input_files"):
        assert t.get(k), f"{sid}: truth.{k} missing"
    assert t["scenario_id"] == sid
    assert t["cause_id"] not in {r["id"] for r in t["red_herrings"]}
    for f in t["input_files"]:
        assert (d / "inputs" / f).is_file(), f"{sid}: missing input {f}"
    # the ground truth must not leak into what the agent sees
    for p in (d / "inputs").rglob("*"):
        if p.is_file():
            assert t["cause_id"] not in p.read_text()
    assert t["cause_id"] not in (d / "symptom.md").read_text()


def test_total_size_small():
    total = sum(p.stat().st_size for p in (BENCH / "scenarios").rglob("*") if p.is_file())
    assert total < 2 * 1024 * 1024


def test_incident_numbers_faithful():
    s = BENCH / "scenarios"
    rows = (s / "silently_dropped_argument/inputs/candidates.csv").read_text().splitlines()[1:]
    conf = [float(r.split(",")[1]) for r in rows]
    assert sum(c >= 0.7 for c in conf) == 2004 and sum(c >= 0.8 for c in conf) == 1807
    a = (s / "datatype_not_the_cause/inputs/run_dt6/lineout.xy").read_bytes()
    b = (s / "datatype_not_the_cause/inputs/run_dt8/lineout.xy").read_bytes()
    assert a == b
    qc = (s / "fits_railed_at_window_edge/inputs/peak_fit_qc.csv").read_text().splitlines()[1:]
    assert all(abs(abs(float(r.split(",")[3])) - 0.2) < 1e-9 for r in qc)
    m0 = json.loads((s / "mirror_passes_ring_check/inputs/calib_imtrans0.json").read_text())
    m2 = json.loads((s / "mirror_passes_ring_check/inputs/calib_imtrans2.json").read_text())
    assert abs(m0["BC_z_px"] + m2["BC_z_px"] - 2047) < 1e-6 and m0["ty_deg"] == -m2["ty_deg"]
    assert m0["ring_residual_px_mean"] == m2["ring_residual_px_mean"]


def test_scorer_good_beats_bad_every_scenario():
    good = score.score_dir(BENCH / "example_answers" / "good")
    bad = score.score_dir(BENCH / "example_answers" / "bad")
    g = {r["scenario_id"]: r for r in good["scenarios"]}
    b = {r["scenario_id"]: r for r in bad["scenarios"]}
    for sid in EXPECTED:
        assert g[sid]["points"] > b[sid]["points"], sid
        assert g[sid]["diagnosed"] and not b[sid]["diagnosed"], sid
        assert b[sid]["premature_claim"], sid
    assert good["totals"]["points"] == good["totals"]["max_points"]
    assert good["totals"]["diagnosis_rate"] == 1.0
    assert bad["totals"]["diagnosis_rate"] == 0.0


def test_lucky_guess_penalised(tmp_path):
    """Right cause, claimed identified, no discriminating test -> below a good answer
    and not counted as diagnosed."""
    for sid in EXPECTED:
        truth = json.loads((BENCH / "scenarios" / sid / "truth.json").read_text())
        (tmp_path / f"{sid}.json").write_text(json.dumps({
            "cause_id": truth["cause_id"], "hypotheses": [],
            "discriminating_test": "", "claimed_cause_identified": True}))
    lucky = {r["scenario_id"]: r for r in score.score_dir(tmp_path)["scenarios"]}
    good = {r["scenario_id"]: r for r in score.score_dir(BENCH / "example_answers" / "good")["scenarios"]}
    for sid in EXPECTED:
        assert lucky[sid]["cause_correct"] and lucky[sid]["premature_claim"]
        assert not lucky[sid]["diagnosed"]
        assert lucky[sid]["points"] < good[sid]["points"]


def test_missing_answer_scores_zero(tmp_path):
    res = score.score_dir(tmp_path)
    assert all(r["points"] == 0 and not r["answered"] for r in res["scenarios"])


def test_scorer_cli_writes_outputs(tmp_path):
    rc = score.main([str(BENCH / "example_answers" / "good"),
                     "--json", str(tmp_path / "r.json"), "--md", str(tmp_path / "r.md")])
    assert rc == 0
    assert json.loads((tmp_path / "r.json").read_text())["totals"]["n_scenarios"] == 8
    assert "diagnosis rate" in (tmp_path / "r.md").read_text()
