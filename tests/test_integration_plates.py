"""A midas-integrate-v2 run folder reports with figures (was: figures 0)."""
import json

import pytest

np = pytest.importorskip("numpy")
h5py = pytest.importorskip("h5py")
tifffile = pytest.importorskip("tifffile")

import apexa_report as R
from apexa_integration_plates import integration_plates


def _run(tmp_path, with_mask=True):
    r = np.arange(4606) * 0.25 + 0.125
    prof = np.exp(-((r - 237.6) / 0.6) ** 2) * 1000 + 10
    with h5py.File(tmp_path / "profiles.h5", "w") as f:
        f["entry/data/r_px"] = r
        f["entry/data/profiles"] = prof[None, :]
    (tmp_path / "apexa_integrate_params.txt").write_text("Lsd 650000\npx 172\nWavelength 0.195824\n")
    img = np.full((40, 30), 50, np.int32)
    tifffile.imwrite(tmp_path / "frame.tif", img)
    if with_mask:
        m = np.zeros((40, 30), np.uint8); m[:, 10] = 1
        tifffile.imwrite(tmp_path / "apexa_mask.tif", m)
    manifest = {"tool": "midas_integrate_2d_to_1d", "status": "success",
                "engine": "midas-integrate-v2", "image_file": str(tmp_path / "frame.tif"),
                "params_used": str(tmp_path / "apexa_integrate_params.txt")}
    (tmp_path / "APEXA_integration.json").write_text(json.dumps(manifest))
    return manifest


def test_profile_has_exact_two_theta_axis(tmp_path):
    _run(tmp_path)
    plates, finds, tiles, _ = integration_plates(str(tmp_path))
    keys = [p.key for p in plates]
    assert keys == ["profile", "mask"]
    assert "2θ = atan(R·px/Lsd)" in plates[0].subtitle
    assert not [f for f in finds if f.severity == "warn"]


def test_report_for_v2_run_has_figures(tmp_path):
    manifest = _run(tmp_path)
    spec = R.build_report(manifest, run_dir=str(tmp_path))
    keys = {p.key for p in spec.plates}
    assert {"profile", "mask", "detector"} <= keys


def test_missing_mask_is_flagged(tmp_path):
    _run(tmp_path, with_mask=False)
    _, finds, _, _ = integration_plates(str(tmp_path))
    assert any("No mask" in f.title for f in finds)


def test_unrelated_folder_gets_nothing(tmp_path):
    assert integration_plates(str(tmp_path)) is None


def test_single_frame_report_does_not_claim_zero_files(tmp_path):
    manifest = _run(tmp_path)
    manifest.update(elapsed_s=8.4, output_format="h5", outputs=[str(tmp_path / "profiles.h5")],
                    dark_subtracted=False,
                    mask={"source": "read_image + module gaps", "n_masked": 202549,
                          "n_pixels": 2476525, "module_gap_zero_fraction": 0.9999})
    spec = R.build_report(manifest, run_dir=str(tmp_path), with_plates=False)
    titles = [f.title for f in spec.findings]
    assert "1 frame integrated" in titles
    assert not any("0 integrated" in t for t in titles)
    assert any(t.startswith("Mask: 202,549 of 2,476,525") for t in titles)
