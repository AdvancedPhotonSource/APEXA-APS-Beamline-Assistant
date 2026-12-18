"""_forward_count_runner against a stand-in forward model (tests/fake_midas):
beam-height averaging, per-ring merge widths, detector arc, grain subsetting."""
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("torch")
FAKE = Path(__file__).parent / "fake_midas"
sys.path.insert(0, str(FAKE))
import midas_diffract as fake_md  # noqa: E402
sys.path.remove(str(FAKE))

import apexa_forward_validation as FV  # noqa: E402


def _grains(path, n=400, seed=1):
    rng = np.random.default_rng(seed)
    hdr = ("%GrainID O11 O12 O13 O21 O22 O23 O31 O32 O33 X Y Z a b c alpha beta gamma "
           "DiffPos DiffOme DiffAngle GrainRadius Confidence")
    lines = [hdr]
    for i in range(n):
        x, y = rng.uniform(-400, 400, 2)
        z = rng.uniform(-75, 75)
        lines.append(f"{i+1} 1 0 0 0 1 0 0 0 1 {x:.3f} {y:.3f} {z:.3f} 3.59 3.59 3.59 90 90 90 "
                     f"0 0 0 12.0 0.9")
    path.write_text("\n".join(lines) + "\n")


def _run(job, tmp_path):
    jf = tmp_path / "job.json"
    jf.write_text(json.dumps(job))
    env = dict(os.environ, PYTHONPATH=str(FAKE) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    r = subprocess.run([sys.executable, str(FV.RUNNER), str(jf)], capture_output=True, text=True, env=env)
    out = json.loads(r.stdout)
    assert out["status"] == "success", (out, r.stderr[-2000:])
    return out


def _job(gcsv, **beam):
    b = {"h_um": 100.0, "v_um": 25.0, "y_um": 0.0, "z_um": 0.0}
    b.update(beam)
    return {"grains_csv": str(gcsv), "space_group": 225, "lattice": [3.59], "wavelength_A": 0.173,
            "lsd_um": 1.0e6, "px_um": 200.0, "bc_px": [1024, 1024], "n_pixels": [2048, 2048],
            "beam": b, "window": {"range_deg": 1.0, "omega_start_deg": 10.0},
            "acceptance_deg": [0.0, 0.5], "spot_px": 3.0}


def test_unknown_height_is_averaged_over_the_map(tmp_path):
    g = tmp_path / "Grains.csv"; _grains(g)
    out = _run(_job(g, z_um=None), tmp_path)
    assert out["n_positions"] == 5
    out1 = _run(_job(g, z_um=0.0), tmp_path)
    assert out1["n_positions"] == 1


def test_ring_counted_with_the_classifiers_bins(tmp_path):
    g = tmp_path / "Grains.csv"; _grains(g)
    job = _job(g); job["ring_bins"] = {"111": {"bin_deg": 0.95, "spot_px": 4.0}}
    out = _run(job, tmp_path)
    c = {"".join(map(str, r["hkl"])): r["counting"] for r in out["rings"]}
    r111 = 1.0e6 * math.tan(2 * 0.040) / 200.0
    assert c["111"]["eta_bin_deg"] == pytest.approx(0.95)
    assert c["111"]["spot_deg"] == pytest.approx(math.degrees(4.0 / r111))
    assert "merge_deg" in c["200"]                       # no bins given: old rule
    assert "frac" in out["rings"][0]["counts"]["centre@0"]


def test_bin_runs_matches_the_classifier_rule():
    sys.path.insert(0, str(Path(FV.RUNNER).parent))
    import _forward_count_runner as R
    assert R.bin_runs([], 1.0, 0.5) == (0, 0.0)
    assert R.bin_runs([0.2, 10.2], 1.0, 0.1)[0] == 2           # far apart: two runs
    assert R.bin_runs([0.2, 1.2], 1.0, 0.1)[0] == 1            # adjacent bins: one run
    assert R.bin_runs([0.2, 2.2], 1.0, 0.1)[0] == 2            # an empty bin between: two
    assert R.bin_runs([179.9, -179.9], 1.0, 0.1)[0] == 1       # wraps around the circle
    n, f = R.bin_runs(np.linspace(-180, 180, 400, endpoint=False), 1.0, 0.5)
    assert n == 1 and f == 1.0                                 # saturated ring: one run


def test_detector_arc(tmp_path):
    g = tmp_path / "Grains.csv"; _grains(g)
    centred = _run(_job(g), tmp_path)
    assert all(r["detector_arc_fraction"] == pytest.approx(1.0) for r in centred["rings"])
    job = _job(g); job["bc_px"] = [100, 1024]
    edge = _run(job, tmp_path)
    assert all(r["detector_arc_fraction"] < 0.75 for r in edge["rings"])


def test_counts_match_brute_force(tmp_path):
    g = tmp_path / "Grains.csv"; _grains(g)
    out = _run(_job(g), tmp_path)
    rows = [l.split() for l in g.read_text().splitlines()[1:]]
    pos = np.array([[float(r[10]), float(r[11]), float(r[12])] for r in rows])
    n = len(rows)
    om, et, _ = fake_md.spots_for(n, 26)
    w = np.degrees(om.numpy()); e = et.numpy()
    wc = math.radians(10.5)
    ylab = pos[:, 0] * math.sin(wc) + pos[:, 1] * math.cos(wc)
    sel = (np.abs(ylab) <= 50) & (np.abs(pos[:, 2]) <= 12.5)
    grain_of = np.concatenate([np.arange(n), np.arange(n)])
    col = np.arange(26) < 8                                   # ring 111
    d = (w - 10.5 + 180) % 360 - 180
    m = (np.abs(d) <= 0.5) & sel[grain_of][:, None] & col[None, :]
    assert out["rings"][0]["counts"]["centre@0"]["spots"]["mean"] == m.sum()
    assert out["grains_in_beam"]["centre"]["mean"] == sel.sum()


def test_validate_reports_assumptions(tmp_path, monkeypatch):
    g = tmp_path / "Grains.csv"; _grains(g)
    par = tmp_path / "ps.txt"; par.write_text("BC 1024 1024\nNrPixels 2048\n")
    rings = []
    for (h, m, t), n in zip(fake_md.RINGS, (6, 5, 9)):
        rings.append({"hkl": list(h), "two_theta_deg": math.degrees(2 * t), "n_spots": n,
                      "spot_fraction": 0.02, "coverage": 0.9, "eta_bin_deg": 0.25,
                      "class": "spotty", "spot_counting": "resolved", "peak_fwhm_px": 3.0})
    cls = {"measurement": {"beam_um": [100, 25], "omega_range_deg": 1.0},
           "phases": [{"name": "Ni", "space_group": 225, "lattice": [3.59], "rings": rings}],
           "param_file": str(par), "wavelength_A": 0.173, "lsd_um": 1.0e6, "px_um": 200.0}
    cp = tmp_path / "pattern_classification.json"; cp.write_text(json.dumps(cls))
    monkeypatch.setattr(FV, "_INTERP", (sys.executable, ""), raising=False)
    monkeypatch.setenv("PYTHONPATH", str(FAKE))
    out = FV.validate(str(cp), str(g), str(tmp_path / "val"), omega_start_deg=10.0,
                      acceptance_deg=[0.0, 0.5, 1.0, 2.0])
    assert out["status"] == "success", out
    txt = " ".join(out["assumptions"])
    assert "averaged over 5 beam centres" in txt and "classifier's own rule" in txt
    r = out["rings"][0]
    assert r.get("coverage_scale") == pytest.approx(0.9)
