"""Calibration inputs that decide whether a fit can start: the seed, the dark
stored inside an HDF5 image, and the calibrant guessed from a file name."""
import numpy as np
import pytest

from _calibrate_runner import seed_is_unusable


def test_weak_off_frame_seed_is_unusable():
    # 20-ID CeO2 without a dark: 2 radii, centre far off a 2880^2 frame.
    assert seed_is_unusable({"BC_y": 2938, "BC_z": -3286, "n_measured": 2}, 2880, 2880)


@pytest.mark.parametrize("seed", [
    {"BC_y": 1432, "BC_z": 1342, "n_measured": 2},     # weak but on the frame
    {"BC_y": 2938, "BC_z": -3286, "n_measured": 6},    # offset detector, strong seed
    {"BC_y": 3200, "BC_z": 1400, "n_measured": 3},     # just off the edge
])
def test_other_seeds_are_allowed(seed):
    assert not seed_is_unusable(seed, 2880, 2880)


def test_in_file_dark_is_found_and_zero_placeholders_rejected(tmp_path):
    h5py = pytest.importorskip("h5py")
    from midas_comprehensive_server import _in_file_dark_dataset
    good = tmp_path / "a.h5"
    with h5py.File(good, "w") as h:
        h["exchange/data"] = np.full((3, 4, 4), 500.0)
        h["exchange/data_dark"] = np.full((3, 4, 4), 100.0)
    assert _in_file_dark_dataset(good) == "exchange/data_dark"
    zero = tmp_path / "b.h5"
    with h5py.File(zero, "w") as h:
        h["exchange/data"] = np.full((3, 4, 4), 500.0)
        h["exchange/data_dark"] = np.zeros((3, 4, 4))
    assert _in_file_dark_dataset(zero) == ""
    # the image's own dataset is never taken as its dark
    assert _in_file_dark_dataset(good, explicit="exchange/data") == "exchange/data_dark"


@pytest.mark.parametrize("stem,want", [
    ("ss_cal_sam_009012", "CeO2"),         # stainless steel: no calibrant named
    ("CeO2_10s_42keV_1000mm_sfhv_ome0deg_008998", "CeO2"),
    ("LaB6_00012", "LaB6"), ("Si_powder", "Si"), ("Al_foil_2", "Al"),
    ("sim_run_3", "CeO2"), ("swap_7", "CeO2"),
])
def test_calibrant_from_name_matches_whole_words(stem, want):
    from midas_comprehensive_server import _detect_calibrant_from_name
    assert _detect_calibrant_from_name(stem) == want


def test_runner_accepts_beam_centre_and_in_file_dark():
    from _calibrate_runner import build_parser
    a = build_parser().parse_args(["--image", "x.h5", "--template", "t.txt",
                                   "--output-dir", "o", "--bc-guess", "1431.97", "1341.53",
                                   "--dark-loc", "exchange/data_dark"])
    assert a.bc_guess == [1431.97, 1341.53] and a.dark_loc == "exchange/data_dark"
    b = build_parser().parse_args(["--image", "x.h5", "--template", "t.txt",
                                   "--output-dir", "o"])
    assert b.bc_guess is None and b.dark_loc == ""


def test_ring_window_follows_template_rhod():
    from _calibrate_runner import ring_window_from_rhod
    # 20-ID Varex: RhoD 316700 um at 150 um/px -> 2111 px; the farthest corner
    # from (1432, 1342) is ~2112 px away, so RhoD sets the window, not the cap.
    r = ring_window_from_rhod(316700.0, 150.0, 1432.0, 1342.0, 2880, 2880)
    assert r == pytest.approx(316700.0 / 150.0)
    # capped at the farthest corner
    assert ring_window_from_rhod(9e6, 150.0, 1440.0, 1440.0, 2880, 2880) == \
        pytest.approx((1440 ** 2 * 2) ** 0.5)
    # unknown RhoD or pixel -> no opinion
    assert ring_window_from_rhod(0, 150.0, 1, 1, 10, 10) == 0.0
    assert ring_window_from_rhod(1000.0, 0, 1, 1, 10, 10) == 0.0


def test_series_frames_accepts_several_globs(tmp_path):
    from midas_comprehensive_server import _series_frames
    for d in ("CeO2_sfhv_ome0", "CeO2_sfhv_ome180", "CeO2_lf_ome0"):
        (tmp_path / d).mkdir()
        (tmp_path / d / f"{d}_1.vrx.h5").write_bytes(b"")
    one = _series_frames(str(tmp_path / "CeO2_sfhv_*" / "*.h5"))
    assert len(one) == 2
    two = _series_frames(f"{tmp_path}/CeO2_sfhv_ome0/*.h5, {tmp_path}/CeO2_lf_*/*.h5")
    assert sorted(p.parent.name for p in two) == ["CeO2_lf_ome0", "CeO2_sfhv_ome0"]
    assert len(_series_frames(str(tmp_path / "CeO2_lf_ome0"))) == 1
