"""Refinement-visualization report for an in-situ synthesis series fit.

`synth_fit_series` leaves a manifest plus the full observed/calculated/per-phase arrays
(`fit_arrays_<sample>.npz`). This module turns them into APEXA's shared report format
(`apexa_report.ReportSpec`) — one offline HTML page, and the same spec live in the UI.

The point is the collaborator's objection to GSAS-II: a fit you cannot see into is a
fit you cannot trust in an automated loop. So the report leads with *what the fit did*
— per-scan residuals, parameters pinned to a bound, phases that dropped to zero,
lattices frozen by constraints — and only then with the fractions. A converged global
fit with one bad scan or a railed lattice renders LOOK, not PASS.

Findings are derived from the recorded arrays, never hardcoded.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np

MANIFEST = "apexa_synthesis_manifest.json"
# Poor-fit floor on the MEDIAN scan's Rp, set from measured fits rather than taste. The
# engine has no background term, so even good fits of EDXRD leave a lot unexplained:
# on Sample16 the collaborator's own reference fits sit at median Rp 0.42-0.47, while a
# wrong d-window converged to 0.82 in EVERY scan (so no scan was a relative outlier and
# the 2x-median test alone stayed silent). 0.60 separates the two with margin.
RP_POOR = 0.60
# Refined lattice parameters should move like thermal expansion. Phosphates/oxides sit
# at ~0.5-2e-5 /K (Sample16's two constraint-frozen phases: 0.11-0.46% over 235 K,
# i.e. ~1-2e-5 /K). An implied linear coefficient above 5e-5 /K is not thermal
# expansion: the lattice is either poorly determined by the data or the phase's
# composition is changing. On Sample16, NFPP `a` spans 2.3-3.4% (~1e-4 /K) in BOTH
# the reference and the APEXA fit.
CTE_MAX = 5e-5


def lattice_expansion(table_csv: str, phases, frozen, scans) -> list:
    """Per refined lattice parameter: span over the window and implied linear CTE."""
    import csv
    p = Path(table_csv)
    if not p.is_file():
        return []
    rows = [r for r in csv.DictReader(open(p)) if r.get("weight1") not in (None, "")]
    if len(rows) < 2:
        return []
    T = np.asarray([float(r["TC"]) for r in rows])
    dT = float(T.max() - T.min()) or 1.0
    out = []
    for i, ph in enumerate(phases):
        if ph in frozen:
            continue
        for k in "abc":
            col = f"{k}{i+1}"
            vals = [r.get(col) for r in rows]
            if any(v in (None, "") for v in vals):
                continue
            v = np.asarray(vals, float)
            span = float((v.max() - v.min()) / v.mean())
            out.append({"param": col, "phase": ph, "span_percent": 100 * span,
                        "cte_per_K": span / dT, "exceeds": span / dT > CTE_MAX})
    return out
_PHASE_COLORS = ["#0e7c86", "#c07a3e", "#5b4a9e", "#3d8c40", "#b03a48", "#6b6862"]


def _load(fit_dir: str) -> Dict[str, Any]:
    d = Path(fit_dir).expanduser()
    m = d / MANIFEST if d.is_dir() else d
    if not m.is_file():
        raise FileNotFoundError(f"no {MANIFEST} in {d} — run synth_fit_series first")
    man = json.loads(m.read_text())
    man["_dir"] = str(m.parent)
    # synth_fit_series records outputs relative to the directory it ran in; resolve them
    # against the manifest so the report works from any cwd (it drew no plates otherwise)
    outs = man.get("outputs") or {}
    for k, v in list(outs.items()):
        if not isinstance(v, str) or not v or Path(v).is_absolute():
            continue
        for c in (Path(v), m.parent / Path(v).name, m.parent.parent / v):
            if c.is_file():
                outs[k] = str(c.resolve())
                break
    return man


def _latest(globs) -> Optional[str]:
    """Newest file among glob iterators, or None. synth_recommend_step and
    synth_fit_kinetics save their results beside the series; the report finds them."""
    files = [p for g in globs for p in g if p.is_file()]
    return str(max(files, key=lambda p: p.stat().st_mtime)) if files else None


def _rec_candidates(man: Dict[str, Any]):
    sample = man.get("sample", "*")
    d = Path(man["_dir"])
    dirs = {d, d.parent}
    if man.get("h5"):
        dirs.add(Path(man["h5"]).parent / "apexa_synthesis")
    return [x.glob(f"recommend_{sample}.json") for x in dirs]


def _read_json(p: Optional[str]) -> Optional[Dict[str, Any]]:
    if not p:
        return None
    path = Path(p).expanduser()
    if not path.is_file():
        return None
    try:
        out = json.loads(path.read_text())
        return out if isinstance(out, dict) and out.get("status") == "success" else None
    except Exception:  # noqa: BLE001
        return None


def _kin_phase(man: Dict[str, Any], kin: Optional[dict]) -> str:
    """Phase name behind a kinetics fit: `weightN` is the N-th phase of the fit recipe."""
    col = str((kin or {}).get("phase_col", ""))
    phases = (man.get("recipe") or {}).get("phases") or []
    if col.startswith("weight") and col[6:].isdigit() and 0 < int(col[6:]) <= len(phases):
        return phases[int(col[6:]) - 1]
    return col or "?"


def _kin_label(kin: Optional[dict]) -> str:
    """The collaborator's recovered Igor form vs APEXA's time-integral variant."""
    return ("Avrami fit (Shkrob's Igor form)" if (kin or {}).get("model") == "shkrob"
            else "Avrami fit (time-integral, approx.)")


def _furnace_range(man: Dict[str, Any]):
    """Furnace-reading (TC_in) range over the fit window, if the table carries it."""
    import csv
    p = Path((man.get("outputs") or {}).get("table_csv", ""))
    if not p.is_file():
        return None
    v = [float(r["TC_in"]) for r in csv.DictReader(open(p))
         if r.get("weight1") not in (None, "") and r.get("TC_in") not in (None, "")]
    return (min(v), max(v)) if v else None


def _temperature_source(man: Dict[str, Any]) -> str:
    """Where TC came from, as recorded by synth_ingest_xy in the processed h5 ("" if unknown)."""
    h5 = Path(str(man.get("h5", "")))
    for c in ([h5] if h5.is_absolute() else [Path(man.get("_dir", ".")).parent / h5,
                                              Path(man.get("_dir", ".")) / h5, h5]):
        if c.is_file():
            try:
                import h5py
                with h5py.File(c, "r") as g:
                    v = g.attrs.get("temperature_source", "")
                return v.decode() if isinstance(v, bytes) else str(v)
            except Exception:  # noqa: BLE001 — the header falls back to the generic wording
                return ""
    return ""


def _temperature_label(src: str) -> str:
    if src.startswith("log:"):
        f = Path(src[4:].rsplit(":", 1)[0]).name
        kind = "an ESTIMATED furnace ramp" if "estimat" in src.lower() else "a furnace log"
        return f"sample T, calibrated from {kind} ({f})"
    return "sample T, calibrated from the furnace reading"


def _unused_constraints(man: Dict[str, Any]) -> list:
    """Constraints JSONs beside the fit's CIFs that the fit did not use.

    New manifests record them (`transparency.unused_constraints`); for older ones, scan
    the folders the CIFs came from for a JSON naming "Phase-N" with lattice coefficients."""
    tr = man.get("transparency") or {}
    if "unused_constraints" in tr:
        return tr.get("unused_constraints") or []
    recipe = man.get("recipe") or {}
    if recipe.get("constraints"):
        return []
    phases = recipe.get("phases") or []
    dirs = {Path(p).parent for p in (recipe.get("cif_files") or {}).values() if p}
    out = []
    for d in sorted(dirs):
        for f in sorted(d.glob("*.json")) if d.is_dir() else []:
            try:
                js = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(js, dict):
                continue
            cov = [v for k, v in js.items() if str(k).startswith("Phase-") and v in phases
                   and f"a{str(k)[6:]}_0" in js]
            if cov:
                out.append({"file": str(f), "phases": cov})
    return out


def _interior_dropouts(scans, zero_scans):
    """Zero-scale scans strictly inside the window: a phase vanishing then returning,
    or vanishing mid-series, is a modelling signal; absent at an end is often physics."""
    if not zero_scans:
        return []
    lo, hi = min(scans), max(scans)
    return [s for s in zero_scans if lo < s < hi]


# ── holds, display smoothing, reflection tracking ────────────────────────────
HOLD_BAND_C = 5.0      # a scan within ±5 °C of the most common temperature is "on the hold"
HOLD_SHARE = 0.4       # ≥40 % of the window on one temperature → plot against time


def _smooth(y, sigma_pts: float = 2.0):
    """Display-only smoothing (the fit is never run on this)."""
    from scipy.ndimage import gaussian_filter1d
    return gaussian_filter1d(np.asarray(y, float), sigma_pts)


def _is_hold(T) -> bool:
    """True when much of the window sits at one temperature, so a T axis would stack the
    scans on top of each other (sam10's 660 °C hold collapsed onto one line)."""
    T = np.asarray([v for v in T if v is not None and np.isfinite(v)], float)
    if T.size < 5:
        return False
    vals, cnt = np.unique(np.round(T / HOLD_BAND_C) * HOLD_BAND_C, return_counts=True)
    mode = vals[int(np.argmax(cnt))]
    return float(np.mean(np.abs(T - mode) <= HOLD_BAND_C)) >= HOLD_SHARE


def _window_minutes(man: Dict[str, Any]):
    """Elapsed minutes of the fitted scans (table column `t`, seconds), from the first."""
    import csv
    p = Path((man.get("outputs") or {}).get("table_csv", ""))
    if not p.is_file():
        return None
    rows = list(csv.DictReader(open(p)))
    scans = man.get("scans") or []
    if not rows or not scans or "t" not in rows[0]:
        return None
    try:
        t = np.asarray([float(rows[i]["t"]) for i in scans], float) / 60.0
    except (IndexError, ValueError, KeyError):
        return None
    return t - t[0]


def _find_track(dirs) -> Optional[Dict[str, Any]]:
    """Newest synth_track_reflection result (track_*.json) in the given folders."""
    globs = []
    for d in dirs:
        d = Path(d).expanduser()
        if d.is_file() and d.suffix == ".json" and d.name.startswith("track_"):
            globs.append([d])
        elif d.is_dir():
            globs += [d.glob("track_*.json"), d.glob("track/track_*.json")]
    tr = _read_json(_latest(globs))
    if tr and tr.get("tool") == "synth_track_reflection" and tr.get("csv"):
        csvp = Path(tr["csv"])
        if not csvp.is_file():
            alt = Path(_latest(globs)).with_suffix(".csv")
            if not alt.is_file():
                return None
            tr["csv"] = str(alt)
        return tr
    return None


def _track_kinetics(track: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """synth_fit_kinetics run on the tracking CSV saves kinetics_I_<line>.json beside it."""
    if not track:
        return None
    d = Path(track["csv"]).parent
    return _read_json(_latest([d.glob("kinetics_I_*.json")]))


def _read_track_csv(track: Dict[str, Any]):
    import csv
    rows = list(csv.DictReader(open(track["csv"])))
    cols = [c for c in (rows[0].keys() if rows else []) if c.startswith("I_")]
    f = lambda c: np.asarray([float(r[c]) if r[c] not in ("", "nan") else np.nan for r in rows])
    return f("scan"), f("TC"), f("t_min"), {c[2:]: f(c) for c in cols}


def _reflection_plate(track: Dict[str, Any], kin: Optional[Dict[str, Any]]):
    from apexa_report import Plate, _mpl, _png, MUTED
    scan, T, tm, series = _read_track_csv(track)
    if not series:
        return None
    use_time = track.get("x_axis") == "time" or _is_hold(T)
    x = tm - tm[0] if use_time else T
    xl = "time on the window (min)" if use_time else "temperature TC (°C)"
    plt = _mpl()
    fig, ax = plt.subplots(figsize=(8.5, 4.2))
    lines = {l["name"]: l for l in track.get("lines") or []}
    s0 = int(scan[0]) if scan.size else 0
    for j, (nm, y) in enumerate(series.items()):
        c = _PHASE_COLORS[j % 6]
        l = lines.get(nm, {})
        ax.plot(x, y, "o-", ms=2.6, lw=1.0, color=c, label=f"{nm} ({l.get('d_A', '?')} Å)")
        if l.get("noise_sigma"):
            k = float(str(track.get("threshold", "> 5")).split("σ")[0].lstrip("> ") or 5)
            ax.axhline(k * l["noise_sigma"], ls="--", lw=0.6, color=c, alpha=0.6)
        for key, ls in (("onset", ":"), ("plateau", "-.")):
            ev = l.get(key)
            if ev and 0 <= ev["scan"] - s0 < len(x):
                ax.axvline(x[ev["scan"] - s0], ls=ls, lw=0.9, color=c, alpha=0.8)
    kin_txt = ""
    if kin and kin.get("alpha_fit"):
        nm = str(kin.get("phase_col", ""))[2:]
        ref = (kin.get("normalisation") or {}).get("reference")
        if nm in series and ref:
            a_fit = np.asarray(kin["alpha_fit"], float)
            yfit = ref * (1 - a_fit) if kin.get("direction") == "growth" else ref * a_fit
            if kin.get("t_s") is not None and use_time:
                xk = (tm[np.isfinite(series[nm])][0] - tm[0]) + np.asarray(kin["t_s"], float)
            else:
                xk = np.asarray(kin["T_C"], float)
            if len(xk) == len(yfit):
                k = math_exp(kin.get("lnk_ref"))
                kin_txt = (f"JMAK: n = {kin.get('n', float('nan')):.2g}"
                           + (f", k = {k:.3g} /min" if k is not None and use_time else ""))
                ax.plot(xk, yfit, color="#222222", lw=1.6, alpha=0.85, label=kin_txt)
    ax.axhline(0, lw=0.6, color=MUTED)
    ax.set_xlabel(xl); ax.set_ylabel("integrated intensity (counts)")
    ax.legend(fontsize=7.5, frameon=False, ncol=2)
    sub = ("Model-free: each line minus its own local background (independent of the global "
           "baseline the fractions depend on). Dashed = detection threshold; dotted = onset "
           "(sustained detection); dash-dot = plateau (90 % of the 3-scan-median maximum).")
    if kin_txt:
        sub += " Black = JMAK fit (synth_fit_kinetics on this trace), converted back to counts."
    return Plate("synth_reflections", "Reflection intensities" + (" vs time" if use_time else " vs T"),
                 _png(fig), sub)


def math_exp(v):
    import math
    try:
        return math.exp(float(v))
    except (TypeError, ValueError, OverflowError):
        return None


def _h5_series(h5_path: str):
    """(d, Y[scans×d], TC, t_min) of every scan in a processed_<sample>.h5, read with
    h5py only (the APEXA env has no pytables): the scan table is pandas' fixed layout,
    numeric columns in blockN_items / blockN_values."""
    import h5py
    p = Path(str(h5_path)).expanduser()
    if not p.is_file():
        return None
    with h5py.File(p, "r") as g:
        d = g["d"][()]
        n = sum(1 for k in g if k.startswith("scan") and k[4:].isdigit())
        Y = np.vstack([g[f"scan{i}"]["y"][()] for i in range(n)]) if n else None
        cols: Dict[str, Any] = {}
        tb = g.get("table")
        if tb is not None:
            for k in tb:
                if k.endswith("_items"):
                    vals = tb[k.replace("_items", "_values")]
                    if vals.ndim == 2 and vals.dtype.kind in "fi":
                        for j, nm in enumerate(tb[k][()]):
                            nm = nm.decode() if isinstance(nm, bytes) else str(nm)
                            cols[nm] = np.asarray(vals[:, j], float)
    if Y is None or "TC" not in cols or len(cols["TC"]) != len(Y):
        return None
    t = cols.get("t")
    return d, Y, cols["TC"], (t / 60.0 if t is not None else np.arange(len(Y), dtype=float))


def _heatmap_plate(h5_path: str, fractions: Optional[Dict[str, Any]] = None,
                   lines: Optional[list] = None):
    """The slide-style figure: intensity map (log colour) vs d and T — or elapsed time
    for a hold — beside the crystalline fractions on the same vertical axis.
    `fractions` = {"scans": [...], "weights": {phase: [...]}} from synth_fit_series."""
    from apexa_report import Plate, _mpl, _png
    from matplotlib.colors import LogNorm
    ser = _h5_series(h5_path)
    if ser is None:
        return None
    d, Y, TC, tmin = ser
    ok = np.isfinite(TC)
    if ok.sum() < 2:
        return None
    hold = _is_hold(TC[ok])
    yv, ylab = ((tmin, "elapsed time (min)") if hold else (TC, "temperature TC (°C)"))
    idx = np.flatnonzero(ok)
    if not hold:
        idx = idx[np.argsort(TC[idx], kind="stable")]
    Z = np.clip(Y[idx], 1, None)
    plt = _mpl()
    two = bool(fractions and fractions.get("weights"))
    fig, axes = plt.subplots(1, 2 if two else 1, figsize=(11, 5.4) if two else (8, 5.4),
                             gridspec_kw={"width_ratios": [1.45, 1]} if two else None,
                             squeeze=False)
    a1 = axes[0][0]
    m = a1.pcolormesh(d, yv[idx], Z, norm=LogNorm(vmin=1, vmax=max(10.0, float(np.percentile(Z, 99.9)))),
                      cmap="viridis", shading="nearest")
    for l in lines or []:
        a1.axvline(l["d_A"], color="white", lw=0.6, ls=":", alpha=0.8)
    a1.set_xlabel("d (Å)"); a1.set_ylabel(ylab)
    fig.colorbar(m, ax=a1, label="intensity (counts, baseline-subtracted)")
    if two:
        a2 = axes[0][1]
        sc = [int(v) for v in fractions["scans"]]
        W = {k: np.asarray([np.nan if v is None else v for v in vals], float)
             for k, vals in fractions["weights"].items()}
        tot = np.nansum(np.vstack(list(W.values())), axis=0)
        for j, (nm, w) in enumerate(W.items()):
            a2.plot(100 * w / np.where(tot > 0, tot, np.nan), yv[sc], "-o", ms=3.5, lw=1.8,
                    color=_PHASE_COLORS[j % 6], label=nm, mec="white", mew=0.5)
        a2.set_xlim(0, 100); a2.set_xlabel("volume fraction (%, crystalline only)")
        a2.yaxis.tick_right(); a2.yaxis.set_label_position("right"); a2.set_ylabel(ylab)
        a2.set_ylim(a1.get_ylim())
        a2.legend(loc="upper center", bbox_to_anchor=(0.5, 1.10), ncol=3, frameon=False, fontsize=8)
    sub = ("Every scan of the series, log colour. " + ("Most scans sit at one temperature, so "
           "the vertical axis is elapsed time. " if hold else "Scans sorted by temperature. ")
           + ("Right: fitted crystalline volume fractions on the same axis (fit window only). "
              if two else "") + ("Dotted white lines: the tracked reflections." if lines else ""))
    return Plate("synth_heatmap", "Intensity map" + (" and phase fractions" if two else ""),
                 _png(fig), sub)


def track_findings(track: Dict[str, Any], kin: Optional[Dict[str, Any]]):
    """(verdict, note, findings, actions) for a reflection-tracking run."""
    from apexa_report import Finding, Action
    F, A, look = [], [], []
    lines = track.get("lines") or []
    for l in lines:
        on, pl = l.get("onset"), l.get("plateau")
        if on:
            body = (f"Sustained detection ({track.get('threshold', '')}) from scan {on['scan']} "
                    f"(TC {on['TC']:.0f} °C, t {on['t_min']:.1f} min)")
            if pl:
                body += f"; plateau from scan {pl['scan']} (TC {pl['TC']:.0f} °C, t {pl['t_min']:.1f} min)"
            body += f"; noise σ = {l['noise_sigma']:g} counts ({l.get('noise_source', '')})."
            if l.get("declines_after_max"):
                look.append(f"{l['name']} declines after its maximum")
                body += " The line falls >20 % below its maximum by the end of the window."
            F.append(Finding(f"{l['name']} ({l['d_A']} Å)", body,
                             "warn" if l.get("declines_after_max") else "solid", "reflection"))
        else:
            F.append(Finding(f"{l['name']} ({l['d_A']} Å): not detected",
                             f"Never above the threshold for the required run of scans "
                             f"(σ = {l['noise_sigma']:g} counts). Absent, or below detection "
                             "on this counting time.", "warn", "reflection"))
    if lines and not lines[0].get("onset"):
        look.append(f"primary line {lines[0]['name']} not detected")
    r = track.get("ratio")
    if r and r.get("first3_median"):
        drift = r["last3_median"] / r["first3_median"] - 1
        sev = "warn" if abs(drift) > 0.10 else "solid"
        if sev == "warn":
            look.append(f"line ratio {r['lines']} drifts {100*drift:+.0f}%")
        F.append(Finding(f"Line ratio {r['lines']}",
                         f"{r['first3_median']:.3f} → {r['last3_median']:.3f} "
                         f"({100*drift:+.0f}% over {r['n_scans']} scans). " + r.get("note", ""),
                         sev, "ratio"))
        if sev == "warn":
            A.append(Action("Find what overlaps the drifting line",
                            "Run synth_identify_phases on the late scans with the early ones as "
                            "reference, or track a line of the suspected phase.",
                            "two lines of one phase should keep a constant ratio"))
    if kin and kin.get("status") == "success":
        k = math_exp(kin.get("lnk_ref"))
        body = (f"α(t) = exp(−(k·t)ⁿ) on {kin.get('phase_col', '')}: n = {kin.get('n', float('nan')):.3g}"
                f" ± {kin.get('n_err') or float('nan'):.2g}"
                + (f", k = {k:.3g} per time unit of the table" if k else "")
                + f"; rms residual in α {kin.get('rms_residual', float('nan')):.3f}. "
                "At constant temperature Ea is not determined; ignore it.")
        a0 = (kin.get("alpha") or [None])[0]
        if a0 is not None and kin.get("direction") == "growth" and a0 < 0.9:
            body += (f" The first point already has α = {a0:.2f} (< 1): the line was present "
                     "at the start of the window, so n is biased low.")
        F.append(Finding("Isothermal kinetics (JMAK)", body,
                         "warn" if kin.get("params_at_bounds") else "solid", "kinetics"))
    src = str(track.get("temperature_source", ""))
    F.append(Finding("Temperature", (f"TC from {Path(src[4:].rsplit(':', 1)[0]).name}"
                                     if src.startswith("log:") else "TC as stored in the h5")
                     + ("; ESTIMATED, not measured." if "estimat" in src.lower() else "."),
                     "warn" if "estimat" in src.lower() else "solid", "temperature"))
    verdict = "look" if look else "pass"
    note = ("Tracked, but: " + "; ".join(look) + ".") if look else (
        f"{len(lines)} line(s) tracked over scans {track.get('scans', ['?', '?'])[0]}–"
        f"{track.get('scans', ['?', '?'])[-1]}.")
    return verdict, note, F, A


def findings(man: Dict[str, Any]):
    """(verdict, note, findings, actions) — pure; derived from the manifest."""
    from apexa_report import Finding, Action
    tr = man.get("transparency") or {}
    rp = np.asarray([v for v in (tr.get("per_scan_Rp") or []) if v is not None], float)
    scans = man.get("scans") or []
    recipe = man.get("recipe") or {}
    phases = recipe.get("phases") or []
    F, A, look = [], [], []

    src = _temperature_source(man)
    if "estimat" in src.lower():
        look.append("temperature axis is estimated, not measured")
        F.append(Finding("Temperature axis is an estimate",
                         f"No furnace temperature was recorded for this run; TC comes from "
                         f"{Path(src[4:].rsplit(':', 1)[0]).name}, a modelled ramp. Every "
                         "temperature here (onsets, fraction vs T) shifts with that model; the "
                         "fitted fractions per scan do not depend on it.", "warn", "temperature"))
        A.append(Action("Replace the estimated temperatures",
                        "Re-run synth_ingest_xy with temperature_log pointing at the archived "
                        "furnace reading, then re-fit and re-report.",
                        "the fits themselves are unchanged; only the T axis moves"))

    if rp.size:
        med = float(np.median(rp))
        worst_i = int(np.argmax(rp))
        outl = [int(scans[i]) for i in np.flatnonzero(rp > 2 * med)] if med > 0 else []
        body = (f"Per-scan Rp = √(Σ(y−y_calc)²/Σy²): median {100*med:.1f}%, worst "
                f"{100*rp.max():.1f}% (scan {scans[worst_i]}, T = "
                f"{man['TC'][worst_i]:.0f} °C). Global reduced χ² = "
                f"{man.get('reduced_chi2', float('nan')):.4g} (unweighted counts, so compare "
                "between fits of this series, not in absolute terms).")
        if outl:
            look.append("residual outliers")
            body += (f" Scans {outl} exceed 2× the median Rp — the global T-quadratic model "
                     "does not describe them; look at their residual rows in the heat map.")
        poor = med > RP_POOR
        if poor:
            look.append(f"poor fit in every scan (median Rp {100*med:.0f}%)")
            body += (" The median scan is above the poor-fit floor, so this is a wrong basin "
                     "or a wrong model, not a few bad frames — check the d-window, the phase "
                     "list and whether peak widths collapsed.")
            A.append(Action("Re-check the d-window and phase list",
                            "Compare d_min/d_max with the window the reference analysis used; "
                            "re-run synth_fit_series and confirm the median Rp drops.",
                            "a uniformly poor fit is usually the window or a missing phase"))
        F.append(Finding("Fit quality across the series", body,
                         "warn" if (outl or poor) else "solid", "residual"))

    ab = tr.get("params_at_bounds") or []
    if ab:
        look.append("parameters on a bound")
        names = ", ".join(f"{b['name']} ({b['phase']}) = {b['value']:.4g} ∈ "
                          f"[{b['lo']:.4g}, {b['hi']:.4g}]" for b in ab)
        F.append(Finding("Parameters pinned to their search bound", names + ". A railed "
                         "parameter and a converged one give the same residual, so the "
                         "fraction from this fit is conditional on the bound.", "warn", "bounds"))
        if any(b["name"].startswith("sigma") for b in ab):
            A.append(Action("Widen the peak-width start", "Re-run synth_fit_series with a "
                            "different `sigma` (the bound is σ/10…10σ) or with "
                            "d_dependent_width=True.", "sigma hit its limit"))
        if any(not b["name"].startswith("sigma") for b in ab):
            A.append(Action("Re-seed the cell", "Adjust abc_scale_permil for the railed phase "
                            "(thermal expansion head start) or raise lattice_window.",
                            "p0 sits on the ±lattice_window wall around the seeded cell"))

    zero = tr.get("phase_zero_scale_scans") or {}
    for ph, zs in zero.items():
        inner = _interior_dropouts(scans, zs)
        if inner:
            look.append(f"{ph} vanishes mid-series")
            F.append(Finding(f"{ph} drops to zero inside the window",
                             f"NNLS gave {ph} zero scale at scans {inner}. Either it is truly "
                             "absent there, or another phase is absorbing its peaks.",
                             "warn", "phases"))
            A.append(Action(f"Test the phase list without/with {ph}",
                            "Re-fit with the phase removed and compare per-scan Rp.",
                            "a phase that blinks on and off is usually a correlation"))
        elif zs:
            F.append(Finding(f"{ph} absent at the window edge",
                             f"Zero scale at scans {zs} (an end of the window) — consistent with "
                             "the phase forming or being consumed there.", "solid", "phases"))

    frozen = tr.get("constraint_frozen_phases") or []
    exp = lattice_expansion((man.get("outputs") or {}).get("table_csv", ""), phases,
                            frozen, scans)
    bad = [e for e in exp if e["exceeds"]]
    unused = _unused_constraints(man)
    # the constraints file that covers a drifting phase is the FIRST lever, before
    # checking alignment or chemistry: on sam01 a fit without it drifted NaFePO4 4–11 %
    fix = [u for u in unused if any(e["phase"] in u["phases"] for e in bad)]
    if fix:
        u = fix[0]
        A.insert(0, Action(f"Re-fit with the lattice constraints in {Path(u['file']).name}",
                        f"This fit refined {', '.join(sorted({e['phase'] for e in bad}))} "
                        f"freely although {u['file']} (beside the CIFs) constrains "
                        f"{', '.join(u['phases'])}. Re-run synth_fit_series with "
                        f"constraints='{u['file']}' and compare χ² and fractions.",
                        "lattice drift with an unused constraints file: try this first"))
    elif unused:
        F.append(Finding("Lattice constraints available but not used",
                         "; ".join(f"{Path(u['file']).name} constrains {', '.join(u['phases'])}"
                                   for u in unused)
                         + ". Those lattices were refined freely. Pass constraints= unless "
                           "refining them is deliberate.", "warn", "constraints"))
    if bad:
        look.append("lattice moves faster than thermal expansion")
        F.append(Finding(
            "Refined lattice changes too much to be thermal expansion",
            "; ".join(f"{e['param']} ({e['phase']}) spans {e['span_percent']:.2f}% "
                      f"(≈{e['cte_per_K']:.1e} /K)" for e in bad)
            + f". Typical phosphate/oxide expansion is 0.5–2×10⁻⁵ /K; above "
              f"{CTE_MAX:.0e} /K the cell is either poorly determined by these "
              "reflections (the p1/p2 terms absorb misfit) or the phase's composition is "
              "changing. The fractions inherit this ambiguity.", "warn", "lattice"))
        A.append(Action("Pin or constrain the suspect lattice",
                        "Re-fit with a constraints JSON for that phase (e.g. from a cooling "
                        "run), or a smaller lattice_window, and compare χ² and fractions. If "
                        "χ² barely changes, the data do not determine that cell.",
                        "distinguishes a degenerate cell from real chemistry"))
    if frozen:
        c = (recipe.get("constraints") or {}).get("file", "")
        F.append(Finding("Lattices fixed by constraints",
                         f"{', '.join(frozen)}: cell parameters vs T are not refined here — "
                         "they follow the thermal expansion fitted on a separate cooling run "
                         f"({Path(c).name or 'constraints file'}), re-centred on this "
                         f"window's mean T of {man.get('T_mean_C', float('nan')):.1f} °C.",
                         "solid", "constraints"))

    seed = tr.get("pc1_seed_fit") or {}
    if seed:
        # the seed fit's χ² is on a unit-norm SVD loading, so it has no meaning to a
        # reader next to the series χ²; only the starting cells matter
        abc = recipe.get("abc_scale_permil")
        abc_s = (", ".join(f"{p} {v:+g}‰" for p, v in zip(phases, abc)) if abc else "none")
        F.append(Finding("Starting cells", "Cells were seeded by fitting the first SVD "
                         "component of the series (the average pattern), after inflating "
                         f"the CIF cells by {abc_s} as a thermal-expansion head start.",
                         "solid", "seed"))

    F.append(Finding("Model and scope", f"{man.get('model', '')}. Fractions are of the "
                     "modelled crystalline phases only — amorphous content and unlisted "
                     "phases are invisible to this fit. Engine: "
                     f"{man.get('engine', '')}.", "warn", "scope"))
    verdict = "look" if look else "pass"
    note = ("Converged, but: " + "; ".join(look) + ".") if look else (
        f"Global fit of {len(scans)} scans, {len(phases)} phases; no railed parameters, "
        "no mid-series dropouts, no residual outliers.")
    return verdict, note, F, A


# ── plates ───────────────────────────────────────────────────────────────────
def _plates(man: Dict[str, Any], rec: Optional[dict], kin: Optional[dict]):
    from apexa_report import Plate, _mpl, _png, INK, MUTED
    out = []
    npz = (man.get("outputs") or {}).get("arrays_npz")
    if not npz or not Path(npz).is_file():
        return out
    z = np.load(npz, allow_pickle=False)
    d, X, Yc, P, T = z["d"], z["X"], z["ycalc"], z["phases"], z["TC"]
    names = [str(n) for n in z["phase_names"]]
    scans = z["scan"]
    rp = np.asarray((man.get("transparency") or {}).get("per_scan_Rp") or [], float)
    plt = _mpl()

    # 1 — observed (display-smoothed) / calculated / components / residual, four scans
    from scipy.signal import find_peaks
    picks = []
    for i in (0, len(T) // 2, len(T) - 1, int(np.nanargmax(rp)) if rp.size else 0):
        if i not in picks:
            picks.append(i)
    fig, axes = plt.subplots(len(picks), 1, figsize=(9.5, 2.7 * len(picks)), sharex=True)
    axes = np.atleast_1d(axes)
    for ax, i in zip(axes, picks):
        sl = slice(max(i - 1, 0), min(i + 2, len(T)))
        obs, calc, comp = _smooth(X[sl].mean(0)), Yc[sl].mean(0), P[sl].mean(0)
        top = max(float(obs.max()), float(calc.max()), 1e-9)
        ax.plot(d, obs, color=INK, lw=0.9, label="observed (3-scan mean, smoothed for display)")
        ax.plot(d, calc, color="#c0392b", lw=1.1, label="calculated (sum)")
        tot = max(float(calc.sum()), 1e-12)
        for j, n in enumerate(names):
            c = _PHASE_COLORS[j % 6]
            if np.any(comp[j] > 0):
                ax.fill_between(d, 0, comp[j], color=c, alpha=0.33, lw=0,
                                label=f"{n} ({100 * comp[j].sum() / tot:.0f}% of calc area)")
                pk, _ = find_peaks(comp[j], prominence=0.02 * max(float(comp[j].max()), 1e-12))
                ax.vlines(d[pk], -0.08 * top * (j + 1), -0.08 * top * j - 0.02 * top, color=c, lw=1)
        off = -0.08 * top * (len(names) + 1.5)
        ax.plot(d, obs - calc + off, color=MUTED, lw=0.7, label="residual (offset)")
        tag = (f"scans {scans[sl][0]}–{scans[sl][-1]} · T {T[sl].min():.0f}–{T[sl].max():.0f} °C"
               + (f" · Rp {100*rp[i]:.1f}%" if rp.size else ""))
        if rp.size and i == int(np.nanargmax(rp)):
            tag += " · worst"
        ax.set_title(tag, fontsize=9, loc="left")
        ax.set_ylabel("counts")
    axes[0].legend(fontsize=7, ncol=2, frameon=False, loc="upper left")
    axes[-1].set_xlabel("d (Å)")
    out.append(Plate("synth_fits", "Observed vs calculated, by phase",
                     _png(fig), "First, middle, last and worst-Rp scans, each averaged with its "
                     "neighbours. The observed curve is smoothed FOR DISPLAY ONLY (Gaussian, "
                     "σ = 2 points); the fit used the raw data. Ticks mark each phase's fitted "
                     "peaks. Structure in the residual is model error, not noise."))

    # 2 — residual heat map across the whole series
    R = X - Yc
    lim = np.nanpercentile(np.abs(R), 99) or 1.0
    fig, ax = plt.subplots(figsize=(9.5, 3.6))
    hold = _is_hold(T)
    tmin = _window_minutes(man) if hold else None
    yax, ylab = ((tmin, "time on the window (min)") if tmin is not None and len(tmin) == len(T)
                 else (np.arange(len(T)), "scan in window") if hold else (T, "sample T (°C)"))
    im = ax.pcolormesh(d, yax, R, cmap="RdBu_r", vmin=-lim, vmax=lim, shading="nearest")
    ax.set_xlabel("d (Å)"); ax.set_ylabel(ylab)
    fig.colorbar(im, ax=ax, label="obs − calc (counts)")
    out.append(Plate("synth_residual_map", "Residual map — every scan, every d",
                     _png(fig), "Vertical streaks = a reflection the model misplaces at all T "
                     "(cell or missing phase); horizontal bands = scans the T-quadratic "
                     "model does not describe."))

    # 3 — fractions vs T (+ JMAK overlay)
    w = man.get("weights") or {}
    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    tx = tmin if hold and tmin is not None and len(tmin) == len(T) else None
    xf = tx if tx is not None else T
    for j, n in enumerate(names):
        y = np.asarray([np.nan if v is None else v for v in w.get(n, [])], float)
        if y.size == len(T):
            ax.plot(xf, y, "o-", ms=3.5, lw=1.6, color=_PHASE_COLORS[j % 6], label=n)
    if tx is not None:
        axT = ax.twinx()
        axT.plot(tx, T, color=MUTED, lw=0.8, ls=":")
        axT.set_ylabel("T (°C, dotted)", color=MUTED)
    if kin and kin.get("alpha_fit") and tx is None:
        ax2 = ax.twinx()
        kp = _kin_phase(man, kin)
        basis = "molar" if kin.get("basis") == "molar" else "volume"
        what = ("remaining of all formed (scheme α)"
                if "scheme" in (kin.get("normalisation") or {}) else
                f"normalized {basis} amount (α)")
        ax2.plot(kin["T_C"], kin["alpha"], "s", ms=3, color=MUTED, alpha=0.7,
                 label=f"{kp}, {what}")
        ax2.plot(kin["T_C"], kin["alpha_fit"], "--", color=MUTED,
                 label=f"{_kin_label(kin)}: Ea={kin.get('Ea_kJ_mol', float('nan')):.0f} "
                       f"± {kin.get('Ea_kJ_mol_err') or float('nan'):.0f} kJ/mol, "
                       f"n={kin.get('n', float('nan')):.2g}")
        # never clip a data point: an edge scan above the normalisation reference has
        # α > 1 (Sample14 scan 28: 1.31) and must stay visible
        amax = max([1.0] + [a for a in kin["alpha"] if a is not None])
        ax2.set_ylabel("normalized α"); ax2.set_ylim(0, 1.05 * amax)
        ax2.legend(fontsize=7, loc="upper center", bbox_to_anchor=(0.5, -0.16),
                   ncol=2, frameon=False)
    ax.set_xlabel("time on the window (min)" if tx is not None else "sample T (°C)")
    ax.set_ylabel("volume fraction"); ax.set_ylim(0, 1.05)
    ax.legend(fontsize=8, frameon=False)
    out.append(Plate("synth_fractions", "Phase fractions vs " + ("time" if tx is not None else "temperature"),
                     _png(fig), "Volume fractions from the per-scan NNLS scales."
                     + (" Most of this window sits at one temperature, so the x axis is time "
                        "(temperature dotted, right axis)." if tx is not None else "")))

    # 4 — cell volume vs T (normalised), the thermal model made visible
    tab_csv = (man.get("outputs") or {}).get("table_csv")
    if tab_csv and Path(tab_csv).is_file():
        import csv
        rows = list(csv.DictReader(open(tab_csv)))
        fig, ax = plt.subplots(figsize=(7.2, 3.6))
        for j, n in enumerate(names):
            col = f"volume{j+1}"
            pts = [(float(r["TC"]), float(r[col])) for r in rows if r.get(col) not in (None, "")]
            if pts:
                tt, vv = map(np.asarray, zip(*pts))
                ax.plot(tt, 100 * (vv / vv[0] - 1), "o-", ms=3, color=_PHASE_COLORS[j % 6], label=n)
        ax.set_xlabel("sample T (°C)"); ax.set_ylabel("ΔV/V₀ (%)")
        ax.legend(fontsize=8, frameon=False)
        out.append(Plate("synth_volume", "Unit-cell volume vs T",
                         _png(fig), "From the p0 + p1·z + p2·z² lattice model. Constrained "
                         "phases follow the expansion fitted on the cooling run; refined "
                         "phases are free, so a steep or curved line there is a property of "
                         "this fit, not an imposed one."))

    # 5 — the recommender
    if rec and rec.get("replay"):
        rt = np.asarray(rec["replay"]["TC"], float)
        st = np.asarray([np.nan if v is None else v for v in rec["replay"]["steps"]], float)
        fig, ax = plt.subplots(figsize=(7.2, 3.4))
        ax.plot(rt, st, "^", color="#c07a3e", ms=5)
        ax.axhline(rec["params"]["dmin"], color=MUTED, lw=0.6, ls=":")
        ax.axhline(rec["params"]["dmax"], color=MUTED, lw=0.6, ls=":")
        ax.set_xlabel("sample T (°C)"); ax.set_ylabel("suggested ΔT (°C)")
        ax.set_title(f"next: {rec['current_T_C']:.0f} → {rec['recommended_next_T_C']:.0f} °C "
                     f"(ΔT = {rec['recommended_dT_C']:.1f})", fontsize=9, loc="left")
        out.append(Plate("synth_control", "Recommended temperature step (replay)",
                         _png(fig), "Advisory. Low = the pattern is about to change, slow the "
                         "ramp; high = quiet, stride. Nothing was actuated."))
    return out


def export_figure(man: Dict[str, Any], out_base: Path) -> Dict[str, str]:
    """Standalone fractions-vs-T figure as PDF + PNG(300 dpi) + editable SVG."""
    import logging
    # PDF font subsetting logs every glyph at INFO through whatever root handler the
    # host configured (the MCP server installs one) — pure noise on the server's stderr.
    logging.getLogger("fontTools").setLevel(logging.WARNING)
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    with matplotlib.rc_context({"svg.fonttype": "none", "pdf.fonttype": 42,
                                "font.family": "sans-serif",
                                "font.sans-serif": ["Arial", "Helvetica", "DejaVu Sans"],
                                "axes.spines.top": False, "axes.spines.right": False}):
        fig, ax = plt.subplots(figsize=(4.5, 3.4))
        T = np.asarray(man["TC"], float)
        for j, (n, y) in enumerate((man.get("weights") or {}).items()):
            y = np.asarray([np.nan if v is None else v for v in y], float)
            ax.plot(T, y, "o-", ms=3, lw=1.4, color=_PHASE_COLORS[j % 6], label=n)
        ax.set_xlabel("sample T (°C)"); ax.set_ylabel("volume fraction"); ax.set_ylim(0, 1.05)
        ax.legend(frameon=False, fontsize=8)
        fig.tight_layout()
        paths = {}
        for ext, kw in (("pdf", {}), ("png", {"dpi": 300}), ("svg", {"format": "svg"})):
            p = out_base.with_suffix("." + ext)
            fig.savefig(p, bbox_inches="tight", **kw)
            paths[ext] = str(p)
        plt.close(fig)
    return paths


def populate(spec, man: Dict[str, Any], rec=None, kin=None, *, with_plates=True,
             track=None, tkin=None):
    from apexa_report import Tile, Finding
    verdict, note, F, A = findings(man)
    if track:
        tv, tn, tF, tA = track_findings(track, tkin)
        F, A = F + tF, A + tA
        if tv == "look" and verdict == "pass":
            verdict, note = "look", tn
    recipe = man.get("recipe") or {}
    spec.title = f"In-situ synthesis fit — {man.get('sample', '')}"
    spec.eyebrow = "APEXA · Synthesis Report"
    scans = man.get("scans") or []
    dw = recipe.get("d_window_A") or []
    spec.subtitle = " · ".join(b for b in (
        ", ".join(recipe.get("phases") or []),
        f"scans {scans[0]}–{scans[-1]}" if scans else "",
        f"d {dw[0]:.2f}–{dw[1]:.2f} Å" if len(dw) == 2 else "") if b)
    spec.verdict, spec.verdict_note = verdict, note
    T = man.get("TC") or [0]
    fur = _furnace_range(man)
    # Replaces the generic "no ESAF found" box with what this run actually knows.
    spec.header_pairs = [("Data", Path(str(man.get("h5", ""))).name),
                         ("Temperature", _temperature_label(_temperature_source(man))
                          + (f" (furnace {fur[0]:.0f}–{fur[1]:.0f} °C over this window)"
                             if fur else ""))]
    rp = [v for v in (man.get("transparency") or {}).get("per_scan_Rp") or [] if v is not None]
    spec.tiles = [Tile("Scans", str(len(scans))),
                  Tile("Sample T range", f"{min(T):.0f}–{max(T):.0f} °C",
                       f"furnace {fur[0]:.0f}–{fur[1]:.0f} °C" if fur else ""),
                  Tile("Median Rp", f"{100*np.median(rp):.1f}%" if rp else "—"),
                  Tile("Railed params", str(len((man.get("transparency") or {}).get("params_at_bounds") or [])))]
    if rec:
        spec.tiles.append(Tile("Next ΔT (advisory)", f"{rec['recommended_dT_C']:.1f} °C",
                               f"→ {rec['recommended_next_T_C']:.0f} °C sample T"))
    if kin:
        spec.tiles.append(Tile(f"Avrami Ea, {_kin_phase(man, kin)}",
                               f"{kin.get('Ea_kJ_mol', float('nan')):.0f} ± "
                               f"{kin.get('Ea_kJ_mol_err') or float('nan'):.0f} kJ/mol",
                               f"n = {kin.get('n', float('nan')):.2g} fixed"
                               if kin.get("n_fixed") else f"n = {kin.get('n', float('nan')):.2g}"))
    spec.findings = F
    spec.actions = A
    spec.provenance.append({"name": "synth_fit_series", "status": man.get("status", ""),
                            "engine": man.get("engine", ""), "h5": man.get("h5", "")})
    if track:
        spec.tiles += _track_tiles(track, tkin)
    if with_plates:
        spec.plates = _plates(man, rec, kin)
        try:
            hm = _heatmap_plate(man.get("h5", ""), {"scans": man.get("scans") or [],
                                                     "weights": man.get("weights") or {}},
                                (track or {}).get("lines"))
        except Exception:  # noqa: BLE001 — a missing map never blocks the report
            hm = None
        if hm:
            spec.plates.insert(0, hm)
        if track:
            rp_ = _reflection_plate(track, tkin)
            if rp_:
                spec.plates.insert(min(2 if hm else 1, len(spec.plates)), rp_)
        if not spec.plates:
            spec.findings.append(Finding(
                "No plates drawn", "The fit arrays "
                f"({(man.get('outputs') or {}).get('arrays_npz') or 'arrays_npz'}) were not "
                "found next to the manifest, so the fit, residual and fraction plots are "
                "missing from this report.", "warn", "report"))


def _track_tiles(track, tkin):
    from apexa_report import Tile
    lines = track.get("lines") or []
    out = []
    if lines:
        l = lines[0]
        on, pl = l.get("onset"), l.get("plateau")
        out.append(Tile(f"{l['name']} onset", f"scan {on['scan']}" if on else "not detected",
                        f"{on['TC']:.0f} °C · {on['t_min']:.0f} min" if on else ""))
        out.append(Tile(f"{l['name']} plateau", f"scan {pl['scan']}" if pl else "—",
                        f"{pl['TC']:.0f} °C · {pl['t_min']:.0f} min" if pl else ""))
    if tkin and tkin.get("status") == "success":
        k = math_exp(tkin.get("lnk_ref"))
        out.append(Tile("JMAK n (isothermal)", f"{tkin.get('n', float('nan')):.2g}",
                        f"k = {k:.3g} /time unit" if k else ""))
    return out


def _write_spec(spec, out: Path) -> None:
    from apexa_report import render_html
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(render_html(spec), encoding="utf-8")
    tmp.replace(out)


def write_track_report(track: Dict[str, Any], output_path: Optional[str] = None,
                       kinetics_json: Optional[str] = None) -> Dict[str, Any]:
    """Report for a run analysed by reflection tracking only (no multiphase fit)."""
    from apexa_report import build_report
    tkin = _read_json(kinetics_json) if kinetics_json else _track_kinetics(track)
    spec = build_report({"tool": "synth_track_reflection", "status": "success"},
                        technique="insitu-synthesis", source_path=track["csv"], with_plates=False)
    verdict, note, F, A = track_findings(track, tkin)
    spec.title = f"In-situ synthesis — reflection tracking — {track.get('sample', '')}"
    spec.eyebrow = "APEXA · Synthesis Report"
    sc = track.get("scans") or []
    spec.subtitle = " · ".join(b for b in (
        ", ".join(f"{l['name']} {l['d_A']} Å" for l in track.get("lines") or []),
        f"scans {sc[0]}–{sc[-1]}" if len(sc) == 2 else "") if b)
    spec.verdict, spec.verdict_note = verdict, note
    src = str(track.get("temperature_source", ""))
    spec.header_pairs = [("Data", Path(str(track.get("h5", ""))).name),
                         ("Temperature", Path(src[4:].rsplit(":", 1)[0]).name if src.startswith("log:")
                          else (src or "as stored in the h5"))]
    spec.tiles = _track_tiles(track, tkin)
    spec.findings, spec.actions = F, A
    spec.provenance.append({"name": "synth_track_reflection", "status": "success",
                            "h5": track.get("h5", ""), "csv": track.get("csv", "")})
    pl = _reflection_plate(track, tkin)
    try:
        hm = _heatmap_plate(track.get("h5", ""), None, track.get("lines"))
    except Exception:  # noqa: BLE001
        hm = None
    spec.plates = [p for p in (hm, pl) if p]
    out = Path(output_path).expanduser() if output_path else (
        Path(track["csv"]).parent / f"synthesis_report_{track.get('sample', 'series')}_tracking.html")
    _write_spec(spec, out)
    return {"status": "success", "report": str(out), "verdict": spec.verdict,
            "summary": spec.verdict_note, "mode": "reflection tracking only",
            "report_spec": spec.to_dict()}


def write_report(fit_dir: str, output_path: Optional[str] = None,
                 recommend_json: Optional[str] = None,
                 kinetics_json: Optional[str] = None,
                 track_json: Optional[str] = None) -> Dict[str, Any]:
    from apexa_report import build_report
    try:
        man = _load(fit_dir)
    except FileNotFoundError as e:
        track = _find_track([track_json or fit_dir])
        if not track:
            raise FileNotFoundError(f"{e}; no synth_track_reflection result (track_*.json) "
                                    "there either") from None
        return write_track_report(track, output_path, kinetics_json)
    rec = _read_json(recommend_json or _latest(_rec_candidates(man)))
    kin = _read_json(kinetics_json or _latest([(q for q in Path(man["_dir"]).glob("kinetics_*.json")
                                                 if not q.name.startswith("kinetics_I_"))]))
    dirs = [track_json] if track_json else [man["_dir"], Path(man["_dir"]).parent]
    if not track_json and man.get("h5"):
        dirs.append(Path(man["h5"]).parent / "apexa_synthesis")
    track = _find_track(dirs)
    if track and not track_json and track.get("sample") != man.get("sample"):
        track = None                     # never pick up another sample's trace by accident
    tkin = _track_kinetics(track)
    spec = build_report(man, technique="insitu-synthesis",
                        source_path=str(Path(man["_dir"]) / MANIFEST), with_plates=False)
    populate(spec, man, rec, kin, track=track, tkin=tkin)
    out = Path(output_path).expanduser() if output_path else (
        Path(man["_dir"]) / f"synthesis_report_{man.get('sample', 'series')}.html")
    _write_spec(spec, out)
    fig = export_figure(man, out.with_name(f"phase_fractions_{man.get('sample', 'series')}"))
    return {"status": "success", "report": str(out), "verdict": spec.verdict,
            "summary": spec.verdict_note, "figure": fig, "report_spec": spec.to_dict()}
