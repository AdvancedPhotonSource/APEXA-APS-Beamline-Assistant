"""Ring crowding: when are diffraction spots resolvable, per ring?

A grain puts a spot on ring hkl when one of the ring's m plane normals lies in the
band around the Bragg condition. For randomly oriented grains (N illuminated), a
ring receives

    n = N * m * cos(theta) / 2 * (a + (2/pi) * rotation)

spots for an angular acceptance a and a rotation range (radians). The 2/pi is the
average |sin eta|: a rotation sweeps plane normals near the rotation axis slowly.
This was checked against MIDAS's forward model (midas-diffract): within 1 sd for
pure rotation, a still frame with acceptance, and both. Spots spread over the
ring's circumference 2 pi r (r in pixels), so crowding scales with
m cos(theta) / r: the ring with the largest m / r saturates first.

Two measurement modes:

* summed or still image: spots live on a circle; a spot is isolated if no other
  spot centre lies within its width w, probability exp(-2 n w / (2 pi r)).
* rotation series (FF-HEDM): spots are also separated in omega. Spot density per
  radian of rotation is N m cos(theta) / pi; a spot occupying w_omega is isolated
  with probability exp(-density * (2 w_omega) * (2 w) / (2 pi r)).

Nothing here is tuned to a sample: the inputs are the phase, the geometry, the
grain count (or size and illuminated volume), the windows and the spot sizes. Any
input that is not supplied is reported as an assumption, never silently filled.
Pure numpy; ring list from apexa_pattern_classify.ring_list.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence

import apexa_pattern_classify as PC


def illuminated_volume_um3(beam_h_um: float, beam_v_um: float, thickness_um: float,
                           sample_width_um: Optional[float] = None) -> float:
    """Beam cross-section intersected with the sample, times the path length.
    A beam wider than the sample illuminates only the sample's width."""
    h = beam_h_um if not sample_width_um else min(beam_h_um, sample_width_um)
    return max(h, 0.0) * max(beam_v_um, 0.0) * max(thickness_um, 0.0)


def grains_from_size(volume_um3: float, grain_diameter_um: float) -> float:
    """Grains in the illuminated volume for equal spheres of this diameter."""
    if grain_diameter_um <= 0:
        return float("nan")
    return volume_um3 / (math.pi / 6 * grain_diameter_um ** 3)


def _ring_rows(space_group: int, lattice: Sequence[float], wavelength_A: float,
               lsd_um: float, px_um: float, r_max_px: float) -> List[Dict[str, Any]]:
    tth_max = math.degrees(math.atan(r_max_px * px_um / lsd_um))
    rows = []
    for rg in PC.ring_list(space_group, list(lattice), wavelength_A, tth_max):
        r = lsd_um * math.tan(math.radians(rg["two_theta_deg"])) / px_um
        rows.append({"hkl": list(rg["hkl"]), "multiplicity": int(rg["multiplicity"]),
                     "two_theta_deg": rg["two_theta_deg"], "d_A": rg["d_A"], "r_px": r})
    return rows


def ring_crowding(*, space_group: int, lattice: Sequence[float], wavelength_A: float,
                  lsd_um: float, px_um: float, n_grains: float,
                  rotation_deg: Optional[float] = None, acceptance_deg: float = 0.0,
                  omega_step_deg: Optional[float] = None,
                  spot_px: float, spot_omega_deg: Optional[float] = None,
                  r_max_px: float = 1024.0, target_isolated: float = 0.9) -> Dict[str, Any]:
    """Per-ring spot counts and the fraction of spots that are isolated.

    rotation_deg (+ acceptance_deg): a summed or still image covering this rotation
    (0 = still frame; then acceptance_deg must be > 0).
    omega_step_deg + spot_omega_deg: a rotation series (FF), spots separated in
    omega too. Either or both. ``target_isolated``: the fraction of spots that must
    be free of neighbours for counting/indexing; the limit reported for each ring
    is the largest grain count that still meets it."""
    rows = _ring_rows(space_group, lattice, wavelength_A, lsd_um, px_um, r_max_px)
    ln_t = -math.log(target_isolated)
    for x in rows:
        circ = 2 * math.pi * x["r_px"]
        mc = x["multiplicity"] * math.cos(math.radians(x["two_theta_deg"] / 2))
        x["crowding_m_cos_over_r"] = mc / x["r_px"]
        if rotation_deg is not None:
            win = math.radians(acceptance_deg + 2.0 / math.pi * rotation_deg)
            per_grain = mc / 2 * win
            n = n_grains * per_grain
            x["image_spots"] = n
            x["image_isolated_fraction"] = math.exp(-2 * n * spot_px / circ) if win > 0 else float("nan")
            x["image_ring_covered"] = 1 - math.exp(-n * spot_px / circ)
            # largest N with exp(-2 N per_grain w / circ) >= target
            x["image_max_grains"] = (ln_t * circ / (2 * per_grain * spot_px)
                                     if per_grain > 0 else float("inf"))
        if omega_step_deg is not None and spot_omega_deg is not None:
            dens = mc / math.pi                       # spots per grain per radian of rotation
            area = 2 * math.radians(spot_omega_deg) * 2 * spot_px / circ
            x["frame_spots"] = n_grains * dens * math.radians(abs(omega_step_deg))
            x["rotation_isolated_fraction"] = math.exp(-n_grains * dens * area)
            x["rotation_max_grains"] = ln_t / (dens * area)
    out: Dict[str, Any] = {"n_grains": n_grains, "target_isolated": target_isolated, "rings": rows}
    for mode in ("image", "rotation"):
        key = f"{mode}_max_grains"
        have = [x for x in rows if key in x]
        if have:
            worst = min(have, key=lambda x: x[key])
            out[mode] = {"limiting_ring": worst["hkl"], "max_grains": worst[key],
                         "resolvable": n_grains <= worst[key],
                         "isolated_fraction_limiting_ring": worst[f"{mode}_isolated_fraction"]}
    return out


def advise(*, space_group: int, lattice: Sequence[float], wavelength_A: float,
           lsd_um: float, px_um: float, grain_diameter_um: float,
           beam_h_um: float, beam_v_um: float, thickness_um: float,
           sample_width_um: Optional[float] = None,
           omega_step_deg: float = 0.1, acceptance_deg: Optional[float] = None,
           spot_px: Optional[float] = None, spot_omega_deg: Optional[float] = None,
           min_beam_h_um: Optional[float] = None, min_beam_v_um: Optional[float] = None,
           r_max_px: float = 1024.0, target_isolated: float = 0.9) -> Dict[str, Any]:
    """Which measurement does this sample need, and with which beam?

    Grain-resolved (FF-HEDM) when the most crowded ring keeps ``target_isolated``
    of its spots free in a rotation series with this beam; if not, the largest beam
    that would (scaled at fixed aspect ratio), checked against the smallest beam the
    station has; otherwise powder. Assumptions are listed, never hidden."""
    assumptions = []
    if spot_px is None:
        spot_px = max(grain_diameter_um / px_um, 1.0)
        assumptions.append(f"spot width = grain diameter / pixel = {spot_px:.2g} px (no detector "
                           "blur or strain broadening; pass spot_px, e.g. a measured peak width)")
    if spot_omega_deg is None:
        spot_omega_deg = abs(omega_step_deg) + (acceptance_deg or 0.0)
        assumptions.append(f"spot extent in omega = one step{' + acceptance' if acceptance_deg else ''}"
                           f" = {spot_omega_deg:g} deg (pass spot_omega_deg if measured)")
    if acceptance_deg is None:
        assumptions.append("angular acceptance unknown: still-image crowding uses the rotation only")
    vol = illuminated_volume_um3(beam_h_um, beam_v_um, thickness_um, sample_width_um)
    n = grains_from_size(vol, grain_diameter_um)
    c = ring_crowding(space_group=space_group, lattice=lattice, wavelength_A=wavelength_A,
                      lsd_um=lsd_um, px_um=px_um, n_grains=n,
                      rotation_deg=0.0 if acceptance_deg else None,
                      acceptance_deg=acceptance_deg or 0.0,
                      omega_step_deg=omega_step_deg, spot_px=spot_px,
                      spot_omega_deg=spot_omega_deg, r_max_px=r_max_px,
                      target_isolated=target_isolated)
    rot = c["rotation"]
    res: Dict[str, Any] = {"illuminated_volume_um3": vol, "grains_in_beam": n,
                           "crowding": c, "assumptions": assumptions}
    if rot["resolvable"]:
        res["recommendation"] = "grain-resolved"
        res["why"] = (f"ring {''.join(map(str, rot['limiting_ring']))} (most crowded) keeps "
                      f"{rot['isolated_fraction_limiting_ring']:.0%} of spots isolated with this beam")
        return res
    scale = rot["max_grains"] / n           # volume factor that would just work
    # Shrinking the beam cross-section at fixed aspect ratio; the path length stays.
    h_eff = beam_h_um if not sample_width_um else min(beam_h_um, sample_width_um)
    k = math.sqrt(scale)
    need_h, need_v = h_eff * k, beam_v_um * k
    res["beam_needed_um"] = [need_h, need_v]
    ok_h = min_beam_h_um is None or need_h >= min_beam_h_um
    ok_v = min_beam_v_um is None or need_v >= min_beam_v_um
    if min_beam_h_um is None and min_beam_v_um is None:
        assumptions.append("smallest available beam not given: beam_needed_um is not checked "
                           "against the station")
    if ok_h and ok_v:
        res["recommendation"] = "grain-resolved with a smaller beam"
        res["why"] = (f"with {n:.3g} grains in this beam ring "
                      f"{''.join(map(str, rot['limiting_ring']))} keeps only "
                      f"{rot['isolated_fraction_limiting_ring']:.0%} of spots isolated; "
                      f"a beam of about {need_h:.3g} x {need_v:.3g} um keeps {target_isolated:.0%}")
    else:
        res["recommendation"] = "powder"
        res["why"] = (f"spots stay crowded down to the smallest beam: grain-resolved needs about "
                      f"{need_h:.3g} x {need_v:.3g} um; treat as powder (integrate + Rietveld)")
    return res
