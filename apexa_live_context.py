"""Live run context — fresh facts about the running experiment, gathered every turn.

During a beamtime the operator keeps asking "what's the status?", and the model kept
answering from memory ("last verified: 46 scans … no newer data checked"), skimming a
long folder listing ("two new folders appeared" when one had), or stopping to ask which
run is current. Those questions are answered by things on disk and on the control
system: the newest run folders and how many data files they hold, the latest row of any
sensor log, a few process variables, and the acquisition macro. This module reads them
— read-only, bounded in time — and renders a short block the harness appends to the
system prompt each turn. The model starts from fresh data instead of re-discovering it,
and the facts count as ledger grounding because the harness, not the model, read them.

Technique- and beamline-neutral. Configuration (nothing runs unless the data dir is set):
  APEXA_LIVE_DATA_DIR      folder the acquisition writes into (one sub-folder or file per run)
  APEXA_LIVE_INCLUDE       comma globs of run names to consider            [*]
  APEXA_LIVE_EXCLUDE       comma globs to ignore (e.g. align*,tmp*)        [hidden entries]
  APEXA_LIVE_LOGS          comma list of CSV logs (temperature, pressure, beam current…):
                           the last row is shown with its own column names; an
                           `epoch_s`/`time` column gives its age
  APEXA_LIVE_PVS           comma list of EPICS PVs to read with `caget` (read-only)
  APEXA_LIVE_MACRO         acquisition macro file or glob   [newest *.mac in the data dir]
  APEXA_LIVE_CONTEXT=0     turn it off
Stdlib only. A network filesystem or a slow IOC can HANG rather than raise, so gathering
runs in a daemon thread with a hard timeout and fails open to "no block".
"""
from __future__ import annotations

import csv
import fnmatch
import glob
import io
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TIMEOUT_S = 3.0
CACHE_S = 15.0
ACQUIRING_S = 180            # a run touched within 3 min counts as acquiring
DATA_EXT = {".xy", ".xye", ".chi", ".dat", ".h5", ".hdf5", ".hdf", ".nxs", ".nx5", ".tif",
            ".tiff", ".edf", ".cbf", ".img", ".mccd", ".raw", ".bin", ".zarr", ".zip", ".npy",
            ".fxye", ".gsa", ".mar3450", ".sfrm"}
_GE_RE = re.compile(r"\.ge\d*$", re.I)                      # GE detector frames: .ge2/.ge3/.ge5
_NUM_RE = re.compile(r"(\d+)$")
# Scan commands whose point count we know how to read (argument index, 0 = first arg).
# Anything else is still shown verbatim; only the "N planned / ETA" line is skipped.
KNOWN_SCANS = {"motor_cam": 4, "ascan": 3, "dscan": 3, "a2scan": 6, "d2scan": 6,
               "timescan": None, "loopscan": 0, "ct": None}
_cache: Dict[str, Any] = {"t": 0.0, "key": None, "block": ""}


def _globs(var: str, default: str = "") -> List[str]:
    return [g.strip() for g in os.environ.get(var, default).split(",") if g.strip()]


def enabled() -> bool:
    return bool(os.environ.get("APEXA_LIVE_DATA_DIR")) and \
        os.environ.get("APEXA_LIVE_CONTEXT", "1").strip().lower() not in ("0", "false", "no", "off")


def _is_data(name: str) -> bool:
    n = name.lower()
    return Path(n).suffix in DATA_EXT or bool(_GE_RE.search(n))


# ── runs ─────────────────────────────────────────────────────────────────────
def newest_runs(data_dir: str, include: List[str], exclude: List[str],
                n: int = 3) -> List[Dict[str, Any]]:
    """Newest runs by mtime. A run is a sub-folder, or a loose data file in the folder.
    For a folder: number of data files, the highest trailing scan/frame number of a
    numbered series, the non-numbered data files (combined/aggregate outputs), and the
    seconds per file from the first file to the folder's last change."""
    ok = lambda nm: (not nm.startswith(".") and any(fnmatch.fnmatch(nm, g) for g in include)
                     and not any(fnmatch.fnmatch(nm, g) for g in exclude))
    cands, loose = [], {}
    with os.scandir(data_dir) as it:
        for e in it:
            if not ok(e.name):
                continue
            if e.is_dir(follow_symlinks=False) and not e.name.lower().endswith(".zarr"):
                cands.append((e.stat().st_mtime, e.path, e.name, True))
            elif _is_data(e.name):
                # loose frames (HEDM writes Ti7_000123.ge5 straight into the folder):
                # group a numbered series under its prefix instead of one "run" per frame
                stem = Path(e.name).stem
                m = _NUM_RE.search(stem)
                key = (stem[:m.start()].rstrip("_-.") if m else stem) + "*" + Path(e.name).suffix
                g = loose.setdefault(key, {"mtime": 0.0, "first_mtime": None, "nums": {}, "n": 0})
                mt = e.stat().st_mtime
                g["n"] += 1
                g["mtime"] = max(g["mtime"], mt)
                if m:
                    g["nums"][int(m.group(1))] = (e.name, mt)
    for key, g in loose.items():
        cands.append((g["mtime"], os.path.join(data_dir, key), key, False))
    cands.sort(reverse=True)
    out = []
    for mt, path, name, is_dir in cands[:n]:
        r: Dict[str, Any] = {"name": name, "path": path, "is_dir": is_dir, "mtime": mt,
                             "files": 1, "last_number": None, "aggregates": [],
                             "seconds_per_file": None}
        if not is_dir:
            g = loose[name]
            r["files"] = g["n"]
            if g["nums"]:
                hi, lo = max(g["nums"]), min(g["nums"])
                r["last_number"], r["last_file"] = hi, g["nums"][hi][0]
                if len(g["nums"]) >= 3:
                    r["seconds_per_file"] = (g["nums"][hi][1] - g["nums"][lo][1]) / (len(g["nums"]) - 1)
        if is_dir:
            numbered, agg = {}, []
            with os.scandir(path) as it:
                for f in it:
                    if not _is_data(f.name):
                        continue
                    m = _NUM_RE.search(Path(f.name).stem)
                    if m:
                        numbered[int(m.group(1))] = f.name
                    else:
                        agg.append(f.name)
            r["files"] = len(numbered) + len(agg)
            r["aggregates"] = sorted(agg)[:3]
            if numbered:
                r["last_number"] = max(numbered)
                r["last_file"] = numbered[r["last_number"]]
                lo = min(numbered)
                if len(numbered) >= 3:
                    first = os.path.join(path, numbered[lo])
                    r["seconds_per_file"] = (mt - os.stat(first).st_mtime) / (len(numbered) - 1)
        out.append(r)
    return out


# ── sensors ──────────────────────────────────────────────────────────────────
_TIME_COLS = ("epoch_s", "epoch", "timestamp", "time_s", "unix_time")


def log_tail(path: str) -> Optional[Dict[str, Any]]:
    """Last row of a CSV log as {column: value}, reading only its head and tail."""
    with open(path, "rb") as fh:
        header = fh.readline().decode("utf-8", "replace").strip()
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - 4096))
        tail = [ln for ln in fh.read().decode("utf-8", "replace").strip().splitlines() if ln.strip()]
    if not header or not tail or tail[-1].strip() == header:
        return None
    row = next(csv.DictReader(io.StringIO(header + "\n" + tail[-1])))
    t = None
    for c in row:
        if c.lower() in _TIME_COLS:
            try:
                t = float(row[c])
            except (TypeError, ValueError):
                pass
            break
    return {"row": row, "epoch_s": t}


def read_pvs(pvs: List[str], timeout_s: float = 2.0) -> Dict[str, str]:
    """Current values of EPICS PVs via `caget -t` (read-only). {} if caget is absent."""
    exe = shutil.which("caget")
    if not exe or not pvs:
        return {}
    try:
        p = subprocess.run([exe, "-t", "-w", "1", *pvs], capture_output=True, text=True,
                           timeout=timeout_s)
    except (subprocess.TimeoutExpired, OSError):
        return {}
    vals = p.stdout.strip().splitlines()
    return {pv: v.strip() for pv, v in zip(pvs, vals)} if len(vals) == len(pvs) else {}


# ── plan (acquisition macro) ─────────────────────────────────────────────────
_PUT_RE = re.compile(r'epics_put\(\s*"([^"]+)"\s*,\s*([^)]+?)\s*\)')
_DEF_RE = re.compile(r"^\s*def\s+(\S+)")


def _scan_points(cmd: str, args: List[str]) -> Optional[int]:
    k = KNOWN_SCANS.get(cmd)
    if k is None or k >= len(args):
        return None
    vals = re.findall(r"\d+", args[k])
    if not vals or not re.fullmatch(r"[\d+\s]+", args[k]):
        return None
    return sum(int(v) for v in vals) + (1 if cmd in ("ascan", "dscan", "a2scan", "d2scan") else 0)


def macro_lines(path: str) -> List[Dict[str, Any]]:
    """Non-comment macro lines with the `epics_put` values in force at each (reset at
    every `def`). Comments are dropped, so stale comments cannot mislead."""
    out, puts, block = [], {}, ""
    for ln, line in enumerate(Path(path).read_text(errors="replace").splitlines(), 1):
        s = line.split("#", 1)[0].rstrip()
        if not s.strip():
            continue
        m = _DEF_RE.match(s)
        if m:
            block, puts = m.group(1), {}
        for pv, val in _PUT_RE.findall(s):
            puts[pv] = val.strip().strip('"')
        toks = s.split()
        out.append({"line": ln, "text": s.strip(), "tokens": toks, "block": block,
                    "puts": dict(puts), "is_scan": bool(toks) and toks[0] in KNOWN_SCANS})
    return out


def macro_context(lines: List[Dict[str, Any]], run_name: str):
    """(current line, next scan line) for the macro line that names `run_name`."""
    hits = [i for i, l in enumerate(lines) if run_name in l["tokens"]]
    if not hits:
        return None, None
    i = hits[-1]
    cur = lines[i]
    nxt = next((l for l in lines[i + 1:] if l["block"] == cur["block"] and l["is_scan"]), None)
    return cur, nxt


def _changed_puts(cur: Dict[str, Any], prev: Optional[Dict[str, Any]] = None) -> str:
    items = [(pv, v) for pv, v in cur["puts"].items() if not pv.endswith(".PROC")]
    if prev is not None:
        items = [(pv, v) for pv, v in items if prev["puts"].get(pv) != v]
    return ", ".join(f"{pv.split(':')[-1]}={v}" for pv, v in items)


def _default_macro(data_dir: str) -> Optional[str]:
    spec = os.environ.get("APEXA_LIVE_MACRO", "")
    c = glob.glob(os.path.expanduser(spec)) if spec else glob.glob(os.path.join(data_dir, "*.mac"))
    c = [p for p in c if os.path.isfile(p)]
    return max(c, key=os.path.getmtime) if c else None


# ── rendering ────────────────────────────────────────────────────────────────
def _hm(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M:%S")


def render(now: Optional[float] = None) -> str:
    now = now or time.time()
    data_dir = os.environ["APEXA_LIVE_DATA_DIR"]
    L = [f"LIVE RUN CONTEXT (gathered by the harness at {_hm(now)}, read-only; current facts "
         "from disk and the control system — use them instead of asking or answering from "
         "memory, and re-check with a tool before acting on a file):",
         f"- Data folder: {data_dir}"]
    runs = newest_runs(data_dir, _globs("APEXA_LIVE_INCLUDE", "*"), _globs("APEXA_LIVE_EXCLUDE"))
    for k, r in enumerate(runs):
        age = now - r["mtime"]
        state = "ACQUIRING" if age < ACQUIRING_S else f"idle {age/60:.0f} min"
        tag = "Newest run" if k == 0 else "Earlier run"
        s = (f"- {tag}: {r['name']} — {r['files']} data files" if r["is_dir"] else
             f"- {tag}: files {r['path']} in the data folder — {r['files']}")
        if r["last_number"] is not None:
            s += f" (highest number {r['last_number']}: {r['last_file']})"
        s += f", last change {_hm(r['mtime'])}, {state}"
        if r["seconds_per_file"]:
            s += f", ~{r['seconds_per_file']:.0f} s per file"
        if r["aggregates"]:
            s += "; other data files: " + ", ".join(f"{r['path']}/{a}" for a in r["aggregates"])
        L.append(s)
    if not runs:
        L.append("- No runs match APEXA_LIVE_INCLUDE/EXCLUDE in the data folder.")
    for lp in _globs("APEXA_LIVE_LOGS"):
        lp = os.path.expanduser(lp)
        if not os.path.isfile(lp):
            L.append(f"- Log {lp}: not found")
            continue
        t = log_tail(lp)
        if not t:
            continue
        vals = ", ".join(f"{c}={v}" for c, v in t["row"].items()
                         if c.lower() not in _TIME_COLS and "iso" not in c.lower())
        when = ""
        if t["epoch_s"]:
            age = now - t["epoch_s"]
            when = f" at {_hm(t['epoch_s'])}" + ("" if age < 60 else
                                                 f" — LOG IS {age/60:.0f} MIN OLD, its logger may have stopped")
        L.append(f"- Log {Path(lp).name}{when}: {vals}")
    pvs = read_pvs(_globs("APEXA_LIVE_PVS"))
    if pvs:
        L.append("- PVs now: " + ", ".join(f"{k}={v}" for k, v in pvs.items()))
    macro = _default_macro(data_dir)
    if macro and runs:
        lines = macro_lines(macro)
        cur, nxt = macro_context(lines, runs[0]["name"])
        if cur:
            s = f"- Macro {Path(macro).name} line {cur['line']} (current run): `{cur['text']}`"
            ch = _changed_puts(cur)
            if ch:
                s += f"; values set before it: {ch}"
            pts = _scan_points(cur["tokens"][0], cur["tokens"][1:]) if cur["is_scan"] else None
            done = runs[0]["files"] - len(runs[0]["aggregates"])
            if pts:
                s += f"; {done}/{pts} points done"
                if runs[0]["seconds_per_file"] and done < pts:
                    eta = now + (pts - done) * runs[0]["seconds_per_file"]
                    s += f", ends ≈ {datetime.fromtimestamp(eta).strftime('%H:%M')}"
            L.append(s)
            if nxt:
                s = f"- Next scan in macro (line {nxt['line']}): `{nxt['text']}`"
                ch = _changed_puts(nxt, cur)
                if ch:
                    s += f"; values set before it: {ch}"
                L.append(s)
            seq = [l["tokens"][1] for l in lines if l["block"] == cur["block"] and l["is_scan"]
                   and len(l["tokens"]) > 1]
            if len(seq) > 1:
                L.append(f"- Scans in this macro block ({cur['block'] or 'top level'}): {' → '.join(seq)}")
        else:
            L.append(f"- Macro {Path(macro).name}: no line names {runs[0]['name']} "
                     "(started from another macro, or by hand)")
    return "\n".join(L)


def live_context_block() -> str:
    """The block to append to the system prompt, or "" (disabled, timed out, or failed)."""
    if not enabled():
        return ""
    key = tuple(os.environ.get(v) for v in (
        "APEXA_LIVE_DATA_DIR", "APEXA_LIVE_INCLUDE", "APEXA_LIVE_EXCLUDE", "APEXA_LIVE_LOGS",
        "APEXA_LIVE_PVS", "APEXA_LIVE_MACRO"))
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
    block = box.get("block", "")          # a hang leaves the thread behind, not the turn
    _cache.update(t=time.time(), key=key, block=block)
    return block
