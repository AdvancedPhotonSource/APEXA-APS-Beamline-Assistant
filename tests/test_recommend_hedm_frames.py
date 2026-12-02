"""recommend_workflow must not recommend powder integration for HEDM frames.

Regression: rollett_dec26/nf held ten test_NF_*.tif frames and no parameter file;
the tool recommended midas_integrate_series with a benchmark placeholder folder.
"""
import asyncio
import json

import midas_comprehensive_server as mcs


def _recommend(path, goal=""):
    return json.loads(asyncio.run(mcs.recommend_workflow(str(path), goal)))


def _frames(folder, n=10, stem="test_NF"):
    folder.mkdir(parents=True)
    for i in range(1, n + 1):
        (folder / f"{stem}_{i:06d}.tif").write_bytes(b"II*\x00")
    return folder


def test_nf_test_frames_are_not_sent_to_powder_integration(tmp_path):
    out = _recommend(_frames(tmp_path / "rollett_dec26" / "nf"))
    tools = [r.get("tool", "") for r in out.get("recommendations", [])]
    assert "midas_integrate_series" not in tools, out
    nf = next(r for r in out["recommendations"] if "nf-hedm" in r.get("tool", ""))
    assert "test" in nf.get("frames_note", "")


def test_explicit_integration_goal_still_integrates(tmp_path):
    out = _recommend(_frames(tmp_path / "rollett_dec26" / "nf"), goal="integrate")
    tools = [r.get("tool", "") for r in out.get("recommendations", [])]
    assert "midas_integrate_series" in tools


def test_powder_series_keeps_integration_without_benchmark_placeholder(tmp_path):
    out = _recommend(_frames(tmp_path / "powder_series", n=4, stem="sample"))
    rec = next(r for r in out["recommendations"] if r.get("tool") == "midas_integrate_series")
    assert "APEXA_benchmark" not in json.dumps(rec)
