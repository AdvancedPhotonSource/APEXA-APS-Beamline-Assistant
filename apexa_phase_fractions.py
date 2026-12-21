"""Phase volume fractions from the integrated intensity of each Debye ring.

For a powder in transmission, the power diffracted into the whole ring hkl of phase
a is (kinematic theory, e.g. Cullity & Stock ch. 14, the direct comparison method)

    P_hkl = K * v_a * R_hkl,   R_hkl = (1 / V_a^2) * sum_{hkl in ring} |F_hkl|^2
                                       * (1 + cos^2 2theta) / (2 sin theta)

K holds the beam, the detector and the absorption common to every ring at high
energy; v_a is the phase's volume fraction; V_a the cell volume; the sum over the
ring's members carries the multiplicity, and |F|^2 the Debye-Waller factor from the
site displacements. (1 + cos^2 2theta)/2 is the polarization averaged around a ring
for unpolarized and for linearly polarized beams alike, and 1/sin theta is the
Lorentz factor for the power in the whole cone. So P/R estimates K v_a ring by ring:
the rings of one phase must agree, and fractions follow from v_a / sum v.

What this does not correct, and the result says so:
- texture and graininess: a ring's intensity scatters around the ring. Its
  uncertainty is taken from that scatter (16 sectors), so a coarse or textured
  phase gets a wide error bar and its rings disagree beyond it;
- microabsorption (Brindley) for coarse particles of strongly absorbing phases;
- extinction (small at high energy);
- overlapping rings of different phases are fitted jointly, never split by hand.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

import apexa_pattern_classify as PC

N_SECTORS = 16
MIN_SECTORS = 4
OVERLAP_FACTOR = 1.0     # rings closer than this x (sum of half widths) are measured together
#: Each phase's ring radii are scaled to the measured rings within +/- this. One
#: factor covers both a lattice that differs from the CIF (alloying, temperature,
#: strain) and a sample that is not at the calibrant's distance (thickness, wheel
#: position): 1% at ~1 m moves a ring at 670 px by 7 px, past the window.
MAX_RADIUS_SCALE = 0.025
SCALE_STEP = 1e-4


# ── phases with structures ─────────────────────────────────────────────────

def parse_phases(spec: str) -> List[Dict[str, Any]]:
    """';'-separated phases. Each is either

      name=/path/to/file.cif                         (structure from the CIF), or
      name:spacegroup:lattice:El x y z [Biso], ...   (atoms written out)

    e.g. 'Ni:225:3.524:Ni 0 0 0' or 'TiN:225:4.24:Ti 0 0 0, N 0.5 0.5 0.5' or
    'Cr2N=/data/cifs/Cr2N.cif'. Biso in A^2 (default 0, stated in the output).
    The atoms are needed: a ring's intensity is its structure factor."""
    out = []
    for item in [s.strip() for s in (spec or "").split(";") if s.strip()]:
        if "=" in item.split(":")[0]:
            name, path = item.split("=", 1)
            out.append({"name": name.strip(), "cif": path.strip()})
            continue
        parts = item.split(":", 3)
        if len(parts) != 4:
            raise ValueError(f"phase '{item}': give name=file.cif or name:spacegroup:lattice:atoms "
                             "(e.g. 'TiN:225:4.24:Ti 0 0 0, N 0.5 0.5 0.5'); the atoms set the "
                             "ring intensities")
        name, sg, lat, atoms = parts
        lat = [float(x) for x in lat.split(",")]
        sgn = int(sg)
        if 168 <= sgn <= 194 and len(lat) == 2:
            lat = [lat[0], lat[0], lat[1], 90.0, 90.0, 120.0]
        sites = []
        for a in [x.strip() for x in atoms.split(",") if x.strip()]:
            tok = a.split()
            if len(tok) not in (4, 5):
                raise ValueError(f"atom '{a}' in phase {name}: 'El x y z [Biso]'")
            sites.append({"el": tok[0], "xyz": [float(t) for t in tok[1:4]],
                          "biso": float(tok[4]) if len(tok) == 5 else 0.0})
        out.append({"name": name.strip(), "space_group": sgn, "lattice": lat, "sites": sites})
    return out


def _structure(ph: Dict[str, Any]):
    import gemmi
    if ph.get("cif"):
        st = gemmi.read_small_structure(ph["cif"])
    else:
        a, b, c, al, be, ga = (list(ph["lattice"]) + [None] * 6)[:6]
        b = b or a; c = c or a; al = al or 90.0; be = be or 90.0; ga = ga or 90.0
        st = gemmi.SmallStructure()
        st.cell = gemmi.UnitCell(a, b, c, al, be, ga)
        st.spacegroup_hm = gemmi.find_spacegroup_by_number(ph["space_group"]).hm
        for i, s in enumerate(ph["sites"]):
            site = gemmi.SmallStructure.Site()
            site.label = f"{s['el']}{i + 1}"
            site.type_symbol = s["el"]
            site.element = gemmi.Element(s["el"])
            site.fract = gemmi.Fractional(*s["xyz"])
            site.occ = 1.0
            site.u_iso = s["biso"] / (8 * math.pi ** 2)
            st.add_site(site)
    st.determine_and_set_spacegroup("2H1")
    st.setup_cell_images()
    mass = sum(x.occ * x.element.weight for x in st.get_all_unit_cell_sites())
    # gemmi sums every site over all symmetry images: a site on a special position
    # must carry occupancy / site multiplicity or it is counted several times.
    st.change_occupancies_to_crystallographic()
    return st, mass


def ring_strengths(ph: Dict[str, Any], wavelength_A: float, two_theta_max_deg: float,
                   merge_tol_deg: float = 1e-3) -> Dict[str, Any]:
    """Every allowed ring up to 2theta_max with R_hkl (see module doc), the cell
    volume and the density. Members with the same d are one ring (sum of |F|^2)."""
    import gemmi
    st, mass = _structure(ph)
    cell = st.cell
    calc = gemmi.StructureFactorCalculatorX(cell)
    dmin = wavelength_A / (2 * math.sin(math.radians(two_theta_max_deg / 2)))
    hmax = [int(math.ceil(x / dmin)) + 1 for x in (cell.a, cell.b, cell.c)]
    groups: Dict[float, Dict[str, Any]] = {}
    for h in range(-hmax[0], hmax[0] + 1):
        for k in range(-hmax[1], hmax[1] + 1):
            for l in range(-hmax[2], hmax[2] + 1):
                if (h, k, l) == (0, 0, 0):
                    continue
                d = cell.calculate_d([h, k, l])
                if d < dmin:
                    continue
                f2 = abs(calc.calculate_sf_from_small_structure(st, [h, k, l])) ** 2
                tth = 2 * math.degrees(math.asin(wavelength_A / (2 * d)))
                key = round(tth / merge_tol_deg)
                g = groups.setdefault(key, {"d_A": d, "two_theta_deg": tth, "f2_sum": 0.0,
                                            "members": 0, "hkl": (h, k, l)})
                g["f2_sum"] += f2
                g["members"] += 1
                if (h, k, l) > g["hkl"]:
                    g["hkl"] = (h, k, l)
    vol = cell.volume
    top = max((g["f2_sum"] for g in groups.values()), default=0.0)
    rings = []
    for g in sorted(groups.values(), key=lambda g: g["two_theta_deg"]):
        if g["f2_sum"] <= 1e-6 * top:        # systematically absent
            continue
        th = math.radians(g["two_theta_deg"] / 2)
        lp = (1 + math.cos(2 * th) ** 2) / (2 * math.sin(th))
        rings.append({"hkl": list(g["hkl"]), "d_A": g["d_A"], "two_theta_deg": g["two_theta_deg"],
                      "multiplicity": g["members"], "f2_sum": g["f2_sum"],
                      "R": g["f2_sum"] / vol ** 2 * lp})
    density = mass * 1.66053906660 / vol           # g/cm^3 (amu/A^3 -> g/cm^3)
    biso = ([s["biso"] for s in ph.get("sites", [])] if not ph.get("cif") else None)
    return {"name": ph["name"], "cell_volume_A3": vol, "density_g_cm3": density,
            "space_group": st.spacegroup.number if st.spacegroup else None,
            "debye_waller": (("from the CIF's displacement parameters" if any(
                                  x.u_iso > 0 or x.aniso.nonzero() for x in st.sites)
                              else "the CIF has no displacement parameters: no thermal damping, "
                                   "so high-angle rings read low") if ph.get("cif") else
                             "Biso " + ", ".join(f"{b:g}" for b in biso) + " A^2 as given"
                             + (" (0 = no thermal damping; high-angle rings then read low)"
                                if biso and not any(biso) else "")),
            "rings": rings}


# ── measurement ────────────────────────────────────────────────────────────

def _sector_powers(img, R, eta, valid, r0: float, half_w: float, exclude, n_sectors: int):
    """Background-subtracted power in each of ``n_sectors`` azimuthal sectors of the
    annulus r0 +/- half_w (None where a sector is off the detector or has no
    background on either side), and one sector's full pixel count."""
    w_out = half_w + 2
    reach = 2 * half_w + 3
    sel = valid & (np.abs(R - r0) <= reach + 1)
    r, e, v = R[sel], eta[sel], img[sel].astype(float)
    dr = r - r0
    ring = np.abs(dr) <= half_w
    inner = (dr < -w_out + 1) & (dr >= -reach)
    outer = (dr > w_out - 1) & (dr <= reach)
    for rk, wk in exclude:
        if abs(rk - r0) > 1e-6:
            far = np.abs(r - rk) > wk + 1
            inner &= far
            outer &= far
    sec = np.floor(((e + 180.0) % 360.0) / (360.0 / n_sectors)).astype(int).clip(0, n_sectors - 1)
    n_ring = np.bincount(sec[ring], minlength=n_sectors)
    # A whole sector's pixel count from the annulus area (R is in pixels): a ring
    # running off the detector edge has no fully covered sector to take it from.
    full = 2 * math.pi * r0 * (2 * half_w) / n_sectors
    powers: List[Optional[float]] = [None] * n_sectors
    for s in range(n_sectors):
        if n_ring[s] < 0.7 * full or full == 0:
            continue
        mi, mo = inner & (sec == s), outer & (sec == s)
        if mi.sum() < 5 and mo.sum() < 5:
            continue
        if mi.sum() >= 5 and mo.sum() >= 5:
            ri, bi = float(np.mean(r[mi])), float(np.median(v[mi]))
            ro, bo = float(np.mean(r[mo])), float(np.median(v[mo]))
            bg = bi + (r[ring & (sec == s)] - ri) * (bo - bi) / max(ro - ri, 1e-6)
        else:
            bg = float(np.median(v[mi if mi.sum() >= 5 else mo]))
        # scaled to the sector's full pixel count, so a partly masked sector counts whole
        powers[s] = float(np.sum(v[ring & (sec == s)] - bg)) * full / n_ring[s]
    return powers, full


def ring_power(img, R, eta, valid, r0: float, half_w: float, exclude=(),
               pixel_sigma: float = float("nan")) -> Dict[str, Any]:
    """Integrated intensity of the annulus r0 +/- half_w above a background that is
    interpolated, sector by sector, between flanking annuli (a sloping amorphous or
    air background is followed, not taken as flat). The ring is split into
    N_SECTORS azimuthal sectors: the total is their mean x N_SECTORS (a ring part
    off the detector is filled by the others), and its uncertainty is their scatter
    / sqrt(n), which carries graininess and texture as well as counting noise.
    ``exclude``: (radius, half width) of other rings, kept out of the flanks."""
    sp, full = _sector_powers(img, R, eta, valid, r0, half_w, exclude, N_SECTORS)
    powers = [x for x in sp if x is not None]
    out: Dict[str, Any] = {"r_px": r0, "half_width_px": half_w, "sectors_used": len(powers),
                           "coverage": len(powers) / N_SECTORS}
    if len(powers) < MIN_SECTORS:
        out.update(power=None, sigma=None, reason=f"only {len(powers)} of {N_SECTORS} sectors on "
                                                  "the detector with background on both sides")
        return out
    p = np.array(powers)
    total = float(p.mean()) * N_SECTORS
    scatter = float(p.std(ddof=1)) / math.sqrt(len(p)) * N_SECTORS
    # counting floor: pixel noise over the ring's pixels (the sector scatter of a
    # perfectly smooth ring can be smaller than this by chance)
    floor = (pixel_sigma * math.sqrt(full * N_SECTORS) if math.isfinite(pixel_sigma) else 0.0)
    out.update(power=total, sigma=max(scatter, floor), sigma_sector_scatter=scatter,
               sigma_counting=floor,
               sector_cv=float(p.std(ddof=1) / abs(p.mean())) if p.mean() != 0 else None)
    return out


# ── texture around each ring ───────────────────────────────────────────────

TEX_BINS = 72            # 5 degree azimuthal bins
TEX_HARMONICS = 6        # smooth part: features of 30 degrees and wider
TEX_MIN_COVERAGE = 0.75
TEX_MIN_STRENGTH = 0.10  # smooth modulation (fraction of the mean) called texture
TEX_MIN_FRIEDEL = 0.4    # eta / eta+180 correlation called texture
GRAINY_NOISE_X = 3.0     # bin scatter above counting noise by this factor = grainy
GRAINY_MIN_REL = 0.15


def ring_texture(img, R, eta, valid, r0: float, half_w: float, exclude=(),
                 pixel_sigma: float = float("nan")) -> Dict[str, Any]:
    """How the intensity of one ring varies with azimuth eta, and why.

    A random powder gives a flat ring. Texture (preferred orientation) gives broad,
    smooth maxima, and because |F(h)| = |F(-h)| and 2theta is small, the same
    intensity at eta and eta+180. Coarse grains give narrow spots at random eta with
    no partner at eta+180. So the profile in 5 degree bins is split into a smooth
    part (the lowest harmonics) and the rest:
      texture_strength  smooth modulation as a fraction of the mean, after removing
                        what the spots alone would leak into those harmonics;
      friedel_corr      correlation of the profile at eta with eta+180;
      grain_scatter     bin-to-bin scatter left after the smooth part, against the
                        counting noise expected from the pixel noise.
    """
    sp, full = _sector_powers(img, R, eta, valid, r0, half_w, exclude, TEX_BINS)
    got = np.array([x is not None for x in sp])
    cov = float(got.mean())
    out: Dict[str, Any] = {"coverage": cov}
    vals = np.array([x if x is not None else np.nan for x in sp], dtype=float)
    mean = float(np.nanmean(vals)) if got.any() else float("nan")
    if cov < TEX_MIN_COVERAGE or not math.isfinite(mean) or mean <= 0:
        out.update(texture_class="not measurable",
                   reason=(f"only {100 * cov:.0f}% of the ring's azimuth on the detector"
                           if cov < TEX_MIN_COVERAGE else "no net ring intensity"))
        return out
    prof = vals / mean
    idx = np.arange(TEX_BINS)
    filled = np.interp(idx, idx[got], prof[got], period=TEX_BINS)
    f = np.fft.rfft(filled)
    low = f.copy()
    low[TEX_HARMONICS + 1:] = 0
    smooth = np.fft.irfft(low, TEX_BINS)
    rest = filled - smooth
    n_low = 2 * TEX_HARMONICS                       # degrees of freedom kept (minus the mean)
    n_high = TEX_BINS - 1 - n_low
    var_rest = float(np.var(rest[got])) * TEX_BINS / max(n_high, 1)
    var_smooth = float(np.mean((smooth - 1.0) ** 2))
    # spots spread their variance evenly over harmonics; remove that share
    strength = math.sqrt(max(var_smooth - var_rest * n_low / TEX_BINS, 0.0))
    half = TEX_BINS // 2
    a, b = prof[:half], prof[half:]
    both = np.isfinite(a) & np.isfinite(b)
    friedel = (float(np.corrcoef(a[both], b[both])[0, 1])
               if both.sum() >= 8 and np.std(a[both]) > 0 and np.std(b[both]) > 0 else float("nan"))
    noise = (pixel_sigma * math.sqrt(full) / mean) if math.isfinite(pixel_sigma) else float("nan")
    grain = math.sqrt(var_rest)
    peaks_eta = []
    for i in range(TEX_BINS):
        if smooth[i] >= smooth[i - 1] and smooth[i] > smooth[(i + 1) % TEX_BINS] and smooth[i] > 1.0:
            peaks_eta.append(round(-180.0 + (i + 0.5) * 360.0 / TEX_BINS, 1))
    grainy = grain > GRAINY_MIN_REL and (not math.isfinite(noise) or grain > GRAINY_NOISE_X * noise)
    textured = strength >= TEX_MIN_STRENGTH and (not math.isfinite(friedel) or friedel >= TEX_MIN_FRIEDEL)
    if textured and grainy:
        cls = "textured and grainy"
    elif textured:
        cls = "textured"
    elif grainy:
        cls = "grainy (spotty), no clear texture"
    else:
        cls = "uniform (random powder)"
    out.update(texture_class=cls, texture_strength=strength, mean_bin_power=mean,
               smooth_max_over_min=float(smooth.max() / smooth.min()) if smooth.min() > 0 else None,
               friedel_corr=friedel, grain_scatter=grain, counting_noise=noise,
               maxima_eta_deg=peaks_eta[:6],
               profile=[None if not g else round(float(v), 4) for g, v in zip(got, prof)],
               smooth_profile=[round(float(v), 4) for v in smooth])
    return out


def texture_correlations(rings: Sequence[Dict[str, Any]], min_strength: float = TEX_MIN_STRENGTH):
    """Correlation of the smooth azimuthal pattern between every pair of textured
    rings. Rings of one phase come from the same grains, so their patterns tend to
    move together; a high correlation across two phases is a hint that a ring is
    assigned to the wrong phase. Evidence, not a rule: different hkl of one phase
    can peak at different eta."""
    tex = [m for m in rings if (m.get("texture") or {}).get("texture_strength", 0) >= min_strength
           and (m.get("texture") or {}).get("smooth_profile")]
    pairs = []
    for i in range(len(tex)):
        for j in range(i + 1, len(tex)):
            a = np.array(tex[i]["texture"]["smooth_profile"])
            b = np.array(tex[j]["texture"]["smooth_profile"])
            if np.std(a) == 0 or np.std(b) == 0:
                continue
            c = float(np.corrcoef(a, b)[0, 1])
            pairs.append({"ring_a": _ring_label(tex[i]), "ring_b": _ring_label(tex[j]),
                          "phases_a": tex[i]["phases"], "phases_b": tex[j]["phases"],
                          "same_phase": bool(set(tex[i]["phases"]) & set(tex[j]["phases"])),
                          "corr": round(c, 3)})
    return pairs


def _ring_label(m: Dict[str, Any]) -> str:
    return " + ".join(f"{x['phase']} {''.join(str(i) for i in x['hkl'])}" for x in m["members"]) + \
        f" ({m['two_theta_deg']:.2f} deg)"


def _ring_width(r_px: float, peaks: Sequence[Dict[str, Any]], default_fwhm: float) -> float:
    near = [p for p in peaks if abs(p["r_px"] - r_px) <= max(3.0, p["fwhm_px"])]
    fwhm = near[0]["fwhm_px"] if near else default_fwhm
    return max(4.0, 1.5 * fwhm)


def fit_radius_scale(rings_r_R, rr, excess, sig_bin, r_max) -> Dict[str, Any]:
    """Scale k on every ring radius of one phase that best lines its rings up with
    the radial profile's peaks: maximise sum_i w_i excess(k r_i)/sigma(k r_i) over
    k in 1 +/- MAX_RADIUS_SCALE, weights w_i from the rings' calculated strengths.
    Accepted only when the best score stands out from the scan (median + 6 MAD) and
    rises at least 3 sigma; otherwise k = 1 (no detectable rings to align)."""
    pts = [(r, w) for r, w in rings_r_R if 0 < r < r_max * (1 - MAX_RADIUS_SCALE) - 3]
    if not pts:
        return {"scale": 1.0, "fitted": False, "reason": "no ring on the detector"}
    r = np.array([p[0] for p in pts])
    w = np.array([p[1] for p in pts])
    w = w / w.max()
    snr = np.where(sig_bin > 0, excess / np.where(sig_bin > 0, sig_bin, 1.0), 0.0)
    ks = np.arange(1 - MAX_RADIUS_SCALE, 1 + MAX_RADIUS_SCALE + SCALE_STEP / 2, SCALE_STEP)
    scores = np.array([np.sum(w * np.interp(k * r, rr, snr, left=0, right=0)) for k in ks])
    i = int(np.argmax(scores))
    med = float(np.median(scores))
    mad = float(np.median(np.abs(scores - med))) * 1.4826 or 1e-12
    out = {"scale": 1.0, "fitted": False, "score_best": float(scores[i]),
           "score_median": med, "search": [float(ks[0]), float(ks[-1])]}
    if scores[i] > med + 6 * mad and scores[i] - med >= 3.0 and 0 < i < len(ks) - 1:
        k = float(ks[i])
        out.update(scale=k, fitted=True,
                   lattice_if_all_lattice=f"{100 * (1 / k - 1):+.2f}% in d-spacing",
                   distance_if_all_distance=f"{100 * (k - 1):+.2f}% in sample-detector distance")
    elif scores[i] > med + 6 * mad:
        out["reason"] = "best alignment at the edge of the search range; not applied"
    else:
        out["reason"] = "rings too weak to align; calculated positions used"
    return out


# ── the fit ────────────────────────────────────────────────────────────────

def _nnls(A: np.ndarray, b: np.ndarray) -> np.ndarray:
    try:
        from scipy.optimize import nnls
        return nnls(A, b)[0]
    except Exception:
        x, *_ = np.linalg.lstsq(A, b, rcond=None)
        return np.clip(x, 0, None)


def fractions_from_frame(img, R, eta, valid, *, wavelength_A: float, lsd_um: float,
                         px_um: float, phases: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Volume fractions of the given phases from one calibrated frame."""
    def tth(r):
        return math.degrees(math.atan(r * px_um / lsd_um))

    def r_of(t):
        return lsd_um * math.tan(math.radians(t)) / px_um

    valid = valid & np.isfinite(img) & np.isfinite(R) & np.isfinite(eta)
    sigma_px = PC.pixel_noise(img, valid)
    rr, prof, cnt = PC.radial_profiles(img, R, valid)
    # faint rings matter here: look for peaks at 3 sigma, not the classifier's 5
    peaks = PC.find_peaks(rr, prof, sigma_px, 3.0, cnt)
    sharp_w = [p["fwhm_px"] for p in peaks if p["fwhm_px"] <= 8]
    default_fwhm = float(np.median(sharp_w)) if sharp_w else 3.0
    r_max = float(np.nanmax(R[valid]))
    tth_max = tth(r_max)
    strengths = [ring_strengths(ph, wavelength_A, tth_max) for ph in phases]
    # Per-phase radius scale: fitted to the measured radial profile, so a lattice
    # that differs from the CIF or a sample off the calibrant's distance does not
    # put the integration window beside the ring.
    excess = prof - PC._runmed(prof, PC.SHARP_WINDOW)
    excess = np.where(np.isfinite(excess) & (cnt >= PC.MIN_BIN_PIXELS), excess, 0.0)
    for s in strengths:
        s["radius_scale"] = fit_radius_scale(
            [(r_of(rg["two_theta_deg"]), rg["R"]) for rg in s["rings"]], rr, excess,
            sigma_px / np.sqrt(np.maximum(cnt, 1)), r_max)

    # every predicted ring, then groups of rings too close to measure apart
    rings = []
    for pi, s in enumerate(strengths):
        k = s["radius_scale"]["scale"]
        for rg in s["rings"]:
            r0 = r_of(rg["two_theta_deg"]) * k
            if r0 > r_max - 3:
                continue
            rings.append(dict(rg, phase=s["name"], phase_index=pi, r_px=r0,
                              half_width_px=_ring_width(r0, peaks, default_fwhm)))
    rings.sort(key=lambda x: x["r_px"])
    groups: List[List[Dict[str, Any]]] = []
    for rg in rings:
        if groups and rg["r_px"] - groups[-1][-1]["r_px"] <= OVERLAP_FACTOR * (
                rg["half_width_px"] + groups[-1][-1]["half_width_px"]):
            groups[-1].append(rg)
        else:
            groups.append([rg])
    measured = []
    centres = [(np.mean([x["r_px"] for x in g]),
                (max(x["r_px"] for x in g) - min(x["r_px"] for x in g)) / 2
                + max(x["half_width_px"] for x in g)) for g in groups]
    for gi, g in enumerate(groups):
        r0, hw = centres[gi]
        others = [c for j, c in enumerate(centres) if j != gi]
        m = ring_power(img, R, eta, valid, r0, hw, exclude=others, pixel_sigma=sigma_px)
        m["texture"] = ring_texture(img, R, eta, valid, r0, hw, exclude=others,
                                    pixel_sigma=sigma_px)
        m["members"] = [{"phase": x["phase"], "hkl": x["hkl"], "R": x["R"],
                         "two_theta_deg": x["two_theta_deg"], "multiplicity": x["multiplicity"]}
                        for x in g]
        m["two_theta_deg"] = tth(r0)
        m["phases"] = sorted({x["phase"] for x in g})
        measured.append(m)

    # joint non-negative fit: P_group = sum_a x_a R_a,group, weighted by 1/sigma
    names = [s["name"] for s in strengths]
    use = [m for m in measured if m.get("power") is not None and m["sigma"] and m["sigma"] > 0]
    A = np.array([[sum(x["R"] for x in m["members"] if x["phase"] == n) for n in names]
                  for m in use]) if use else np.zeros((0, len(names)))
    b = np.array([m["power"] for m in use])
    w = np.array([1.0 / m["sigma"] for m in use])
    x = _nnls(A * w[:, None], b * w) if len(use) else np.zeros(len(names))
    # uncertainties from the weighted normal matrix, inflated by the fit's reduced
    # chi^2 when the rings disagree more than their error bars allow
    dof = max(len(use) - int(np.sum(x > 0)), 1)
    resid = (A @ x - b) * w if len(use) else np.zeros(0)
    chi2r = float(np.sum(resid ** 2) / dof) if len(use) else float("nan")
    try:
        cov = np.linalg.pinv((A * w[:, None]).T @ (A * w[:, None]))
        sx = np.sqrt(np.clip(np.diag(cov), 0, None)) * math.sqrt(max(chi2r, 1.0))
    except Exception:
        sx = np.full(len(names), float("nan"))
    total = float(np.sum(x))

    phase_out = []
    for i, s in enumerate(strengths):
        own = [m for m in use if m["phases"] == [s["name"]]]
        per_ring = []
        for m in own:
            Rg = sum(xx["R"] for xx in m["members"])
            per_ring.append({"hkl": [xx["hkl"] for xx in m["members"]],
                             "two_theta_deg": m["two_theta_deg"], "power": m["power"],
                             "sigma": m["sigma"], "R": Rg, "k_v": m["power"] / Rg,
                             "k_v_sigma": m["sigma"] / Rg,
                             "significance": m["power"] / m["sigma"],
                             "texture_class": (m.get("texture") or {}).get("texture_class"),
                             "texture_strength": (m.get("texture") or {}).get("texture_strength"),
                             "friedel_corr": (m.get("texture") or {}).get("friedel_corr"),
                             "maxima_eta_deg": (m.get("texture") or {}).get("maxima_eta_deg")})
        detected = bool(x[i] > 2 * sx[i]) if math.isfinite(sx[i]) else bool(x[i] > 0)
        frac = x[i] / total if total > 0 else None
        frac_sig = sx[i] / total if total > 0 and math.isfinite(sx[i]) else None
        entry = {"name": s["name"], "k_v": float(x[i]), "k_v_sigma": float(sx[i]),
                 "volume_fraction": frac, "volume_fraction_sigma": frac_sig,
                 "detected": detected, "rings_measured_alone": len(own),
                 "rings_shared": sum(1 for m in use if s["name"] in m["phases"] and len(m["phases"]) > 1),
                 "per_ring": per_ring, "density_g_cm3": s["density_g_cm3"],
                 "cell_volume_A3": s["cell_volume_A3"], "debye_waller": s["debye_waller"],
                 "radius_scale": s["radius_scale"]}
        entry["ring_ratios"] = ring_ratios(per_ring)
        entry["texture"] = _phase_texture([m for m in use if s["name"] in m["phases"]
                                           and m["power"] > 3 * m["sigma"]], s["name"])
        if not detected and total > 0 and math.isfinite(sx[i]):
            entry["volume_fraction_upper_3sigma"] = float((x[i] + 3 * sx[i]) / (total + 3 * sx[i]))
        if len(per_ring) >= 2:
            kv = np.array([p["k_v"] for p in per_ring])
            ks = np.array([p["k_v_sigma"] for p in per_ring])
            mean = float(np.sum(kv / ks ** 2) / np.sum(1 / ks ** 2))
            entry["ring_agreement_chi2_reduced"] = float(np.sum(((kv - mean) / ks) ** 2) / (len(kv) - 1))
            entry["ring_spread_relative"] = float(np.std(kv, ddof=1) / abs(mean)) if mean else None
        phase_out.append(entry)
    # weight fractions from the densities
    rho_v = [p["volume_fraction"] * p["density_g_cm3"] if p["volume_fraction"] is not None else 0.0
             for p in phase_out]
    for p, rv in zip(phase_out, rho_v):
        p["weight_fraction"] = rv / sum(rho_v) if sum(rho_v) > 0 else None

    findings = []
    pairs = texture_correlations([m for m in use if m["power"] > 3 * m["sigma"]])
    for p in phase_out:
        t = p["texture"]
        if p["detected"] and t["summary"] in ("textured", "textured and grainy"):
            findings.append(
                f"{p['name']}: textured ({t['detail']}). A still frame sees one section of the "
                "pole figure, so this phase's fraction can be off by about the modulation; rotate "
                "the sample (or sum frames over rotation) before trusting it")
        elif p["detected"] and t["summary"].startswith("grainy"):
            findings.append(f"{p['name']}: grainy rings ({t['detail']}); its error bar carries "
                            "the grain statistics, more frames or a bigger beam narrow it")
    for pr in pairs:
        if not pr["same_phase"] and pr["corr"] >= 0.8:
            findings.append(f"rings {pr['ring_a']} and {pr['ring_b']} share the same texture "
                            f"pattern (corr {pr['corr']:.2f}) but are assigned to different "
                            "phases: check the assignment")
    for p in phase_out:
        if p.get("ring_agreement_chi2_reduced", 0) > 4:
            findings.append(f"{p['name']}: its rings disagree (reduced chi^2 "
                            f"{p['ring_agreement_chi2_reduced']:.1f}, spread "
                            f"{100 * (p.get('ring_spread_relative') or 0):.0f}%): texture, "
                            "graininess or a wrong structure; trust the fraction only to that spread")
        if p["detected"] and p["rings_measured_alone"] == 0:
            findings.append(f"{p['name']}: every ring overlaps another phase; the fraction comes "
                            "from the joint fit only")
        if not p["detected"]:
            ub = p.get("volume_fraction_upper_3sigma")
            findings.append(f"{p['name']}: not detected" + (f" (volume fraction < {100 * ub:.2g}% at 3 sigma)"
                                                             if ub is not None else ""))
    return {"phases": phase_out, "rings": measured, "fit_chi2_reduced": chi2r,
            "texture_correlations": pairs,
            "pixel_noise": sigma_px, "two_theta_max_deg": tth_max,
            "assumptions": [
                "kinematic powder intensities in transmission; absorption common to all rings "
                "(high energy, small angles)",
                "no texture, graininess or microabsorption correction: they show as ring-to-ring "
                "disagreement and as the sector scatter in each ring's error bar; texture and "
                "graininess are measured and reported per ring (5 degree azimuthal profile)",
                "background interpolated per sector between flanking annuli",
                "overlapping rings of different phases fitted jointly, not split"],
            "findings": findings}


def ring_ratios(per_ring: Sequence[Dict[str, Any]], max_pairs: int = 6) -> List[Dict[str, Any]]:
    """I1/I2 for pairs of one phase's own rings (rings shared with another phase are
    left out), against the random-powder ratio R1/R2 from the structure. 1 = as a
    random powder; far from 1 = texture (or a wrong structure, if every sample shows
    the same departure). I1 is the phase's strongest ring."""
    sig = [p for p in per_ring if p["significance"] >= 3]
    if len(sig) < 2:
        return []
    sig = sorted(sig, key=lambda p: -p["power"])
    out = []
    ref = sig[0]
    for o in sig[1:max_pairs + 1]:
        meas = ref["power"] / o["power"]
        exp = ref["R"] / o["R"]
        rel = math.hypot(ref["sigma"] / ref["power"], o["sigma"] / o["power"])
        out.append({"I1": "".join(str(i) for i in ref["hkl"][0]),
                    "I2": "".join(str(i) for i in o["hkl"][0]),
                    "two_theta_1_deg": round(ref["two_theta_deg"], 3),
                    "two_theta_2_deg": round(o["two_theta_deg"], 3),
                    "measured": meas, "measured_sigma": meas * rel, "random_powder": exp,
                    "measured_over_random": meas / exp,
                    "measured_over_random_sigma": meas / exp * rel})
    return out


def write_azimuthal_outputs(res: Dict[str, Any], fdir: str, title: str = "") -> Dict[str, Any]:
    """I vs azimuth for every significant ring: a CSV (the data) and one figure with
    a panel per detected phase, saved as PDF, PNG (300 dpi) and editable SVG."""
    import csv
    import os
    rings = [m for m in res.get("rings", []) if m.get("power") is not None and m.get("sigma")
             and m["power"] > 3 * m["sigma"] and (m.get("texture") or {}).get("profile")]
    if not rings:
        return {}
    os.makedirs(fdir, exist_ok=True)
    centres = [round(-180.0 + (i + 0.5) * 360.0 / TEX_BINS, 2) for i in range(TEX_BINS)]
    csv_path = os.path.join(fdir, "azimuthal_profiles.csv")
    with open(csv_path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ring", "phases", "two_theta_deg", "texture_class", "eta_deg",
                    "I_net_per_bin", "I_over_mean", "I_over_mean_smooth"])
        for m in rings:
            t = m["texture"]
            for e, v, sm in zip(centres, t["profile"], t["smooth_profile"]):
                w.writerow([_ring_label(m), "+".join(m["phases"]), round(m["two_theta_deg"], 4),
                            t["texture_class"], e,
                            "" if v is None else v * t["mean_bin_power"],
                            "" if v is None else v, sm])
    out = {"csv": csv_path}
    try:
        import logging
        logging.getLogger("fontTools").setLevel(logging.WARNING)
        import matplotlib
        matplotlib.use("Agg")
        matplotlib.rcParams["svg.fonttype"] = "none"
        matplotlib.rcParams["pdf.fonttype"] = 42
        import matplotlib.pyplot as plt
        phases = [p["name"] for p in res.get("phases", []) if p.get("detected")]
        phases = [n for n in phases if any(m["phases"] == [n] for m in rings)]
        shared = [m for m in rings if len(m["phases"]) > 1]
        panels = phases + (["shared rings"] if shared else [])
        if not panels:
            return out
        fig, axes = plt.subplots(len(panels), 1, figsize=(7.0, 2.1 * len(panels) + 0.6),
                                 sharex=True, squeeze=False)
        for ax, name in zip(axes[:, 0], panels):
            sel = shared if name == "shared rings" else [m for m in rings if m["phases"] == [name]]
            for m in sorted(sel, key=lambda x: x["two_theta_deg"])[:6]:
                t = m["texture"]
                y = [float("nan") if v is None else v for v in t["profile"]]
                line, = ax.plot(centres, y, lw=0.9, label=f"{_ring_label(m)} · {t['texture_class']}")
                ax.plot(centres, t["smooth_profile"], lw=0.6, ls="--", color=line.get_color())
            ax.axhline(1.0, color="0.6", lw=0.5)
            ax.set_ylabel("I / ring mean")
            ax.set_title(name, loc="left", fontsize=9)
            ax.legend(fontsize=6.5, frameon=False, loc="upper right")
        axes[-1, 0].set_xlabel("azimuth η (deg)")
        axes[-1, 0].set_xlim(-180, 180)
        axes[-1, 0].set_xticks(range(-180, 181, 45))
        if title:
            fig.suptitle(title, fontsize=9)
        fig.tight_layout()
        base = os.path.join(fdir, "azimuthal_profiles")
        fig.savefig(base + ".pdf")
        fig.savefig(base + ".png", dpi=300)
        fig.savefig(base + ".svg", format="svg")
        plt.close(fig)
        out.update(figure_png=base + ".png", figure_pdf=base + ".pdf", figure_svg=base + ".svg")
    except Exception as exc:
        out["figure_error"] = f"{type(exc).__name__}: {exc}"
    return out


def _phase_texture(rings: Sequence[Dict[str, Any]], name: str) -> Dict[str, Any]:
    """One phase's texture from its significant rings (shared rings included)."""
    tx = [(m, m.get("texture") or {}) for m in rings]
    meas = [(m, t) for m, t in tx if t.get("texture_class") not in (None, "not measurable")]
    if not meas:
        return {"summary": "not measurable", "detail": "no ring of this phase with a measurable "
                "azimuthal profile", "rings": []}
    classes = [t["texture_class"] for _, t in meas]
    order = ["textured and grainy", "textured", "grainy (spotty), no clear texture",
             "uniform (random powder)"]
    summary = min(classes, key=order.index)
    strongest = max(meas, key=lambda mt: mt[1].get("texture_strength", 0))
    st = strongest[1]
    detail = (f"strongest on {_ring_label(strongest[0])}: modulation "
              f"{100 * st.get('texture_strength', 0):.0f}%, max/min "
              f"{st.get('smooth_max_over_min') or float('nan'):.2f}, eta/eta+180 corr "
              f"{st.get('friedel_corr', float('nan')):.2f}, maxima at eta "
              f"{st.get('maxima_eta_deg')}; {sum(c.startswith('textured') for c in classes)} of "
              f"{len(classes)} rings textured, {sum('grainy' in c for c in classes)} grainy")
    return {"summary": summary, "detail": detail,
            "rings": [{"ring": _ring_label(m), "class": t["texture_class"],
                       "strength": t.get("texture_strength"), "friedel_corr": t.get("friedel_corr"),
                       "grain_scatter": t.get("grain_scatter"),
                       "maxima_eta_deg": t.get("maxima_eta_deg")} for m, t in meas]}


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
                if cand in fh and getattr(fh[cand], "size", 0):
                    return cand
    except Exception:
        return ""
    return ""


def run_on_files(image_files: Sequence[str], param_file: str, out_dir: str, *, phases: str,
                 dark_file: str = "", skip_frame: int = 0, frame_count: int = 1,
                 data_loc: str = "exchange/data", geometry_runner=None,
                 dark_location: str = "auto") -> Dict[str, Any]:
    """Fractions for each frame file, one JSON per file and one CSV table for all.
    ``dark_location``: the dark is this dataset inside each image file
    (Varex: exchange/data_dark), so every file uses its own."""
    import csv
    import json
    import os
    ph = parse_phases(phases)
    os.makedirs(out_dir, exist_ok=True)
    rows, per_file = [], []
    for f in image_files:
        stem = os.path.basename(f).split(".")[0]
        fdir = os.path.join(out_dir, stem)
        try:
            dloc = embedded_dark(f, dark_location) if not dark_file else ""
            fr = PC.load_frame(f, param_file, fdir, dark_file=dark_file, skip_frame=skip_frame,
                               frame_count=frame_count, data_loc=data_loc,
                               geometry_runner=geometry_runner, dark_location=dloc)
            res = fractions_from_frame(fr["img"], fr["R"], fr["eta"], fr["valid"],
                                       wavelength_A=fr["wavelength_A"], lsd_um=fr["lsd_um"],
                                       px_um=fr["px_um"], phases=ph)
            res.update(image_file=f, param_file=param_file, geometry=fr["geometry"],
                       dark=(dark_file or (f"{dloc} inside the image file" if dloc
                                           else "none (no dark file, none inside the image)")),
                       frames={"skip": skip_frame, "count": frame_count or "all"},
                       wavelength_A=fr["wavelength_A"])
            PC.cleanup_frame(fr, fdir)
            res["azimuthal_outputs"] = write_azimuthal_outputs(res, fdir, title=os.path.basename(f))
        except Exception as exc:
            res = {"image_file": f, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
        with open(os.path.join(fdir if os.path.isdir(fdir) else out_dir,
                               "phase_fractions.json"), "w") as fh:
            json.dump(res, fh, indent=2, default=float)
        per_file.append(res)
        for p in res.get("phases", []):
            rows.append({"file": os.path.basename(f), "phase": p["name"],
                         "volume_fraction": p["volume_fraction"],
                         "volume_fraction_sigma": p["volume_fraction_sigma"],
                         "weight_fraction": p["weight_fraction"], "detected": p["detected"],
                         "upper_3sigma": p.get("volume_fraction_upper_3sigma"),
                         "rings_alone": p["rings_measured_alone"],
                         "ring_chi2_reduced": p.get("ring_agreement_chi2_reduced"),
                         "texture": (p.get("texture") or {}).get("summary"),
                         "texture_detail": (p.get("texture") or {}).get("detail")})
    table = os.path.join(out_dir, "phase_fractions.csv")
    if rows:
        with open(table, "w", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=list(rows[0]))
            wr.writeheader()
            wr.writerows(rows)
    return {"files": per_file, "table": table if rows else None, "rows": rows}
