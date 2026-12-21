"""Classify one calibrated 2-D diffraction pattern: what analysis does it call for?

Implements the decision tree in J. Almer's scattering-classification outline
(MPE/CSX projects, 2024), using calibrated geometry as the baseline:

  below threshold  -> stop (no sample signal in the calibrated area)
  amorphous        -> PDF / SAXS
  crystalline      -> identify phases from d-spacings; per phase and per ring,
                      judge the azimuthal intensity:
                        spotty   -> grain-resolved HEDM (MIDAS)
                        smooth   -> powder / Rietveld
                        textured -> powder with texture

The ring statistics follow his 2018 "Internal_dec18" study (variance vs mean of
the azimuthal intensity per hkl, with an FF-HEDM reconstruction as answer key)
and his median-vs-mean observation (a median over azimuth suppresses spots).
A rough grain size for a non-rotating measurement comes from Poisson counting of
spots per ring. Every threshold is a named, provisional value, returned with the
result, to be calibrated against the 2018 answer key.

Inputs are arrays: the frame as MIDAS read it and per-pixel R (pixels) and eta
(degrees) from MIDAS's forward geometry (_report_geometry_runner.py), so rings
are located with tilts, distortion and ImTransOpt. numpy only.
"""
from __future__ import annotations

import itertools
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

# Provisional thresholds (to be calibrated on internal_dec18).
THRESHOLDS = {
    "signal_sigma": 5.0,        # ring/peak must exceed background by this many noise sigma
    "sharp_fwhm_deg": 0.5,      # radial FWHM (2-theta) below this is a Bragg peak
    "lattice_scan": 0.01,       # per-phase lattice offset searched (fraction of d) before matching
    "lattice_scan_step": 0.0002,
    "lattice_scan_min_rings": 3,  # rings that must line up before an offset is kept
    "lattice_scan_min_gain": 2,   # ... and how many more than at the CIF lattice
    "lattice_scan_max_chance": 0.01,  # ... and that many hits must be this unlikely by chance
    "broad_fwhm_deg": 1.5,      # above this, a hump counts as amorphous scattering
    "smooth_cv": 0.10,          # noise-corrected azimuthal CV below this: smooth
    "texture_lowfreq": 0.5,     # share of variance in harmonics 1..8 for 'textured'
    "texture_median_mean": 0.6, # median/mean at or above this keeps it 'textured', not 'spotty'
    "spot_sigma": 5.0,          # azimuthal bin above ring median by this many sigma = spot
    "ring_snr_min": 3.0,        # ring mean / noise below this: not measurable
    "amorphous_q_min": 1.0,     # 1/A; broad features below this are small-angle, beamstop or air
                                # scatter, not an amorphous structure peak (internal_dec18 LSHR:
                                # humps at Q 0.55 and 1.6 inside the first ring were called amorphous)
    "dark_oversub_sigma": 3.0,  # median background below -this x pixel noise: dark over-subtracted
    "strong_peak_sigma": 3.0,   # unassigned peak taller than this x pixel noise counts as a real one
    "max_spot_fraction": 0.5,   # spots covering more of the ring than this: the merge correction
                                # n = runs/(1-f) exceeds 2x and the count is saturated. On LSHR
                                # 220/311 counted fewer runs than the grain map gives at zero
                                # acceptance while the floor test still said "resolved".
}


# ── crystallography (enough for phase matching) ─────────────────────────────

def _d_spacing(h, k, l, a, b, c, al, be, ga):
    al, be, ga = (math.radians(x) for x in (al, be, ga))
    ca, cb, cg = math.cos(al), math.cos(be), math.cos(ga)
    sa, sb, sg = math.sin(al), math.sin(be), math.sin(ga)
    v = a * b * c * math.sqrt(1 - ca**2 - cb**2 - cg**2 + 2 * ca * cb * cg)
    s11, s22, s33 = (b * c * sa) ** 2, (a * c * sb) ** 2, (a * b * sg) ** 2
    s12 = a * b * c * c * (ca * cb - cg)
    s23 = a * a * b * c * (cb * cg - ca)
    s13 = a * b * b * c * (cg * ca - cb)
    inv = (s11 * h * h + s22 * k * k + s33 * l * l + 2 * s12 * h * k + 2 * s23 * k * l
           + 2 * s13 * h * l) / v**2
    return 1.0 / math.sqrt(inv) if inv > 0 else float("inf")


def _allowed(sg: int, h: int, k: int, l: int) -> bool:
    if sg == 225:                                   # FCC
        return (h % 2 == k % 2 == l % 2)
    if sg == 229:                                   # BCC
        return (h + k + l) % 2 == 0
    if sg == 227:                                   # diamond
        if not (h % 2 == k % 2 == l % 2):
            return False
        return (h % 2 == 1) or (h + k + l) % 4 == 0
    if sg == 194:                                   # hcp: h-k = 3n with l odd is absent
        return not ((h - k) % 3 == 0 and l % 2 == 1)
    return True                                     # other groups: no extinctions applied


def ring_list(sg: int, lattice: Sequence[float], wavelength_A: float,
              two_theta_max_deg: float = 30.0, hmax: int = 8) -> List[Dict[str, Any]]:
    """Distinct reflections (merged by d) with multiplicity, up to 2theta_max."""
    a, b, c, al, be, ga = (list(lattice) + [None] * 6)[:6]
    b = b or a; c = c or a; al = al or 90.0; be = be or 90.0; ga = ga or 90.0
    groups: Dict[float, Dict[str, Any]] = {}
    for h, k, l in itertools.product(range(-hmax, hmax + 1), repeat=3):
        if (h, k, l) == (0, 0, 0) or not _allowed(sg, h, k, l):
            continue
        d = _d_spacing(h, k, l, a, b, c, al, be, ga)
        s = wavelength_A / (2 * d)
        if s >= 1:
            continue
        tth = 2 * math.degrees(math.asin(s))
        if tth > two_theta_max_deg:
            continue
        key = round(d, 4)
        g = groups.setdefault(key, {"d_A": d, "two_theta_deg": tth, "multiplicity": 0,
                                    "hkl": None})
        g["multiplicity"] += 1
        if 195 <= sg <= 230:
            lab = tuple(sorted((abs(h), abs(k), abs(l)), reverse=True))
        else:
            lab = (h, k, l) if min(h, k, l) >= 0 else None
        if lab is not None and (g["hkl"] is None or lab > g["hkl"]):
            g["hkl"] = lab
    out = sorted(groups.values(), key=lambda g: g["d_A"], reverse=True)
    for g in out:
        g["hkl"] = g["hkl"] or (0, 0, 0)
    return out


def parse_phases(spec: str) -> List[Dict[str, Any]]:
    """'Ni:225:3.52' or 'Ti:194:2.95,4.686' or 'name:sg:a,b,c,al,be,ga'; ';'-separated."""
    out = []
    for item in [s for s in (spec or "").split(";") if s.strip()]:
        parts = item.strip().split(":")
        if len(parts) != 3:
            raise ValueError(f"phase '{item}' must be name:spacegroup:lattice")
        name, sg, lat = parts[0].strip(), int(parts[1]), [float(x) for x in parts[2].split(",")]
        if sg in range(168, 195) and len(lat) == 2:
            lat = [lat[0], lat[0], lat[1], 90.0, 90.0, 120.0]
        out.append({"name": name, "space_group": sg, "lattice": lat})
    return out


# ── profiles ────────────────────────────────────────────────────────────────

def _robust_sigma(x: np.ndarray) -> float:
    x = x[np.isfinite(x)]
    if x.size < 3:
        return float("nan")
    return float(1.4826 * np.median(np.abs(np.diff(x))) / math.sqrt(2)) or float(np.std(x))


def radial_profiles(img, R, valid, r_max: Optional[float] = None):
    r = np.floor(R[valid]).astype(int)
    v = img[valid].astype(float)
    n = int(r.max()) + 1 if r_max is None else int(r_max) + 1
    keep = r < n
    r, v = r[keep], v[keep]
    cnt = np.bincount(r, minlength=n)
    mean = np.bincount(r, weights=v, minlength=n) / np.maximum(cnt, 1)
    mean[cnt == 0] = np.nan
    return np.arange(n) + 0.5, mean, cnt


def _baseline(y: np.ndarray, win: int = 51) -> np.ndarray:
    """Running low envelope (min filter then mean filter) as a background estimate."""
    yy = np.where(np.isfinite(y), y, np.nanmedian(y))
    half = win // 2
    pad = np.pad(yy, half, mode="edge")
    mins = np.array([pad[i:i + win].min() for i in range(len(yy))])
    k = np.ones(win) / win
    return np.convolve(np.pad(mins, half, mode="edge"), k, mode="valid")


def pixel_noise(img: np.ndarray, valid: np.ndarray) -> float:
    """Robust per-pixel noise from neighbouring-pixel differences (rings and spots
    barely affect a median of differences)."""
    d = np.diff(img, axis=1)[valid[:, 1:] & valid[:, :-1]]
    d = d[np.isfinite(d)]
    return float(1.4826 * np.median(np.abs(d - np.median(d))) / math.sqrt(2)) if d.size else float("nan")


MIN_BIN_PIXELS = 50
MIN_REL_HEIGHT = 0.0025
SHARP_WINDOW = 61


def _runmed(y: np.ndarray, win: int) -> np.ndarray:
    win = max(3, win | 1)
    yy = np.where(np.isfinite(y), y, np.nanmedian(y))
    pad = np.pad(yy, win // 2, mode="edge")
    return np.median(np.lib.stride_tricks.sliding_window_view(pad, win), axis=1)


def find_peaks(r, prof, sigma, thr, cnt=None, broad=False) -> List[Dict[str, float]]:
    """Peaks above a baseline. Sharp mode: profile minus a running median (narrow
    Bragg peaks stand out). Broad mode: running-median-smoothed profile minus a wide
    low envelope (amorphous humps). ``sigma`` is per-pixel noise; with ``cnt`` each
    radial bin's noise is sigma/sqrt(pixels in bin), and sparse bins are skipped."""
    if broad:
        sm = _runmed(prof, 31)
        base = _baseline(sm, win=max(101, (len(prof) // 3) | 1))
        ex = sm - base
    else:
        base = _runmed(prof, SHARP_WINDOW)
        ex = prof - base
        # A real Bragg peak also stands out against the local level, not only the
        # noise: this keeps the curvature of a broad hump from reading as a peak.
        ex = np.where(ex >= MIN_REL_HEIGHT * np.abs(base), ex, np.nan)
    if cnt is None:
        sig_bin = np.full(len(ex), sigma)
    else:
        sig_bin = sigma / np.sqrt(np.maximum(cnt, 1))
        ex = np.where(cnt >= MIN_BIN_PIXELS, ex, np.nan)
    peaks = []
    i, n = 1, len(ex)
    while i < n - 1:
        if np.isfinite(ex[i]) and ex[i] > thr * sig_bin[i] and ex[i] >= np.nan_to_num(ex[i - 1], nan=-np.inf) \
                and ex[i] >= np.nan_to_num(ex[i + 1], nan=-np.inf):
            start = i
            # A noise wiggle on a peak's rising flank is itself a local maximum; its
            # half-height window then spans the real peak, reads as "too wide", and
            # the real peak is skipped (internal_dec18 file 45 lost 111 and 200 this
            # way). Re-centre on the highest sample inside the window until stable.
            while True:
                half = ex[i] / 2
                lo = i
                while lo > 0 and np.isfinite(ex[lo]) and ex[lo] > half:
                    lo -= 1
                hi = i
                while hi < n - 1 and np.isfinite(ex[hi]) and ex[hi] > half:
                    hi += 1
                # Forward only: a wiggle on the falling flank of a peak already
                # recorded must not walk back onto it (that loops forever).
                top = i + int(np.nanargmax(ex[i:hi + 1]))
                if ex[top] <= ex[i]:
                    break
                i = top
            # In sharp mode a feature as wide as the median window is not resolved by
            # the detrend (it is the flattened top of a broad hump): skip it.
            if broad or (hi - lo) <= SHARP_WINDOW // 3:
                peaks.append({"r_px": float(r[i]), "height": float(ex[i]), "fwhm_px": float(hi - lo)})
            i = max(hi, start) + 1
        else:
            i += 1
    return peaks


def ring_azimuth(img, R, eta, valid, r0: float, half_w: float, eta_bin: float,
                 exclude=()):
    """Azimuthal profile of a ring (mean in r0±half_w per eta bin) minus the local
    background from flanking annuli in the same eta bin; noise per bin from the flanks.
    ``exclude``: (radius, half_width) of other rings, kept out of the flanks so a
    neighbouring peak is not taken as this ring's background."""
    nb = int(round(360.0 / eta_bin))
    e = np.floor(((eta + 180.0) % 360.0) / eta_bin).astype(int).clip(0, nb - 1)
    ring = valid & (np.abs(R - r0) <= half_w)
    flank = valid & (np.abs(R - r0) > half_w + 1) & (np.abs(R - r0) <= 3 * half_w + 2)
    for rk, wk in exclude:
        if abs(rk - r0) > 1e-6:
            flank &= np.abs(R - rk) > wk + 1

    def stat(mask):
        idx, val = e[mask], img[mask].astype(float)
        c = np.bincount(idx, minlength=nb)
        s = np.bincount(idx, weights=val, minlength=nb)
        s2 = np.bincount(idx, weights=val * val, minlength=nb)
        m = s / np.maximum(c, 1)
        var = s2 / np.maximum(c, 1) - m * m
        m[c == 0] = np.nan
        return m, np.maximum(var, 0), c

    mr, _, cr = stat(ring)
    mf, vf, cf = stat(flank)
    prof = mr - mf
    noise = np.sqrt(vf / np.maximum(cr, 1))
    # Bins the detector edge (or a mask) cuts short average only part of the ring.
    full = np.median(cr[cr > 0]) if (cr > 0).any() else 0
    prof[(cr < 0.7 * full) | (cf == 0)] = np.nan
    return prof, noise


MIN_COVERAGE = 0.1
CONTROL_STEPS = (2, 3, 4, 5, 6)   # control annuli at r0 +/- k (2 half_w + 2)
MIN_CONTROLS = 3


def _spot_runs(prof: np.ndarray, noise: np.ndarray) -> Optional[Tuple[int, float]]:
    """Spots on an azimuthal profile, counted as ring_metrics counts them (runs of
    bins above the ring floor + spot_sigma x noise), with the covered fraction."""
    ok = np.isfinite(prof)
    if ok.sum() < 20 or ok.mean() < MIN_COVERAGE:
        return None
    sig = float(np.median(noise[ok]))
    if not sig > 0:
        return None
    above = np.where(ok, prof > np.median(prof[ok]) + THRESHOLDS["spot_sigma"] * sig, False)
    return int(np.sum(above & ~np.roll(above, 1))), float(ok.mean())


def ring_spot_test(img, R, eta, valid, r0: float, half_w: float, eta_bin: float,
                   avoid: Sequence[float] = (), exclude=()) -> Optional[Dict[str, Any]]:
    """Does the annulus at r0 hold more spots than empty annuli beside it?

    A frame with few grains in the beam (small beam, one still frame) puts a handful
    of spots on each ring: the ring barely lifts the azimuthal mean, so the radial
    peak search misses it, and a single stray spot at another radius makes a radial
    "peak" of its own. Counting spots at the predicted radius against control annuli
    at r0 +/- k(2 half_w + 2), clear of every predicted ring (``avoid``), tests the
    ring with the same counting rule on both sides, so hot pixels, zingers and
    diffuse speckle cancel. Significant when the ring's count is at least 3 and
    exceeds the controls' mean by 3 Poisson sigma and by 3x their spread.
    Returns None when fewer than MIN_CONTROLS controls are usable."""
    step = 2 * half_w + 2
    rmax = float(np.max(R[valid])) if valid.any() else 0.0
    radii = []
    for k in CONTROL_STEPS:
        for sgn in (-1, 1):
            rc = r0 + sgn * k * step
            if rc - 3 * half_w - 2 <= 0 or rc + half_w > rmax:
                continue
            if any(abs(rc - ra) < 2 * step for ra in avoid):
                continue
            radii.append(rc)
    if len(radii) < MIN_CONTROLS:
        return None
    reach = max(abs(rc - r0) for rc in radii) + 3 * half_w + 3
    sel = valid & (np.abs(R - r0) <= reach)
    im, rr, ee, vv = img[sel], R[sel], eta[sel], np.ones(int(sel.sum()), bool)
    ring = _spot_runs(*ring_azimuth(im, rr, ee, vv, r0, half_w, eta_bin, exclude=exclude))
    if ring is None:
        return None
    rates = []
    for rc in radii:
        c = _spot_runs(*ring_azimuth(im, rr, ee, vv, rc, half_w, eta_bin,
                                     exclude=[(ra, half_w) for ra in avoid]))
        if c is not None:
            rates.append(c[0] / c[1])
    if len(rates) < MIN_CONTROLS:
        return None
    n, cov = ring
    exp = float(np.mean(rates)) * cov
    sd = float(np.std(rates, ddof=1)) * cov
    thr = max(3.0, exp + 3 * math.sqrt(exp + 1.0), exp + 3 * sd)
    return {"spots": n, "control_mean": exp, "control_sd": sd, "threshold": thr,
            "n_controls": len(rates), "significant": bool(n >= thr)}


def ring_metrics(prof: np.ndarray, noise: np.ndarray, eta_bin: float,
                 spots_confirmed: bool = False) -> Dict[str, Any]:
    """Per-ring statistics and class. ``spots_confirmed``: the ring's spots already
    beat neighbouring control annuli (ring_spot_test), so a ring whose MEAN is below
    ring_snr_min is still a ring: sparse spots on an empty floor, i.e. spotty."""
    ok = np.isfinite(prof)
    p, s = prof[ok], noise[ok]
    out: Dict[str, Any] = {"coverage": float(ok.mean()), "eta_bin_deg": eta_bin}
    if p.size < 20 or ok.mean() < MIN_COVERAGE:
        out["class"] = "not measurable"
        out["reason"] = "too little azimuthal coverage"
        return out
    mean, med = float(np.mean(p)), float(np.median(p))
    sig = float(np.median(s)) if s.size else float("nan")
    var = float(np.var(p))
    out.update(mean=mean, median=med, variance=var, noise=sig,
               snr=mean / sig if sig > 0 else float("inf"))
    sparse = False
    if not (mean > 0) or out["snr"] < THRESHOLDS["ring_snr_min"]:
        if not spots_confirmed:
            out["class"] = "not measurable"
            out["reason"] = f"ring signal/noise {out['snr']:.2g} below {THRESHOLDS['ring_snr_min']}"
            return out
        sparse = True
        mean = max(mean, 1e-12)
    cv = math.sqrt(max(var - sig * sig, 0.0)) / mean
    # Share of the azimuthal variance that survives smoothing over ~1/16 of a turn
    # (harmonics up to ~8): texture is slow, spots are sharp. Gap-aware.
    nb = len(prof)
    k = max(3, int(round(nb / 16)) | 1)
    w = np.ones(k)
    filled = np.where(ok, prof, 0.0)
    num = np.convolve(np.concatenate([filled[-k:], filled, filled[:k]]), w, "same")[k:-k]
    den = np.convolve(np.concatenate([ok[-k:], ok, ok[:k]]).astype(float), w, "same")[k:-k]
    smooth = np.where(den > 0, num / np.maximum(den, 1e-12), np.nan)[ok]
    lowf = float(np.var(smooth) / var) if var > 0 else 0.0
    thr = med + THRESHOLDS["spot_sigma"] * max(sig, 1e-12)
    above = np.where(ok, prof > thr, False)
    runs = int(np.sum(above & ~np.roll(above, 1)))
    # Spots can be counted only where the ring returns to background between them.
    # The same detection level decides both: if the ring's floor (median) is itself
    # above spot_sigma x noise, the "spots" are fluctuations on continuous
    # diffraction and their number says nothing about grains.
    floor_sigma = med / sig if sig > 0 else float("inf")
    frac = float(above[ok].mean())
    floor_ok = floor_sigma <= THRESHOLDS["spot_sigma"]
    saturated = frac > THRESHOLDS["max_spot_fraction"]
    resolved = floor_ok and not saturated
    # Mean azimuthal extent of one counted run (deg): two spots closer than this plus
    # one bin are counted as one, which a forward model must reproduce to compare.
    spot_w = float(frac * ok.mean() * 360.0 / runs) if runs else None
    # How well the floor is known, from the data: the spread of the floor between
    # sectors of the ring (same 1/16-turn scale as the texture test) gives its
    # standard error, uneven background and texture included. Within two standard
    # errors of the cut-off the resolved/overlapped call is borderline.
    sec = [np.nanmedian(x) for x in np.array_split(prof, 16) if np.isfinite(x).sum() >= 5]
    floor_se = (float(np.std(sec, ddof=1)) / math.sqrt(len(sec)) / sig
                if len(sec) >= 4 and sig > 0 else float("nan"))
    borderline = bool(np.isfinite(floor_se)
                      and abs(floor_sigma - THRESHOLDS["spot_sigma"]) <= 2 * floor_se)
    # Randomly placed spots merge: with a covered fraction f, the separate runs seen
    # are n (1 - f) (Poisson coverage), so n = runs / (1 - f).
    n_corr = runs / (1.0 - frac) if resolved and frac < 1.0 else None
    out.update(cv=cv, median_over_mean=med / mean, lowfreq_fraction=lowf,
               spot_fraction=frac, n_spots=runs, floor_sigma=floor_sigma,
               spot_counting="resolved" if resolved else "overlapped",
               floor_sigma_se=floor_se, spot_counting_borderline=borderline,
               spot_eta_width_deg=spot_w,
               counting_limit=("floor" if not floor_ok else
                               "spot_fraction" if saturated else None),
               n_spots_corrected=n_corr,
               kurtosis=float(np.mean((p - mean) ** 4) / var**2 - 3) if var > 0 else 0.0)
    if sparse:
        out["class"] = "spotty"
        out["sparse"] = True
    elif cv < THRESHOLDS["smooth_cv"]:
        out["class"] = "smooth"
    elif lowf >= THRESHOLDS["texture_lowfreq"] and med / mean >= THRESHOLDS["texture_median_mean"]:
        out["class"] = "textured"
    else:
        out["class"] = "spotty"
    return out


def grain_size_estimate(n_spots: int, multiplicity: int, two_theta_deg: float,
                        coverage: float, volume_um3: float, omega_range_deg: float,
                        acceptance_deg: Optional[float] = None) -> Dict[str, Any]:
    """Poisson counting: a grain diffracts into a ring when one of its m plane
    normals lies within the band swept around the Bragg condition, of average
    angular width a + (2/pi) * omega_range: an acceptance a counts in full, a
    rotation sweeps normals near the rotation axis slowly (|sin eta| on average 2/pi;
    checked against MIDAS's forward model, midas-diffract). Diffracting fraction
    p = m cos(theta) (a + 2 omega/pi) / 2 for random texture. Grains in the beam
    N = n_spots / (p * coverage); grain diameter from V / N.

    ``acceptance_deg`` (beam divergence + mosaic spread + energy spread) is not
    guessed. Unknown on a still frame -> no estimate (the window would be all
    assumption). Unknown with rotation -> the rotation alone is used and the
    diameter is a LOWER bound (a wider true window means fewer, larger grains).
    Returns {"grain_diameter_um": ...} or {"unavailable": reason}."""
    if not n_spots or n_spots <= 0 or volume_um3 <= 0 or multiplicity < 1 or coverage <= 0:
        return {"unavailable": "no spots, volume or ring coverage to count from"}
    om = max(omega_range_deg, 0.0)
    if acceptance_deg is None and om == 0:
        return {"unavailable": "still frame with unknown angular acceptance: the diffracting "
                               "window, and so the grain size, would be pure assumption "
                               "(pass acceptance_deg, or use a rotation of known range)"}
    acc = float(acceptance_deg) if acceptance_deg is not None else 0.0
    window = acc + 2.0 / math.pi * om
    if window <= 0:
        return {"unavailable": "zero angular window"}
    delta = math.radians(window)
    p = multiplicity * math.cos(math.radians(two_theta_deg / 2)) * delta / 2
    n_grains = n_spots / (p * coverage)
    d = (6 * volume_um3 / (math.pi * n_grains)) ** (1 / 3)
    out = {"diffracting_fraction": p, "grains_in_beam": n_grains, "grain_diameter_um": d,
           "window_deg": window, "omega_range_deg": om, "acceptance_deg": acceptance_deg,
           "diameter_is_lower_bound": acceptance_deg is None}
    if acceptance_deg is None:
        out["assumption"] = (f"angular acceptance unknown, window = rotation {om:g} deg only "
                             "(effective 2/pi of it); a true acceptance a raises the diameter by "
                             "((2 omega/pi + a) / (2 omega/pi))^(1/3)")
    return out


# ── the decision ────────────────────────────────────────────────────────────

def _tth_of_d(d: float, wavelength_A: float) -> float:
    x = wavelength_A / (2 * d)
    return 2 * math.degrees(math.asin(x)) if 0 < x < 1 else float("nan")


def shift_ring(rg: Dict[str, Any], offset: float, wavelength_A: float) -> Dict[str, Any]:
    """The ring with its d scaled by (1 + offset)."""
    d = rg["d_A"] * (1 + offset)
    return {**rg, "d_A": d, "two_theta_deg": _tth_of_d(d, wavelength_A),
            "d_A_cif": rg["d_A"]}


def _binom_tail(n: int, p: float, k: int) -> float:
    """P(X >= k) for X ~ Binomial(n, p)."""
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    return float(sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k, n + 1)))


def lattice_offset(ring_d: Sequence[float], peak_d: Sequence[float], wavelength_A: float,
                   tol_deg: float, scan: Optional[float] = None,
                   step: Optional[float] = None) -> Dict[str, Any]:
    """Fractional d offset in [-scan, scan] that lines up the most predicted rings
    with measured peaks (within tol_deg in 2theta); ties go to the smaller summed
    miss, then the smaller offset. The offset is kept only when at least
    THRESHOLDS["lattice_scan_min_rings"] rings line up AND that is
    THRESHOLDS["lattice_scan_min_gain"] more than at the CIF value: a weak phase
    searched over +-1% always finds a couple of chance peaks somewhere."""
    scan = THRESHOLDS["lattice_scan"] if scan is None else scan
    step = THRESHOLDS["lattice_scan_step"] if step is None else step
    pk = np.array([_tth_of_d(d, wavelength_A) for d in peak_d], float)
    rd = np.asarray(ring_d, float)
    out = {"offset": 0.0, "rings_matched": 0, "rings_matched_at_zero": 0, "searched": scan}
    if pk.size == 0 or rd.size == 0:
        return out
    best = None
    n_steps = int(round(scan / step)) if step > 0 else 0
    for k in range(-n_steps, n_steps + 1):
        s = k * step
        t = np.array([_tth_of_d(d * (1 + s), wavelength_A) for d in rd])
        miss = np.nanmin(np.abs(t[:, None] - pk[None, :]), axis=1)
        hit = miss <= tol_deg
        n = int(hit.sum())
        key = (n, -float(miss[hit].sum()) if n else 0.0, -abs(s))
        if k == 0:
            out["rings_matched_at_zero"] = n
        if best is None or key > best[0]:
            best = (key, s)
    n = best[0][0]
    # Chance test: a ring lands within tol of SOME peak with probability p (peak
    # density x window); the scan tries ~K independent offsets. Keep the offset only
    # when n hits among the rings in range is unlikely by chance at any of them.
    t0 = np.array([_tth_of_d(d, wavelength_A) for d in rd])
    lo, hi = float(np.nanmin(pk)) - tol_deg, float(np.nanmax(pk)) + tol_deg
    in_range = int(np.sum((t0 >= lo) & (t0 <= hi)))
    p_hit = min(1.0, pk.size * 2 * tol_deg / max(hi - lo, tol_deg))
    k_trials = max(1.0, 2 * scan * float(np.nanmedian(t0)) / max(tol_deg, 1e-9))
    p_chance = min(1.0, k_trials * _binom_tail(in_range, p_hit, n))
    out["chance_probability"] = round(p_chance, 6)
    if (n >= THRESHOLDS["lattice_scan_min_rings"]
            and n >= out["rings_matched_at_zero"] + THRESHOLDS["lattice_scan_min_gain"]
            and p_chance <= THRESHOLDS["lattice_scan_max_chance"]):
        out.update(offset=round(best[1], 6), rings_matched=n)
    else:
        out["rings_matched"] = out["rings_matched_at_zero"]
    return out


def classify(img: np.ndarray, R: np.ndarray, eta: np.ndarray, valid: np.ndarray, *,
             wavelength_A: float, lsd_um: float, px_um: float,
             phases: Sequence[Dict[str, Any]] = (), eta_bin_deg: float = 0.25,
             beam_um: Tuple[float, float] = (0.0, 0.0), thickness_um: float = 0.0,
             omega_range_deg: float = 0.0, acceptance_deg: Optional[float] = None,
             sample_width_um: Optional[float] = None) -> Dict[str, Any]:
    def tth(r_px):
        return math.degrees(math.atan(r_px * px_um / lsd_um))

    def r_of(tth_deg):
        return lsd_um * math.tan(math.radians(tth_deg)) / px_um

    valid = valid & np.isfinite(img) & np.isfinite(R) & np.isfinite(eta)
    r, prof, cnt = radial_profiles(img, R, valid)
    sigma = pixel_noise(img, valid)
    peaks = find_peaks(r, prof, sigma, THRESHOLDS["signal_sigma"], cnt)
    for pk in peaks:
        pk["two_theta_deg"] = tth(pk["r_px"])
        pk["fwhm_deg"] = tth(pk["r_px"] + pk["fwhm_px"] / 2) - tth(pk["r_px"] - pk["fwhm_px"] / 2)
        pk["d_A"] = wavelength_A / (2 * math.sin(math.radians(pk["two_theta_deg"] / 2)))
    humps = find_peaks(r, prof, sigma, THRESHOLDS["signal_sigma"], cnt, broad=True)
    for pk in humps:
        pk["two_theta_deg"] = tth(pk["r_px"])
        pk["fwhm_deg"] = tth(pk["r_px"] + pk["fwhm_px"] / 2) - tth(pk["r_px"] - pk["fwhm_px"] / 2)
    sharp = [p for p in peaks if p["fwhm_deg"] < THRESHOLDS["sharp_fwhm_deg"]]
    broad_all = [p for p in humps if p["fwhm_deg"] >= THRESHOLDS["broad_fwhm_deg"]]
    for p in broad_all:
        p["q_inv_A"] = 4 * math.pi * math.sin(math.radians(p["two_theta_deg"] / 2)) / wavelength_A
    small_angle = [p for p in broad_all if p["q_inv_A"] < THRESHOLDS["amorphous_q_min"]]
    broad = [p for p in broad_all if p["q_inv_A"] >= THRESHOLDS["amorphous_q_min"]]
    # A halo is a maximum of the profile itself. The falling tail of beamstop or
    # air scatter leaves "humps" against a fitted baseline that are only slopes.
    sm = _runmed(np.nan_to_num(prof, nan=np.nanmedian(prof)), 15)
    slopes = []
    for p in broad:
        # The finder's centre is approximate, so ask whether the profile peaks
        # INSIDE the feature's FWHM span rather than at one end of it.
        i = int(np.argmin(np.abs(r - p["r_px"])))
        w = max(3, int(p["fwhm_px"] / 2))
        lo, hi = max(0, i - w), min(len(sm) - 1, i + w)
        j = lo + int(np.argmax(sm[lo:hi + 1]))
        if not (lo < j < hi):
            slopes.append(p)
    broad = [p for p in broad if p not in slopes]
    bg = float(np.nanmedian(img[valid])) if valid.any() else float("nan")
    result: Dict[str, Any] = {"thresholds": dict(THRESHOLDS), "pixel_noise": sigma,
                              "peaks": peaks, "background_median": bg}
    warnings: List[str] = []
    if math.isfinite(bg) and bg < -THRESHOLDS["dark_oversub_sigma"] * sigma:
        warnings.append(f"Median background {bg:.1f} counts is below zero by more than "
                        f"{THRESHOLDS['dark_oversub_sigma']:g}x pixel noise: the dark is over-"
                        "subtracted (different exposure or detector state?). Broad features "
                        "are not trusted as amorphous scattering.")
        broad = []
    if slopes:
        warnings.append(f"{len(slopes)} broad feature(s) lie on a falling slope, not a maximum "
                        "of the radial profile: not counted as amorphous.")
    if small_angle:
        warnings.append(f"{len(small_angle)} broad feature(s) below Q {THRESHOLDS['amorphous_q_min']:g} "
                        "1/A (small-angle, beamstop or air scatter) not counted as amorphous.")
    result["broad_features"] = broad
    result["small_angle_features"] = small_angle + slopes
    result["warnings"] = warnings
    two_theta_max = tth(float(np.nanmax(R[valid]))) if valid.any() else 30.0
    tol = max(tth(3.0) - tth(0.0), 0.02)
    ring_sets = [ring_list(ph["space_group"], ph["lattice"], wavelength_A, two_theta_max)
                 for ph in phases]
    # A real sample's lattice sits a little off the CIF (composition, strain,
    # temperature, energy). Without an offset a ring 0.25% off misses its peak and
    # another phase's ring takes it (mpe_dec26 grid: Fe 211 given to Ti_hcp 004).
    offsets = []
    for i, rs in enumerate(ring_sets):
        off = lattice_offset([rg["d_A"] for rg in rs], [p["d_A"] for p in sharp], wavelength_A, tol)
        offsets.append(off)
        if off["offset"]:
            ring_sets[i] = [shift_ring(rg, off["offset"], wavelength_A) for rg in rs]
    # Every predicted ring of every candidate phase: control annuli stay clear of them.
    avoid = sorted({round(r_of(rg["two_theta_deg"]), 2) for rs in ring_sets for rg in rs})
    widths = [p["fwhm_px"] for p in sharp]
    # Half width for a ring the radial search did not find: the frame's own peak width.
    hw_default = max(3.0, 0.6 * float(np.median(widths))) if widths else 3.0

    def ebin_for(r0, half_w):
        # At least ~60 pixels per azimuthal bin, so pixel sampling of a narrow
        # ring is not mistaken for spottiness; spots are counted as runs anyway.
        return max(eta_bin_deg, math.degrees(60.0 / (max(r0, 1.0) * 2 * half_w)))

    def add_grain_estimate(m, rg):
        if m.get("class") != "spotty":
            return
        if not (beam_um[0] > 0 and beam_um[1] > 0 and thickness_um > 0):
            m["grain_estimate_unavailable"] = "beam size and thickness not given"
        elif m.get("spot_counting") != "resolved":
            m["grain_estimate_unavailable"] = (
                f"spots overlap into continuous diffraction (ring floor "
                f"{m['floor_sigma']:.0f}x noise): counting cannot resolve grains; "
                "use a smaller beam, fewer frames, or FF-HEDM"
                if m.get("counting_limit") != "spot_fraction" else
                f"spots cover {100 * m['spot_fraction']:.0f}% of the ring: too many merge "
                "for the count to be corrected; use a smaller beam or fewer frames")
        else:
            g = grain_size_estimate(m["n_spots_corrected"], rg["multiplicity"],
                                    rg["two_theta_deg"], m["coverage"],
                                    # a beam wider than the sample lights only its width
                                    (min(beam_um[0], sample_width_um) if sample_width_um
                                     else beam_um[0]) * beam_um[1] * thickness_um,
                                    omega_range_deg, acceptance_deg)
            if "unavailable" in g:
                m["grain_estimate_unavailable"] = g["unavailable"]
            else:
                g["n_spots_counted"] = m["n_spots"]
                g["n_spots_corrected"] = m["n_spots_corrected"]
                if m.get("spot_counting_borderline"):
                    g["caution"] = ("spot counting is borderline (ring floor near the "
                                    "cut-off): the spots may be partly overlapped")
                m["grain_estimate"] = g

    def not_found(rg, reason, st=None):
        x = {"hkl": list(rg["hkl"]), "d_A": rg["d_A"], "two_theta_deg": rg["two_theta_deg"],
             "multiplicity": rg["multiplicity"], "r_px": r_of(rg["two_theta_deg"]),
             "class": "not found", "reason": reason}
        if st is not None:
            x["spot_test"] = st
        return x

    phase_results = []
    claimed = set()
    peak_owner: Dict[int, str] = {}
    ring_positions: List[Tuple[str, float]] = []
    for ph, rings, off in zip(phases, ring_sets, offsets):
        others_all = [(p["r_px"], max(3.0, 0.6 * p["fwhm_px"])) for p in sharp]
        ring_out = []
        n_missing = 0
        for rg in rings:
            r0 = r_of(rg["two_theta_deg"])
            near = sorted((i for i, p in enumerate(sharp)
                           if abs(p["two_theta_deg"] - rg["two_theta_deg"]) <= tol),
                          key=lambda i: abs(sharp[i]["two_theta_deg"] - rg["two_theta_deg"]))
            pk = sharp[near[0]] if near else None
            half_w = max(3.0, 0.6 * pk["fwhm_px"]) if pk else hw_default
            ebin = ebin_for(r0, half_w)
            others = [o for o in others_all if not (pk and o[0] == pk["r_px"])]
            st = ring_spot_test(img, R, eta, valid, r0, half_w, ebin, avoid=avoid, exclude=others)
            if pk is None:
                if not (st and st["significant"]):
                    n_missing += 1
                    why = f"no sharp peak within {tol:.3f} deg of the predicted position"
                    if st is not None:
                        why += (f", and {st['spots']} spot(s) at that radius against "
                                f"{st['control_mean']:.1f} expected from neighbouring annuli")
                    ring_out.append(not_found(rg, why, st))
                    continue
            aprof, noise = ring_azimuth(img, R, eta, valid, r0, half_w, ebin, exclude=others)
            m = ring_metrics(aprof, noise, ebin,
                             spots_confirmed=bool(st and st["significant"]))
            # A radial "peak" that is one stray spot: the ring holds no more spots than
            # empty annuli beside it. Only spotty rings are tested this way; a smooth
            # powder ring has no spots and is matched by its mean.
            if pk is not None and m.get("class") == "spotty" and st is not None \
                    and not st["significant"]:
                n_missing += 1
                ring_out.append(not_found(
                    rg, f"a radial peak sits at the position, but the ring holds {st['spots']} "
                        f"spot(s) against {st['control_mean']:.1f} expected from neighbouring "
                        "annuli: a chance coincidence", st))
                continue
            if pk is not None:
                claimed.update(near)
                m["_peak_i"] = near[0]
            m.update(d_A=rg["d_A"], two_theta_deg=rg["two_theta_deg"],
                     multiplicity=rg["multiplicity"], r_px=r0, hkl=list(rg["hkl"]),
                     peak_fwhm_px=float(pk["fwhm_px"]) if pk else None,
                     found_by="radial peak" if pk else "spot test")
            if st is not None:
                m["spot_test"] = st
                if m.get("n_spots") is not None:
                    # Spots the same counting rule finds in empty annuli: part of every
                    # count is noise (zingers, hot pixels), not grains.
                    m["n_spots_background"] = st["control_mean"]
            add_grain_estimate(m, rg)
            ge, bgn = m.get("grain_estimate"), m.get("n_spots_background")
            if ge and bgn and m.get("n_spots") and bgn > 0.1 * m["n_spots"]:
                ge["caution"] = ((ge.get("caution", "") + "; ") if ge.get("caution") else "") + (
                    f"empty annuli beside the ring hold {bgn:.1f} spots by the same rule, "
                    f"{100 * bgn / m['n_spots']:.0f}% of the {m['n_spots']} counted: the grain "
                    "count is high by about that share")
            m["_profile"] = aprof
            ring_out.append(m)
        ring_out.sort(key=lambda x: x["two_theta_deg"])
        found = [x for x in ring_out if x["class"] not in ("not measurable", "not found")]
        if not found:
            phase_results.append({"name": ph["name"], "space_group": ph["space_group"],
                                  "lattice": list(ph["lattice"]), "matched_rings": 0,
                                  "predicted_rings": len(rings), "rings_not_found": n_missing,
                                  "class": "absent", "lattice_offset": off,
                                  "rings": [{k: v for k, v in x.items() if k not in ("_profile", "_peak_i")}
                                            for x in ring_out],
                                  "grain_diameter_um_median": None})
            continue
        # A ring at the same position as an earlier phase's ring (gamma-prime
        # fundamentals coincide with the matrix) says nothing about this phase.
        # The same measured peak claimed by an earlier phase is shared too.
        for x in ring_out:
            other = peak_owner.get(x.get("_peak_i")) or next(
                (n for n, t in ring_positions if abs(t - x["two_theta_deg"]) <= tol), None)
            if other:
                x["shared_with"] = other
        ring_positions.extend((ph["name"], x["two_theta_deg"]) for x in found)
        for x in found:
            if x.get("_peak_i") is not None:
                peak_owner.setdefault(x["_peak_i"], ph["name"])
        own = [x for x in ring_out if not x.get("shared_with")]
        classes = [x["class"] for x in own if x["class"] not in ("not measurable", "not found")]
        # Rings that were looked at and are empty, beside empty control annuli.
        tested_empty = [x for x in own if x["class"] == "not found" and x.get("spot_test")]
        testable = [x for x in own if x["class"] != "not measurable"
                    and (x["class"] != "not found" or x.get("spot_test"))]
        if not own:
            pclass = "not distinguishable (every ring coincides with another phase)"
        elif not classes:
            pclass = ("not detected (its own rings are below noise)"
                      if any(x.get("shared_with") for x in ring_out) else "not measurable")
        elif testable and testable[0] in tested_empty and len(classes) < len(testable) / 2:
            # Its lowest-angle ring (the most likely to diffract: low order, strong
            # structure factor) is empty and fewer than half its rings show spots:
            # what matched is chance spots, not the phase.
            pclass = (f"doubtful ({len(classes)} of {len(testable)} testable rings show spots, "
                      f"not its first ring {tuple(testable[0]['hkl'])})")
        else:
            top = max(set(classes), key=classes.count)
            # A clear majority (>= 2/3 of measurable rings) decides; otherwise say mixed.
            pclass = top if classes.count(top) >= 2 * len(classes) / 3 else (
                f"mixed ({', '.join(f'{c}: {classes.count(c)}' for c in sorted(set(classes)))})")
        diam = [x["grain_estimate"]["grain_diameter_um"] for x in ring_out if x.get("grain_estimate")]
        phase_results.append({"name": ph["name"], "space_group": ph["space_group"],
                              "lattice": list(ph["lattice"]), "matched_rings": len(classes), "predicted_rings": len(rings),
                              "rings_shared": sum(1 for x in ring_out if x.get("shared_with")),
                              "rings_not_found": n_missing,
                              "rings_found_by_spot_test": sum(1 for x in found if x.get("found_by") == "spot test"),
                              "class": pclass, "lattice_offset": off,
                              "rings": [{k: v for k, v in x.items() if k != "_peak_i"} for x in ring_out],
                              "grain_diameter_um_median": (float(np.median(diam))
                                                           if diam and not pclass.startswith("doubtful") else None)})
    present = [pr for pr in phase_results
               if pr["class"] not in ("absent",) and not pr["class"].startswith(("doubtful", "not "))]
    if not sharp and not broad and not present:
        result.update(category="below_threshold", phases=phase_results,
                      recommendation="No analysis: no signal above background in the calibrated "
                                     "area (sample out of the beam, beam off, or too weak).")
        return result
    if broad and not sharp and not present:
        result.update(category="amorphous", phases=phase_results,
                      recommendation="Amorphous scattering only: PDF (compute_pair_distribution) "
                                     "or a SAXS fit; no Bragg analysis.")
        return result
    unassigned = [p for i, p in enumerate(sharp) if i not in claimed]
    # A strong unassigned radial peak suggests another phase only if it is a ring:
    # more spots at that radius than in empty annuli beside it. On a sparse frame a
    # single bright spot makes a radial "peak" by itself.
    strong_unassigned = []
    for p in unassigned:
        if p.get("height", 0) < THRESHOLDS["strong_peak_sigma"] * sigma:
            continue
        hw = max(3.0, 0.6 * p["fwhm_px"])
        st = ring_spot_test(img, R, eta, valid, p["r_px"], hw, ebin_for(p["r_px"], hw),
                            avoid=avoid, exclude=[o for o in [(q["r_px"], max(3.0, 0.6 * q["fwhm_px"]))
                                                              for q in sharp] if o[0] != p["r_px"]])
        if st is not None:
            p["spot_test"] = st
        if st is None or st["significant"] or st["spots"] == 0:
            strong_unassigned.append(p)

    recs = []
    for pr in phase_results:
        c = pr["class"]
        if c.startswith("spotty"):
            recs.append(f"{pr['name']}: spotty -> grain-resolved HEDM (FF: run_ff_hedm_full_workflow; "
                        "NF for spatial maps).")
        elif c.startswith("smooth"):
            recs.append(f"{pr['name']}: smooth rings -> powder: integrate (midas_integrate_series) "
                        "then Rietveld (refine_pattern).")
        elif c.startswith("textured"):
            recs.append(f"{pr['name']}: textured -> powder/Rietveld with a texture model.")
        elif c.startswith("mixed"):
            recs.append(f"{pr['name']}: rings disagree ({c}); inspect the per-ring table before choosing.")
        elif c.startswith("doubtful"):
            recs.append(f"{pr['name']}: {c}: chance spots, the phase is not counted as present.")
        if pr.get("rings_found_by_spot_test") and not c.startswith("doubtful"):
            recs.append(f"{pr['name']}: {pr['rings_found_by_spot_test']} ring(s) found only by counting "
                        "spots against neighbouring annuli (too few spots to lift the radial profile).")
    if not phases:
        recs.append("No candidate phase given: d-spacings listed for phase identification; "
                    "pass phases='name:spacegroup:lattice' to classify ring by ring.")
    if strong_unassigned:
        recs.append(f"{len(strong_unassigned)} sharp peak(s) taller than "
                    f"{THRESHOLDS['strong_peak_sigma']:g}x pixel noise match no candidate phase: "
                    "another phase present?")
    if broad:
        recs.append("Broad scattering is also present: an amorphous component (PDF) alongside Bragg peaks.")
    result.update(category="crystalline" + (" + amorphous" if broad else ""),
                  phases=phase_results, unassigned_peaks=unassigned,
                  unassigned_strong_peaks=strong_unassigned,
                  recommendation=" ".join(recs))
    return result


# ── run on a file (geometry from MIDAS) and save for the report ─────────────

def _read_params(path) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for line in open(path, errors="replace"):
        tok = line.split("#", 1)[0].replace(";", " ").split()
        if tok:
            out.setdefault(tok[0], []).append(" ".join(tok[1:]))
    return out


_GE_HEADER = 8192
_GE_FRAME = 2048 * 2048 * 2


def _decompress(path: str, workdir: str, max_bytes: int = 0) -> str:
    """Decompress a .bz2 into workdir. With max_bytes, stop after that many bytes:
    a GE file is a header plus fixed-size frames, so the first N frames are a
    valid shorter file. internal_dec18 rotation series run to 6+ GB; a still-frame
    classification needs one frame of it."""
    import bz2
    import os
    if not path.endswith(".bz2"):
        return path
    os.makedirs(workdir, exist_ok=True)
    base = os.path.basename(path)[:-4]
    if max_bytes:
        stem, dot, ext = base.partition(".")
        base = f"{stem}.first{max_bytes}B{dot}{ext}"
    dst = os.path.join(workdir, base)
    if not (os.path.exists(dst) and os.path.getsize(dst) > 0):
        tmp = dst + ".part"
        left = max_bytes or None
        with bz2.open(path, "rb") as src, open(tmp, "wb") as out:
            while left is None or left > 0:
                chunk = src.read(16 * 1024 * 1024 if left is None else min(left, 16 * 1024 * 1024))
                if not chunk:
                    break
                out.write(chunk)
                if left is not None:
                    left -= len(chunk)
        os.replace(tmp, dst)
    return dst


def _needed_bytes(path: str, skip: int, count: int) -> int:
    """Bytes covering frames [0, skip+count) of a GE file; 0 = whole file."""
    return _GE_HEADER + (skip + count) * _GE_FRAME if count and ".ge" in path.lower() else 0


def _approx_geometry(params, shape):
    """Fallback without MIDAS: beam centre + distance, no tilts or distortion."""
    bcy, bcz = (float(x) for x in params["BC"][0].split()[:2])
    nz, ny = shape
    zz, yy = np.mgrid[0:nz, 0:ny].astype(float)
    dy, dz = yy - bcy, zz - bcz
    return np.hypot(dy, dz), np.degrees(np.arctan2(dz, dy))


def _read_frames_basic(path, skip, count):
    p = str(path).lower()
    if ".ge" in p:
        raw = np.fromfile(path, dtype="<u2")
        n = 2048 * 2048
        frames = (raw.size - 4096) // n
        data = raw[4096:4096 + frames * n].reshape(frames, 2048, 2048)
    elif p.endswith((".tif", ".tiff")):
        import tifffile
        data = np.asarray(tifffile.imread(path))
        data = data[None] if data.ndim == 2 else data
    else:
        import h5py
        with h5py.File(path, "r") as f:
            data = np.asarray(f["exchange/data"])
    if skip >= data.shape[0]:
        skip = 0    # a one-frame dark (e.g. a cached mean) has nothing to skip
    data = data[skip: skip + count] if count else data[skip:]
    return data.astype(float).mean(axis=0)


def calibration_transform_source(param_file: str) -> Tuple[List[str], str]:
    """(ImTransOpt codes, where they came from): 'parameter file', 'calibration
    manifest', or '' when neither has them (frames are then read untransformed)."""
    params = _read_params(param_file)
    if params.get("ImTransOpt"):
        return params["ImTransOpt"][0].split(), "parameter file"
    codes = calibration_transform(param_file)
    return codes, ("calibration manifest" if codes else "")


NO_TRANSFORM_WARNING = (
    "the parameter file has no ImTransOpt and no APEXA_calibration.json beside it names it, so "
    "the frames were read with NO transform. If this file is a copy of a calibration, use the "
    "original file: the transform the calibration applied is recorded beside the original, and a "
    "wrong transform puts every ring in the wrong place (huge fit chi^2). Pass the mask with "
    "mask_file instead of copying the parameter file.")


def read_mask(mask_file: str, shape) -> np.ndarray:
    """A MIDAS mask TIFF (1 = masked, image orientation after ImTransOpt, as the
    calibration writes it) as a bool array; refuses a shape mismatch."""
    import tifffile
    m = np.asarray(tifffile.imread(mask_file))
    if m.shape != tuple(shape):
        raise ValueError(f"mask {mask_file} is {m.shape}, the image is {tuple(shape)}")
    return m.astype(bool)


def calibration_transform(param_file: str) -> List[str]:
    """ImTransOpt for a calibration parameter file: its own line, else the transform
    the calibration manifest beside it recorded (APEXA_calibration.json
    ``im_trans_applied``) -- older refined files did not carry it, and reading
    the frame untransformed puts it in a different orientation from the fit."""
    import json
    import os
    params = _read_params(param_file)
    if params.get("ImTransOpt"):
        return params["ImTransOpt"][0].split()
    man = os.path.join(os.path.dirname(os.path.abspath(param_file)), "APEXA_calibration.json")
    try:
        with open(man) as fh:
            d = json.load(fh)
        names = {os.path.basename(str(d.get(k) or "")) for k in
                 ("refined_param_file", "calibrated_parameters_file")}
        if os.path.basename(param_file) in names:
            return [str(int(c)) for c in (d.get("im_trans_applied") or [])]
    except Exception:
        pass
    return []


# Detector stage positions recorded in the file (APS DMS: instrument/DMS/DetX, DetY,
# DetZ in mm; also det_x, detector_distance, ...). Beamstop/shield motors are not
# matched. Override with APEXA_DETECTOR_POSITION_KEYS (a regex on the dataset name).
DETECTOR_POSITION_RE = r"(?i)^(det|detector)[_ ]?(x|y|z|dist|distance)$"
DETECTOR_POSITION_TOL_MM = 0.5


def detector_position(image_file: str) -> Dict[str, float]:
    """Detector stage positions an HDF5 file recorded, {dataset path: value};
    {} for a file that records none (GE, TIFF) or cannot be read."""
    import os
    import re
    if not str(image_file).lower().endswith((".h5", ".hdf5", ".hdf", ".nxs")):
        return {}
    pat = re.compile(os.environ.get("APEXA_DETECTOR_POSITION_KEYS") or DETECTOR_POSITION_RE)
    out: Dict[str, float] = {}
    try:
        import h5py

        def visit(name, obj):
            if isinstance(obj, h5py.Dataset) and obj.size == 1 and pat.match(name.rsplit("/", 1)[-1]):
                try:
                    out[name] = float(np.asarray(obj[()]).ravel()[0])
                except (TypeError, ValueError):
                    pass
        with h5py.File(image_file, "r") as fh:
            fh.visititems(visit)
    except Exception:
        return {}
    return out


def calibration_image(param_file: str) -> str:
    """The image a calibration parameter file was fitted on, from the calibration
    manifest beside it (APEXA_calibration.json naming this file); "" if unknown."""
    import json
    import os
    man = os.path.join(os.path.dirname(os.path.abspath(param_file)), "APEXA_calibration.json")
    try:
        with open(man) as fh:
            d = json.load(fh)
    except Exception:
        return ""
    names = {os.path.basename(str(d.get(k) or "")) for k in
             ("refined_param_file", "calibrated_parameters_file")}
    return str(d.get("image_file") or "") if os.path.basename(param_file) in names else ""


def check_detector_position(image_file: str, param_file: str, *, calibration_file: str = "",
                            tol_mm: Optional[float] = None) -> Dict[str, Any]:
    """Was this image taken with the detector where the calibration was? A moved
    detector (another distance, or shifted sideways for PDF) makes the calibration
    wrong for it: rings land at other radii and every number after is off.
    status: ok | mismatch | not_checked (with why)."""
    import os
    tol = float(os.environ.get("APEXA_DETECTOR_POSITION_TOL_MM") or
                (DETECTOR_POSITION_TOL_MM if tol_mm is None else tol_mm))
    cal = calibration_file or calibration_image(param_file)
    out: Dict[str, Any] = {"calibration_image": cal or None, "tolerance_mm": tol}
    if not cal:
        return {**out, "status": "not_checked",
                "message": "the calibration image is unknown (no APEXA_calibration.json beside "
                           "the parameter file names it)"}
    here, there = detector_position(image_file), detector_position(cal)
    if not here or not there:
        return {**out, "status": "not_checked",
                "message": "no detector position recorded in " +
                           ("this image" if not here else "the calibration image")}
    by_name = {k.rsplit("/", 1)[-1]: v for k, v in there.items()}
    diffs, compared = [], {}
    for k, v in here.items():
        c = there.get(k, by_name.get(k.rsplit("/", 1)[-1]))
        if c is None:
            continue
        compared[k] = {"image": v, "calibration": c}
        if abs(v - c) > tol:
            diffs.append({"key": k, "image": v, "calibration": c, "delta": v - c})
    out["compared"] = compared
    if not compared:
        return {**out, "status": "not_checked",
                "message": "the image and the calibration record different position keys"}
    if diffs:
        return {**out, "status": "mismatch", "differences": diffs,
                "message": "detector moved since the calibration: " + ", ".join(
                    f"{d['key'].rsplit('/', 1)[-1]} {d['image']:.2f} here vs {d['calibration']:.2f} "
                    f"at calibration" for d in diffs) +
                "; calibrate on a calibrant taken at this position (or pass "
                "ignore_detector_position=True if the motor reading is known to be wrong)"}
    return {**out, "status": "ok",
            "message": "same detector position as the calibration (within %.2g mm)" % tol}


def _read_dataset_mean(path: str, loc: str, skip: int, count: int):
    import h5py
    with h5py.File(path, "r") as f:
        d = f[loc]
        if d.ndim == 2:
            return np.asarray(d[...], dtype=float)
        end = d.shape[0] if not count else min(d.shape[0], skip + count)
        return np.asarray(d[skip:end], dtype=float).mean(axis=0)


def load_frame(image_file: str, param_file: str, out_dir: str, *, dark_file: str = "",
               skip_frame: int = 0, frame_count: int = 1, data_loc: str = "exchange/data",
               geometry_runner=None, dark_location: str = "", mask_file: str = "") -> Dict[str, Any]:
    """One calibrated frame: image (dark-subtracted, frames averaged), per-pixel R (px)
    and eta (deg) from MIDAS's forward geometry, valid mask, wavelength, Lsd, px.
    Falls back to beam centre + distance geometry without MIDAS, and says so in
    'geometry'. 'made' lists decompressed temporaries the caller may delete.
    ``mask_file`` (else the parameter file's MaskFile line): pixels excluded.
    'warnings' carries what the caller must show (no transform found)."""
    import os
    os.makedirs(out_dir, exist_ok=True)
    params = _read_params(param_file)
    image = _decompress(image_file, os.path.join(out_dir, "_input"),
                        _needed_bytes(image_file, skip_frame, frame_count))
    dark = _decompress(dark_file, os.path.join(out_dir, "_input")) if dark_file else ""
    im_trans, trans_src = calibration_transform_source(param_file)
    im_trans = im_trans or ["0"]
    geo = None
    if geometry_runner is not None:
        geo = geometry_runner({
            "refined_param_file": param_file, "image_file": image, "dark_file": dark,
            "dark_location": dark_location if (dark_location and not dark) else None,
            "frame_selection": {"data_loc": data_loc, "skip_frame": skip_frame,
                                "frame_count_requested": frame_count, "frame_reduce": "mean"},
            "im_trans_applied": im_trans}, os.path.join(out_dir, "_geometry"))
    if geo and geo.get("status") == "success":
        a = np.load(geo["arrays"])
        img, R, eta = a["image"].astype(float), a["R_px"].astype(float), a["eta_deg"].astype(float)
        mask = a["mask"].astype(bool)
        wl, lsd, px = float(geo["wavelength_A"]), float(geo["Lsd_um"]), float(geo["px_um"])
        note = (f"MIDAS forward geometry (tilts, distortion, ImTransOpt {geo.get('im_trans_applied')}) "
                f"via {geo.get('interpreter', '')}")
    else:
        why = (geo or {}).get("why") or (geo or {}).get("error") or "no MIDAS geometry runner"
        img = _read_frames_basic(image, skip_frame, frame_count)
        if dark:
            img = img - _read_frames_basic(dark, skip_frame, 0)
        elif dark_location:
            img = img - _read_dataset_mean(image, dark_location, skip_frame, frame_count)
        R, eta = _approx_geometry(params, img.shape)
        mask = np.zeros(img.shape, bool)
        wl = float(params["Wavelength"][0].split()[0])
        lsd = float(params["Lsd"][0].split()[0])
        px = float(params["px"][0].split()[0])
        note = (f"APPROXIMATE geometry (beam centre + distance only; no tilts, distortion or "
                f"ImTransOpt): {why}")
    warnings = [] if trans_src else [NO_TRANSFORM_WARNING]
    mfile = mask_file or ((params.get("MaskFile") or [""])[0].split() or [""])[0]
    mask_note = "none"
    if mfile:
        mask = mask | read_mask(mfile, img.shape)
        mask_note = f"{mfile} ({int(mask.sum())} pixels excluded with the sentinels)"
    return {"img": img, "R": R, "eta": eta, "valid": ~mask & (R > 0), "wavelength_A": wl,
            "lsd_um": lsd, "px_um": px, "geometry": note, "warnings": warnings,
            "transform_source": trans_src or "none found", "mask": mask_note,
            "made": [m for m, src in ((image, image_file), (dark, dark_file)) if m and m != src]}


def cleanup_frame(fr: Dict[str, Any], out_dir: str) -> None:
    """Delete decompressed inputs (a GE file is ~90 MB) and empty work folders."""
    import os
    for made in fr.get("made", []):
        if os.path.exists(made):
            os.remove(made)
    for d in ("_input", "_geometry"):
        try:
            os.rmdir(os.path.join(out_dir, d))
        except OSError:
            pass


EMBEDDED_DARK_LOCATIONS = ("exchange/data_dark", "exchange/dark")


def embedded_dark(image_file: str, dark_location: str = "auto") -> str:
    """The dataset holding this file's own dark: ``dark_location`` as given, or with
    "auto" the first of EMBEDDED_DARK_LOCATIONS present in an HDF5 file; "" if none
    or "none"."""
    loc = (dark_location or "").strip()
    if loc.lower() in ("", "none", "off", "0"):
        return ""
    low = str(image_file).lower()
    if not low.endswith((".h5", ".hdf5", ".hdf", ".nxs")):
        return "" if loc.lower() == "auto" else loc
    try:
        import h5py
        with h5py.File(image_file, "r") as fh:
            if loc.lower() != "auto":
                return loc if loc in fh else ""
            for cand in EMBEDDED_DARK_LOCATIONS:
                if cand in fh and getattr(fh[cand], "size", 0) and not _blank(fh[cand]):
                    return cand
    except Exception:
        return ""
    return ""


def _blank(ds) -> bool:
    """True when a dark dataset holds nothing: its first frame is all zero
    (Varex at 1-ID writes an all-zero exchange/data_dark into every image file and
    the real dark into separate *_dark_before_* / *_dark_after_* files)."""
    try:
        fr = np.asarray(ds[0] if ds.ndim >= 3 else ds[...], dtype=float)
    except Exception:
        return True
    return fr.size == 0 or not np.isfinite(fr).any() or not np.nanmax(np.abs(fr)) > 0


_DARK_TOKEN = re.compile(r"[_\-.]?dark(?:[_\-]?(before|after|pre|post|start|end))?", re.I)
_TRAILING_NUMBER = re.compile(r"[_\-.]?(\d+)$")
_IMAGE_EXT = re.compile(r"(\.(vrx|ge\d?|raw))?\.(h5|hdf5|hdf|nxs|tif|tiff|ge\d?|zip|bz2|gz)$", re.I)


def _stem_and_number(name: str):
    stem = name
    while True:
        new = _IMAGE_EXT.sub("", stem)
        if new == stem:
            break
        stem = new
    m = _TRAILING_NUMBER.search(stem)
    num = int(m.group(1)) if m else None
    return (stem[:m.start()] if m else stem), num


def find_dark_files(image_file: str) -> Dict[str, Any]:
    """Separate dark files for ``image_file`` in its own folder: names that contain
    "dark" and share the image's prefix once the extension, the scan number and the
    dark token (dark, dark_before, dark_after, ...) are removed. Returns the nearest
    before (scan number below the image's) and the nearest after; either may be
    empty. Generic: no beamline or detector names."""
    import os
    folder, base = os.path.split(os.path.abspath(image_file))
    prefix, num = _stem_and_number(base)
    out: Dict[str, Any] = {"before": "", "after": "", "candidates": 0}
    if num is None or "dark" in base.lower():
        return out
    before, after = [], []
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for n in names:
        if "dark" not in n.lower() or n == base:
            continue
        stem, dn = _stem_and_number(n)
        m = _DARK_TOKEN.search(stem)
        if dn is None or not m:
            continue
        if (stem[:m.start()] + stem[m.end():]).lower() != prefix.lower():
            continue
        out["candidates"] += 1
        kind = (m.group(1) or "").lower()
        full = os.path.join(folder, n)
        if dn < num or (dn == num and kind in ("before", "pre", "start")):
            before.append((num - dn, full))
        else:
            after.append((dn - num, full))
    if before:
        out["before"] = min(before)[1]
    if after:
        out["after"] = min(after)[1]
    return out


def _dark_frames(path: str):
    """Mean frame of a separate dark file: its first non-blank dataset among
    exchange/data_dark, exchange/dark, exchange/data (HDF5), else the whole file."""
    low = path.lower()
    if low.endswith((".h5", ".hdf5", ".hdf", ".nxs")):
        import h5py
        with h5py.File(path, "r") as fh:
            for loc in EMBEDDED_DARK_LOCATIONS + ("exchange/data",):
                if loc in fh and getattr(fh[loc], "size", 0) and not _blank(fh[loc]):
                    d = fh[loc]
                    arr = np.asarray(d[...], dtype=float)
                    return (arr.mean(axis=0) if arr.ndim >= 3 else arr), loc
        return None, ""
    return _read_frames_basic(path, 0, 0), ""


def resolve_dark(image_file: str, out_dir: str, *, dark_file: str = "",
                 dark_location: str = "auto") -> Dict[str, Any]:
    """Which dark to subtract, and why. Order: an explicit ``dark_file``; a
    non-blank dark stored inside the image; the mean of the nearest separate
    before/after dark files (cached under ``out_dir/_darks``); none.
    Returns {dark_file, dark_location, description}."""
    import os
    if dark_file:
        # A separate dark file whose exchange/data is blank keeps its dark in
        # another dataset (Varex at 1-ID: exchange/data_dark); read that one.
        if str(dark_file).lower().endswith((".h5", ".hdf5", ".hdf", ".nxs")):
            try:
                import h5py
                with h5py.File(dark_file, "r") as fh:
                    main_blank = "exchange/data" not in fh or _blank(fh["exchange/data"])
            except Exception:
                main_blank = False
            if main_blank:
                got = _mean_dark([dark_file], out_dir)
                if got:
                    return {"dark_file": got["path"], "dark_location": "",
                            "dark_sources": got["used"],
                            "description": f"{os.path.basename(dark_file)} ({got['locs'][0]}; its "
                                           "exchange/data is blank)"}
                return {"dark_file": "", "dark_location": "",
                        "description": f"none ({os.path.basename(dark_file)} holds only blank data)"}
        return {"dark_file": dark_file, "dark_location": "", "description": dark_file}
    loc = (dark_location or "").strip()
    if loc.lower() in ("none", "off", "0"):
        return {"dark_file": "", "dark_location": "", "description": "none (dark_location=none)"}
    stored_blank = ""
    dloc = embedded_dark(image_file, dark_location)
    if dloc:
        return {"dark_file": "", "dark_location": dloc,
                "description": f"{dloc} inside the image file"}
    if loc.lower() not in ("", "auto"):
        return {"dark_file": "", "dark_location": "",
                "description": f"none ({loc} not found or blank in the image file)"}
    if str(image_file).lower().endswith((".h5", ".hdf5", ".hdf", ".nxs")):
        try:
            import h5py
            with h5py.File(image_file, "r") as fh:
                stored_blank = next((c for c in EMBEDDED_DARK_LOCATIONS if c in fh), "")
        except Exception:
            pass
    found = find_dark_files(image_file)
    files = [f for f in (found["before"], found["after"]) if f]
    lead = (f"the dark stored in the image ({stored_blank}) is blank; " if stored_blank else "")
    if not files:
        return {"dark_file": "", "dark_location": "",
                "description": lead + "none (no dark file, none inside the image)"}
    got = _mean_dark(files, out_dir)
    if not got:
        return {"dark_file": "", "dark_location": "",
                "description": lead + "none (dark files " +
                ", ".join(os.path.basename(f) for f in files) + " are blank or unreadable)"}
    used = got["used"]
    what = ("mean of " + " and ".join(used)) if len(used) > 1 else used[0]
    return {"dark_file": got["path"], "dark_location": "", "dark_sources": used,
            "description": lead + "used " + what}


def _mean_dark(files: Sequence[str], out_dir: str) -> Optional[Dict[str, Any]]:
    """Mean of the dark files' non-blank frames, written once to
    out_dir/_darks/<names>.h5 as exchange/data (1, H, W) float32."""
    import os
    names = [os.path.basename(f) for f in files]
    cache = os.path.join(out_dir, "_darks",
                         "__".join("%s_%s" % _stem_and_number(n) for n in names) + ".h5")
    used, frames, locs = [], [], []
    for f in files:
        try:
            fr, loc = _dark_frames(f)
        except Exception:
            fr, loc = None, ""
        if fr is not None:
            frames.append(fr)
            used.append(os.path.basename(f))
            locs.append(loc)
    if frames and len({fr.shape for fr in frames}) > 1:
        frames, used, locs = frames[:1], used[:1], locs[:1]
    if not frames:
        return None
    if not os.path.isfile(cache):
        import h5py
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        tmp = cache + ".tmp"
        with h5py.File(tmp, "w") as fh:
            fh.create_dataset("exchange/data", data=np.mean(frames, axis=0)[None].astype(np.float32))
            fh.attrs["source_files"] = ";".join(used)
        os.replace(tmp, cache)
    return {"path": cache, "used": used, "locs": locs}


def run_on_file(image_file: str, param_file: str, out_dir: str, *, phases: str = "",
                dark_file: str = "", skip_frame: int = 0, frame_count: int = 1,
                eta_bin_deg: float = 0.25, beam_um=(0.0, 0.0), thickness_um: float = 0.0,
                omega_range_deg: float = 0.0, acceptance_deg: Optional[float] = None,
                sample_width_um: Optional[float] = None, data_loc: str = "exchange/data",
                geometry_runner=None, keep_decompressed: bool = False,
                dark_location: str = "auto", ignore_detector_position: bool = False,
                mask_file: str = "") -> Dict[str, Any]:
    import json
    import os
    pos = check_detector_position(image_file, param_file)
    if pos["status"] == "mismatch" and not ignore_detector_position:
        return {"status": "error", "nothing_was_run": True, "image_file": image_file,
                "error": pos["message"], "detector_position": pos}
    dk = resolve_dark(image_file, out_dir, dark_file=dark_file, dark_location=dark_location)
    fr = load_frame(image_file, param_file, out_dir, dark_file=dk["dark_file"], skip_frame=skip_frame,
                    frame_count=frame_count, data_loc=data_loc, geometry_runner=geometry_runner,
                    dark_location=dk["dark_location"], mask_file=mask_file)
    fr["dark"] = dk["description"]
    img, R, eta, valid = fr["img"], fr["R"], fr["eta"], fr["valid"]
    wl, lsd, px, geometry_note = fr["wavelength_A"], fr["lsd_um"], fr["px_um"], fr["geometry"]
    res = classify(img, R, eta, valid, wavelength_A=wl, lsd_um=lsd, px_um=px,
                   phases=parse_phases(phases), eta_bin_deg=eta_bin_deg, beam_um=tuple(beam_um),
                   thickness_um=thickness_um, omega_range_deg=omega_range_deg,
                   acceptance_deg=acceptance_deg, sample_width_um=sample_width_um)
    res.update(image_file=image_file, param_file=param_file, geometry=geometry_note, dark=fr["dark"],
               detector_position=pos, mask=fr["mask"], transform_source=fr["transform_source"],
               frames={"skip": skip_frame, "count": frame_count or "all"},
               wavelength_A=wl, lsd_um=lsd, px_um=px,
               # the measurement as given, so a later check (forward-model
               # validation) reads it back instead of having it retyped
               measurement={"beam_um": list(beam_um), "thickness_um": thickness_um,
                            "sample_width_um": sample_width_um,
                            "omega_range_deg": omega_range_deg, "acceptance_deg": acceptance_deg})
    if pos["status"] == "mismatch":
        res.setdefault("findings", []).insert(0, "detector position check overridden: " + pos["message"])
    for w in fr["warnings"]:
        res.setdefault("findings", []).insert(0, w)
    for ph in res.get("phases", []):
        off = ph.get("lattice_offset") or {}
        if off.get("offset"):
            res.setdefault("findings", []).append(
                f"{ph['name']}: rings matched with the lattice {100 * off['offset']:+.2f}% from the "
                f"CIF ({off['rings_matched']} rings line up, {off['rings_matched_at_zero']} at the "
                "CIF value)")
    # arrays for the report: preview, cake, radial profile, ring profiles
    step = max(1, img.shape[0] // 512)
    r_bins = np.arange(0, int(np.nanmax(R[valid])) + 2)
    rr, prof, _ = radial_profiles(img, R, valid)
    e_idx = np.floor((eta[valid] + 180) % 360).astype(int).clip(0, 359)
    r_idx = np.floor(R[valid]).astype(int).clip(0, len(r_bins) - 1)
    cake_sum = np.zeros((len(r_bins), 360)); cake_n = np.zeros_like(cake_sum)
    np.add.at(cake_sum, (r_idx, e_idx), img[valid]); np.add.at(cake_n, (r_idx, e_idx), 1)
    cake = np.where(cake_n > 0, cake_sum / np.maximum(cake_n, 1), np.nan)
    ring_arrays = {}
    for ph in res.get("phases", []):
        for i, rg in enumerate(ph.get("rings", [])):
            prof_i = rg.pop("_profile", None)
            if prof_i is not None:
                ring_arrays[f"ring_{ph['name']}_{i}"] = np.asarray(prof_i, dtype="float32")
    np.savez_compressed(os.path.join(out_dir, "pattern_classification.npz"),
                        preview=img[::step, ::step].astype("float32"),
                        R_preview=R[::step, ::step].astype("float32"), cake=cake.astype("float32"),
                        radial_r=rr.astype("float32"), radial=prof.astype("float32"), **ring_arrays)
    with open(os.path.join(out_dir, "pattern_classification.json"), "w") as f:
        json.dump(res, f, indent=2, default=float)
    # Decompressed GE files are ~90 MB each; a beam-size series would fill a quota.
    if not keep_decompressed:
        cleanup_frame(fr, out_dir)
    res["outputs"] = {"json": os.path.join(out_dir, "pattern_classification.json"),
                      "arrays": os.path.join(out_dir, "pattern_classification.npz")}
    return res


# ── plate provider for apexa_report.build_report ───────────────────────────

def classification_plates(run_dir: str):
    import json
    from pathlib import Path
    from apexa_report import Plate, Finding, Tile, _png, _mpl
    jp = Path(run_dir) / "pattern_classification.json"
    if not jp.is_file():
        return None
    res = json.loads(jp.read_text())
    arr = np.load(Path(run_dir) / "pattern_classification.npz")
    plt = _mpl()
    plates, finds = [], []
    lsd, px = res.get("lsd_um"), res.get("px_um")

    def r_of(tth):
        return lsd * math.tan(math.radians(tth)) / px

    prev, Rp = arr["preview"], arr["R_preview"]
    fig, ax = plt.subplots(figsize=(5.2, 4.8))
    ax.imshow(np.log10(np.clip(prev - np.nanmin(prev) + 1, 1, None)), cmap="gray", origin="upper")
    scale = Rp.shape[0] / max(prev.shape[0], 1)
    colors = ["#e4572e", "#29a19c", "#f3a712", "#a8c686"]
    for k, ph in enumerate(res.get("phases", [])):
        for rg in ph.get("rings", []):
            ax.contour(Rp, levels=[rg["r_px"]], colors=[colors[k % 4]], linewidths=0.6)
    ax.set_title("Raw frame (log), matched rings from the calibrated geometry", fontsize=8)
    plates.append(Plate(key="cls_raw", title="Raw frame with matched rings",
                        subtitle=res.get("geometry", ""), png_b64=_png(fig)))

    cake = arr["cake"]
    fig, ax = plt.subplots(figsize=(5.2, 4.2))
    finite = cake[np.isfinite(cake)]
    vmin, vmax = (np.percentile(finite, [1, 99.5]) if finite.size else (0, 1))
    ax.imshow(cake.T, aspect="auto", origin="lower", extent=[0, cake.shape[0], -180, 180],
              cmap="viridis", vmin=vmin, vmax=vmax)
    ax.set_xlabel("R (px)"); ax.set_ylabel("η (deg)")
    plates.append(Plate(key="cls_cake", title="Cake (R × η)",
                        subtitle="Mean intensity per 1 px × 1° bin. Spotty rings break into "
                                 "dots along η; smooth rings are continuous.", png_b64=_png(fig)))

    fig, ax = plt.subplots(figsize=(5.6, 3.2))
    ax.plot(arr["radial_r"], arr["radial"], lw=0.8, color="#3b5b7a")
    for k, ph in enumerate(res.get("phases", [])):
        for rg in ph.get("rings", []):
            ax.axvline(rg["r_px"], color=colors[k % 4], lw=0.6, alpha=0.8)
    for pk in res.get("unassigned_peaks", []):
        ax.axvline(pk["r_px"], color="#888888", lw=0.6, ls=":")
    ax.set_xlabel("R (px)"); ax.set_ylabel("mean intensity")
    plates.append(Plate(key="cls_radial", title="Radial profile",
                        subtitle="Coloured lines: matched rings per phase; dotted: sharp peaks no "
                                 "candidate phase explains.", png_b64=_png(fig)))

    keys = [k for k in arr.files if k.startswith("ring_")][:6]
    if keys:
        fig, axes = plt.subplots(len(keys), 1, figsize=(5.6, 1.1 * len(keys) + 0.6), sharex=True)
        axes = np.atleast_1d(axes)
        for a, key in zip(axes, keys):
            y = arr[key]
            a.plot(np.linspace(-180, 180, len(y), endpoint=False), y, lw=0.7, color="#2f6f6f")
            a.set_ylabel(key.split("_", 2)[-1], fontsize=7)
        axes[-1].set_xlabel("η (deg)")
        plates.append(Plate(key="cls_rings", title="Azimuthal intensity per ring",
                            subtitle="Background-subtracted ring intensity against η; these "
                                     "profiles carry the spotty / smooth / textured decision.",
                            png_b64=_png(fig)))

    finds.append(Finding(title=f"Category: {res.get('category')}",
                         body=res.get("recommendation", ""), severity="solid", tag="classify"))
    for ph in res.get("phases", []):
        rows = []
        for rg in ph.get("rings", []):
            h = "".join(str(x) for x in rg.get("hkl", []))
            shared = f" [same position as {rg['shared_with']}]" if rg.get("shared_with") else ""
            if rg.get("class") in ("not measurable", "not found"):
                rows.append(f"{h}: {rg['class']} ({rg.get('reason', '')}){shared}")
                continue
            ge = rg.get("grain_estimate")
            rows.append(f"{h}: {rg['class']} — CV {rg['cv']:.2f}, median/mean {rg['median_over_mean']:.2f}, "
                        f"slow-variance share {rg['lowfreq_fraction']:.2f}, spots {rg['n_spots']}"
                        + (f" ({rg['spot_counting']}"
                           + (", borderline: ring floor within 2 standard errors of the cut-off"
                              if rg.get("spot_counting_borderline") else "") + ")"
                           if rg.get("spot_counting") else "")
                        + (f", grain ≈ {ge['grain_diameter_um']:.0f} µm"
                           + (" (lower bound: angular acceptance unknown)"
                              if ge.get("diameter_is_lower_bound") else "")
                           if ge else (f", no grain size: {rg['grain_estimate_unavailable']}"
                                       if rg.get("grain_estimate_unavailable") else ""))
                        + shared)
        finds.append(Finding(title=f"{ph['name']}: {ph['class']} ({ph.get('matched_rings', 0)} own rings measured)",
                             body="; ".join(rows) or "no ring of this phase found",
                             severity="solid" if not str(ph["class"]).startswith("mixed") else "warn",
                             tag="classify"))
    for w in res.get("warnings", []):
        finds.append(Finding(title="Check before trusting the call", body=w, severity="warn", tag="classify"))
    finds.append(Finding(title="Thresholds are provisional",
                         body="Decision thresholds: " + ", ".join(f"{k} {v}" for k, v in res.get("thresholds", {}).items())
                              + ". To be calibrated against the 2018 internal_dec18 HEDM answer key.",
                         severity="roadmap", tag="classify"))
    tiles = [Tile("Category", str(res.get("category", "—"))),
             Tile("Sharp peaks", str(len(res.get("peaks", [])))),
             Tile("Phases", ", ".join(f"{p['name']}: {p['class']}" for p in res.get("phases", [])) or "—")]
    note = ("classification uses provisional thresholds, not yet calibrated against an "
            "HEDM answer key" + ("; geometry is APPROXIMATE (no MIDAS forward model)"
                                 if "APPROXIMATE" in str(res.get("geometry", "")) else ""))
    return plates, finds, tiles, {"json": str(jp), "verdict_note": note}
