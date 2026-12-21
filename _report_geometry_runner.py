#!/usr/bin/env python3
"""MIDAS forward geometry for the calibration report plates, run as a subprocess.

Why this file exists: an agent once hand-wrote the plotting for a calibration
report. It put the beam centre at (BC_z, BC_y) instead of (BC_y, BC_z), drew
plain circles (no tilts, none of the 15 distortion terms), ignored ImTransOpt,
and then "recreated" a ±3 px ring residual that contradicted the calibration's
own 0.013 px ring check -- and the report shipped. Every one of those mistakes
is impossible if the plate is drawn from MIDAS's own forward model on the frame
MIDAS itself read, so that is all this runner does:

* reads the calibrant frame with ``midas_calibrate_v2.io.readers.read_image``
  and the SAME ``im_trans`` codes the calibration applied (once, at read time);
* builds an ``IntegrationSpec`` from the refined parameter file
  (``midas_integrate_v2.compat.from_v1.spec_from_v1_paramstest``) and evaluates
  ``pixel_to_REta_from_spec`` on the full pixel grid -- tilts, distortion,
  parallax, panels, residual map, exactly as the integrator will;
* MIDAS convention, stated because it is the bug: the array is
  ``image[row = Z, col = Y]``; ``BC_y`` is a COLUMN index, ``BC_z`` a ROW index;
* lists the calibrant rings with ``midas_hkls`` (as the calibration does);
* re-measures ring positions with MIDAS's independent
  ``ring_position_gate`` -- a RECREATED number the report must label as such
  and cross-check against the calibration's authoritative one.

Run under an interpreter that has midas-suite (``APEXA_MIDAS_BIN``'s python),
with a clean env (regime 3, same as ``_calibrate_runner.py``). Writes arrays to
``<out-dir>/geometry.npz`` and one JSON object on stdout; chatter to stderr.
"""
import argparse
import hashlib
import json
import math
import os
import sys
import warnings

_REAL_STDOUT = sys.stdout


def _output(data):
    json.dump(data, _REAL_STDOUT, indent=2, default=str)
    _REAL_STDOUT.write("\n")
    _REAL_STDOUT.flush()


def _fail(msg, **extra):
    _output({"status": "error", "error": msg, **extra})
    sys.exit(1)


def parse_codes(raw):
    """'2', '1 3', '[1, 3]' -> (2,) / (1, 3). Drops 0. Same rule as the calibration."""
    out = []
    for tok in str(raw or "").replace(",", " ").replace("[", " ").replace("]", " ").split():
        code = int(tok)
        if code == 0:
            continue
        if code not in (1, 2, 3):
            raise ValueError(f"ImTransOpt code {code} outside the valid set 0-3")
        out.append(code)
    return tuple(out)


def parse_phase(path):
    """SpaceGroup / LatticeConstant / Wavelength from a v1 parameter file.

    ``midas_integrate.params.parse_params`` does not keep the lattice, so it is
    read here -- first occurrence wins, matching the v1 readers.
    """
    out = {}
    with open(path) as fh:
        for line in fh:
            f = line.split("#", 1)[0].split()
            if not f:
                continue
            if f[0] == "SpaceGroup" and "sg" not in out and len(f) >= 2:
                out["sg"] = int(float(f[1]))
            elif f[0] == "LatticeConstant" and "lat" not in out and len(f) >= 7:
                out["lat"] = [float(x) for x in f[1:7]]
            elif f[0] == "Wavelength" and "wl" not in out and len(f) >= 2:
                out["wl"] = float(f[1])
    return out


def ring_table(sg, lat, wavelength_A, two_theta_max_deg=60.0):
    """Unique calibrant rings sorted by 2θ -- the calibration's own construction
    (``midas_calibrate_v2.seed.auto_seed._ring_table``), via midas_hkls."""
    from midas_hkls import SpaceGroup, Lattice, generate_hkls
    refs = generate_hkls(SpaceGroup.from_number(int(sg)),
                         Lattice(a=lat[0], b=lat[1], c=lat[2],
                                 alpha=lat[3], beta=lat[4], gamma=lat[5]),
                         wavelength_A=wavelength_A, two_theta_max_deg=two_theta_max_deg)
    seen = {}
    for r in refs:
        if r.ring_nr not in seen:
            seen[r.ring_nr] = r
    return [{"hkl": [int(r.h), int(r.k), int(r.l)], "d_A": float(r.d_spacing),
             "two_theta_deg": float(r.two_theta_deg)}
            for r in sorted(seen.values(), key=lambda r: r.two_theta_deg)]


def pixel_grid(nz, ny, torch):
    """(Y, Z) pixel-index grids, shape (NZ, NY): Y = COLUMN, Z = ROW.

    Isolated so the convention is testable on its own -- swapping these two is
    exactly the mistake this runner exists to prevent.
    """
    zs = torch.arange(nz, dtype=torch.float64)
    ys = torch.arange(ny, dtype=torch.float64)
    Z, Y = torch.meshgrid(zs, ys, indexing="ij")
    return Y, Z


def eval_geometry(spec, shape, pixel_to_REta_from_spec, torch):
    """Full-detector (R_px, eta_deg) from MIDAS's forward model."""
    nz, ny = shape
    Y, Z = pixel_grid(nz, ny, torch)
    with torch.no_grad():
        out = pixel_to_REta_from_spec(Y, Z, spec)
    return out.R_px.detach().cpu().numpy(), out.eta_deg.detach().cpu().numpy()


def main(argv=None):
    p = argparse.ArgumentParser(prog="_report_geometry_runner.py")
    p.add_argument("--params", required=True, help="refined v1 parameter file")
    p.add_argument("--image", required=True)
    p.add_argument("--dark", default="")
    p.add_argument("--dark-loc", default="",
                   help="dataset of the dark inside --dark (e.g. exchange/data_dark)")
    p.add_argument("--data-loc", default="exchange/data")
    p.add_argument("--skip-frame", type=int, default=0)
    p.add_argument("--frame-count", type=int, default=0)
    p.add_argument("--frame-reduce", default="mean")
    p.add_argument("--im-trans", default="", help="codes the calibration applied")
    p.add_argument("--expect-sha256", default="",
                   help="frame_selection.oriented_frame_sha256 from the manifest")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--no-ring-check", action="store_true")
    args = p.parse_args(argv)
    saved = sys.stdout
    sys.stdout = sys.stderr   # MIDAS prints progress; keep stdout for the JSON only
    try:
        return _run(args)
    finally:
        sys.stdout = saved


def _run(args):
    try:
        im_trans = parse_codes(args.im_trans)
    except ValueError as e:
        _fail(str(e))

    try:
        import numpy as np
        import torch
        from midas_calibrate_v2.io.readers import read_image
        from midas_integrate_v2.compat.from_v1 import spec_from_v1_paramstest
        from midas_integrate_v2.forward.pixels import pixel_to_REta_from_spec
    except Exception as e:
        _fail(f"MIDAS geometry is not importable in {sys.executable}: "
              f"{type(e).__name__}: {e}", midas_unavailable=True)

    versions = {}
    try:
        import importlib.metadata as md
        for dist in ("midas-calibrate-v2", "midas-integrate-v2", "midas-hkls"):
            try:
                versions[dist] = md.version(dist)
            except Exception:
                pass
    except Exception:
        pass

    notes = []
    # ---- the frame, exactly as the calibration read it ----------------------
    try:
        import inspect
        kw = {"data_loc": args.data_loc, "im_trans": im_trans}
        params = inspect.signature(read_image).parameters
        if "frame_reduce" in params:
            kw["frame_reduce"] = args.frame_reduce
        mask = None
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        try:
            from apexa_calibration_io import selected_source
            ctx = selected_source(args.image, data_loc=args.data_loc,
                                  skip_frame=args.skip_frame,
                                  frame_count=args.frame_count,
                                  frame_reduce=args.frame_reduce
                                  if args.frame_reduce in ("mean", "median") else "mean")
        except Exception:
            ctx = None
        if ctx is not None:
            with ctx as (source, skip, _sel):
                if "return_mask" in params:
                    img, mask = read_image(source, return_mask=True, skip_frame=skip, **kw)
                else:
                    img = read_image(source, skip_frame=skip, **kw)
        else:
            if "return_mask" in params:
                img, mask = read_image(args.image, return_mask=True,
                                       skip_frame=args.skip_frame, **kw)
            else:
                img = read_image(args.image, skip_frame=args.skip_frame, **kw)
    except Exception as e:
        _fail(f"could not read the calibrant frame: {type(e).__name__}: {e}")
    img = np.asarray(img, dtype=float)
    if img.ndim != 2:
        _fail(f"frame is not 2-D after reading: {img.shape}")
    sha = hashlib.sha256(img.tobytes(order="C")).hexdigest()
    frame_matches = (sha == args.expect_sha256) if args.expect_sha256 else None
    if frame_matches is False:
        notes.append("the frame read here does not hash to the calibration's "
                     "oriented_frame_sha256 — orientation or frame selection differs")
    if args.dark:
        try:
            if args.dark_loc:
                same = os.path.abspath(args.dark) == os.path.abspath(args.image)
                dark = np.asarray(read_image(args.dark, **dict(
                    kw, data_loc=args.dark_loc,
                    skip_frame=args.skip_frame if same else 0)), dtype=float)
                where = f"{args.dark_loc} inside {'the image file' if same else args.dark}"
            else:
                dark = np.asarray(read_image(args.dark, skip_frame=0, **kw), dtype=float)
                where = args.dark
            if dark.shape == img.shape and np.isfinite(dark).all():
                img = img - dark
                notes.append(f"dark subtracted ({where}), as in the calibration")
            else:
                notes.append("dark not subtracted (shape mismatch or non-finite)")
        except Exception as e:
            notes.append(f"dark not subtracted: {e}")
    else:
        notes.append("no dark subtracted (the calibration recorded none)")

    # ---- MIDAS forward geometry on the full grid ----------------------------
    try:
        spec = spec_from_v1_paramstest(args.params)
        nz, ny = img.shape
        if (int(spec.NrPixelsY), int(spec.NrPixelsZ)) != (ny, nz):
            notes.append(f"parameter file says {spec.NrPixelsY}x{spec.NrPixelsZ}, the "
                         f"oriented frame is {ny}x{nz}; using the frame")
            spec.NrPixelsY, spec.NrPixelsZ = ny, nz
        R_px, eta = eval_geometry(spec, img.shape, pixel_to_REta_from_spec, torch)
    except Exception as e:
        _fail(f"MIDAS forward geometry failed: {type(e).__name__}: {e}")

    f = lambda t: float(t.reshape(-1)[0]) if hasattr(t, "reshape") else float(t)
    Lsd, bcy, bcz = f(spec.Lsd), f(spec.BC_y), f(spec.BC_z)
    pxY = float(spec.pxY)
    pxZ = float(spec.pxZ) if float(spec.pxZ) > 0 else pxY
    px = 0.5 * (pxY + pxZ)

    # ---- calibrant rings ----------------------------------------------------
    rings = []
    phase = parse_phase(args.params)
    wl = phase.get("wl") or f(spec.Wavelength)
    try:
        if "sg" in phase and "lat" in phase and wl > 0:
            rmax = float(np.nanmax(R_px))
            for r in ring_table(phase["sg"], phase["lat"], wl):
                # R_ideal_px -- what the fit compares the corrected R against.
                rp = Lsd * math.tan(math.radians(r["two_theta_deg"])) / px
                if 0 < rp < rmax:
                    rings.append(dict(r, R_pred_px=rp))
        else:
            notes.append("no SpaceGroup/LatticeConstant/Wavelength in the parameter "
                         "file; predicted rings cannot be listed")
    except Exception as e:
        notes.append(f"ring list failed: {type(e).__name__}: {e}")

    # ---- recreated ring-position check (MIDAS's own independent gate) -------
    ring_check = None
    if rings and not args.no_ring_check:
        try:
            from midas_calibrate_v2.ring_position_gate import ring_position_gate
            tth = np.degrees(np.arctan(R_px * px / Lsd))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                g = ring_position_gate(img, tth, [r["two_theta_deg"] for r in rings],
                                       mask=mask)
            ring_check = {
                "source": "midas_calibrate_v2.ring_position_gate (recreated by the report)",
                "verdict": g.verdict, "median_px": g.median_px, "p95_px": g.p95_px,
                "max_px": g.max_px, "n_fits": g.n_fits,
                "n_cells_expected": g.n_cells_expected, "n_rings_used": g.n_rings_used,
                "scale": g.scale,
                "per_ring_median_px": {str(k): v for k, v in g.per_ring_median_px.items()},
                "reasons": list(g.reasons),
            }
        except Exception as e:
            notes.append(f"ring_position_gate unavailable: {type(e).__name__}: {e}")

    os.makedirs(args.out_dir, exist_ok=True)
    npz = os.path.join(args.out_dir, "geometry.npz")
    np.savez(npz, image=img.astype("float32"), R_px=R_px.astype("float32"),
             eta_deg=eta.astype("float32"),
             mask=(np.asarray(mask, dtype=bool) if mask is not None
                   else np.zeros(img.shape, dtype=bool)))
    _output({
        "status": "success",
        "arrays": npz,
        "shape": [int(nz), int(ny)],
        "convention": "image[row=Z, col=Y]; BC_y is a column index, BC_z a row index",
        "BC_y": bcy, "BC_z": bcz, "Lsd_um": Lsd, "px_um": px,
        "tx": f(spec.tx), "ty": f(spec.ty), "tz": f(spec.tz),
        "wavelength_A": wl,
        "im_trans_applied": list(im_trans),
        "frame_sha256": sha, "frame_matches_calibration": frame_matches,
        "rings": rings, "ring_check": ring_check,
        "versions": versions, "interpreter": sys.executable, "notes": notes,
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
