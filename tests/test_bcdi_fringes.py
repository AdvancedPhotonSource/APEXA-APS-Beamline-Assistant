"""Fringe sizing before phasing (apexa_bcdi.fringe_size, estimate_bcdi_fringes)
and the report fallback that embeds a run's own saved figures."""
import asyncio
import json
import math
from pathlib import Path

import numpy as np
import pytest

import apexa_bcdi as B


def _sinc2(u):
    return np.sinc(u) ** 2          # zeros at integer u: period 1 in u


def _scan(px=7.0, py=9.0, pk=4.0, n=41, H=160, W=160, I0=4e5, seed=0, hot=True):
    """Separable sinc² rocking scan: fringe period px (cols), py (rows), pk (frames)."""
    rng = np.random.default_rng(seed)
    k = np.arange(n)[:, None, None]
    y = np.arange(H)[None, :, None]
    x = np.arange(W)[None, None, :]
    lam = I0 * _sinc2((x - 80.3) / px) * _sinc2((y - 77.6) / py) * _sinc2((k - 20.2) / pk) + 0.02
    f = rng.poisson(lam).astype(np.uint32)
    dark = np.zeros((H, W), np.float32)
    if hot:
        dark[10, 10] = 500          # hot in the dark
        f[:, 10, 10] += 500
        f[:, 150, 20] += 300        # bright in every frame, not in the dark
    return f, dark


def test_period_recovered_along_both_detector_axes():
    f, dark = _scan()
    r = B.fringe_size(f, dark=dark, wavelength_A=0.2953, L_m=14.5, pixel_um=55.0)
    assert r["status"] == "success"
    assert r["peak_pixel_yx"] == [78, 80] or abs(r["peak_pixel_yx"][1] - 80) <= 1
    for key, true in (("along_x", 7.0), ("along_y", 9.0)):
        fm = r[key]
        assert fm["status"] == "resolved", fm
        assert abs(fm["period_px"] - true) / true < 0.12, (key, fm["period_px"])
        lamL = 0.2953e-10 * 14.5
        assert fm["size_um"] == pytest.approx(lamL / (fm["period_px"] * 55e-6) * 1e6)
    assert r["masked_pixels"]["hot_in_dark"] >= 1 and r["masked_pixels"]["persistent"] >= 1
    assert r["max_phaseable_size_um"] == pytest.approx(0.2953e-10 * 14.5 / (2 * 55e-6) * 1e6)


def test_bright_peak_pixels_are_not_masked():
    # masking by a frame's own brightness punched holes in the peak (a real failure)
    f, dark = _scan()
    r = B.fringe_size(f, dark=dark)
    assert r["masked_in_peak_roi"] == 0


def test_shot_noise_alone_is_not_fringes():
    rng = np.random.default_rng(3)
    n, H, W = 21, 100, 100
    k = np.arange(n)[:, None, None]
    y = np.arange(H)[None, :, None]
    x = np.arange(W)[None, None, :]
    # smooth Gaussian peak, ~1 count/pixel in the wings: no fringes exist
    lam = 40 * np.exp(-((x - 50) ** 2 + (y - 50) ** 2) / (2 * 15 ** 2)) * np.exp(-((k - 10) ** 2) / 8) + 0.5
    f = rng.poisson(lam).astype(np.uint32)
    r = B.fringe_size(f)
    for key in ("along_x", "along_y"):
        assert r[key]["status"] in ("not_resolved", "central_lobe_only", "inconsistent")
        assert r[key]["status"] != "resolved"


def test_no_geometry_gives_periods_only():
    f, dark = _scan()
    r = B.fringe_size(f, dark=dark)
    assert "period_px" in r["along_x"] and "size_um" not in r["along_x"]
    titles = [x["title"] for x in B.fringe_findings(r)]
    assert any("geometry incomplete" in t for t in titles)


def test_rocking_direction_from_omega():
    f, dark = _scan()
    w = 52.0 + 0.002 * np.arange(f.shape[0])
    r = B.fringe_size(f, dark=dark, omega_deg=w, wavelength_A=0.2953, two_theta_deg=6.0)
    rk = r["rocking"]
    assert rk["axis_unit"] == "deg" and rk["peak_at"] == pytest.approx(52.0 + 0.002 * 20, abs=0.0021)
    assert rk["fringes"]["status"] == "resolved"
    assert abs(rk["fringes"]["period_px"] - 4.0) < 0.6
    dw = math.radians(rk["fringes"]["period_px"] * 0.002)
    assert rk["size_um"] == pytest.approx(0.2953e-4 / (2 * math.sin(math.radians(3.0)) * dw))


def test_truncated_rocking_curve_is_flagged():
    f, dark = _scan()
    r = B.fringe_size(f[:22], dark=dark)
    assert r["rocking"].get("truncated")
    assert any("not fully covered" in x["title"] for x in B.fringe_findings(r))


def test_geometry_from_cohere_xyz():
    g = B.geometry_from(detector_xyz_mm=[1476.25, 510.62, 14500.0])
    assert g["L_m"] == pytest.approx(math.sqrt(1476.25**2 + 510.62**2 + 14500**2) / 1000)
    assert g["two_theta_deg"] == pytest.approx(math.degrees(math.atan(math.hypot(1476.25, 510.62) / 14500)))


def test_lint_warns_when_20ide_has_no_detector_position():
    confs = {"config": {"working_dir": "/w", "experiment_id": "e", "scan": "1", "beamline": "aps_20ide"},
             "config_instr": {"data_dir": "/d", "diffractometer": "20ide", "energy": 42.0}}
    assert any(t["key"] == "DetZ" for t in B.lint_experiment(confs, {}))
    confs["config_instr"].update(DetX=1.0, DetY=2.0, DetZ=14500.0)
    assert not any(t["key"] == "DetZ" for t in B.lint_experiment(confs, {}))


# ── files and the MCP tool ──────────────────────────────────────────────────

def _write_scan(folder: Path):
    h5py = pytest.importorskip("h5py")
    f, dark = _scan()
    stem = "gr1_s2_ome52_os0p002_fr41_e3"
    scan = folder / f"{stem}_000512.lmd.h5"
    with h5py.File(scan, "w") as h:
        h["exchange/data"] = f
        h["exchange/theta"] = (52.0 + 0.002 * np.arange(f.shape[0])).astype(np.float32)
        h["instrument/HEM/Energy"] = np.array([41.9885])
    for tag, num in (("dark_before", 511), ("dark_after", 513), ("dark_before", 400)):
        with h5py.File(folder / f"{stem}_{tag}_{num:06d}.lmd.h5", "w") as h:
            h["exchange/data"] = np.repeat(dark[None], 3, axis=0).astype(np.uint32)
    return scan


def test_nearest_darks(tmp_path):
    scan = _write_scan(tmp_path)
    names = [Path(p).name for p in B.nearest_darks(scan)]
    assert names == [n for n in names if "000400" not in n] and len(names) == 2


def test_estimate_tool_reads_file_and_states_sources(tmp_path):
    pytest.importorskip("h5py")
    import bcdi_server as S
    scan = _write_scan(tmp_path)
    out = tmp_path / "analysis"
    r = json.loads(asyncio.run(S.estimate_bcdi_fringes(
        str(scan), detector_distance_m=14.5, pixel_um=55.0, output_dir=str(out))))
    assert r["status"] == "success"
    assert r["sources"]["energy"] == "instrument/HEM/Energy"
    assert r["sources"]["L"].startswith("detector_distance_m")
    assert len(r["sources"]["dark"]) == 2
    assert r["along_x"]["status"] == "resolved" and "size_um" in r["along_x"]
    assert "profile" not in r["along_x"]                       # trimmed in the reply
    assert "cohere_metadata_note" in r                          # Det* absent at cohere's paths
    assert "no_rocking_size_because" in r
    saved = json.loads(Path(r["written"]).read_text())
    assert saved["along_x"]["profile"]                          # kept in the file


def test_estimate_tool_refuses_size_without_pixel(tmp_path):
    pytest.importorskip("h5py")
    import bcdi_server as S
    scan = _write_scan(tmp_path)
    r = json.loads(asyncio.run(S.estimate_bcdi_fringes(str(scan), detector_distance_m=14.5)))
    assert "pixel size" in r["no_size_because"] and "size_um" not in r["along_x"]


def test_fringe_plates_and_report(tmp_path):
    pytest.importorskip("matplotlib")
    pytest.importorskip("h5py")
    import bcdi_server as S
    from apexa_workflow_plates import bcdi_fringe_plates
    scan = _write_scan(tmp_path)
    out = tmp_path / "analysis"
    asyncio.run(S.estimate_bcdi_fringes(str(scan), detector_distance_m=14.5, pixel_um=55.0,
                                        output_dir=str(out)))
    plates, finds, tiles, meta = bcdi_fringe_plates(str(out))
    assert plates and plates[0].png_b64
    assert any(t.key == "D along x" and "µm" in t.value for t in tiles)
    assert any("resolved" in f.title for f in finds)


# ── report: a run nobody has a provider for still shows its figures ─────────

def test_report_embeds_saved_figures_when_no_provider(tmp_path):
    pytest.importorskip("matplotlib")
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from apexa_report import build_report
    fig, ax = plt.subplots()
    ax.plot([0, 1], [1, 0])
    fig.savefig(tmp_path / "my_lineouts.png")
    plt.close(fig)
    (tmp_path / "notes.json").write_text("{}")
    spec = build_report({"status": "success", "tool": ""}, run_dir=str(tmp_path))
    assert [p.key for p in spec.plates] == ["saved_fig_0"]
    assert "not redrawn" in spec.plates[0].subtitle


def test_saved_figures_not_used_when_a_provider_draws(tmp_path):
    pytest.importorskip("matplotlib")
    pytest.importorskip("h5py")
    import bcdi_server as S
    from apexa_report import build_report
    scan = _write_scan(tmp_path)
    out = tmp_path / "analysis"
    asyncio.run(S.estimate_bcdi_fringes(str(scan), detector_distance_m=14.5, pixel_um=55.0,
                                        output_dir=str(out)))
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(); fig.savefig(out / "extra.png"); plt.close(fig)
    spec = build_report({"status": "success", "tool": ""}, run_dir=str(out))
    keys = [p.key for p in spec.plates]
    assert any(k.startswith("bcdi_fringes_") for k in keys)
    assert not any(k.startswith("saved_fig_") for k in keys)
