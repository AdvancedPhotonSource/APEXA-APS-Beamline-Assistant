"""BCDI (cohere) support that runs in APEXA's own interpreter — numpy only.

Four jobs, all pure and testable without cohere installed:

* **cohere config files** — read and write cohere's ``key = value`` format
  (``conf/config``, ``config_instr``, ``config_prep``, ``config_data``,
  ``config_rec``, ``config_mp``, ``config_disp``).
* **FF → BCDI targets** — the reflections of chosen FF grains, each with its
  signed hkl, from MIDAS ``SpotMatrix.csv`` + ``Grains.csv`` + ``hkls.csv``.
* **lint** — configuration traps of the cohere build in use (the build's defects
  come from ``_bcdi_runner.py env``, feature-detected in its source).
* **summary** — what a finished reconstruction left in ``results_phasing*/``.

The hkl convention was measured, not assumed: on a 1425-grain FF layer
(20-ID, 2026-12-17) exactly one of eight frame/sign choices gives cos 0.999999
between observed and predicted g for 3000/3000 spots, all on their own ring:
k_out ∝ (Lsd, YLab, ZLab); g_sample = R_z(ω)ᵀ (k̂_out − x̂); hkl ∥ Oᵀ g_sample.
"""
from __future__ import annotations

import ast
import math
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

CONFIG_NAMES = ("config", "config_instr", "config_prep", "config_data",
                "config_rec", "config_mp", "config_disp")

# The STO team's examples keep two rec configs; cohere reads config_rec_<id>
# when a rec_id is given (cohere_reconstruction --rec_id).


# ── cohere config files ─────────────────────────────────────────────────────

def _strip_comment(line: str) -> str:
    """Drop ``//`` and ``#`` comments that are outside a quoted string."""
    out, q = [], None
    i = 0
    while i < len(line):
        ch = line[i]
        if q:
            if ch == q:
                q = None
        elif ch in "\"'":
            q = ch
        elif ch == "#" or line.startswith("//", i):
            break
        out.append(ch)
        i += 1
    return "".join(out).strip()


def _value(raw: str) -> Any:
    try:
        return ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return raw.strip().strip("\"'")


def parse_cohere_config(text: str) -> Dict[str, Any]:
    """``key = value`` lines → dict. Values are Python literals as cohere writes
    them (strings in double quotes, lists, True/False/None, numbers)."""
    out: Dict[str, Any] = {}
    for line in text.splitlines():
        s = _strip_comment(line)
        if not s or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = _value(v.strip())
    return out


def read_cohere_config(path) -> Dict[str, Any]:
    return parse_cohere_config(Path(path).read_text(errors="replace"))


def _fmt(v: Any) -> str:
    if isinstance(v, str):
        return '"' + v.replace('"', '\\"') + '"'
    if isinstance(v, bool) or v is None:
        return repr(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_fmt(x) for x in v) + "]"
    if isinstance(v, float):
        return repr(v)
    return str(v)


def format_cohere_config(d: Dict[str, Any]) -> str:
    return "".join(f"{k} = {_fmt(v)}\n" for k, v in d.items() if v is not None or k == "control_peak")


def read_experiment_configs(experiment_dir) -> Dict[str, Dict[str, Any]]:
    conf = Path(experiment_dir) / "conf"
    out = {}
    for name in CONFIG_NAMES:
        p = conf / name
        if p.is_file():
            out[name] = read_cohere_config(p)
    return out


# ── FF → BCDI targets ───────────────────────────────────────────────────────

def read_spot_matrix(path) -> Dict[str, np.ndarray]:
    """Columns by name from MIDAS SpotMatrix.csv. The header is ``%``-prefixed and
    every data row ends in a tab the header lacks; rows are split on whitespace."""
    lines = Path(path).read_text(errors="replace").splitlines()
    header = None
    rows: List[List[float]] = []
    for ln in lines:
        if ln.startswith("%"):
            header = ln[1:].split()
            continue
        parts = ln.split()
        if parts and header:
            vals = [float(x) for x in parts[:len(header)]]
            rows.append(vals + [float("nan")] * (len(header) - len(vals)))
    if header is None:
        raise ValueError(f"{Path(path).name}: no %-header line")
    arr = np.array(rows, float) if rows else np.empty((0, len(header)))
    return {h: arr[:, i] for i, h in enumerate(header[:arr.shape[1]])}


def read_hkls(path) -> Dict[str, np.ndarray]:
    lines = Path(path).read_text().splitlines()
    header = lines[0].split()
    arr = np.array([[float(x) for x in l.split()] for l in lines[1:] if l.strip()])
    return {h: arr[:, i] for i, h in enumerate(header)}


def param_value(param_file, key: str) -> Optional[str]:
    for line in Path(param_file).read_text(errors="replace").splitlines():
        tok = line.replace(";", " ").split()
        if tok and tok[0] == key and len(tok) > 1:
            return " ".join(tok[1:])
    return None


def _rz(w: float) -> np.ndarray:
    c, s = math.cos(w), math.sin(w)
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


def g_crystal(orient: np.ndarray, lsd_um: float, y_um: float, z_um: float,
              omega_deg: float) -> np.ndarray:
    """Unit scattering vector of a spot, in the grain's crystal frame."""
    ko = np.array([lsd_um, y_um, z_um], float)
    ko /= np.linalg.norm(ko)
    g_lab = ko - np.array([1.0, 0.0, 0.0])
    g_s = _rz(math.radians(omega_deg)).T @ g_lab
    g_c = orient.T @ g_s
    return g_c / np.linalg.norm(g_c)


def assign_hkl(g_c: np.ndarray, ring: int, hkls: Dict[str, np.ndarray]) -> Tuple[Tuple[int, int, int], float]:
    """The signed hkl on ``ring`` whose reciprocal vector is closest to ``g_c``."""
    sel = hkls["RingNr"] == ring
    if not np.any(sel):
        return (0, 0, 0), float("nan")
    cand = np.stack([hkls["g1"][sel], hkls["g2"][sel], hkls["g3"][sel]], axis=1)
    cand /= np.linalg.norm(cand, axis=1)[:, None]
    c = cand @ g_c
    j = int(np.argmax(c))
    h = (int(round(hkls["h"][sel][j])), int(round(hkls["k"][sel][j])),
         int(round(hkls["l"][sel][j])))
    return h, float(c[j])


def bcdi_targets(layer_dir, grain_ids: Sequence[int], *, max_per_grain: int = 0,
                 min_cos: float = 0.999) -> Dict[str, Any]:
    """Reflections of the chosen grains as BCDI candidates.

    Reads ``SpotMatrix.csv`` (observed rows only: Matched=1, SpotID ≥ 0, RingNr > 0),
    ``Grains.csv`` (orientation by column name), ``hkls.csv`` and ``Lsd`` from the
    layer's ``paramstest.txt``. Ranked per grain: spots claimed by one grain only
    first, then lower ring (stronger, larger d). Detector motor positions for a
    BCDI detector are NOT computed — that geometry belongs to the beamline.
    """
    from apexa_workflow_plates import read_grains_csv
    d = Path(layer_dir)
    need = {n: d / n for n in ("SpotMatrix.csv", "Grains.csv", "hkls.csv")}
    missing = [n for n, p in need.items() if not p.is_file()]
    if missing:
        return {"status": "error", "error": f"missing in {d}: {', '.join(missing)}"}
    pfile = next((p for p in (d / "paramstest.txt", d.parent / "paramstest.txt")
                  if p.is_file()), None)
    lsd = float((param_value(pfile, "Lsd") or "nan").split()[0]) if pfile else float("nan")
    if not math.isfinite(lsd):
        return {"status": "error", "error": "Lsd not found in paramstest.txt"}

    sm = read_spot_matrix(need["SpotMatrix.csv"])
    hk = read_hkls(need["hkls.csv"])
    g, _meta = read_grains_csv(need["Grains.csv"])
    gid_key = "GrainID" if "GrainID" in g else "ID"
    okeys = [f"O{i}{j}" for i in (1, 2, 3) for j in (1, 2, 3)]
    orient = {int(gid): np.array([g[k][n] for k in okeys]).reshape(3, 3)
              for n, gid in enumerate(g[gid_key])}

    matched = (sm.get("Matched", np.ones(len(sm["SpotID"]))) == 1) & \
              (sm["SpotID"] >= 0) & (sm["RingNr"] > 0)
    claims: Dict[int, int] = {}
    for sid in sm["SpotID"][matched]:
        claims[int(sid)] = claims.get(int(sid), 0) + 1

    rows: List[Dict[str, Any]] = []
    unknown = [int(x) for x in grain_ids if int(x) not in orient]
    for gid in [int(x) for x in grain_ids if int(x) in orient]:
        sel = matched & (sm["GrainID"] == gid)
        grows = []
        for i in np.nonzero(sel)[0]:
            ring = int(sm["RingNr"][i])
            gc = g_crystal(orient[gid], lsd, sm["YLab"][i], sm["ZLab"][i], sm["Omega"][i])
            hkl, cos = assign_hkl(gc, ring, hk)
            sid = int(sm["SpotID"][i])
            grows.append({
                "name": f"gr{gid}_s{sid}", "GrainID": gid, "SpotID": sid,
                "h": hkl[0], "k": hkl[1], "l": hkl[2], "RingNr": ring,
                "Omega": round(float(sm["Omega"][i]), 4),
                "Eta": round(float(sm["Eta"][i]), 4),
                "TwoTheta": round(2 * float(sm["Theta"][i]), 4),
                "YLab": round(float(sm["YLab"][i]), 2), "ZLab": round(float(sm["ZLab"][i]), 2),
                "cos": round(cos, 6), "nGrainClaims": claims.get(sid, 1),
                "hkl_confident": bool(cos >= min_cos),
            })
        grows.sort(key=lambda r: (r["nGrainClaims"] > 1, not r["hkl_confident"],
                                  r["RingNr"], abs(r["Eta"])))
        rows.extend(grows[:max_per_grain] if max_per_grain else grows)
    return {"status": "success" if rows else "error",
            "lsd_um": lsd, "n_targets": len(rows), "targets": rows,
            "unknown_grains": unknown,
            **({} if rows else {"error": "no matched spots for the requested grains"})}


def write_targets_csv(rows: Sequence[Dict[str, Any]], path) -> str:
    cols = ["name", "GrainID", "SpotID", "h", "k", "l", "RingNr", "Omega", "Eta",
            "TwoTheta", "YLab", "ZLab", "cos", "nGrainClaims", "hkl_confident"]
    lines = [",".join(cols)] + [",".join(str(r.get(c, "")) for c in cols) for r in rows]
    Path(path).write_text("\n".join(lines) + "\n")
    return str(path)


# ── lint ────────────────────────────────────────────────────────────────────

_CAP = "capsules/bcdi/README.md"


def _trap(sev: str, key: str, msg: str, section: str) -> Dict[str, str]:
    return {"severity": sev, "key": key, "message": msg, "section": f"{_CAP} {section}"}


def _unit(v) -> Optional[np.ndarray]:
    try:
        a = np.asarray(v, float)
        n = np.linalg.norm(a)
        return a / n if a.shape == (3,) and n > 0 else None
    except (TypeError, ValueError):
        return None


def twin_degenerate(mp: Dict[str, Any]) -> bool:
    """True when cohere's ``twin_matrix`` returns NaN: the twin plane, rotated into
    the hkl_in/hkl_out frame exactly as cohere does, is parallel to sample_axis."""
    hin, hout = _unit(mp.get("hkl_in")), _unit(mp.get("hkl_out"))
    tp, sa = mp.get("twin_plane"), _unit(mp.get("sample_axis"))
    if hin is None or hout is None or sa is None or tp is None:
        return False
    r3 = np.cross(hin, hout)
    if np.linalg.norm(r3) == 0:
        return True
    r3 /= np.linalg.norm(r3)
    r2 = np.cross(r3, hin)
    r2 /= np.linalg.norm(r2)
    t = np.stack([hin, r2, r3]) @ np.asarray(tp, float)
    return bool(np.linalg.norm(np.cross(t, sa)) < 1e-9 * max(1.0, np.linalg.norm(t)))


def lint_experiment(confs: Dict[str, Dict[str, Any]], defects: Optional[Dict[str, Any]] = None,
                    *, peak_geometry: bool = False) -> List[Dict[str, str]]:
    """Traps for this experiment on this cohere build. ``defects`` is the ``defects``
    block of ``_bcdi_runner.py env``; an empty dict means "unknown build" and only
    build-independent checks run."""
    defects = defects or {}
    traps: List[Dict[str, str]] = []
    main = confs.get("config", {})
    instr = confs.get("config_instr", {})
    rec = confs.get("config_rec", {})
    mp = confs.get("config_mp", {})
    beamline = str(main.get("beamline", ""))
    multipeak = bool(main.get("multipeak", False))

    for k in ("working_dir", "experiment_id", "scan", "beamline"):
        if k not in main:
            traps.append(_trap("error", k, f"conf/config has no {k}", "Hard rules"))
    if "data_dir" not in instr and beamline:
        traps.append(_trap("error", "data_dir", "config_instr has no data_dir", "Hard rules"))

    if multipeak and not peak_geometry:
        if beamline in (defects.get("mp_geometry_unsupported") or []):
            traps.append(_trap(
                "error", "multipeak",
                f"this cohere build cannot compute multi-peak geometry for {beamline} "
                "(its instrument.get_geometry takes no xtal argument, so cohere's "
                "multi-peak preprocess raises). Supply per-peak geometry "
                "(peak_geometry_dir: mp_<scan>_<hkl>/geometry + phasing_data/data.tif).",
                "Traps: multi-peak geometry"))
        if mp and twin_degenerate(mp):
            traps.append(_trap(
                "error", "twin_plane",
                f"twin_plane {mp.get('twin_plane')} rotated into the hkl_in/hkl_out frame "
                f"is parallel to sample_axis {mp.get('sample_axis')}: cohere's twin_matrix "
                "returns NaN and every peak's geometry becomes NaN. Change twin_plane or "
                "supply per-peak geometry.", "Traps: twin matrix"))

    if mp and defects.get("threshold_int_cast"):
        init = mp.get("adapt_threshold_init")
        vals = mp.get("adapt_threshold_vals") or []
        if isinstance(init, int) and not isinstance(init, bool) and \
                any(isinstance(v, float) and v != int(v) for v in vals):
            traps.append(_trap(
                "warning", "adapt_threshold_init",
                f"adapt_threshold_init = {init} is an integer: this build allocates the "
                f"threshold array from it, so adapt_threshold_vals {vals} truncate to 0 and "
                "the shrink-wrap weight gate never fires. Write it as a float "
                f"({float(init)}).", "Traps: adaptive threshold"))

    proc = str(rec.get("processing", "auto")).lower()
    if proc in ("np", "numpy", "cpu") and (defects.get("cpu_xlogy") or defects.get("cpu_get")):
        traps.append(_trap(
            "error" if multipeak and defects.get("cpu_get") else "warning", "processing",
            f"processing = \"{proc}\" runs the CPU path, which this build crashes on "
            f"({', '.join(k for k in ('cpu_xlogy', 'cpu_get') if defects.get(k))}). Use "
            "\"cp\" or \"auto\" on a GPU host.", "Traps: CPU path"))

    if beamline in (defects.get("dark_fallback_ignored") or []) and \
            not instr.get("darkfield_filename"):
        traps.append(_trap(
            "warning", "darkfield_filename",
            f"no darkfield_filename: {beamline}'s fallback to the file's exchange/data_dark "
            "fails silently in this build (it tests the still-unset darkfield), so no bad-"
            "pixel mask is applied. Pass darkfield_filename explicitly.",
            "Traps: 20-ID dark"))

    if defects and not defects.get("deterministic"):
        traps.append(_trap(
            "info", "reproducibility",
            "this build reseeds from the wall clock: two runs of one config differ. Compare "
            "seeds by their metrics, not by voxel equality.", "Traps: reproducibility"))
    return traps


# ── results ─────────────────────────────────────────────────────────────────

def results_dirs(experiment_dir) -> List[Path]:
    root = Path(experiment_dir)
    out = sorted(p for p in root.glob("results_phasing*") if p.is_dir())
    out += sorted(p for p in root.glob("*/results_phasing*") if p.is_dir())
    return [p for p in out if (p / "metrics.txt").is_file() or (p / "errors.txt").is_file()]


def read_metrics(path) -> Dict[str, float]:
    try:
        d = ast.literal_eval(Path(path).read_text().strip())
        return {k: float(v) for k, v in d.items()}
    except Exception:  # noqa: BLE001
        return {}


def read_floats(path) -> np.ndarray:
    try:
        return np.loadtxt(path, ndmin=1)
    except Exception:  # noqa: BLE001
        return np.empty(0)


def read_ranks(path) -> List[Dict[str, Any]]:
    """cohere's GA ``ranks.txt``: per seed, the rank and metrics of each generation."""
    seeds: List[Dict[str, Any]] = []
    cur = None
    for line in Path(path).read_text(errors="replace").splitlines():
        m = re.match(r"^(random\d+|\S+)\s+((?:\d+\s+)+\d+)\s*$", line)
        if m and not line.startswith("start"):
            cur = {"seed": m.group(1), "ranks": [int(x) for x in m.group(2).split()], "metrics": {}}
            seeds.append(cur)
            continue
        mm = re.findall(r"(\w+)\s*:\s*([-\d.eE+]+)", line)
        if cur is not None and mm:
            for k, v in mm:
                cur["metrics"].setdefault(k, []).append(float(v))
    return seeds


def summarize_results(experiment_dir) -> Dict[str, Any]:
    """One result directory per reconstruction id. Each finding is derived from a
    file the run wrote; nothing is inferred from a config."""
    dirs = results_dirs(experiment_dir)
    if not dirs:
        return {"status": "error", "error": f"no results_phasing*/ with metrics.txt or "
                                            f"errors.txt under {experiment_dir}"}
    out = []
    for d in dirs:
        r: Dict[str, Any] = {"results_dir": str(d), "findings": []}
        r["metrics"] = read_metrics(d / "metrics.txt")
        err = read_floats(d / "errors.txt")
        if err.size:
            fin = err[np.isfinite(err) & (err < 1e6)]
            if fin.size:
                r["error_final"] = float(fin[-1])
                r["error_min"] = float(fin.min())
                r["iterations"] = int(err.size)
                if fin.size > 5 and fin[-1] > 2 * fin.min():
                    r["findings"].append({
                        "severity": "warn",
                        "title": f"Final error {fin[-1]:.3g} is {fin[-1] / fin.min():.1f}× the minimum {fin.min():.3g}",
                        "body": "The last steps of the algorithm sequence moved away from the best "
                                "solution. End the sequence with ER, or compare against the seed "
                                "saved at the minimum."})
        pw = d / "peak_weights.txt"
        if pw.is_file():
            w = np.atleast_2d(read_floats(pw))
            if w.size:
                last = w[-1] if w.ndim == 2 else w
                r["peak_weights_final"] = [round(float(x), 4) for x in np.ravel(last)]
                low = [i for i, x in enumerate(np.ravel(last)) if x < 0.5 * np.max(last)]
                if low:
                    r["findings"].append({
                        "severity": "warn",
                        "title": f"Peak(s) {low} down-weighted below half of the strongest",
                        "body": "The coupled reconstruction stopped trusting these reflections. "
                                "Check their data (alien scatter, wrong geometry, truncation) "
                                "before reading strain from them."})
        sup = d / "support.npy"
        if sup.is_file():
            try:
                s = np.load(sup, mmap_mode="r")
                faces = [s[0], s[-1], s[:, 0], s[:, -1], s[:, :, 0], s[:, :, -1]] if s.ndim == 3 else []
                if any(np.any(f) for f in faces):
                    r["findings"].append({
                        "severity": "warn",
                        "title": "Support touches the edge of the array",
                        "body": "The object is not isolated inside the reconstruction box, so it "
                                "wraps around. Increase the array size or tighten the support "
                                "(shrink_wrap_threshold)."})
                r["support_voxels"] = int(np.count_nonzero(s))
                r["array_shape"] = list(s.shape)
            except Exception:  # noqa: BLE001
                pass
        rk = d / "ranks.txt"
        if rk.is_file():
            r["ga_seeds"] = len(read_ranks(rk))
        out.append(r)
    flagged = any(f["severity"] == "warn" for r in out for f in r["findings"])
    return {"status": "success", "verdict": "look", "flagged": flagged,
            "n_results": len(out), "results": out}
