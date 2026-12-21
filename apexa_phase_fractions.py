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

def ring_power(img, R, eta, valid, r0: float, half_w: float, exclude=(),
               pixel_sigma: float = float("nan")) -> Dict[str, Any]:
    """Integrated intensity of the annulus r0 +/- half_w above a background that is
    interpolated, sector by sector, between flanking annuli (a sloping amorphous or
    air background is followed, not taken as flat). The ring is split into
    N_SECTORS azimuthal sectors: the total is their mean x N_SECTORS (a ring part
    off the detector is filled by the others), and its uncertainty is their scatter
    / sqrt(n), which carries graininess and texture as well as counting noise.
    ``exclude``: (radius, half width) of other rings, kept out of the flanks."""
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
    sec = np.floor(((e + 180.0) % 360.0) / (360.0 / N_SECTORS)).astype(int).clip(0, N_SECTORS - 1)
    n_ring = np.bincount(sec[ring], minlength=N_SECTORS)
    # A whole sector's pixel count from the annulus area (R is in pixels): a ring
    # running off the detector edge has no fully covered sector to take it from.
    full = 2 * math.pi * r0 * (2 * half_w) / N_SECTORS
    powers, used = [], []
    for s in range(N_SECTORS):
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
        powers.append(float(np.sum(v[ring & (sec == s)] - bg)) * full / n_ring[s])
        used.append(s)
    out: Dict[str, Any] = {"r_px": r0, "half_width_px": half_w, "sectors_used": len(used),
                           "coverage": len(used) / N_SECTORS}
    if len(used) < MIN_SECTORS:
        out.update(power=None, sigma=None, reason=f"only {len(used)} of {N_SECTORS} sectors on "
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
                             "significance": m["power"] / m["sigma"]})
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
            "pixel_noise": sigma_px, "two_theta_max_deg": tth_max,
            "assumptions": [
                "kinematic powder intensities in transmission; absorption common to all rings "
                "(high energy, small angles)",
                "no texture, graininess or microabsorption correction: they show as ring-to-ring "
                "disagreement and as the sector scatter in each ring's error bar",
                "background interpolated per sector between flanking annuli",
                "overlapping rings of different phases fitted jointly, not split"],
            "findings": findings}


def run_on_files(image_files: Sequence[str], param_file: str, out_dir: str, *, phases: str,
                 dark_file: str = "", skip_frame: int = 0, frame_count: int = 1,
                 data_loc: str = "exchange/data", geometry_runner=None) -> Dict[str, Any]:
    """Fractions for each frame file, one JSON per file and one CSV table for all."""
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
            fr = PC.load_frame(f, param_file, fdir, dark_file=dark_file, skip_frame=skip_frame,
                               frame_count=frame_count, data_loc=data_loc,
                               geometry_runner=geometry_runner)
            res = fractions_from_frame(fr["img"], fr["R"], fr["eta"], fr["valid"],
                                       wavelength_A=fr["wavelength_A"], lsd_um=fr["lsd_um"],
                                       px_um=fr["px_um"], phases=ph)
            res.update(image_file=f, param_file=param_file, geometry=fr["geometry"],
                       frames={"skip": skip_frame, "count": frame_count or "all"},
                       wavelength_A=fr["wavelength_A"])
            PC.cleanup_frame(fr, fdir)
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
                         "ring_chi2_reduced": p.get("ring_agreement_chi2_reduced")})
    table = os.path.join(out_dir, "phase_fractions.csv")
    if rows:
        with open(table, "w", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=list(rows[0]))
            wr.writeheader()
            wr.writerows(rows)
    return {"files": per_file, "table": table if rows else None, "rows": rows}
