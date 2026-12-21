"""Live run context — fresh facts about the running experiment, gathered every turn.

During a beamtime the operator keeps asking "what's the status?", and the model kept
answering from memory ("last verified: 46 scans … no newer data checked"), skimming a
102-entry folder listing ("two new folders appeared" when one had), or stopping to ask
which run is current. Every one of those questions is answered by three things on disk:
the newest run folders and their scan counts, the furnace log, and the acquisition
macro. This module reads them — read-only, bounded in time — and renders a short block
the harness appends to the system prompt each turn. The model starts from fresh data
instead of re-discovering it, and the facts count as grounding for the ledger because
the harness, not the model, produced them.

Configuration (all optional; nothing runs unless APEXA_LIVE_DATA_DIR is set):
  APEXA_LIVE_DATA_DIR          beamtime data folder (holds one sub-folder per run)
  APEXA_LIVE_RUN_GLOB          which sub-folders are runs           [sam*]
  APEXA_LIVE_TEMPERATURE_LOG   furnace log CSV (epoch_s + *temp* column, optional
                               setLimit/setRate/status columns, as the CI94 logger writes)
  APEXA_LIVE_MACRO             acquisition macro (spec); default: newest sample_*.mac in
                               the data folder
  APEXA_LIVE_CONTEXT=0         turn it off
Stdlib only. A network filesystem can HANG rather than raise, so gathering runs in a
daemon thread with a hard timeout and fails open to "no block".
"""
from __future__ import annotations

import csv
import fnmatch
import io
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TIMEOUT_S = 3.0
CACHE_S = 15.0
_SCAN_RE = re.compile(r"-(\d+)\.xy$")
_cache: Dict[str, Any] = {"t": 0.0, "key": None, "block": ""}


def enabled() -> bool:
    return bool(os.environ.get("APEXA_LIVE_DATA_DIR")) and \
        os.environ.get("APEXA_LIVE_CONTEXT", "1").strip().lower() not in ("0", "false", "no", "off")


# ── pieces ───────────────────────────────────────────────────────────────────
def newest_runs(data_dir: str, pattern: str = "sam*", n: int = 3) -> List[Dict[str, Any]]:
    """Newest run folders (by folder mtime) with their split-scan counts."""
    runs = []
    with os.scandir(data_dir) as it:
        for e in it:
            if e.is_dir(follow_symlinks=False) and fnmatch.fnmatch(e.name, pattern):
                runs.append((e.stat().st_mtime, e.path, e.name))
    runs.sort(reverse=True)
    out = []
    for mt, path, name in runs[:n]:
        nums, combined = [], False
        with os.scandir(path) as it:
            for f in it:
                m = _SCAN_RE.search(f.name)
                if m:
                    nums.append(int(m.group(1)))
                elif f.name == f"{name}.xy":
                    combined = True
        first = os.path.join(path, f"{name}-001.xy")
        period = None
        if len(nums) >= 3 and os.path.exists(first):
            period = (mt - os.stat(first).st_mtime) / (max(nums) - 1)
        out.append({"name": name, "path": path, "scans": len(nums),
                    "last_scan": max(nums) if nums else 0, "combined_xy": combined,
                    "mtime": mt, "scan_period_s": period})
    return out


def furnace_from_log(path: str) -> Optional[Dict[str, Any]]:
    """Last row of the furnace log (reads only the head and the tail of the file)."""
    with open(path, "rb") as fh:
        header = fh.readline().decode("utf-8", "replace").strip()
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - 4096))
        tail = fh.read().decode("utf-8", "replace").strip().splitlines()
    if not header or not tail or tail[-1].strip() == header:
        return None
    row = next(csv.DictReader(io.StringIO(header + "\n" + tail[-1])))
    tcol = next((c for c in row if "temp" in c.lower()), None)
    if "epoch_s" not in row or tcol is None:
        return None
    pick = lambda key: next((row[c] for c in row if key in c.lower()), None)
    return {"epoch_s": float(row["epoch_s"]), "temp_C": row[tcol],
            "set_limit_C": pick("setlimit"), "set_rate_C_min": pick("setrate"),
            "status": pick("status"), "column": tcol}


_PUT_RE = re.compile(r'epics_put\(\s*"[^"]*:(setRate|setLimit)"\s*,\s*([-0-9.eE+]+)\s*\)')
_CAM_RE = re.compile(r"^\s*motor_cam\s+(\S+)\s+\S+\s+\S+\s+\S+\s+([0-9+\s]+?)\s+\d+(?:\.\d+)?\s+\d+\s*$")
_DEF_RE = re.compile(r"^\s*def\s+(\S+)")


def macro_segments(path: str) -> List[Dict[str, Any]]:
    """Every `motor_cam` scan in a spec macro with the furnace rate/limit in force when
    it starts. Comment lines are ignored, so stale comments cannot mislead."""
    segs: List[Dict[str, Any]] = []
    rate = limit = None
    block = ""
    for ln, line in enumerate(Path(path).read_text(errors="replace").splitlines(), 1):
        s = line.split("#", 1)[0]
        if not s.strip():
            continue
        m = _DEF_RE.match(s)
        if m:
            block, rate, limit = m.group(1), None, None
            continue
        for key, val in _PUT_RE.findall(s):
            if key == "setRate":
                rate = float(val)
            else:
                limit = float(val)
        m = _CAM_RE.match(s)
        if m:
            npts = sum(int(v) for v in re.findall(r"\d+", m.group(2)))
            segs.append({"name": m.group(1), "points": npts, "set_rate_C_min": rate,
                         "set_limit_C": limit, "block": block, "line": ln})
    return segs


def _segment_for(name: str, segs: List[Dict[str, Any]]) -> Tuple[Optional[dict], Optional[dict]]:
    idx = [i for i, s in enumerate(segs) if s["name"] == name]
    if not idx:
        return None, None
    i = idx[-1]
    nxt = segs[i + 1] if i + 1 < len(segs) and segs[i + 1]["block"] == segs[i]["block"] else None
    return segs[i], nxt


def _default_macro(data_dir: str) -> Optional[str]:
    c = sorted(Path(data_dir).glob("sample_*.mac"), key=lambda p: p.stat().st_mtime, reverse=True)
    return str(c[0]) if c else None


# ── rendering ────────────────────────────────────────────────────────────────
def _hm(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M:%S")


def _fmt(v) -> str:
    try:
        f = float(v)
        return f"{f:g}"
    except (TypeError, ValueError):
        return str(v)


def render(now: Optional[float] = None) -> str:
    now = now or time.time()
    data_dir = os.environ["APEXA_LIVE_DATA_DIR"]
    lines = [f"LIVE RUN CONTEXT (gathered by the harness at {_hm(now)}, read-only; these are "
             "current facts from disk — use them instead of asking or answering from memory, "
             "and re-check with a tool before acting on a file):",
             f"- Data folder: {data_dir}"]
    runs = newest_runs(data_dir, os.environ.get("APEXA_LIVE_RUN_GLOB", "sam*"))
    for k, r in enumerate(runs):
        age = now - r["mtime"]
        state = "ACQUIRING" if age < 180 else f"idle {age/60:.0f} min"
        per = f", ~{r['scan_period_s']:.0f} s/scan" if r["scan_period_s"] else ""
        comb = f"; combined file {r['path']}/{r['name']}.xy" if r["combined_xy"] else ""
        lines.append(f"- {'Newest run' if k == 0 else 'Earlier run'}: {r['name']} — "
                     f"{r['scans']} scans (last {r['name']}-{r['last_scan']:03d}.xy at "
                     f"{_hm(r['mtime'])}, {state}{per}){comb}")
    log = os.environ.get("APEXA_LIVE_TEMPERATURE_LOG")
    if log and os.path.isfile(log):
        f = furnace_from_log(log)
        if f:
            age = now - f["epoch_s"]
            stale = "" if age < 60 else f" — LOG IS {age/60:.0f} MIN OLD, the logger may have stopped"
            lines.append(f"- Furnace ({Path(log).name}, {_hm(f['epoch_s'])}): {_fmt(f['temp_C'])} °C"
                         + (f", setLimit {_fmt(f['set_limit_C'])} °C" if f["set_limit_C"] else "")
                         + (f", setRate {_fmt(f['set_rate_C_min'])} °C/min" if f["set_rate_C_min"] else "")
                         + (f", status {f['status']}" if f["status"] else "") + stale)
    macro = os.environ.get("APEXA_LIVE_MACRO") or _default_macro(data_dir)
    if macro and os.path.isfile(macro) and runs:
        segs = macro_segments(macro)
        cur, nxt = _segment_for(runs[0]["name"], segs)
        if cur:
            done = runs[0]["scans"]
            lines.append(f"- Macro {Path(macro).name} (line {cur['line']}): {cur['name']} = "
                         f"setRate {_fmt(cur['set_rate_C_min'])} °C/min, setLimit "
                         f"{_fmt(cur['set_limit_C'])} °C, {cur['points']} scans planned "
                         f"({done}/{cur['points']} done)")
            if runs[0]["scan_period_s"] and done < cur["points"]:
                eta = now + (cur["points"] - done) * runs[0]["scan_period_s"]
                lines[-1] += f", ends ≈ {datetime.fromtimestamp(eta).strftime('%H:%M')}"
            if nxt:
                lines.append(f"- Next in macro: {nxt['name']} — setRate {_fmt(nxt['set_rate_C_min'])} "
                             f"°C/min, setLimit {_fmt(nxt['set_limit_C'])} °C, {nxt['points']} scans "
                             "(its folder appears when it starts)")
            same = [s["name"] for s in segs if s["block"] == cur["block"]]
            lines.append(f"- This sample's segments in order: {' → '.join(same)}")
        else:
            lines.append(f"- Macro {Path(macro).name}: no motor_cam named {runs[0]['name']} "
                         "(run started from another macro, or by hand)")
    return "\n".join(lines)


def live_context_block() -> str:
    """The block to append to the system prompt, or "" (disabled, timed out, or failed)."""
    if not enabled():
        return ""
    key = (os.environ.get("APEXA_LIVE_DATA_DIR"), os.environ.get("APEXA_LIVE_TEMPERATURE_LOG"),
           os.environ.get("APEXA_LIVE_MACRO"), os.environ.get("APEXA_LIVE_RUN_GLOB"))
    if _cache["key"] == key and time.time() - _cache["t"] < CACHE_S:
        return _cache["block"]
    box: Dict[str, str] = {}

    def work():
        try:
            box["block"] = render()
        except Exception:  # noqa: BLE001 — fail open: no block beats a broken turn
            box["block"] = ""

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(TIMEOUT_S)
    block = box.get("block", "")          # a hung filesystem leaves the thread behind, not the turn
    _cache.update(t=time.time(), key=key, block=block)
    return block
