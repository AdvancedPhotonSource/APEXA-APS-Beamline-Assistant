"""Report plates for a midas-integrate-v2 run folder (MIDAS manual §5 outputs).

Keyed on the folder's own files, like the NF provider: ``profiles.h5`` (batch
``--out-format h5``), ``*.profile.csv`` (one-shot), and ``apexa_mask.tif``.

2θ axis: MIDAS bins radius in the tilt- and distortion-corrected detector plane,
so 2θ = atan(R·px / Lsd) is exact, not a flat-detector approximation. Lsd and px
are read from the parameter file the run actually used
(``apexa_integrate_params.txt``, else the manifest's ``params_used``).
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Optional


def _params(run: Path) -> dict:
    cand = run / "apexa_integrate_params.txt"
    if not cand.exists():
        try:
            m = json.loads((run / "APEXA_integration.json").read_text())
            cand = Path(m.get("params_used") or "")
        except Exception:
            return {}
    out = {}
    try:
        for line in cand.read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] in ("Lsd", "px", "Wavelength"):
                out[parts[0]] = float(parts[1])
    except Exception:
        return {}
    return out


def _profile(run: Path):
    """(r_px, intensity, source name) from the run's own output, or None."""
    import numpy as np
    h5 = run / "profiles.h5"
    if h5.exists():
        import h5py
        with h5py.File(h5, "r") as f:
            r = np.asarray(f["entry/data/r_px"][()], float)
            prof = np.asarray(f["entry/data/profiles"][()], float)
        return r, (prof[0] if prof.ndim == 2 else prof), h5.name
    csvs = sorted(run.glob("*.profile.csv"))
    if csvs:
        a = np.loadtxt(csvs[0], delimiter=",", skiprows=1)
        return a[:, 0], a[:, 1], csvs[0].name
    return None


def integration_plates(run_dir: str):
    """(plates, findings, tiles, meta) for a v2 integration folder, else None."""
    run = Path(run_dir)
    got = _profile(run)
    if got is None:
        return None
    import numpy as np
    from apexa_report import Finding, Plate, Tile, _mpl, _png, MUTED

    r, y, src = got
    pr = _params(run)
    plt = _mpl()
    plates, finds, tiles = [], [], []

    fig, ax = plt.subplots(figsize=(8.0, 3.6))
    have_tth = pr.get("Lsd") and pr.get("px")
    x = (np.degrees(np.arctan(r * pr["px"] / pr["Lsd"])) if have_tth else r)
    ok = np.isfinite(y)
    ax.plot(x[ok], y[ok], lw=0.8, color="#0e7c86")
    ax.set_xlabel("2θ (deg)" if have_tth else "R (px)")
    ax.set_ylabel("intensity (counts)")
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    plates.append(Plate(
        key="profile", title="Integrated profile",
        subtitle=(f"{src} · 2θ = atan(R·px/Lsd), px {pr.get('px'):g} µm, "
                  f"Lsd {pr.get('Lsd', 0) / 1000:.3f} mm (MIDAS bins corrected R)"
                  if have_tth else f"{src} · radius in pixels (no Lsd/px found)"),
        png_b64=_png(fig)))
    tiles.append(Tile("Bins", f"{int(ok.sum()):,}", f"of {len(y):,} finite"))

    mask = run / "apexa_mask.tif"
    if mask.exists():
        import tifffile
        m = tifffile.imread(mask).astype(bool)
        step = max(1, max(m.shape) // 600)
        fig, ax = plt.subplots(figsize=(4.6, 5.2))
        ax.imshow(m[::step, ::step], cmap="Greys", interpolation="nearest")
        ax.set_xticks([]); ax.set_yticks([])
        frac = m.mean()
        plates.append(Plate(
            key="mask", title="Detector mask",
            subtitle=f"black = excluded · {int(m.sum()):,} px ({frac:.1%}) · raw orientation",
            png_b64=_png(fig)))
        tiles.append(Tile("Masked", f"{frac:.1%}", f"{int(m.sum()):,} px"))
        if frac < 0.001:
            finds.append(Finding(
                title="Mask excludes almost nothing",
                body=("Under 0.1 % of pixels are masked. On a tiled detector the module "
                      "gaps alone are several percent; check that gaps are not entering "
                      "the profile as zero counts."),
                severity="warn", tag="integration"))
    else:
        finds.append(Finding(
            title="No mask in this run folder",
            body=("The MIDAS manual (calibrate-integrate §5a) treats the mask as "
                  "mandatory on detectors with gaps."),
            severity="warn", tag="integration"))
    return plates, finds, tiles, {}
