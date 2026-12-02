"""calibrate_ring_thresholds resolves midas-ring-thresh native-MIDAS first."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import midas_comprehensive_server as srv  # noqa: E402


def test_native_python_used_when_no_console_script(tmp_path, monkeypatch):
    native = tmp_path / "midas" / "bin"; native.mkdir(parents=True)
    (native / "python").write_text("#!/bin/sh\n"); (native / "python").chmod(0o755)
    monkeypatch.setenv("APEXA_MIDAS_BIN", str(native))
    monkeypatch.setattr(srv, "midas_search_path", lambda: str(tmp_path / "empty"))
    cmd = srv._ring_thresh_cmd("/d/x.MIDAS.zip", "/r", 3)
    assert cmd[0] == str(native / "python") and "midas_peakfit.ring_thresh" in cmd[2]
    assert cmd[-5:] == ["/d/x.MIDAS.zip", "--result-folder", "/r", "--n-frames", "3"]


def test_console_script_on_native_path_wins(tmp_path, monkeypatch):
    native = tmp_path / "bin"; native.mkdir()
    script = native / "midas-ring-thresh"; script.write_text("#!/bin/sh\n"); script.chmod(0o755)
    monkeypatch.setenv("APEXA_MIDAS_BIN", str(native))
    monkeypatch.setattr(srv, "midas_search_path", lambda: str(native))
    assert srv._ring_thresh_cmd("z", "r", 1)[0] == str(script)
