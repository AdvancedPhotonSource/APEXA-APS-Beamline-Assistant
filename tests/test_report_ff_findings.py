"""FF report: layer discovery, strain-offset finding, explained LOOK, ad-hoc manifest."""
import json

import numpy as np
import pytest

pytest.importorskip("matplotlib")

import apexa_report as R
from apexa_lib import read_manifest
from apexa_workflow_plates import _layer_files, ff_plates

COLS = ["ID", "X", "Y", "Z", "Confidence", "GrainRadius",
        "eKen11", "eKen22", "eKen33", "a", "b", "c"]


def _grains(path, strains, n=40, seed=0):
    rng = np.random.default_rng(seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(n):
        e = [s + rng.normal(0, 20) for s in strains]
        rows.append([i + 1, *rng.uniform(-500, 500, 3), 0.8, 20.0, *e, 3.6, 3.6, 3.6])
    lines = ["% Lattice Parameter: 3.6 3.6 3.6 90 90 90", "%" + " ".join(COLS)]
    lines += [" ".join(f"{v:g}" for v in r) for r in rows]
    path.write_text("\n".join(lines) + "\n")


def _titles(res):
    return [f.title for f in res[1]]


def test_uniform_offset_is_flagged(tmp_path):
    _grains(tmp_path / "LayerNr_1" / "Grains.csv", (320, 280, 350))
    assert any("offset the same way" in t for t in _titles(ff_plates(str(tmp_path))))


def test_mixed_sign_strain_is_not_an_offset(tmp_path):
    _grains(tmp_path / "LayerNr_1" / "Grains.csv", (320, -280, 350))
    assert not any("offset" in t for t in _titles(ff_plates(str(tmp_path))))


def test_offset_inside_calibration_gate_is_quiet(tmp_path):
    _grains(tmp_path / "LayerNr_1" / "Grains.csv", (60, 40, 50))
    assert not any("offset" in t for t in _titles(ff_plates(str(tmp_path))))


def test_derived_copy_is_not_a_layer(tmp_path):
    _grains(tmp_path / "LayerNr_1_tx_matched_only" / "Grains.csv", (0, 0, 0))
    _grains(tmp_path / "LayerNr_1" / "Grains.csv", (0, 0, 0))
    assert [p.parent.name for p in _layer_files(tmp_path, "Grains.csv")] == ["LayerNr_1"]


def test_result_folder_one_level_down(tmp_path):
    _grains(tmp_path / "ff_tx0" / "LayerNr_2" / "Grains.csv", (0, 0, 0))
    _grains(tmp_path / "ff_tx0" / "LayerNr_1" / "Grains.csv", (0, 0, 0))
    _grains(tmp_path / "ff_tx0" / "LayerNr_1_copy" / "Grains.csv", (0, 0, 0))
    got = _layer_files(tmp_path, "Grains.csv")
    assert [p.relative_to(tmp_path).as_posix() for p in got] == [
        "ff_tx0/LayerNr_1/Grains.csv", "ff_tx0/LayerNr_2/Grains.csv"]


def test_look_without_flags_says_why(tmp_path):
    _grains(tmp_path / "LayerNr_1" / "Grains.csv", (10, -10, 5))
    spec = R.build_report({"tool": "", "status": ""}, run_dir=str(tmp_path))
    assert spec.verdict == "look"
    assert any(f.severity in ("warn", "bad") for f in spec.findings)
    assert spec.findings[0].title == "No acceptance gate for this run"


def test_single_adhoc_manifest_is_read(tmp_path):
    (tmp_path / "APEXA_ss_cal_tx_result.json").write_text(json.dumps({"task": "x"}))
    assert read_manifest(tmp_path) == {"task": "x"}


def test_several_adhoc_manifests_are_ambiguous(tmp_path):
    for n in ("a", "b"):
        (tmp_path / f"APEXA_{n}.json").write_text("{}")
    with pytest.raises(Exception):
        read_manifest(tmp_path)
