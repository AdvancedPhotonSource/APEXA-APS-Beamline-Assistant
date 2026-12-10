"""Single-frame integration the way the MIDAS manual prescribes it.

Source of truth: ``manuals/calibrate-integrate/README.md`` §5 and
``HARD_RULES.md`` rule 3 (vendored under ``knowledge_base/capsules/``).

§5a  one file  → ``midas-integrate-v2 PARAMS --image F --mode subpixel -K 2
                  --device cpu --mask mask.tif --v1-out OUT``
§5b  one folder → ``midas-integrate-v2-batch PARAMS --image-glob G --mode subpixel
                  --mask mask.tif --out-dir OUT [--out-format …]``

* **The mask is not optional on a detector with gaps** (§5a): without it the
  Pilatus ``-1``/``-2`` and EIGER ``2**32-1`` sentinels enter the profile as
  counts (1775 of 1800 bins changed, by up to 25 %, on the reference frame).
  It is written from ``read_image(..., return_mask=True)`` (rule 3) plus every
  negative pixel (signed Pilatus frames, which ``read_image`` leaves unmasked), in RAW
  orientation: the v2 CLI reads image and mask raw and applies ImTransOpt in
  the geometry.
* **Output format.** ``csv`` (default) is §5a, which also writes the v1
  binaries (``lineout.bin``, ``lineout_simple_mean.bin``, ``Int2D.bin``).
  ``h5`` / ``h5-stacked`` / ``zarr`` / ``xye`` use the batch CLI's
  ``--out-format`` (``midas_integrate_v2/cli.py``; not yet in the manual).
  The batch CLI has **no** ``--dark``, and ``h5-stacked`` needs an HDF5/zarr
  frame source, so those combinations are refused rather than run differently.

Everything runs in the operator's MIDAS environment (``APEXA_MIDAS_BIN``), never
APEXA's own: the version APEXA bundles drifted (midas_integrate 0.4.2 vs 0.9.0
on copland, Dec 2026) and its CPU map build took an hour for one Pilatus frame.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

BATCH_FORMATS = ("h5", "h5-stacked", "zarr", "xye")
FORMATS = ("csv",) + BATCH_FORMATS

_MASK_SNIPPET = r"""
import json, sys
import numpy as np, tifffile
from midas_calibrate_v2.io.readers import read_image
img, mask = read_image(sys.argv[1], return_mask=True)
raw = read_image(sys.argv[1], bad_value=None)
# read_image flags dtype-max sentinels (EIGER) only for UNSIGNED frames; a signed
# frame (Pilatus int32: -1 gap, -2 overflow) is left to the "< 0" convention
# (readers.py _split_sentinel), so add it here or a Pilatus gets no mask at all.
mask = (np.zeros(raw.shape, bool) if mask is None else np.asarray(mask, bool)) | (raw < 0)
info = {"n_sentinel": int(mask.sum())}
gaps = json.loads(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else None
if gaps:
    # Module gaps from the cited detector preset. Some Pilatus TIFFs write the
    # gaps as 0, which no sentinel test can see (mostafaei_oct26: 532 of ~195k).
    def axis(n_panels, size, g, total):
        m = np.zeros(total, bool); pos = 0
        for i in range(n_panels):
            pos += size
            if i < n_panels - 1:
                w = g[i] if i < len(g) else 0
                m[pos:pos + w] = True; pos += w
        return m, pos
    nz, ny = raw.shape
    my, py = axis(gaps["NPanelsY"], gaps["PanelSizeY"], gaps["PanelGapsY"], ny)
    mz, pz = axis(gaps["NPanelsZ"], gaps["PanelSizeZ"], gaps["PanelGapsZ"], nz)
    if (py, pz) == (ny, nz):
        g = mz[:, None] | my[None, :]
        info["n_module_gap"] = int(g.sum())
        info["module_gap_zero_fraction"] = round(float((raw[g] == 0).mean()), 4)
        mask |= g
    else:
        info["module_gap_note"] = f"preset sums to {py}x{pz}, image is {ny}x{nz}; not applied"
n = int(mask.sum())
if n:
    tifffile.imwrite(sys.argv[2], mask.astype(np.uint8))
info.update({"n_masked": n, "n_pixels": int(mask.size), "shape": list(mask.shape)})
print(json.dumps(info))
"""


class V2Unavailable(RuntimeError):
    """The manual's integrator cannot run here; the caller may use another engine."""


class V2Refused(ValueError):
    """The request cannot be done the manual's way; nothing was run."""


def find_cli(name: str, search_path: str) -> Optional[str]:
    return shutil.which(name, path=search_path)


def _set_params(src: Path, dst: Path, overrides: dict) -> None:
    """Copy a v1 paramstest, replacing (or appending) the given keys."""
    lines = src.read_text().splitlines()
    done = set()
    out = []
    for line in lines:
        key = line.split()[0] if line.split() else ""
        if key in overrides:
            if key not in done:
                out.append(f"{key} {overrides[key]}")
                done.add(key)
            continue
        out.append(line)
    out += [f"{k} {v}" for k, v in overrides.items() if k not in done]
    dst.write_text("\n".join(out) + "\n")


def _params_mask(params: Path) -> Optional[Path]:
    for line in params.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "MaskFile":
            p = Path(parts[1])
            p = p if p.is_absolute() else params.parent / p
            return p if p.exists() else None
    return None


_PRESETS = Path(__file__).resolve().parent / "knowledge_base" / "data" / "detector_presets.json"


def module_gaps_for(params: Path) -> tuple:
    """(preset name, module_gaps) for the detector whose size the params state."""
    vals = {}
    for line in params.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("NrPixelsY", "NrPixelsZ", "NrPixels"):
            vals[parts[0]] = parts[1]
    try:
        ny = int(float(vals.get("NrPixelsY", vals.get("NrPixels", 0))))
        nz = int(float(vals.get("NrPixelsZ", vals.get("NrPixels", 0))))
        dets = json.loads(_PRESETS.read_text())["detectors"]
    except (ValueError, OSError, KeyError):
        return None, None
    for name, d in dets.items():
        if d.get("NrPixelsY") == ny and d.get("NrPixelsZ") == nz and d.get("module_gaps"):
            return name, d["module_gaps"]
    return None, None


def build_mask(image: Path, out: Path, *, python: str, env: dict, timeout: int = 300,
               module_gaps: Optional[dict] = None) -> dict:
    r = subprocess.run([python, "-c", _MASK_SNIPPET, str(image), str(out),
                        json.dumps(module_gaps) if module_gaps else ""],
                       capture_output=True, text=True, env=env, timeout=timeout)
    if r.returncode != 0:
        tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or ["no output"]
        raise V2Unavailable(f"could not build the detector mask with read_image: {tail[0]}")
    info = json.loads(r.stdout.strip().splitlines()[-1])
    info["mask_file"] = str(out) if info["n_masked"] else None
    return info


def plan(*, image: Path, params: Path, out_dir: Path, output_format: str,
         dark: Optional[Path], mask: Optional[Path], device: str,
         one_cli: str, batch_cli: Optional[str]) -> list:
    """The exact command the manual gives for this request."""
    fmt = output_format
    if fmt not in FORMATS:
        raise V2Refused(f"output_format must be one of {', '.join(FORMATS)}; got {fmt!r}")
    common = ["--mode", "subpixel", "-K", "2"] + (["--mask", str(mask)] if mask else [])
    if fmt == "csv":
        cmd = [one_cli, str(params), "--image", str(image), *common, "--device", device,
               "--v1-out", str(out_dir), "--out", str(out_dir / f"{image.name}.profile.csv")]
        if dark:
            cmd += ["--dark", str(dark)]
        return cmd
    if dark:
        raise V2Refused(
            f"output_format={fmt!r} uses midas-integrate-v2-batch, which has no --dark option, "
            "so the dark would silently not be subtracted. Use output_format='csv' "
            "(supports dark_file), or integrate without a dark deliberately.")
    if not batch_cli:
        raise V2Unavailable("midas-integrate-v2-batch is not in the configured MIDAS environment")
    is_h5 = image.suffix.lower() in (".h5", ".hdf5", ".hdf", ".nxs")
    if fmt == "h5-stacked" and not is_h5:
        raise V2Refused(
            "output_format='h5-stacked' needs an HDF5 (or zarr) frame stack as input "
            "(midas_integrate_v2/cli.py); for a TIFF use output_format='h5' "
            "(HDF5 stack of 1-D profiles) or 'zarr'.")
    src = (["--hdf5", str(image), "--hdf5-dataset", "exchange/data"] if is_h5
           else ["--image-glob", glob.escape(str(image))])
    return [batch_cli, str(params), *src, *common, "--out-dir", str(out_dir),
            "--out-format", fmt]


def run(*, image: Path, params: Path, out_dir: Path, output_format: str = "csv",
        dark: Optional[Path] = None, mask_file: Optional[str] = None,
        overrides: Optional[dict] = None, device: str = "cpu",
        search_path: str, python: Optional[str], env: dict,
        timeout: int = 1800) -> dict:
    one_cli = find_cli("midas-integrate-v2", search_path)
    if not one_cli:
        raise V2Unavailable("midas-integrate-v2 is not in the configured MIDAS environment "
                            "(set APEXA_MIDAS_BIN to a midas-suite env's bin/)")
    batch_cli = find_cli("midas-integrate-v2-batch", search_path)
    out_dir.mkdir(parents=True, exist_ok=True)

    run_params = params
    if overrides:
        run_params = out_dir / "apexa_integrate_params.txt"
        _set_params(params, run_params, overrides)

    mask_info: dict
    if mask_file and str(mask_file).lower() == "none":
        mask, mask_info = None, {"source": "none (explicitly disabled)"}
    elif mask_file:
        mask = Path(mask_file).expanduser()
        if not mask.exists():
            raise V2Refused(f"mask_file not found: {mask}")
        mask_info = {"source": "mask_file", "mask_file": str(mask)}
    elif _params_mask(params):
        mask = _params_mask(params)
        mask_info = {"source": "MaskFile in the parameter file", "mask_file": str(mask)}
    else:
        if not python:
            raise V2Unavailable("no MIDAS Python to build the detector mask with")
        preset, gaps = module_gaps_for(params)
        info = build_mask(image, out_dir / "apexa_mask.tif", python=python, env=env,
                          module_gaps=gaps)
        mask = Path(info["mask_file"]) if info["mask_file"] else None
        src = "read_image(return_mask=True) (HARD_RULES rule 3) + negative pixels"
        if preset and "n_module_gap" in info:
            src += f" + module gaps from preset {preset} (detector_presets.json)"
        mask_info = {"source": src, **info}
        frac = info.get("module_gap_zero_fraction")
        if frac is not None and frac < 0.9:
            mask_info["warning"] = (
                f"only {frac:.0%} of the {preset} gap pixels are 0 in this image; the "
                "preset layout may not match this detector's orientation. Check the mask.")

    cmd = plan(image=image, params=run_params, out_dir=out_dir, output_format=output_format,
               dark=dark, mask=mask, device=device, one_cli=one_cli, batch_cli=batch_cli)
    t0 = time.time()
    print("[v2] $ " + " ".join(cmd), flush=True)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise V2Unavailable(f"midas-integrate-v2 did not finish within {timeout} s")
    if r.returncode != 0:
        tail = (r.stderr or r.stdout).strip().splitlines()[-3:]
        raise V2Unavailable("midas-integrate-v2 failed: " + " | ".join(tail))
    new = sorted(str(p) for p in out_dir.iterdir()
                 if p.is_file() and p.stat().st_mtime >= t0 - 1
                 and p.name not in ("apexa_integrate_params.txt", "apexa_mask.tif"))
    if not new:
        raise V2Unavailable("midas-integrate-v2 exited 0 but wrote no output files")
    return {
        "tool": "midas_integrate_2d_to_1d", "status": "success",
        "engine": "midas-integrate-v2", "procedure": "MIDAS manual calibrate-integrate §5",
        "output_format": output_format, "command": cmd,
        "image_file": str(image), "calibration_file": str(params),
        "params_used": str(run_params), "mask": mask_info,
        "dark_subtracted": bool(dark), "result_folder": str(out_dir),
        "outputs": new, "stdout_tail": r.stdout.strip().splitlines()[-5:],
    }
