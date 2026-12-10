"""Long MIDAS tools report measured wall time, and the C++ path finds the configured env."""
import asyncio
import inspect
import json

import midas_comprehensive_server as M


def test_report_elapsed_adds_seconds_and_keeps_signature():
    async def tool(a: int, b: str = "x"):
        return M.format_result({"status": "success", "a": a})
    wrapped = M._report_elapsed(tool)
    assert list(inspect.signature(wrapped).parameters) == ["a", "b"]
    out = json.loads(asyncio.run(wrapped(1)))
    assert out["status"] == "success" and isinstance(out["elapsed_s"], float)


def test_report_elapsed_leaves_non_json_alone():
    async def tool():
        return "plain text"
    assert asyncio.run(M._report_elapsed(tool)()) == "plain text"


def test_integration_tools_are_timed():
    src = inspect.getsource(M)
    for name in ("midas_integrate_2d_to_1d", "midas_integrate_series",
                 "midas_auto_calibrate", "midas_batch_integrate"):
        assert f"@_report_elapsed\nasync def {name}(" in src


def test_configured_midas_env_wins_without_diplib(monkeypatch, tmp_path):
    """mostafaei_oct26: C++ fallback said 'no MIDAS Python env' with APEXA_MIDAS_BIN set."""
    py = tmp_path / "python"
    py.write_text("#!/bin/sh\nexit 1\n")       # would FAIL any dependency probe
    py.chmod(0o755)
    monkeypatch.delenv("MIDAS_PYTHON", raising=False)
    monkeypatch.setenv("APEXA_MIDAS_BIN", str(tmp_path))
    assert M.find_midas_python() == str(py)
