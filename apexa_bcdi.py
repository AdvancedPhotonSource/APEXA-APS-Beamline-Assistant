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

    cv = defects.get("converter_ver")
    have = (confs.get("config") or {}).get("converter_ver")
    if cv is not None and (have is None or (isinstance(have, int) and have < cv)):
        traps.append(_trap(
            "error", "converter_ver",
            f"conf/config has converter_ver = {have} but this cohere build is at {cv}: cohere "
            "will try to convert it as an old-format config, and its converter raises on keys a "
            f"current config does not have (KeyError 'pc_interval'). Add converter_ver = {cv} to "
            "conf/config (setup_bcdi_experiment writes it).", "Traps: config converter"))

    ch = defects.get("cuda_headers") or {}
    if ch.get("mismatch") and not ch.get("matching_cuda_path") and \
            str(rec.get("processing", "auto")).lower() not in ("np", "numpy", "cpu"):
        traps.append(_trap(
            "error", "CUDA_PATH",
            f"cupy's NVRTC {ch.get('nvrtc')} would compile against the CUDA "
            f"{ch.get('cuda_path_version')} headers at {ch.get('cuda_path')}, which it cannot "
            "parse, and no matching toolkit was found under /usr/local: every reconstruction "
            "fails and cohere's GA stops with 'IndexError: list index out of range'. Set "
            "APEXA_COHERE_CUDA_PATH to a CUDA toolkit with the same major version as NVRTC.",
            "Traps: CUDA headers"))

    proc = str(rec.get("processing", "auto")).lower()
    if proc in ("np", "numpy", "cpu") and (defects.get("cpu_xlogy") or defects.get("cpu_get")):
        traps.append(_trap(
            "error" if multipeak and defects.get("cpu_get") else "warning", "processing",
            f"processing = \"{proc}\" runs the CPU path, which this build crashes on "
            f"({', '.join(k for k in ('cpu_xlogy', 'cpu_get') if defects.get(k))}). Use "
            "\"cp\" or \"auto\" on a GPU host.", "Traps: CPU path"))

    prep = confs.get("config_prep") or {}
    roi = prep.get("roi")
    if roi is not None and str(prep.get("roi_format", "")) == "center_point_dist" and \
            (not isinstance(roi, (list, tuple)) or len(roi) != 4):
        traps.append(_trap(
            "error", "roi",
            f"roi {roi} with roi_format \"center_point_dist\" needs four values "
            "[centre_x, centre_y, size_x, size_y]; cohere unpacks exactly four (det.py) and "
            "the run fails in preprocess.", "Traps: 20-ID dark"))

    # prepared multi-peak data: no beamline preprocess (no dark used), and each peak's
    # geometry file carries its own DetX/DetY/DetZ
    prepared_mp = multipeak and peak_geometry
    if beamline in (defects.get("dark_fallback_ignored") or []) and not prepared_mp and \
            not instr.get("darkfield_filename"):
        traps.append(_trap(
            "warning", "darkfield_filename",
            f"no darkfield_filename: {beamline}'s fallback to the file's exchange/data_dark "
            "fails silently in this build (it tests the still-unset darkfield), so no bad-"
            "pixel mask is applied. Pass darkfield_filename explicitly.",
            "Traps: 20-ID dark"))

    if (str(instr.get("diffractometer", "")) == "20ide" or beamline == "aps_20ide") and not prepared_mp:
        gone = [k for k in ("DetX", "DetY", "DetZ") if k not in instr]
        if gone:
            traps.append(_trap(
                "warning", "DetZ",
                f"config_instr has no {', '.join(gone)}: cohere's 20ide reader then looks for "
                "DMS/DetX|DetY|DetZ at the scan file's root and silently skips them when "
                "absent (20-ID Lambda files keep motors under instrument/ and carry no Det* "
                "motors). Give the detector position in mm from the logbook or the alignment.",
                "Traps: 20-ID metadata"))

    if defects and not defects.get("deterministic"):
        traps.append(_trap(
            "info", "reproducibility",
            "this build reseeds from the wall clock: two runs of one config differ. Compare "
            "seeds by their metrics, not by voxel equality.", "Traps: reproducibility"))
    return traps


# ── results ─────────────────────────────────────────────────────────────────

def results_dirs(experiment_dir) -> List[Path]:
    """Result folders: results_phasing*/ (GA or single run), and results_phasing*/<n>/,
    where cohere writes each start of a multi-start run without GA."""
    root = Path(experiment_dir)
    top = sorted(p for p in root.glob("results_phasing*") if p.is_dir())
    top += sorted(p for p in root.glob("*/results_phasing*") if p.is_dir())
    out = []
    for p in top:
        out.append(p)
        out += sorted((q for q in p.iterdir() if q.is_dir() and q.name.isdigit()), key=lambda q: int(q.name))
    return [p for p in out if (p / "metrics.txt").is_file() or (p / "errors.txt").is_file()]


def object_masks_agree(a, b, iso: float = 0.3) -> Dict[str, Any]:
    """Overlap of two reconstructions on one grid: Dice of the amplitude masks
    (|a| > iso·max) after centre-of-mass alignment, for b as is and for its twin (the
    inverted object, which fits the data equally well). Returns the better of the two."""
    from scipy import ndimage
    a, b = np.abs(np.asarray(a)), np.abs(np.asarray(b))
    if a.shape != b.shape or not a.any() or not b.any():
        return {"dice": None, "twin": None}
    m1 = a > iso * a.max()
    c1 = np.array(ndimage.center_of_mass(m1))
    best = {"dice": -1.0, "twin": None}
    for twin in (False, True):
        m2 = (b[::-1, ::-1, ::-1] if twin else b) > iso * b.max()
        sh = np.round(c1 - np.array(ndimage.center_of_mass(m2))).astype(int)
        m2 = np.roll(m2, tuple(sh), axis=(0, 1, 2))
        d = 2.0 * float((m1 & m2).sum()) / float(m1.sum() + m2.sum())
        if d > best["dice"]:
            best = {"dice": round(d, 3), "twin": twin}
    return best


_STARTS_AGREE = 0.8   # Dice at or above which two starts are the same object


def compare_starts(dirs: List[Path], results: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Independent starts (results_phasing/<n>/): each start's chi and overlap with the
    lowest-chi start. Equal chi with different objects means the data do not pin one
    solution down; one start alone is then not a result."""
    starts = [(d, r) for d, r in zip(dirs, results) if d.name.isdigit()]
    if len(starts) < 2:
        return None
    chi = [r.get("metrics", {}).get("chi", r.get("error_final")) for _, r in starts]
    if any(c is None for c in chi):
        return None
    ib = int(np.argmin(chi))
    try:
        ref = np.load(starts[ib][0] / "image.npy")
    except Exception:  # noqa: BLE001
        ref = None
    rows = []
    for (d, r), c in zip(starts, chi):
        row = {"start": d.name, "chi": round(float(c), 5), "support_voxels": r.get("support_voxels")}
        if ref is not None and d != starts[ib][0]:
            try:
                row.update(object_masks_agree(ref, np.load(d / "image.npy")))
            except Exception:  # noqa: BLE001
                pass
        rows.append(row)
    dices = [x["dice"] for x in rows if x.get("dice") is not None]
    agree = sum(dd >= _STARTS_AGREE for dd in dices)
    return {"n_starts": len(rows), "best_start": starts[ib][0].name, "best_dir": str(starts[ib][0]),
            "chi_min": round(float(min(chi)), 5), "chi_max": round(float(max(chi)), 5),
            "agree_with_best": agree, "compared": len(dices), "agree_threshold_dice": _STARTS_AGREE,
            "starts": rows}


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
                # Multi-peak only: the error at each iteration is the active peak's, so the
                # last value is one peak's. A single-peak ER/HIO sequence ends on ER, whose
                # last value is the meaningful one (a tail would mix in HIO's ~1).
                multipeak = (d / "peak_weights.txt").is_file()
                tail = fin[-max(10, fin.size // 5):]
                if multipeak:
                    r["error_tail_median"] = float(np.median(tail))
                if multipeak and fin.size > 20 and fin[-1] > 2 * r["error_tail_median"]:
                    r["findings"].append({
                        "severity": "info",
                        "title": f"Final error {fin[-1]:.3g} is a spike: the median of the last "
                                 f"{tail.size} iterations is {r['error_tail_median']:.3g}",
                        "body": "In a multi-peak run the error at each iteration is the active peak's, "
                                "and the peak switches every few iterations, so the last value (the "
                                "reported chi) belongs to one peak. Compare runs by the tail median."})
                elif fin.size > 5 and fin[-1] > 2 * fin.min():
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
    starts = compare_starts(dirs, out)
    extra: Dict[str, Any] = {}
    if starts:
        extra["starts"] = starts
        if starts["compared"] and starts["agree_with_best"] < 0.5 * starts["compared"]:
            home = next(r for r in out if r["results_dir"] == starts["best_dir"])
            home["findings"].append({
                "severity": "warn",
                "title": (f"Independent starts disagree: {starts['agree_with_best']} of "
                          f"{starts['compared']} give the best start's object (Dice ≥ {_STARTS_AGREE}, "
                          f"twin allowed), at chi {starts['chi_min']:.3g}–{starts['chi_max']:.3g}"),
                "body": "Different objects fit the data about equally well, so no single start is "
                        "the reconstruction. Phase more reflections together (multi-peak), add "
                        "starts with GA, or tighten the support before reading shape or strain."})
    flagged = any(f["severity"] == "warn" for r in out for f in r["findings"])
    return {"status": "success", "verdict": "look", "flagged": flagged, **extra,
            "verdict_reason": ("phase retrieval has no automatic acceptance test, so a run is never "
                               "called a pass: look at the amplitude and phase. "
                               + ("Findings above need attention first." if flagged else
                                  "No check failed (error curve, support at the edge, peak weights).")),
            "n_results": len(out), "results": out}


# ── fringe sizing (before phasing) ──────────────────────────────────────────
#
# A crystal of extent D along a direction perpendicular to the exit beam puts
# fringes on the detector with period  Δx = λL/D.  Along the rocking direction
# the period is  Δω = λ/(2·sinθ·D)  (Δq = 2π/D, q = 4π·sinθ/λ).  Phasing needs at
# least two pixels per fringe (oversampling ≥ 2), so λL/(2p) is the largest
# crystal this geometry can phase — a limit of the detector, not a size.
#
# Why each step is done this way (each was a real failure on 20-ID data):
# * hot pixels are found from the dark and from pixels that stay bright through
#   the whole rocking scan — never from a data frame's own brightness, which
#   masks the Bragg peak itself and punches fake minima into it;
# * frames inside the rocking-curve FWHM are summed and the lineout is a band,
#   not a single pixel row: a photon-counting detector away from the peak holds
#   0–3 counts per pixel, and minima of such a line are shot noise;
# * a minimum counts only if it is ≥ 2σ below both neighbouring maxima, judged
#   after the Anscombe transform (Poisson → unit variance);
# * an FFT of a crop is not used: its peaks follow the crop size.

# 2σ, not 3σ: the BCDI practice at 20-ID (M. Angelone, 18 Dec 2026) — 3σ rejected
# fringes the beamline accepts. Per-call override: fringe_size(min_sigma=...).
_MIN_SIG = 2.0        # minimum depth, in Poisson σ, for a fringe minimum


def _anscombe(counts: np.ndarray) -> np.ndarray:
    return 2.0 * np.sqrt(np.clip(counts, 0, None) + 0.375)


def fringe_minima(counts: np.ndarray, center: int, *, sig: float = _MIN_SIG) -> Dict[str, Any]:
    """Significant minima of a 1-D count profile and the fringe period they imply.

    ``counts`` are summed raw counts (dark-subtracted), NaN where masked.
    Returns the minima positions, the central-lobe period (half the distance
    between the first minimum on each side of ``center``), the median spacing of
    the outer minima, and a status: ``resolved`` (both estimates agree within
    40 %), ``inconsistent``, ``central_lobe_only`` or ``not_resolved``."""
    from scipy.signal import find_peaks
    c = np.asarray(counts, float)
    good = np.isfinite(c)
    if good.sum() < 8:
        return {"status": "not_resolved", "minima_px": [], "reason": "profile has < 8 unmasked pixels"}
    x = np.arange(c.size)
    c = np.interp(x, x[good], c[good])            # bridge masked pixels, never invent a dip
    a = _anscombe(c)
    mins, _ = find_peaks(-a, prominence=sig)
    mins = [int(m) for m in mins if good[m]]
    lo_c, hi_c = max(0, center - 3), min(c.size, center + 4)
    center = lo_c + int(np.argmax(c[lo_c:hi_c]))    # the profile's own maximum
    left = [m for m in mins if m < center]
    right = [m for m in mins if m > center]
    out: Dict[str, Any] = {"minima_px": mins, "center_px": int(center),
                           "peak_counts": float(c[center]),
                           "significance_sigma": sig}
    p_central = None
    if left and right:
        p_central = (right[0] - left[-1]) / 2.0
        out["central_lobe_px"] = [left[-1], right[0]]
        out["period_central_px"] = p_central
    outer = np.r_[np.diff(left[::-1]) * -1 if len(left) > 1 else [],
                  np.diff(right) if len(right) > 1 else []]
    outer = outer[outer > 0]
    p_outer = float(np.median(outer)) if outer.size else None
    if outer.size:
        out["outer_spacings_px"] = [float(s) for s in outer]
        out["period_outer_px"] = p_outer
    if p_central and p_outer:
        r = p_central / p_outer
        out["central_over_outer"] = round(r, 3)
        if 1 / 1.4 <= r <= 1.4:
            out["status"] = "resolved"
            out["period_px"] = float(np.median([p_central] + list(outer)))
        else:
            out["status"] = "inconsistent"
            out["period_px"] = p_outer
            out["reason"] = (f"central lobe gives {p_central:.1f} px per fringe but the outer "
                             f"minima are {p_outer:.1f} px apart; a sinc-like profile has "
                             "them equal. Shape, strain or noise — look at the plate.")
    elif p_central:
        out["status"] = "central_lobe_only"
        out["period_px"] = p_central
        out["reason"] = "only the first minimum on each side is significant"
    else:
        out["status"] = "not_resolved"
        out["reason"] = (f"no minimum ≥ {sig:g}σ on both sides of the peak: fringes are "
                         "finer than a pixel, or too faint for the counts collected")
    return out


def _fwhm(y: np.ndarray, x: np.ndarray) -> Optional[Tuple[float, float, float]]:
    """(FWHM, left, right) of the main peak of ``y`` by linear interpolation."""
    y = np.asarray(y, float)
    if y.size < 3 or not np.isfinite(y).any():
        return None
    k = int(np.nanargmax(y))
    base = float(np.nanmin(y))
    half = base + (y[k] - base) / 2
    i = k
    while i > 0 and y[i] > half:
        i -= 1
    j = k
    while j < y.size - 1 and y[j] > half:
        j += 1
    if y[i] > half or y[j] > half:
        return None

    def cross(a, b):
        return x[a] + (half - y[a]) * (x[b] - x[a]) / (y[b] - y[a])
    lo, hi = cross(i, i + 1), cross(j - 1, j)
    return float(hi - lo), float(lo), float(hi)


def mask_hot_pixels(frames: np.ndarray, dark: Optional[np.ndarray]) -> Tuple[np.ndarray, Dict[str, int]]:
    """Bad-pixel mask (True = bad) from the dark and from pixels bright through the
    whole scan. A pixel that is bright only in some frames is signal, not hot."""
    n = frames.shape[0]
    bad = np.zeros(frames.shape[1:], bool)
    counts: Dict[str, int] = {}
    if dark is not None:
        d = np.asarray(dark, float)
        med = float(np.median(d))
        hot_d = d > med + 10.0 * math.sqrt(med + 1.0) + 5.0
        bad |= hot_d
        counts["hot_in_dark"] = int(hot_d.sum())
    # persistent AND isolated: bright through the scan and much brighter than its
    # own neighbours. Brightness alone is not enough — a strong peak's rocking
    # tails keep its core above background in most frames, but its neighbours are
    # bright too (fringes span >= 2 px when the scan is phaseable).
    if n >= 5:
        from scipy.ndimage import median_filter
        pmed = np.empty(frames.shape[1:], np.float32)
        for r0 in range(0, frames.shape[1], 128):      # row blocks: bounded memory
            pmed[r0:r0 + 128] = np.median(frames[:, r0:r0 + 128], axis=0)
        local = median_filter(pmed, size=3, mode="nearest")
        pers = pmed > 5.0 * local + 5.0
        counts["persistent"] = int((pers & ~bad).sum())
        bad |= pers
    counts["total"] = int(bad.sum())
    return bad, counts


def geometry_from(*, detector_distance_m: float = 0.0, two_theta_deg: float = 0.0,
                  detector_xyz_mm: Optional[Sequence[float]] = None) -> Dict[str, Any]:
    """L and 2θ from what was given. ``detector_xyz_mm`` is cohere's 20ide
    (DetX, DetY, DetZ) in mm with the beam along +z: L = |r|, cos 2θ = z/|r|."""
    g: Dict[str, Any] = {}
    if detector_xyz_mm is not None and len(detector_xyz_mm) == 3:
        r = np.asarray(detector_xyz_mm, float)
        n = float(np.linalg.norm(r))
        if n > 0:
            g["L_m"] = n / 1000.0
            g["two_theta_deg"] = math.degrees(math.acos(max(-1.0, min(1.0, r[2] / n))))
            g["source"] = f"detector_xyz_mm {list(map(float, r))}"
    if detector_distance_m:
        g["L_m"] = float(detector_distance_m)
        g["source"] = "detector_distance_m argument" + (" (overrides |xyz|)" if "source" in g else "")
    if two_theta_deg:
        g["two_theta_deg"] = float(two_theta_deg)
    return g


def fringe_size(frames: np.ndarray, *, dark: Optional[np.ndarray] = None,
                omega_deg: Optional[np.ndarray] = None, wavelength_A: float = 0.0,
                L_m: float = 0.0, two_theta_deg: float = 0.0, pixel_um: float = 0.0,
                band_px: int = 2, roi_half_px: int = 20, window_px: int = 100,
                peak_near_yx=None, min_sigma: float = _MIN_SIG) -> Dict[str, Any]:
    """Crystal size from the fringes of one rocking scan (frames × rows × cols).

    Sizes are given only for inputs that were supplied; periods in pixels and
    frames are always reported."""
    f = np.asarray(frames)
    if f.ndim != 3 or f.shape[0] < 3:
        return {"status": "error", "error": f"need a rocking scan (n ≥ 3, rows, cols); got {f.shape}"}
    n, H, W = f.shape
    bad, mcounts = mask_hot_pixels(f, dark)
    d = np.asarray(dark, np.float32) if dark is not None else np.zeros((H, W), np.float32)
    # dark-subtracted per-frame totals around the peak need the peak first
    total = np.zeros((H, W), np.float64)
    for k in range(n):
        total += np.clip(f[k].astype(np.float32) - d, 0, None)
    total[bad] = 0
    from scipy.ndimage import uniform_filter
    _, peaks = peak_candidates(total)
    if not peaks:
        return {"status": "error", "error": "no peak above background in the summed frames"}
    chosen, why = choose_peak(peaks, peak_near_yx)
    cy, cx = chosen["px"]
    y0, y1 = max(0, cy - roi_half_px), min(H, cy + roi_half_px + 1)
    x0, x1 = max(0, cx - roi_half_px), min(W, cx + roi_half_px + 1)
    roi_bad = bad[y0:y1, x0:x1]
    rock = np.array([float(np.clip(f[k, y0:y1, x0:x1].astype(np.float32) - d[y0:y1, x0:x1], 0, None)[~roi_bad].sum())
                     for k in range(n)])
    w = np.asarray(omega_deg, float) if omega_deg is not None and len(omega_deg) == n else np.arange(n, dtype=float)
    w_unit = "deg" if omega_deg is not None and len(omega_deg) == n else "frame"
    kpk = int(np.argmax(rock))
    fw = _fwhm(rock, w)
    if fw:
        sel = np.where((w >= fw[1]) & (w <= fw[2]))[0]
    else:
        sel = np.array([kpk])
    if sel.size == 0:
        sel = np.array([kpk])
    img = np.zeros((H, W), np.float64)
    for k in sel:
        img += np.clip(f[k].astype(np.float32) - d, 0, None)
    img[bad] = np.nan
    # re-centre on the summed frames (the rocking peak can drift a few pixels)
    # near the chosen peak only: a brighter second peak must not pull it away
    s2 = uniform_filter(np.nan_to_num(img), size=3)
    rc = 5                                            # "a few pixels" of drift
    wy0, wx0 = max(0, cy - rc), max(0, cx - rc)
    win = s2[wy0:cy + rc + 1, wx0:cx + rc + 1]
    dy, dx = (int(v) for v in np.unravel_index(int(np.argmax(win)), win.shape))
    cy, cx = wy0 + dy, wx0 + dx
    b = int(max(0, band_px))

    def band(axis: int) -> Tuple[np.ndarray, int, int]:
        if axis == 1:      # profile along columns (x), summed over rows cy±b
            blk = img[max(0, cy - b):cy + b + 1, :]
            lo, hi = max(0, cx - window_px), min(W, cx + window_px + 1)
            prof = blk[:, lo:hi]
            ctr = cx - lo
        else:              # profile along rows (y), summed over cols cx±b
            blk = img[:, max(0, cx - b):cx + b + 1].T
            lo, hi = max(0, cy - window_px), min(H, cy + window_px + 1)
            prof = blk[:, lo:hi]
            ctr = cy - lo
        nn = np.isfinite(prof).sum(axis=0)
        s = np.where(nn > 0, np.nansum(prof, axis=0) * (prof.shape[0] / np.maximum(nn, 1)), np.nan)
        return s, ctr, lo

    res: Dict[str, Any] = {
        "status": "success", "frames": int(n), "shape": [int(H), int(W)],
        "peak_pixel_yx": [cy, cx], "peak_chosen": why,
        "peak_candidates_yx": [q["px"] for q in peaks], "masked_pixels": mcounts,
        "masked_in_peak_roi": int(roi_bad.sum()),
        "frames_summed": [int(sel[0]), int(sel[-1])], "band_px": b,
        "rocking": {"axis_unit": w_unit, "axis": [float(v) for v in w],
                    "counts": [float(v) for v in rock], "peak_index": kpk,
                    "peak_at": float(w[kpk])},
        "inputs": {"wavelength_A": wavelength_A or None, "L_m": L_m or None,
                   "two_theta_deg": two_theta_deg or None, "pixel_um": pixel_um or None,
                   "min_sigma": float(min_sigma)},
    }
    if fw:
        res["rocking"]["fwhm"] = fw[0]
    edge = kpk in (0, n - 1) or fw is None or fw[1] <= w[0] or fw[2] >= w[-1]
    if edge:
        res["rocking"]["truncated"] = True
    lam_L = (wavelength_A * 1e-10 * L_m) if (wavelength_A and L_m) else None
    if lam_L and pixel_um:
        res["max_phaseable_size_um"] = lam_L / (2 * pixel_um * 1e-6) * 1e6
        res["pixel_limit_um"] = lam_L / (pixel_um * 1e-6) * 1e6
    for name, axis, label in (("along_x", 1, "detector columns (x)"),
                              ("along_y", 0, "detector rows (y)")):
        prof, ctr, lo = band(axis)
        fm = fringe_minima(prof, ctr, sig=min_sigma)
        fm["profile"] = [None if not np.isfinite(v) else float(v) for v in prof]
        fm["profile_start_px"] = int(lo)
        fm["direction"] = label
        if "period_px" in fm:
            fm["pixels_per_fringe"] = fm["period_px"]
            if lam_L and pixel_um:
                fm["size_um"] = lam_L / (fm["period_px"] * pixel_um * 1e-6) * 1e6
        res[name] = fm
    # rocking direction: fringes if resolved, else the FWHM as a lower bound
    rk = res["rocking"]
    if w_unit == "deg":
        rf = fringe_minima(rock, kpk, sig=min_sigma)
        rk["fringes"] = {k: v for k, v in rf.items() if k != "peak_counts"}
        if two_theta_deg and wavelength_A:
            s = math.sin(math.radians(two_theta_deg / 2))
            if rf.get("period_px"):
                step = float(np.median(np.diff(w)))
                dw = math.radians(rf["period_px"] * step)
                rk["size_um"] = wavelength_A * 1e-4 / (2 * s * dw)
            if fw:
                rk["size_from_fwhm_um_lower_bound"] = 0.886 * wavelength_A * 1e-4 / (2 * s * math.radians(fw[0]))
    return res


def fringe_findings(r: Dict[str, Any]) -> List[Dict[str, str]]:
    """Findings for a fringe_size result (severity bad | warn | solid)."""
    out: List[Dict[str, str]] = []

    def add(sev, title, body):
        out.append({"severity": sev, "title": title, "body": body})
    inp = r.get("inputs", {})
    if not (inp.get("wavelength_A") and inp.get("L_m") and inp.get("pixel_um")):
        add("warn", "No size: geometry incomplete",
            "wavelength, detector distance and pixel size are all needed for D = λL/(period·p); "
            "periods are given in pixels only. Supply them from the scan metadata, config_instr "
            "or the logbook — not from a previous answer.")
    cands = r.get("peak_candidates_yx") or []
    if len(cands) > 1:
        pk = r.get("peak_pixel_yx") or cands[0]
        mine = min(cands, key=lambda q: math.hypot(q[0] - pk[0], q[1] - pk[1]))
        add("warn", f"{len(cands)} peaks in these frames",
            f"analysed the peak at row/col {pk} ({r.get('peak_chosen')}); "
            f"others at {[q for q in cands if q is not mine]}. If it is not the target grain's "
            "reflection, rerun with peak_near_yx.")
    if r.get("masked_in_peak_roi"):
        add("warn", f"{r['masked_in_peak_roi']} masked pixels inside the peak",
            "masked pixels are bridged, not zeroed, but a hole in the central lobe can hide a minimum. "
            "Check the dark used for the mask.")
    if r.get("rocking", {}).get("truncated"):
        add("warn", "Rocking curve not fully covered",
            "the peak or its half-maximum touches the first or last frame: the scan does not "
            "cover the whole rocking curve, so the rocking-direction size is unreliable and "
            "fringes on that side are missing.")
    for key in ("along_x", "along_y"):
        fm = r.get(key) or {}
        st = fm.get("status")
        d = fm.get("direction", key)
        if st == "resolved":
            sz = f", D ≈ {fm['size_um']:.2f} µm" if "size_um" in fm else ""
            add("solid", f"Fringes resolved along {d}",
                f"{fm['period_px']:.1f} px per fringe from {len(fm.get('minima_px', []))} minima "
                f"≥ {fm.get('significance_sigma', _MIN_SIG):g}σ{sz}.")
        elif st:
            add("warn", f"Fringes {st.replace('_', ' ')} along {d}", fm.get("reason", ""))
        ppf = fm.get("pixels_per_fringe")
        if ppf is not None and ppf < 2:
            add("bad", f"Undersampled along {d}",
                f"{ppf:.1f} px per fringe < 2: this direction cannot be phased at this distance.")
    return out


# ── scan files ──────────────────────────────────────────────────────────────

_H5_FRAMES = ("exchange/data", "entry/data/data", "data")
_H5_OMEGA = ("exchange/theta",)
_H5_DARK = ("exchange/data_dark",)
# cohere's 20ide diffractometer reads these paths (diffractometers.py
# parse_metadata); some 20-ID files keep the same groups under instrument/.
_H5_ENERGY = ("HEM/Energy", "instrument/HEM/Energy")
_H5_DET = {ax: (f"DMS/{ax}", f"instrument/DMS/{ax}") for ax in ("DetX", "DetY", "DetZ")}


def _first(h5, paths):
    for p in paths:
        if p in h5:
            return p
    return None


def _scan_number(name: str) -> Optional[int]:
    m = re.search(r"_(\d+)(?:\.[^/]*)?$", name)
    return int(m.group(1)) if m else None


def nearest_darks(scan_file) -> List[str]:
    """Dark files beside a scan: the nearest-numbered one before and after it."""
    p = Path(scan_file)
    n = _scan_number(p.name)
    if n is None or not p.parent.is_dir():
        return []
    darks = [(q, _scan_number(q.name)) for q in p.parent.iterdir()
             if "dark" in q.name.lower() and q.is_file() and q.suffix == p.suffix]
    darks = [(q, k) for q, k in darks if k is not None]
    before = sorted((k, q) for q, k in darks if k <= n)
    after = sorted((k, q) for q, k in darks if k >= n)
    out = []
    if before:
        out.append(str(before[-1][1]))
    if after and str(after[0][1]) not in out:
        out.append(str(after[0][1]))
    return out


def read_scan(scan_file, dark_files: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Frames, ω, dark and metadata from an HDF5 scan; each value carries its source."""
    import h5py
    meta: Dict[str, Any] = {"sources": {}}
    with h5py.File(scan_file, "r") as h:
        fp = _first(h, _H5_FRAMES)
        if fp is None:
            raise ValueError(f"no frame dataset ({', '.join(_H5_FRAMES)}) in {scan_file}")
        frames = h[fp][()]
        meta["sources"]["frames"] = fp
        op = _first(h, _H5_OMEGA)
        if op is not None and h[op].shape[0] == frames.shape[0]:
            meta["omega_deg"] = np.asarray(h[op][()], float)
            meta["sources"]["omega"] = op
        ep = _first(h, _H5_ENERGY)
        if ep is not None:
            meta["energy_kev"] = float(np.ravel(h[ep][()])[0])
            meta["sources"]["energy"] = ep
        det = {}
        for ax, paths in _H5_DET.items():
            dp = _first(h, paths)
            if dp is not None:
                det[ax] = float(np.ravel(h[dp][()])[0])
                meta["sources"][ax] = dp
        if det:
            meta["detector_mm"] = det
        meta["cohere_20ide_paths_present"] = {k: (k in h) for k in
                                               ("HEM/Energy", "DMS/DetZ", "DMS/DetX", "DMS/DetY",
                                                "SMS/E/HR/samRy")}
        own_dark = h[_H5_DARK[0]][()] if _H5_DARK[0] in h else None
    dark = None
    used = []
    for df in (dark_files or []):
        with h5py.File(df, "r") as h:
            dp = _first(h, _H5_FRAMES)
            if dp is None:
                continue
            d = np.asarray(h[dp][()], np.float32)
            d = d.mean(axis=0) if d.ndim == 3 else d
            dark = d if dark is None else dark + d
            used.append(df)
    if dark is not None:
        dark /= len(used)
        meta["sources"]["dark"] = used
    elif own_dark is not None:
        d = np.asarray(own_dark, np.float32)
        dark = d.mean(axis=0) if d.ndim == 3 else d
        meta["sources"]["dark"] = f"{scan_file}:{_H5_DARK[0]}"
    meta["frames"] = frames
    meta["dark"] = dark
    return meta


# ── config from the scan file ───────────────────────────────────────────────
# What cohere's 20ide reader (diffractometers.py parse_metadata) looks for, at the
# file root. Later 20-ID files keep the same groups under instrument/, where cohere
# finds nothing and says nothing; without scanmot_del its geometry step raises.
_H5_SCANMOT = {"samRy": ("SMS/E/HR/samRy", "instrument/SMS/E/HR/samRy")}
# The detector tower (D4) motors. They are NOT cohere's DetX/DetY: at the start of a
# beamtime the beam is put on the detector centre and that offset is logged; the
# detector position is tower + offset (the beamline's "calculated" D4X_L/D4Y_L).
_H5_TOWER = {"x": ("DMS/D4_1/x", "instrument/DMS/D4_1/x"),
             "y": ("DMS/D4_1/y", "instrument/DMS/D4_1/y")}
# cohere names 20-ID scans xxx_<scan>.<detector>.h5; the token is short for the class.
_DET_TOKEN = {"lmd": "Lambda", "lambda": "Lambda", "asi": "ASI", "bse": "BSE"}
_SCAN_READERS = {"aps_20ide"}


def find_scan_file(data_dir, scan: int) -> Optional[Path]:
    """The scan's .h5 by cohere's own rule: int(name.split('.')[0].split('_')[-1])."""
    d = Path(data_dir)
    if not d.is_dir():
        return None
    for p in sorted(d.iterdir()):
        if not (p.is_file() and p.name.endswith(".h5")):
            continue
        try:
            n = int(p.name.split(".")[0].split("_")[-1])
        except ValueError:
            continue
        if n == scan and "dark" not in p.name.lower():
            return p
    return None


def _rocking_signal(ds) -> np.ndarray:
    """Σ frames − n·min(frames) per pixel: what changes through the rocking scan. A Bragg
    peak rocks through; a hot or stuck pixel and the background are the same in every
    frame and drop out (a dark does not mask a pixel that is only hot under beam)."""
    acc = np.zeros(ds.shape[1:], np.float64)
    lo = np.full(ds.shape[1:], np.inf)
    for i in range(0, ds.shape[0], 16):
        blk = np.asarray(ds[i:i + 16], np.float64)
        acc += blk.sum(axis=0)
        lo = np.minimum(lo, blk.min(axis=0))
    return acc - ds.shape[0] * lo


def peak_candidates(img: np.ndarray, *, size: int = 5, border: int = 3, rel: float = 0.05,
                    min_sep: int = 10, n: int = 6) -> Tuple[np.ndarray, List[Dict[str, Any]]]:
    """Distinct peaks in a 2-D image, brightest first: local maxima of a `size`-pixel
    median (which removes isolated hot, flickering and bit-flip pixels, not a peak
    spread over many pixels), `border` edge pixels ignored, at least `rel` of the
    brightest above background and `min_sep` pixels apart. Returns (smoothed, peaks)."""
    from scipy import ndimage
    sm = ndimage.median_filter(np.nan_to_num(np.asarray(img, np.float64)), size=size)
    if border:
        sm[:border] = 0
        sm[-border:] = 0
        sm[:, :border] = 0
        sm[:, -border:] = 0
    bkg = float(np.median(sm))
    mx = float(sm.max())
    lm = (ndimage.maximum_filter(sm, size=2 * min_sep + 1) == sm) & (sm > bkg + rel * (mx - bkg))
    ii, jj = np.nonzero(lm)
    out: List[Dict[str, Any]] = []
    for k in np.argsort(sm[ii, jj])[::-1]:      # a median's flat top is one peak, not several
        p = [int(ii[k]), int(jj[k])]
        if all(max(abs(p[0] - q["px"][0]), abs(p[1] - q["px"][1])) > min_sep for q in out):
            out.append({"px": p, "counts": float(sm[p[0], p[1]])})
            if len(out) == n:
                break
    return sm, out


def choose_peak(peaks: List[Dict[str, Any]], near=None) -> Tuple[Dict[str, Any], str]:
    """The peak nearest `near` (a pixel in the same orientation), else the brightest."""
    if near is not None and peaks:
        p = min(peaks, key=lambda q: math.hypot(q["px"][0] - near[0], q["px"][1] - near[1]))
        d = math.hypot(p["px"][0] - near[0], p["px"][1] - near[1])
        return p, f"nearest to the requested pixel {list(near)} ({d:.0f} px away)"
    return peaks[0], "brightest" + (f" of {len(peaks)} peaks" if len(peaks) > 1 else "")


# Pixel pitch (mm) per cohere detector, as cohere's own aps_20ide/detectors.py declares it
# (Lambda.pixel = (55.0e-6, 55e-6)). Used only when a detector_zero gives no pixel_mm.
_PIXEL_MM = {"Lambda": 0.055}
_ZERO_AXES = {"+x", "-x", "+y", "-y"}


def detector_zero_check(zero: Any, detector: str = "") -> Tuple[Optional[Dict[str, Any]], str]:
    """Normalise a detector-zero record, or say what is missing.

    A detector zero is what the beamline logs when it puts the direct beam on the
    detector: the tower reading `tower_mm` [x, y] and the pixel `pixel_yx` [row, col]
    (file frame) the beam hit, plus `axes` {"row": "+y", "col": "+x"} — which tower
    axis moves the image along each pixel axis, and the sign (moving the tower +1 mm
    moves a fixed spot +1/pixel_mm px). `pixel_mm` defaults to cohere's pitch for the
    detector. Nothing else is assumed: axes are a measured fact of the mounting."""
    if not isinstance(zero, dict):
        return None, "detector_zero must be a dict {tower_mm, pixel_yx, axes[, pixel_mm]}"
    try:
        t = [float(v) for v in zero["tower_mm"]]
        p = [float(v) for v in zero["pixel_yx"]]
    except (KeyError, TypeError, ValueError):
        return None, "detector_zero needs tower_mm [x, y] and pixel_yx [row, col]"
    if len(t) != 2 or len(p) != 2:
        return None, "detector_zero tower_mm and pixel_yx each take two values"
    axes = zero.get("axes") or {}
    a = {k: str(axes.get(k, "")).replace(" ", "").lower() for k in ("row", "col")}
    if not all(v in _ZERO_AXES for v in a.values()) or a["row"][1] == a["col"][1]:
        return None, ("detector_zero needs axes {'row': '±x|±y', 'col': '±x|±y'} (one tower "
                      "axis each): which tower axis moves the image along rows and columns. "
                      "Measure it from two scans of one spot at different tower positions.")
    px = zero.get("pixel_mm") or _PIXEL_MM.get(detector)
    if not px or float(px) <= 0:
        return None, f"detector_zero needs pixel_mm (no known pitch for detector {detector!r})"
    return {"tower_mm": t, "pixel_yx": p, "axes": a, "pixel_mm": float(px)}, ""


def _zero_terms(zero: Dict[str, Any]):
    for i, k in enumerate(("row", "col")):
        s, ax = zero["axes"][k]
        yield i, (1.0 if s == "+" else -1.0), (0 if ax == "x" else 1)


def predicted_pixel(zero: Dict[str, Any], tower: Dict[str, float], target_mm=None) -> List[float]:
    """Where a spot lands (file row, col) with the tower at `tower` {x, y}: the spot's
    lab position at the detector `target_mm` [x, y] (e.g. an FF spot scaled to the
    detector distance), or — none given — the direct-beam pixel, which is where a
    tower set by the detector calculator (tower = target + zero) aims it."""
    T = (tower["x"], tower["y"])
    out = list(zero["pixel_yx"])
    if target_mm is not None:
        for i, s, j in _zero_terms(zero):
            out[i] += s * ((T[j] - zero["tower_mm"][j]) - float(target_mm[j])) / zero["pixel_mm"]
    return out


def lab_position(zero: Dict[str, Any], tower: Dict[str, float], pixel_yx) -> Dict[str, float]:
    """Lab position (mm, relative to the direct beam, at the detector plane) of a file
    pixel with the tower at `tower`: what cohere's DetX/DetY are for the roi centre."""
    T = (tower["x"], tower["y"])
    pos = [T[0] - zero["tower_mm"][0], T[1] - zero["tower_mm"][1]]
    for i, s, j in _zero_terms(zero):
        pos[j] -= s * (float(pixel_yx[i]) - zero["pixel_yx"][i]) * zero["pixel_mm"]
    return {"x": pos[0], "y": pos[1]}


def pick_predicted(peaks_yx: List[List[int]], pred_yx, max_px: float = 150.0,
                   ratio: float = 2.0) -> Tuple[Optional[List[int]], str]:
    """The candidate nearest a predicted pixel — or None with the reason when none is
    within `max_px`, or the runner-up is less than `ratio`× as far (ambiguous)."""
    if not peaks_yx:
        return None, "no peak candidates"
    d = sorted((math.hypot(p[0] - pred_yx[0], p[1] - pred_yx[1]), list(p)) for p in peaks_yx)
    pred = [round(v, 1) for v in pred_yx]
    if d[0][0] > max_px:
        return None, (f"no peak within {max_px:.0f} px of the predicted pixel {pred} "
                      f"(nearest {d[0][1]} at {d[0][0]:.0f} px)")
    if len(d) > 1 and d[1][0] < ratio * d[0][0] and d[1][0] <= max_px:
        return None, (f"two peaks near the predicted pixel {pred}: {d[0][1]} at "
                      f"{d[0][0]:.0f} px and {d[1][1]} at {d[1][0]:.0f} px")
    return d[0][1], f"nearest to the predicted pixel {pred} ({d[0][0]:.0f} px away)"


def find_aliens(cube: np.ndarray, *, rel: float = 0.02, sigma: float = 1.5,
                partner_frac: float = 0.2, max_rel_size: float = 0.2, pad: int = 2) -> Dict[str, Any]:
    """Aliens in a cropped rocking scan `cube` (frames, rows, cols): clusters of the
    smoothed amplitude above `rel` of its maximum, apart from the main one, no larger
    than `max_rel_size` of it, whose centrosymmetric partner about the main cluster's
    centre holds under `partner_frac` of their amplitude. A crystal's diffraction is
    close to centrosymmetric about the Bragg peak; another crystallite's reflection
    caught in the box is not, and phasing returns it as a detached second object.

    Returns {aliens: [{box_zyx [z0, y0, x0, z1, y1, x1] (end exclusive, padded by
    `pad`), voxels, rel_size, partner}], kept: [...], main_voxels}."""
    from scipy import ndimage
    c = np.asarray(cube, np.float64)
    c = c - c.min(axis=0, keepdims=True)                  # static background, stuck pixels
    amp = np.sqrt(np.clip(c, 0, None))
    s = ndimage.gaussian_filter(amp, sigma)
    if s.max() <= 0:
        return {"aliens": [], "kept": [], "main_voxels": 0}
    lab, n = ndimage.label(s > rel * s.max())
    main = int(lab[np.unravel_index(int(np.argmax(s)), s.shape)])
    m_vox = int((lab == main).sum())
    centre = np.array(ndimage.center_of_mass(amp * (lab == main)))
    out: Dict[str, Any] = {"aliens": [], "kept": [], "main_voxels": m_vox}
    for i, sl in enumerate(ndimage.find_objects(lab), start=1):
        if i == main or sl is None:
            continue
        m = lab == i
        vox = int(m.sum())
        a_sum = float(amp[m].sum())
        # a cluster of the smoothed map can hold no raw counts: use its geometric centre
        com = (np.array(ndimage.center_of_mass(amp * m)) if a_sum > 0
               else np.array(np.nonzero(m), float).mean(axis=1))
        mir = np.rint(2 * centre - com).astype(int)
        half = [max(1, (x.stop - x.start) // 2) for x in sl]
        box = tuple(slice(max(0, mir[k] - half[k]), max(0, min(c.shape[k], mir[k] + half[k] + 1)))
                    for k in range(3))
        partner = float(amp[box].sum()) / a_sum if a_sum > 0 else 0.0
        rec = {"box_zyx": [max(0, sl[0].start - pad), max(0, sl[1].start - pad), max(0, sl[2].start - pad),
                           min(c.shape[0], sl[0].stop + pad), min(c.shape[1], sl[1].stop + pad),
                           min(c.shape[2], sl[2].stop + pad)],
               "voxels": vox, "rel_size": round(vox / m_vox, 4), "partner": round(partner, 3),
               "centre_zyx": [round(float(v), 1) for v in com]}
        (out["aliens"] if vox <= max_rel_size * m_vox and partner < partner_frac else out["kept"]).append(rec)
    return out


def cohere_alien_blocks(aliens: List[Dict[str, Any]]) -> str:
    """cohere's block_aliens value. Its remove_blocks literal_evals a string and indexes
    the cropped array as read_tif returns it — the transpose, [col, row, frame] — so a
    (frame, row, col) box [z0, y0, x0, z1, y1, x1] becomes [x0, y0, z0, x1, y1, z1]."""
    return str([[a["box_zyx"][2], a["box_zyx"][1], a["box_zyx"][0],
                 a["box_zyx"][5], a["box_zyx"][4], a["box_zyx"][3]] for a in aliens])


def roi_from_image(img: np.ndarray, *, near=None, frac: float = 1e-3, margin: float = 1.25,
                   min_size: int = 32, clearance_px: int = 10) -> Dict[str, Any]:
    """A center_point_dist roi around one peak: the box holding every pixel connected to
    it above background + frac·(peak − background), widened by `margin`, square and even,
    shrunk so other peaks stay `clearance_px` outside it, and kept inside the detector."""
    from scipy import ndimage
    sm, peaks = peak_candidates(img)
    if not peaks:
        raise ValueError("no peak above background")
    pk_, why = choose_peak(peaks, near)
    cx, cy = pk_["px"]
    bkg = float(np.median(sm))
    pk = float(sm[cx, cy])
    lab, _ = ndimage.label(sm > bkg + frac * (pk - bkg))
    xs, ys = np.nonzero(lab == lab[cx, cy])
    ext = max(int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1))
    size = max(min_size, int(math.ceil(ext * margin / 2.0)) * 2)
    # Neighbours are judged against the chosen peak, not the brightest in the frame: a
    # weak target beside a strong other reflection has neighbours below 5 % of that one
    # (dec26 scan 519: a blob at ~15 % of the target, 20 px away, phased as a second object).
    mx = float(sm.max())
    _, local = peak_candidates(img, rel=0.05 * (pk - bkg) / (mx - bkg) if mx > bkg else 0.05, n=50)
    neigh = [q for q in local if max(abs(q["px"][0] - cx), abs(q["px"][1] - cy)) > 10]
    capped = False
    for q in neigh:
        cheb = max(abs(q["px"][0] - cx), abs(q["px"][1] - cy))
        cap = 2 * (cheb - clearance_px)
        if min_size <= cap < size:
            size, capped = (cap // 2) * 2, True
    size = min(size, (min(img.shape) // 2) * 2)
    h = size // 2
    ccx = min(max(cx, h), img.shape[0] - h)
    ccy = min(max(cy, h), img.shape[1] - h)
    inside = [dict(q, rel_to_peak=round((q["counts"] - bkg) / (pk - bkg), 3)) for q in neigh
              if abs(q["px"][0] - ccx) < h and abs(q["px"][1] - ccy) < h]
    return {"roi": [ccx, ccy, size, size], "roi_format": "center_point_dist",
            "neighbours_inside": inside,
            "peak_px": [cx, cy], "chosen": why, "peaks": peaks, "peak_counts": pk,
            "background_counts": bkg, "feature_extent_px": ext, "threshold_frac": frac,
            "margin": margin, "capped_by_neighbour": capped,
            "shifted_to_fit": (ccx, ccy) != (cx, cy)}


def config_from_scan(beamline: str, data_dir, scans, peak_near_yx=None,
                     detector_zero=None, target_mm=None) -> Dict[str, Any]:
    """config_instr / config_prep values read from a single-peak scan file, each with
    the file path it came from. Never invents one: a value the file lacks is absent.
    peak_near_yx: (row, col) in the file's frame, as estimate_bcdi_fringes reports it,
    for a scan holding more than one peak. Else, with a detector_zero (normalised by
    detector_zero_check) and the tower in the file, the peak nearest the predicted
    pixel (see predicted_pixel; target_mm optional) — refused when ambiguous. Else the
    brightest.

    Returns {status, file, instrument, prep, sources, darks, roi_detail,
    cohere_reads_file, tower_mm, prediction}. tower_mm is the raw D4 tower position,
    never written as DetX/DetY: the caller converts it."""
    import h5py
    if beamline not in _SCAN_READERS:
        return {"status": "unsupported", "reason": f"no scan reader for {beamline}"}
    m = re.match(r"\s*(\d+)\s*$", str(scans))
    if not m:
        return {"status": "unsupported", "reason": f"scans={scans!r} is not one scan"}
    f = find_scan_file(data_dir, int(m.group(1)))
    if f is None:
        return {"status": "not_found", "reason": f"no *_{int(m.group(1)):d}.*.h5 scan file in {data_dir}"}
    instr: Dict[str, Any] = {}
    src: Dict[str, str] = {}
    parts = f.name.split(".")
    if len(parts) >= 3 and parts[-2].lower() in _DET_TOKEN:
        instr["detector"] = _DET_TOKEN[parts[-2].lower()]
        src["detector"] = f"file name token .{parts[-2]}."
    with h5py.File(f, "r") as h:
        ep = _first(h, _H5_ENERGY)
        if ep:
            instr["energy"] = float(np.ravel(h[ep][()])[0])
            src["energy"] = ep
        for mot, paths in _H5_SCANMOT.items():
            sp = _first(h, paths)
            if sp:
                arr = np.ravel(np.asarray(h[sp][()], float))
                if arr.size >= 2:
                    instr["scanmot"] = mot
                    instr[mot] = float(arr[0])
                    instr["scanmot_del"] = float(arr[1] - arr[0])   # cohere's own definition
                    src["scanmot"] = src[mot] = src["scanmot_del"] = sp
                    med = float(np.median(np.diff(arr)))
                    if med and abs(instr["scanmot_del"] - med) > 0.01 * abs(med):
                        src["scanmot_del"] += f" (first step; median step {med:.6g})"
        for ax, paths in _H5_DET.items():
            dp = _first(h, paths)
            if dp:
                instr[ax] = float(np.ravel(h[dp][()])[0])
                src[ax] = dp
        tower: Dict[str, float] = {}
        for ax, paths in _H5_TOWER.items():
            tp = _first(h, paths)
            if tp:
                tower[ax] = float(np.ravel(h[tp][()])[0])
                src[f"tower_{ax}"] = tp
        root_ok = all(p in h for p in ("SMS/E/HR/samRy", "HEM/Energy"))
        fp = _first(h, _H5_FRAMES)
        img = _rocking_signal(h[fp]) if fp else None
        nfr = int(h[fp].shape[0]) if fp else 0
    darks = nearest_darks(f)
    prep: Dict[str, Any] = {}
    roi_detail: Dict[str, Any] = {}
    if darks:
        instr["darkfield_filename"] = darks[0]
        src["darkfield_filename"] = "nearest dark scan beside the data"
    prediction: Dict[str, Any] = {}
    if img is not None:
        try:
            near_yx = list(peak_near_yx) if peak_near_yx is not None else None
            if detector_zero is not None:
                detector_zero, zerr = detector_zero_check(detector_zero, instr.get("detector", ""))
                if zerr:
                    return {"status": "error", "file": str(f), "reason": zerr}
            if near_yx is None and detector_zero and {"x", "y"} <= set(tower):
                pred = predicted_pixel(detector_zero, tower, target_mm)
                _, cands = peak_candidates(img)
                pick, why = pick_predicted([q["px"] for q in cands], pred)
                prediction = {"predicted_yx": [round(v, 1) for v in pred], "picked_yx": pick,
                              "why": why, "candidates_yx": [q["px"] for q in cands],
                              "from": ("target_mm " + str(list(target_mm))) if target_mm is not None
                                      else "tower aimed by the calculator (direct-beam pixel)"}
                if pick is None:
                    return {"status": "ambiguous_peak", "file": str(f), "reason": why,
                            "prediction": prediction, "tower_mm": tower, "instrument": instr,
                            "sources": src}
                near_yx = pick
            # cohere reads frames as exchange/data[:].T, so its roi indexes the transpose
            near = (near_yx[1], near_yx[0]) if near_yx is not None else None
            roi_detail = roi_from_image(img.T, near=near)
            if prediction:
                roi_detail["chosen"] = prediction["why"]
            roi_detail["peaks_yx"] = [[q["px"][1], q["px"][0]] for q in roi_detail["peaks"]]
            roi_detail["neighbours_inside_yx"] = [[q["px"][1], q["px"][0], q["rel_to_peak"]]
                                                  for q in roi_detail.get("neighbours_inside", [])]
            prep = {"roi": roi_detail["roi"], "roi_format": roi_detail["roi_format"]}
            # aliens inside the box, on the same crop cohere makes (start = centre − d//2)
            ccol, crow, dcol, drow = roi_detail["roi"]
            c0, r0 = max(0, ccol - dcol // 2), max(0, crow - drow // 2)
            with h5py.File(f, "r") as h:
                cube = np.asarray(h[fp][:, r0:r0 + drow, c0:c0 + dcol], np.float64)
            roi_detail["aliens"] = find_aliens(cube)
            src["roi"] = (f"{fp}: rocking signal (sum − n·min) of {nfr} frames; peak "
                          f"{roi_detail['chosen']}, file row/col "
                          f"{roi_detail['peak_px'][1]}/{roi_detail['peak_px'][0]}")
        except Exception as e:  # noqa: BLE001
            roi_detail = {"error": f"{type(e).__name__}: {e}"}
    return {"status": "success", "file": str(f), "instrument": instr, "prep": prep,
            "sources": src, "darks": darks, "roi_detail": roi_detail,
            "cohere_reads_file": root_ok, "tower_mm": tower, "frames": nfr,
            "prediction": prediction, "detector_zero": detector_zero}
