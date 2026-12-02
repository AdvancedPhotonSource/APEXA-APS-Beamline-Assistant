"""A Map.bin built for other geometry is never reused (MIDAS reuses it silently)."""
from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apexa_detector_map as dm  # noqa: E402


def _params(tmp_path, bc="1002.46 962.83"):
    p = tmp_path / "params.txt"
    p.write_text(f"Lsd 754026\nBC {bc}\np7 0.001\n")
    return p


def _maps(d, payload=b"x" * 100):
    hdr = struct.pack("<II", 0x3050414D, 3) + bytes(56)
    for n in dm.MAP_FILES:
        (d / n).write_bytes(hdr + payload)


def test_no_map_means_generate(tmp_path):
    assert dm.prepare(tmp_path, _params(tmp_path))["action"] == "generate"


def test_unrecorded_map_is_moved_aside_not_deleted(tmp_path):
    out = tmp_path / "res"; out.mkdir()
    _maps(out)
    (out / "maskMap.bin").write_bytes(b"m")
    d = dm.prepare(out, _params(tmp_path))
    assert d["action"] == "regenerate" and "no APEXA record" in d["reason"]
    assert d["midas_header"]["version"] == 3
    moved = Path(d["moved_to"])
    assert sorted(p.name for p in moved.iterdir()) == ["Map.bin", "maskMap.bin", "nMap.bin"]
    assert not (out / "Map.bin").exists()


def test_recorded_map_is_reused_only_for_identical_parameters(tmp_path):
    out = tmp_path / "res"; out.mkdir()
    params = _params(tmp_path)
    _maps(out)
    assert dm.record(out, params, {"RBinSize": 0.25})
    assert dm.prepare(out, params, {"RBinSize": 0.25})["action"] == "reuse"
    # Different R/eta override → different map.
    assert dm.prepare(out, params, {"RBinSize": 0.5})["action"] == "regenerate"


def test_higher_order_distortion_change_is_caught(tmp_path):
    """MIDAS's header hash ignores p7..p14; APEXA's record does not."""
    out = tmp_path / "res"; out.mkdir()
    params = _params(tmp_path)
    _maps(out)
    dm.record(out, params)
    params.write_text(params.read_text().replace("p7 0.001", "p7 0.002"))
    d = dm.prepare(out, params)
    assert d["action"] == "regenerate" and "different parameters" in d["reason"]


def test_map_rewritten_after_record_is_not_trusted(tmp_path):
    out = tmp_path / "res"; out.mkdir()
    params = _params(tmp_path)
    _maps(out)
    dm.record(out, params)
    _maps(out, payload=b"y" * 200)
    assert "changed after APEXA recorded" in dm.prepare(out, params)["reason"]


def test_map_detector_zero_is_honoured_but_flagged(tmp_path):
    out = tmp_path / "res"; out.mkdir()
    _maps(out)
    d = dm.prepare(out, _params(tmp_path), map_detector=False)
    assert d["action"] == "unverified" and "flat lineout" in d["warning"]
    assert (out / "Map.bin").exists()


def test_refuses_when_map_cannot_be_moved(tmp_path, monkeypatch):
    out = tmp_path / "res"; out.mkdir()
    _maps(out)

    def boom(self, *a, **k):
        raise PermissionError("read-only folder")
    monkeypatch.setattr(Path, "mkdir", boom)
    d = dm.prepare(out, _params(tmp_path))
    assert d["action"] == "refuse" and "new, empty result folder" in d["error"]


def test_record_contents(tmp_path):
    out = tmp_path / "res"; out.mkdir()
    params = _params(tmp_path)
    _maps(out)
    dm.record(out, params, {"RMax": 1505.28, "EtaMin": None})
    rec = json.loads((out / dm.RECORD).read_text())
    assert rec["overrides"] == {"RMax": 1505.28}
    assert set(rec["files"]) == set(dm.MAP_FILES) and len(rec["fingerprint"]) == 64
