"""Read-only Data Exchange inspection and a bounded native TomoPy recipe runner.

The beamline's maintained tomo_rec_h5.py supplies the reconstruction. This adapter
fixes the input/output boundary and records the actual recipe and artifacts. It
does not promote a successful calculation to physical validation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def inspect(path):
    import h5py
    import numpy as np

    path = Path(path).resolve(strict=True)
    arrays = {}
    with h5py.File(path, "r") as h:
        if "exchange" not in h:
            raise ValueError("No /exchange group; this adapter supports Data Exchange HDF5")
        for key, ds in h["exchange"].items():
            if not isinstance(ds, h5py.Dataset):
                continue
            item = dict(shape=list(ds.shape), dtype=str(ds.dtype))
            if ds.ndim == 3 and ds.size:
                # Bounded samples locate empty placeholder fields; not a full scan QC.
                sample = np.asarray(ds[0, ::max(1, ds.shape[1] // 64),
                                           ::max(1, ds.shape[2] // 64)])
                item.update(sample_min=float(sample.min()), sample_max=float(sample.max()),
                            sample_mean=float(sample.mean()), sample_finite=bool(np.isfinite(sample).all()),
                            sampling="first frame, at most about 64 x 64 detector samples")
            if key == "theta" and ds.ndim == 1:
                a = np.asarray(ds[:], dtype=float)
                delta = np.diff(a)
                item.update(first=float(a[0]) if len(a) else None,
                            last=float(a[-1]) if len(a) else None,
                            finite=bool(np.isfinite(a).all()),
                            strictly_monotonic=bool(len(a) > 1 and (np.all(delta > 0) or np.all(delta < 0))),
                            units=str(ds.attrs.get("units", "not recorded")))
            arrays["/exchange/" + key] = item
    return dict(status="success", file=str(path), bytes=path.stat().st_size,
                datasets=arrays, scientific_verdict="unassessed",
                note="An empty post-flat field is not a measured reference. Dataset roles and angle units must be checked against acquisition records.")


def make_recipe(config, source, output, info):
    """Keep one scan and only numerical settings; never inherit output paths."""
    allowed = {"roi", "rot_axis", "rot_angle", "post_recon_roi", "post_recon_rot",
               "norm_average", "ring_removal", "ring_removal_params", "algorithm",
               "theta_start", "theta_step", "pixel_size_um"}
    unsupported = set(config) - allowed - {
        "Notes", "path_input", "path_output", "prefix", "scno", "suffix",
        "focus_check_roi", "double_fov"}
    if unsupported:
        raise ValueError("Unsupported recipe fields: " + ", ".join(sorted(unsupported)))
    if config.get("double_fov", False):
        raise ValueError("This adapter currently supports centered, single-scan reconstruction")
    recipe = {k: v for k, v in config.items() if k in allowed}
    shape = info["datasets"]["/exchange/data"]["shape"]
    if len(shape) != 3:
        raise ValueError("Expected projection, row, column axes")
    roi = recipe.get("roi")
    if not isinstance(roi, list) or len(roi) != 4 or any(type(v) is not int for v in roi):
        raise ValueError("Explicit integer roi [x, y, width, height] is required")
    x, y, w, height = roi
    if x < 0 or y < 0 or min(w, height) < 1 or x + w > shape[2] or y + height > shape[1]:
        raise ValueError("ROI exceeds the source detector")
    center = recipe.get("rot_axis")
    if type(center) not in (float, int) or not math.isfinite(center) or not 0 <= w / 2 + center < w:
        raise ValueError("Explicit finite rot_axis offset from the cropped detector midpoint is required")
    for key in ("rot_angle", "post_recon_rot"):
        if not math.isfinite(float(recipe.get(key, 0))):
            raise ValueError("Nonfinite " + key)
    if float(recipe.get("rot_angle", 0)) != 0:
        raise ValueError("Nonzero detector roll needs a separately qualified resampling route")
    crop = recipe.get("post_recon_roi")
    if crop is not None:
        if (not isinstance(crop, list) or len(crop) != 4 or
                any(type(v) is not int for v in crop) or min(crop[:2]) < 0 or
                min(crop[2:]) < 1 or crop[0] + crop[2] > w or crop[1] + crop[3] > w):
            raise ValueError("Invalid post-reconstruction crop")
    theta = info["datasets"].get("/exchange/theta", {})
    if theta.get("shape") != [shape[0]] or not theta.get("finite") or not theta.get("strictly_monotonic"):
        raise ValueError("A finite, monotonic /exchange/theta matching the projections is required")
    for key in ("/exchange/data_white", "/exchange/data_dark"):
        ref = info["datasets"].get(key, {})
        if len(ref.get("shape", [])) != 3 or ref["shape"][0] < 1 or ref["shape"][1:] != shape[1:]:
            raise ValueError("Missing or incompatible reference " + key)
        if not ref.get("sample_finite"):
            raise ValueError("Nonfinite reference sample " + key)
    if info["datasets"]["/exchange/data_white"]["sample_max"] <= 0:
        raise ValueError("Selected white field is an empty placeholder")
    if recipe.get("algorithm", "gridrec") != "gridrec":
        raise ValueError("Only the qualified gridrec backend is supported by this adapter")
    recipe.setdefault("norm_average", "median")
    if recipe["norm_average"] not in ("mean", "median"):
        raise ValueError("norm_average must be mean or median")
    if recipe.get("pixel_size_um") is not None and (
            not math.isfinite(float(recipe["pixel_size_um"])) or float(recipe["pixel_size_um"]) <= 0):
        raise ValueError("Pixel size must be positive and finite when supplied")
    # Budget includes multiple projection buffers and reconstruction working copies.
    memory_gib = (shape[0] * height * w * 4 * 4 + height * w * w * 4 * 2) / 2**30
    if memory_gib > 32:
        raise ValueError(f"Estimated working memory {memory_gib:.1f} GiB exceeds 32 GiB; reduce ROI height")
    recipe.update(path_input=str(source.parent), path_output=str(output / "native") + "/",
                  prefix="apexa", prefix_rec="recon", scno=[0], suffix=".h5",
                  algorithm="gridrec", double_fov=False, recon_dtype="float32",
                  ds_data="/exchange/data", ds_bright="/exchange/data_white",
                  ds_dark="/exchange/data_dark", ds_theta="/exchange/theta")
    return recipe, memory_gib


def reconstruct(args):
    import numpy as np
    import tifffile
    import yaml

    source = Path(args.h5_file).resolve(strict=True)
    recipe_path = Path(args.recipe_file).resolve(strict=True)
    script = Path(os.environ["APEXA_TOMO_HDF5_SCRIPT"]).resolve(strict=True)
    output = Path(args.output_dir).expanduser().resolve()
    if output == source.parent or source.parent in output.parents:
        raise ValueError("Output must be outside the raw input directory")
    if output.exists():
        raise ValueError("Output directory already exists; previous results will not be overwritten")
    if not 1 <= args.n_cpus <= 16:
        raise ValueError("n_cpus must be between 1 and 16")
    info = inspect(source)
    configs = yaml.safe_load(recipe_path.read_text())
    selected = configs[args.recipe_key]
    recipe, memory = make_recipe(selected, source, output, info)
    output.mkdir(parents=True)
    resolved = output / "recipe.yaml"
    resolved.write_text(yaml.safe_dump({"apexa": recipe}, sort_keys=False))
    env = dict(os.environ, MPLBACKEND="Agg", PYTHONDONTWRITEBYTECODE="1",
               APEXA_TOMO_N_CPUS=str(args.n_cpus))
    for key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env[key] = str(args.n_cpus)
    if hasattr(os, "sched_getaffinity"):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:args.n_cpus])
    compatibility = Path(__file__).with_name("_tomo_native_compat.py")
    argv = [sys.executable, str(compatibility), str(script), str(resolved), "apexa", "full",
            "--file", str(source), "--no-plot", "--report"]
    started = time.time()
    before = (source.stat().st_size, source.stat().st_mtime_ns)
    record = dict(status="running", scientific_verdict="unassessed", backend="tomopy",
                  source=str(source), source_bytes=before[0], recipe=recipe,
                  recipe_sha256=sha256(resolved), native_script=str(script),
                  native_script_sha256=sha256(script), command=argv, n_cpus=args.n_cpus,
                  normalization_compatibility_sha256=sha256(compatibility),
                  working_memory_estimate_gib=memory, started_unix=started,
                  rotation_center_crop_px=recipe["roi"][2] / 2 + recipe["rot_axis"],
                  center_convention="cropped detector width / 2 + rot_axis",
                  pixel_size_um=recipe.get("pixel_size_um"),
                  physical_scale_validated=False, registration_validated=False)
    receipt = output / "execution.json"
    receipt.write_text(json.dumps(record, indent=2) + "\n")
    with (output / "native.log").open("x") as log:
        proc = subprocess.Popen(argv, cwd=output, env=env, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            code = proc.wait(timeout=2700)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            code = 124
    record.update(return_code=code, elapsed_s=time.time() - started)
    try:
        if code:
            raise ValueError(f"Native reconstruction exited {code}; inspect native.log")
        volumes = sorted((output / "native").rglob("recon*.tif*"))
        if len(volumes) != recipe["roi"][3]:
            raise ValueError(f"Expected {recipe['roi'][3]} slices, found {len(volumes)}")
        artifacts = []
        nonconstant = False
        crop = recipe.get("post_recon_roi")
        expected = [crop[3], crop[2]] if crop else [recipe["roi"][2]] * 2
        for path in volumes:
            a = tifffile.imread(path)
            if list(a.shape) != expected or not np.isfinite(a).all():
                raise ValueError("Unexpected shape or nonfinite values in " + path.name)
            nonconstant |= bool(np.ptp(a) > 0)
            artifacts.append(dict(path=str(path), sha256=sha256(path), shape=list(a.shape),
                                  dtype=str(a.dtype), min=float(a.min()), max=float(a.max())))
        if not nonconstant:
            raise ValueError("Reconstructed volume is constant")
        if before != (source.stat().st_size, source.stat().st_mtime_ns):
            raise ValueError("Source changed during reconstruction")
        record.update(status="success", slices=len(volumes), slice_shape=expected,
                      source_sha256=sha256(source), artifacts=artifacts,
                      reports=[str(p) for p in (output / "native").rglob("*.pdf")],
                      validation="Executed recipe, expected finite slices and hashes checked; image quality and physical interpretation require separate review")
    except Exception as exc:
        record.update(status="error", error=str(exc))
    receipt.write_text(json.dumps(record, indent=2) + "\n")
    summary = {k: v for k, v in record.items() if k not in ("artifacts", "command")}
    summary["execution_record"] = str(receipt)
    summary["native_log"] = str(output / "native.log")
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["inspect", "reconstruct"])
    p.add_argument("--h5-file", required=True)
    p.add_argument("--recipe-file")
    p.add_argument("--recipe-key")
    p.add_argument("--output-dir")
    p.add_argument("--n-cpus", type=int, default=8)
    a = p.parse_args()
    try:
        value = inspect(a.h5_file) if a.action == "inspect" else reconstruct(a)
    except Exception as exc:
        value = dict(status="error", error=f"{type(exc).__name__}: {exc}")
    print(json.dumps(value), flush=True)
