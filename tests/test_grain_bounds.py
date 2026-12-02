"""A grain position at its Hbeam/Rsample search bound is flagged (1-ID, Dec 2026)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import handbook_guardrails as hg  # noqa: E402

HEADER = ("%GrainID O11 O12 O13 O21 O22 O23 O31 O32 O33 X Y Z a b c alpha beta gamma "
          "DiffPos DiffOme DiffAngle GrainRadius Confidence\n")


def _run(tmp_path, z_values, hbeam=2, rsample=2000):
    ld = tmp_path / "LayerNr_1"; ld.mkdir()
    (ld / "paramstest.txt").write_text(f"Hbeam {hbeam};\nRsample {rsample};\n")
    rows = "".join(f"{i} 1 0 0 0 1 0 0 0 1 -1.1 -14.3 {z} 4.0787 4.0787 4.0787 90 90 90 "
                   "264 0.07 0.1 6.4 1.0\n" for i, z in enumerate(z_values, 1))
    (ld / "Grains.csv").write_text("% header\n" * 8 + HEADER + rows)
    return hg.verify_ff_outputs(str(tmp_path))


def _check(rep):
    return [c for lr in rep["layers"] for c in lr["checks"] if c["name"] == "GrainBounds"][0]


def test_pinned_z_fails_the_verifier(tmp_path):
    rep = _run(tmp_path, [1.000000, -1.0])
    c = _check(rep)
    assert c["ok"] is False and "grain 1 Z = 1 µm at ±Hbeam/2 = 1" in c["detail"]
    assert rep["status"] == "fail"


def test_free_positions_pass(tmp_path):
    rep = _run(tmp_path, [56.8, 56.8], hbeam=2000)
    assert _check(rep)["ok"] is True and rep["status"] == "ok"


def test_no_paramstest_means_no_check(tmp_path):
    ld = tmp_path / "LayerNr_1"; ld.mkdir()
    (ld / "Grains.csv").write_text(HEADER + "1 1 0 0 0 1 0 0 0 1 0 0 1 4 4 4 90 90 90 1 1 1 1 1\n")
    rep = hg.verify_ff_outputs(str(tmp_path))
    assert not any(c["name"] == "GrainBounds" for lr in rep["layers"] for c in lr["checks"])
