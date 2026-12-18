"""Check a pattern classification against a grain map, with MIDAS's forward model.

The classifier counts spots on each ring of one exposure. A grain map of the same
sample (FF/NF-HEDM Grains.csv) says which grains the beam hit and how they are
oriented, so MIDAS's forward model (midas-diffract, run by _forward_count_runner.py
under the MIDAS interpreter) predicts how many spots each ring should carry.

Comparison, ring by ring, like for like: predicted spots are merged into runs at
the measured spot width, as the classifier does. The one unknown, the angular
acceptance, is fitted per ring; agreement between rings is the test of the model.
More measured spots than the grain map can produce at any acceptance is reported
with its candidate causes, not explained away.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

RUNNER = Path(__file__).with_name("_forward_count_runner.py")
DEFAULT_ACCEPTANCE = (0.0, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0)
_PROBE = "import midas_diffract, midas_hkls, midas_stress, torch"
_INTERP: Optional[tuple] = None


def forward_interpreter():
    """First python that imports the MIDAS forward model: APEXA_MIDAS_BIN, then
    this interpreter (MIDAS is an opt-in extra, normally a separate env)."""
    global _INTERP
    if _INTERP is not None:
        return _INTERP
    cands, whys = [], []
    b = os.environ.get("APEXA_MIDAS_BIN", "").strip()
    if b:
        cands.append(str(Path(b) / "python"))
    cands.append(sys.executable)
    for exe in cands:
        try:
            r = subprocess.run([exe, "-c", _PROBE], capture_output=True, text=True, timeout=120)
        except Exception as e:  # noqa: BLE001
            whys.append(f"{exe}: {type(e).__name__}: {e}")
            continue
        if r.returncode == 0:
            _INTERP = (exe, "")
            return _INTERP
        tail = (r.stderr or "").strip().splitlines()[-1:] or ["import failed"]
        whys.append(f"{exe}: {tail[0]}"[:240])
    _INTERP = (None, "; ".join(whys))
    return _INTERP


def _params(path: str) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for line in open(path, errors="replace"):
        tok = line.split("#", 1)[0].split()
        if tok:
            out.setdefault(tok[0], []).append(" ".join(tok[1:]))
    return out


def _first_floats(p, key, n):
    v = p.get(key)
    if not v:
        return None
    try:
        return [float(x) for x in v[0].split()[:n]]
    except ValueError:
        return None


def ring_bins(phase: Dict[str, Any]) -> Dict[str, Dict[str, float]]:
    """Per ring, how the classifier counted it: its eta bin and the ring's measured
    radial peak width (the spot's size). The runner marks the bins each predicted
    spot covers and counts runs of marked bins — the classifier's own rule. (A merge
    width from the mean measured run extent was tried and over-merged: runs that
    already joined, and whole-bin rounding, inflate it — LSHR 111: 2.7 deg vs a
    ~0.7 deg single spot.)"""
    out: Dict[str, Dict[str, float]] = {}
    for r in phase.get("rings", []):
        if not r.get("eta_bin_deg"):
            continue
        key = "".join(str(v) for v in sorted((abs(int(x)) for x in r["hkl"]), reverse=True))
        out[key] = {"bin_deg": float(r["eta_bin_deg"]),
                    "spot_px": float(r["peak_fwhm_px"]) if r.get("peak_fwhm_px") else None}
    return out


def build_job(classification: Dict[str, Any], *, grains_csv: str, phase: str = "",
              beam_y_um: float = 0.0, beam_z_um: Optional[float] = None,
              omega_start_deg: Optional[float] = None, n_windows: int = 36,
              acceptance_deg: Sequence[float] = DEFAULT_ACCEPTANCE,
              spot_px: Optional[float] = None) -> Dict[str, Any]:
    """Runner job from a saved classification. Everything comes from the
    classification and its parameter file; what is missing is an error, not a guess."""
    meas = classification.get("measurement") or {}
    beam = meas.get("beam_um") or [0, 0]
    if not (beam and beam[0] > 0 and beam[1] > 0):
        raise ValueError("the classification has no beam size: re-run it with beam_h_um/beam_v_um")
    phases = [p for p in classification.get("phases", []) if p.get("lattice")]
    if phase:
        phases = [p for p in phases if p["name"] == phase]
    if not phases:
        raise ValueError("no phase with a lattice in the classification"
                         + (f" named {phase!r}" if phase else "")
                         + " (classifications made before this check record no lattice: re-run)")
    ph = phases[0]
    par = _params(classification["param_file"])
    bc = _first_floats(par, "BC", 2)
    if not bc:
        raise ValueError(f"no BC in {classification['param_file']}")
    npx = _first_floats(par, "NrPixels", 1)
    ny = _first_floats(par, "NrPixelsY", 1) or npx
    nz = _first_floats(par, "NrPixelsZ", 1) or npx
    if not (ny and nz):
        raise ValueError("detector size (NrPixels / NrPixelsY+Z) not in the parameter file")
    widths = [r["peak_fwhm_px"] for r in ph.get("rings", []) if r.get("peak_fwhm_px")]
    spot_note = ""
    bins = ring_bins(ph)
    if spot_px is None:
        if widths:
            spot_px = sorted(widths)[len(widths) // 2]
            if any(not b.get("spot_px") for b in bins.values()):
                spot_note = (f"rings without a measured peak width use the median radial peak "
                             f"width, {spot_px:g} px, as spot size")
        elif bins:
            spot_px = 0.0
        else:
            raise ValueError("no measured peak width to merge spots at: pass spot_px")
    tth = [r["two_theta_deg"] for r in ph.get("rings", []) if r.get("two_theta_deg")]
    return {"grains_csv": grains_csv, "space_group": int(ph["space_group"]),
            "lattice": list(ph["lattice"]), "wavelength_A": float(classification["wavelength_A"]),
            "lsd_um": float(classification["lsd_um"]), "px_um": float(classification["px_um"]),
            "bc_px": bc, "n_pixels": [int(ny[0]), int(nz[0])],
            "two_theta_max_deg": (max(tth) + 0.05) if tth else None,
            "min_eta_deg": 1.0,
            "beam": {"h_um": float(beam[0]), "v_um": float(beam[1]),
                     "y_um": float(beam_y_um or 0.0),
                     "z_um": None if beam_z_um is None else float(beam_z_um)},
            "ring_bins": bins,
            "window": {"range_deg": float(meas.get("omega_range_deg") or 0.0),
                       "omega_start_deg": omega_start_deg},
            "n_windows": int(n_windows), "acceptance_deg": [float(a) for a in acceptance_deg],
            "spot_px": float(spot_px), "_phase": ph["name"], "_spot_note": spot_note}


def _interp_acceptance(accs, pred, target):
    """Acceptance at which the predicted count reaches the target (linear between
    grid points); None if the target is outside the predicted range."""
    pts = sorted(zip(accs, pred))
    for (a0, p0), (a1, p1) in zip(pts, pts[1:]):
        if (p0 - target) * (p1 - target) <= 0 and p1 != p0:
            return a0 + (target - p0) * (a1 - a0) / (p1 - p0)
    return None


def compare(classification: Dict[str, Any], fwd: Dict[str, Any], phase: str) -> Dict[str, Any]:
    ph = next(p for p in classification["phases"] if p["name"] == phase)
    meas_rings = {tuple(sorted((abs(int(v)) for v in r["hkl"]), reverse=True)): r
                  for r in ph.get("rings", [])}
    accs = fwd["acceptance_deg"]
    rows, fitted = [], []
    for fr in fwd["rings"]:
        key = tuple(fr["hkl"])
        mr = meas_rings.get(key)
        row: Dict[str, Any] = {"hkl": list(key), "r_px": fr["r_px"]}
        # The classifier counts only the arc it measured (masks, gaps, detector
        # edges); the model counts the arc on the detector. Scale by their ratio.
        cov = (mr or {}).get("coverage")
        arc = fr.get("detector_arc_fraction")
        scale = min(1.0, cov / arc) if (cov and arc) else 1.0
        if scale < 1.0:
            row["coverage_scale"] = round(scale, 3)
        pred = {a: {"runs": {k: (v * scale if k in ("mean", "sd", "min", "max") else v)
                             for k, v in fr["counts"][f"centre@{a:g}"]["runs"].items()},
                    "spots": fr["counts"][f"centre@{a:g}"]["spots"]} for a in accs}
        row["predicted_runs_centre"] = {f"{a:g}": pred[a]["runs"]["mean"] for a in accs}
        row["predicted_runs_sd"] = {f"{a:g}": pred[a]["runs"]["sd"] for a in accs}
        row["predicted_runs_touching"] = {f"{a:g}": fr["counts"][f"touching@{a:g}"]["runs"]["mean"] * scale
                                          for a in accs}
        row["predicted_spots_centre"] = {f"{a:g}": pred[a]["spots"]["mean"] for a in accs}
        if not mr or mr.get("class") in ("not found", "not measurable") or mr.get("n_spots") is None:
            row["measured"] = None
            row["note"] = (f"not compared: ring {mr.get('class')} in the measurement"
                           if mr else "ring not in the classification")
            rows.append(row)
            continue
        row["measured"] = {"runs": mr["n_spots"], "spot_counting": mr.get("spot_counting"),
                           "class": mr.get("class"), "spot_fraction": mr.get("spot_fraction")}
        if "frac" in fr["counts"][f"centre@{accs[0]:g}"]:
            row["predicted_spot_fraction_centre"] = {
                f"{a:g}": fr["counts"][f"centre@{a:g}"]["frac"]["mean"] for a in accs}
        if mr.get("spot_counting") == "overlapped":
            row["note"] = "not compared: measured spots overlap (counting saturated)"
            rows.append(row)
            continue
        runs_c = [pred[a]["runs"]["mean"] for a in accs]
        runs_t = [fr["counts"][f"touching@{a:g}"]["runs"]["mean"] * scale for a in accs]
        n = mr["n_spots"]
        # Illumination is bracketed: "centre" (grain centre in the beam) undercounts
        # grains cut by the beam edge, "touching" (any overlap) overcounts those whose
        # sliver is too weak to see. The acceptance lies between the two fits. With
        # grains comparable to the beam, centre alone inflates the acceptance as the
        # beam shrinks (20-ID/1-ID LSHR, Dec 2026: 0.17 -> 1.38 deg from 125 to 25 um).
        a_c = _interp_acceptance(accs, runs_c, n)
        a_t = _interp_acceptance(accs, runs_t, n)
        if a_t is None and n < min(runs_t):
            a_t = 0.0            # touching already gives too many at zero acceptance
        row["acceptance_fit_deg"] = a_c
        row["acceptance_fit_deg_touching"] = a_t
        if a_c is not None or a_t is not None:
            lo_b = a_t if a_t is not None else 0.0
            hi_b = a_c if a_c is not None else max(accs)
            row["acceptance_bracket_deg"] = [lo_b, hi_b]
            fitted.append((lo_b, hi_b))
        if a_c is None:
            if n > max(runs_t):
                row["note"] = (f"{n} measured runs exceed the most the grain map gives "
                               f"({max(runs_t):.0f}, grains touching the beam, acceptance "
                               f"{max(accs):g} deg)")
            elif n < min(runs_c):
                row["note"] = (f"{n} measured runs are fewer than the grain map gives even with no "
                               f"acceptance ({min(runs_c):.0f}): the classifier probably merged "
                               "overlapping spots, so its 'resolved' call on this ring is suspect")
                row["hidden_overlap"] = True
        rows.append(row)
    verdict: Dict[str, Any] = {}
    if fitted:
        lo = max(b[0] for b in fitted)
        hi = min(b[1] for b in fitted)
        verdict["acceptance_brackets_deg"] = [list(b) for b in fitted]
        verdict["acceptance_deg_by_ring"] = [r["acceptance_fit_deg"] for r in rows
                                             if r.get("acceptance_fit_deg") is not None]
        # agree = one acceptance fits inside every ring's bracket
        verdict["rings_agree"] = len(fitted) >= 2 and lo <= hi
        if verdict["rings_agree"]:
            verdict["acceptance_consistent_deg"] = [lo, hi]
    hidden = [r["hkl"] for r in rows if r.get("hidden_overlap")]
    if hidden:
        verdict["hidden_overlap_rings"] = hidden
    if any("exceed the most" in r.get("note", "") for r in rows):
        verdict["excess"] = (
            "more spots than the grain map can produce. Candidates, each testable: the beam is "
            "larger than nominal (tails; re-run with a larger beam), the grain map misses small "
            "grains (compare its size cut-off), one spot counted as several runs (check the "
            "measured spot width), or the beam sat on a different part of the sample "
            "(scan beam_y_um/beam_z_um).")
    return {"rings": rows, "verdict": verdict}


def validate(classification_json: str, grains_csv: str, out_dir: str, *,
             timeout: int = 3600, **kw) -> Dict[str, Any]:
    cls = json.loads(Path(classification_json).read_text())
    try:
        job = build_job(cls, grains_csv=grains_csv, **kw)
    except ValueError as e:
        return {"status": "error", "nothing_was_run": True, "error": str(e)}
    exe, why = forward_interpreter()
    if exe is None:
        return {"status": "unavailable", "nothing_was_run": True,
                "error": f"MIDAS forward model (midas-diffract) not importable: {why}"}
    od = Path(out_dir)
    od.mkdir(parents=True, exist_ok=True)
    phase, note = job.pop("_phase"), job.pop("_spot_note")
    jf = od / "forward_job.json"
    jf.write_text(json.dumps(job, indent=1))
    try:
        r = subprocess.run([exe, str(RUNNER), str(jf)], capture_output=True, text=True,
                           timeout=int(timeout))
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "error": f"forward runner did not finish: {type(e).__name__}: {e}"}
    try:
        fwd = json.loads(r.stdout)
    except ValueError:
        tail = (r.stderr or "").strip().splitlines()[-1:] or ["no output"]
        return {"status": "error", "error": f"forward runner gave no JSON: {tail[0]}"}
    if fwd.get("status") != "success":
        return {"status": fwd.get("status", "error"), "error": fwd.get("error")}
    (od / "forward_counts.json").write_text(json.dumps(fwd, indent=1))
    cmp_ = compare(cls, fwd, phase)
    assumptions = [note] if note else []
    if not fwd["omega_start_known"]:
        assumptions.append(f"exposure position in omega unknown: predictions are the spread over "
                           f"{fwd['n_windows']} evenly spaced positions")
    if kw.get("beam_z_um") is None:
        assumptions.append(f"beam height on the sample unknown: predictions averaged over "
                           f"{fwd.get('n_positions', 1)} beam centres across the grain map's z extent "
                           "(pass beam_z_um if known)")
    if not kw.get("beam_y_um"):
        assumptions.append("beam centred on the rotation axis horizontally (pass beam_y_um if not)")
    if job.get("ring_bins"):
        assumptions.append("predicted spots counted with the classifier's own rule: each marks the "
                           "eta bins its width covers, runs of marked bins counted; every predicted "
                           "spot assumed bright enough to detect")
    out = {"status": "success", "phase": phase, "classification": classification_json,
           "grains_csv": grains_csv, "grains_in_beam": fwd["grains_in_beam"],
           "n_grains_map": fwd["n_grains_map"], "acceptance_grid_deg": fwd["acceptance_deg"],
           "assumptions": assumptions, "forward_model": f"midas-diffract {fwd.get('midas_diffract_version', '')}",
           **cmp_, "outputs": {"job": str(jf), "forward_counts": str(od / "forward_counts.json"),
                               "validation": str(od / "spot_count_validation.json")}}
    (od / "spot_count_validation.json").write_text(json.dumps(out, indent=1))
    return out
