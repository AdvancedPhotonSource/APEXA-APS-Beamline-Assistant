"""Blank embedded darks, separate before/after dark files, the classifier's
lattice offset, and the stale-code warning."""
import json
import math

import numpy as np
import pytest

import apexa_pattern_classify as PC
from apexa_code_version import StaleCodeCheck, git_head

h5py = pytest.importorskip("h5py")


def _h5(path, data=None, dark=None):
    with h5py.File(path, "w") as f:
        if data is not None:
            f.create_dataset("exchange/data", data=np.asarray(data, np.float32))
        if dark is not None:
            f.create_dataset("exchange/data_dark", data=np.asarray(dark, np.float32))
    return str(path)


def test_find_dark_files_picks_nearest_before_and_after(tmp_path):
    img = _h5(tmp_path / "wheel1_sample10_012488.vrx.h5", np.ones((1, 4, 4)))
    _h5(tmp_path / "wheel1_sample10_dark_before_012487.vrx.h5")
    _h5(tmp_path / "wheel1_sample10_dark_after_012493.vrx.h5")
    _h5(tmp_path / "wheel1_sample10_dark_after_012500.vrx.h5")
    _h5(tmp_path / "wheel1_sample1_dark_before_012400.vrx.h5")   # another sample
    _h5(tmp_path / "wheel1_sample10_012489.vrx.h5")               # not a dark
    got = PC.find_dark_files(img)
    assert got["before"].endswith("sample10_dark_before_012487.vrx.h5")
    assert got["after"].endswith("sample10_dark_after_012493.vrx.h5")


def test_blank_embedded_dark_falls_back_to_mean_of_separate_files(tmp_path):
    img = _h5(tmp_path / "s_000010.h5", np.full((1, 4, 4), 100.0), dark=np.zeros((1, 4, 4)))
    _h5(tmp_path / "s_dark_before_000009.h5", np.zeros((1, 4, 4)), dark=np.full((2, 4, 4), 60.0))
    _h5(tmp_path / "s_dark_after_000011.h5", np.zeros((1, 4, 4)), dark=np.full((2, 4, 4), 64.0))
    assert PC.embedded_dark(img, "auto") == ""          # all-zero stored dark is skipped
    dk = PC.resolve_dark(img, str(tmp_path / "out"))
    assert "blank" in dk["description"] and "mean of" in dk["description"]
    with h5py.File(dk["dark_file"]) as f:
        assert f["exchange/data"].shape == (1, 4, 4)
        assert np.allclose(f["exchange/data"][0], 62.0)
    # the cached file reads back as one frame, whatever skip the image uses
    assert np.allclose(PC._read_frames_basic(dk["dark_file"], 3, 0), 62.0)


def test_real_embedded_dark_is_still_used(tmp_path):
    img = _h5(tmp_path / "s_000010.h5", np.full((1, 4, 4), 100.0),
              dark=np.arange(16, dtype=float).reshape(1, 4, 4))
    _h5(tmp_path / "s_dark_after_000011.h5", dark=np.full((1, 4, 4), 64.0))
    dk = PC.resolve_dark(img, str(tmp_path / "out"))
    assert dk["dark_location"] == "exchange/data_dark" and not dk["dark_file"]


def test_explicit_dark_file_wins(tmp_path):
    img = _h5(tmp_path / "s_000010.h5", np.ones((1, 4, 4)))
    dk = PC.resolve_dark(img, str(tmp_path), dark_file="/x/d.h5")
    assert dk["dark_file"] == "/x/d.h5"


def test_lattice_offset_recovers_a_shifted_phase():
    wl = 0.1729
    ring_d = [2.0268, 1.4332, 1.1702, 1.0134, 0.9064]      # bcc Fe, CIF
    peak_d = [d * 1.0025 for d in ring_d]                   # sample 0.25% larger
    tol = 0.01
    off = PC.lattice_offset(ring_d, peak_d, wl, tol)
    assert off["offset"] == pytest.approx(0.0025, abs=0.0004)
    assert off["rings_matched"] == 5 and off["rings_matched_at_zero"] < 5


def test_lattice_offset_ignores_a_couple_of_chance_peaks():
    off = PC.lattice_offset([2.0, 1.4], [2.01], 0.1729, 0.01)
    assert off["offset"] == 0.0
    # two rings that line up at -0.7% (chance) do not move the phase
    off = PC.lattice_offset([2.0, 1.4, 1.0], [2.0 * 0.993, 1.4 * 0.993], 0.1729, 0.01)
    assert off["offset"] == 0.0


def test_shift_ring_moves_two_theta():
    rg = {"d_A": 2.0, "two_theta_deg": PC._tth_of_d(2.0, 0.17)}
    sh = PC.shift_ring(rg, 0.01, 0.17)
    assert sh["d_A"] == pytest.approx(2.02) and sh["two_theta_deg"] < rg["two_theta_deg"]
    assert sh["d_A_cif"] == 2.0


def _fake_repo(tmp_path, sha):
    g = tmp_path / ".git"
    (g / "refs" / "heads").mkdir(parents=True)
    (g / "HEAD").write_text("ref: refs/heads/main\n")
    (g / "refs" / "heads" / "main").write_text(sha + "\n")
    return g


def test_stale_code_warning_after_head_moves(tmp_path, monkeypatch):
    import apexa_code_version as CV
    monkeypatch.setattr(CV, "CHECK_EVERY_S", 0.0)
    g = _fake_repo(tmp_path, "a" * 40)
    chk = StaleCodeCheck(tmp_path)
    assert chk.annotate('{"status": "ok"}') == '{"status": "ok"}'
    (g / "refs" / "heads" / "main").write_text("b" * 40 + "\n")
    out = json.loads(chk.annotate('{"status": "ok"}'))
    assert "aaaaaaa" in out["stale_code_warning"] and "bbbbbbb" in out["stale_code_warning"]
    assert "OLD code" in chk.annotate("plain text")
    monkeypatch.setenv("APEXA_STALE_CODE_WARNING", "0")
    assert chk.annotate("plain") == "plain"


def test_git_head_reads_worktree_and_packed_refs(tmp_path):
    common = tmp_path / "main" / ".git"
    (common / "worktrees" / "w").mkdir(parents=True)
    (common / "packed-refs").write_text("# pack\n" + "c" * 40 + " refs/heads/dev\n")
    wt = common / "worktrees" / "w"
    (wt / "HEAD").write_text("ref: refs/heads/dev\n")
    (wt / "commondir").write_text("../..\n")
    repo = tmp_path / "wt"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {wt}\n")
    assert git_head(repo) == "c" * 40
    assert git_head(tmp_path / "nowhere") is None


def test_explicit_dark_file_with_blank_main_dataset_reads_its_dark(tmp_path):
    img = _h5(tmp_path / "s_000010.h5", np.full((1, 4, 4), 100.0))
    d = _h5(tmp_path / "s_dark_before_000009.h5", np.zeros((1, 4, 4)), dark=np.full((3, 4, 4), 61.0))
    dk = PC.resolve_dark(img, str(tmp_path / "out"), dark_file=d)
    assert "exchange/data_dark" in dk["description"]
    with h5py.File(dk["dark_file"]) as f:
        assert np.allclose(f["exchange/data"][0], 61.0)


def test_lattice_offset_rejects_chance_alignment_in_a_crowded_pattern():
    # 60 random peaks: a 6-ring phase finds a few hits somewhere in +-1% by chance
    rng = np.random.default_rng(3)
    wl = 0.1729
    peak_d = list(wl / (2 * np.sin(np.radians(rng.uniform(2, 15, 60) / 2))))
    ring_d = [2.40, 1.70, 1.39, 1.20, 1.07, 0.98]
    off = PC.lattice_offset(ring_d, peak_d, wl, 0.02)
    assert off["offset"] == 0.0 or off["chance_probability"] <= 0.01
    assert "chance_probability" in off


def test_negative_float_tiff_is_clipped_before_the_uint32_converter(tmp_path):
    tifffile = pytest.importorskip("tifffile")
    import midas_comprehensive_server as M
    from pathlib import Path
    a = np.full((8, 8), 300.0, np.float32)
    a[0, 0], a[1, 1] = -5786.0, -0.4
    src = tmp_path / "s_000012.tif"
    tifffile.imwrite(str(src), a)
    out, note = M._clip_negative_float_tiff(src, tmp_path / "o")
    assert out != src and out.name == src.name and "2 negative" in note
    assert tifffile.imread(str(out)).min() == 0.0
    b = tmp_path / "ok_000013.tif"
    tifffile.imwrite(str(b), np.abs(a))
    assert M._clip_negative_float_tiff(b, tmp_path / "o") == (b, None)
    tifffile.imwrite(str(tmp_path / "u_000014.tif"), np.ones((4, 4), np.uint16))
    assert M._clip_negative_float_tiff(tmp_path / "u_000014.tif", tmp_path)[1] is None


def test_maskfile_line_is_passed_as_maskfn_to_the_cpp_integrator(tmp_path):
    import midas_comprehensive_server as M
    p = tmp_path / "params.txt"
    p.write_text("Lsd 1000000\nMaskFile /data/mask.tif\n")
    assert M._mask_override(p) == ["MaskFN", "/data/mask.tif"]
    p.write_text("Lsd 1000000\nMaskFN /data/mask.tif\nMaskFile /data/mask.tif\n")
    assert M._mask_override(p) == []
    p.write_text("Lsd 1000000\n")
    assert M._mask_override(p) == []
    assert M._mask_override(p, str(tmp_path / "m.tif"))[0] == "MaskFN"
