"""Live run context: newest runs, furnace log tail, macro segments, bounded + fail-open."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import apexa_live_context as L  # noqa: E402

MACRO = """\
def linkam_heat_12 '{
##	heat up to 440C at 5.5 C/min, then 2 C/min to 490C   (stale comment on purpose)
	epics_put("6bma1:ci94:setRate",5.5)
	epics_put("6bma1:ci94:start.PROC",1)
	epics_put("6bma1:ci94:setLimit",440)
	motor_cam sam12_ramp440 yr -1.61 -1.61 72 60 0
	epics_put("6bma1:ci94:setRate",2)
	epics_put("6bma1:ci94:setLimit",470)
	motor_cam sam12_ramp490 yr -1.61 -1.61 222 60 0
	epics_put("6bma1:ci94:setRate",55)
	epics_put("6bma1:ci94:setLimit",25)
	motor_cam sam12_ramptoRT yr -1.61 -1.61 30 60 0
}'
def linkam_heat_11 '{
	epics_put("6bma1:ci94:setRate",5.5)
	epics_put("6bma1:ci94:setLimit",480)
	motor_cam sam11_ramp480 yr -1.61 -1.61 81+200 60 0
}'
"""


def _beamtime(tmp_path, n_new=12):
    d = tmp_path / "data"
    old = d / "sam12_ramp440"; old.mkdir(parents=True)
    for i in range(1, 73):
        (old / f"sam12_ramp440-{i:03d}.xy").write_text("x")
    (old / "sam12_ramp440.xy").write_text("x")
    t0 = time.time() - 3 * 3600
    os.utime(old, (t0, t0))
    (d / "align_sam12_01").mkdir()                       # not a run: excluded by the glob
    new = d / "sam12_ramp490"; new.mkdir()
    first = new / "sam12_ramp490-001.xy"; first.write_text("x")
    os.utime(first, (time.time() - 61 * (n_new - 1),) * 2)
    for i in range(2, n_new + 1):
        (new / f"sam12_ramp490-{i:03d}.xy").write_text("x")
    (d / "sample_feng.mac").write_text(MACRO)
    log = tmp_path / "ci94.csv"
    now = int(time.time())
    log.write_text("epoch_s,iso_time,ci94_temp_C,setLimit_C,setRate_C_per_min,status\n"
                   f"{now-10},x,431,470,2,Heating\n{now-5},x,432,470,2,Heating\n")
    return d, log


def test_macro_segments_follow_commands_not_comments(tmp_path):
    d, _ = _beamtime(tmp_path)
    segs = L.macro_segments(str(d / "sample_feng.mac"))
    by = {s["name"]: s for s in segs}
    assert by["sam12_ramp440"]["set_rate_C_min"] == 5.5 and by["sam12_ramp440"]["set_limit_C"] == 440
    assert by["sam12_ramp490"]["set_limit_C"] == 470 and by["sam12_ramp490"]["points"] == 222
    assert by["sam11_ramp480"]["points"] == 281                 # "81+200"
    cur, nxt = L._segment_for("sam12_ramp490", segs)
    assert nxt["name"] == "sam12_ramptoRT"
    assert L._segment_for("sam12_ramptoRT", segs)[1] is None   # never crosses into another def


def test_render_reports_newest_run_furnace_and_segment(tmp_path, monkeypatch):
    d, log = _beamtime(tmp_path)
    monkeypatch.setenv("APEXA_LIVE_DATA_DIR", str(d))
    monkeypatch.setenv("APEXA_LIVE_TEMPERATURE_LOG", str(log))
    txt = L.render()
    assert "Newest run: sam12_ramp490 — 12 scans" in txt and "ACQUIRING" in txt
    assert "Earlier run: sam12_ramp440 — 72 scans" in txt and "sam12_ramp440.xy" in txt
    assert "align_sam12" not in txt
    assert "432 °C, setLimit 470 °C, setRate 2 °C/min, status Heating" in txt
    assert "setLimit 470 °C, 222 scans planned (12/222 done)" in txt
    assert "Next in macro: sam12_ramptoRT" in txt
    assert "sam12_ramp440 → sam12_ramp490 → sam12_ramptoRT" in txt


def test_stale_log_is_called_out(tmp_path, monkeypatch):
    d, log = _beamtime(tmp_path)
    old = int(time.time()) - 3600
    log.write_text("epoch_s,ci94_temp_C\n" f"{old},480\n")
    monkeypatch.setenv("APEXA_LIVE_DATA_DIR", str(d))
    monkeypatch.setenv("APEXA_LIVE_TEMPERATURE_LOG", str(log))
    assert "LOG IS 60 MIN OLD" in L.render()


def test_block_is_off_by_default_and_fails_open(tmp_path, monkeypatch):
    monkeypatch.delenv("APEXA_LIVE_DATA_DIR", raising=False)
    assert L.live_context_block() == ""
    monkeypatch.setenv("APEXA_LIVE_DATA_DIR", str(tmp_path / "missing"))
    L._cache.update(t=0.0, key=None)
    assert L.live_context_block() == ""                         # error → no block, no raise
    d, _ = _beamtime(tmp_path)
    monkeypatch.setenv("APEXA_LIVE_DATA_DIR", str(d))
    monkeypatch.setenv("APEXA_LIVE_CONTEXT", "0")
    assert L.live_context_block() == ""


def test_hung_filesystem_does_not_block_the_turn(tmp_path, monkeypatch):
    d, _ = _beamtime(tmp_path)
    monkeypatch.setenv("APEXA_LIVE_DATA_DIR", str(d))
    monkeypatch.setattr(L, "TIMEOUT_S", 0.2)
    monkeypatch.setattr(L, "render", lambda: time.sleep(5) or "late")
    L._cache.update(t=0.0, key=None)
    t = time.time()
    assert L.live_context_block() == "" and time.time() - t < 1.0
