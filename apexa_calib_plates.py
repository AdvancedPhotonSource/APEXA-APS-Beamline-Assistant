"""Calibration plates for the run report: ring overlay, recreated residual, cake.

Why these are generated here and never hand-written: an agent once wrote its
own plotting script for a calibration report (GE5, 2048², 200 µm, LaB6). It put
the beam centre at (962.8, 1002.5) -- BC_z and BC_y swapped -- drew plain
circles that ignored ty/tz, the 15 distortion terms and ImTransOpt, so the rings
missed, the cake was wavy, and its "recreated" ±3 px ring residual flatly
contradicted the calibration's own 0.013 px ring check. It shipped anyway.

Three rules follow, and each is enforced in code below:

1. **Geometry comes from MIDAS.** Predicted rings are level sets of MIDAS's own
   ``pixel_to_REta_from_spec`` evaluated on the refined parameter file, on the
   frame MIDAS read with the calibration's ImTransOpt -- computed in a
   subprocess under the MIDAS interpreter (``_report_geometry_runner.py``,
   regime 3, like ``_calibrate_runner.py``). If MIDAS is unavailable the plate
   is skipped with an explicit finding; there is no approximate fallback.
2. **The convention is on the plate.** ``image[row = Z, col = Y]``; BC_y is a
   column index, BC_z a row index; origin and axis directions are printed.
3. **A recreated number never impersonates the authoritative one.** Before any
   overlay/cake/residual plate is shown, the recreated ring residual is compared
   with the calibration's ring check in the manifest (``gate.median_px`` or the
   held-out strain). Disagreement beyond tolerance renders a red
   "inconsistent -- not shown" finding carrying both numbers, and no plate.
"""
from __future__ import annotations

import json
import re
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

GEOMETRY_RUNNER = Path(__file__).parent / "_report_geometry_runner.py"

_PROBE = ("import midas_calibrate_v2.io.readers, midas_hkls; "
          "import midas_integrate_v2.compat.from_v1, midas_integrate_v2.forward.pixels")

#: Recreated-vs-authoritative tolerance for the ring residual, in pixels:
#: inconsistent when recreated > max(PX_FLOOR, PX_FACTOR x authoritative).
PX_FLOOR, PX_FACTOR = 0.25, 10.0
#: The cake's ring wobble is measured on the integrator's R bins, which are
#: coarser than the gate's 0.25 px fit bins, so its floor is wider.
CAKE_PX_FLOOR = 0.5

_INTERP_CACHE: Optional[Tuple[Optional[str], str]] = None


# ── interpreter + subprocess ─────────────────────────────────────────────────
def geometry_interpreter() -> Tuple[Optional[str], str]:
    """(python, "") for the first interpreter that imports MIDAS geometry, else
    (None, why). APEXA_MIDAS_BIN first -- MIDAS is an opt-in extra and normally
    lives in the beamline's own env, not APEXA's .venv. Cached per process."""
    global _INTERP_CACHE
    if _INTERP_CACHE is not None:
        return _INTERP_CACHE
    cands = []
    b = os.environ.get("APEXA_MIDAS_BIN", "").strip()
    if b:
        cands.append(str(Path(b) / "python"))
    cands.append(sys.executable)
    whys = []
    for exe in cands:
        try:
            r = subprocess.run([exe, "-c", _PROBE], capture_output=True, text=True,
                               timeout=90, env=dict(os.environ))
        except Exception as e:
            whys.append(f"{exe}: {type(e).__name__}: {e}")
            continue
        if r.returncode == 0:
            _INTERP_CACHE = (exe, "")
            return _INTERP_CACHE
        tail = (r.stderr or "").strip().splitlines()[-1:] or ["import failed"]
        whys.append(f"{exe}: {tail[0]}"[:240])
    why = "; ".join(whys)
    if not b:
        why += " [APEXA_MIDAS_BIN is not set, so only APEXA's own .venv was probed]"
    _INTERP_CACHE = (None, why)
    return _INTERP_CACHE


def _first(*vals):
    for v in vals:
        if v not in (None, "", [], {}):
            return v
    return None


def _inputs(manifest: Dict[str, Any]) -> Dict[str, Any]:
    fs = manifest.get("frame_selection") or {}
    return {
        "params": _first(manifest.get("refined_param_file"),
                         manifest.get("calibrated_parameters_file"),
                         manifest.get("paramstest_file")),
        "image": _first(manifest.get("image_file"), manifest.get("image")),
        **_dark_inputs(manifest),
        "data_loc": _first(fs.get("data_loc"), manifest.get("data_loc")) or "exchange/data",
        "skip_frame": int(_f(fs.get("skip_frame")) or 0),
        "frame_count": int(_f(fs.get("frame_count_requested")) or 0),
        "frame_reduce": fs.get("frame_reduce") or "mean",
        "im_trans": _first(manifest.get("im_trans_applied"), fs.get("im_trans_applied")),
        "sha": fs.get("oriented_frame_sha256") or "",
    }


_EMBEDDED_DARK_NOTE = re.compile(r"dark read from (\S+) inside the image file")


def _dark_inputs(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """The dark the calibration subtracted: a separate file, or a dataset inside the
    image file (Varex: exchange/data_dark). The report must subtract the same one,
    or its plates show a frame the fit never saw (1-ID-C, Dec 2026: the plates
    showed the raw frame of a dark-subtracted calibration)."""
    d = _first(manifest.get("dark_file"), manifest.get("dark"))
    image = _first(manifest.get("image_file"), manifest.get("image"))
    if d:
        d = str(d)
        if not Path(d).is_file() and ":" in d:
            path, loc = d.rsplit(":", 1)
            if Path(path).is_file() and loc:
                return {"dark": path, "dark_loc": loc}
        return {"dark": d, "dark_loc": ""}
    if manifest.get("dark_location") and image:
        return {"dark": str(image), "dark_loc": str(manifest["dark_location"])}
    for n in manifest.get("notes") or []:
        m = _EMBEDDED_DARK_NOTE.search(str(n))
        if m and image:
            return {"dark": str(image), "dark_loc": m.group(1)}
    return {"dark": None, "dark_loc": ""}


def run_geometry(manifest: Dict[str, Any], workdir: str, *,
                 interpreter: Optional[str] = None, timeout: int = 900) -> Dict[str, Any]:
    """Run ``_report_geometry_runner.py`` under the MIDAS interpreter.

    Returns the runner's JSON, or ``{"status": "unavailable", "why": ...}``.
    """
    inp = _inputs(manifest)
    exe = interpreter
    if exe is None:
        exe, why = geometry_interpreter()
        if exe is None:
            return {"status": "unavailable", "why": why}
    im = inp["im_trans"]
    cmd = [exe, str(GEOMETRY_RUNNER), "--params", str(inp["params"]),
           "--image", str(inp["image"]), "--out-dir", workdir,
           "--data-loc", str(inp["data_loc"]),
           "--skip-frame", str(inp["skip_frame"]),
           "--frame-count", str(inp["frame_count"]),
           "--frame-reduce", str(inp["frame_reduce"]),
           "--im-trans", " ".join(str(c) for c in (im or []))
           if isinstance(im, (list, tuple)) else str(im or "")]
    if inp["dark"]:
        cmd += ["--dark", str(inp["dark"])]
        if inp.get("dark_loc"):
            cmd += ["--dark-loc", str(inp["dark_loc"])]
    if inp["sha"]:
        cmd += ["--expect-sha256", str(inp["sha"])]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env=dict(os.environ))
    except Exception as e:
        return {"status": "error", "error": f"geometry runner did not finish: "
                                            f"{type(e).__name__}: {e}"}
    try:
        out = json.loads(r.stdout)
    except Exception:
        tail = (r.stderr or "").strip().splitlines()[-1:] or ["no output"]
        return {"status": "error", "error": f"geometry runner gave no JSON: {tail[0]}"}
    if out.get("midas_unavailable"):
        return {"status": "unavailable", "why": out.get("error", "")}
    return out


# ── the consistency guard ─────────────────────────────────────────────────────
def _f(v) -> Optional[float]:
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def authoritative_ring_check(manifest: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The calibration's OWN ring check, as recorded in the manifest.

    ``gate.median_px`` (tilted pipeline: MIDAS ring-position gate) is preferred,
    since it is the same quantity the report recreates; otherwise the four-stage
    held-out strain.
    """
    gate = manifest.get("gate") or {}
    cm = manifest.get("convergence_metrics") or {}
    px = _f(gate.get("median_px"))
    if px is not None:
        return {"kind": "px", "value": px, "label": "gate.median_px"}
    for src, key in ((gate, "stage4_strain_uE_test"), (cm, "strain_uE_test"),
                     (cm, "stage4_strain_uE_test"), (cm, "final_mean_strain")):
        v = _f(src.get(key))
        if v is not None:
            return {"kind": "uE", "value": v, "label": key}
    return None


def _recreated_uE(geo: Dict[str, Any]) -> Optional[float]:
    """Strain-equivalent of the recreated per-ring residual: |ΔR| / R_ring."""
    rc = geo.get("ring_check") or {}
    per = rc.get("per_ring_median_px") or {}
    rings = geo.get("rings") or []
    vals = []
    for k, v in per.items():
        t, dv = _f(k), _f(v)
        if t is None or dv is None or not rings:
            continue
        r = min(rings, key=lambda x: abs(float(x["two_theta_deg"]) - t))
        rp = _f(r.get("R_pred_px"))
        if rp and abs(float(r["two_theta_deg"]) - t) < 1e-2:
            vals.append(dv / rp * 1e6)
    if not vals:
        return None
    vals.sort()
    n = len(vals)
    return vals[n // 2] if n % 2 else 0.5 * (vals[n // 2 - 1] + vals[n // 2])


def _median_ring_radius(geo: Dict[str, Any]) -> Optional[float]:
    rs = sorted(_f(r.get("R_pred_px")) for r in (geo.get("rings") or [])
                if _f(r.get("R_pred_px")))
    return rs[len(rs) // 2] if rs else None


def check_consistency(auth: Optional[Dict[str, Any]],
                      geo: Dict[str, Any]) -> Dict[str, Any]:
    """Compare the recreated ring residual with the authoritative one.

    ``consistent`` is True / False / None (None = cannot be cross-checked).
    """
    rc = geo.get("ring_check") or None
    out: Dict[str, Any] = {"consistent": None, "authoritative": auth,
                           "recreated": None, "tolerance": None, "text": ""}
    if geo.get("frame_matches_calibration") is False:
        out.update(consistent=False, text=(
            "the frame the report read does not hash to the frame the calibration "
            "recorded (frame_selection.oriented_frame_sha256), so the orientation "
            "or frame selection differs and an overlay would not show the "
            "calibrated geometry"))
        return out
    if rc is None:
        out["text"] = "the report could not recreate a ring check (MIDAS ring_position_gate unavailable)"
        return out
    rec_px = _f(rc.get("median_px"))
    if auth is None:
        out["recreated"] = {"kind": "px", "value": rec_px}
        out["text"] = "the manifest carries no authoritative ring check to compare against"
        return out
    if auth["kind"] == "px":
        tol = max(PX_FLOOR, PX_FACTOR * auth["value"])
        out.update(recreated={"kind": "px", "value": rec_px}, tolerance=tol)
        ok = rec_px is not None and rec_px <= tol
        out["consistent"] = ok
        out["text"] = (f"authoritative {auth['label']} = {auth['value']:.4g} px; "
                       f"recreated by the report = "
                       f"{'n/a' if rec_px is None else f'{rec_px:.4g}'} px "
                       f"(tolerance {tol:.3g} px)")
        return out
    rec_uE = _recreated_uE(geo)
    rmed = _median_ring_radius(geo)
    floor_uE = (PX_FLOOR / rmed * 1e6) if rmed else 0.0
    tol = max(PX_FACTOR * auth["value"], floor_uE)
    out.update(recreated={"kind": "uE", "value": rec_uE, "median_px": rec_px},
               tolerance=tol)
    out["consistent"] = rec_uE is not None and rec_uE <= tol
    out["text"] = (f"authoritative {auth['label']} = {auth['value']:.4g} µε; "
                   f"recreated by the report = "
                   f"{'n/a' if rec_uE is None else f'{rec_uE:.4g}'} µε "
                   f"(median {'n/a' if rec_px is None else f'{rec_px:.3g}'} px; "
                   f"tolerance {tol:.3g} µε)")
    return out


def cake_tolerance_px(auth: Optional[Dict[str, Any]], geo: Optional[Dict[str, Any]],
                      cake: Dict[str, Any]) -> float:
    if auth and auth["kind"] == "px":
        return max(CAKE_PX_FLOOR, PX_FACTOR * auth["value"])
    if auth and auth["kind"] == "uE":
        r = _median_ring_radius(geo or {}) or cake.get("median_ring_R_px") or 0.0
        return max(CAKE_PX_FLOOR, PX_FACTOR * auth["value"] * 1e-6 * r)
    return CAKE_PX_FLOOR


# ── cake ─────────────────────────────────────────────────────────────────────
def find_caked(run_dir: str) -> Optional[Path]:
    d = Path(run_dir)
    if not d.is_dir():
        return None
    for pat in ("*.caked.hdf", "*caked*.hdf", "*.caked.hdf.zarr.zip", "*.zarr.zip"):
        hits = sorted(d.glob(pat))
        if hits:
            return hits[0]
    return None


def read_cake(path: Path) -> Optional[Dict[str, Any]]:
    """MIDAS integrator caked output: REtaMap[0]=R px, [1]=2θ deg, [2]=η deg,
    [3]=area; intensity from IntegrationResult/FrameNr_0 (or SumFrames)."""
    import numpy as np
    try:
        if str(path).endswith(".zip"):
            import zarr
            g = zarr.open(zarr.storage.ZipStore(str(path), mode="r"), mode="r")
        else:
            import h5py
            g = h5py.File(str(path), "r")
        try:
            remap = np.asarray(g["REtaMap"][:], dtype=float)
            inten = None
            for grp in ("IntegrationResult", "OmegaSumFrame"):
                if grp in g:
                    keys = sorted(g[grp].keys())
                    if keys:
                        inten = np.asarray(g[grp][keys[0]][:], dtype=float)
                        break
            if inten is None and "SumFrames" in g:
                inten = np.asarray(g["SumFrames"][:], dtype=float)
        finally:
            close = getattr(g, "close", None)
            if close:
                close()
    except Exception:
        return None
    if inten is None or remap.ndim != 3 or remap.shape[0] < 4 or inten.shape != remap.shape[1:]:
        return None
    R = remap[0, :, 0]
    tth = np.nanmedian(np.where(remap[3] > 0, remap[1], np.nan), axis=1)
    tth = np.where(np.isfinite(tth), tth, remap[1, :, 0])
    eta = remap[2, 0, :]
    area = remap[3]
    return {"path": str(path), "R_px": R, "tth_deg": tth, "eta_deg": eta,
            "I": np.where(area > 0, inten, np.nan), "area": area}


def cake_from_arrays(arrays: Dict[str, Any], geo: Dict[str, Any], *,
                     dR_px: float = 0.5, deta_deg: float = 2.0) -> Optional[Dict[str, Any]]:
    """Cake (R/2θ x η) re-binned from the frame with MIDAS's own forward geometry
    (tilts and distortion included), for a calibration that left no integrator
    output. With a correct geometry every ring is a straight vertical line."""
    import numpy as np
    img, R, eta = arrays.get("image"), arrays.get("R_px"), arrays.get("eta_deg")
    if img is None or R is None or eta is None:
        return None
    ok = np.isfinite(img) & np.isfinite(R) & np.isfinite(eta)
    if "mask" in arrays and arrays["mask"].shape == img.shape:
        ok &= ~arrays["mask"].astype(bool)
    if not ok.any():
        return None
    r_max = float(np.nanmax(R[ok]))
    nr = int(r_max / dR_px) + 1
    ne = int(round(360.0 / deta_deg))
    ir = (R[ok] / dR_px).astype(int).clip(0, nr - 1)
    ie = (((eta[ok] + 180.0) % 360.0) / deta_deg).astype(int).clip(0, ne - 1)
    idx = ir * ne + ie
    area = np.bincount(idx, minlength=nr * ne).reshape(nr, ne).astype(float)
    tot = np.bincount(idx, weights=img[ok].astype(float), minlength=nr * ne).reshape(nr, ne)
    if int((area.sum(axis=0) > 0).sum()) < ne // 4:
        return None                     # under 90 degrees of azimuth: nothing to see
    I = np.where(area > 0, tot / np.maximum(area, 1), np.nan)
    Rc = (np.arange(nr) + 0.5) * dR_px
    lsd, px = float(geo.get("Lsd_um") or 0), float(geo.get("px_um") or 0)
    if lsd <= 0 or px <= 0:
        return None
    tth = np.degrees(np.arctan(Rc * px / lsd))
    first = int(np.argmax(area.sum(axis=1) > 0))
    sl = slice(first, nr)
    return {"path": "", "source": "re-binned here from the calibrant frame with the refined "
                                  "MIDAS geometry (tilts and distortion included)",
            "R_px": Rc[sl], "tth_deg": tth[sl],
            "eta_deg": -180.0 + (np.arange(ne) + 0.5) * deta_deg,
            "I": I[sl], "area": area[sl]}


def cake_wobble_px(cake: Dict[str, Any], ring_tth: Sequence[float] = (),
                   half_window_px: float = 4.0) -> Dict[str, Any]:
    """How far each ring wanders in R across η, measured on the cake itself.

    A correct geometry makes every ring a straight vertical line in the cake; a
    beam-centre or tilt error makes it a sinusoid. Per ring: intensity-weighted
    centroid in R per η column (background = window minimum), then the median
    absolute deviation of those centroids about their own median. Independent
    of the report's geometry and of the calibration's metric -- a recreated
    quantity, labelled as such.
    """
    import numpy as np
    R, tth, I = cake["R_px"], cake["tth_deg"], cake["I"]
    prof = np.nanmean(I, axis=1)
    if ring_tth:
        centres = [float(np.argmin(np.abs(tth - t))) for t in ring_tth
                   if tth.min() < t < tth.max()]
    else:   # strongest local maxima of the η-averaged lineout
        p = np.nan_to_num(prof)
        mx = [i for i in range(2, len(p) - 2) if p[i] == p[i - 2:i + 3].max()]
        centres = sorted(mx, key=lambda i: -p[i])[:8]
    dR = float(np.median(np.diff(R))) if len(R) > 1 else 1.0
    hw = max(2, int(round(half_window_px / max(dR, 1e-6))))
    per_ring = {}
    for c in centres:
        c = int(c)
        lo, hi = max(0, c - hw), min(len(R), c + hw + 1)
        if hi - lo < 5:
            continue
        cents = []
        for j in range(I.shape[1]):
            col = I[lo:hi, j]
            if not np.isfinite(col).all():
                continue
            w = col - col.min()
            if w.sum() <= 0:
                continue
            cents.append(float((w * R[lo:hi]).sum() / w.sum()))
        if len(cents) >= 6:
            a = np.asarray(cents)
            per_ring[round(float(tth[c]), 4)] = float(np.median(np.abs(a - np.median(a))))
    vals = list(per_ring.values())
    return {"median_px": float(np.median(vals)) if vals else None,
            "per_ring_px": per_ring,
            "median_ring_R_px": float(np.median([R[int(c)] for c in centres])) if centres else None}


# ── plates ────────────────────────────────────────────────────────────────────
def _orientation_note(geo: Dict[str, Any]) -> str:
    codes = geo.get("im_trans_applied") or []
    return (f"MIDAS image[row=Z, col=Y] after ImTransOpt {codes or 'none'} (applied once). "
            "Origin top-left; column (Y index) increases right, row (Z index) increases "
            "down. BC_y is a column, BC_z a row.")


def plate_ring_overlay(geo: Dict[str, Any], arrays: Dict[str, Any], *,
                       caveat: str = ""):
    """The frame with predicted rings as level sets of MIDAS's R map."""
    import numpy as np
    from apexa_report import Plate, _mpl, _png, COPPER, TEAL, MUTED, INK
    img = np.asarray(arrays["image"], dtype=float)
    Rm = np.asarray(arrays["R_px"], dtype=float)
    mask = np.asarray(arrays.get("mask", np.zeros(img.shape, bool)), dtype=bool)
    rings = [float(r["R_pred_px"]) for r in geo.get("rings") or []]
    # Coincident hkl families give the same radius twice; contour levels must
    # be strictly increasing.
    levels = [float(v) for v in np.unique(np.round(rings, 6))]
    bcy, bcz = float(geo["BC_y"]), float(geo["BC_z"])
    nz, ny = img.shape

    shown = np.where(mask | ~np.isfinite(img), np.nan, img)
    fin = shown[np.isfinite(shown)]
    lo, hi = (np.percentile(fin, (1.0, 99.7)) if fin.size else (0.0, 1.0))
    disp = np.log1p(np.clip(shown, lo, max(hi, lo + 1.0)) - lo)

    plt = _mpl()
    fig, (ax, az) = plt.subplots(1, 2, figsize=(10.4, 5.4),
                                 gridspec_kw={"width_ratios": [1.0, 0.62]})
    ax.imshow(disp, cmap="cividis", origin="upper", interpolation="nearest",
              extent=(-0.5, ny - 0.5, nz - 0.5, -0.5))
    s = max(1, max(nz, ny) // 1024)
    X = np.arange(0, ny, s)
    Y = np.arange(0, nz, s)
    if rings:
        ax.contour(X, Y, Rm[::s, ::s], levels=levels, colors=COPPER,
                   linewidths=0.6)
    ax.plot([bcy], [bcz], marker="+", ms=14, mew=1.6, color=COPPER)
    ax.set_xlim(-0.5, ny - 0.5)
    ax.set_ylim(nz - 0.5, -0.5)
    ax.set_xlabel("column = Y pixel index  →")
    ax.set_ylabel("row = Z pixel index  ↓")
    ax.set_title(f"BC_y = {bcy:.2f} (column), BC_z = {bcz:.2f} (row)",
                 fontsize=9.5, color=INK, loc="left")

    # Zoom on a ring so sub-pixel agreement (or its absence) is visible.
    if rings:
        rk = levels[len(levels) // 2]
        m = 40
        cand = (np.abs(Rm - rk) < 0.5) & ~mask & np.isfinite(img)
        cand[:m, :] = cand[-m:, :] = False
        cand[:, :m] = cand[:, -m:] = False
        zz, yy = np.nonzero(cand)
        if zz.size:
            v = img[zz, yy]
            k = int(np.argsort(v)[int(0.9 * (v.size - 1))])
            z0, y0 = int(zz[k]), int(yy[k])
            z1, z2, y1, y2 = z0 - m, z0 + m, y0 - m, y0 + m
            sub = disp[z1:z2, y1:y2]
            az.imshow(sub, cmap="cividis", origin="upper", interpolation="nearest",
                      extent=(y1 - 0.5, y2 - 0.5, z2 - 0.5, z1 - 0.5))
            az.contour(np.arange(y1, y2), np.arange(z1, z2), Rm[z1:z2, y1:y2],
                       levels=levels, colors=COPPER, linewidths=0.9)
            az.set_title(f"zoom: {2 * m}×{2 * m} px at row {z0}, col {y0}",
                         fontsize=9, color=MUTED, loc="left")
            az.set_xlabel("column (Y)")
            az.set_ylabel("row (Z)")
    else:
        az.axis("off")
    fig.text(0.01, -0.02, _orientation_note(geo), fontsize=7.5, color=MUTED, ha="left")
    sub = ("predicted rings (copper) are level sets of MIDAS pixel_to_REta on the "
           "refined geometry — tilts, distortion, ImTransOpt included; log intensity")
    if caveat:
        sub += f" · {caveat}"
    return Plate(key="ring_overlay", title="Calibrant rings vs refined geometry",
                 subtitle=sub, png_b64=_png(fig))


def plate_ring_residual(geo: Dict[str, Any], auth: Optional[Dict[str, Any]], *,
                        caveat: str = ""):
    import numpy as np
    from apexa_report import Plate, _mpl, _png, TEAL, COPPER, MUTED
    rc = geo.get("ring_check") or {}
    per = {float(k): float(v) for k, v in (rc.get("per_ring_median_px") or {}).items()
           if _f(v) is not None}
    if not per:
        return None
    plt = _mpl()
    fig, ax = plt.subplots(figsize=(7.6, 2.8))
    t = sorted(per)
    ax.bar(range(len(t)), [per[k] for k in t], color=TEAL, width=0.7)
    ax.set_xticks(range(len(t)))
    ax.set_xticklabels([f"{k:.2f}°" for k in t], rotation=45, fontsize=7.5)
    ax.set_ylabel("|ΔR| median, px")
    ax.set_xlabel("ring 2θ")
    if auth and auth["kind"] == "px":
        ax.axhline(auth["value"], color=COPPER, lw=1.2, ls="--")
        ax.annotate(f"calibration's own {auth['label']} = {auth['value']:.3g} px",
                    (len(t) - 0.5, auth["value"]), ha="right", va="bottom",
                    fontsize=8, color=COPPER)
    ax.set_title(f"RECREATED by the report: median {rc.get('median_px', float('nan')):.3g} px, "
                 f"{rc.get('n_fits')}/{rc.get('n_cells_expected')} cells, "
                 f"verdict {rc.get('verdict')}", fontsize=9.5, loc="left", color=MUTED)
    sub = ("MIDAS ring_position_gate re-run on the refined geometry by the report — "
           "a recreated check, not the calibration's authoritative metric")
    if caveat:
        sub += f" · {caveat}"
    return Plate(key="ring_residual", title="Per-ring position residual (recreated)",
                 subtitle=sub, png_b64=_png(fig))


def plate_cake(cake: Dict[str, Any], ring_tth: Sequence[float] = (), *,
               wobble: Optional[Dict[str, Any]] = None, caveat: str = ""):
    import numpy as np
    from apexa_report import Plate, _mpl, _png, COPPER, MUTED
    tth, eta, I = cake["tth_deg"], cake["eta_deg"], cake["I"]
    fin = I[np.isfinite(I)]
    if fin.size == 0:
        return None
    lo, hi = np.percentile(fin, (1.0, 99.7))
    disp = np.log1p(np.clip(I, lo, max(hi, lo + 1.0)) - lo)
    plt = _mpl()
    fig, (ax, al) = plt.subplots(2, 1, figsize=(7.6, 6.0), sharex=True,
                                 gridspec_kw={"height_ratios": [2.2, 1.0]})
    ax.imshow(disp.T, cmap="cividis", origin="lower", aspect="auto",
              interpolation="nearest",
              extent=(float(tth[0]), float(tth[-1]), float(eta[0]), float(eta[-1])))
    ax.set_ylabel("η (deg)")
    prof = np.nanmean(I, axis=1)
    al.plot(tth, prof, color="#131619", lw=0.8)
    al.set_yscale("log")
    for t in ring_tth:
        if tth.min() < t < tth.max():
            al.axvline(t, color=COPPER, lw=0.6, alpha=0.8)
    al.set_xlabel("2θ (deg)")
    al.set_ylabel("η-mean intensity")
    if wobble and wobble.get("median_px") is not None:
        ax.set_title(f"ring wobble across η (recreated from the cake): median "
                     f"{wobble['median_px']:.3g} px", fontsize=9.5, loc="left",
                     color=MUTED)
    sub = ((cake.get("source") + "; ") if cake.get("source") else
           f"MIDAS integrator output {Path(cake['path']).name}, not re-integrated; ")
    sub += (
            "predicted ring 2θ ticked in copper; a correct geometry makes every ring a "
            "straight vertical line" if ring_tth
            else "no predicted ring list (MIDAS ring table unavailable)")
    if caveat:
        sub += f" · {caveat}"
    return Plate(key="cake", title="Cake (2θ–η) and lineout", subtitle=sub,
                 png_b64=_png(fig))


# ── orchestration ─────────────────────────────────────────────────────────────
def calibration_plates(manifest: Dict[str, Any], run_dir: str = "", *,
                       geometry: Optional[Callable[[Dict[str, Any], str], Dict[str, Any]]] = None):
    """Return ``(plates, findings, consistent)`` for a calibration manifest.

    ``consistent`` is False when any recreated check contradicted the
    authoritative one (the caller downgrades the verdict), else True/None.
    """
    from apexa_report import Finding
    import numpy as np
    plates: List[Any] = []
    finds: List[Finding] = []
    inp = _inputs(manifest)
    auth = authoritative_ring_check(manifest)
    consistent: Optional[bool] = None

    geo: Optional[Dict[str, Any]] = None
    recreated_cake: Optional[Dict[str, Any]] = None
    have = bool(inp["params"] and Path(str(inp["params"])).is_file()
                and inp["image"] and Path(str(inp["image"])).is_file())
    if have:
        with tempfile.TemporaryDirectory(prefix="apexa_report_geom_") as wd:
            g = (geometry or run_geometry)(manifest, wd)
            if g.get("status") == "success":
                try:
                    with np.load(g["arrays"]) as z:
                        arrays = {k: z[k] for k in z.files}
                except Exception as e:
                    g = {"status": "error", "error": f"could not load geometry arrays: {e}"}
                    arrays = None
            if g.get("status") == "success" and arrays is not None:
                geo = g
                chk = check_consistency(auth, geo)
                if chk["consistent"] is False:
                    consistent = False
                    finds.append(Finding(
                        title="Ring overlay inconsistent — not shown",
                        body=("A quantity the report recomputed disagrees with the "
                              "calibration's own ring check, so the overlay and "
                              "residual plates are withheld rather than presented as "
                              "evidence: " + chk["text"] + ". Investigate before "
                              "trusting either number; do not quote the recreated one "
                              "as the calibration's."),
                        severity="bad", tag="consistency"))
                else:
                    caveat = ("" if chk["consistent"] else
                              f"not cross-checked: {chk['text']}")
                    if chk["consistent"]:
                        consistent = True if consistent is None else consistent
                        finds.append(Finding(
                            title="Ring overlay cross-checked against the calibration",
                            body=(chk["text"] + ". The recreated value is the report's "
                                  "own re-measurement; the authoritative number is the "
                                  "calibration's."),
                            severity="solid", tag="consistency"))
                    else:
                        finds.append(Finding(
                            title="Ring overlay drawn but not cross-checked",
                            body=chk["text"] + ". Treat the overlay as illustration, "
                                               "not as evidence of fit quality.",
                            severity="warn", tag="consistency"))
                    plates.append(plate_ring_overlay(geo, arrays, caveat=caveat))
                    try:
                        recreated_cake = cake_from_arrays(arrays, geo)
                    except Exception:
                        recreated_cake = None
                    rp = plate_ring_residual(geo, auth, caveat=caveat)
                    if rp:
                        plates.append(rp)
            elif g.get("status") == "unavailable":
                finds.append(Finding(
                    title="Ring overlay not drawn — MIDAS geometry unavailable",
                    body=("The overlay must come from MIDAS's own forward model, and "
                          "no interpreter with midas-suite was found ("
                          + str(g.get("why", ""))[:400] + "). Set APEXA_MIDAS_BIN in "
                          "APEXA's .env. No approximate circles were drawn in its "
                          "place."),
                    severity="warn", tag="plates"))
            else:
                finds.append(Finding(
                    title="Ring overlay not drawn",
                    body=f"The MIDAS geometry step failed: {g.get('error', 'unknown error')}",
                    severity="warn", tag="plates"))
    elif inp["image"] and Path(str(inp["image"])).is_file():
        finds.append(Finding(
            title="Ring overlay not drawn — no refined parameter file",
            body="The manifest names no existing refined parameter file to take the "
                 "geometry from.", severity="roadmap", tag="plates"))

    # Cake: the integrator's own output, if the run left one.
    cpath = find_caked(run_dir) if run_dir else None
    cake = read_cake(cpath) if cpath is not None else None
    if cake is None and recreated_cake is not None:
        cake = recreated_cake
    if cake is not None:
        cname = Path(cake["path"]).name if cake.get("path") else "the refined geometry"
        if True:
            ring_tth = [float(r["two_theta_deg"]) for r in (geo or {}).get("rings") or []]
            wob = cake_wobble_px(cake, ring_tth)
            tol = cake_tolerance_px(auth, geo, cake)
            w = wob.get("median_px")
            if cake.get("source") and auth is not None and w is not None and w > tol:
                finds.append(Finding(
                    title="Rings not straight in the cake",
                    body=(f"Rings re-binned with the refined geometry wander {w:.3g} px across η; "
                          f"the calibration's own {auth['label']} implies at most {tol:.3g} px. "
                          "Weak or grainy rings make this centroid noisy; if the strong rings "
                          "bend, the geometry is wrong."),
                    severity="warn", tag="consistency"))
                cp = plate_cake(cake, ring_tth, wobble=wob, caveat="")
                if cp:
                    plates.append(cp)
            elif auth is not None and (w is None or w > tol):
                consistent = False
                finds.append(Finding(
                    title="Cake inconsistent — not shown",
                    body=(f"Rings in the integrator's cake wander {'n/a' if w is None else f'{w:.3g}'} px "
                          f"across η (recreated from {cname}); the calibration's "
                          f"own {auth['label']} = {auth['value']:.4g} "
                          f"{'px' if auth['kind'] == 'px' else 'µε'} implies at most "
                          f"{tol:.3g} px. The cake was probably integrated with a "
                          f"different geometry; it is withheld rather than shown as "
                          f"evidence."),
                    severity="bad", tag="consistency"))
            else:
                cav = "" if auth is not None else "not cross-checked: no authoritative ring check in the manifest"
                cp = plate_cake(cake, ring_tth, wobble=wob, caveat=cav)
                if cp:
                    plates.append(cp)
    return plates, finds, consistent
