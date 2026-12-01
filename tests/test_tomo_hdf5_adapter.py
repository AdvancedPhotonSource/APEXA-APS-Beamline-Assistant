from pathlib import Path
import copy

import h5py
import numpy as np
import pytest

from _tomo_hdf5_runner import inspect, make_recipe


@pytest.fixture
def source(tmp_path):
    p = tmp_path / "input" / "scan.h5"
    p.parent.mkdir()
    with h5py.File(p, "w") as h:
        h["exchange/data"] = np.full((8, 12, 16), 50, dtype=np.uint16)
        h["exchange/data_white"] = np.full((2, 12, 16), 100, dtype=np.uint16)
        h["exchange/data_dark"] = np.full((2, 12, 16), 10, dtype=np.uint16)
        h["exchange/data_white_post"] = np.zeros((1, 12, 16), dtype=np.uint16)
        h["exchange/theta"] = np.arange(8.) * 22.5
    return p


def test_placeholder_is_reported_and_not_selected_as_white(source, tmp_path):
    info = inspect(source)
    assert info["datasets"]["/exchange/data_white_post"]["sample_max"] == 0
    cfg = dict(roi=[2, 3, 10, 4], rot_axis=-0.2, path_output="/raw/wrong",
               prefix="../../wrong", scno=[44], suffix=".h5")
    result, memory = make_recipe(cfg, source, tmp_path / "output", info)
    assert result["path_output"] == str(tmp_path / "output/native") + "/"
    assert result["prefix"] == "apexa"
    assert result["ds_bright"] == "/exchange/data_white"
    assert result["norm_average"] == "median"
    assert result["rot_axis"] + result["roi"][2] / 2 == 4.8
    assert "pixel_size_um" not in result
    assert memory > 0


@pytest.mark.parametrize("change", [dict(roi=[0, 0, 20, 4]), dict(rot_axis=float("nan")),
    dict(rot_axis=30), dict(rot_angle=1), dict(pixel_size_um=0), dict(double_fov=True),
    dict(algorithm="sirt"), dict(post_recon_roi=[-1, 0, 4, 4]), dict(nstitch=2)])
def test_unsupported_or_invalid_geometry_is_refused(source, tmp_path, change):
    cfg = dict(roi=[2, 3, 10, 4], rot_axis=-0.2)
    cfg.update(change)
    with pytest.raises(ValueError):
        make_recipe(cfg, source, tmp_path / "output", inspect(source))
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("bad", ["angles", "white", "dark_shape"])
def test_bad_acquisition_inputs_cannot_reach_reconstruction(source, tmp_path, bad):
    info = copy.deepcopy(inspect(source))
    if bad == "angles": info["datasets"]["/exchange/theta"]["strictly_monotonic"] = False
    if bad == "white": info["datasets"]["/exchange/data_white"]["sample_max"] = 0
    if bad == "dark_shape": info["datasets"]["/exchange/data_dark"]["shape"] = [1, 2, 3]
    with pytest.raises(ValueError):
        make_recipe(dict(roi=[2, 3, 10, 4], rot_axis=0), source, tmp_path / "out", info)


@pytest.mark.parametrize("mode,expected", [("mean", (50 - 10) / (70 - 10)),
                                           ("median", (50 - 10) / (100 - 10))])
def test_legacy_normalization_preserves_requested_reference_statistic(mode, expected):
    from types import SimpleNamespace
    from _tomo_native_compat import install_normalization_compatibility
    def legacy(data, flat, dark):
        return (data - dark.mean(axis=0)) / (flat.mean(axis=0) - dark.mean(axis=0))
    engine = SimpleNamespace(normalize=legacy)
    assert install_normalization_compatibility(engine)
    flats = np.broadcast_to(np.array([10., 100., 100.])[:, None, None], (3, 2, 2))
    darks = np.full((3, 2, 2), 10.)
    result = engine.normalize(np.full((4, 2, 2), 50.), flats, darks, averaging=mode)
    np.testing.assert_allclose(result, expected, rtol=1e-6)


def test_modern_normalizer_is_left_unchanged():
    from types import SimpleNamespace
    from _tomo_native_compat import install_normalization_compatibility
    def modern(data, flat, dark, averaging="mean"):
        return data
    engine = SimpleNamespace(normalize=modern)
    assert not install_normalization_compatibility(engine)
    assert engine.normalize is modern


def test_native_worker_count_obeys_allocation():
    from types import SimpleNamespace
    from _tomo_native_compat import cap_native_workers
    engine = SimpleNamespace(recon=lambda data, ncore=None: ncore)
    cap_native_workers(engine, 4)
    assert engine.recon(None) == 4
    assert engine.recon(None, ncore=192) == 4
    assert engine.recon(None, ncore=2) == 2


def test_direct_module_entry_point_obeys_same_cpu_cap(monkeypatch):
    import sys
    from types import SimpleNamespace
    from _tomo_native_compat import cap_native_workers
    def circ_mask(data, axis, ncore=None):
        return ncore
    circ_mask.__module__ = "test_native_tomopy_module"
    module = SimpleNamespace(circ_mask=circ_mask)
    monkeypatch.setitem(sys.modules, circ_mask.__module__, module)
    engine = SimpleNamespace(circ_mask=circ_mask)
    cap_native_workers(engine, 2)
    assert module.circ_mask(None, axis=0) == 2
    assert module.circ_mask is engine.circ_mask
