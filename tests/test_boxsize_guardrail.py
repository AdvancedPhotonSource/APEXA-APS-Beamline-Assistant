"""A missing BoxSize rejects every spot once data go through the zip (1-ID, Dec 2026)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import handbook_guardrails as hg  # noqa: E402


def _box(tmp_path, body):
    p = tmp_path / "Parameters.txt"
    p.write_text("Lsd 754026\nWidth 1500\n" + body)
    return [t for t in hg.evaluate_param_guardrails(p, "ff") if t["key"] == "BoxSize"]


def test_missing_boxsize_is_an_error(tmp_path):
    t = _box(tmp_path, "OmegaRange -180 180\n")
    assert t and t[0]["severity"] == "error" and "-10000 0 0 0" in t[0]["message"]


def test_one_box_per_omega_range_is_clean(tmp_path):
    assert _box(tmp_path, "OmegaRange -180 180\nBoxSize -1000000 1000000 -1000000 1000000\n") == []


def test_unpaired_omega_range_is_an_error(tmp_path):
    t = _box(tmp_path, "OmegaRange -180 0\nOmegaRange 0 180\n"
                       "BoxSize -1000000 1000000 -1000000 1000000\n")
    assert t and "2 OmegaRange line(s) but 1 BoxSize" in t[0]["message"]
