"""Classifier input handling: only the frames used are decompressed from a .bz2."""
import bz2

import numpy as np

import apexa_pattern_classify as PC


def _ge(path, frames):
    hdr = np.zeros(4096, "<u2")
    data = np.stack([np.full((2048, 2048), i + 1, "<u2") for i in range(frames)])
    with bz2.open(path, "wb") as f:
        f.write(hdr.tobytes()); f.write(data.tobytes())


def test_partial_decompress_reads_only_needed_frames(tmp_path):
    src = tmp_path / "s_000001.ge3.bz2"
    _ge(src, 3)
    out = PC._decompress(str(src), str(tmp_path / "in"), PC._needed_bytes(str(src), 1, 1))
    assert out.endswith(".ge3") and (tmp_path / "in").exists()
    raw = np.fromfile(out, "<u2")
    assert raw.size == 4096 + 2 * 2048 * 2048           # header + frames 0..1, not frame 2
    assert PC._read_frames_basic(out, 1, 1).mean() == 2   # frame index 1 holds value 2


def test_whole_file_when_count_is_zero(tmp_path):
    src = tmp_path / "s_000001.ge3.bz2"
    _ge(src, 2)
    assert PC._needed_bytes(str(src), 0, 0) == 0
    out = PC._decompress(str(src), str(tmp_path / "in"), 0)
    assert np.fromfile(out, "<u2").size == 4096 + 2 * 2048 * 2048


def test_ge_frame_interval_for_midas_reader(tmp_path):
    from apexa_calibration_io import selected_source
    hdr = np.arange(4096, dtype="<u2")
    data = np.stack([np.full((2048, 2048), i + 1, "<u2") for i in range(4)])
    src = tmp_path / "s_000001.ge3"
    src.write_bytes(hdr.tobytes() + data.tobytes())
    with selected_source(str(src), data_loc="exchange/data", skip_frame=2, frame_count=1) as (p, skip, rec):
        raw = np.fromfile(p, "<u2")
        assert skip == 0 and p.endswith(".ge3") and rec["frame_indices"] == [2]
        assert (raw[:4096] == hdr).all() and raw.size == 4096 + 2048 * 2048 and raw[4096] == 3
