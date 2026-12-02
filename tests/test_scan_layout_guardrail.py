"""NrFilesPerSweep counts files and StartNr/EndNr are frame indices (1-ID, Dec 2026)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import handbook_guardrails as hg  # noqa: E402

h5py = pytest.importorskip("h5py")
np = pytest.importorskip("numpy")


def _setup(tmp_path, nfps, start_end=("12", "12"), frames=5):
    raw = tmp_path / "ge5"; raw.mkdir()
    with h5py.File(raw / "Au_cubes_000012.ge5.h5", "w") as f:
        f.create_dataset("exchange/data", data=np.zeros((frames, 4, 4), np.uint16))
    p = tmp_path / "Parameters.txt"
    p.write_text(f"RawFolder {raw}\nFileStem Au_cubes\nExt .ge5.h5\nPadding 6\n"
                 f"StartFileNrFirstLayer 12\nNrFilesPerSweep {nfps}\n"
                 f"StartNr {start_end[0]}\nEndNr {start_end[1]}\nSkipFrame 1\n"
                 "dataLoc exchange/data\n")
    return p


def _traps(p, key):
    return [t for t in hg.evaluate_param_guardrails(p, "ff") if t["key"] == key]


def test_frame_count_in_nrfilespersweep_is_an_error(tmp_path):
    t = _traps(_setup(tmp_path, 1441), "NrFilesPerSweep")
    assert t and t[0]["severity"] == "error" and "holds 5 frames" in t[0]["message"]


def test_one_file_per_sweep_is_clean(tmp_path):
    p = _setup(tmp_path, 1, ("1", "4"))
    assert _traps(p, "NrFilesPerSweep") == [] and _traps(p, "StartNr") == []


def test_file_number_in_startnr_endnr_is_flagged(tmp_path):
    t = _traps(_setup(tmp_path, 1), "StartNr")
    assert t and t[0]["severity"] == "warning" and "EndNr 4" in t[0]["message"]


def test_missing_next_file_without_container_info(tmp_path):
    p = tmp_path / "Parameters.txt"
    p.write_text(f"RawFolder {tmp_path}\nFileStem x\nExt .tif\nStartFileNrFirstLayer 1\n"
                 "NrFilesPerSweep 1440\n")
    (tmp_path / "x_000001.tif").write_bytes(b"0")
    t = _traps(p, "NrFilesPerSweep")
    assert t and t[0]["severity"] == "error" and "file 2 does not exist" in t[0]["message"]
