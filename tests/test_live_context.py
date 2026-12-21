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


def test_macro_context_follows_commands_not_comments(tmp_path):
    d, _ = _beamtime(tmp_path)
    lines = L.macro_lines(str(d / "sample_feng.mac"))
    cur, nxt = L.macro_context(lines, "sam12_ramp490")
    assert cur["puts"]["6bma1:ci94:setLimit"] == "470"          # the command, not the 490 comment
    assert L._scan_points("motor_cam", cur["tokens"][1:]) == 222
    assert nxt["tokens"][1] == "sam12_ramptoRT"
    assert L.macro_context(lines, "sam12_ramptoRT")[1] is None  # never crosses into another def
    c11, _ = L.macro_context(lines, "sam11_ramp480")
    assert L._scan_points("motor_cam", c11["tokens"][1:]) == 281   # "81+200"
    assert L._scan_points("ascan", ["th", "0", "1", "20", "1"]) == 21


def test_render_reports_newest_run_logs_and_macro(tmp_path, monkeypatch):
    d, log = _beamtime(tmp_path)
    monkeypatch.setenv("APEXA_LIVE_DATA_DIR", str(d))
    monkeypatch.setenv("APEXA_LIVE_LOGS", str(log))
    monkeypatch.setenv("APEXA_LIVE_EXCLUDE", "align*")
    txt = L.render()
    assert "Newest run: sam12_ramp490 — 12 data files (highest number 12" in txt and "ACQUIRING" in txt
    assert "Earlier run: sam12_ramp440 — 73 data files" in txt and "sam12_ramp440.xy" in txt
    assert "align_sam12" not in txt
    assert "ci94_temp_C=432, setLimit_C=470, setRate_C_per_min=2, status=Heating" in txt
    assert "`motor_cam sam12_ramp490 yr -1.61 -1.61 222 60 0`" in txt
    assert "setRate=2, setLimit=470" in txt and "12/222 points done" in txt
    assert "Next scan in macro" in txt and "setRate=55, setLimit=25" in txt
    assert "sam12_ramp440 → sam12_ramp490 → sam12_ramptoRT" in txt


def test_generic_layouts_h5_files_and_unknown_scans(tmp_path, monkeypatch):
    d = tmp_path / "hedm"; d.mkdir()
    for i in range(1, 6):
        (d / f"Ti7_{i:06d}.ge5").write_text("x")              # loose GE frames, no sub-folders
    (d / "notes.txt").write_text("x")                          # not data
    run = d / "scan_0042"; run.mkdir()
    (run / "scan_0042_master.h5").write_text("x")
    (d / "custom.mac").write_text("def go '{\n\tmyscan scan_0042 7 1\n}'\n")
    monkeypatch.setenv("APEXA_LIVE_DATA_DIR", str(d))
    txt = L.render()
    assert "scan_0042" in txt and "notes.txt" not in txt
    assert "Ti7*.ge5 in the data folder — 5" in txt and "highest number 5" in txt
    assert "`myscan scan_0042 7 1`" in txt and "points done" not in txt   # unknown scan: verbatim only

def test_stale_log_is_called_out(tmp_path, monkeypatch):
    d, log = _beamtime(tmp_path)
    old = int(time.time()) - 3600
    log.write_text("epoch_s,ci94_temp_C\n" f"{old},480\n")
    monkeypatch.setenv("APEXA_LIVE_DATA_DIR", str(d))
    monkeypatch.setenv("APEXA_LIVE_LOGS", str(log))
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
