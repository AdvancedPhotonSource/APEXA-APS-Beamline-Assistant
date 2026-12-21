#!/usr/bin/env python3
"""Headless runner for the `synthesis` MCP server (in-situ thermal-synthesis XRD).

Wraps the in-situ synthesis analysis methods of I. A. Shkrob (ANL CSE) so they run
on a whole temperature series without a GUI. Executed by `synthesis_server.py` under
**`APEXA_SYNTH_PYTHON`** (a Python 3.12 env with gemmi + lmfit + numpy>=2 + h5py +
pandas/tables + deap — deap only because `XRD_gemmi` imports it at module top).

WHAT IS HIS CODE AND WHAT IS OURS
---------------------------------
His code is unreleased and is **not vendored** here. The multiphase engine is his
`XRD_gemmi.Gemmi`, imported *unmodified* from the directory in `APEXA_SYNTH_CODE`
(it is the one module with no tkinter / GSAS-II / Windows imports at load time).

His other modules build `tk.Tk()` at import and pull GSAS-II through `gsas2_driver`,
so the few pieces needed from them are re-implemented here, each cited to its
source line so a reader can diff the two:

* processed-HDF5 reader  ← `XRD_postanalysis.read_processed_h5` (:186-273)
* PCA map                ← `XRD_postanalysis.massage_map` (:363-401)
* next-ΔT recommender    ← `XRD_control.active_control.control_step_box` (:185-229)
                           and `.replay` (:46-182)
* series fit recipe      ← `XRD_postanalysis.gemmi_RR_map` (:984-1074) +
                           `gsas2_driver.load_phases_gemmi` (:1459-1475)

The recommender port is *faithful by default* — it reproduces his `TC step` column
exactly, including the grid quirk at :202 (`n` is overwritten by the scan count).
Departures are opt-in and always reported in `fidelity_notes`.

CONTRACT
--------
One subcommand per tool; exactly ONE single-line JSON object on stdout (the server
parses the last `{` line); all chatter — including his module's verbose prints —
goes to stderr.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

_REAL_STDOUT = sys.stdout
R_GAS = 8.314462618  # J/(mol K)


class _Enc(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, np.ndarray):
            return o.tolist()
        if isinstance(o, np.floating):
            return None if not np.isfinite(o) else float(o)
        if isinstance(o, np.integer):
            return int(o)
        if isinstance(o, np.bool_):
            return bool(o)
        return str(o)


def _clean(o):
    """NaN/inf → None, recursively: JSON has no NaN and the UI must not see one."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, np.ndarray):
        return _clean(o.tolist())
    if isinstance(o, np.floating):
        return _clean(float(o))
    return o


def _output(data: Dict[str, Any]) -> None:
    _REAL_STDOUT.write(json.dumps(_clean(data), cls=_Enc, separators=(",", ":")) + "\n")
    _REAL_STDOUT.flush()


# ═════════════════════════════════════════════════════════════════════════════
# Pure pieces (numpy only) — unit-tested directly
# ═════════════════════════════════════════════════════════════════════════════
def smart_norm(v: np.ndarray) -> np.ndarray:
    """Divide by the largest-|v| element (XRD_postanalysis.smart_norm :288)."""
    v = np.asarray(v, dtype=float).copy()
    return v / v[np.nanargmax(np.abs(v))]


def svd_unit_scores(mp: np.ndarray, n: int = 2) -> np.ndarray:
    """XRD_control.active_control.svd (:39-44): U*S/S, i.e. the unit-norm U[:, :n]."""
    n = max(2, n)
    U, S, _ = np.linalg.svd(np.asarray(mp, dtype=float), full_matrices=False)
    return U[:, :n].copy()


def control_step_box(x: Sequence[float], scores: np.ndarray, nt: int, box: int = 5,
                     degree: int = 2, change: float = 5, dmin: float = 2,
                     dmax: float = 10, grid: Optional[int] = None):
    """Port of XRD_control.active_control.control_step_box (:185-229).

    Fit a degree-`degree` polynomial to the last `box` points of every PC trajectory
    (x shifted so the current point is 0), extrapolate forward over [0, dmax], and
    return the first step at which the mean |Δscore|/σ reaches `change` percent —
    i.e. *slow down where the pattern is about to change, stride where it is not*.

    `grid=None` is faithful: his :202 overwrites `n` with `len(scores)`, so the step
    is quantised to dmax/(len(scores)-1) — coarse early in a series. Pass an int to
    use a fixed grid instead (reported as a fidelity departure by the caller).
    """
    x = np.asarray(x, dtype=float)
    scores = np.asarray(scores, dtype=float)
    x0 = x[-1]
    dx = x[-box:] - x0
    degree = min(degree, box - 1)
    fit = np.polyfit(dx, scores[-box:], degree)          # (degree+1, n_pc)
    n = len(scores) if grid is None else int(grid)
    sigma = np.ptp(scores, axis=0) * np.sqrt(nt / len(scores))
    sigma[sigma == 0] = 1.0
    ds = np.linspace(0, dmax, n)
    ys = np.stack([np.polyval(fit[:, k], ds) for k in range(fit.shape[1])], axis=1)
    y0 = np.polyval(fit, 0)
    D = np.mean(np.abs((ys - y0) / sigma), axis=1)
    ind = np.flatnonzero(D >= 0.01 * change)
    d = dmax if len(ind) == 0 else ds[ind[0]]
    d = max(d, dmin)
    return float(d), np.polyval(fit, d), x0 + ds, ys, D, ds


def replay_control(X: Optional[np.ndarray], x: Sequence[float], *, box: int = 5,
                   change: float = 5, dmin: float = 2, dmax: float = 10,
                   grid: Optional[int] = None, scores_full: Optional[np.ndarray] = None,
                   n_pcs: int = 2) -> Dict[str, Any]:
    """Port of active_control.replay (:46-182) minus the movie.

    For every scan i ≥ box, recompute the PCs on scans 0..i only (what would have been
    known live) and ask control_step_box for the next step. With `scores_full` given
    instead of a map, the trajectories are taken as-is (e.g. fitted phase fractions).
    """
    x = np.asarray(x, dtype=float)
    nt = len(x) if X is None else np.asarray(X).shape[0]
    steps: List[Optional[float]] = [None] * min(box, nt)
    detail: Dict[str, Any] = {}
    if nt < box:
        return {"steps": steps, "nt": nt, "too_short": True}
    for i in range(box, nt):
        sc = (svd_unit_scores(X[: i + 1], n_pcs) if X is not None
              else np.asarray(scores_full, dtype=float)[: i + 1])
        d, y_new, xs, ys, D, ds = control_step_box(
            x[: i + 1], sc, nt, box=box, change=change, dmin=dmin, dmax=dmax, grid=grid)
        steps.append(d)
        if i == nt - 1:
            detail = {"x_now": float(x[i]), "x_next": float(x[i] + d),
                      "extrapolated_x": xs, "extrapolated_scores": ys,
                      "change_metric": D, "threshold": 0.01 * change,
                      "scores_partial": sc}
    return {"steps": steps, "nt": nt, "last": detail}


def quick_stats(d: np.ndarray, X: np.ndarray, *, prominence_sigma: float = 4.0,
                smooth_px: float = 2.0) -> Dict[str, Any]:
    """Model-free quick look (his stats_Sample*.jpg): integrated counts + peak count.

    Integral: Σy per scan (counts, axis-independent). Peak count: scipy find_peaks on
    a lightly smoothed trace with prominence ≥ `prominence_sigma` × a robust noise
    estimate (MAD of the first difference). His figure used the GSAS-II peak finder,
    which this does not reproduce exactly — the *trend* is the signal.
    """
    from scipy.ndimage import gaussian_filter1d
    from scipy.signal import find_peaks
    X = np.asarray(X, dtype=float)
    total = X.sum(axis=1)
    npk = []
    for y in X:
        ys = gaussian_filter1d(y, smooth_px) if smooth_px else y
        noise = 1.4826 * np.median(np.abs(np.diff(y) - np.median(np.diff(y)))) / math.sqrt(2)
        p, _ = find_peaks(ys, prominence=max(prominence_sigma * noise, 1e-12))
        npk.append(int(len(p)))
    return {"total_counts": total, "n_peaks": np.asarray(npk),
            "peak_method": f"scipy.find_peaks, prominence ≥ {prominence_sigma}·σ_noise "
                           f"(MAD of first difference), gaussian smooth {smooth_px} px — "
                           "APEXA's estimator, not his GSAS-II peak finder"}


def jmak_model(t: np.ndarray, T_K: np.ndarray, lnk_ref: float, Ea_kJ: float, n: float,
               T_ref: float) -> np.ndarray:
    """Remaining fraction under non-isothermal JMAK: α = exp(−Θⁿ), Θ(t) = ∫₀ᵗ k(T(t′)) dt′,
    k = k_ref·exp(−Ea/R·(1/T − 1/T_ref)).

    The rate is integrated along the measured T(t) — a ramp, not an isotherm — and the
    Arrhenius term is centred at T_ref (the window's mean T) so Ea and the prefactor are
    not near-perfectly correlated over a ~250 K window.
    """
    from scipy.integrate import cumulative_trapezoid
    k = np.exp(lnk_ref - Ea_kJ * 1e3 / R_GAS * (1.0 / T_K - 1.0 / T_ref))
    theta = cumulative_trapezoid(k, t, initial=0.0)
    return np.exp(-np.power(np.clip(theta, 0, None), n))


def shkrob_avrami(T_C: np.ndarray, lnA: float, Ea_kJ: float, n: float) -> np.ndarray:
    """The collaborator's Igor `fit_alpha` form, recovered from crystals.pxp.

    α(T) = exp(−[∫_{T₀}^{T} A·exp(−Ea/RT′) dT′]ⁿ), integrated over TEMPERATURE from the
    first point of the window (constant ramp rate absorbed into A), Ea in kJ/mol.
    Verified: his stored WA reproduce his fitted waves f1/f2 to rms ≤ 5e-7.
    """
    # Exact replica of his `fit_alpha` (Avrami kinetics.ipf): RG = 8.314e-3 kJ/mol/K, a
    # 273 (not 273.15) offset, and Igor `area()` over a 100-point grid from T0 to T.
    T_C = np.asarray(T_C, float)
    T0 = T_C[0]
    theta = np.empty_like(T_C)
    for i, t in enumerate(T_C):
        v = np.linspace(T0, t, 100)
        theta[i] = np.exp(lnA) * np.trapezoid(np.exp(-Ea_kJ / (8.314e-3 * (273.0 + v))), v)
    return np.exp(-np.power(np.clip(theta, 0, None), n))


def jmak_fit(t: Sequence[float], T_C: Sequence[float], frac: Sequence[float], *,
             direction: str = "decay", n_fixed: Optional[float] = None,
             n_norm: int = 3, model: str = "time", parent=None,
             parent_yield: float = 1.0) -> Dict[str, Any]:
    """Fit normalized conversion α to non-isothermal JMAK.

    model="shkrob": the collaborator's form (`shkrob_avrami`) — integral over T.
    model="time":   integral over the measured time t, Arrhenius centred at mean T.

    decay:  α = f / f₀ — a phase being consumed (his alpha1/alpha2).
    growth: α = 1 − f / f_end.
    f₀ (f_end) is the MEDIAN of the first (last) `n_norm` points; n_norm=1 is his choice
    (normalise by the first point). The median guards against an edge-scan outlier
    (Sample16 scan 28: NFPP 0.235 vs a 0.17 plateau) — his own Avrami table drops it.
    """
    if model == "shkrob":
        return _shkrob_fit(T_C, frac, direction=direction, n_fixed=n_fixed, n_norm=n_norm,
                           parent=parent, parent_yield=parent_yield)
    from scipy.optimize import curve_fit
    t = np.asarray(t, dtype=float)
    T_K = np.asarray(T_C, dtype=float) + 273.15
    f = np.asarray(frac, dtype=float)
    ok = np.isfinite(t) & np.isfinite(T_K) & np.isfinite(f)
    t, T_K, f = t[ok], T_K[ok], f[ok]
    if len(f) < 4:
        return {"status": "error", "error": f"need ≥4 finite points, have {len(f)}"}
    t = t - t[0]
    m = max(1, min(int(n_norm), len(f) // 2))
    if direction == "decay":
        ref = float(np.median(f[:m]))
        alpha = f / ref
    else:
        ref = float(np.median(f[-m:]))
        alpha = 1.0 - f / ref
    if not np.isfinite(ref) or ref <= 0:
        return {"status": "error", "error": "normalisation reference is not positive"}
    T_ref = float(np.mean(T_K))
    # seed k_ref from the half-conversion time: Θ(t½) = (ln 2)^(1/n)
    n0 = n_fixed or 2.0
    half = np.flatnonzero(alpha <= 0.5)
    t_half = t[half[0]] if len(half) else t[-1]
    lnk0 = math.log((math.log(2) ** (1 / n0)) / max(t_half, 1.0))
    X = np.vstack([t, T_K])
    if n_fixed is None:
        fun = lambda X, lnk, Ea, n: jmak_model(X[0], X[1], lnk, Ea, n, T_ref)
        p0, lo, hi = [lnk0, 30.0, n0], [-40, 0.0, 0.3], [5, 600, 8]
    else:
        fun = lambda X, lnk, Ea: jmak_model(X[0], X[1], lnk, Ea, n_fixed, T_ref)
        p0, lo, hi = [lnk0, 30.0], [-40, 0.0], [5, 600]
    try:
        popt, pcov = curve_fit(fun, X, alpha, p0=p0, bounds=(lo, hi), maxfev=50000)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "error": f"JMAK fit did not converge: {e}"}
    perr = (np.sqrt(np.clip(np.diag(pcov), 0, None)) if np.all(np.isfinite(pcov))
            else [None] * len(popt))
    fitc = fun(X, *popt)
    names = ["lnk_ref", "Ea_kJ_mol", "n"] if n_fixed is None else ["lnk_ref", "Ea_kJ_mol"]
    out: Dict[str, Any] = {k: float(v) for k, v in zip(names, popt)}
    out.update({f"{k}_err": (float(e) if e is not None else None) for k, e in zip(names, perr)})
    if n_fixed is not None:
        out["n"], out["n_fixed"] = float(n_fixed), True
    out["T_ref_C"] = T_ref - 273.15
    out["lnA"] = out["lnk_ref"] + out["Ea_kJ_mol"] * 1e3 / (R_GAS * T_ref)
    at_bound = [nm for nm, v, a, b in zip(names, popt, lo, hi)
                if min(v - a, b - v) < 1e-3 * (b - a)]
    out.update({"status": "success", "alpha": alpha, "alpha_fit": fitc,
                "normalisation": {"reference": ref, "points": m, "direction": direction},
                "rms_residual": float(np.sqrt(np.mean((alpha - fitc) ** 2))),
                "T_C": T_K - 273.15, "t_s": t, "params_at_bounds": at_bound})
    return out


def _shkrob_fit(T_C, frac, *, direction="decay", n_fixed=None, n_norm=1,
                parent=None, parent_yield=1.0) -> Dict[str, Any]:
    """Least-squares fit of `shkrob_avrami`, run to convergence.

    His Igor fits logged "40 iterations with no convergence" (single-precision
    coefficient wave). This one converges and also reports the χ² profile over Ea,
    because Ea and A are strongly correlated over one ramp — the profile shows how much
    the data actually constrain Ea.

    `parent` (molar amounts of the phase this one is produced from, same rows): his
    scheme-aware α for an intermediate, `Fraction2alpha` in Avrami kinetics.ipf —
    α = x / (x₀ + ν·(p₀ − p)), i.e. the remaining fraction of ALL of this phase that has
    existed (initial + made from the parent). His NFPP → Na2FeP2O7 + 2 NaFePO4 gives ν = 1.
    """
    from scipy.optimize import least_squares
    T = np.asarray(T_C, float)
    f = np.asarray(frac, float)
    p = np.asarray(parent, float) if parent is not None else None
    ok = np.isfinite(T) & np.isfinite(f) & (np.isfinite(p) if p is not None else True)
    T, f = T[ok], f[ok]
    p = p[ok] if p is not None else None
    if len(f) < 4:
        return {"status": "error", "error": f"need ≥4 finite points, have {len(f)}"}
    m = max(1, min(int(n_norm), len(f) // 2))
    ref = float(np.median(f[:m] if direction == "decay" else f[-m:]))
    if not np.isfinite(ref) or ref <= 0:
        return {"status": "error", "error": "normalisation reference is not positive"}
    if p is not None:
        denom = f[0] + parent_yield * (p[0] - p)
        alpha = f / denom
    else:
        alpha = f / ref if direction == "decay" else 1.0 - f / ref
    free_n = n_fixed is None

    def model(p):
        return shkrob_avrami(T, p[0], p[1], p[2] if free_n else n_fixed)

    lo = [-80.0, 0.0] + ([0.3] if free_n else [])
    hi = [80.0, 600.0] + ([8.0] if free_n else [])
    from scipy.integrate import trapezoid

    def lnA_seed(E):
        # choose A so the rate integral over the window is ~1: a start where α actually
        # varies. A fixed lnA start at a very different Ea gives α≡0 or α≡1 — zero
        # gradient, and the optimiser never moves (seen in the first χ² profile).
        return -math.log(max(trapezoid(np.exp(-E * 1e3 / (R_GAS * (T + 273.15))), T), 1e-300))

    best = None
    for E0 in (15.0, 30.0, 60.0, 120.0, 250.0):        # multi-start: the surface is flat in Ea
        p0 = [lnA_seed(E0), E0] + ([2.0] if free_n else [])
        r = least_squares(lambda p: model(p) - alpha, p0, bounds=(lo, hi), max_nfev=20000)
        if best is None or r.cost < best.cost:
            best = r
    chi2 = float(np.sum(best.fun ** 2))
    dof = max(1, len(alpha) - len(best.x))
    try:
        cov = np.linalg.inv(best.jac.T @ best.jac) * chi2 / dof
        err = np.sqrt(np.clip(np.diag(cov), 0, None))
    except np.linalg.LinAlgError:
        err = [None] * len(best.x)
    prof = []
    for E in (10, 20, 30, 40, 60, 90, 130, 200):
        rp = least_squares(lambda q: shkrob_avrami(T, q[0], E, best.x[2] if free_n else n_fixed)
                           - alpha, [lnA_seed(E)], bounds=([-80], [80]))
        prof.append({"Ea_kJ_mol": E, "chi2": float(np.sum(rp.fun ** 2))})
    names = ["lnA", "Ea_kJ_mol"] + (["n"] if free_n else [])
    out: Dict[str, Any] = {k: float(v) for k, v in zip(names, best.x)}
    out.update({f"{k}_err": (float(e) if e is not None else None) for k, e in zip(names, err)})
    if not free_n:
        out["n"], out["n_fixed"] = float(n_fixed), True
    at_bound = [nm for nm, v, a, b in zip(names, best.x, lo, hi) if min(v - a, b - v) < 1e-3 * (b - a)]
    fitc = model(best.x)
    out.update({"status": "success", "model": "shkrob", "A": float(np.exp(best.x[0])),
                "chi2": chi2, "alpha": alpha, "alpha_fit": fitc, "T_C": T,
                "normalisation": ({"scheme": "x / (x0 + yield·(parent0 − parent))",
                                   "parent_yield": parent_yield, "direction": direction}
                                  if p is not None else
                                  {"reference": ref, "points": m, "direction": direction}),
                "rms_residual": float(np.sqrt(np.mean((alpha - fitc) ** 2))),
                "chi2_profile_Ea": prof, "params_at_bounds": at_bound})
    return out


def residual_metrics(X: np.ndarray, Yc: np.ndarray) -> Dict[str, Any]:
    """Per-scan transparency numbers: Rp = √(Σ(y-yc)²/Σy²) and RMS residual."""
    X, Yc = np.asarray(X, float), np.asarray(Yc, float)
    r = X - Yc
    rp = np.sqrt(np.sum(r ** 2, axis=1) / np.maximum(np.sum(X ** 2, axis=1), 1e-30))
    return {"Rp": rp, "rms": np.sqrt(np.mean(r ** 2, axis=1))}


# ═════════════════════════════════════════════════════════════════════════════
# Raw 6-BM EDXRD .xy ingest  (xy_reader.load_xy_once + h5_loader.load_h5 core)
# ═════════════════════════════════════════════════════════════════════════════
HC_KEV_A = 12.398425  # h·c in keV·Å, as in h5_loader.set_xy_scale (:565)


def parse_xy(path: str, column: int = 1) -> List[Dict[str, Any]]:
    """Parse a 6-BM motor_cam .xy file into scans (port of xy_reader.load_xy_once).

    Layout: `#COMMAND: motor_cam <file> <motor> a b <n> <dwell>`, then per scan a
    `#Scan k <date>` line, `#At end of scan…`, and `#xr yr … tiltx I1 = <values>`,
    followed by rows `<channel> <det1> <det2>`. `column=1` takes det1 — his runs used
    `channel = 1` (Sample16.txt). Rows whose index is not the next channel are skipped,
    as in his reader. A file with no #COMMAND has no headers and no temperature, so it
    returns [] (his reader aborts the WHOLE directory on such a file — and in sort order
    the header-less `-001.xy` split files come before the combined file).
    """
    scans: List[Dict[str, Any]] = []
    command = None
    hdr: List[str] = []
    rows: List[int] = []

    def flush():
        if hdr and rows:
            scans.append({"command": command, "header": "".join(hdr),
                          "counts": np.asarray(rows, dtype=np.int64), "file": str(path)})

    with open(path, "r", errors="replace") as fin:
        for line in fin:
            if line.startswith("#COMMAND"):
                flush(); hdr, rows = [], []
                command = line.rstrip()
                continue
            if line.startswith("#Scan"):
                flush(); hdr, rows = [line], []
                continue
            if line.startswith("#"):
                if hdr and not rows:
                    hdr.append(line)
                continue
            if command is None or not hdr:
                continue
            w = line.split()
            if len(w) < 3:
                continue
            try:
                a, v = int(w[0]), int(w[1 + (0 if column == 1 else 1)])
            except ValueError:
                continue
            if a != len(rows) + 1:
                continue
            rows.append(v)
    flush()
    return scans


def _scan_meta(command: str, header: str) -> Dict[str, Any]:
    """read_motor_command / read_epics_stamp / read_motor_positions (:476-542)."""
    from datetime import datetime
    q = (command or "").split()
    meta: Dict[str, Any] = {"motor_kind": q[3] if len(q) > 3 else "yr",
                            "file": q[2].strip().lower() if len(q) > 2 else "",
                            "dwell": float(q[7]) if len(q) > 7 else float("nan")}
    first = header.splitlines()[0]
    stamp = " ".join(first.split()[3:7])
    fmt = "%b %d %H:%M:%S.%f %Y" if "." in stamp else "%b %d %H:%M:%S %Y"
    meta["tstamp"] = stamp
    meta["tXRD"] = datetime.strptime(stamp, fmt).timestamp()
    meta["motor"] = {}
    for line in header.splitlines():
        if line.startswith("#xr") and "=" in line:
            names, values = line.split("=", 1)
            meta["motor"] = dict(zip(names.replace("#", "").split(), map(float, values.split())))
            break
    return meta


def edxrd_d_axis(n: int, P0: float, P1: float, P2: float, two_theta_deg: float) -> np.ndarray:
    """Channel → energy → d (h5_loader.point2E / set_xy_scale :545-566).

    His channel index is 0-based (np.arange(len(ch))), not the 1-based index printed in
    the file's first column — kept, since his calibration was fitted that way.
    """
    p = np.arange(n, dtype=float)
    E = P0 + P1 * p + P2 * p ** 2
    return (HC_KEV_A / E) / (2 * np.sin(np.deg2rad(two_theta_deg / 2)))


def temperature_from_log(path: str, times: Sequence[float], column: str = "",
                         max_gap_s: float = 30.0) -> Dict[str, Any]:
    """Furnace temperature at `times` (epoch s) from a logged CSV, by linear interpolation.

    For runs whose scan headers carry no temperature (6-BM Dec 2026: tiltx read 0 because
    6bma1:USdig_T7:1:Angle was no longer wired to the furnace). The CSV needs an
    `epoch_s` column and a temperature column (`column`, else the first header containing
    'temp'); non-numeric rows (a missed read) are skipped. A time further than
    `max_gap_s` from every log reading gets NaN — never extrapolated.
    """
    import csv
    with open(path, newline="") as fh:
        rd = csv.DictReader(fh)
        cols = rd.fieldnames or []
        col = column or next((c for c in cols if "temp" in c.lower()), "")
        if "epoch_s" not in cols or col not in cols:
            raise ValueError(f"{path}: needs an epoch_s column and a temperature column "
                             f"(have {cols})")
        tt, TT = [], []
        for row in rd:
            try:
                t_, T_ = float(row["epoch_s"]), float(row[col])
            except (TypeError, ValueError):
                continue
            if np.isfinite(t_) and np.isfinite(T_):
                tt.append(t_); TT.append(T_)
    if len(tt) < 2:
        raise ValueError(f"{path}: fewer than two usable temperature readings")
    tt, TT = np.asarray(tt), np.asarray(TT)
    o = np.argsort(tt); tt, TT = tt[o], TT[o]
    x = np.asarray(times, dtype=float)
    T = np.interp(x, tt, TT, left=np.nan, right=np.nan)
    gap = np.min(np.abs(x[:, None] - tt[None, :]), axis=1) if x.size else np.array([])
    T[gap > max_gap_s] = np.nan
    return {"T": T, "column": col, "n_log": int(tt.size), "log_span": [float(tt[0]), float(tt[-1])],
            "n_unmatched": int(np.sum(~np.isfinite(T)))}


def cmd_ingest(a) -> Dict[str, Any]:
    import h5py
    import pandas as pd
    paths: List[Path] = []
    for src in a.xy:
        s = Path(src).expanduser()
        paths += sorted(s.glob("*.xy")) if s.is_dir() else [s]
    if not paths:
        raise FileNotFoundError(f"no .xy files in {a.xy}")
    raw, skipped = [], []
    for p in paths:
        sc = parse_xy(str(p), a.column)
        (raw.extend(sc) if sc else skipped.append(p.name))
    if not raw:
        raise ValueError("no scans with #COMMAND/#Scan headers found; header-less split "
                         f"files cannot be used (skipped: {skipped[:5]})")
    from collections import Counter
    n = Counter(len(r["counts"]) for r in raw).most_common(1)[0][0]
    # A file still being written ends in a half-read scan. Drop only that one (short and
    # last in its file); any other mismatch is real and refused.
    incomplete = []
    for f in {r["file"] for r in raw}:
        last = [r for r in raw if r["file"] == f][-1]
        if len(last["counts"]) < n:
            incomplete.append(f"{Path(f).name}: {len(last['counts'])}/{n} channels")
            raw.remove(last)
    if any(len(r["counts"]) != n for r in raw):
        raise ValueError("scans have different channel counts — refusing to mix them")

    P0, P1, P2, tth = a.p0, a.p1, a.p2, a.two_theta
    d_full = edxrd_d_axis(n, P0, P1, P2, tth)
    mask = (d_full >= a.d_min) & (d_full <= a.d_max)
    d = d_full[mask]
    lam = 1.54059                                   # his pseudo-CuKα1 (h5_loader :49)
    t2 = np.rad2deg(2 * np.arcsin(0.5 * lam / d))
    tcal = a.t_cal is not None
    if tcal and len(a.t_cal) != 3:
        raise ValueError("t_calibration needs exactly three numbers T0,T1,T2")
    T0, T1, T2 = (a.t_cal if tcal else (0.0, 1.0, 0.0))

    if a.baseline == "pspline":
        from pybaselines.spline import pspline_asls
    seen, rows, Y = set(), [], []
    for r in raw:
        m = _scan_meta(r["command"], r["header"])
        if m["tXRD"] in seen:                      # his de-duplication on the EPICS time
            continue
        seen.add(m["tXRD"])
        y_ = r["counts"][mask].astype(float)
        bl = pspline_asls(y_, lam=1e4, p=0.005, max_iter=100)[0] if a.baseline == "pspline" \
            else np.zeros_like(y_)
        mot = m["motor"]
        tf = mot.get("tiltx", np.nan)
        rows.append({"tstamp": m["tstamp"], "t": np.nan, "wt": 1, "file": m["file"],
                     "dwell": m["dwell"], "z": np.nan, "xr": mot.get("xr", np.nan),
                     "yr": mot.get("yr", np.nan), "zr": mot.get("zr", np.nan),
                     "IC": mot.get("I1", np.nan), "TC_in": tf,
                     "TC": T0 + T1 * tf + T2 * tf ** 2, "tXRD": m["tXRD"], "state": 0,
                     "IC_equalized": 1, "BL_corr": int(a.baseline == "pspline"),
                     "_motor": m["motor_kind"]})
        Y.append(y_ - bl)
    order = np.argsort([r["tXRD"] for r in rows])
    rows = [rows[i] for i in order]
    Y = [Y[i] for i in order]
    tlog = None
    if a.temperature_log:
        mid = [r["tXRD"] + (r["dwell"] / 2 if np.isfinite(r["dwell"]) else 0.0) for r in rows]
        tlog = temperature_from_log(a.temperature_log, mid, a.temperature_column)
        for r, tf in zip(rows, tlog["T"]):
            r["TC_in"] = tf
            r["TC"] = T0 + T1 * tf + T2 * tf ** 2
    tiltx_dead = all(r["TC_in"] == 0 for r in rows) if not tlog else False
    t0 = rows[0]["tXRD"]
    edge = min(r.get(r["_motor"], np.nan) for r in rows)
    for r in rows:
        r["t"] = r["tXRD"] - t0
        r["z"] = 1e3 * (r.get(r["_motor"], np.nan) - edge)
        r.pop("_motor")
    table = pd.DataFrame(rows)

    name = a.name or Path(raw[0]["file"]).stem.split("-")[0]
    out_dir = Path(a.output_dir).expanduser() if a.output_dir else paths[0].parent
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"processed_{name}.h5"
    params = {"lambda": lam, "t2": tth, "channel": a.column, "P0": P0, "P1": P1, "P2": P2,
              "T0": T0, "T1": T1, "T2": T2, "temperature_calibrated": int(tcal),
              "temperature_source": (f"log:{a.temperature_log}:{tlog['column']}" if tlog
                                     else "scan header tiltx"),
              "source": "APEXA synth_ingest_xy (port of Shkrob xy_reader + h5_loader)"}
    with h5py.File(out, "w") as g:
        for k, v in params.items():
            g.attrs[k] = v
        g.create_dataset("d", data=d)
        g.create_dataset("t2", data=t2)
        g.create_dataset("mask", data=mask)
        for i, y in enumerate(Y):
            q = g.create_group(f"scan{i}")
            q.create_dataset("y", data=y)
            for k, v in table.iloc[i].items():
                q.attrs[k] = v if not isinstance(v, float) or np.isfinite(v) else np.nan
    table.to_hdf(out, key="table", mode="a")

    T = table["TC"].to_numpy(float)
    notes = []
    if tiltx_dead:
        notes.append("tiltx is 0 in EVERY scan: no furnace temperature was recorded in these "
                     "files, so TC is meaningless. Pass temperature_log (a CSV with epoch_s and "
                     "the furnace temperature, e.g. a 6bma1:ci94:temp log).")
    if tlog and tlog["n_unmatched"]:
        notes.append(f"{tlog['n_unmatched']} scan(s) have no log reading within 30 s: TC = NaN "
                     "(not extrapolated). Check the log covers the run.")
    if not tcal:
        notes.append("NO temperature calibration given: TC is the raw furnace reading "
                     "(tiltx). Sample temperature differs (Sample16: 44 °C furnace = 40.1 °C "
                     "sample). Pass t_calibration [T0,T1,T2] to correct it.")
    return {"status": "success", "tool": "synth_ingest_xy", "processed_h5": str(out),
            "sample": name, "n_scans": len(Y), "n_points": int(mask.sum()),
            "n_channels": n, "d_window_A": [round(float(d.min()), 3), round(float(d.max()), 3)],
            "T_range_C": ([round(float(np.nanmin(T)), 1), round(float(np.nanmax(T)), 1)]
                          if np.isfinite(T).any() else None),
            "temperature": ("NOT RECORDED (tiltx = 0)" if tiltx_dead else
                            "sample (calibrated)" if tcal else "FURNACE (uncalibrated)"),
            "temperature_source": params["temperature_source"],
            "files_used": sorted({Path(r["file"]).name for r in raw}),
            "files_skipped_no_headers": skipped, "duplicates_dropped": len(raw) - len(Y),
            "incomplete_scans_skipped": incomplete,
            "baseline": a.baseline, "detector_column": a.column, "params": params,
            "notes": notes,
            "next": "synth_inspect_series on processed_h5, then synth_fit_series."}


# ═════════════════════════════════════════════════════════════════════════════
# I/O
# ═════════════════════════════════════════════════════════════════════════════
def read_processed_h5(path: str, d_min: float = 0.0, d_max: Optional[float] = None) -> Dict[str, Any]:
    """Read a processed_<sample>.h5 (schema written by his save_processed_h5).

    Root attrs = experiment params; root datasets `d`, `t2` (and `mask`); one group
    `scanN` per pattern with dataset `y`; pandas table at key `table` (has `TC`,
    `t`, ...). Same d-window clamp as his reader, *without* its `processed_` filename
    sys.exit, its per-scan CSV dump, or the dmin/dmax mix-up at :232.
    """
    import h5py
    import pandas as pd
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"no such HDF5 file: {p}")
    params: Dict[str, Any] = {}
    with h5py.File(p, "r") as g:
        for k, v in g.attrs.items():
            if isinstance(v, bytes):
                v = v.decode("utf-8", "replace")
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except Exception:  # noqa: BLE001
                    pass
            params[k] = v.item() if isinstance(v, np.generic) else v
        if "d" not in g:
            raise ValueError(f"{p.name} has no root dataset 'd' — not a processed series "
                             "HDF5 (expected the processed_<sample>.h5 layout)")
        d = g["d"][:]
        lo = max(float(d_min or 0), float(np.nanmin(d)))
        hi = min(float(d_max) if d_max else np.inf, float(np.nanmax(d)))
        keep = (d >= lo) & (d <= hi)
        t2 = g["t2"][:][keep] if "t2" in g else None
        rows, i = [], 0
        while f"scan{i}" in g:
            rows.append(g[f"scan{i}"]["y"][:][keep])
            i += 1
    if not rows:
        raise ValueError(f"{p.name} contains no scanN groups")
    try:
        table = pd.read_hdf(p, key="table")
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"could not read the pandas 'table' key from {p.name}: {e}")
    X = np.vstack(rows).astype(float)
    if len(table) != X.shape[0]:
        raise ValueError(f"table has {len(table)} rows but {X.shape[0]} scans")
    name = p.stem[len("processed_"):] if p.stem.startswith("processed_") else p.stem
    return {"path": str(p), "name": name, "dir": str(p.parent), "params": params,
            "d": d[keep], "t2": t2, "X": X, "table": table.reset_index(drop=True),
            "d_window": [lo, hi]}


def _temperature(table) -> np.ndarray:
    for c in ("TC", "T", "temperature"):
        if c in table.columns:
            return table[c].to_numpy(dtype=float)
    raise ValueError("table has no temperature column (looked for TC, T, temperature)")


def _frames(n: int, begin: Optional[int], end: Optional[int]):
    b = 0 if begin is None else int(begin)
    e = n if end is None or int(end) > n else int(end)
    if not 0 <= b < e:
        raise ValueError(f"empty scan window begin={begin} end={end} for {n} scans")
    return b, e


def _out_dir(arg: Optional[str], src: Dict[str, Any], sub: str) -> Path:
    o = Path(arg).expanduser() if arg else Path(src["dir"]) / "apexa_synthesis" / sub
    o.mkdir(parents=True, exist_ok=True)
    return o


# ═════════════════════════════════════════════════════════════════════════════
# Subcommands
# ═════════════════════════════════════════════════════════════════════════════
def cmd_inspect(a) -> Dict[str, Any]:
    s = read_processed_h5(a.h5, a.d_min, a.d_max)
    T = _temperature(s["table"])
    st = quick_stats(s["d"], s["X"])
    out_dir = _out_dir(a.output_dir, s, "inspect")
    import pandas as pd
    df = pd.DataFrame({"scan": np.arange(len(T)), "TC": T,
                       "total_counts": st["total_counts"], "n_peaks": st["n_peaks"]})
    csv = out_dir / f"quicklook_{s['name']}.csv"
    df.to_csv(csv, index=False)
    keep_params = {k: v for k, v in s["params"].items()
                   if isinstance(v, (int, float, str)) and k not in ("dir",)}
    return {
        "status": "success", "tool": "synth_inspect_series", "sample": s["name"],
        "h5": s["path"], "n_scans": int(s["X"].shape[0]), "n_points": int(s["X"].shape[1]),
        "d_window_A": [round(v, 3) for v in s["d_window"]], "T_range_C": [round(float(np.nanmin(T)), 1), round(float(np.nanmax(T)), 1)],
        "table_columns": list(map(str, s["table"].columns)), "params": keep_params,
        "TC": T, "total_counts": st["total_counts"], "n_peaks": st["n_peaks"],
        "peak_method": st["peak_method"], "quicklook_csv": str(csv),
        "title": f"{s['name']} — quick look vs T",
        "plotly": {"data": [
            {"type": "scatter", "mode": "lines", "name": "Σ counts", "x": T, "y": st["total_counts"]},
            {"type": "scatter", "mode": "markers", "name": "peaks", "x": T, "y": st["n_peaks"],
             "yaxis": "y2"}],
            "layout": {"xaxis": {"title": "T (°C)"}, "yaxis": {"title": "total counts"},
                       "yaxis2": {"title": "number of peaks", "overlaying": "y", "side": "right"}}},
        "note": "Model-free: a drop in counts with few peaks = amorphous/transforming; "
                "a rise in peak count = crystallization. Use it to choose the fit window "
                "(begin/end) before synth_fit_series.",
    }


def cmd_pca(a) -> Dict[str, Any]:
    s = read_processed_h5(a.h5, a.d_min, a.d_max)
    T = _temperature(s["table"])
    b, e = _frames(len(T), a.begin, a.end)
    X = s["X"][b:e]
    ymax = X.max()
    keep = X.max(axis=1) > a.accept * ymax       # massage_map :373-377
    U, S, VT = np.linalg.svd(X[keep], full_matrices=False)
    n = max(1, min(a.n_pcs, len(S)))
    scores = np.full((len(T), n), np.nan)
    frames = np.arange(b, e)[keep]
    sc = U[:, :n] * S[:n]
    for k in range(n):
        scores[frames, k] = smart_norm(sc[:, k])
    out_dir = _out_dir(a.output_dir, s, "pca")
    tab = s["table"].copy()
    for k in range(n):
        tab[f"PC{k+1}"] = scores[:, k]
    csv = out_dir / f"SVD_table_{s['name']}.csv"
    tab.to_csv(csv, index=False)
    ev = (S ** 2) / np.sum(S ** 2)
    return {
        "status": "success", "tool": "synth_pca_map", "sample": s["name"],
        "window": [b, e], "accepted_scans": int(keep.sum()), "rejected_scans": int((~keep).sum()),
        "explained_variance": ev[:n], "TC": T, "scores": scores.T, "svd_table_csv": str(csv),
        "title": f"{s['name']} — principal components vs T",
        "plotly": {"data": [{"type": "scatter", "mode": "lines+markers", "name": f"PC{k+1}",
                             "x": T, "y": scores[:, k]} for k in range(n)],
                   "layout": {"xaxis": {"title": "T (°C)"},
                              "yaxis": {"title": "normalized score"}}},
        "note": "Same normalisation as his massage_map (each PC divided by its largest-|value| "
                "score). A kink or sign change in PC2 marks where the pattern changes character.",
    }


def _cif_shim(cif_dir: Path, phases: List[str], tmp: Path) -> Dict[str, str]:
    """`Gemmi.load_phases` opens `<dir>/<phase>.CIF` (uppercase, flat). Resolve each
    phase case-insensitively and recursively under cif_dir; symlink it in."""
    found: Dict[str, str] = {}
    cands = [p for p in cif_dir.rglob("*") if p.suffix.lower() == ".cif" and p.is_file()]
    for ph in phases:
        hits = sorted([c for c in cands if c.stem.lower() == ph.lower()],
                      key=lambda c: (len(c.relative_to(cif_dir).parts), str(c)))
        if not hits:
            raise FileNotFoundError(
                f"no CIF for phase '{ph}' under {cif_dir} (searched recursively, "
                f"case-insensitive). Available: {sorted({c.stem for c in cands})[:30]}")
        (tmp / f"{ph}.CIF").symlink_to(hits[0].resolve())
        found[ph] = str(hits[0])
    return found


def _import_gemmi_engine():
    code = os.environ.get("APEXA_SYNTH_CODE", "")
    if not code or not (Path(code) / "XRD_gemmi.py").is_file():
        raise ImportError("APEXA_SYNTH_CODE must point at the directory holding the "
                          f"collaborator's XRD_gemmi.py (got {code!r})")
    sys.path.insert(0, code)
    import XRD_gemmi  # noqa: E402  — his module, unmodified
    return XRD_gemmi


def constraint_candidates(cif_dir: Path, phases: Sequence[str]) -> List[Dict[str, Any]]:
    """Constraints JSONs lying beside the CIFs that cover any of `phases`.

    A constraints file is a fit_map_LM-style JSON: "Phase-N" names plus aN_0/aN_1/aN_2
    lattice coefficients. The calibration folders ship one (cooling.json); a fit that
    used the folder's CIFs but not its constraints refines those lattices freely, which
    on 6-BM sam01 let the NaFePO4 cell drift 4–11 % over 120 K."""
    out = []
    try:
        files = sorted(Path(cif_dir).glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        named = {k: v for k, v in d.items() if str(k).startswith("Phase-")}
        cov = [v for k, v in named.items() if v in phases and f"a{k[6:]}_0" in d]
        if cov:
            out.append({"file": str(f), "phases": cov})
    return out


def cmd_fit(a) -> Dict[str, Any]:
    import copy
    import pandas as pd
    s = read_processed_h5(a.h5, a.d_min, a.d_max)
    T = _temperature(s["table"])
    b, e = _frames(len(T), a.begin, a.end)
    phases = [p.strip() for p in a.phases.split(",") if p.strip()]
    abc = [float(v) for v in a.abc_scale.split(",")] if a.abc_scale else None
    if abc is not None and len(abc) != len(phases):
        raise ValueError(f"abc_scale has {len(abc)} values for {len(phases)} phases")
    cif_dir = Path(a.cif_dir).expanduser() if a.cif_dir else Path(s["dir"])
    out_dir = _out_dir(a.output_dir, s, "fit")
    G = _import_gemmi_engine()

    with tempfile.TemporaryDirectory(prefix="apexa_synth_") as td:
        tmp = Path(td)
        cif_map = _cif_shim(cif_dir, phases, tmp)
        cstem, cinfo = None, None
        if a.constraints:
            cp = Path(a.constraints).expanduser()
            if not cp.is_file():
                cp = cif_dir / (a.constraints if a.constraints.endswith(".json") else a.constraints + ".json")
            if not cp.is_file():
                raise FileNotFoundError(f"constraints JSON not found: {a.constraints}")
            cstem = "apexa_constraints"
            (tmp / f"{cstem}.json").symlink_to(cp.resolve())
            cinfo = {"file": str(cp), "phases": [v for k, v in json.load(open(cp)).items()
                                                  if str(k).startswith("Phase-")]}

        gm = G.Gemmi()                              # load_phases_gemmi :1467-1475
        gm.dir, gm.verbose = str(tmp), 1
        gm.sample = s["name"]
        gm.l = float(s["params"].get("lambda", gm.l))
        gm.trace = {"d": s["d"], "t2": s["t2"], "y": None}
        if not gm.load_phases(phases, abc_scale=abc):
            raise RuntimeError("Gemmi.load_phases failed (see stderr)")
        if len(gm.phases) != len(phases):
            dropped = sorted(set(phases) - set(gm.phases))
            raise RuntimeError(f"phases {dropped} have no reflections in the d-window "
                               f"{s['d_window']} Å — widen d_min/d_max or drop them")
        seed_cells = copy.deepcopy(gm.cs)

        Xw = s["X"][b:e]                             # gemmi_RR_map :1008-1016
        _, _, VT = np.linalg.svd(Xw, full_matrices=False)
        gm.trace["y"] = np.abs(VT[0, :])
        seed = gm.fit_pattern_LM(keep=False, SD=a.sd, sigma=a.sigma)
        pc1_cells = copy.deepcopy(gm.cs)
        gm.cs_ = copy.deepcopy(gm.cs)

        r, rt = gm.fit_map_LM(Xw, T[b:e], eps=a.eps, constraints=cstem,
                              sigma=a.sigma, SD=a.sd)
        Yc = np.asarray(gm.map["ycalc"])
        comps = np.asarray(gm.map["phases"])
        scales = np.asarray(gm.map["scales"])
        pinfo = list(gm.pinfo)
        lattice = list(gm.lattice)
        frozen = []
        if cstem:
            C = json.load(open(tmp / f"{cstem}.json"))
            names = [v for k, v in C.items() if str(k).startswith("Phase-")]
            for i, ph in enumerate(gm.phases):
                if ph in names:
                    frozen.append(ph)

    # ── transparency: what the fit actually did ────────────────────────────
    rm = residual_metrics(Xw, Yc)
    at_bounds = []
    for i, ph in enumerate(phases):
        for k in lattice:
            key0 = f"{k}{i+1}_0"
            if key0 not in r:
                continue
            u = pc1_cells[i][k]
            lo, hi = (1 - a.eps) * u, (1 + a.eps) * u
            v = r[key0]
            if ph not in frozen and min(v - lo, hi - v) < 1e-3 * (hi - lo):
                at_bounds.append({"name": key0, "phase": ph, "value": v, "lo": lo, "hi": hi})
        sg = r.get(f"sigma{i+1}")
        if sg is not None and min(sg - a.sigma / 10, a.sigma * 10 - sg) < 1e-3 * a.sigma * 9.9:
            at_bounds.append({"name": f"sigma{i+1}", "phase": ph, "value": sg,
                              "lo": a.sigma / 10, "hi": a.sigma * 10})
    absent = {ph: [int(b + j) for j in np.flatnonzero(scales[:, i] <= 0)]
              for i, ph in enumerate(phases)}

    tab = s["table"].copy()
    for j, q in enumerate(rt):
        for k, v in q.items():
            if k == "TC":
                continue
            tab.loc[b + j, k] = v
    tab.loc[b:e - 1, "Rp"] = rm["Rp"]
    tab_csv = out_dir / f"fit_series_table_{s['name']}.csv"
    tab.to_csv(tab_csv, index=False)
    js = out_dir / f"fit_series_{s['name']}.json"
    json.dump(_clean(r), open(js, "w"), indent=2)
    npz = out_dir / f"fit_arrays_{s['name']}.npz"
    np.savez_compressed(npz, d=s["d"], X=Xw, ycalc=Yc, phases=comps, scales=scales,
                        TC=T[b:e], scan=np.arange(b, e), phase_names=np.array(phases))

    weights = {ph: [q.get(f"weight{i+1}") for q in rt] for i, ph in enumerate(phases)}
    worst = int(b + np.argmax(rm["Rp"]))
    unused = [] if a.constraints else constraint_candidates(cif_dir, phases)
    notes = [f"NO lattice constraints passed, but {Path(u['file']).name} beside the CIFs "
             f"constrains {', '.join(u['phases'])}: those lattices were refined freely. "
             f"Re-fit with constraints='{u['file']}' unless refining them is deliberate."
             for u in unused]
    manifest = {
        "status": "success", "tool": "synth_fit_series", "sample": s["name"],
        "h5": s["path"], "engine": "XRD_gemmi.Gemmi.fit_map_LM (I. A. Shkrob, unmodified)",
        "engine_path": str(Path(G.__file__).resolve()),
        "recipe": {"phases": phases, "abc_scale_permil": abc, "d_window_A": s["d_window"],
                   "window": [b, e], "sigma_A": a.sigma, "SD": a.sd, "eps": a.eps,
                   "constraints": cinfo, "wavelength_A": gm.l, "cif_files": cif_map},
        "model": "lattice p = p0 + p1·z + p2·z², z = T/<T> − 1; peak width shared per phase; "
                 "per-scan phase scales by NNLS; volume fraction = scale·V / Σ scale·V",
        "reduced_chi2": r.get("reduced chi^2"), "T_mean_C": r.get("<T>, C"),
        "global_params": r, "TC": T[b:e], "scans": list(range(b, e)), "weights": weights,
        "transparency": {
            "pc1_seed_fit": {"reduced_chi2": seed.get("reduced chi^2"),
                             "weights": {ph: seed.get(f"weight{i+1}") for i, ph in enumerate(phases)},
                             "note": "Cells seeded by fitting |VT[0]| (the first SVD loading) "
                                     "before the global map fit, as in his gemmi_RR_map."},
            "seed_cells_after_abc_scale": seed_cells, "cells_after_pc1_seed": pc1_cells,
            "per_scan_Rp": rm["Rp"], "per_scan_rms": rm["rms"], "worst_scan": worst,
            "params_at_bounds": at_bounds,
            "constraint_frozen_phases": frozen,
            "unused_constraints": unused,
            "phase_zero_scale_scans": {k: v for k, v in absent.items() if v},
        },
        "notes": notes,
        "outputs": {"table_csv": str(tab_csv), "global_json": str(js), "arrays_npz": str(npz)},
        "title": f"{s['name']} — phase fractions vs T (gemmi map fit)",
        "plotly": {"data": [{"type": "scatter", "mode": "lines+markers", "name": ph,
                             "x": T[b:e], "y": weights[ph]} for ph in phases],
                   "layout": {"xaxis": {"title": "T (°C)"},
                              "yaxis": {"title": "volume fraction", "range": [0, 1.05]}}},
    }
    json.dump(_clean(manifest), open(out_dir / "apexa_synthesis_manifest.json", "w"), indent=1)
    manifest["outputs"]["manifest"] = str(out_dir / "apexa_synthesis_manifest.json")
    return manifest


def _load_table(path: str):
    import pandas as pd
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"no such table: {p}")
    return pd.read_csv(p)


def cmd_recommend(a) -> Dict[str, Any]:
    notes = []
    if a.grid:
        notes.append(f"fixed step grid of {a.grid} points (his code quantises to "
                     "dmax/(n_scans-1) — XRD_control.py:202)")
    if a.signal == "pca":
        s = read_processed_h5(a.h5, a.d_min, a.d_max)
        T = _temperature(s["table"])
        b, e = _frames(len(T), a.begin, a.end)
        xs = T[b:e]
        res = replay_control(s["X"][b:e], xs, box=a.box, change=a.change,
                             dmin=a.dmin, dmax=a.dmax, grid=a.grid, n_pcs=2)
        src = {"h5": s["path"], "d_window_A": s["d_window"], "window": [b, e]}
        sample = s["name"]
    else:
        tab = _load_table(a.table)
        cols = [c for c in tab.columns if c.startswith("weight")]
        if not cols:
            raise ValueError("signal='fractions' needs weightN columns (a synth_fit_series table)")
        sub = tab.dropna(subset=cols)
        xs = sub["TC"].to_numpy(float)
        res = replay_control(None, xs, box=a.box, change=a.change, dmin=a.dmin,
                             dmax=a.dmax, grid=a.grid, scores_full=sub[cols].to_numpy(float))
        notes.append("signal='fractions' is an APEXA extension: his control step runs on "
                     "SVD scores; here it runs on fitted phase fractions directly")
        src = {"table": a.table, "columns": cols}
        sample = Path(a.table).stem
    if res.get("too_short"):
        return {"status": "error", "tool": "synth_recommend_step",
                "error": f"need at least box={a.box} scans, have {res['nt']}"}
    last = res["last"]
    rec = res["steps"][-1]
    near_min = rec <= a.dmin + 1e-9
    near_max = rec >= a.dmax - 1e-9
    why = ("pattern is changing fast — hold small steps" if near_min else
           "pattern is quiet over the look-ahead — stride at the maximum step" if near_max else
           "change expected within the look-ahead — moderate step")
    out = {
        "status": "success", "tool": "synth_recommend_step", "mode": "advisory",
        "actuated": False, "sample": sample, "signal": a.signal, "source": src,
        "params": {"box": a.box, "change_percent": a.change, "dmin": a.dmin, "dmax": a.dmax,
                   "degree": 2, "grid": a.grid or "faithful (n = scans so far)"},
        "current_T_C": last["x_now"], "recommended_dT_C": rec,
        "recommended_next_T_C": last["x_next"], "rationale": why,
        "method": "Shkrob control_step_box: quadratic extrapolation of the last `box` PC "
                  "trajectories; step = first look-ahead ΔT where mean |Δscore|/σ ≥ change%; "
                  "clamped to [dmin, dmax].",
        "fidelity_notes": notes or ["faithful port — reproduces his SVD_control_table 'TC step'"],
        "note": "Advisory only — nothing was actuated. APEXA has no furnace/gas channel; the "
                "operator applies the step.",
    }
    # Saved beside the series so synth_report finds it without being handed a path:
    # in a conversation nothing else would write it, and the report lost its plate.
    save_dir = (Path(a.output_dir).expanduser() if a.output_dir else
                Path(src["h5"]).parent / "apexa_synthesis" if a.signal == "pca" else
                Path(a.table).expanduser().parent)
    save_dir.mkdir(parents=True, exist_ok=True)
    saved = save_dir / f"recommend_{sample}.json"
    json.dump(_clean(dict(out, replay={"TC": xs, "steps": res["steps"]})), open(saved, "w"))
    out["saved_json"] = str(saved)
    if a.replay:
        out["replay"] = {"TC": xs, "steps": res["steps"]}
        out["title"] = f"{sample} — recommended ΔT replay"
        out["plotly"] = {"data": [{"type": "scatter", "mode": "markers", "name": "suggested ΔT",
                                   "x": xs, "y": res["steps"]}],
                         "layout": {"xaxis": {"title": "T (°C)"},
                                    "yaxis": {"title": "suggested ΔT (°C)",
                                              "range": [0, a.dmax * 1.05]}}}
        out["replay_csv"] = None
        if a.output_dir:
            import pandas as pd
            o = Path(a.output_dir).expanduser()
            o.mkdir(parents=True, exist_ok=True)
            f = o / f"control_replay_{sample}.csv"
            pd.DataFrame({"TC": xs, "TC_step": res["steps"]}).to_csv(f, index=False)
            out["replay_csv"] = str(f)
    return out


def cmd_kinetics(a) -> Dict[str, Any]:
    tab = _load_table(a.table)
    col = a.phase_col
    if col not in tab.columns:
        # allow a phase *name*: map via formulaN? the fit manifest names phases by order
        raise ValueError(f"column {col!r} not in table; weight columns: "
                         f"{[c for c in tab.columns if c.startswith('weight')]}")
    sub = tab.dropna(subset=[col])
    if a.T_col not in sub.columns or (a.model == "time" and a.t_col not in sub.columns):
        raise ValueError(f"table needs '{a.T_col}'" + (f" and '{a.t_col}'" if a.model == "time" else "")
                         + " columns")
    if a.T_min is not None:
        sub = sub[sub[a.T_col] >= a.T_min]
    def amount(c):
        v = sub[c].astype(float)
        if a.basis == "molar":
            # his CommonAlpha: x = Z·weight/volume (formula units per unit cell volume)
            k = c[len("weight"):]
            need = [f"Z{k}", f"volume{k}"]
            if not all(n in sub.columns for n in need):
                raise ValueError(f"basis='molar' needs columns {need}")
            v = v * sub[f"Z{k}"].astype(float) / sub[f"volume{k}"].astype(float)
        return v

    y = amount(col)
    parent = None
    if a.parent_col:
        if a.model != "shkrob":
            raise ValueError("parent_column is only defined for model='shkrob'")
        if a.parent_col not in sub.columns:
            raise ValueError(f"parent column {a.parent_col!r} not in table")
        parent = amount(a.parent_col).to_numpy()
    n_norm = a.n_norm if a.n_norm is not None else (1 if a.model == "shkrob" else 3)
    res = jmak_fit(sub[a.t_col] if a.t_col in sub.columns else sub[a.T_col], sub[a.T_col], y,
                   direction=a.direction, n_fixed=a.n_fixed, n_norm=n_norm, model=a.model,
                   parent=parent, parent_yield=a.parent_yield)
    formula = ("α = exp(−[∫ from T₀ to T of A·exp(−Ea/RT′) dT′]ⁿ) — the collaborator's Igor "
               "form (fit_alpha, recovered from crystals.pxp), fitted to convergence"
               if a.model == "shkrob" else
               "α = exp(−Θⁿ), Θ = ∫k(T(t))dt along the measured ramp, "
               "k = k_ref·exp(−Ea/R·(1/T − 1/T_ref)) (APEXA's time-integral variant)")
    res.update({"tool": "synth_fit_kinetics", "table": a.table, "phase_col": col,
                "direction": a.direction, "basis": a.basis, "T_min": a.T_min,
                "parent_col": a.parent_col,
                "formula": formula})
    if res.get("status") == "success":
        saved = Path(a.table).expanduser().parent / f"kinetics_{col}.json"
        json.dump(_clean(res), open(saved, "w"))        # synth_report picks this up
        res["saved_json"] = str(saved)
        res["title"] = f"Avrami fit — {col}"
        res["plotly"] = {"data": [
            {"type": "scatter", "mode": "markers", "name": "α (data)", "x": res["T_C"], "y": res["alpha"]},
            {"type": "scatter", "mode": "lines", "name": "JMAK fit", "x": res["T_C"], "y": res["alpha_fit"]}],
            "layout": {"xaxis": {"title": "T (°C)"}, "yaxis": {"title": "normalized fraction α"}}}
    return res


# ═════════════════════════════════════════════════════════════════════════════
# Live endpoint monitoring (shadow mode) and the furnace interface
# ═════════════════════════════════════════════════════════════════════════════
class EndpointRule:
    """Deterministic endpoint decision for adaptive calcination (F. Wang's Phase I rule,
    applied to ABSOLUTE amounts).

    The NFPP *fraction* falls right after crystallization begins because Na₂FeP₂O₇
    grows faster, while the NFPP *amount* keeps rising for another ~120–140 °C
    (Sample14/16, 6-BM 2026). A fraction trigger therefore stops the run near the start
    of growth. This rule watches the absolute target amount (refined scale × cell
    volume, normalised by the incident-beam monitor when one is given).

    endpoint when ALL hold, for `persist` consecutive valid scans:
      * the fit is valid (per-scan Rp ≤ rp_max; amorphous data never decides),
      * the scan temperature is inside the calibrated range (unless allowed),
      * target amount < (1 − drop) × its running maximum
        (`criterion="decline"`), or ≥ target_abs (`criterion="reached"`).
    A separate impurity guard fires if any listed phase's fraction exceeds its limit
    for `persist` scans. Nothing here actuates; it only returns a decision + reason.
    """

    def __init__(self, target: int = 0, criterion: str = "decline", drop: float = 0.05,
                 target_abs: Optional[float] = None, persist: int = 2, rp_max: float = 0.6,
                 impurity_limits: Optional[Dict[int, float]] = None,
                 T_range: Optional[Sequence[float]] = None, allow_extrapolation: bool = False):
        if criterion not in ("decline", "reached"):
            raise ValueError("criterion must be 'decline' or 'reached'")
        if criterion == "reached" and target_abs is None:
            raise ValueError("criterion='reached' needs target_abs")
        self.target, self.criterion, self.drop = target, criterion, drop
        self.target_abs, self.persist, self.rp_max = target_abs, max(1, persist), rp_max
        self.impurity_limits = impurity_limits or {}
        self.T_range, self.allow_extrapolation = T_range, allow_extrapolation
        self.best: Optional[float] = None
        self.count = 0
        self.imp_count = 0

    def update(self, amounts: Sequence[float], rp: float, T: float) -> Dict[str, Any]:
        a = np.asarray(amounts, float)
        out: Dict[str, Any] = {"endpoint": False, "valid": True}
        if not np.all(np.isfinite(a)) or a.sum() <= 0 or not np.isfinite(rp) or rp > self.rp_max:
            self.count = self.imp_count = 0
            out.update(valid=False, reason=f"no valid crystalline fit (Rp {rp:.2f} > {self.rp_max})")
            return out
        if self.T_range and not self.allow_extrapolation and not (
                self.T_range[0] - 10 <= T <= self.T_range[1] + 10):
            self.count = self.imp_count = 0
            out.update(valid=False, reason=f"T={T:.0f} °C outside calibrated range "
                       f"{self.T_range[0]:.0f}–{self.T_range[1]:.0f} °C; re-calibrate first")
            return out
        x = float(a[self.target])
        frac = a / a.sum()
        self.best = x if self.best is None else max(self.best, x)
        if self.criterion == "decline":
            met = x < (1 - self.drop) * self.best
            why = f"target {x:.4g} vs running max {self.best:.4g} (drop threshold {100*self.drop:.0f}%)"
        else:
            met = x >= self.target_abs
            why = f"target {x:.4g} vs required {self.target_abs:.4g}"
        self.count = self.count + 1 if met else 0
        bad = [j for j, lim in self.impurity_limits.items() if frac[j] > lim]
        self.imp_count = self.imp_count + 1 if bad else 0
        out.update(target_amount=x, target_max=self.best, fractions=frac.tolist(),
                   criterion_met=met, persistence=f"{self.count}/{self.persist}")
        if self.imp_count >= self.persist:
            out.update(endpoint=True, trigger="impurity_limit",
                       reason=f"impurity phase(s) {bad} above limit for {self.imp_count} scans")
        elif self.count >= self.persist:
            out.update(endpoint=True, trigger=self.criterion,
                       reason=f"{why}; persisted {self.count} scans")
        else:
            out["reason"] = why
        return out


def load_calibration(fit_dir: str) -> Dict[str, Any]:
    """A synth_fit_series output directory → the T-dependent lattice model + its T range."""
    d = Path(fit_dir).expanduser()
    man = json.loads((d / "apexa_synthesis_manifest.json").read_text())
    return {"params": man["global_params"], "phases": man["recipe"]["phases"],
            "abc_scale": man["recipe"].get("abc_scale_permil"),
            "cif_files": man["recipe"].get("cif_files", {}),
            "d_window": man["recipe"]["d_window_A"],
            "T_range": [float(min(man["TC"])), float(max(man["TC"]))], "fit_dir": str(d)}


def make_live_estimator(cal: Dict[str, Any], d: np.ndarray):
    """Per-scan phase amounts in ~ms: lattice from the calibrated T-model, scales by NNLS.

    Fitting each scan freely is fast too but drifts (cells and widths wander; up to 0.2
    in fraction on Sample16). Fixing the cell model and solving only the scales matched
    the full global fit to ≤0.06 when calibrated on a DIFFERENT sample.
    """
    import contextlib
    import io
    import lmfit
    G = _import_gemmi_engine()
    P = lmfit.Parameters()
    for k, v in cal["params"].items():
        if isinstance(v, (int, float)) and k not in ("reduced chi^2", "<T>, C"):
            P.add(k, value=float(v))
    td = Path(tempfile.mkdtemp(prefix="apexa_live_"))
    missing = [ph for ph in cal["phases"] if not Path(cal["cif_files"].get(ph, "")).is_file()]
    for ph in cal["phases"]:
        if ph not in missing:
            (td / f"{ph}.CIF").symlink_to(Path(cal["cif_files"][ph]).resolve())
    if missing:
        # a calibration copied to another host: the recorded absolute CIF paths are gone,
        # so look for the CIFs inside (or beside) the calibration folder instead
        fit_dir = Path(cal["fit_dir"])
        for root in (fit_dir, fit_dir.parent):
            try:
                _cif_shim(root, missing, td)
                break
            except FileNotFoundError:
                continue
        else:
            raise FileNotFoundError(f"CIFs for {missing} not found at their recorded paths or "
                                    f"in {fit_dir}; copy them into the calibration folder")
    gm = G.Gemmi(); gm.dir = str(td); gm.verbose = 0; gm.trace = {"d": d, "y": None}
    gm.SD = any(k.startswith("zeta") for k in cal["params"])
    with contextlib.redirect_stdout(io.StringIO()):
        if not gm.load_phases(cal["phases"], abc_scale=cal["abc_scale"]):
            raise RuntimeError("could not load the calibration's CIF files")
    Tm = float(cal["params"]["<T>, C"])

    def estimate(y: np.ndarray, T: float):
        z = np.array([T / Tm - 1.0])
        yc, _, sc = gm.map_calc_LM(d, y[None, :], z, P)
        gm.calc_cells(0, z, P)
        vol = []
        for j in range(len(cal["phases"])):
            c = gm.cs[j]
            gm.sts[j].cell.set(c["a"], c["b"], c["c"], c["alpha"], c["beta"], c["gamma"])
            vol.append(gm.sts[j].cell.volume)
        rp = float(np.sqrt(np.sum((y - yc[0]) ** 2) / max(np.sum(y ** 2), 1e-30)))
        return sc[0] * np.asarray(vol), rp
    return estimate


def _atomic_json(path: Path, obj: Dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(_clean(obj), cls=_Enc, indent=1))
    tmp.replace(path)


def _furnace_read(prefix: str, timeout: float = 2.0) -> Dict[str, Any]:
    """Read the linkam3 (kmpeters/linkam3, Linkam T96) PVs. Never writes."""
    from caproto.sync.client import read
    out: Dict[str, Any] = {"prefix": prefix}
    for key, pv in (("temp_C", "TEMP"), ("setpoint_C", "SETPOINT"), ("ramp_C_per_min", "RAMPRATE"),
                    ("power_pct", "POWER"), ("heating", "STARTHEAT"), ("status", "STATUS"),
                    ("controller_error", "CTRLLR:ERR")):
        try:
            v = read(prefix + pv, timeout=timeout).data
            v = v[0] if len(v) == 1 else v
            out[key] = v.decode(errors="replace").strip("\x00 ") if isinstance(v, bytes) else (
                v.item() if hasattr(v, "item") else v)
        except Exception as e:  # noqa: BLE001
            out[key] = None
            out.setdefault("unreadable", []).append(f"{pv}: {type(e).__name__}")
    return out


def objective_weights(phases: Sequence[str], target: str,
                      spec: str = "") -> Dict[str, float]:
    """Weights for J = Σ w_i·f_i over crystalline weight fractions f_i.

    Default (the Phase I plan, Feng Wang): +1 for the target phase, −1 for every other
    phase (λ₁ = λ₂ = 1). `spec` overrides per phase: "NFPP:1,NaFePO4:-1,Na2FeP2O7:-0.5";
    phases not named keep the default.
    """
    w = {ph: (1.0 if ph == target else -1.0) for ph in phases}
    for item in filter(None, (x.strip() for x in (spec or "").split(","))):
        name, _, val = item.partition(":")
        if name not in w:
            raise ValueError(f"objective phase {name!r} not in {list(phases)}")
        w[name] = float(val)
    return w


def objective_score(fractions: Optional[Sequence[float]], phases: Sequence[str],
                    weights: Dict[str, float]) -> Optional[float]:
    """J(t) = w_NFPP − λ₁·w_NaFePO₄ − λ₂·w_Na₂FeP₂O₇ (Phase I plan §5), or None."""
    if fractions is None or len(fractions) != len(phases):
        return None
    f = np.asarray(fractions, dtype=float)
    if not np.all(np.isfinite(f)):
        return None
    return float(sum(weights[ph] * fi for ph, fi in zip(phases, f)))


def cmd_live(a) -> Dict[str, Any]:
    """Shadow-mode watcher: analyse each new scan, log the endpoint decision, never actuate."""
    run = Path(a.run_dir).expanduser()
    run.mkdir(parents=True, exist_ok=True)
    cal = load_calibration(a.calibration)
    P0, P1, P2, tth = a.p0, a.p1, a.p2, a.two_theta
    T0, T1, T2 = a.t_cal if a.t_cal else (0.0, 1.0, 0.0)
    dlo, dhi = cal["d_window"]
    impurity = {int(k): float(v) for k, v in (s.split(":") for s in (a.impurity_limits or "").split(",") if s)}
    target = cal["phases"].index(a.target_phase) if a.target_phase in cal["phases"] else 0
    rule = EndpointRule(target=target, criterion=a.criterion, drop=a.drop, target_abs=a.target_abs,
                        persist=a.persist, rp_max=a.rp_max, impurity_limits=impurity,
                        T_range=cal["T_range"], allow_extrapolation=a.allow_extrapolation)
    weights = objective_weights(cal["phases"], cal["phases"][target], a.objective)
    hold_t0: Dict[str, Any] = {"t_epoch": None}
    best_j: Dict[str, Any] = {"J": None}
    from pybaselines.spline import pspline_asls
    log = run / "decisions.jsonl"
    status = run / "status.json"
    stop = run / "STOP"
    seen: set = set()
    est = None
    mask = d = None
    started = time.time()
    first = {"endpoint_scan": None}
    state: Dict[str, Any] = {"status": "running", "mode": "shadow (no actuation)", "pid": os.getpid(),
                             "calibration": cal["fit_dir"], "calibrated_T_range_C": cal["T_range"],
                             "phases": cal["phases"], "target_phase": cal["phases"][target],
                             "criterion": a.criterion, "watch": a.xy, "scans_processed": 0,
                             "endpoint": None, "last": None, "started": started,
                             "objective": {"J": " + ".join(f"{v:+g}·w[{k}]" for k, v in weights.items()),
                                           "weights": weights, "use": "reported, not a trigger",
                                           "fractions": "crystalline-only weight fractions"},
                             "hold_T_C": a.hold_T, "hold_band_C": a.hold_band,
                             "hold_t0": None, "best_J": None}
    _atomic_json(status, state)
    while True:
        if stop.exists():
            state["status"] = "stopped"
            break
        if a.max_runtime and time.time() - started > a.max_runtime:
            state["status"] = "max_runtime_reached"
            break
        paths: List[Path] = []
        for src in a.xy:
            s = Path(src).expanduser()
            paths += sorted(s.glob("*.xy")) if s.is_dir() else ([s] if s.exists() else [])
        raw = [r for p in paths for r in parse_xy(str(p), a.column)]
        if raw:
            nmode = max({len(r["counts"]) for r in raw}, key=lambda n: sum(len(r["counts"]) == n for r in raw))
            raw = [r for r in raw if len(r["counts"]) == nmode]      # drops a half-written scan
        new = []
        for r in raw:
            m = _scan_meta(r["command"], r["header"])
            if m["tXRD"] not in seen:
                new.append((m, r))
        new.sort(key=lambda t: t[0]["tXRD"])
        if a.replay_limit:
            new = new[: a.replay_limit]
        for m, r in new:
            seen.add(m["tXRD"])
            if d is None:
                d_full = edxrd_d_axis(len(r["counts"]), P0, P1, P2, tth)
                mask = (d_full >= dlo) & (d_full <= dhi)
                d = d_full[mask]
                est = make_live_estimator(cal, d)
            t0 = time.time()
            y_ = r["counts"][mask].astype(float)
            y = y_ - pspline_asls(y_, lam=1e4, p=0.005, max_iter=100)[0]
            tf = m["motor"].get("tiltx", float("nan"))
            if a.temperature_log:
                mid = m["tXRD"] + (m["dwell"] / 2 if np.isfinite(m["dwell"]) else 0.0)
                try:
                    tf = float(temperature_from_log(a.temperature_log, [mid],
                                                    a.temperature_column)["T"][0])
                except (OSError, ValueError):
                    tf = float("nan")            # log missing or not yet covering this scan
            T = T0 + T1 * tf + T2 * tf ** 2
            ic = m["motor"].get("I1", float("nan"))
            amt, rp = est(y, T)
            if a.normalize_ic and np.isfinite(ic) and ic > 0:
                amt = amt / ic
            dec = rule.update(amt, rp, T)
            ev = {"scan_time": m["tstamp"], "t_epoch": m["tXRD"], "T_sample_C": T, "T_furnace_C": tf,
                  "I1": ic, "amounts": amt.tolist(), "Rp": rp, "analysis_s": time.time() - t0,
                  "logged_after_scan_s": time.time() - m["tXRD"], **dec}
            J = objective_score(dec.get("fractions"), cal["phases"], weights)
            ev["J"] = J
            ev["J_valid"] = bool(J is not None and dec.get("valid"))
            if a.hold_T is not None and hold_t0["t_epoch"] is None and np.isfinite(T) \
                    and abs(T - a.hold_T) <= a.hold_band:
                hold_t0["t_epoch"] = m["tXRD"]
                state["hold_t0"] = {"scan_time": m["tstamp"], "T_sample_C": T}
            ev["t_hold_s"] = (m["tXRD"] - hold_t0["t_epoch"]) if hold_t0["t_epoch"] is not None else None
            if ev["J_valid"] and (best_j["J"] is None or J > best_j["J"]):
                best_j.update(J=J)
                state["best_J"] = {"J": J, "scan_time": m["tstamp"], "t_hold_s": ev["t_hold_s"],
                                   "fractions": dec.get("fractions")}
            if a.furnace_prefix:
                ev["furnace"] = _furnace_read(a.furnace_prefix)
            if dec["endpoint"] and first["endpoint_scan"] is None:
                first["endpoint_scan"] = state["scans_processed"]
                state["endpoint"] = {"scan_time": m["tstamp"], "T_sample_C": T,
                                     "trigger": dec.get("trigger"), "reason": dec.get("reason"),
                                     "recommendation": "request cooling (furnace_request_cool) — "
                                                       "requires operator approval"}
            with open(log, "a") as fh:
                fh.write(json.dumps(_clean(ev), cls=_Enc) + "\n")
            state["scans_processed"] += 1
            state["last"] = {k: ev[k] for k in ("scan_time", "T_sample_C", "Rp", "valid", "reason")}
            state["last"]["fractions"] = ev.get("fractions")
            state["last"].update(J=ev["J"], J_valid=ev["J_valid"], t_hold_s=ev["t_hold_s"],
                                 amounts=ev["amounts"])
            _atomic_json(status, state)
        if a.once or (a.replay_limit and new):
            state["status"] = "finished"
            break
        time.sleep(a.poll_s)
    state["finished"] = time.time()
    _atomic_json(status, state)
    return {"tool": "synth_live", **state, "decisions_log": str(log)}


def cmd_furnace(a) -> Dict[str, Any]:
    """Linkam furnace via kmpeters/linkam3 PVs. 'status' reads; 'cool' writes ONE approved
    cooling profile (setpoint + ramp rate). Writing requires APEXA_FURNACE_WRITE=1 in the
    server environment AND (at the APEXA client chokepoint) a live operator approval."""
    if a.action == "status":
        return {"status": "success", "tool": "furnace_status", **_furnace_read(a.prefix)}
    if os.environ.get("APEXA_FURNACE_WRITE", "").strip().lower() not in ("1", "true", "yes", "on"):
        return {"status": "error", "tool": "furnace_request_cool",
                "error": "furnace writes are disabled on this host (set APEXA_FURNACE_WRITE=1 in "
                         ".env only after the heater-response test). Nothing was sent."}
    if not (0 < a.ramp_rate <= a.max_ramp) or not (-50 <= a.target_C <= 100):
        return {"status": "error", "tool": "furnace_request_cool",
                "error": f"refused: cooling profile out of bounds (ramp 0–{a.max_ramp} C/min, "
                         "target −50–100 °C). Nothing was sent."}
    from caproto.sync.client import read, write
    before = _furnace_read(a.prefix)
    if before.get("temp_C") is None:
        return {"status": "error", "tool": "furnace_request_cool", "furnace": before,
                "error": "cannot read the furnace; refusing to command it blind. Nothing was sent."}
    ledger = Path(a.ledger).expanduser() if a.ledger else None
    if ledger and a.command_id and ledger.exists():
        for line in ledger.read_text().splitlines():
            if json.loads(line).get("command_id") == a.command_id:
                return {"status": "success", "tool": "furnace_request_cool", "idempotent_repeat": True,
                        "note": f"command {a.command_id} was already sent; not resent."}
    t0 = time.time()
    write(a.prefix + "RAMPRATE:SET", a.ramp_rate, notify=True, timeout=5)
    write(a.prefix + "SETPOINT:SET", a.target_C, notify=True, timeout=5)
    ack_s = time.time() - t0
    sp = read(a.prefix + "SETPOINT", timeout=5).data[0]
    rr = read(a.prefix + "RAMPRATE", timeout=5).data[0]
    time.sleep(a.verify_s)
    after = _furnace_read(a.prefix)
    accepted = abs(sp - a.target_C) < 0.5 and abs(rr - a.ramp_rate) < 0.5
    falling = after.get("temp_C") is not None and after["temp_C"] < before["temp_C"] - 0.5
    rec = {"command_id": a.command_id, "time": time.time(), "prefix": a.prefix,
           "target_C": a.target_C, "ramp_C_per_min": a.ramp_rate, "ack_s": ack_s,
           "readback": {"setpoint": sp, "ramp": rr}, "before": before, "after": after,
           "accepted": accepted, "cooling_observed": falling}
    if ledger:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with open(ledger, "a") as fh:
            fh.write(json.dumps(_clean(rec), cls=_Enc) + "\n")
    return {"status": "success" if accepted else "error", "tool": "furnace_request_cool", **rec,
            "note": ("controller accepted the cooling profile" if accepted else
                     "readback does not match the request — check the controller; do not retry blindly")
            + ("; temperature falling" if falling else
               f"; no temperature drop yet after {a.verify_s:.0f} s (thermal lag) — keep watching")}


def _read_small_structure(path: str):
    """gemmi small structure from a CIF, accepting multi-block files (CSD/COD exports
    often hold several datasets): the first block with atom sites is used."""
    import gemmi
    doc = gemmi.cif.read(path)
    for block in doc:
        if block.find_values("_atom_site_fract_x"):
            return gemmi.make_small_structure_from_block(block)
    raise ValueError(f"{path}: no data block with atom sites")


def cif_reflections(cif_path: str, d_min: float, d_max: float, top: int = 12,
                    wavelength_A: float = 1.5406) -> List[Dict[str, Any]]:
    """Strongest reflections of a CIF phase inside [d_min, d_max] (Å), for marker ticks.

    Heights follow the reference-card convention: |F|² × multiplicity × Lorentz-
    polarisation for Cu Kα (λ = 1.5406 Å), X-ray form factors. Without LP the list is
    biased to small d (NFPP's strong 5.3/5.6 Å lines drop out of the top 12). They are
    not EDXRD intensities, which also depend on the incident spectrum and detector
    response; positions are exact for the CIF's cell. Systematic absences are skipped
    and only symmetry-equivalent hkl are merged.
    """
    import gemmi
    st = _read_small_structure(str(cif_path))
    sg = (gemmi.find_spacegroup_by_name(st.spacegroup_hm) if st.spacegroup_hm else None) \
        or gemmi.SpaceGroup("P 1")
    calc = gemmi.StructureFactorCalculatorX(st.cell)
    gops, asu = sg.operations(), gemmi.ReciprocalAsu(sg)
    groups: Dict[tuple, List[Any]] = {}
    for h in gemmi.make_miller_array(st.cell, sg, d_min, d_max, unique=False):
        h = [int(v) for v in h]
        if gops.is_systematically_absent(h):
            continue
        key = tuple(int(v) for v in asu.to_asu(h, gops)[0])
        g = groups.setdefault(key, [st.cell.calculate_d(h), 0.0, 0])
        g[1] += abs(calc.calculate_sf_from_small_structure(st, h)) ** 2
        g[2] += 1
    refl = []
    for hkl, (d, F2m, mult) in groups.items():
        s = wavelength_A / (2 * d)
        if not 0 < s < 1:
            continue
        th = math.asin(s)
        lp = (1 + math.cos(2 * th) ** 2) / (math.sin(th) ** 2 * math.cos(th))
        refl.append({"d": round(d, 4), "hkl": list(hkl), "multiplicity": mult, "I": F2m * lp})
    refl.sort(key=lambda r: -r["I"])
    refl = refl[:top]
    imax = max((r["I"] for r in refl), default=1.0) or 1.0
    for r in refl:
        r["I_rel"] = round(100 * r.pop("I") / imax, 1)
    return sorted(refl, key=lambda r: r["d"])


def cmd_posmap(a) -> Dict[str, Any]:
    """Intensity vs scan position vs d for a 6-BM motor_cam position scan.

    The plot edd_viewer users make for z-profiles and crucible maps: where along the
    motor the sample is, and which phases appear where. No fitting.
    """
    paths: List[Path] = []
    for src in a.xy:
        s = Path(src).expanduser()
        paths += sorted(s.glob("*.xy")) if s.is_dir() else [s]
    scans = [sc for p in paths for sc in parse_xy(str(p), column=a.column)]
    if not scans:
        raise ValueError("no scans with headers found. Point at the combined motor_cam file "
                         "(e.g. zprofile_x.xy) or its folder; the numbered -001.xy split files "
                         "carry no motor positions.")
    n_ch = int(np.bincount([len(sc["counts"]) for sc in scans]).argmax())
    scans = [sc for sc in scans if len(sc["counts"]) == n_ch]   # drop a half-written last scan
    metas = [_scan_meta(sc["command"], sc["header"]) for sc in scans]
    motor = a.motor or metas[0]["motor_kind"]
    have = all(motor in m["motor"] for m in metas)
    pos = np.array([m["motor"][motor] for m in metas], dtype=float) if have \
        else np.arange(len(scans), dtype=float)
    order = np.argsort(pos, kind="stable")
    pos = pos[order]
    X = np.vstack([scans[i]["counts"] for i in order]).astype(float)
    I1 = np.array([metas[i]["motor"].get("I1", np.nan) for i in order], dtype=float)
    if a.normalize_ic:
        if not np.all(np.isfinite(I1) & (I1 > 0)):
            raise ValueError("normalize_ic requested but I1 is missing or non-positive in some scans")
        X = X / I1[:, None] * np.nanmedian(I1)

    d = edxrd_d_axis(n_ch, a.p0, a.p1, a.p2, a.two_theta)
    ok = np.isfinite(d) & (d > 0)
    keep = ok & (d >= a.d_min) & (d <= a.d_max)
    if keep.sum() < 10:
        raise ValueError(f"fewer than 10 channels fall inside d {a.d_min}–{a.d_max} Å; check the "
                         "energy calibration and two-theta")
    idx = np.where(keep)[0][::-1]                    # ascending d
    dd, M = d[idx], X[:, idx]
    total = M.sum(axis=1)
    thr = 0.5 * np.nanmax(total) if np.nanmax(total) > 0 else np.inf
    inside = np.where(total >= thr)[0]
    extent = [float(pos[inside[0]]), float(pos[inside[-1]])] if inside.size else None

    name = a.name or metas[0]["file"] or Path(paths[0]).stem
    out = Path(a.output_dir).expanduser() if a.output_dir else \
        Path.home() / ".apexa" / "synth_maps" / name
    out.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(out / f"posmap_{name}.npz", position=pos, d=dd, counts=M, motor=motor)
    import csv
    with open(out / f"posmap_{name}_profile.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow([motor if have else "scan", "total_counts_in_window", "I1", "tXRD"])
        for k, i in enumerate(order):
            w.writerow([pos[k], total[k], I1[k], metas[i]["tXRD"]])

    markers: Dict[str, List[Dict[str, Any]]] = {}
    if a.phases:
        if not a.cif_dir:
            raise ValueError("phases need cif_dir")
        with tempfile.TemporaryDirectory() as tmp:
            shim = _cif_shim(Path(a.cif_dir).expanduser(), a.phases.split(","), Path(tmp))
            for ph, path in shim.items():
                markers[ph] = cif_reflections(path, float(dd[0]), float(dd[-1]), top=a.top)

    import matplotlib
    matplotlib.use("Agg")
    matplotlib.rcParams.update({"svg.fonttype": "none", "pdf.fonttype": 42,
                                "font.family": "sans-serif",
                                "font.sans-serif": ["Arial", "Helvetica", "DejaVu Sans"],
                                "axes.spines.top": False, "axes.spines.right": False})
    import matplotlib.pyplot as plt

    def edges(v):
        v = np.asarray(v, float)
        if v.size == 1:
            return np.array([v[0] - 0.5, v[0] + 0.5])
        m = 0.5 * (v[1:] + v[:-1])
        return np.concatenate([[2 * v[0] - m[0]], m, [2 * v[-1] - m[-1]]])

    nm = len(markers)
    fig = plt.figure(figsize=(7.2, 4.6 + 0.25 * nm))
    gs = fig.add_gridspec(2, 2, width_ratios=[4.2, 1], height_ratios=[0.35 * max(nm, 1), 4],
                          hspace=0.05, wspace=0.05)
    ax = fig.add_subplot(gs[1, 0])
    img = np.log10(np.clip(M, 0, None) + 1.0)
    mesh = ax.pcolormesh(edges(dd), edges(pos), img, cmap="viridis", shading="flat",
                         rasterized=True)          # the map is a genuine image; text stays text
    ax.set_xlabel("d-spacing (Å)")
    ax.set_ylabel(f"{motor} (mm)" if have else "scan index")
    axp = fig.add_subplot(gs[1, 1], sharey=ax)
    axp.plot(total, pos, color="k", lw=1)
    if extent:
        axp.axhspan(extent[0], extent[1], color="0.85", zorder=0)
    axp.set_xlabel("Σ counts")
    axp.tick_params(labelleft=False)
    axp.ticklabel_format(axis="x", style="sci", scilimits=(0, 0))
    if nm:
        axm = fig.add_subplot(gs[0, 0], sharex=ax)
        colors = ["#d62728", "#1f77b4", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b"]
        for k, (ph, refl) in enumerate(markers.items()):
            for r in refl:
                axm.vlines(r["d"], k + 0.15, k + 0.15 + 0.7 * max(r["I_rel"], 15) / 100,
                           color=colors[k % len(colors)], lw=1.2)
            axm.text(1.005, k + 0.5, ph, transform=axm.get_yaxis_transform(), va="center",
                     fontsize=8, color=colors[k % len(colors)])
        axm.set_ylim(0, nm)
        axm.set_yticks([])
        axm.tick_params(labelbottom=False)
        for s in ("left", "top", "right"):
            axm.spines[s].set_visible(False)
    cb = fig.colorbar(mesh, ax=[ax, axp], location="bottom", shrink=0.5, pad=0.14, aspect=30)
    cb.set_label("log10(counts + 1)")
    fig.suptitle(f"{name} — det{a.column}, 2θ = {a.two_theta:g}°", fontsize=10)
    figs = {}
    for ext in ("pdf", "png", "svg"):
        f = out / f"posmap_{name}.{ext}"
        fig.savefig(f, dpi=300 if ext == "png" else None, bbox_inches="tight")
        figs[ext] = str(f)
    plt.close(fig)

    step = max(1, len(dd) // 600)                    # keep the interactive payload small
    return {
        "status": "success", "tool": "synth_position_map", "sample": name,
        "files_read": sorted({sc["file"] for sc in scans}), "n_scans": int(len(pos)),
        "motor": motor if have else None,
        "position_range": [float(pos.min()), float(pos.max())],
        "d_window_A": [round(float(dd[0]), 4), round(float(dd[-1]), 4)],
        "detector_column": a.column, "normalized_by_I1": bool(a.normalize_ic),
        "signal_extent": extent,
        "signal_extent_rule": "positions where counts in the d window are ≥ 50% of the maximum",
        "markers": markers, "figures": figs,
        "data": {"npz": str(out / f"posmap_{name}.npz"),
                 "profile_csv": str(out / f"posmap_{name}_profile.csv")},
        "title": f"{name} — intensity vs {motor if have else 'scan'} and d",
        "plotly": {"data": [{"type": "heatmap", "x": dd[::step], "y": pos, "z": img[:, ::step],
                             "colorscale": "Viridis",
                             "colorbar": {"title": "log10(counts+1)"}}],
                   "layout": {"xaxis": {"title": "d (Å)"},
                              "yaxis": {"title": f"{motor} (mm)" if have else "scan"}}},
        "note": ("Model-free map. Marker positions are exact for each CIF cell; heights are "
                 "reference-card intensities (|F|²·m·LP for Cu Kα), not EDXRD intensities."
                 if markers else "Model-free map."),
    }


# ── phase identification + single-reflection tracking ─────────────────────────
def _mpl_house():
    import matplotlib
    matplotlib.use("Agg")
    matplotlib.rcParams.update({"svg.fonttype": "none", "pdf.fonttype": 42,
                                "font.family": "sans-serif",
                                "font.sans-serif": ["Arial", "Helvetica", "DejaVu Sans"],
                                "axes.spines.top": False, "axes.spines.right": False})
    import matplotlib.pyplot as plt
    return plt


def _save_fig(fig, base: Path) -> Dict[str, str]:
    out = {}
    for ext in ("pdf", "png", "svg"):
        f = base.with_suffix(f".{ext}")
        fig.savefig(f, dpi=300 if ext == "png" else None, bbox_inches="tight")
        out[ext] = str(f)
    return out


def _noise_sigma(y: np.ndarray) -> float:
    """Point-to-point noise of a spectrum or series: MAD of the first difference."""
    dy = np.diff(np.asarray(y, float))
    dy = dy[np.isfinite(dy)]
    return float(1.4826 * np.median(np.abs(dy - np.median(dy))) / np.sqrt(2)) if dy.size else 0.0


def _cif_list(items: Sequence[str]) -> List[Path]:
    out: List[Path] = []
    for it in items:
        p = Path(it).expanduser()
        if p.is_dir():
            out += sorted(q for q in p.iterdir() if q.suffix.lower() == ".cif")
        elif p.is_file():
            out.append(p)
        else:
            raise FileNotFoundError(f"no CIF file or folder: {it}")
    if not out:
        raise ValueError("no .cif files found in --cifs")
    return out


def identify_score(d: np.ndarray, D: np.ndarray, refl: List[Dict[str, Any]],
                   scales: np.ndarray, fwhm: float) -> tuple:
    """Best correlation of a candidate's broadened stick pattern with signal D over a
    grid of isotropic cell scales. Returns (cc, scale); cc = NaN if nothing in range."""
    sig = fwhm / 2.355
    best = (float("nan"), 1.0)
    if D.std() == 0:
        return best
    for s in scales:
        y = np.zeros_like(d)
        for r in refl:
            dd = r["d"] * s
            if d[0] - 3 * fwhm < dd < d[-1] + 3 * fwhm:
                y += r["I_rel"] * np.exp(-0.5 * ((d - dd) / sig) ** 2)
        if y.std() == 0:
            continue
        cc = float(np.corrcoef(y, D)[0, 1])
        if not np.isfinite(best[0]) or cc > best[0]:
            best = (cc, float(s))
    return best


def cmd_identify(a) -> Dict[str, Any]:
    """Rank candidate CIF phases against the diffraction signal of a scan window —
    optionally only the signal that is NEW relative to a reference window."""
    from scipy.ndimage import gaussian_filter1d
    from scipy.signal import find_peaks
    s = read_processed_h5(a.h5, a.d_min, a.d_max)
    T = _temperature(s["table"])
    d, X = s["d"], s["X"]
    if d[0] > d[-1]:
        d, X = d[::-1], X[:, ::-1]
    b, e = _frames(len(T), a.begin, a.end)
    raw = X[b:e].mean(0)
    target = gaussian_filter1d(raw, 1.5)
    ref = None
    if a.ref_begin is not None or a.ref_end is not None:
        rb, re_ = _frames(len(T), a.ref_begin, a.ref_end)
        ref = gaussian_filter1d(X[rb:re_].mean(0), 1.5)
        k = float(np.clip(np.linalg.lstsq(ref[:, None], target, rcond=None)[0][0], 0, 1))
        D = np.clip(target - k * ref, 0, None)
    else:
        k, D = None, np.clip(target, 0, None)
    sigma = _noise_sigma(raw)
    pk, _ = find_peaks(D, prominence=a.min_sigma * max(sigma, 1e-12))
    peaks = [{"d": round(float(d[i]), 4), "height": round(float(D[i]), 2)} for i in pk]
    scales = np.arange(a.scale_min, a.scale_max + 1e-9, 0.0005)
    ranked = []
    for f in _cif_list(a.cifs):
        try:
            refl = cif_reflections(str(f), float(d[0]) - 0.1, float(d[-1]) + 0.2, top=400)
        except Exception as ex:  # noqa: BLE001
            ranked.append({"cif": str(f), "phase": f.stem, "error": f"{type(ex).__name__}: {ex}"})
            continue
        cc, sc = identify_score(d, D, refl, scales, a.fwhm)
        inwin = [r for r in refl if d[0] <= r["d"] * sc <= d[-1]]
        strong = sorted([r for r in inwin if r["I_rel"] >= 10], key=lambda r: -r["I_rel"])[:8]
        lines = []
        for r in sorted(strong, key=lambda r: -r["d"]):
            dd = r["d"] * sc
            near = min(peaks, key=lambda p: abs(p["d"] - dd)) if peaks else None
            lines.append({"d_pred": round(dd, 4), "hkl": r["hkl"], "I_rel": r["I_rel"],
                          "nearest_obs": near["d"] if near else None,
                          "match": bool(near and abs(near["d"] - dd) <= a.tol)})
        listed = [r["d"] * sc for r in inwin if r["I_rel"] >= 5]
        tot = sum(p["height"] for p in peaks) or 1.0
        cover = sum(p["height"] for p in peaks
                    if listed and min(abs(p["d"] - x) for x in listed) <= a.tol) / tot
        ranked.append({"cif": str(f), "phase": f.stem, "cc": None if not np.isfinite(cc) else round(cc, 3),
                       "cell_scale": round(sc, 4),
                       "strong_lines_matched": f"{sum(l['match'] for l in lines)}/{len(lines)}",
                       "obs_peak_intensity_explained": round(cover, 3), "lines": lines})
    ranked.sort(key=lambda r: -(r.get("cc") if r.get("cc") is not None else -9))
    out_dir = _out_dir(a.output_dir, s, "identify")
    tag = f"{s['name']}_scans{b}-{e - 1}"
    js = out_dir / f"identify_{tag}.json"
    res = {"status": "success", "tool": "synth_identify_phases", "sample": s["name"],
           "h5": s["path"], "scans": [b, e - 1], "T_range_C": [round(float(np.nanmin(T[b:e])), 1),
                                                                round(float(np.nanmax(T[b:e])), 1)],
           "reference_scans": None if ref is None else [rb, re_ - 1],
           "reference_scale": k, "d_window_A": [round(float(d[0]), 3), round(float(d[-1]), 3)],
           "signal": "new signal (target − k·reference, positive part)" if ref is not None
                     else "target-window mean pattern",
           "noise_sigma": round(sigma, 3), "peaks": peaks, "ranking": ranked[:a.top],
           "n_candidates": len(ranked), "output_json": str(js),
           "note": "Positions are the evidence: candidate heights are reference-card "
                   "intensities (|F|²·m·LP, Cu Kα), not EDXRD intensities, so cc ranks "
                   "candidates but is not a fit quality. A phase is identified when its "
                   "strong lines match observed peaks at ONE cell scale; check a "
                   "phase-specific line with synth_track_reflection before claiming it."}
    _atomic_json(js, res)
    return res


def track_line(d: np.ndarray, X: np.ndarray, d0: float, hw: float) -> tuple:
    """Integrated, locally background-subtracted intensity and centroid of one line
    per scan: peak band |d−d0| < hw, background 1.6–2.6·hw on both sides."""
    from scipy.ndimage import gaussian_filter1d
    pk = np.abs(d - d0) < hw
    bg = (np.abs(d - d0) > 1.6 * hw) & (np.abs(d - d0) < 2.6 * hw)
    if pk.sum() < 3 or (bg & (d < d0)).sum() < 2 or (bg & (d > d0)).sum() < 2:
        raise ValueError(f"line {d0} Å ± {hw} is not inside the data's d range "
                         f"{float(d.min()):.3f}–{float(d.max()):.3f} Å with room for background")
    sig, cen = [], []
    for y in X:
        y = gaussian_filter1d(np.asarray(y, float), 1.0)
        base = y[bg].mean()
        q = np.clip(y[pk] - base, 0, None)
        sig.append(float(y[pk].sum() - base * pk.sum()))
        cen.append(float((d[pk] * q).sum() / q.sum()) if q.sum() > 0 else float("nan"))
    return np.array(sig), np.array(cen)


def onset_and_plateau(sig: np.ndarray, sigma: float, k: float, persist: int) -> Dict[str, Any]:
    n = len(sig)
    on = next((i for i in range(n - persist + 1) if np.all(sig[i:i + persist] > k * sigma)), None)
    out: Dict[str, Any] = {"onset_index": on}
    if on is None:
        return out
    roll = np.array([np.median(sig[max(i - 1, 0):i + 2]) for i in range(n)])
    imax = int(on + np.argmax(roll[on:]))
    pl = next(i for i in range(on, n) if roll[i] >= 0.9 * roll[imax])
    out.update(max_index=imax, max_value=float(roll[imax]), plateau_index=int(pl),
               declines_after_max=bool(roll[-1] < 0.8 * roll[imax]))
    return out


def cmd_track(a) -> Dict[str, Any]:
    """Integrated intensity of one or more reflections vs temperature/time, with an
    onset test per line — the model-free 'has phase X appeared / stopped growing'
    signal. Independent of the multiphase fit and of the global baseline (each line
    subtracts its own local background)."""
    s = read_processed_h5(a.h5)
    T = _temperature(s["table"])
    tab = s["table"]
    t_min = (tab["t"].to_numpy(float) / 60.0) if "t" in tab.columns else np.arange(len(T), dtype=float)
    d, X = s["d"], s["X"]
    b0, e0 = _frames(len(T), a.begin, a.end)
    idx = np.arange(b0, e0)
    T, t_min, X = T[b0:e0], t_min[b0:e0], X[b0:e0]
    names = [n.strip() for n in a.names.split(",")] if a.names else []
    if names and len(names) != len(a.d):
        raise ValueError(f"{len(names)} names for {len(a.d)} lines")
    sel = None
    if a.noise_T:
        lo, hi = a.noise_T
        sel = (T >= lo) & (T <= hi)
        if sel.sum() < 5:
            raise ValueError(f"only {int(sel.sum())} scans in noise_T_range {lo}-{hi} °C; need >=5")
    lines, series = [], {}
    for k, d0 in enumerate(a.d):
        nm = names[k] if names else f"{d0:.3f}A"
        sig, cen = track_line(d, X, d0, a.half_width)
        if sel is not None:
            sigma = float(np.std(sig[sel]))
            src = f"std of the line signal over {a.noise_T[0]:g}-{a.noise_T[1]:g} °C ({int(sel.sum())} scans)"
        else:
            sigma = _noise_sigma(sig)
            src = "scan-to-scan noise of the line signal (MAD of first difference)"
        if sigma <= 0:
            raise ValueError(f"noise estimate for {nm} is zero; give noise_T_range over scans without the line")
        ev = onset_and_plateau(sig, sigma, a.sigma, a.persist)
        cen = np.where(sig > 3 * sigma, cen, np.nan)

        def at(i):
            return None if i is None else {"scan": int(idx[i]), "TC": round(float(T[i]), 1),
                                           "t_min": round(float(t_min[i]), 2)}
        after = cen[ev["onset_index"]:] if ev.get("onset_index") is not None else np.array([])
        lines.append({"name": nm, "d_A": d0, "noise_sigma": round(sigma, 2), "noise_source": src,
                      "onset": at(ev.get("onset_index")), "plateau": at(ev.get("plateau_index")),
                      "max": at(ev.get("max_index")), "max_value": (round(ev["max_value"], 1)
                                                                    if "max_value" in ev else None),
                      "declines_after_max": ev.get("declines_after_max"),
                      "last_value": round(float(sig[-1]), 1),
                      "centroid_median_A": (round(float(np.nanmedian(after)), 4)
                                            if after.size and np.isfinite(after).any() else None)})
        series[nm] = sig
    out_dir = _out_dir(a.output_dir, s, "track")
    tag = a.name or "_".join(l["name"] for l in lines)
    base = out_dir / f"track_{s['name']}_{tag}"
    import csv
    with open(base.with_suffix(".csv"), "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["scan", "TC", "t_min"] + [f"I_{n}" for n in series])
        for i in range(len(T)):
            w.writerow([int(idx[i]), T[i], round(float(t_min[i]), 3)] + [float(series[n][i]) for n in series])
    x, xl = (t_min, "time (min)") if a.x_axis == "time" else (T, "temperature TC (°C)")
    plt = _mpl_house()
    fig, ax = plt.subplots(figsize=(6.8, 3.9))
    cols = ["#0e7c86", "#b03a48", "#6c5aa8", "#d08a2c", "#4a7f3a"]
    for k, l in enumerate(lines):
        c = cols[k % len(cols)]
        ax.plot(x, series[l["name"]], "o-", ms=2.5, lw=1, color=c, label=f"{l['name']} ({l['d_A']:g} Å)")
        ax.axhline(a.sigma * l["noise_sigma"], ls="--", lw=0.6, color=c, alpha=0.6)
        if l["onset"]:
            ax.axvline(x[l["onset"]["scan"] - b0], ls=":", lw=0.8, color=c)
    ax.axhline(0, lw=0.6, color="0.7")
    ax.set_xlabel(xl)
    ax.set_ylabel("integrated intensity (counts)")
    ax.set_title(f"{s['name']}: reflection intensities (dashed: {a.sigma:g}σ; dotted: onset)", fontsize=9)
    ax.legend(frameon=False, fontsize=8)
    figs = _save_fig(fig, base)
    plt.close(fig)
    ratio = None
    if len(lines) >= 2:
        n0, n1 = lines[0]["name"], lines[1]["name"]
        ok = (series[n1] > 3 * lines[1]["noise_sigma"]) & (series[n0] > 3 * lines[0]["noise_sigma"])
        if ok.sum() >= 3:
            r = series[n0][ok] / series[n1][ok]
            ratio = {"lines": f"{n0}/{n1}", "first3_median": round(float(np.median(r[:3])), 3),
                     "last3_median": round(float(np.median(r[-3:])), 3), "n_scans": int(ok.sum()),
                     "note": "a drifting ratio of two lines of the SAME phase means another "
                             "phase overlaps one of them (or texture is changing)"}
    res = {"status": "success", "tool": "synth_track_reflection", "sample": s["name"],
            "h5": s["path"], "scans": [b0, e0 - 1], "x_axis": a.x_axis,
            "half_width_A": a.half_width,
            "threshold": f"> {a.sigma:g}σ for {a.persist} consecutive scans",
            "lines": lines, "ratio": ratio,
            "temperature_source": s["params"].get("temperature_source", ""),
            "csv": str(base.with_suffix(".csv")), "figure": figs,
            "title": f"{s['name']} — reflection intensities vs {'time' if a.x_axis == 'time' else 'T'}",
            "plotly": {"data": [{"type": "scatter", "mode": "lines+markers", "name": n,
                                 "x": x, "y": series[n]} for n in series],
                       "layout": {"xaxis": {"title": xl},
                                  "yaxis": {"title": "integrated intensity"}}},
            "note": "Model-free: each line subtracts its own local background "
                    "(1.6-2.6 x half_width each side), so it does not depend on the global "
                    "baseline that the multiphase fit is sensitive to. A line is only "
                    "phase-specific if no other phase present reflects within "
                    "+/-2.6 x half_width. Scan indices start at 0 (file -001.xy = scan 0)."}
    js = base.with_suffix(".json")              # synth_report finds this and marks onsets
    _atomic_json(js, {k: v for k, v in res.items() if k != "plotly"})
    res["output_json"] = str(js)
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sp = ap.add_subparsers(dest="cmd", required=True)

    def common(p, h5=True):
        if h5:
            p.add_argument("--h5", required=True)
            p.add_argument("--d-min", type=float, default=0.0)
            p.add_argument("--d-max", type=float, default=None)
        p.add_argument("--begin", type=int, default=None)
        p.add_argument("--end", type=int, default=None)
        p.add_argument("--output-dir", default=None)

    p = sp.add_parser("inspect"); common(p)
    p = sp.add_parser("pca"); common(p)
    p.add_argument("--n-pcs", type=int, default=3)
    p.add_argument("--accept", type=float, default=0.0)
    p = sp.add_parser("fit"); common(p)
    p.add_argument("--phases", required=True)
    p.add_argument("--abc-scale", default=None)
    p.add_argument("--cif-dir", default=None)
    p.add_argument("--sigma", type=float, default=0.01)
    p.add_argument("--sd", action="store_true")
    p.add_argument("--eps", type=float, default=0.05)
    p.add_argument("--constraints", default=None)
    p = sp.add_parser("recommend"); common(p, h5=False)
    p.add_argument("--signal", choices=["pca", "fractions"], default="pca")
    p.add_argument("--h5", default=None)
    p.add_argument("--table", default=None)
    p.add_argument("--d-min", type=float, default=2.3)
    p.add_argument("--d-max", type=float, default=None)
    p.add_argument("--box", type=int, default=5)
    p.add_argument("--change", type=float, default=2.0)
    p.add_argument("--dmin", type=float, default=2.0)
    p.add_argument("--dmax", type=float, default=20.0)
    p.add_argument("--grid", type=int, default=None)
    p.add_argument("--replay", action="store_true")
    p = sp.add_parser("ingest")
    p.add_argument("--xy", nargs="+", required=True, help="files or directories")
    p.add_argument("--p0", type=float, required=True)
    p.add_argument("--p1", type=float, required=True)
    p.add_argument("--p2", type=float, required=True)
    p.add_argument("--two-theta", type=float, required=True)
    # comma-separated "T0,T1,T2": negative values (T0 = -2.5085 for 6-BM) must not be
    # mistaken for flags, so callers also pass scalars as --p2=<value>
    p.add_argument("--t-cal", type=lambda s: tuple(float(v) for v in s.split(",")), default=None)
    p.add_argument("--d-min", type=float, default=2.0)
    p.add_argument("--d-max", type=float, default=6.0)
    p.add_argument("--column", type=int, choices=[1, 2], default=1)
    p.add_argument("--baseline", choices=["pspline", "none"], default="pspline")
    p.add_argument("--temperature-log", default="")
    p.add_argument("--temperature-column", default="")
    p.add_argument("--name", default=None)
    p.add_argument("--output-dir", default=None)
    p = sp.add_parser("kinetics")
    p.add_argument("--table", required=True)
    p.add_argument("--phase-col", required=True)
    p.add_argument("--direction", choices=["decay", "growth"], default="decay")
    p.add_argument("--n-fixed", type=float, default=None)
    p.add_argument("--model", choices=["shkrob", "time"], default="shkrob")
    p.add_argument("--basis", choices=["molar", "volume"], default="molar")
    p.add_argument("--n-norm", type=int, default=None)
    p.add_argument("--T-min", type=float, default=None)
    p.add_argument("--parent-col", default=None)
    p.add_argument("--parent-yield", type=float, default=1.0)
    p.add_argument("--T-col", default="TC")
    p.add_argument("--t-col", default="t")
    p = sp.add_parser("live")
    p.add_argument("--xy", nargs="+", required=True)
    p.add_argument("--calibration", required=True, help="synth_fit_series output dir")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--p0", type=float, required=True)
    p.add_argument("--p1", type=float, required=True)
    p.add_argument("--p2", type=float, required=True)
    p.add_argument("--two-theta", type=float, required=True)
    p.add_argument("--t-cal", type=lambda s: tuple(float(v) for v in s.split(",")), default=None)
    p.add_argument("--column", type=int, choices=[1, 2], default=1)
    p.add_argument("--target-phase", default="NFPP")
    p.add_argument("--criterion", choices=["decline", "reached"], default="decline")
    p.add_argument("--drop", type=float, default=0.05)
    p.add_argument("--target-abs", type=float, default=None)
    p.add_argument("--persist", type=int, default=2)
    p.add_argument("--rp-max", type=float, default=0.6)
    p.add_argument("--impurity-limits", default="", help="index:fraction,... e.g. 2:0.5")
    p.add_argument("--allow-extrapolation", action="store_true")
    p.add_argument("--normalize-ic", action="store_true")
    p.add_argument("--furnace-prefix", default="")
    p.add_argument("--poll-s", type=float, default=5.0)
    p.add_argument("--max-runtime", type=float, default=12 * 3600)
    p.add_argument("--once", action="store_true", help="process what exists, then exit")
    p.add_argument("--replay-limit", type=int, default=0)
    p.add_argument("--objective", default="", help="J weights per phase, e.g. NFPP:1,NaFePO4:-1")
    p.add_argument("--hold-T", type=float, default=None, help="isothermal hold, °C (t = 0 on arrival)")
    p.add_argument("--hold-band", type=float, default=5.0)
    p.add_argument("--temperature-log", default="")
    p.add_argument("--temperature-column", default="")
    p = sp.add_parser("posmap")
    p.add_argument("--xy", nargs="+", required=True)
    p.add_argument("--p0", type=float, required=True)
    p.add_argument("--p1", type=float, required=True)
    p.add_argument("--p2", type=float, required=True)
    p.add_argument("--two-theta", type=float, required=True)
    p.add_argument("--column", type=int, choices=[1, 2], default=1)
    p.add_argument("--motor", default="")
    p.add_argument("--d-min", type=float, default=1.0)
    p.add_argument("--d-max", type=float, default=6.0)
    p.add_argument("--normalize-ic", action="store_true")
    p.add_argument("--phases", default="")
    p.add_argument("--cif-dir", default="")
    p.add_argument("--top", type=int, default=12)
    p.add_argument("--name", default="")
    p.add_argument("--output-dir", default="")
    p = sp.add_parser("track")
    p.add_argument("--h5", required=True)
    p.add_argument("--d", type=lambda v: [float(x) for x in v.split(",")], required=True)
    p.add_argument("--names", default="")
    p.add_argument("--begin", type=int, default=None)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--half-width", type=float, default=0.02)
    p.add_argument("--noise-T", type=lambda v: tuple(float(x) for x in v.split(",")), default=None)
    p.add_argument("--sigma", type=float, default=5.0)
    p.add_argument("--persist", type=int, default=3)
    p.add_argument("--x-axis", choices=["T", "time"], default="T")
    p.add_argument("--name", default="")
    p.add_argument("--output-dir", default="")
    p = sp.add_parser("identify")
    p.add_argument("--h5", required=True)
    p.add_argument("--begin", type=int, default=None)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--ref-begin", type=int, default=None)
    p.add_argument("--ref-end", type=int, default=None)
    p.add_argument("--cifs", nargs="+", required=True)
    p.add_argument("--d-min", type=float, default=2.4)
    p.add_argument("--d-max", type=float, default=6.0)
    p.add_argument("--scale-min", type=float, default=0.985)
    p.add_argument("--scale-max", type=float, default=1.025)
    p.add_argument("--fwhm", type=float, default=0.03)
    p.add_argument("--tol", type=float, default=0.012)
    p.add_argument("--min-sigma", type=float, default=5.0)
    p.add_argument("--top", type=int, default=10)
    p.add_argument("--output-dir", default="")
    p = sp.add_parser("furnace")
    p.add_argument("--action", choices=["status", "cool"], required=True)
    p.add_argument("--prefix", required=True)
    p.add_argument("--target-C", type=float, default=25.0)
    p.add_argument("--ramp-rate", type=float, default=30.0)
    p.add_argument("--max-ramp", type=float, default=100.0)
    p.add_argument("--verify-s", type=float, default=10.0)
    p.add_argument("--command-id", default="")
    p.add_argument("--ledger", default="")

    a = ap.parse_args(argv)
    sys.stdout = sys.stderr                      # his verbose prints must not corrupt JSON
    try:
        if a.cmd == "recommend":
            if a.signal == "pca" and not a.h5:
                raise ValueError("signal='pca' needs --h5")
            if a.signal == "fractions" and not a.table:
                raise ValueError("signal='fractions' needs --table")
        fn = {"ingest": cmd_ingest, "inspect": cmd_inspect, "pca": cmd_pca, "fit": cmd_fit,
              "recommend": cmd_recommend, "kinetics": cmd_kinetics, "live": cmd_live,
              "furnace": cmd_furnace, "posmap": cmd_posmap,
              "track": cmd_track, "identify": cmd_identify}[a.cmd]
        _output(fn(a))
        return 0
    except ImportError as e:
        _output({"status": "error", "error": str(e), "package_import_error": True})
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        _output({"status": "error", "error": f"{type(e).__name__}: {e}"})
    return 1


if __name__ == "__main__":
    sys.exit(main())
