"""FF runs pick a core count from the host and report progress while running."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import midas_comprehensive_server as srv  # noqa: E402


def test_explicit_request_wins():
    assert srv._auto_ff_cpus(12, False, None) == (12, "requested")


def test_automatic_is_a_quarter_of_cores_clamped(monkeypatch):
    monkeypatch.setattr(srv.os, "cpu_count", lambda: 96)
    monkeypatch.setattr(srv.os, "getloadavg", lambda: (220.0, 0, 0))
    n, note = srv._auto_ff_cpus(0, False, None)
    assert n == 24 and "96 cores" in note and "load 220" in note
    monkeypatch.setattr(srv.os, "cpu_count", lambda: 8)
    assert srv._auto_ff_cpus(0, False, None)[0] == 4
    monkeypatch.setattr(srv.os, "cpu_count", lambda: 512)
    assert srv._auto_ff_cpus(0, False, None)[0] == 32


def test_remote_host_is_asked(monkeypatch):
    monkeypatch.setattr(srv, "remote_run", lambda h, c, timeout=30: {"stdout": "96\n"})
    n, note = srv._auto_ff_cpus(0, True, "copland")
    assert n == 24 and "host copland" in note


def test_progress_watcher_reports_changes_once(tmp_path):
    layer = tmp_path / "LayerNr_1"; layer.mkdir()
    w = srv._ProgressWatcher(tmp_path, [1], interval_s=3600)
    try:
        assert w.poll() == []                       # no file yet
        (layer / "progress.txt").write_text("hkl done\npeakfit 40%\n")
        assert w.poll() == ["[FF-HEDM progress] LayerNr_1: peakfit 40%"]
        assert w.poll() == []                       # unchanged
        (layer / "progress.txt").write_text("hkl done\npeakfit done\nindexing\n")
        assert w.poll() == ["[FF-HEDM progress] LayerNr_1: indexing"]
    finally:
        w.stop()
