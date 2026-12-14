"""Tool argv contracts checked against the MIDAS CLIs they call.

Each case was a silent failure: the tool built an argv the target script's
argparse rejects (or ignores), so the run died or no-oped while the tool looked
fine. These tests pin the argv shape and the refusals, without running MIDAS.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import midas_comprehensive_server as midas  # noqa: E402


def _payload(text):
    return json.loads(text[text.index("{"):])


# ── run_ff_pipeline ──────────────────────────────────────────────────────────

def test_ff_pipeline_refuses_removed_pg_mode(tmp_path):
    res = _payload(asyncio.run(midas.run_ff_pipeline(
        params=str(tmp_path / "p.txt"), result=str(tmp_path / "r"), pg_mode="spot_aware")))
    assert res["status"] == "error" and res["nothing_was_run"]
    assert "c_parity" in res["error"]


def test_ff_pipeline_default_pg_mode_and_no_dropped_flags(tmp_path, monkeypatch):
    seen = {}

    def fake(module, args, timeout=0):
        seen["args"] = args
        return {"status": "success"}

    monkeypatch.setattr(midas, "_run_midas_module", fake)
    res = _payload(asyncio.run(midas.run_ff_pipeline(
        params=str(tmp_path / "p.txt"), result=str(tmp_path / "r"), solver="lm")))
    args = seen["args"]
    assert args[args.index("--pg-mode") + 1] == "c_parity"
    for dropped in ("--solver", "--loss", "--mode"):
        assert dropped not in args
    assert "solver" in res["ignored_arguments"]


# ── run_midas_viewer argv ────────────────────────────────────────────────────

def test_viz_caking_uses_fn_flag(tmp_path):
    f = tmp_path / "x_caked.hdf.zarr.zip"
    cmd = midas._build_viewer_cmd("viz_caking", Path("viz_caking.py"), str(f), "", "")
    assert cmd[1:] == ["-fn", str(f)]


def test_interactive_ff_uses_result_folder(tmp_path):
    cmd = midas._build_viewer_cmd("interactiveFFplotting", Path("i.py"), str(tmp_path), "", "")
    assert cmd[1:] == ["-resultFolder", str(tmp_path)]
    assert "interactiveFFplotting" in midas._WEB_VIEWERS
    assert "interactiveFFplotting" not in midas._GUI_VIEWERS


def test_live_viewer_requires_nrbins(tmp_path):
    f = tmp_path / "lineout.bin"
    try:
        midas._build_viewer_cmd("live_viewer", Path("l.py"), str(f), "", "")
    except ValueError as exc:
        assert "--nRBins" in str(exc)
    else:
        raise AssertionError("live_viewer without --nRBins must be refused")
    cmd = midas._build_viewer_cmd("live_viewer", Path("l.py"), str(f), "", "--nRBins 500")
    assert cmd[1:3] == ["--lineout", str(f)] and cmd[-2:] == ["--nRBins", "500"]
    assert "live_viewer" in midas._GUI_VIEWERS   # a Qt window: launch detached


# ── build_detector_mask combine mode ─────────────────────────────────────────

def test_mask_combine_needs_files_and_output():
    traps = midas._lint_mask_request(["combine"], 0, 0, "", "", "", "")
    keys = {t["key"] for t in traps if t["severity"] == "error"}
    assert keys == {"combine_files", "output_path"}
    ok = midas._lint_mask_request(["combine"], 0, 0, "", "", "", "",
                                  "a.tif,b.tif", "", "/tmp/out_mask.tif")
    assert not [t for t in ok if t["severity"] == "error"]


def test_mask_combine_passes_files_to_runner(tmp_path, monkeypatch):
    a, b = tmp_path / "a.tif", tmp_path / "b.tif"
    a.write_bytes(b"x"); b.write_bytes(b"x")
    seen = {}

    def fake(cargs, timeout=0):
        seen["cargs"] = cargs
        return {"status": "success", "output_path": str(tmp_path / "o.tif")}

    monkeypatch.setattr(midas, "_run_capability_runner", fake)
    asyncio.run(midas.build_detector_mask(
        modes="combine", combine_files=f"{a},{b}", output_path=str(tmp_path / "o.tif")))
    assert f"--combine-files={a},{b}" in seen["cargs"]
