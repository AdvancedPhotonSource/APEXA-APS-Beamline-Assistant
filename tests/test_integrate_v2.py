"""Integration follows the MIDAS manual (calibrate-integrate §5)."""
import json
import os
import sys
from pathlib import Path

import pytest

import apexa_integrate_v2 as V


def _plan(tmp_path, **kw):
    args = dict(image=tmp_path / "f[1].tiff", params=tmp_path / "p.txt", out_dir=tmp_path / "o",
                output_format="csv", dark=None, mask=tmp_path / "m.tif", device="cpu",
                one_cli="/env/bin/midas-integrate-v2",
                batch_cli="/env/bin/midas-integrate-v2-batch")
    args.update(kw)
    return V.plan(**args)


def test_csv_is_manual_5a_with_mask_and_v1_binaries(tmp_path):
    cmd = _plan(tmp_path)
    assert cmd[0].endswith("midas-integrate-v2")
    for a in ("--mode", "subpixel", "-K", "2", "--mask", "--v1-out", "--device"):
        assert a in cmd


def test_h5_uses_batch_out_format_and_escapes_glob(tmp_path):
    cmd = _plan(tmp_path, output_format="h5")
    assert cmd[0].endswith("midas-integrate-v2-batch")
    assert cmd[cmd.index("--out-format") + 1] == "h5"
    assert cmd[cmd.index("--image-glob") + 1].endswith("f[[]1].tiff")


def test_batch_formats_refuse_a_dark(tmp_path):
    with pytest.raises(V.V2Refused, match="no --dark"):
        _plan(tmp_path, output_format="h5", dark=tmp_path / "d.tif")


def test_h5_stacked_needs_hdf5_input(tmp_path):
    with pytest.raises(V.V2Refused, match="h5-stacked"):
        _plan(tmp_path, output_format="h5-stacked")
    cmd = _plan(tmp_path, output_format="h5-stacked", image=tmp_path / "s.h5")
    assert "--hdf5" in cmd


def test_unknown_format_refused(tmp_path):
    with pytest.raises(V.V2Refused):
        _plan(tmp_path, output_format="tiff")


def test_overrides_replace_and_append(tmp_path):
    src = tmp_path / "p.txt"
    src.write_text("Lsd 650000\nEtaMin -170\nEtaMin -160\n")
    dst = tmp_path / "q.txt"
    V._set_params(src, dst, {"EtaMin": -180.0, "EtaMax": 180.0})
    assert dst.read_text().splitlines() == ["Lsd 650000", "EtaMin -180.0", "EtaMax 180.0"]


def _fake_env(tmp_path, n_masked=5):
    b = tmp_path / "bin"; b.mkdir()
    one = b / "midas-integrate-v2"
    one.write_text("#!/bin/sh\nfor a; do case $prev in --out) touch \"$a\";; --v1-out) touch \"$a/lineout.bin\";; esac; prev=$a; done\necho done\n")
    py = b / "python"
    py.write_text(f"#!/bin/sh\ntouch \"$4\"\necho '{json.dumps({'n_masked': n_masked, 'n_pixels': 100, 'shape': [10, 10]})}'\n")
    for f in (one, py):
        f.chmod(0o755)
    return b, py


def test_run_builds_mask_and_reports_outputs(tmp_path):
    b, py = _fake_env(tmp_path)
    img = tmp_path / "f.tiff"; img.write_bytes(b"x")
    par = tmp_path / "p.txt"; par.write_text("Lsd 1\n")
    res = V.run(image=img, params=par, out_dir=tmp_path / "out", overrides={"EtaMin": -180},
                search_path=str(b), python=str(py), env=dict(os.environ))
    assert res["engine"] == "midas-integrate-v2" and res["status"] == "success"
    assert res["mask"]["n_masked"] == 5 and "--mask" in res["command"]
    assert any(o.endswith("lineout.bin") for o in res["outputs"])
    assert res["params_used"].endswith("apexa_integrate_params.txt")


def test_run_unavailable_without_cli(tmp_path):
    with pytest.raises(V.V2Unavailable):
        V.run(image=tmp_path / "f.tiff", params=tmp_path / "p.txt", out_dir=tmp_path / "o",
              search_path=str(tmp_path), python=None, env={})


def test_params_maskfile_is_used(tmp_path):
    b, py = _fake_env(tmp_path)
    m = tmp_path / "det_mask.tif"; m.write_bytes(b"m")
    img = tmp_path / "f.tiff"; img.write_bytes(b"x")
    par = tmp_path / "p.txt"; par.write_text(f"MaskFile {m.name}\n")
    res = V.run(image=img, params=par, out_dir=tmp_path / "out",
                search_path=str(b), python=str(py), env=dict(os.environ))
    assert res["mask"]["source"].startswith("MaskFile")
    assert str(m) in res["command"]


def test_mask_builder_masks_signed_pilatus_gaps(tmp_path):
    """read_image returns no mask for a signed frame; -1/-2 must still be masked."""
    np = pytest.importorskip("numpy")
    tifffile = pytest.importorskip("tifffile")
    pkg = tmp_path / "midas_calibrate_v2" / "io"
    pkg.mkdir(parents=True)
    (tmp_path / "midas_calibrate_v2" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "readers.py").write_text(           # mirrors readers.py for int32 input
        "import tifffile\n"
        "def read_image(p, return_mask=False, bad_value='auto'):\n"
        "    a = tifffile.imread(p).astype(float)\n"
        "    return (a, None) if return_mask else a\n")
    img = np.full((4, 5), 10, np.int32)
    img[0, 0], img[1, 2] = -1, -2
    tifffile.imwrite(tmp_path / "f.tif", img)
    env = dict(os.environ, PYTHONPATH=str(tmp_path))
    info = V.build_mask(tmp_path / "f.tif", tmp_path / "m.tif", python=sys.executable, env=env)
    assert info["n_masked"] == 2
    assert tifffile.imread(tmp_path / "m.tif").sum() == 2
