"""Deterministic postcondition for a calibrant 1-D integration.

Why this exists (beamline 1-ID, Dec 2026, GE5 detector, LaB6): the calibration
was excellent (median 0.013 px over 34 rings), but the integrated
``*_lineout.xy`` was FLAT -- median 2590, max 2740, no diffraction peaks at all
(most likely the GE5 throwaway frame 0 was integrated). Nothing flagged it. The
agent then peak-fitted the flat lineout and reported "offsets" of 4 px, then
+/-8 px, then 0/19 accepted fits -- every fitted centre sat exactly at its window
edge. A fit railed at its bound is not a measurement.

``check_calibrant_lineout`` answers two questions against the predicted ring
positions of the calibrant named in the parameter file, and keeps them apart:

1. SIGNAL -- is there a peak at the predicted rings at all? If not, the problem
   is upstream of geometry (frame selection, dark, data location) and the
   verdict is ``NO_SIGNAL``; no offset is reported.
2. POSITION -- where are the peaks, relative to prediction? Each ring is fitted
   (pseudo-Voigt + linear background, grid search, amplitude constrained
   positive). A centre in the outer quarter of its window is ``edge_railed`` and
   is excluded from the offset statistic; if most fits rail the verdict is
   ``UNRELIABLE``.

stdlib + numpy only. Never raises from ``check_calibrant_lineout``: errors come
back as ``verdict: "ERROR"`` so a caller can fail open.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np

# Verdicts
PASS = "PASS"
NO_SIGNAL = "NO_SIGNAL"
OFFSET = "OFFSET"
UNRELIABLE = "UNRELIABLE"
NOT_CHECKED = "NOT_CHECKED"   # nothing checkable (unsupported SG, no ring in range)
ERROR = "ERROR"

# Cubic space groups with a simple centring/glide extinction rule.
SUPPORTED_SPACE_GROUPS = {221: "primitive", 225: "fcc", 227: "diamond", 229: "bcc"}

SIGNAL_SIGMA = 5.0          # peak must exceed background by this many noise sigma
NO_SIGNAL_FRACTION = 0.20   # fewer rings than this fraction with signal -> NO_SIGNAL
MIN_WINDOW_BINS = 4         # half-window narrower than this -> ring unresolved

NO_SIGNAL_MESSAGE = (
    "The lineout shows no diffraction peaks at the predicted {cal} ring "
    "positions ({n_sig}/{n} rings with signal). This is NOT a geometry error -- "
    "a wrong calibration shifts peaks, it does not erase them. Likely causes: "
    "the wrong frame was integrated (SkipFrame / detector throwaway frame, e.g. "
    "GE frame 0), a wrong or mismatched dark (subtracting the signal), or the "
    "wrong data location (HDF5 dataset / zarr group). Inspect the raw frame and "
    "the integrated frame range before any peak fitting; do not report peak "
    "offsets from this lineout."
)


# ── parameter file ──────────────────────────────────────────────────────────
def _read_params(param_file) -> dict:
    try:
        from apexa_lib import read_params
        return read_params(param_file)
    except ImportError:  # pragma: no cover - apexa_lib ships with the repo
        out = {}
        for ln in Path(param_file).expanduser().read_text().splitlines():
            parts = ln.split()
            if not parts or parts[0].startswith("#"):
                continue
            vals = []
            for v in parts[1:]:
                try:
                    vals.append(float(v))
                except ValueError:
                    vals.append(v)
            out[parts[0]] = vals[0] if len(vals) == 1 else vals
        return out


def _first_float(v):
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def calibrant_geometry(param_file) -> dict:
    """Pull wavelength (A), cubic a (A), space group, Lsd (um), px (um)."""
    p = _read_params(param_file)
    sg = _first_float(p.get("SpaceGroup"))
    return {
        "wavelength_A": _first_float(p.get("Wavelength")),
        "lattice_a_A": _first_float(p.get("LatticeConstant")
                                    if "LatticeConstant" in p
                                    else p.get("LatticeParameter")),
        "space_group": int(sg) if sg is not None else None,
        "lsd_um": _first_float(p.get("Lsd")),
        "px_um": _first_float(p.get("px")),
        "rbin_px": _first_float(p.get("RBinSize")),
    }


def has_calibrant_lattice(param_file) -> bool:
    """True when the param file states a calibrant lattice we can predict from."""
    try:
        g = calibrant_geometry(param_file)
    except Exception:
        return False
    return bool(g["wavelength_A"] and g["lattice_a_A"] and g["space_group"])


# ── ring prediction ─────────────────────────────────────────────────────────
def _allowed(h: int, k: int, l: int, sg: int) -> bool:
    if sg == 221:
        return True
    if sg == 229:
        return (h + k + l) % 2 == 0
    par = {h % 2, k % 2, l % 2}
    if sg == 225:
        return len(par) == 1
    if sg == 227:
        if len(par) != 1:
            return False
        if h % 2 == 1:
            return True                      # all odd
        return (h + k + l) % 4 == 0          # all even
    raise ValueError(f"unsupported space group {sg}")


def predicted_rings(wavelength_A: float, a_A: float, space_group: int,
                    two_theta_max_deg: float = 180.0) -> list:
    """Allowed cubic reflections, one entry per distinct d (h^2+k^2+l^2).

    Returns ``[{hkl, N, d_A, two_theta_deg}]`` sorted by 2theta.
    """
    if space_group not in SUPPORTED_SPACE_GROUPS:
        raise ValueError(
            f"space group {space_group} not supported "
            f"(supported: {sorted(SUPPORTED_SPACE_GROUPS)})")
    s_max = min(1.0, math.sin(math.radians(min(two_theta_max_deg, 180.0)) / 2.0))
    d_min = wavelength_A / (2.0 * s_max)
    n_max = int((a_A / d_min) ** 2) + 1
    hmax = int(math.isqrt(n_max)) + 1
    by_n = {}
    for h in range(hmax + 1):
        for k in range(h + 1):
            for l in range(k + 1):
                n = h * h + k * k + l * l
                if n == 0 or n > n_max or not _allowed(h, k, l, space_group):
                    continue
                by_n.setdefault(n, []).append((h, k, l))
    rings = []
    for n in sorted(by_n):
        d = a_A / math.sqrt(n)
        s = wavelength_A / (2.0 * d)
        if s >= 1.0:
            continue
        tth = 2.0 * math.degrees(math.asin(s))
        if tth > two_theta_max_deg:
            continue
        hkls = sorted(by_n[n], reverse=True)
        rings.append({"hkl": "".join(str(x) for x in hkls[0]),
                      "hkl_all": ["".join(str(x) for x in t) for t in hkls],
                      "N": n, "d_A": d, "two_theta_deg": tth})
    return rings


def radius_px(two_theta_deg, lsd_um, px_um):
    return lsd_um * np.tan(np.radians(two_theta_deg)) / px_um


# ── lineout ─────────────────────────────────────────────────────────────────
def read_lineout(path):
    rows = []
    with open(Path(path).expanduser()) as fh:
        for ln in fh:
            s = ln.strip()
            if not s or s[0] in "#%!;":
                continue
            parts = s.replace(",", " ").split()
            if len(parts) < 2:
                continue
            try:
                rows.append((float(parts[0]), float(parts[1])))
            except ValueError:
                continue
    if not rows:
        raise ValueError(f"no numeric (2theta, intensity) rows in {path}")
    a = np.asarray(rows, dtype=float)
    a = a[np.all(np.isfinite(a), axis=1)]
    a = a[np.argsort(a[:, 0])]
    return a[:, 0], a[:, 1]


# ── per-ring analysis ───────────────────────────────────────────────────────
def _noise_sigma(y):
    """Robust point noise from first differences (insensitive to peaks/slopes)."""
    if y.size < 3:
        return 0.0
    d = np.diff(y)
    return float(1.4826 * np.median(np.abs(d - np.median(d))) / math.sqrt(2.0))


def _robust_line(x, y, sigma, iters=6):
    """Line fit that iteratively drops points above it (peaks), keeping background."""
    keep = np.ones_like(y, dtype=bool)
    coef = np.polyfit(x, y, 1)
    for _ in range(iters):
        if keep.sum() < 3:
            break
        coef = np.polyfit(x[keep], y[keep], 1)
        resid = y - np.polyval(coef, x)
        thr = 2.0 * max(sigma, 1e-12)
        new = resid < thr
        if new.sum() < 3 or np.array_equal(new, keep):
            break
        keep = new
    return coef


def _pseudo_voigt(x, x0, fwhm, eta):
    g = np.exp(-4.0 * math.log(2.0) * ((x - x0) / fwhm) ** 2)
    lor = 1.0 / (1.0 + 4.0 * ((x - x0) / fwhm) ** 2)
    return eta * lor + (1.0 - eta) * g


def _fit_peak(x, y, center, hw, step):
    """Grid-search pseudo-Voigt + linear background; amplitude constrained > 0.

    The centre is searched over the WHOLE window (its bound is the window edge),
    so a fit that wants to leave the window shows up as a centre at the edge.
    Returns dict or None when no positive-amplitude fit exists.
    """
    xc = x - center
    n_x0 = 401
    x0s = np.linspace(-hw, hw, n_x0)
    fw_lo, fw_hi = 1.5 * step, max(hw, 2.0 * step)
    fwhms = np.geomspace(fw_lo, fw_hi, 14)
    sy, syy = y.sum(), (y * y).sum()
    sx, sxx, sxy = xc.sum(), (xc * xc).sum(), (xc * y).sum()
    n = float(x.size)
    best = None
    for eta in (0.0, 0.5, 1.0):
        for fw in fwhms:
            S = _pseudo_voigt(xc[None, :], x0s[:, None], fw, eta)   # (m, n)
            ss = (S * S).sum(1)
            s1 = S.sum(1)
            sxs = (S * xc[None, :]).sum(1)
            sys_ = (S * y[None, :]).sum(1)
            M = np.empty((n_x0, 3, 3))
            M[:, 0, 0] = ss
            M[:, 0, 1] = M[:, 1, 0] = s1
            M[:, 0, 2] = M[:, 2, 0] = sxs
            M[:, 1, 1] = n
            M[:, 1, 2] = M[:, 2, 1] = sx
            M[:, 2, 2] = sxx
            r = np.stack([sys_, np.full(n_x0, sy), np.full(n_x0, sxy)], axis=1)
            try:
                beta = np.linalg.solve(M, r[..., None])[..., 0]
            except np.linalg.LinAlgError:
                continue
            chi2 = syy - (beta * r).sum(1)
            chi2 = np.where(beta[:, 0] > 0, chi2, np.inf)
            i = int(np.argmin(chi2))
            if np.isfinite(chi2[i]) and (best is None or chi2[i] < best["chi2"]):
                x0 = float(x0s[i])
                # Sub-grid refinement: parabola through the chi2 minimum.
                if 0 < i < n_x0 - 1 and np.all(np.isfinite(chi2[i - 1:i + 2])):
                    c0, c1, c2 = chi2[i - 1], chi2[i], chi2[i + 1]
                    den = c0 - 2.0 * c1 + c2
                    if den > 0:
                        x0 += 0.5 * (c0 - c2) / den * (x0s[1] - x0s[0])
                best = {"chi2": float(chi2[i]), "x0": x0,
                        "fwhm": float(fw), "eta": eta, "amp": float(beta[i, 0]),
                        "fwhm_at_bound": bool(fw in (fwhms[0], fwhms[-1]))}
    if best is None:
        return None
    best["center_deg"] = center + best["x0"]
    return best


def _analyse_ring(x, y, ring, hw, step, lsd_um, px_um):
    c = ring["two_theta_deg"]
    out = {"hkl": ring["hkl"], "N": ring["N"], "d_A": round(ring["d_A"], 6),
           "two_theta_pred_deg": round(c, 5),
           "window_halfwidth_deg": round(hw, 5),
           "signal": False, "snr": None, "fitted": False, "edge_railed": False,
           "two_theta_fit_deg": None, "offset_deg": None, "offset_px": None,
           "note": ""}
    m = (x >= c - hw) & (x <= c + hw)
    xs, ys = x[m], y[m]
    if xs.size < 2 * MIN_WINDOW_BINS + 1:
        out["note"] = "unresolved: window too narrow for the data step"
        return out
    # Noise from a wider neighbourhood for a stable estimate.
    wide = (x >= c - 3 * hw) & (x <= c + 3 * hw)
    sigma = _noise_sigma(y[wide])
    coef = _robust_line(xs, ys, sigma)
    resid = ys - np.polyval(coef, xs)
    amp = float(resid.max())
    bg = float(np.polyval(coef, c))
    floor = max(SIGNAL_SIGMA * sigma, 2e-3 * abs(bg), 1e-12)
    out["snr"] = round(amp / sigma, 2) if sigma > 0 else None
    out["peak_above_background"] = round(amp, 6)
    out["background"] = round(bg, 6)
    out["signal"] = bool(amp > floor)
    if not out["signal"]:
        out["note"] = "no peak above background in window"
        return out
    fit = _fit_peak(xs, ys, c, hw, step)
    if fit is None:
        out["note"] = "no positive-amplitude fit"
        return out
    out["fitted"] = True
    out["fwhm_deg"] = round(fit["fwhm"], 6)
    out["eta"] = fit["eta"]
    out["two_theta_fit_deg"] = round(fit["center_deg"], 6)
    off = fit["center_deg"] - c
    out["offset_deg"] = round(off, 6)
    if lsd_um and px_um:
        out["offset_px"] = round(float(radius_px(fit["center_deg"], lsd_um, px_um)
                                       - radius_px(c, lsd_um, px_um)), 4)
    # Outer quarter of the window (|x0| > hw/2) includes the bound itself.
    if abs(off) > 0.5 * hw:
        out["edge_railed"] = True
        out["note"] = ("fitted centre in the outer quarter of its window "
                       "(railed) -- NOT an offset measurement")
    elif fit["fwhm_at_bound"]:
        out["note"] = "width at grid bound"
    return out


# ── main entry ──────────────────────────────────────────────────────────────
def check_calibrant_lineout(lineout_xy: str, param_file: str, *, max_rings: int = 40,
                            offset_tol_px: float = 0.25,
                            window_halfwidth_deg: float | None = None,
                            calibrant: str = "") -> dict:
    """Check a calibrant ``*_lineout.xy`` (2theta deg, intensity) against prediction.

    Verdicts: PASS | NO_SIGNAL | OFFSET | UNRELIABLE (plus NOT_CHECKED when
    nothing is checkable and ERROR on failure -- never raises).

    ``window_halfwidth_deg`` overrides the automatic window (0.45 x nearest
    neighbour spacing); it exists for tests and expert re-checks.
    """
    res = {"check": "calibrant_lineout", "lineout_file": str(lineout_xy),
           "param_file": str(param_file), "verdict": ERROR,
           "rings_checked": 0, "rings_with_signal": 0, "rings_fitted": 0,
           "rings_edge_railed": 0, "median_abs_offset_px": None,
           "median_abs_offset_deg": None, "offset_tol_px": offset_tol_px,
           "per_ring": [], "message": ""}
    cal = calibrant or "calibrant"
    try:
        g = calibrant_geometry(param_file)
        res["geometry"] = g
        missing = [k for k in ("wavelength_A", "lattice_a_A", "space_group")
                   if not g[k]]
        if missing:
            res["verdict"] = NOT_CHECKED
            res["message"] = ("parameter file does not state a calibrant lattice "
                              f"(missing {', '.join(missing)}); nothing checked")
            return res
        if g["space_group"] not in SUPPORTED_SPACE_GROUPS:
            res["verdict"] = NOT_CHECKED
            res["message"] = (f"space group {g['space_group']} not supported by the "
                              "lineout check (cubic 221/225/227/229 only)")
            return res
        x, y = read_lineout(lineout_xy)
        if x.size < 20:
            res["verdict"] = NOT_CHECKED
            res["message"] = f"lineout has only {x.size} data rows"
            return res
        step = float(np.median(np.diff(x)))
        if not step > 0:
            raise ValueError("lineout 2theta column is not increasing")
        res["two_theta_range_deg"] = [round(float(x[0]), 5), round(float(x[-1]), 5)]
        res["step_deg"] = round(step, 6)
        rings = predicted_rings(g["wavelength_A"], g["lattice_a_A"],
                                g["space_group"], float(x[-1]))
        tths = [r["two_theta_deg"] for r in rings]
        checked = []
        for i, r in enumerate(rings):
            if window_halfwidth_deg:
                hw = float(window_halfwidth_deg)
            else:
                gaps = []
                if i > 0:
                    gaps.append(tths[i] - tths[i - 1])
                if i + 1 < len(tths):
                    gaps.append(tths[i + 1] - tths[i])
                hw = 0.45 * min(gaps) if gaps else 50 * step
            if r["two_theta_deg"] - hw < x[0] or r["two_theta_deg"] + hw > x[-1]:
                continue
            checked.append((r, hw))
            if len(checked) >= max_rings:
                break
        per = [_analyse_ring(x, y, r, hw, step, g["lsd_um"], g["px_um"])
               for r, hw in checked]
        res["per_ring"] = per
        n = len(per)
        n_sig = sum(p["signal"] for p in per)
        fitted = [p for p in per if p["fitted"]]
        railed = [p for p in fitted if p["edge_railed"]]
        good = [p for p in fitted if not p["edge_railed"]]
        res.update(rings_checked=n, rings_with_signal=n_sig,
                   rings_fitted=len(fitted), rings_edge_railed=len(railed))
        if n == 0:
            res["verdict"] = NOT_CHECKED
            res["message"] = "no predicted ring lies inside the lineout range"
            return res
        if n_sig < max(1, math.ceil(NO_SIGNAL_FRACTION * n)):
            res["verdict"] = NO_SIGNAL
            res["message"] = NO_SIGNAL_MESSAGE.format(cal=cal, n_sig=n_sig, n=n)
            return res
        if good:
            offs_deg = np.abs([p["offset_deg"] for p in good])
            res["median_abs_offset_deg"] = round(float(np.median(offs_deg)), 6)
            if all(p["offset_px"] is not None for p in good):
                res["median_abs_offset_px"] = round(float(np.median(
                    np.abs([p["offset_px"] for p in good]))), 4)
        if not fitted or len(railed) * 2 > len(fitted):
            res["verdict"] = UNRELIABLE
            res["message"] = (
                f"{len(railed)}/{len(fitted)} ring fits put the centre in the outer "
                "quarter of their window (railed at the search bound). Railed fits "
                "are not offset measurements -- do not report them as offsets. Either "
                "the peaks are far from prediction (wrong wavelength/lattice/Lsd), "
                "or the lineout does not contain the expected rings.")
            return res
        med_px = res["median_abs_offset_px"]
        if med_px is None:
            # No Lsd/px: judge in degrees against one data step.
            ok = res["median_abs_offset_deg"] < step
            unit = f"{res['median_abs_offset_deg']:.4g} deg (tol 1 step {step:.4g} deg)"
        else:
            ok = med_px < offset_tol_px
            unit = f"{med_px:.3g} px (tol {offset_tol_px} px)"
        tail = (f"; {len(railed)} railed fit(s) excluded" if railed else "")
        if ok:
            res["verdict"] = PASS
            res["message"] = (f"{n_sig}/{n} predicted {cal} rings show signal; "
                              f"median |offset| over {len(good)} fitted rings = {unit}{tail}.")
        else:
            res["verdict"] = OFFSET
            res["message"] = (f"Peaks present ({n_sig}/{n} rings) but displaced from "
                              f"prediction: median |offset| over {len(good)} fitted rings "
                              f"= {unit}{tail}. The integration geometry (Lsd/BC/tilts/"
                              "wavelength) does not reproduce the calibrant ring positions.")
        return res
    except Exception as e:
        res["verdict"] = ERROR
        res["message"] = f"lineout check failed: {type(e).__name__}: {e}"
        return res
