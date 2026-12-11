"""Forward-model spot-count validation and the ring-crowding calculator."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import apexa_diffraction_limits as L  # noqa: E402
import apexa_forward_validation as FV  # noqa: E402

G = dict(space_group=225, lattice=[3.5935], wavelength_A=0.172979, lsd_um=1450252.875, px_um=200.0,
         r_max_px=1020.0)


def test_crowding_follows_multiplicity_over_radius():
    c = L.ring_crowding(**G, n_grains=1000, rotation_deg=1.0, spot_px=3.0)
    r = {"".join(map(str, x["hkl"])): x for x in c["rings"]}
    # 200 (m=6) is the least crowded of the first three rings, 111 (m=8, small r) the most
    assert r["200"]["image_isolated_fraction"] > r["220"]["image_isolated_fraction"]
    assert r["111"]["crowding_m_cos_over_r"] > r["200"]["crowding_m_cos_over_r"]
    # expected spots: N m cos(theta)/2 * (2/pi) * rotation
    th = math.radians(r["111"]["two_theta_deg"] / 2)
    assert r["111"]["image_spots"] == pytest.approx(1000 * 8 * math.cos(th) / 2 * math.radians(2 / math.pi))


def test_limit_is_where_the_target_is_met():
    c = L.ring_crowding(**G, n_grains=1000, rotation_deg=1.0, spot_px=3.0, target_isolated=0.9)
    nmax = c["image"]["max_grains"]
    c2 = L.ring_crowding(**G, n_grains=nmax, rotation_deg=1.0, spot_px=3.0, target_isolated=0.9)
    assert c2["image"]["isolated_fraction_limiting_ring"] == pytest.approx(0.9, rel=1e-6)


def test_beam_wider_than_sample_illuminates_the_sample_width():
    assert L.illuminated_volume_um3(1700, 150, 1000, sample_width_um=1000) == 1000 * 150 * 1000
    assert L.illuminated_volume_um3(100, 25, 1000, sample_width_um=1000) == 100 * 25 * 1000


def test_advise_moves_from_grain_resolved_to_smaller_beam_to_powder():
    kw = dict(G, beam_h_um=1000, beam_v_um=150, thickness_um=1000, omega_step_deg=0.1, spot_px=3.0)
    assert L.advise(**kw, grain_diameter_um=200)["recommendation"] == "grain-resolved"
    a = L.advise(**kw, grain_diameter_um=20, min_beam_h_um=10, min_beam_v_um=5)
    assert a["recommendation"] == "grain-resolved with a smaller beam" and a["beam_needed_um"][0] < 1000
    p = L.advise(**kw, grain_diameter_um=0.5, min_beam_h_um=50, min_beam_v_um=20)
    assert p["recommendation"] == "powder"
    assert any("acceptance" in s for s in p["assumptions"])


def test_missing_beam_is_an_error_not_a_guess(tmp_path):
    cls = {"measurement": {"beam_um": [0, 0]}, "phases": []}
    with pytest.raises(ValueError, match="beam"):
        FV.build_job(cls, grains_csv="x")


def _random_grains(path, n, seed=1):
    rng = np.random.default_rng(seed)
    q = rng.normal(size=(n, 4)); q /= np.linalg.norm(q, axis=1)[:, None]
    w, x, y, z = q.T
    O = np.stack([1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w),
                  2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w),
                  2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)], 1)
    P = np.c_[rng.uniform(-300, 300, n), rng.uniform(-300, 300, n), rng.uniform(-50, 50, n)]
    with open(path, "w") as f:
        f.write("%GrainID\tO11\tO12\tO13\tO21\tO22\tO23\tO31\tO32\tO33\tX\tY\tZ\tGrainRadius\n")
        for i in range(n):
            f.write("\t".join([str(i + 1)] + [f"{v:.6f}" for v in O[i]] + [f"{v:.3f}" for v in P[i]] + ["10"]) + "\n")


def test_acceptance_is_recovered_from_counts_made_with_it(tmp_path):
    pytest.importorskip("midas_diffract")
    pytest.importorskip("midas_hkls")
    gcsv = tmp_path / "Grains.csv"
    _random_grains(gcsv, 600)
    par = tmp_path / "ps.txt"
    par.write_text("BC 1021.3 1028.1\nNrPixels 2048\n")
    phase = {"name": "Ni", "space_group": 225, "lattice": [3.5935],
             "rings": [{"hkl": h, "two_theta_deg": t, "peak_fwhm_px": 3.0}
                       for h, t in (([1, 1, 1], 4.79), ([2, 0, 0], 5.53), ([2, 2, 0], 7.82))]}
    cls = {"measurement": {"beam_um": [800, 120], "omega_range_deg": 1.0}, "phases": [phase],
           "param_file": str(par), "wavelength_A": 0.172979, "lsd_um": 1450252.875, "px_um": 200.0}
    # "Measured" counts: the forward model itself at acceptance 0.1 deg, one window.
    job = FV.build_job(cls, grains_csv=str(gcsv), omega_start_deg=10.0, acceptance_deg=[0.1])
    job.pop("_phase"); job.pop("_spot_note")
    jf = tmp_path / "j.json"; jf.write_text(json.dumps(job))
    import subprocess
    fwd = json.loads(subprocess.run([sys.executable, str(FV.RUNNER), str(jf)], capture_output=True,
                                    text=True).stdout)
    for r, fr in zip(phase["rings"], fwd["rings"]):
        r.update(n_spots=int(round(fr["counts"]["centre@0.1"]["runs"]["mean"])), spot_counting="resolved")
        r["class"] = "spotty"
    cpath = tmp_path / "pattern_classification.json"; cpath.write_text(json.dumps(cls))
    FV._INTERP = (sys.executable, "")
    out = FV.validate(str(cpath), str(gcsv), str(tmp_path / "val"), omega_start_deg=10.0,
                      acceptance_deg=[0.0, 0.05, 0.1, 0.2, 0.5])
    assert out["status"] == "success", out
    fits = [r["acceptance_fit_deg"] for r in out["rings"] if r.get("acceptance_fit_deg") is not None]
    assert len(fits) == 3 and all(abs(a - 0.1) < 0.03 for a in fits)
    assert out["verdict"]["rings_agree"]
