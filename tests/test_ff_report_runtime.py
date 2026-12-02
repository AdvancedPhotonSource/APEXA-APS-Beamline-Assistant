"""The FF report runs under the native MIDAS env and records its provenance."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import midas_comprehensive_server as srv  # noqa: E402


def _fake_run(responses):
    def run(cmd, **kw):
        if cmd[0] == "git":
            return SimpleNamespace(returncode=0, stdout="b1853b32 2026-10-15\n")
        return responses.get(cmd[0], SimpleNamespace(returncode=1, stdout=""))
    return run


def test_native_env_preferred_and_recorded(tmp_path, monkeypatch):
    native = tmp_path / "bin"; native.mkdir(); (native / "python").write_text("")
    monkeypatch.setenv("APEXA_MIDAS_BIN", str(native))
    monkeypatch.setattr(srv.subprocess, "run", _fake_run(
        {str(native / "python"): SimpleNamespace(returncode=0, stdout="1 1\n")}))
    py, info = srv._ff_report_runtime(tmp_path / "MIDAS" / "utils" / "midas_ff_report.py")
    assert py == str(native / "python") and info["interpreter_source"] == "APEXA_MIDAS_BIN"
    assert info["script_version"] == "b1853b32 2026-10-15" and "warning" not in info


def test_fallback_interpreter_warns_when_packages_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("APEXA_MIDAS_BIN", raising=False)
    monkeypatch.setattr(srv, "find_midas_python", lambda: "/conda/midas_202411/bin/python")
    monkeypatch.setattr(srv.subprocess, "run", _fake_run(
        {"/conda/midas_202411/bin/python": SimpleNamespace(returncode=0, stdout="0 0\n")}))
    py, info = srv._ff_report_runtime(tmp_path / "utils" / "midas_ff_report.py")
    assert info["interpreter_source"] == "find_midas_python"
    assert "midas_plotting" in info["warning"] and "APEXA_MIDAS_BIN" in info["warning"]
