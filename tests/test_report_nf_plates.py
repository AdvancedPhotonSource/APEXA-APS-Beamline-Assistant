"""generate_run_report draws NF plates from the run's files and flags figure-less reports."""
from __future__ import annotations

import asyncio
import json
import math
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

tifffile = pytest.importorskip("tifffile")


def _write_map(path, planes, nx, ny, extra=()):
    hdr = np.array([nx, ny, -20.0, -15.0], dtype="<f8")
    np.concatenate([hdr, np.concatenate([p.ravel() for p in planes])]).astype("<f8").tofile(path)


def _nf_run(tmp_path):
    nx, ny = 40, 30
    yy, xx = np.mgrid[0:ny, 0:nx]
    inside = (xx - 20) ** 2 + (yy - 15) ** 2 < 12 ** 2
    left = xx < 20
    top = yy < 15
    quad = left * 2 + top                          # four grains, one per quadrant
    conf = np.where(inside, 0.9, -15.0)
    E = np.array([[0.3, 0.5, 0.2], [1.4, 0.9, 0.7], [2.2, 0.3, 1.1], [0.9, 1.2, 2.5]])
    e1, e2, e3 = (np.where(inside, E[quad, k], -15.0) for k in range(3))
    other = np.where(inside, 1.0, -15.0)
    layer = tmp_path / "run" / "LayerNr_1"; layer.mkdir(parents=True)
    mp = layer / "Au_txt_Reconstructed.mic.0.mic.map"
    _write_map(mp, [conf, e1, e2, e3, other, other, other], nx, ny)
    _write_map(Path(str(mp) + ".kam"), [np.where(inside, 0.002, 0.0)], nx, ny)
    _write_map(Path(str(mp) + ".grainId"), [np.where(inside, quad + 1, 0).astype(float)], nx, ny)
    raw = tmp_path / "raw"; raw.mkdir()
    tifffile.imwrite(raw / "Au_nf_000079.tif", (np.random.default_rng(0).random((64, 64)) * 50).astype("uint16"))
    (layer / "params_refined.txt").write_text(
        f"SpaceGroup 225\nLsd 5222.4\nBC 30 20\nnDistances 1\nNrFilesPerDistance 1440\n"
        f"RawStartNr 79\nNrPixels 64\nDataDirectory {raw}\nOrigFileName Au_nf\nextOrig tif\n"
        "BlanketSubtraction 4\nOmegaStart 180\nOmegaStep -0.25\n")
    return tmp_path / "run"


def test_build_report_adds_nf_plates(tmp_path):
    import apexa_report as R
    spec = R.build_report({}, run_dir=str(_nf_run(tmp_path)))
    keys = [p.key for p in spec.plates]
    for k in ("nf_raw_d0", "nf_confidence", "nf_orientation", "nf_grains", "nf_kam",
              "nf_conf_hist", "nf_plateau"):
        assert k in keys, (k, keys)
    assert all(p.png_b64 and not p.png_b64.startswith("data:") for p in spec.plates)
    titles = [f.title for f in spec.findings]
    assert any("Orientation field" in t for t in titles)
    assert any("did and did not check" in t for t in titles)
    assert spec.verdict == "look"
    body = next(f.body for f in spec.findings if "did and did not check" in f.title)
    assert "BlanketSubtraction 4 (ADU, not σ)" in body and "mislabelled" in body


def test_plateau_test_separates_neighbours_from_random(tmp_path):
    import apexa_nf_report as N
    m = N.read_map(next((_nf_run(tmp_path) / "LayerNr_1").glob("*.mic.map")))
    sym, _ = N.symmetry_quats(225)
    r = N.neighbour_vs_random(m["euler"], m["valid"], sym)
    assert r["neighbour_median_deg"] < 1 and r["random_median_deg"] > 5


def test_cubic_symmetry_folds_a_90_degree_rotation_to_zero():
    import apexa_nf_report as N
    sym, _ = N.symmetry_quats(225)
    q1 = N.euler_to_quat(np.array([[0.0, 0.0, 0.0]]))
    q2 = N.euler_to_quat(np.array([[math.pi / 2, 0.0, 0.0]]))
    assert N.misorientation_deg(q1, q2, sym)[0] < 1e-6


def test_generate_run_report_counts_figures_and_flags_none(tmp_path):
    import midas_comprehensive_server as srv
    fn = getattr(srv.generate_run_report, "__wrapped__", srv.generate_run_report)
    out = json.loads(asyncio.run(fn(str(_nf_run(tmp_path)))))
    assert out["status"] == "success" and out["figures"] >= 6
    empty = tmp_path / "empty"; empty.mkdir()
    out2 = json.loads(asyncio.run(fn(str(empty))))
    assert out2["status"] == "warning" and out2["figures"] == 0 and "NO figures" in out2["warning"]


def test_model_never_sees_base64_or_unbounded_tool_output():
    import apexa_agents as A
    blob = "data:image/png;base64," + "A" * 300_000
    out = A.shrink_for_model('{"report_spec": {"png": "' + blob + '"}}')
    assert "base64/binary data omitted" in out and len(out) < 1000
    long = "x " * 200_000
    assert len(A.shrink_for_model(long)) <= A._max_tool_chars() + 300
    msgs = [{"role": "user", "content": "[Tool Result]\n" + blob}]
    A.shrink_messages_in_place(msgs)
    assert len(msgs[0]["content"]) < 1000          # saved sessions are cleaned too
