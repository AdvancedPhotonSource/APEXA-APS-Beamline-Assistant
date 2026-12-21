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
DOMINANT_SHARE = 0.8     # a shared ring is shown as one phase's when it holds this share
#: Each phase's ring radii are scaled to the measured rings within +/- this. One
#: factor covers both a lattice that differs from the CIF (alloying, temperature,
#: strain) and a sample that is not at the calibrant's distance (thickness, wheel
#: position): 1% at ~1 m moves a ring at 670 px by 7 px, past the window.
MAX_RADIUS_SCALE = 0.025
SCALE_STEP = 1e-4
# How far one phase's lattice may sit from its CIF relative to the common scale
# (sample-detector distance). Free per-phase scales of +/-2.5% let a dense minor-
# phase pattern slide onto the matrix's rings and take them (mpe_dec26: NbN, NbC
# and Cr23C6 at 0.976..1.009 against Fe at 0.998). Widen for a solid solution.
LATTICE_TOLERANCE = 0.005


# ── phases with structures ─────────────────────────────────────────────────

def parse_phases(spec: str) -> List[Dict[str, Any]]:
    """Candidate phases: "name=/path.cif; name:sg:lattice:atoms; ..." or a folder,
    in which case every *.cif in it is a candidate named by its file stem."""
    import glob
    import os
    sp = (spec or "").strip()
    if sp and os.path.isdir(os.path.expanduser(sp)):
        files = sorted(glob.glob(os.path.join(os.path.expanduser(sp), "*.cif")))
        if not files:
            raise ValueError(f"no .cif files in {sp}")
        sp = ";".join(f"{os.path.splitext(os.path.basename(f))[0]}={f}" for f in files)
    return _parse_phase_list(sp)


def _parse_phase_list(spec: str) -> List[Dict[str, Any]]:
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
    sv = np.bincount(sec[ring], weights=v[ring], minlength=n_sectors)
    sr = np.bincount(sec[ring], weights=r[ring], minlength=n_sectors)

    def per_sector(mask):
        """(median value, mean radius, count) of the masked pixels in each sector."""
        ss, vv, rr_ = sec[mask], v[mask], r[mask]
        cnt = np.bincount(ss, minlength=n_sectors)
        rmean = np.bincount(ss, weights=rr_, minlength=n_sectors) / np.maximum(cnt, 1)
        med = np.full(n_sectors, np.nan)
        if ss.size:
            o = np.lexsort((vv, ss))
            ss, vv = ss[o], vv[o]
            starts = np.searchsorted(ss, np.arange(n_sectors))
            for k in np.nonzero(cnt)[0]:
                c = cnt[k]
                a = starts[k]
                med[k] = 0.5 * (vv[a + (c - 1) // 2] + vv[a + c // 2])
        return med, rmean, cnt

    bi, ri, ni = per_sector(inner)
    bo, ro, no = per_sector(outer)
    powers: List[Optional[float]] = [None] * n_sectors
    for k in range(n_sectors):
        n = n_ring[k]
        if full == 0 or n < 0.7 * full or (ni[k] < 5 and no[k] < 5):
            continue
        if ni[k] >= 5 and no[k] >= 5:
            slope = (bo[k] - bi[k]) / max(ro[k] - ri[k], 1e-6)
            bg_sum = n * bi[k] + slope * (sr[k] - n * ri[k])
        else:
            bg_sum = n * (bi[k] if ni[k] >= 5 else bo[k])
        # scaled to the sector's full pixel count, so a partly masked sector counts whole
        powers[k] = float(sv[k] - bg_sum) * full / n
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

TEX_BINS = 360           # 1 degree azimuthal bins (J. Almer: integrate eta in 1 deg)
TI_AVERAGE_DEG = 1.0     # I1 (min) / I2 (max) read from the 1-degree bins, no smoothing
                         # (J. Almer); >1 reads them from a running average of that width


def _avg_text() -> str:
    """How I1/I2 were read, for captions."""
    return ("the 1° bins (no smoothing)" if TI_AVERAGE_DEG <= 1
            else f"the {TI_AVERAGE_DEG:g}° running average")
TEX_HARMONICS = 6        # smooth part: features of 30 degrees and wider
TEX_MIN_COVERAGE = 0.75
TEX_MIN_STRENGTH = 0.10  # smooth modulation (fraction of the mean) called texture
TEX_MIN_FRIEDEL = 0.4    # eta / eta+180 correlation called texture
GRAINY_NOISE_X = 3.0     # bin scatter above counting noise by this factor = grainy
GRAINY_MIN_REL = 0.15


def peak_window(img, R, valid, r0: float, half_w: float, dr: float = 0.25) -> Dict[str, Any]:
    """Peak centre and FWHM of a ring from its full-360 radial profile (J. Almer:
    take the peak position from the full integration, then integrate azimuthally in
    a window twice its width). The profile is binned at ``dr`` px within r0 +/-
    (half_w + 3); a linear background through the two ends is removed; the centre
    is the half-maximum midpoint, the FWHM from the interpolated crossings. Falls
    back to (r0, half_w) when no clean peak is found ('measured' False)."""
    reach = half_w + 3.0
    sel = valid & (np.abs(R - r0) <= reach)
    out = {"centre_px": float(r0), "fwhm_px": float(half_w), "measured": False}
    if sel.sum() < 50:
        return out
    r, v = R[sel], img[sel].astype(float)
    nb = int(2 * reach / dr) + 1
    ib = ((r - (r0 - reach)) / dr).astype(int).clip(0, nb - 1)
    cnt = np.bincount(ib, minlength=nb)
    prof = np.where(cnt > 0, np.bincount(ib, weights=v, minlength=nb) / np.maximum(cnt, 1), np.nan)
    rc = r0 - reach + (np.arange(nb) + 0.5) * dr
    ok = np.isfinite(prof)
    if ok.sum() < 10:
        return out
    edge = max(2, int(1.5 / dr))
    lo, hi = np.nanmedian(prof[:edge]), np.nanmedian(prof[-edge:])
    net = prof - (lo + (hi - lo) * (rc - rc[0]) / max(rc[-1] - rc[0], 1e-9))
    core = ok & (np.abs(rc - r0) <= half_w)
    if not core.any():
        return out
    i = int(np.nanargmax(np.where(core, net, -np.inf)))
    top = net[i]
    if not np.isfinite(top) or top <= 0:
        return out
    half = top / 2
    j = i
    while j > 0 and np.isfinite(net[j - 1]) and net[j] > half:
        j -= 1
    k = i
    while k < nb - 1 and np.isfinite(net[k + 1]) and net[k] > half:
        k += 1
    if net[j] > half or net[k] > half:            # never fell to half maximum
        return out
    left = rc[j] + (half - net[j]) / (net[j + 1] - net[j]) * dr if net[j + 1] != net[j] else rc[j]
    right = rc[k - 1] + (net[k - 1] - half) / (net[k - 1] - net[k]) * dr if net[k - 1] != net[k] else rc[k]
    fwhm = float(right - left)
    if not (dr <= fwhm <= 2 * half_w + 2):
        return out
    return {"centre_px": float((left + right) / 2), "fwhm_px": max(fwhm, 1.0), "measured": True}


def ring_texture(img, R, eta, valid, r0: float, half_w: float, exclude=(),
                 pixel_sigma: float = float("nan"), recentre: bool = True) -> Dict[str, Any]:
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
    # Integrated intensity per 1 degree bin in a window twice the measured FWHM,
    # centred on the measured peak of the full-360 profile (J. Almer).
    # recentre=False: the window is exactly r0 +/- half_w (a chosen 2theta band).
    pw = (peak_window(img, R, valid, r0, half_w) if recentre
          else {"centre_px": float(r0), "fwhm_px": float(half_w), "measured": False})
    rc_, hw_ = pw["centre_px"], (pw["fwhm_px"] if pw["measured"] else half_w)
    sp, full = _sector_powers(img, R, eta, valid, rc_, hw_, exclude, TEX_BINS)
    got = np.array([x is not None for x in sp])
    cov = float(got.mean())
    out: Dict[str, Any] = {"coverage": cov, "window": {
        "centre_px": round(rc_, 3), "half_width_px": round(hw_, 3),
        "fwhm_px": round(pw["fwhm_px"], 3) if pw["measured"] else None,
        "rule": ("peak of the full-360 profile +/- FWHM (twice the width)" if pw["measured"]
                 else "chosen 2theta +/- chosen half-width" if not recentre
                 else "no clean peak in the full-360 profile: predicted ring +/- the fit window")}}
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
    # Texture index as plotted: I2/I1 = max/min of the TI_AVERAGE_DEG running average of
    # the integrated intensity in 1-degree bins (one sentence to explain, unlike a
    # harmonic fit; the average keeps a single grain spot from setting I2).
    kav = max(1, int(round(TI_AVERAGE_DEG * TEX_BINS / 360.0)))
    ext = np.concatenate([filled[-kav:], filled, filled[:kav]])
    run = np.convolve(ext, np.ones(kav) / kav, mode="same")[kav:-kav]
    i1, i2 = float(run.min() * mean), float(run.max() * mean)
    # noise of the running average in integrated counts (pixel noise x sqrt(pixels))
    n_avg = (pixel_sigma * math.sqrt(full / kav) if math.isfinite(pixel_sigma) else 0.0)
    ti_floor = i1 < 3 * n_avg
    out.update(texture_class=cls, texture_strength=strength, mean_bin_power=mean,
               I1_integrated=i1, I2_integrated=i2,
               texture_index=(i2 / i1 if i1 > 0 and not ti_floor else None),
               texture_index_lower_limit=(i2 / (3 * n_avg) if ti_floor and n_avg > 0 else None),
               running_average_noise=n_avg,
               I1_eta_deg=round(-180.0 + (int(np.argmin(run)) + 0.5) * 360.0 / TEX_BINS, 1),
               I2_eta_deg=round(-180.0 + (int(np.argmax(run)) + 0.5) * 360.0 / TEX_BINS, 1),
               running_profile=[round(float(v), 4) for v in run],
               # the same from the 1-degree bins themselves (no averaging)
               I1_1deg=float(np.nanmin(vals)), I2_1deg=float(np.nanmax(vals)),
               I1_1deg_eta_deg=round(-180.0 + (int(np.nanargmin(vals)) + 0.5) * 360.0 / TEX_BINS, 1),
               I2_1deg_eta_deg=round(-180.0 + (int(np.nanargmax(vals)) + 0.5) * 360.0 / TEX_BINS, 1),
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


def _ring_label(m: Dict[str, Any], max_members: int = 2) -> str:
    """Short ring name: the members holding most of the fitted intensity first, the
    rest counted (a shared ring of a dense structure can have ten members)."""
    share = m.get("contributions") or {}
    mem = sorted(m["members"], key=lambda x: -(share.get(x["phase"]) or 0.0))
    shown = [f"{x['phase']} {''.join(str(i) for i in x['hkl'])}" for x in mem[:max_members]
             if (share.get(x["phase"]) or 0.0) >= 0.1 or not share]
    if not shown:
        shown = [f"{mem[0]['phase']} {''.join(str(i) for i in mem[0]['hkl'])}"]
    rest = len(mem) - len(shown)
    return " + ".join(shown) + (f" +{rest} weak" if rest > 0 else "") + \
        f" ({m['two_theta_deg']:.2f}°)"


def _ring_fwhm(r_px: float, peaks: Sequence[Dict[str, Any]], default_fwhm: float) -> float:
    near = [p for p in peaks if abs(p["r_px"] - r_px) <= max(3.0, p["fwhm_px"])]
    return float(near[0]["fwhm_px"]) if near else float(default_fwhm)


def _ring_width(r_px: float, peaks: Sequence[Dict[str, Any]], default_fwhm: float) -> float:
    return max(4.0, 1.5 * _ring_fwhm(r_px, peaks, default_fwhm))


def fit_radius_scale(rings_r_R, rr, excess, sig_bin, r_max, centre: float = 1.0,
                     half_range: float = MAX_RADIUS_SCALE) -> Dict[str, Any]:
    """Scale k on every ring radius of one phase that best lines its rings up with
    the radial profile's peaks: maximise sum_i w_i excess(k r_i)/sigma(k r_i) over
    k in 1 +/- MAX_RADIUS_SCALE, weights w_i from the rings' calculated strengths.
    Accepted only when the best score stands out from the scan (median + 6 MAD) and
    rises at least 3 sigma; otherwise k = 1 (no detectable rings to align)."""
    pts = [(r, w) for r, w in rings_r_R if 0 < r < r_max / (centre + half_range) - 3]
    if not pts:
        return {"scale": centre, "fitted": False, "reason": "no ring on the detector"}
    r = np.array([p[0] for p in pts])
    w = np.array([p[1] for p in pts])
    w = w / w.max()
    snr = np.where(sig_bin > 0, excess / np.where(sig_bin > 0, sig_bin, 1.0), 0.0)
    ks = np.arange(centre - half_range, centre + half_range + SCALE_STEP / 2, SCALE_STEP)
    scores = np.array([np.sum(w * np.interp(k * r, rr, snr, left=0, right=0)) for k in ks])
    i = int(np.argmax(scores))
    med = float(np.median(scores))
    mad = float(np.median(np.abs(scores - med))) * 1.4826 or 1e-12
    out = {"scale": centre, "fitted": False, "score_best": float(scores[i]),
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

PATTERN_DR_PX = 0.5      # radial bin of the whole-pattern fit
PATTERN_SECTORS = 16     # azimuthal sectors fitted separately for the error bar
PATTERN_REACH = 3.0      # bins within this many sigma of a predicted ring are fitted


def _sector_profiles(img, R, eta, valid, r_lo: float, r_hi: float, n_sec: int):
    """Mean intensity per (radial bin, sector), the pixel count, and the full-ring profile."""
    sel = valid & (R >= r_lo) & (R < r_hi)
    nb = int((r_hi - r_lo) / PATTERN_DR_PX) + 1
    ir = ((R[sel] - r_lo) / PATTERN_DR_PX).astype(int).clip(0, nb - 1)
    isec = (((eta[sel] + 180.0) % 360.0) / (360.0 / n_sec)).astype(int).clip(0, n_sec - 1)
    v = img[sel].astype(float)
    idx = ir * n_sec + isec
    cnt = np.bincount(idx, minlength=nb * n_sec).reshape(nb, n_sec).astype(float)
    tot = np.bincount(idx, weights=v, minlength=nb * n_sec).reshape(nb, n_sec)
    sec = np.where(cnt > 0, tot / np.maximum(cnt, 1), np.nan)
    c_all = cnt.sum(axis=1)
    full = np.where(c_all > 0, tot.sum(axis=1) / np.maximum(c_all, 1), np.nan)
    rc = r_lo + (np.arange(nb) + 0.5) * PATTERN_DR_PX
    return rc, sec, cnt, full, c_all


WIDTH_FACTORS = tuple(round(0.3 * 1.15 ** i, 3) for i in range(14))  # 0.3 .. 1.9
DETECT_Z = 3.0           # robust (sector-median / MAD) significance a phase needs to join
MIN_CHI2_GAIN = 0.01     # ... and lower chi^2 by this fraction overall (phase with no ring of its own)
MIN_LOCAL_GAIN = 0.25    # ... or by this fraction on the bins of its own rings (provisional)
OWN_RING_LEVEL = 0.05    # a bin belongs to a phase's own ring above this share of its peak model


def _phase_columns(rc, rings_by_phase, n_phases, width_factor: float = 1.0):
    """Model mean pixel intensity per unit K*v for each phase: every ring of the
    phase is a Gaussian of its own width at its (scaled) radius, holding power R_hkl
    spread around its circumference 2*pi*r0."""
    A = np.zeros((len(rc), n_phases))
    near = np.zeros(len(rc), bool)
    for pi in range(n_phases):
        for rg in rings_by_phase.get(pi, []):
            sig = max(rg.get("fwhm_px", rg["half_width_px"] / 1.5) / 2.3548 * width_factor, 0.5)
            g = np.exp(-0.5 * ((rc - rg["r_px"]) / sig) ** 2) / (sig * math.sqrt(2 * math.pi))
            A[:, pi] += rg["R"] / (2 * math.pi * rg["r_px"]) * g
            near |= np.abs(rc - rg["r_px"]) <= PATTERN_REACH * sig
    return A, near


def _fit_profile(A, y, w, use):
    ok = use & np.isfinite(y) & (w > 0)
    if ok.sum() < A.shape[1] + 3:
        return None, None
    Aw = A[ok] * w[ok, None]
    keep = np.abs(Aw).sum(axis=0) > 0
    x = np.zeros(A.shape[1])
    if keep.any():
        x[keep] = _nnls(Aw[:, keep], y[ok] * w[ok])
    resid = (A[ok] @ x - y[ok]) * w[ok]
    dof = max(int(ok.sum()) - int(np.sum(x > 0)), 1)
    return x, float(np.sum(resid ** 2) / dof)


def _detection_z(xs_sec, cols, x_full, s_full):
    """Is each phase there? The median of its sector amplitudes over their robust
    spread (1.4826 MAD / sqrt n): one sector holding a giant grain spot cannot hide
    a phase seen in every sector, while its amount keeps the full scatter as error
    bar. Falls back to x/sigma with fewer than 4 sectors."""
    out = {}
    xs = np.asarray(xs_sec) if xs_sec is not None and len(xs_sec) >= 4 else None
    for k, c in enumerate(cols):
        if xs is not None:
            col = xs[:, k]
            med = float(np.median(col))
            mad = 1.4826 * float(np.median(np.abs(col - med))) / math.sqrt(len(col))
            floor = float(s_full[c]) / math.sqrt(len(col)) if np.isfinite(s_full[c]) else 0.0
            spread = max(mad, floor * 1e-3, 1e-300)
            out[c] = med / spread if med > 0 else 0.0
        else:
            out[c] = (x_full[c] / s_full[c]) if s_full[c] and np.isfinite(s_full[c]) and s_full[c] > 0 else 0.0
    return out


def _fit_with_sectors(A, y_full, w_full, sec_y, sec_w, near, cols, return_sectors=False):
    """Fit the full ring and each sector with the phases in ``cols``. Returns
    (x, sigma, chi2r, n_sectors), x and sigma over all phases (0 outside cols).
    sigma = max(sector scatter / sqrt(n), counting error of the full fit): the
    scatter carries graininess and texture, the counting error is the floor."""
    n = A.shape[1]
    x = np.zeros(n)
    sig = np.full(n, np.nan)
    if not cols:
        return (x, sig, float("nan"), 0, None) if return_sectors else (x, sig, float("nan"), 0)
    sub = A[:, cols]
    xf, chi2r = _fit_profile(sub, y_full, w_full, near)
    if xf is None:
        return (x, sig, float("nan"), 0, None) if return_sectors else (x, sig, float("nan"), 0)
    x[cols] = xf
    ok = near & (w_full > 0)
    try:
        Aw = sub[ok] * w_full[ok, None]
        s_fit = np.sqrt(np.clip(np.diag(np.linalg.pinv(Aw.T @ Aw)), 0, None))
    except Exception:
        s_fit = np.full(len(cols), np.nan)
    xs = []
    for yj, wj in zip(sec_y, sec_w):
        xj, _ = _fit_profile(sub, yj, wj, near)
        if xj is not None:
            xs.append(xj)
    if len(xs) >= 4:
        s_sec = np.std(np.array(xs), axis=0, ddof=1) / math.sqrt(len(xs))
        sig[cols] = np.fmax(s_sec, np.nan_to_num(s_fit))
    else:
        sig[cols] = s_fit * math.sqrt(max(chi2r, 1.0))
    if return_sectors:
        return x, sig, chi2r, len(xs), (np.array(xs) if xs else None)
    return x, sig, chi2r, len(xs)


def _whole_pattern(img, R, eta, valid, rings, by_phase, n_phases, sigma_px, r_max):
    """Phase identification and amounts from the full-azimuth radial profile.

    Phase by phase (J. Almer's loop): start from no phase; at each step add the
    candidate whose amplitude is most significant when fitted with the phases
    already chosen; stop when none reaches DETECT_Z sigma. The order is the phase
    ID. A candidate never chosen gets an upper limit from a fit with it added."""
    out = {"x": np.zeros(n_phases), "sigma": np.full(n_phases, np.nan), "chi2r": float("nan"),
           "width_factor": None, "sector_fits": 0, "order": [], "z_at_entry": {}}
    if not rings:
        return out
    r_lo = max(1.0, min(rg["r_px"] for rg in rings) - 20)
    r_hi = min(r_max, max(rg["r_px"] for rg in rings) + 20)
    rc, sec_prof, sec_cnt, full_prof, full_cnt = _sector_profiles(
        img, R, eta, valid, r_lo, r_hi, PATTERN_SECTORS)
    win = int(PC.SHARP_WINDOW / PATTERN_DR_PX) | 1
    y_full = full_prof - PC._runmed(full_prof, win)
    w_full = np.where(full_cnt >= PC.MIN_BIN_PIXELS / 4, np.sqrt(full_cnt) / max(sigma_px, 1e-12), 0.0)
    _, near = _phase_columns(rc, by_phase, n_phases, max(WIDTH_FACTORS))
    sec_y, sec_w = [], []
    for j in range(PATTERN_SECTORS):
        wj = np.where(sec_cnt[:, j] >= 3, np.sqrt(sec_cnt[:, j]) / max(sigma_px, 1e-12), 0.0)
        if np.mean(wj[near] > 0) < 0.7:              # sector mostly off the detector
            continue
        sec_y.append(sec_prof[:, j] - PC._runmed(sec_prof[:, j], win))
        sec_w.append(wj)
    # common peak-width factor: best full-ring fit with every candidate in
    allc = list(range(n_phases))
    best = None
    for wf in WIDTH_FACTORS:
        Aw_, _ = _phase_columns(rc, by_phase, n_phases, wf)
        xw, cw = _fit_profile(Aw_, y_full, w_full, near)
        if xw is not None and (best is None or cw < best[1]):
            best = (wf, cw, Aw_)
    if best is None:
        return out
    wf, _, A = best
    out["width_factor"] = wf
    def fit_z(cols):
        xc, sc, cc, _, xs_sec = _fit_with_sectors(A, y_full, w_full, sec_y, sec_w, near, cols,
                                                  return_sectors=True)
        return cc, _detection_z(xs_sec, cols, xc, sc), xc

    okb = near & (w_full > 0) & np.isfinite(y_full)

    def chi2_on(x, bins):
        b = bins & okb
        if not b.any():
            return float("nan")
        return float(np.sum(((A[b] @ x - y_full[b]) * w_full[b]) ** 2))

    colmax = np.array([A[:, c].max() if np.any(A[:, c]) else 1.0 for c in range(n_phases)])
    share = A / np.where(colmax > 0, colmax, 1.0)[None, :]

    def own_bins(c, others):
        b = share[:, c] > OWN_RING_LEVEL
        for k in others:
            b &= share[:, k] <= OWN_RING_LEVEL
        return b

    # Stepwise phase identification. A candidate joins when it is significant
    # (robust sector z, so one giant grain spot neither makes nor hides a phase)
    # AND it improves the fit where it alone has rings (MIN_LOCAL_GAIN on its own
    # ring bins; MIN_CHI2_GAIN overall if it has none). Significance alone is not
    # enough at high counts: a phase can take a consistent sliver of the matrix's
    # misfit (z 10) while fitting none of its own rings. The candidate lowering
    # chi^2 most joins first; a chosen phase that stops qualifying leaves.
    def qualifies(c, others, x_without, x_with, cc_without, cc_with):
        ob = own_bins(c, others)
        if (ob & okb).sum() >= 3:
            before, after = chi2_on(x_without, ob), chi2_on(x_with, ob)
            gain = 1 - after / before if before and np.isfinite(before) and before > 0 else 0.0
            return gain >= MIN_LOCAL_GAIN, gain, "own rings"
        gain = 1 - cc_with / cc_without if cc_without and np.isfinite(cc_without) else 0.0
        return gain >= MIN_CHI2_GAIN, gain, "overall"

    chosen: List[int] = []
    removed: set = set()
    x_cur = np.zeros(n_phases)
    cur = chi2_on(x_cur, okb) / max(int(okb.sum()), 1)
    for _ in range(2 * n_phases + 2):
        cand = []
        for c in allc:
            if c in chosen or c in removed or not np.any(A[:, c]):
                continue
            cc, zz, xc = fit_z(chosen + [c])
            if not np.isfinite(cc) or zz[c] < DETECT_Z:
                continue
            ok_, gain, where = qualifies(c, chosen, x_cur, xc, cur, cc)
            if ok_:
                cand.append((cc, -zz[c], c, gain, where))
        if not cand:
            break
        cc, mz, c, gain, where = min(cand)
        chosen.append(c)
        out["z_at_entry"][c] = float(-mz)
        out.setdefault("chi2_gain_at_entry", {})[c] = {"gain": float(gain), "measured_on": where}
        cur, zz, x_cur = fit_z(chosen)
        for k in list(chosen):
            if k == c:
                continue
            rest = [j for j in chosen if j != k]
            c_rest, _, x_rest = fit_z(rest)
            ok_, _, _ = qualifies(k, rest, x_rest, x_cur, c_rest, cur)
            if zz.get(k, 0.0) < DETECT_Z or not ok_:
                chosen.remove(k)
                removed.add(k)
                out["z_at_entry"].pop(k, None)
                out["chi2_gain_at_entry"].pop(k, None)
                out.setdefault("dropped", []).append(k)
                cur, zz, x_cur = fit_z(chosen)
    out["order"] = chosen
    x, sig, chi2r, nsec = _fit_with_sectors(A, y_full, w_full, sec_y, sec_w, near, chosen)
    for c in allc:
        if c not in chosen and np.any(A[:, c]):
            xc, sc, _, _ = _fit_with_sectors(A, y_full, w_full, sec_y, sec_w, near, chosen + [c])
            x[c], sig[c] = 0.0, sc[c]
            out.setdefault("trial", {})[c] = float(xc[c])
    ok = near & (w_full > 0) & np.isfinite(y_full)
    m_full = A @ x
    den = float(np.sum((w_full[ok] * y_full[ok]) ** 2))
    rwp = math.sqrt(float(np.sum((w_full[ok] * (y_full[ok] - m_full[ok])) ** 2)) / den) if den > 0 else float("nan")
    out.update(x=x, sigma=sig, chi2r=chi2r, sector_fits=nsec, rwp=rwp,
               profile={"r_px": rc, "y": y_full, "fitted": near & (w_full > 0),
                        "components": A * x[None, :]})
    return out


def _nnls(A: np.ndarray, b: np.ndarray) -> np.ndarray:
    try:
        from scipy.optimize import nnls
        return nnls(A, b)[0]
    except Exception:
        x, *_ = np.linalg.lstsq(A, b, rcond=None)
        return np.clip(x, 0, None)


def fractions_from_frame(img, R, eta, valid, *, wavelength_A: float, lsd_um: float,
                         px_um: float, phases: Sequence[Dict[str, Any]],
                         lattice_tolerance: float = LATTICE_TOLERANCE) -> Dict[str, Any]:
    """Volume fractions of the given phases from one calibrated frame.
    Ring positions: one common radius scale (sample-detector distance), fitted on
    the phase that aligns best; every other phase may move only
    ``lattice_tolerance`` (fraction) from it, so no phase slides onto another's rings."""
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
    sig_bin = sigma_px / np.sqrt(np.maximum(cnt, 1))
    pts_of = {id(s): [(r_of(rg["two_theta_deg"]), rg["R"]) for rg in s["rings"]] for s in strengths}
    for s in strengths:
        s["radius_scale"] = fit_radius_scale(pts_of[id(s)], rr, excess, sig_bin, r_max)
    # The common scale comes from the phase that aligns best (a sample off the
    # calibrant's distance moves every ring by the same factor). Every other phase
    # is refitted within lattice_tolerance of it, or takes it when its rings are
    # too weak to align.
    fitted = [s for s in strengths if s["radius_scale"].get("fitted")]
    if fitted:
        ref = max(fitted, key=lambda s: s["radius_scale"]["score_best"] - s["radius_scale"]["score_median"])
        k0 = ref["radius_scale"]["scale"]
        for s in strengths:
            if s is ref:
                s["radius_scale"]["role"] = "common scale"
                continue
            free = s["radius_scale"]
            loc = fit_radius_scale(pts_of[id(s)], rr, excess, sig_bin, r_max,
                                   centre=k0, half_range=max(lattice_tolerance, SCALE_STEP * 3))
            if loc.get("fitted"):
                s["radius_scale"] = dict(loc, relative_to=ref["name"])
            else:
                s["radius_scale"] = dict(loc, scale=k0, borrowed_from=ref["name"],
                                         note=f"uses {ref['name']}'s scale (common distance offset); "
                                              f"no alignment within ±{100 * lattice_tolerance:.2g}% of it")
            if free.get("fitted") and abs(free["scale"] - s["radius_scale"]["scale"]) > lattice_tolerance:
                s["radius_scale"]["free_fit_rejected"] = (
                    f"a free fit put this phase at {free['scale']:.4f} "
                    f"({100 * (free['scale'] / k0 - 1):+.2f}% from {ref['name']}), more than the "
                    f"±{100 * lattice_tolerance:.2g}% lattice tolerance: there its rings sit on "
                    "another phase's peaks; widen lattice_tolerance only for a known solid solution")

    # every predicted ring, then groups of rings too close to measure apart
    rings = []
    for pi, s in enumerate(strengths):
        k = s["radius_scale"]["scale"]
        for rg in s["rings"]:
            r0 = r_of(rg["two_theta_deg"]) * k
            if r0 > r_max - 3:
                continue
            rings.append(dict(rg, phase=s["name"], phase_index=pi, r_px=r0,
                              half_width_px=_ring_width(r0, peaks, default_fwhm),
                              fwhm_px=min(_ring_fwhm(r0, peaks, default_fwhm), 3 * default_fwhm)))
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

    # Whole-pattern fit: the radial profile is the sum over phases of K*v_a times
    # the phase's ring pattern (positions from the structure and the fitted radius
    # scale, relative powers R_hkl, widths from the measured peaks). Overlapping
    # rings are separated by their shape and by each phase's other rings, never by
    # grouping. The full-ring fit gives the value; 16 sectors fitted on their own
    # give the error bar, so graininess and texture widen it.
    names = [s["name"] for s in strengths]
    by_phase: Dict[int, List[Dict[str, Any]]] = {}
    for rg in rings:
        by_phase.setdefault(rg["phase_index"], []).append(rg)
    use = [m for m in measured if m.get("power") is not None and m["sigma"] and m["sigma"] > 0]
    wp = _whole_pattern(img, R, eta, valid, rings, by_phase, len(names), sigma_px, r_max)
    x, sx, chi2r, width_factor, xs = wp["x"], wp["sigma"], wp["chi2r"], wp["width_factor"], wp["sector_fits"]
    phase_order = [names[i] for i in wp["order"]]
    total = float(np.sum(x))
    # each measured ring group's dominant phase, from the fitted amounts
    for m in measured:
        contrib = {}
        for mb in m["members"]:
            contrib[mb["phase"]] = contrib.get(mb["phase"], 0.0) + x[names.index(mb["phase"])] * mb["R"]
        tot_c = sum(contrib.values())
        m["contributions"] = {k: (v / tot_c if tot_c > 0 else None) for k, v in contrib.items()}
        dom = max(contrib, key=contrib.get) if tot_c > 0 else None
        m["dominant_phase"] = dom if dom and contrib[dom] >= DOMINANT_SHARE * tot_c else None

    phase_out = []
    for i, s in enumerate(strengths):
        own = [m for m in use if m["phases"] == [s["name"]] or m.get("dominant_phase") == s["name"]]
        per_ring = []
        for m in own:
            Rg = sum(xx["R"] for xx in m["members"] if xx["phase"] == s["name"])
            # other phases' share of a shared ring, from the whole-pattern amounts
            others = sum(x[names.index(xx["phase"])] * xx["R"] for xx in m["members"]
                         if xx["phase"] != s["name"])
            own_power = m["power"] - others
            per_ring.append({"hkl": [xx["hkl"] for xx in m["members"] if xx["phase"] == s["name"]],
                             "label": _ring_label(m),
                             "two_theta_deg": m["two_theta_deg"], "power": own_power,
                             "power_total": m["power"], "power_other_phases": others,
                             "sigma": m["sigma"], "R": Rg, "k_v": own_power / Rg,
                             "k_v_sigma": m["sigma"] / Rg,
                             "significance": own_power / m["sigma"],
                             "texture_index": (m.get("texture") or {}).get("texture_index"),
                             "_ring": m,
                             "texture_class": (m.get("texture") or {}).get("texture_class"),
                             "texture_strength": (m.get("texture") or {}).get("texture_strength"),
                             "friedel_corr": (m.get("texture") or {}).get("friedel_corr"),
                             "maxima_eta_deg": (m.get("texture") or {}).get("maxima_eta_deg")})
        detected = s["name"] in phase_order
        frac = x[i] / total if total > 0 else None
        frac_sig = sx[i] / total if total > 0 and math.isfinite(sx[i]) else None
        entry = {"name": s["name"], "k_v": float(x[i]), "k_v_sigma": float(sx[i]),
                 "volume_fraction": frac, "volume_fraction_sigma": frac_sig,
                 "detected": detected, "rings_measured_alone": len(own),
                 "sector_fits": int(xs),
                 "rings_shared": sum(1 for m in use if s["name"] in m["phases"] and len(m["phases"]) > 1),
                 "per_ring": per_ring, "density_g_cm3": s["density_g_cm3"],
                 "cell_volume_A3": s["cell_volume_A3"], "debye_waller": s["debye_waller"],
                 "radius_scale": s["radius_scale"]}
        entry["ring_ratios"] = ring_ratios(per_ring)
        entry["ring_comparison"] = ring_comparison(per_ring, x, i, sx)
        entry["texture"] = _phase_texture([m for m in own if m["power"] > 3 * m["sigma"]], s["name"])
        entry["phase_id"] = (phase_order.index(s["name"]) + 1) if detected else None
        trial = (wp.get("trial") or {}).get(i, 0.0)
        if not detected and total > 0 and math.isfinite(sx[i]):
            ub = max(trial, 0.0) + 3 * sx[i]
            entry["volume_fraction_upper_3sigma"] = float(ub / (total + ub))
        if detected:
            entry["significance_at_entry"] = wp["z_at_entry"].get(i)
            entry["chi2_gain_at_entry"] = (wp.get("chi2_gain_at_entry") or {}).get(i)
        entry["texture_index"] = _texture_index(own)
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
    for p in phase_out:
        rc_ = [c for c in p.get("ring_comparison") or [] if c["fraction_from_this_ring"] is not None]
        if p["detected"] and len(rc_) >= 2:
            fr = [c["fraction_from_this_ring"] for c in rc_]
            sg = max(math.hypot(a["fraction_sigma"] or 0, b["fraction_sigma"] or 0)
                     for a in rc_ for b in rc_ if a is not b) or 1e-12
            if (max(fr) - min(fr)) > 3 * sg:
                findings.append(f"{p['name']}: the fraction depends on the ring used ("
                                + ", ".join(f"{c['role']} {c['ring']}: {100 * c['fraction_from_this_ring']:.2f}%"
                                            for c in rc_)
                                + "); a main ring low against faint ones suggests extinction or "
                                  "texture, a faint ring high an overlap or a wrong structure")
    for pr in pairs:
        if not pr["same_phase"] and pr["corr"] >= 0.8:
            findings.append(f"rings {pr['ring_a']} and {pr['ring_b']} share the same texture "
                            f"pattern (corr {pr['corr']:.2f}) but are assigned to different "
                            "phases: check the assignment")
    for p in phase_out:
        vf, sv = p.get("volume_fraction"), p.get("volume_fraction_sigma")
        if p["detected"] and vf is not None and sv and vf < 3 * sv:
            findings.append(f"{p['name']}: TENTATIVE, {100 * vf:.2g} ± {100 * sv:.1g}% is under 3 sigma "
                            "in amount (it entered because it fits rings of its own); confirm with more "
                            "frames or the other treatments of the same alloy")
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
    clusters = ring_clusters(measured)
    try:
        tpeaks = texture_peaks(img, R, eta, valid, peaks, rings, sigma_px, tth)
    except Exception as exc:                     # texture view must never sink the fractions
        tpeaks = []
        findings.append(f"texture peaks not measured: {type(exc).__name__}: {exc}")
    rwp = wp.get("rwp")
    if chi2r and np.isfinite(chi2r) and chi2r > 100 and rwp is not None and np.isfinite(rwp):
        findings.append(f"fit Rwp {100 * rwp:.1f}% (reduced chi^2 {chi2r:.3g}): chi^2 assumes "
                        "counting noise only, so at these intensities ring-height differences from "
                        "graininess, texture or extinction dominate it; judge the fit by Rwp and the "
                        "radial-fit figure")
    return {"phases": phase_out, "rings": measured, "fit_chi2_reduced": chi2r, "fit_rwp": rwp,
            "ring_clusters": clusters, "texture_peaks": tpeaks,
            "method": "whole-pattern fit of the radial profile (one amplitude per phase, "
                      "ring powers fixed by the structure); error bar from 16 sector fits",
            "peak_width_factor": width_factor,
            "phase_ids": phase_order,
            "_profile": (dict(wp["profile"], tth_deg=np.degrees(np.arctan(wp["profile"]["r_px"] * px_um / lsd_um)),
                              names=names,
                              ring_tth={n: [rg["two_theta_deg"] for rg in rings if rg["phase"] == n]
                                        for n in names})
                         if wp.get("profile") else None),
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


def ring_comparison(per_ring, x, i, sx) -> List[Dict[str, Any]]:
    """The phase's fraction as its main, a medium and its faintest significant ring
    each give it, the other phases held at their whole-pattern amounts. Agreement
    means the fraction does not depend on which ring is used; a main ring reading
    low against faint ones suggests extinction or texture, a faint ring reading
    high an overlap or a wrong structure. The I-vs-azimuth of the same rings shows
    which."""
    sig = sorted([p for p in per_ring if p["significance"] >= 3 and p["R"] > 0],
                 key=lambda p: -p["power"])
    if not sig:
        return []
    picks = [("main", sig[0])]
    if len(sig) >= 3:
        picks.append(("medium", sig[len(sig) // 2]))
    if len(sig) >= 2:
        picks.append(("faint", sig[-1]))
    rest = float(np.sum(x)) - float(x[i])
    out = []
    for role, p in picks:
        kv, ks = p["k_v"], p["k_v_sigma"]
        f = kv / (kv + rest) if kv + rest > 0 else None
        fs = (ks * rest / (kv + rest) ** 2) if f is not None else None
        out.append({"role": role, "ring": p["label"], "two_theta_deg": round(p["two_theta_deg"], 3),
                    "significance": round(p["significance"], 1),
                    "fraction_from_this_ring": f, "fraction_sigma": fs,
                    "texture_index": p.get("texture_index"), "texture_class": p.get("texture_class"),
                    "_ring": p.get("_ring")})
    return out


NEAR_DEG = 0.3          # rings within this 2theta of each other form one neighbourhood
MAX_CLUSTER_PANELS = 9


def ring_clusters(rings: Sequence[Dict[str, Any]], near_deg: float = NEAR_DEG) -> List[Dict[str, Any]]:
    """Neighbourhoods of nearby rings (J. Almer): in each, the strongest ring is
    picked for its I(eta) plot and texture index I2/I1; the others are given as
    numbers. Only rings above 3 sigma count."""
    sig = sorted([m for m in rings if m.get("power") is not None and m.get("sigma")
                  and m["power"] > 3 * m["sigma"]], key=lambda m: m["two_theta_deg"])
    groups: List[List[Dict[str, Any]]] = []
    for m in sig:
        if groups and m["two_theta_deg"] - groups[-1][-1]["two_theta_deg"] <= near_deg:
            groups[-1].append(m)
        else:
            groups.append([m])
    out = []
    for g in groups:
        pick = max(g, key=lambda m: m["power"])

        def num(m):
            t = m.get("texture") or {}
            return {"ring": _ring_label(m), "two_theta_deg": round(m["two_theta_deg"], 3),
                    "intensity": m["power"], "relative_to_strongest": m["power"] / pick["power"],
                    "significance": round(m["power"] / m["sigma"], 1),
                    "phase_shares": {k: (round(v, 3) if v is not None else None)
                                     for k, v in (m.get("contributions") or {}).items()},
                    "texture_index": t.get("texture_index"),
                    "texture_class": t.get("texture_class")}
        out.append({"strongest": num(pick), "others": [num(m) for m in g if m is not pick],
                    "_pick": pick})
    return sorted(out, key=lambda c: -c["strongest"]["intensity"])


def write_ring_clusters(res: Dict[str, Any], fdir: str, title: str = "") -> Dict[str, Any]:
    """Figure: one panel per neighbourhood (strongest first), the strongest ring's
    I vs azimuth in 1 degree bins with I1 (min) and I2 (max) of the smoothed curve
    marked and TI = I2/I1, the neighbours listed underneath with their numbers.
    CSV of every ring in every neighbourhood."""
    import csv
    import os
    cl = res.get("ring_clusters") or []
    if not cl:
        return {}
    os.makedirs(fdir, exist_ok=True)
    csv_path = os.path.join(fdir, "ring_clusters.csv")
    with open(csv_path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["cluster", "role", "ring", "two_theta_deg", "intensity", "relative_to_strongest",
                    "significance", "texture_index", "texture_class", "phase_shares"])
        for k, c in enumerate(cl, 1):
            for role, q in [("strongest", c["strongest"])] + [("nearby", o) for o in c["others"]]:
                w.writerow([k, role, q["ring"], q["two_theta_deg"], q["intensity"],
                            round(q["relative_to_strongest"], 4), q["significance"],
                            q["texture_index"], q["texture_class"],
                            "; ".join(f"{a} {b}" for a, b in q["phase_shares"].items())])
    out = {"csv": csv_path}
    try:
        import logging
        logging.getLogger("fontTools").setLevel(logging.WARNING)
        import matplotlib
        matplotlib.use("Agg")
        matplotlib.rcParams["svg.fonttype"] = "none"
        matplotlib.rcParams["pdf.fonttype"] = 42
        import matplotlib.pyplot as plt
        show = [c for c in cl if ((c.get("_pick") or {}).get("texture") or {}).get("profile")]
        show = show[:MAX_CLUSTER_PANELS]
        if not show:
            return out
        ncol = 3
        nrow = -(-len(show) // ncol)
        fig, axes = plt.subplots(nrow, ncol, figsize=(12.0, 3.4 * nrow), squeeze=False)
        centres = np.array([-180.0 + (k + 0.5) * 360.0 / TEX_BINS for k in range(TEX_BINS)])
        for ax in axes.flat[len(show):]:
            ax.axis("off")
        for ax, c in zip(axes.flat, show):
            t = c["_pick"]["texture"]
            y = np.array([np.nan if v is None else v for v in t["profile"]]) * t.get("mean_bin_power", 1.0)
            sm = np.array(t["smooth_profile"]) * t.get("mean_bin_power", 1.0)
            ax.plot(centres, y, lw=0.5, color="0.45")
            ax.plot(centres, sm, lw=1.2, color="#c0392b")
            i2, i1 = int(np.argmax(sm)), int(np.argmin(sm))
            ax.axhline(sm[i2], color="#c0392b", lw=0.6, ls="--")
            ax.axhline(sm[i1], color="#2f6f8f", lw=0.6, ls="--")
            ax.annotate(f"I2 {sm[i2]:.3g}", (centres[i2], sm[i2]), fontsize=7, color="#c0392b",
                        xytext=(3, 3), textcoords="offset points")
            ax.annotate(f"I1 {sm[i1]:.3g}", (centres[i1], sm[i1]), fontsize=7, color="#2f6f8f",
                        xytext=(3, -9), textcoords="offset points")
            wd = t.get("window") or {}
            if wd.get("fwhm_px"):
                ax.text(0.99, 0.97, f"window r {wd['centre_px']:.1f} ± {wd['half_width_px']:.1f} px "
                        "(2×FWHM)", transform=ax.transAxes, ha="right", va="top", fontsize=6, color="0.35")
            ti = c["strongest"]["texture_index"]
            ax.set_title(f"{c['strongest']['ring']}\nTI = I2/I1 = {'—' if ti is None else f'{ti:.2f}'}"
                         f" · {c['strongest']['texture_class']}", fontsize=7.5, loc="left")
            ax.set_xlim(-180, 180)
            ax.set_xticks(range(-180, 181, 90))
            ax.set_xlabel("azimuth η (deg)", fontsize=7.5)
            ax.set_ylabel("integrated intensity per 1° bin", fontsize=7.5)
            ax.tick_params(labelsize=7)
            if c["others"]:
                lines = [f"{o['ring']}: {100 * o['relative_to_strongest']:.1f}% of strongest, "
                         f"TI {'—' if o['texture_index'] is None else f'{o['texture_index']:.2f}'}"
                         for o in c["others"][:4]]
                if len(c["others"]) > 4:
                    lines.append(f"+{len(c['others']) - 4} more (see CSV)")
                ax.text(0.0, -0.32, "nearby: " + "\n".join(lines), transform=ax.transAxes,
                        fontsize=6.5, va="top", color="0.25")
        if title:
            fig.suptitle(title, fontsize=9, x=0.01, ha="left")
        fig.tight_layout(h_pad=3.5)
        base = os.path.join(fdir, "ring_clusters")
        for ext, kw in (("pdf", {}), ("png", {"dpi": 300}), ("svg", {"format": "svg"})):
            fig.savefig(f"{base}.{ext}", bbox_inches="tight", **kw)
        plt.close(fig)
        out.update(figure_png=base + ".png", figure_pdf=base + ".pdf", figure_svg=base + ".svg")
    except Exception as exc:
        out["figure_error"] = f"{type(exc).__name__}: {exc}"
    return out


TEXTURE_PEAK_MAX = 40     # strongest measured peaks examined for texture
TEXTURE_PEAK_Z = 5.0      # peak height over its bin noise to count
PEAK_ASSIGN_SCAN = 0.012  # per-phase lattice offset scanned when assigning peaks


def texture_peaks(img, R, eta, valid, peaks, rings, sigma_px, tth) -> List[Dict[str, Any]]:
    """J. Almer's texture procedure, from MEASURED peaks (independent of the
    fraction fit): every peak of the full-360 pattern above TEXTURE_PEAK_Z is
    re-centred and its FWHM measured; it is assigned to each phase with a predicted
    ring within its width (none: unidentified; several: shared); then intensity is
    integrated over peak +/- FWHM in 1-degree azimuthal bins (ring_texture)."""
    pk = sorted([p for p in peaks if p.get("height", 0) > 0], key=lambda p: -p["height"])[:TEXTURE_PEAK_MAX]
    found = []
    for p in pk:
        w = peak_window(img, R, valid, p["r_px"] + 0.5, max(3.0, p["fwhm_px"]))
        if not w["measured"]:
            continue
        found.append((p, w))
    # Each phase's own lattice offset against the measured peaks (M23C6 in steel
    # sits ~0.3% off its CIF, more than a peak width at these radii): scan a
    # factor on its predicted radii, score = sum over its rings of R_hkl times the
    # Gaussian closeness to the nearest measured peak; then assign tightly.
    cen = np.array([w["centre_px"] for _, w in found]) if found else np.zeros(0)
    fw = np.array([w["fwhm_px"] for _, w in found]) if found else np.zeros(0)
    by_ph: Dict[str, List[Dict[str, Any]]] = {}
    for rg in rings:
        by_ph.setdefault(rg["phase"], []).append(rg)
    factor: Dict[str, float] = {}
    for n, rs in by_ph.items():
        if not len(cen):
            factor[n] = 1.0
            continue
        rr_ = np.array([rg["r_px"] for rg in rs])
        ww = np.array([rg["R"] for rg in rs])
        ww = ww / ww.max()
        best_f, best_sc = 1.0, -1.0
        for f_ in np.arange(1 - PEAK_ASSIGN_SCAN, 1 + PEAK_ASSIGN_SCAN + 1e-9, 1e-4):
            d = np.abs((rr_ * f_)[:, None] - cen[None, :]) / (0.35 * fw[None, :])
            sc = float(np.sum(ww * np.exp(-0.5 * d.min(axis=1) ** 2)))
            if sc > best_sc + 1e-9 or (abs(sc - best_sc) <= 1e-9 and abs(f_ - 1) < abs(best_f - 1)):
                best_f, best_sc = float(f_), sc
        factor[n] = best_f
    out = []
    for p, w in found:
        c, f = w["centre_px"], w["fwhm_px"]
        tol = max(0.75, 0.4 * f)
        best: Dict[str, Dict[str, Any]] = {}
        for rg in rings:
            d = abs(rg["r_px"] * factor[rg["phase"]] - c)
            if d <= tol and (rg["phase"] not in best
                             or d < abs(best[rg["phase"]]["r_px"] * factor[rg["phase"]] - c)):
                best[rg["phase"]] = rg
        others = [(w2["centre_px"], 1.5 * w2["fwhm_px"]) for p2, w2 in found if w2 is not w]
        t = ring_texture(img, R, eta, valid, c, f, exclude=others, pixel_sigma=sigma_px)
        out.append({"two_theta_deg": round(tth(c), 4), "centre_px": c, "fwhm_px": f,
                    "height": p["height"],
                    "assigned": [{"phase": n, "hkl": "".join(str(i) for i in rg["hkl"]),
                                  "predicted_two_theta_deg": round(rg["two_theta_deg"], 4),
                                  "lattice_offset_percent": round(100 * (1 / factor[n] - 1), 2),
                                  "offset_px": round(c - rg["r_px"] * factor[n], 2)} for n, rg in best.items()],
                    "texture": t})
    return out


TEXTURE_SELECTED_HALF_WIDTH_DEG = 0.05


def parse_two_theta_list(spec) -> List[float]:
    """'5.71, 8.08 9.90' or a list -> [5.71, 8.08, 9.9]."""
    if spec is None or spec == "":
        return []
    if isinstance(spec, (int, float)):
        return [float(spec)]
    if isinstance(spec, str):
        import re as _re
        return [float(x) for x in _re.split(r"[,;\s]+", spec.strip()) if x]
    return [float(x) for x in spec]


def texture_at_two_theta(img, R, eta, valid, two_theta_deg, *, lsd_um: float, px_um: float,
                         half_width_deg: float = TEXTURE_SELECTED_HALF_WIDTH_DEG,
                         res: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """I vs azimuth in a band the user picks: chosen 2theta +/- half_width_deg, NOT
    re-centred on a peak, so every peak inside the band (nearby rings, spots a little
    off the ring) is counted. Integrated intensity per 1-degree bin, background from
    just outside the band (measured peaks there are left out of it); I1/I2/TI as for
    texture_rings. Rows have the texture_rings shape so the same figure/CSV is used;
    'nearby' lists the measured peaks inside the band."""
    sigma_px = PC.pixel_noise(img, valid)

    def r_of(t):
        return lsd_um * math.tan(math.radians(t)) / px_um

    def tth(r):
        return math.degrees(math.atan(r * px_um / lsd_um))

    peaks = (res or {}).get("texture_peaks") or []
    rows = []
    for t0 in parse_two_theta_list(two_theta_deg):
        lo, hi = t0 - half_width_deg, t0 + half_width_deg
        r0 = 0.5 * (r_of(lo) + r_of(hi))
        hw = 0.5 * (r_of(hi) - r_of(lo))
        inside = [q for q in peaks if lo <= q["two_theta_deg"] <= hi]
        outside = [(q["centre_px"], 1.5 * q["fwhm_px"]) for q in peaks if q not in inside]
        t = ring_texture(img, R, eta, valid, r0, hw, exclude=outside, pixel_sigma=sigma_px,
                         recentre=False)
        top = max([q["height"] for q in inside] or [1.0])

        def name(q):
            a = q.get("assigned") or []
            return "/".join(f"{x['phase']} {x['hkl']}" for x in a) or "unidentified"
        near = [{"ring": f"{name(q)} ({q['two_theta_deg']:.3f}°)",
                 "percent_of_this_ring": round(100 * q["height"] / top, 1)}
                for q in sorted(inside, key=lambda q: -q["height"])]
        main = max(inside, key=lambda q: q["height"]) if inside else None
        phase = ((main.get("assigned") or [{}])[0].get("phase") if main else None) or "chosen 2θ"
        label = f"2θ {t0:.3f}° ± {half_width_deg:.3f}°"
        if "I1_integrated" not in t:
            rows.append({"phase": phase, "hkl": "", "ring": label, "title": label,
                         "two_theta_deg": t0, "window": t.get("window"), "nearby": near,
                         "unmeasurable": t.get("reason") or t.get("texture_class")})
            continue
        rows.append({"phase": phase, "hkl": "", "ring": label,
                     "title": label + (f"  (peaks inside: {name(main)}"
                                       + (f" +{len(inside) - 1}" if len(inside) > 1 else "") + ")"
                                       if main else "  (no measured peak inside)"),
                     "two_theta_deg": t0, "peak_height": main["height"] if main else None,
                     "relative_height": 1.0, "window": t.get("window"),
                     "window_two_theta_deg": [round(lo, 4), round(hi, 4)],
                     "I1": t["I1_integrated"], "I2": t["I2_integrated"],
                     "I1_eta_deg": t.get("I1_eta_deg"), "I2_eta_deg": t.get("I2_eta_deg"),
                     "I1_1deg": t.get("I1_1deg"), "I2_1deg": t.get("I2_1deg"),
                     "I1_1deg_eta_deg": t.get("I1_1deg_eta_deg"),
                     "I2_1deg_eta_deg": t.get("I2_1deg_eta_deg"),
                     "texture_index": t.get("texture_index"),
                     "texture_index_lower_limit": t.get("texture_index_lower_limit"),
                     "lattice_offset_percent": None, "texture_class": t.get("texture_class"),
                     "nearby": near, "_m": {"texture": t}})
    return rows


TEXTURE_RINGS_PER_PHASE = 3
OWN_RING_SHARE = 0.8      # a ring is a phase's own when the fit gives it this share


def texture_rings(res: Dict[str, Any], per_phase: int = TEXTURE_RINGS_PER_PHASE) -> List[Dict[str, Any]]:
    """For each phase, its strongest measured peaks that no other phase claims
    (from texture_peaks), with I1, I2, TI, the window and the nearby peaks
    (within NEAR_DEG 2theta) as numbers. Unidentified strong peaks come last
    under phase '?'."""
    tp = [q for q in res.get("texture_peaks") or []
          if (q.get("texture") or {}).get("texture_index") or (q.get("texture") or {}).get("texture_index_lower_limit")]
    order = {n: i for i, n in enumerate(res.get("phase_ids") or [])}
    names = sorted({a["phase"] for q in tp for a in q["assigned"]}, key=lambda n: (order.get(n, 99), n))
    top_h = max([q["height"] for q in tp] or [1.0])

    def row(q, phase, hkl):
        t = q["texture"]
        near = [{"ring": (" + ".join(f"{a['phase']} {a['hkl']}" for a in o["assigned"]) or "unidentified")
                 + f" ({o['two_theta_deg']:.2f}°)", "two_theta_deg": o["two_theta_deg"],
                 "percent_of_this_ring": round(100 * o["height"] / q["height"], 1),
                 "texture_index": (o.get("texture") or {}).get("texture_index")}
                for o in res.get("texture_peaks") or [] if o is not q
                and abs(o["two_theta_deg"] - q["two_theta_deg"]) <= NEAR_DEG]
        return {"phase": phase, "hkl": hkl, "ring": f"{phase} {hkl} ({q['two_theta_deg']:.2f}°)",
                "two_theta_deg": q["two_theta_deg"], "peak_height": q["height"],
                "relative_height": q["height"] / top_h, "window": t.get("window"),
                "I1": t["I1_integrated"], "I2": t["I2_integrated"], "I1_eta_deg": t.get("I1_eta_deg"),
                "I2_eta_deg": t.get("I2_eta_deg"), "texture_index": t.get("texture_index"),
                "I1_1deg": t.get("I1_1deg"), "I2_1deg": t.get("I2_1deg"),
                "I1_1deg_eta_deg": t.get("I1_1deg_eta_deg"), "I2_1deg_eta_deg": t.get("I2_1deg_eta_deg"),
                "texture_index_lower_limit": t.get("texture_index_lower_limit"),
                "lattice_offset_percent": next((a.get("lattice_offset_percent") for a in q["assigned"]
                                                if a["phase"] == phase), None),
                "texture_class": t.get("texture_class"), "nearby": near, "_m": {"texture": t}}
    out = []
    for n in names:
        mine = [q for q in tp if len(q["assigned"]) == 1 and q["assigned"][0]["phase"] == n]
        mine.sort(key=lambda q: -q["height"])
        out += [row(q, n, q["assigned"][0]["hkl"]) for q in mine[:per_phase]]
    unk = sorted([q for q in tp if not q["assigned"]], key=lambda q: -q["height"])
    out += [row(q, "?", "unidentified") for q in unk[:per_phase]]
    return out


def write_texture_figure(res: Dict[str, Any], fdir: str, title: str = "",
                         rows: Optional[List[Dict[str, Any]]] = None,
                         stem: str = "texture_rings") -> Dict[str, Any]:
    """Texture per phase, the way it is measured: the full-360 pattern with each
    ring's integration window shaded (measured peak +/- FWHM), then one row per
    phase with I vs azimuth of its own rings -- integrated intensity in 1-degree
    bins (grey), the 10-degree running average (black), I1 = its minimum and
    I2 = its maximum (marked), TI = I2/I1. CSV of the numbers."""
    import csv
    import os
    selected = rows is not None
    skipped = [q for q in (rows or []) if "I1" not in q]
    rows = [q for q in rows if "I1" in q] if selected else texture_rings(res)
    if not rows:
        return {"skipped": skipped} if skipped else {}
    os.makedirs(fdir, exist_ok=True)
    csv_path = os.path.join(fdir, f"{stem}.csv")
    with open(csv_path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["phase", "ring", "two_theta_deg", "window_centre_px", "window_half_width_px",
                    "I1", "I1_eta_deg", "I2", "I2_eta_deg", "TI_I2_over_I1", "TI_lower_limit",
                    "texture_class", "peak_height_vs_strongest", "lattice_offset_percent", "nearby",
                    "I1_1deg_bin", "I1_1deg_eta_deg", "I2_1deg_bin", "I2_1deg_eta_deg",
                    "TI_1deg_bins"])
        for q in rows:
            wd = q["window"] or {}
            w.writerow([q["phase"], q["ring"], q["two_theta_deg"], wd.get("centre_px"),
                        wd.get("half_width_px"), round(q["I1"], 1), q["I1_eta_deg"], round(q["I2"], 1),
                        q["I2_eta_deg"], None if q["texture_index"] is None else round(q["texture_index"], 3),
                        None if q["texture_index_lower_limit"] is None else round(q["texture_index_lower_limit"], 2),
                        q["texture_class"], round(q["relative_height"], 5), q["lattice_offset_percent"],
                        "; ".join(f"{o['ring']} {o['percent_of_this_ring']}%" for o in q["nearby"]),
                        None if q.get("I1_1deg") is None else round(q["I1_1deg"], 1), q.get("I1_1deg_eta_deg"),
                        None if q.get("I2_1deg") is None else round(q["I2_1deg"], 1), q.get("I2_1deg_eta_deg"),
                        (round(q["I2_1deg"] / q["I1_1deg"], 3)
                         if q.get("I1_1deg") and q["I1_1deg"] > 0 else None)])
    # The integrated intensity in every 1-degree bin, one column per peak.
    prof_path = os.path.join(fdir, "texture_1deg_bins.csv" if stem == "texture_rings"
                             else f"{stem}_1deg_bins.csv")
    cols = []
    for q in rows:
        t = (q.get("_m") or {}).get("texture") or {}
        mb = t.get("mean_bin_power")
        if t.get("profile") and mb:
            cols.append((q["ring"], [None if v is None else v * mb for v in t["profile"]]))
    if cols:
        n = len(cols[0][1])
        with open(prof_path, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["eta_deg_bin_centre"] + [c[0] for c in cols])
            for i in range(n):
                w.writerow([round(-180.0 + (i + 0.5) * 360.0 / n, 1)] +
                           [None if c[1][i] is None else round(c[1][i], 1) for c in cols])
    out = {"csv": csv_path}
    if cols:
        out["bins_csv"] = prof_path
    try:
        import logging
        logging.getLogger("fontTools").setLevel(logging.WARNING)
        import matplotlib
        matplotlib.use("Agg")
        matplotlib.rcParams["svg.fonttype"] = "none"
        matplotlib.rcParams["pdf.fonttype"] = 42
        import matplotlib.pyplot as plt
        phases = list(dict.fromkeys(q["phase"] for q in rows))
        colors = dict(zip(phases, plt.rcParams["axes.prop_cycle"].by_key()["color"]))
        colors["?"] = "0.45"
        ncol = max(sum(1 for q in rows if q["phase"] == n) for n in phases)
        ncol = max(ncol, 2)
        fig = plt.figure(figsize=(4.4 * ncol, 3.0 + 3.0 * len(phases)))
        gs = fig.add_gridspec(2 + len(phases), ncol, height_ratios=[1.2, 0.12] + [1.0] * len(phases),
                              hspace=0.8, wspace=0.3)
        axt = fig.add_subplot(gs[1, :])
        axt.axis("off")
        axt.text(0.0, 0.5, f"2. At each peak: intensity integrated over the window, in 1° azimuthal bins"
                 + ("; I1 / I2 = their min / max (no smoothing); " if TI_AVERAGE_DEG <= 1 else
                    f"(grey); black = {TI_AVERAGE_DEG:g}° running average; I1 / I2 = its min / max; ") + 
                 "TI = I2/I1 (1 = random powder).", fontsize=8.5, va="center")
        ax0 = fig.add_subplot(gs[0, :])
        pr = res.get("_profile")
        if pr is not None:
            t2 = np.asarray(pr["tth_deg"]); y2 = np.asarray(pr["y"], dtype=float)
            ax0.plot(t2, y2, color="0.2", lw=0.6)
            rpx = np.asarray(pr["r_px"])
            for k, q in enumerate(sorted(rows, key=lambda q: q["two_theta_deg"])):
                wd = q["window"] or {}
                if wd.get("centre_px") is None:
                    continue
                lo = np.interp(wd["centre_px"] - wd["half_width_px"], rpx, t2)
                hi = np.interp(wd["centre_px"] + wd["half_width_px"], rpx, t2)
                ax0.axvspan(lo, hi, color=colors[q["phase"]], alpha=0.45, lw=0)
                ax0.text((lo + hi) / 2, 1.02 + 0.09 * (k % 3), f"{q['phase']} {q['hkl'] if q['phase'] != '?' else ''}",
                         transform=ax0.get_xaxis_transform(), fontsize=6, ha="center", va="bottom",
                         color=colors[q["phase"]])
            ax0.set_yscale("symlog", linthresh=max(float(np.nanpercentile(np.abs(y2), 90)), 1.0))
            ax0.set_xlabel("2θ (deg)", fontsize=8)
            ax0.set_ylabel("full 360° intensity\n(background removed)", fontsize=7.5)
            ax0.tick_params(labelsize=7)
        ax0.set_title("1. Full 360° pattern: shaded = integration window " +
                      ("(chosen 2θ ± chosen half-width; every peak inside is counted)" if selected
                       else "(peak ± FWHM)"), loc="left", fontsize=8.5, pad=34)
        centres = np.array([-180.0 + (k + 0.5) * 360.0 / TEX_BINS for k in range(TEX_BINS)])
        for r_i, n in enumerate(phases):
            mine = [q for q in rows if q["phase"] == n]
            for c_i in range(ncol):
                ax = fig.add_subplot(gs[2 + r_i, c_i])
                if c_i >= len(mine):
                    ax.axis("off")
                    continue
                q = mine[c_i]
                t = q["_m"]["texture"]
                mb = t["mean_bin_power"]
                y = np.array([np.nan if v is None else v for v in t["profile"]]) * mb
                run = np.array(t["running_profile"]) * mb
                scale = 10 ** int(np.floor(np.log10(max(np.nanmax(np.abs(y)), 1e-30))))
                if TI_AVERAGE_DEG <= 1:
                    ax.plot(centres, y / scale, lw=0.8, color="black", label="1° bins")
                else:
                    ax.plot(centres, y / scale, lw=0.5, color="0.6", label="1° bins")
                    ax.plot(centres, run / scale, lw=1.3, color="black",
                            label=f"{TI_AVERAGE_DEG:g}° average")
                ax.axhline(q["I2"] / scale, color="#b03a2e", lw=0.8, ls="--")
                ax.axhline(q["I1"] / scale, color="#2e6fa0", lw=0.8, ls="--")
                ax.text(181, q["I2"] / scale, " I2", color="#b03a2e", fontsize=7, va="center")
                ax.text(181, q["I1"] / scale, " I1", color="#2e6fa0", fontsize=7, va="center")
                ax.set_xlim(-180, 180)
                lo_, hi_ = ax.get_ylim()
                ax.set_ylim(lo_, hi_ + 0.22 * (hi_ - lo_))     # room for the label above I2
                ax.set_xticks(range(-180, 181, 90))
                ax.tick_params(labelsize=7)
                ax.set_xlabel("azimuth η (deg)", fontsize=7.5)
                ax.set_ylabel(f"integrated I per 1°  (×10^{int(np.log10(scale))})", fontsize=7)
                ax.set_title(((q["title"] + "\n") if q.get("title") else
                              f"{'unidentified peak' if n == '?' else n + ' ' + q['hkl']}  (2θ {q['two_theta_deg']:.2f}°)\n")
                             + (f"TI = I2/I1 = {q['texture_index']:.2f}" if q["texture_index"] is not None
                              else f"I1 at noise level: TI > {q['texture_index_lower_limit']:.1f}"),
                             loc="left", fontsize=8,
                             color=colors[n])
                if q["nearby"]:
                    ax.text(0.01, 0.97, ("inside: " if selected else "nearby: ") + "; ".join(
                        f"{o['ring'].split(' (')[0]} {o['percent_of_this_ring']:.0f}%"
                        for o in q["nearby"][:3]), transform=ax.transAxes, fontsize=6, va="top",
                        color="0.3")
                if r_i == 0 and c_i == 0:
                    ax.legend(fontsize=6, frameon=False, loc="upper right")
        if title:
            fig.suptitle(title, fontsize=9, x=0.01, ha="left", y=1.01)
        base = os.path.join(fdir, stem)
        for ext, kw in (("pdf", {}), ("png", {"dpi": 300}), ("svg", {"format": "svg"})):
            fig.savefig(f"{base}.{ext}", bbox_inches="tight", **kw)
        plt.close(fig)
        out.update(figure_png=base + ".png", figure_pdf=base + ".pdf", figure_svg=base + ".svg")
    except Exception as exc:
        import traceback as _tb
        out["figure_traceback"] = _tb.format_exc()[-1200:]
        out["figure_error"] = f"{type(exc).__name__}: {exc}"
    out["rings"] = [{k: v for k, v in q.items() if k != "_m"} for q in rows]
    if skipped:
        out["skipped"] = skipped
    return out


def write_ring_comparison(res: Dict[str, Any], fdir: str, title: str = "") -> Dict[str, Any]:
    """Figure: one row per detected phase, its main / medium / faint ring across,
    each panel the ring's I vs azimuth titled with the fraction that ring gives.
    PDF, PNG, SVG, and the numbers as ring_comparison.csv."""
    import csv
    import os
    rows = [(p, c) for p in res.get("phases", []) if p.get("detected")
            for c in p.get("ring_comparison") or []]
    if not rows:
        return {}
    os.makedirs(fdir, exist_ok=True)
    csv_path = os.path.join(fdir, "ring_comparison.csv")
    with open(csv_path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["phase", "role", "ring", "two_theta_deg", "significance",
                    "fraction_from_this_ring", "fraction_sigma", "whole_pattern_fraction",
                    "texture_index", "texture_class"])
        for p, c in rows:
            w.writerow([p["name"], c["role"], c["ring"], c["two_theta_deg"], c["significance"],
                        c["fraction_from_this_ring"], c["fraction_sigma"], p.get("volume_fraction"),
                        c["texture_index"], c["texture_class"]])
    out = {"csv": csv_path}
    try:
        import logging
        logging.getLogger("fontTools").setLevel(logging.WARNING)
        import matplotlib
        matplotlib.use("Agg")
        matplotlib.rcParams["svg.fonttype"] = "none"
        matplotlib.rcParams["pdf.fonttype"] = 42
        import matplotlib.pyplot as plt
        phases = [p for p in res.get("phases", []) if p.get("detected") and p.get("ring_comparison")]
        phases = sorted(phases, key=lambda p: p.get("phase_id") or 99)[:5]
        roles = ["main", "medium", "faint"]
        fig, axes = plt.subplots(len(phases), 3, figsize=(11.0, 2.4 * len(phases) + 0.6),
                                 sharex=True, squeeze=False)
        centres = [-180.0 + (k + 0.5) * 360.0 / TEX_BINS for k in range(TEX_BINS)]
        for r, p in enumerate(phases):
            byrole = {c["role"]: c for c in p["ring_comparison"]}
            for col, role in enumerate(roles):
                ax = axes[r, col]
                c = byrole.get(role)
                t = ((c or {}).get("_ring") or {}).get("texture") or {}
                if not c or not t.get("profile"):
                    ax.text(0.5, 0.5, "no such ring" if not c else "azimuth not measurable",
                            ha="center", va="center", transform=ax.transAxes, fontsize=8, color="0.4")
                    ax.set_yticks([])
                else:
                    y = [float("nan") if v is None else v for v in t["profile"]]
                    ax.plot(centres, y, lw=0.8, color="0.2")
                    ax.plot(centres, t["smooth_profile"], lw=1.0, color="#c0392b")
                    ax.axhline(1.0, color="0.6", lw=0.5)
                    f, fs = c["fraction_from_this_ring"], c["fraction_sigma"]
                    ftxt = "—" if f is None else f"{100 * f:.2f} ± {100 * (fs or 0):.2f}%"
                    ti = c.get("texture_index")
                    ax.set_title(f"{role}: {c['ring']}\nfrom this ring {ftxt} · "
                                 f"tex. index {'—' if ti is None else f'{ti:.2f}'}", fontsize=7.5, loc="left")
                if col == 0:
                    wp = p.get("volume_fraction")
                    ax.set_ylabel(f"{p['name']} (ID {p.get('phase_id')})\nwhole pattern "
                                  f"{'—' if wp is None else f'{100 * wp:.2f}%'}\nI / ring mean", fontsize=8)
        for ax in axes[-1]:
            ax.set_xlabel("azimuth η (deg)")
            ax.set_xlim(-180, 180)
            ax.set_xticks(range(-180, 181, 90))
        if title:
            fig.suptitle(title, fontsize=9, x=0.01, ha="left")
        fig.tight_layout()
        base = os.path.join(fdir, "ring_comparison")
        for ext, kw in (("pdf", {}), ("png", {"dpi": 300}), ("svg", {"format": "svg"})):
            fig.savefig(f"{base}.{ext}", bbox_inches="tight", **kw)
        plt.close(fig)
        out.update(figure_png=base + ".png", figure_pdf=base + ".pdf", figure_svg=base + ".svg")
    except Exception as exc:
        out["figure_error"] = f"{type(exc).__name__}: {exc}"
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
        owner = {id(m): (m["phases"][0] if len(m["phases"]) == 1 else m.get("dominant_phase"))
                 for m in rings}
        phases = [p["name"] for p in res.get("phases", [])
                  if any(owner[id(m)] == p["name"] for m in rings)]
        shared = [m for m in rings if owner[id(m)] is None]
        panels = phases + (["mixed rings (no phase holds 80%)"] if shared else [])
        if not panels:
            return out
        fig, axes = plt.subplots(len(panels), 1, figsize=(7.5, 2.6 * len(panels) + 0.5),
                                 sharex=True, squeeze=False)
        for ax, name in zip(axes[:, 0], panels):
            sel = shared if name.startswith("mixed") else [m for m in rings if owner[id(m)] == name]
            sel = sorted(sel, key=lambda x: -x["power"])[:4]          # the strongest rings
            for m in sorted(sel, key=lambda x: x["two_theta_deg"]):
                t = m["texture"]
                y = [float("nan") if v is None else v for v in t["profile"]]
                line, = ax.plot(centres, y, lw=0.9, label=f"{_ring_label(m)}\n  {t['texture_class']}")
                ax.plot(centres, t["smooth_profile"], lw=0.6, ls="--", color=line.get_color())
            ax.axhline(1.0, color="0.6", lw=0.5)
            ax.set_ylabel("I / ring mean")
            ax.set_title(name, loc="left", fontsize=9)
            ax.legend(fontsize=7, frameon=False, loc="upper left", bbox_to_anchor=(1.01, 1.0),
                      borderaxespad=0)
        axes[-1, 0].set_xlabel("azimuth η (deg)")
        axes[-1, 0].set_xlim(-180, 180)
        axes[-1, 0].set_xticks(range(-180, 181, 45))
        if title:
            fig.suptitle(title, fontsize=9)
        base = os.path.join(fdir, "azimuthal_profiles")
        fig.savefig(base + ".pdf", bbox_inches="tight")
        fig.savefig(base + ".png", dpi=300, bbox_inches="tight")
        fig.savefig(base + ".svg", format="svg", bbox_inches="tight")
        plt.close(fig)
        out.update(figure_png=base + ".png", figure_pdf=base + ".pdf", figure_svg=base + ".svg")
    except Exception as exc:
        out["figure_error"] = f"{type(exc).__name__}: {exc}"
    return out


def _texture_index(rings) -> Optional[float]:
    """J. Almer's texture index for a phase: I2/I1 (max/min of the integrated
    intensity in 1-degree bins, see TI_AVERAGE_DEG) on its strongest
    measurable ring (1 = random powder)."""
    best = None
    for m in rings:
        t = m.get("texture") or {}
        if t.get("texture_index") and (best is None or m["power"] > best["power"]):
            best = m
    return float(best["texture"]["texture_index"]) if best else None


def write_fit_outputs(res: Dict[str, Any], fdir: str, title: str = "") -> Dict[str, Any]:
    """The whole-pattern fit as data (radial_fit.csv) and as a figure: measured
    full-ring profile (background removed) against the model, each phase's part in
    its own colour, plus a zoom that shows the minor phases. PDF, PNG and SVG."""
    import csv
    import os
    pr = res.get("_profile")
    if not pr:
        return {}
    os.makedirs(fdir, exist_ok=True)
    names = pr["names"]
    comp = np.asarray(pr["components"])
    model = comp.sum(axis=1)
    csv_path = os.path.join(fdir, "radial_fit.csv")
    with open(csv_path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["r_px", "two_theta_deg", "measured_minus_background", "model_total", "fitted_bin"]
                   + [f"model_{n}" for n in names])
        for i in range(len(pr["r_px"])):
            w.writerow([round(float(pr["r_px"][i]), 3), round(float(pr["tth_deg"][i]), 5),
                        float(pr["y"][i]) if np.isfinite(pr["y"][i]) else "", float(model[i]),
                        int(bool(pr["fitted"][i]))] + [float(c) for c in comp[i]])
    out = {"csv": csv_path}
    try:
        import logging
        logging.getLogger("fontTools").setLevel(logging.WARNING)
        import matplotlib
        matplotlib.use("Agg")
        matplotlib.rcParams["svg.fonttype"] = "none"
        matplotlib.rcParams["pdf.fonttype"] = 42
        import matplotlib.pyplot as plt
        t = np.asarray(pr["tth_deg"])
        y = np.asarray(pr["y"], dtype=float)
        ids = {p["name"]: p.get("phase_id") for p in res.get("phases", [])}
        shown = [i for i, n in enumerate(names) if np.any(comp[:, i] > 0)]
        fig, (a1, a2) = plt.subplots(2, 1, figsize=(9.0, 6.4), sharex=True,
                                     gridspec_kw={"height_ratios": [1.3, 1.0]})
        colors = plt.rcParams["axes.prop_cycle"].by_key()["color"]
        for ax, zoom in ((a1, False), (a2, True)):
            ax.plot(t, y, color="0.15", lw=0.6, label="measured (background removed)")
            ax.plot(t, model, color="#c0392b", lw=0.7, alpha=0.8, label="model, all phases")
            for k, i in enumerate(shown):
                ax.fill_between(t, 0, comp[:, i], color=colors[k % len(colors)], alpha=0.35,
                                lw=0, label=f"{names[i]} (phase {ids.get(names[i])})")
            if zoom:
                minor = sorted(comp[:, i].max() for i in shown)
                top = minor[-2] if len(minor) >= 2 else 0.03 * float(np.nanmax(np.abs(model)) or 1.0)
                ax.set_ylim(-0.3 * top, 3.0 * top if top > 0 else 1.0)
                ax.set_title("zoom on the minor phases", loc="left", fontsize=8.5)
            ax.set_ylabel("intensity (counts/px)")
        for k, i in enumerate(shown):
            for tt in pr["ring_tth"].get(names[i], []):
                a2.axvline(tt, ymin=0, ymax=0.06, color=colors[k % len(colors)], lw=0.8)
        a1.legend(fontsize=7, frameon=False, loc="upper left", bbox_to_anchor=(1.01, 1.0))
        a2.set_xlabel("2θ (deg)")
        if title:
            a1.set_title(title, loc="left", fontsize=9)
        base = os.path.join(fdir, "radial_fit")
        for ext, kw in (("pdf", {}), ("png", {"dpi": 300}), ("svg", {"format": "svg"})):
            fig.savefig(f"{base}.{ext}", bbox_inches="tight", **kw)
        plt.close(fig)
        out.update(figure_png=base + ".png", figure_pdf=base + ".pdf", figure_svg=base + ".svg")
    except Exception as exc:
        out["figure_error"] = f"{type(exc).__name__}: {exc}"
    return out


def write_summary_heatmap(per_file: Sequence[Dict[str, Any]], out_dir: str) -> Dict[str, Any]:
    """Samples x phases at a glance: colour = volume fraction (log scale, so a 0.5 %
    precipitate is visible next to a 95 % matrix), each cell annotated with
    fraction +/- sigma and the phase's texture index TI; a phase not detected
    shows its 3-sigma upper limit in grey; a refused or failed file says so.
    Phases are ordered by their largest fraction over the files. CSV of the same."""
    import csv
    import os
    ok = [r for r in per_file if r.get("status") != "error" and r.get("phases")]
    names: Dict[str, float] = {}
    for r in ok:
        for p in r["phases"]:
            v = p.get("volume_fraction") if p.get("detected") else 0.0
            names[p["name"]] = max(names.get(p["name"], 0.0), v or 0.0)
    phases = sorted(names, key=lambda n: -names[n])
    if not phases:
        return {}
    os.makedirs(out_dir, exist_ok=True)
    rows = [(os.path.basename(r.get("image_file", "?")).split(".")[0], r) for r in per_file]
    csv_path = os.path.join(out_dir, "summary_heatmap.csv")
    with open(csv_path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["file", "phase", "detected", "volume_fraction", "volume_fraction_sigma",
                    "upper_3sigma", "texture_index", "texture", "file_status"])
        for lab, r in rows:
            by = {p["name"]: p for p in r.get("phases") or []}
            for n in phases:
                p = by.get(n, {})
                w.writerow([lab, n, p.get("detected"), p.get("volume_fraction"),
                            p.get("volume_fraction_sigma"), p.get("volume_fraction_upper_3sigma"),
                            p.get("texture_index"), (p.get("texture") or {}).get("summary"),
                            "error: " + str(r.get("error", "")) if r.get("status") == "error" else "ok"])
    out = {"csv": csv_path}
    try:
        import logging
        logging.getLogger("fontTools").setLevel(logging.WARNING)
        import matplotlib
        matplotlib.use("Agg")
        matplotlib.rcParams["svg.fonttype"] = "none"
        matplotlib.rcParams["pdf.fonttype"] = 42
        import matplotlib.pyplot as plt
        from matplotlib.colors import LogNorm
        lo, hi = 1e-3, 1.0
        vals = np.full((len(rows), len(phases)), np.nan)
        for i, (_, r) in enumerate(rows):
            by = {p["name"]: p for p in r.get("phases") or []}
            for j, n in enumerate(phases):
                p = by.get(n)
                if p and p.get("detected") and p.get("volume_fraction"):
                    vals[i, j] = min(hi, max(lo, p["volume_fraction"]))
        fig, ax = plt.subplots(figsize=(1.0 + 1.25 * len(phases), 0.9 + 0.55 * len(rows)))
        cmap = matplotlib.colormaps["viridis"].copy()
        cmap.set_bad("#f2f2f2")
        im = ax.imshow(np.ma.masked_invalid(vals), cmap=cmap, norm=LogNorm(lo, hi), aspect="auto")
        for i, (_, r) in enumerate(rows):
            by = {p["name"]: p for p in r.get("phases") or []}
            if r.get("status") == "error":
                ax.text((len(phases) - 1) / 2, i, "refused: detector moved" if r.get("detector_position", {})
                        .get("status") == "mismatch" else "failed", ha="center", va="center",
                        fontsize=7, color="#b03a2e")
                continue
            for j, n in enumerate(phases):
                p = by.get(n)
                if not p:
                    continue
                if p.get("detected"):
                    ti = p.get("texture_index")
                    txt = (f"{100 * p['volume_fraction']:.2g} ± {100 * (p['volume_fraction_sigma'] or 0):.1g}%"
                           + ("" if ti is None else f"\nTI {ti:.2f}"))
                    dark = np.isfinite(vals[i, j]) and vals[i, j] < 0.1
                    ax.text(j, i, txt, ha="center", va="center", fontsize=6.5,
                            color="white" if dark else "black")
                else:
                    ub = p.get("volume_fraction_upper_3sigma")
                    ax.text(j, i, f"< {100 * ub:.2g}%" if ub is not None else "n.d.",
                            ha="center", va="center", fontsize=6.5, color="0.45")
        ax.set_xticks(range(len(phases)))
        ax.set_xticklabels(phases, rotation=30, ha="right", fontsize=7.5)
        ax.set_yticks(range(len(rows)))
        ax.set_yticklabels([lab for lab, _ in rows], fontsize=7.5)
        ax.tick_params(length=0)
        for sp in ax.spines.values():
            sp.set_visible(False)
        cb = fig.colorbar(im, ax=ax, fraction=0.04, pad=0.02)
        cb.set_label("volume fraction (log scale)", fontsize=7.5)
        cb.ax.tick_params(labelsize=7)
        cb.ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{100 * v:g}%"))
        ax.set_title("Phase volume fraction per file (grey: not detected, 3σ upper limit; "
                     "TI = texture index I2/I1)", fontsize=8, loc="left")
        base = os.path.join(out_dir, "summary_heatmap")
        for ext, kw in (("pdf", {}), ("png", {"dpi": 300}), ("svg", {"format": "svg"})):
            fig.savefig(f"{base}.{ext}", bbox_inches="tight", **kw)
        plt.close(fig)
        out.update(figure_png=base + ".png", figure_pdf=base + ".pdf", figure_svg=base + ".svg")
    except Exception as exc:
        out["figure_error"] = f"{type(exc).__name__}: {exc}"
    return out


def write_html_report(per_file: Sequence[Dict[str, Any]], out_dir: str,
                      heatmap: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """One self-contained HTML page for the batch: a summary table and, per file,
    the whole-pattern fit and the I-vs-azimuth figures (PNGs inlined, so the page
    works offline and can be mailed)."""
    import base64
    import html
    import os
    from datetime import datetime

    def img(path):
        try:
            with open(path, "rb") as fh:
                return "data:image/png;base64," + base64.b64encode(fh.read()).decode()
        except Exception:
            return None

    def pct(v):
        return "—" if v is None else f"{100 * v:.2f}"

    rows, sections = [], []
    for r in per_file:
        name = os.path.basename(r.get("image_file", "?"))
        if r.get("status") == "error":
            rows.append(f"<tr><td>{html.escape(name)}</td><td colspan='6' class='bad'>"
                        f"{html.escape(r.get('error', ''))}</td></tr>")
            continue
        phases = sorted(r.get("phases", []), key=lambda p: (p.get("phase_id") or 99, p["name"]))
        for j, p in enumerate(phases):
            if p.get("detected"):
                vf = f"{pct(p.get('volume_fraction'))} ± {pct(p.get('volume_fraction_sigma'))}"
            else:
                ub = p.get("volume_fraction_upper_3sigma")
                vf = f"&lt; {pct(ub)} (3σ)" if ub is not None else "not detected"
            ti = p.get("texture_index")
            rr = ", ".join(f"{q['I1']}/{q['I2']} {q['measured_over_random']:.2f}"
                           for q in (p.get("ring_ratios") or [])[:2]) or "—"
            rows.append("<tr%s><td>%s</td><td>%s</td><td>%s</td><td class='num'>%s</td>"
                        "<td class='num'>%s</td><td>%s</td><td>%s</td></tr>" % (
                            " class='first'" if j == 0 else "",
                            html.escape(name) if j == 0 else "", html.escape(p["name"]),
                            p.get("phase_id") or "—", vf,
                            "—" if ti is None else f"{ti:.2f}",
                            html.escape((p.get("texture") or {}).get("summary") or "—"), rr))
        figs = []
        cmp_rows = "".join(
            "<tr><td>%s</td><td>%s</td><td>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
            "<td class='num'>%s</td><td>%s</td></tr>" % (
                html.escape(p["name"]), c["role"], html.escape(c["ring"]), c["significance"],
                "—" if c["fraction_from_this_ring"] is None else
                f"{100 * c['fraction_from_this_ring']:.2f} ± {100 * (c['fraction_sigma'] or 0):.2f}",
                pct(p.get("volume_fraction")),
                html.escape(c.get("texture_class") or "—"))
            for p in phases if p.get("detected") for c in p.get("ring_comparison") or [])
        cl_rows = "".join(
            "<tr%s><td>%s</td><td>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
            "<td class='num'>%s</td><td>%s</td></tr>" % (
                " class='first'" if role == "strongest" else "", role, html.escape(q["ring"]),
                q["two_theta_deg"], f"{100 * q['relative_to_strongest']:.1f}%",
                "—" if q["texture_index"] is None else f"{q['texture_index']:.2f}",
                html.escape(q.get("texture_class") or "—"))
            for c in (r.get("ring_clusters") or [])[:12]
            for role, q in [("strongest", c["strongest"])] + [("nearby", o) for o in c["others"]])
        cl_table = ("<div class='wrap'><table><thead><tr><th></th><th>ring</th><th>2θ</th>"
                    "<th>intensity vs strongest</th><th>TI</th><th>class</th></tr></thead>"
                    f"<tbody>{cl_rows}</tbody></table></div>") if cl_rows else ""
        cmp_table = ("<div class='wrap'><table><thead><tr><th>phase</th><th>ring</th><th>hkl</th>"
                     "<th>σ</th><th>% from this ring</th><th>% whole pattern</th><th>class</th>"
                     f"</tr></thead><tbody>{cmp_rows}</tbody></table></div>") if cmp_rows else ""
        tx_rows = "".join(
            "<tr><td>%s</td><td>%s</td><td class='num'>%s</td><td class='num'>%.3g (η %s°)</td>"
            "<td class='num'>%.3g (η %s°)</td><td class='num'><b>%s</b></td><td>%s</td></tr>" % (
                html.escape(q["phase"]), html.escape(q["hkl"]), q["two_theta_deg"], q["I1"],
                q["I1_eta_deg"], q["I2"], q["I2_eta_deg"],
                (f"{q['texture_index']:.2f}" if q["texture_index"] is not None
                 else f"&gt; {q['texture_index_lower_limit']:.1f}"),
                html.escape("; ".join(f"{o['ring']} {o['percent_of_this_ring']}%" for o in q["nearby"]) or "—"))
            for q in (r.get("texture_outputs") or {}).get("rings", []))
        tx_table = ("<div class='wrap'><table><thead><tr><th>phase</th><th>hkl</th><th>2θ</th>"
                    "<th>I1 (min)</th><th>I2 (max)</th><th>TI = I2/I1</th><th>nearby rings (% of this)</th>"
                    f"</tr></thead><tbody>{tx_rows}</tbody></table></div>") if tx_rows else ""
        for key, cap in (("texture_outputs", "Texture per phase: window from the full 360° pattern "
                          "(peak ± FWHM), integrated intensity in 1° azimuthal bins, I1/I2 = min/max "
                          f"of {_avg_text()}, TI = I2/I1"),
                         ("fit_outputs", "Whole-pattern fit (full 360° integration)"),
                         ("ring_comparison_outputs", "Main, medium and faint ring of each phase: "
                          "I vs azimuth and the fraction each ring gives")):
            src = img(((r.get(key) or {}).get("figure_png")) or "")
            if src:
                figs.append(f"<figure><img src='{src}' alt='{html.escape(cap)}'>"
                            f"<figcaption>{html.escape(cap)}</figcaption></figure>")
        finds = "".join(f"<li>{html.escape(f)}</li>" for f in r.get("findings", []))
        tex_fig = figs[0] if (r.get("texture_outputs") or {}).get("figure_png") else ""
        rest = figs[1:] if tex_fig else figs
        so = r.get("texture_selected_outputs") or {}
        sel_html = ""
        if so.get("figure_png") or so.get("rings"):
            src = img(so.get("figure_png") or "")
            sel_rows = "".join(
                "<tr><td>%s</td><td class='num'>%.3g (η %s°)</td><td class='num'>%.3g (η %s°)</td>"
                "<td class='num'><b>%s</b></td><td>%s</td></tr>" % (
                    html.escape(q["ring"]), q["I1"], q["I1_eta_deg"], q["I2"], q["I2_eta_deg"],
                    (f"{q['texture_index']:.2f}" if q["texture_index"] is not None
                     else f"&gt; {q['texture_index_lower_limit']:.1f}"),
                    html.escape("; ".join(o["ring"] for o in q["nearby"]) or "none measured"))
                for q in so.get("rings", []))
            sel_html = ("<h3>Texture at chosen 2θ</h3><p class='meta'>Each band is the chosen 2θ ± the "
                        "chosen half-width, not moved to a peak: every peak inside is counted. "
                        f"Integrated intensity in 1° azimuth bins; I1/I2 = min/max of {_avg_text()}; "
                        "TI = I2/I1.</p>"
                        + (f"<figure><img src='{src}' alt='texture at chosen 2θ'></figure>" if src else "")
                        + ("<div class='wrap'><table><thead><tr><th>band</th><th>I1 (min)</th>"
                           "<th>I2 (max)</th><th>TI = I2/I1</th><th>measured peaks inside</th></tr>"
                           f"</thead><tbody>{sel_rows}</tbody></table></div>" if sel_rows else ""))
        sections.append(
            f"<section><h2>{html.escape(name)}</h2>"
            + sel_html
            + "<h3>Texture" + (" per phase (peak ± FWHM)" if sel_html else "") + "</h3>"
            + (tex_fig + tx_table if tex_fig else "<p class='meta'>no texture figure</p>")
            + "<details><summary>Phase fractions: whole-pattern fit and ring-by-ring check</summary>"
            + "".join(rest) + cmp_table + "</details>"
            + (f"<details><summary>Findings ({len(r.get('findings', []))})</summary>"
               f"<ul class='finds'>{finds}</ul></details>" if finds else "")
            + f"<details><summary>Inputs</summary><p class='meta'>dark: {html.escape(str(r.get('dark')))}"
            f" · geometry: {html.escape(str(r.get('geometry', ''))[:160])} · mask: "
            f"{html.escape(str(r.get('mask')))} · transform: {html.escape(str(r.get('transform_source')))}"
            f" · detector position: {html.escape(str((r.get('detector_position') or {}).get('status')))}"
            "</p></details></section>")
    assumptions = (per_file[0].get("assumptions") if per_file else None) or []
    _hsrc = img(((heatmap or {}).get("figure_png")) or "")
    heat_fig = (f"<figure><img src='{_hsrc}' alt='summary heatmap'><figcaption>All files at a "
                "glance: volume fraction (colour, log scale), ± σ and texture index TI per phase; "
                "grey = not detected (3σ upper limit)</figcaption></figure>") if _hsrc else ""
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Phase fractions</title><style>
:root{{--bg:#fbfbf9;--fg:#1d2125;--muted:#5d6670;--line:#d9dcd6;--accent:#2f6f8f;--bad:#a33}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#15181b;--fg:#e6e8ea;--muted:#9aa3ab;--line:#30363c;--accent:#7fb8d4;--bad:#e88}}}}
:root[data-theme="dark"]{{--bg:#15181b;--fg:#e6e8ea;--muted:#9aa3ab;--line:#30363c;--accent:#7fb8d4;--bad:#e88}}
body{{background:var(--bg);color:var(--fg);font:15px/1.5 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;margin:0 auto;max-width:1100px;padding:24px 16px}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:17px;margin:32px 0 6px;color:var(--accent)}}
.meta{{color:var(--muted);font-size:13px}} .wrap{{overflow-x:auto}}
table{{border-collapse:collapse;width:100%;font-size:13.5px;font-variant-numeric:tabular-nums}}
th,td{{text-align:left;padding:5px 8px;border-bottom:1px solid var(--line)}} th{{color:var(--muted);font-weight:600}}
tr.first td{{border-top:2px solid var(--line)}} td.num{{text-align:right}} .bad{{color:var(--bad)}}
figure{{margin:14px 0;background:#fff;padding:8px;border-radius:4px}} figure img{{max-width:100%;height:auto;display:block}}
figcaption{{color:#555;font-size:12.5px;margin-top:4px}} .finds{{font-size:13.5px}}
h3{{font-size:15px;margin:14px 0 4px}} details{{margin:10px 0}} summary{{cursor:pointer;color:var(--accent)}}
</style></head><body>
<h1>Texture and phases</h1>
<p class="meta">{len(per_file)} file(s) · written {datetime.now().strftime('%Y-%m-%d %H:%M')}</p>
<p>How to read: for each sample, peaks are found in the full 360° pattern; each peak is assigned to a
phase; intensity is integrated over the peak ± FWHM in 1° azimuthal bins; I1 and I2 are the minimum and
maximum of {_avg_text()} and TI = I2/I1 (1 = random powder). Fractions are secondary and
folded away under each sample.</p>
{''.join(sections)}
<details><summary>All samples: phase fractions</summary>{heat_fig}
<div class="wrap"><table><thead><tr><th>file</th><th>phase</th><th>ID</th><th>volume %</th>
<th>TI</th><th>class</th><th>I1/I2 vs random</th></tr></thead><tbody>
{''.join(rows)}</tbody></table></div></details>
<h2>Assumptions</h2><ul class="finds">{''.join(f'<li>{html.escape(a)}</li>' for a in assumptions)}</ul>
</body></html>"""
    path = os.path.join(out_dir, "phase_fractions_report.html")
    with open(path, "w") as fh:
        fh.write(page)
    return path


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


EMBEDDED_DARK_LOCATIONS = PC.EMBEDDED_DARK_LOCATIONS
embedded_dark = PC.embedded_dark


def run_on_files(image_files: Sequence[str], param_file: str, out_dir: str, *, phases: str,
                 dark_file: str = "", skip_frame: int = 0, frame_count: int = 1,
                 data_loc: str = "exchange/data", geometry_runner=None,
                 dark_location: str = "auto", ignore_detector_position: bool = False,
                 mask_file: str = "", lattice_tolerance: float = LATTICE_TOLERANCE,
                 texture_two_theta="",
                 texture_half_width_deg: float = TEXTURE_SELECTED_HALF_WIDTH_DEG) -> Dict[str, Any]:
    """Fractions for each frame file, one JSON per file and one CSV table for all.
    ``dark_location``: the dark is this dataset inside each image file
    (Varex: exchange/data_dark), so every file uses its own. A file taken with the
    detector somewhere else than at calibration is refused (nothing run for it)
    unless ``ignore_detector_position``."""
    import csv
    import json
    import os
    ph = parse_phases(phases)
    os.makedirs(out_dir, exist_ok=True)
    rows, per_file = [], []
    for f in image_files:
        stem = os.path.basename(f).split(".")[0]
        fdir = os.path.join(out_dir, stem)
        pos = PC.check_detector_position(f, param_file)
        if pos["status"] == "mismatch" and not ignore_detector_position:
            res = {"image_file": f, "status": "error", "nothing_was_run": True,
                   "error": pos["message"], "detector_position": pos}
            per_file.append(res)
            continue
        try:
            dk = PC.resolve_dark(f, out_dir, dark_file=dark_file, dark_location=dark_location)
            fr = PC.load_frame(f, param_file, fdir, dark_file=dk["dark_file"], skip_frame=skip_frame,
                               frame_count=frame_count, data_loc=data_loc,
                               geometry_runner=geometry_runner, dark_location=dk["dark_location"],
                               mask_file=mask_file)
            res = fractions_from_frame(fr["img"], fr["R"], fr["eta"], fr["valid"],
                                       wavelength_A=fr["wavelength_A"], lsd_um=fr["lsd_um"],
                                       px_um=fr["px_um"], phases=ph,
                                       lattice_tolerance=lattice_tolerance)
            res.update(image_file=f, param_file=param_file, geometry=fr["geometry"],
                       dark=dk["description"],
                       frames={"skip": skip_frame, "count": frame_count or "all"},
                       wavelength_A=fr["wavelength_A"], detector_position=pos, mask=fr["mask"],
                       transform_source=fr["transform_source"])
            for w in fr.get("warnings", []):
                res.setdefault("findings", []).insert(0, w)
            if pos["status"] == "mismatch":
                res.setdefault("findings", []).insert(
                    0, "detector position check overridden: " + pos["message"])
            PC.cleanup_frame(fr, fdir)
            res["azimuthal_outputs"] = write_azimuthal_outputs(res, fdir, title=os.path.basename(f))
            res["fit_outputs"] = write_fit_outputs(res, fdir, title=os.path.basename(f))
            res["ring_comparison_outputs"] = write_ring_comparison(res, fdir, title=os.path.basename(f))
            res["ring_cluster_outputs"] = write_ring_clusters(res, fdir, title=os.path.basename(f))
            res["texture_outputs"] = write_texture_figure(res, fdir, title=os.path.basename(f))
            if parse_two_theta_list(texture_two_theta):
                sel_rows = texture_at_two_theta(
                    fr["img"], fr["R"], fr["eta"], fr["valid"], texture_two_theta,
                    lsd_um=fr["lsd_um"], px_um=fr["px_um"],
                    half_width_deg=float(texture_half_width_deg), res=res)
                res["texture_selected_outputs"] = write_texture_figure(
                    res, fdir, title=os.path.basename(f) + "  (chosen 2θ bands)",
                    rows=sel_rows, stem="texture_selected")
        except Exception as exc:
            res = {"image_file": f, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
        res.pop("_profile", None)
        for p in res.get("phases", []):
            for q in p.get("per_ring", []) + p.get("ring_comparison", []):
                q.pop("_ring", None)
        for c in res.get("ring_clusters", []):
            c.pop("_pick", None)
        with open(os.path.join(fdir if os.path.isdir(fdir) else out_dir,
                               "phase_fractions.json"), "w") as fh:
            json.dump(res, fh, indent=2, default=float)
        per_file.append(res)
        for p in res.get("phases", []):
            rows.append({"file": os.path.basename(f), "phase": p["name"],
                         "phase_id": p.get("phase_id"),
                         "texture_index": p.get("texture_index"),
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
    try:
        heat = write_summary_heatmap(per_file, out_dir)
    except Exception as exc:
        heat = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        report = write_html_report(per_file, out_dir, heatmap=heat)
    except Exception as exc:
        report = None
        per_file and per_file[0].setdefault("findings", []).append(f"report not written: {exc}")
    return {"files": per_file, "table": table if rows else None, "rows": rows, "report": report,
            "summary_heatmap": heat}
