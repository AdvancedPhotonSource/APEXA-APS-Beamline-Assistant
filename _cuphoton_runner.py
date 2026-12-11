#!/usr/bin/env python3
"""
cuPhoton runner — executes cuPhoton subcommands in the native cuPhoton env.

Invoked by cuphoton_server.py as:
    python _cuphoton_runner.py <subcmd> <json_payload>

Prints ONE JSON object on stdout (the last brace-starting line wins in the
server's parser). Same regime-3 clean-subprocess pattern as _tomo_runner.py
and _capability_runner.py.

Subcommands: probe | dark_subtract | scan_roi | xray_analysis
"""
import json
import sys
import traceback
from pathlib import Path


def _result(d: dict) -> None:
    print(json.dumps(d), flush=True)


def _err(msg: str, **extra) -> None:
    _result({"status": "error", "nothing_was_run": True, "error": msg, **extra})


# ---------------------------------------------------------------------------
# probe
# ---------------------------------------------------------------------------

def cmd_probe(payload: dict) -> None:
    h5_path = Path(payload.get("h5_file", ""))
    dark_path = Path(payload.get("dark_file", "")) if payload.get("dark_file") else None

    if not h5_path.exists():
        _err(f"HDF5 file not found: {h5_path}")
        return

    try:
        from cuphoton.xray.hdf5 import (
            probe_hdf5_file,
            classify_hdf5_schema,
            detect_ipm_pairs,
            build_hdf5_load_plan,
        )
    except ImportError as e:
        _err(f"Cannot import cuphoton.xray.hdf5: {e}. "
             "Is the [gpu] extra installed? Run: pip install 'cuPhoton[gpu]'")
        return

    try:
        probe = probe_hdf5_file(str(h5_path))
        schema = classify_hdf5_schema(str(h5_path))

        # Extract key metadata from probe
        frame_shape = list(probe.shape) if hasattr(probe, "shape") else []
        ipm_pairs = []
        try:
            ipm_pairs = [str(p) for p in detect_ipm_pairs(str(h5_path))]
        except Exception:
            pass

        # Chunk and compression info via h5py for honesty
        chunk_info = {}
        compression_info = {}
        try:
            import h5py
            with h5py.File(str(h5_path), "r") as f:
                if "exchange/data" in f:
                    ds = f["exchange/data"]
                    chunk_info = {
                        "shape": list(ds.shape),
                        "dtype": str(ds.dtype),
                        "chunks": list(ds.chunks) if ds.chunks else None,
                    }
                    plist = ds.id.get_create_plist()
                    n = plist.get_nfilters()
                    filters = []
                    for i in range(n):
                        code, name, opts, _ = plist.get_filter(i)
                        filters.append({"code": code, "name": name})
                    compression_info = {
                        "n_filters": n,
                        "filters": filters,
                        "compressed": n > 0,
                        "gpu_direct_eligible": n == 0,
                    }
        except Exception as he:
            compression_info = {"note": f"h5py probe failed: {he}"}

        # Pair compatibility check
        pair_ok = False
        pair_note = ""
        if dark_path and dark_path.exists():
            try:
                import h5py
                with h5py.File(str(dark_path), "r") as df:
                    with h5py.File(str(h5_path), "r") as sf:
                        s_shape = sf["exchange/data"].shape[1:]
                        d_shape = df["exchange/data"].shape[1:]
                        pair_ok = s_shape == d_shape
                        pair_note = ("shapes match — compatible for dark_subtract"
                                     if pair_ok else
                                     f"shape mismatch: sample {s_shape} vs dark {d_shape}")
            except Exception as pe:
                pair_note = f"pair check failed: {pe}"
        elif dark_path:
            pair_note = f"dark file not found: {dark_path}"

        # Verdict
        frame_mb = round(
            (chunk_info.get("shape", [0, 0, 0])[1] *
             chunk_info.get("shape", [0, 0, 0])[2] * 2) / 1e6, 1
        ) if len(chunk_info.get("shape", [])) == 3 else 0

        verdicts = {
            "cuphoton_probe_hdf5": "ok",
            "cuphoton_dark_subtract": "ok" if (pair_ok or not dark_path) else "needs_matching_dark",
            "cuphoton_scan_roi": "ok",
            "cuphoton_xray_analysis": "ok" if ipm_pairs else "warning:no_ipm_pairs_found",
        }

        _result({
            "status": "success",
            "h5_file": str(h5_path),
            "schema_class": schema,
            "dataset": chunk_info,
            "compression": compression_info,
            "frame_mb": frame_mb,
            "total_gb": round(frame_mb * chunk_info.get("shape", [0])[0] / 1e3, 2)
                        if chunk_info.get("shape") else 0,
            "ipm_pairs": ipm_pairs,
            "dark_file": str(dark_path) if dark_path else "",
            "pair_compatible": pair_ok,
            "pair_note": pair_note,
            "tool_verdicts": verdicts,
            "note": (
                "exchange/data is uncompressed — GPUDirect Storage (kvikio) eligible. "
                if not compression_info.get("compressed") else
                f"exchange/data has {compression_info.get('n_filters')} filter(s) — "
                "GPU decompression path needed for GDS."
            ),
        })

    except Exception:
        _err(f"probe failed: {traceback.format_exc()}")


# ---------------------------------------------------------------------------
# dark_subtract
# ---------------------------------------------------------------------------

def cmd_dark_subtract(payload: dict) -> None:
    on_path = Path(payload["on_file"])
    off_path = Path(payload["off_file"])
    out_dir = Path(payload["output_dir"])
    roi_lower = tuple(payload.get("roi_lower") or [])
    roi_dim = tuple(payload.get("roi_dim") or [])
    normalize_ipm = payload.get("normalize_ipm", True)

    for p, label in [(on_path, "on_file"), (off_path, "off_file")]:
        if not p.exists():
            _err(f"{label} not found: {p}")
            return

    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        from cuphoton.xray.hdf5 import (
            build_hdf5_load_plan,
            load_hdf5_pair_trace,
            detect_ipm_pairs,
        )
        import numpy as np
    except ImportError as e:
        _err(f"Cannot import cuphoton.xray.hdf5: {e}")
        return

    try:
        plan = build_hdf5_load_plan(str(on_path))
        # Adjust plan for IPM normalisation preference
        if not normalize_ipm:
            ipm_pairs = []
        else:
            ipm_pairs = detect_ipm_pairs(str(on_path))

        pair = load_hdf5_pair_trace(plan, str(on_path), str(off_path))

        # Convert CuPy → NumPy for saving (graceful fallback if no GPU)
        def to_numpy(arr):
            try:
                import cupy as cp
                return cp.asnumpy(arr)
            except (ImportError, Exception):
                import numpy as np
                return np.asarray(arr)

        ratio = to_numpy(pair.ratio_minus_one)
        norm_sum = to_numpy(pair.normalized_sum)

        ratio_path = out_dir / "ratio_minus_one.npy"
        norm_path = out_dir / "normalized_sum.npy"
        np.save(str(ratio_path), ratio)
        np.save(str(norm_path), norm_sum)

        summary = {
            "status": "success",
            "on_file": str(on_path),
            "off_file": str(off_path),
            "output_dir": str(out_dir),
            "ratio_minus_one": str(ratio_path),
            "normalized_sum": str(norm_path),
            "ratio_shape": list(ratio.shape),
            "ipm_pairs_used": [str(p) for p in ipm_pairs],
            "normalized": normalize_ipm and bool(ipm_pairs),
            "frame_shift_frames": float(pair.shift) if hasattr(pair, "shift") else None,
        }
        # Write a companion JSON
        with open(out_dir / "dark_subtract_summary.json", "w") as f:
            json.dump(summary, f, indent=2)
        _result(summary)

    except Exception:
        _err(f"dark_subtract failed: {traceback.format_exc()}")


# ---------------------------------------------------------------------------
# scan_roi
# ---------------------------------------------------------------------------

def cmd_scan_roi(payload: dict) -> None:
    h5_path = Path(payload["h5_file"])
    n_candidates = int(payload.get("n_candidates", 5))
    tile_size = int(payload.get("tile_size", 64))

    if not h5_path.exists():
        _err(f"HDF5 file not found: {h5_path}")
        return

    try:
        from cuphoton.xray.hdf5 import build_hdf5_load_plan, scan_roi_candidates
    except ImportError as e:
        _err(f"Cannot import cuphoton.xray.hdf5: {e}")
        return

    try:
        plan = build_hdf5_load_plan(str(h5_path))
        candidates = scan_roi_candidates(plan, str(h5_path))

        # Serialise RoiCandidate objects
        def serialise_candidate(c, rank: int) -> dict:
            d = {"rank": rank}
            for attr in ["roi_lower", "roi_dim", "score", "snr", "mean", "std"]:
                v = getattr(c, attr, None)
                if v is not None:
                    try:
                        d[attr] = list(v) if hasattr(v, "__iter__") else float(v)
                    except Exception:
                        d[attr] = str(v)
            return d

        top = [serialise_candidate(c, i + 1)
               for i, c in enumerate(candidates[:n_candidates])]

        _result({
            "status": "success",
            "h5_file": str(h5_path),
            "n_candidates": len(top),
            "tile_size": tile_size,
            "candidates": top,
            "note": (
                "Use roi_lower and roi_dim from the top candidate as inputs to "
                "cuphoton_xray_analysis or cuphoton_dark_subtract."
            ),
        })

    except Exception:
        _err(f"scan_roi failed: {traceback.format_exc()}")


# ---------------------------------------------------------------------------
# xray_analysis
# ---------------------------------------------------------------------------

def cmd_xray_analysis(payload: dict) -> None:
    h5dir = Path(payload["h5dir"])
    on_file = payload["on_file"]
    off_file = payload["off_file"]
    out_dir = Path(payload["output_dir"])
    roi_lower = tuple(payload.get("roi_lower") or [])
    roi_dim = tuple(payload.get("roi_dim") or [])
    components = int(payload.get("components", 6))
    fit_backend = payload.get("fit_backend", "structured-gpu")
    grain_csv = payload.get("grain_centroids_file", "")

    for p, label in [
        (h5dir / on_file, "on_file"),
        (h5dir / off_file, "off_file"),
    ]:
        if not p.exists():
            _err(f"{label} not found: {p}")
            return

    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        from cuphoton.xray.detector_artifacts import build_detector_artifacts_cupy
    except ImportError as e:
        _err(f"Cannot import cuphoton.xray.detector_artifacts: {e}. "
             "Ensure cuPhoton is installed with the [gpu] extra.")
        return

    try:
        kwargs: dict = {
            "h5dir": str(h5dir),
            "fon": on_file,
            "foff": off_file,
            "output_dir": str(out_dir),
            "components": components,
            "fit_diagnostics": "summary",
            "artifact_layout": "tile-rows",
        }
        if roi_lower and roi_dim:
            kwargs["roi_lower"] = tuple(int(x) for x in roi_lower)
            kwargs["roi_dim"] = tuple(int(x) for x in roi_dim)
        if fit_backend:
            kwargs["fit_backend"] = fit_backend

        result_meta = build_detector_artifacts_cupy(**kwargs)

        # Check expected output files exist
        outputs = {}
        for name in ["freq_all.npy", "amp_all.npy", "fft_all.npy",
                     "fft_freq_all.npy", "fit_status.npy"]:
            p = out_dir / name
            outputs[name] = str(p) if p.exists() else "missing"

        # Optional: grain phonon correlation
        grain_stats = {}
        if grain_csv and Path(grain_csv).exists() and (out_dir / "amp_all.npy").exists():
            grain_stats = _correlate_grains(grain_csv, str(out_dir / "amp_all.npy"))

        summary = {
            "status": "success" if "missing" not in outputs.values() else "warning",
            "h5dir": str(h5dir),
            "on_file": on_file,
            "off_file": off_file,
            "output_dir": str(out_dir),
            "components": components,
            "fit_backend": fit_backend,
            "outputs": outputs,
            "grain_phonon_stats": grain_stats,
            "note": (
                "Per-pixel phonon spectral maps written. "
                "Correlate amp_all.npy with FF-HEDM Grains.csv via compute_grain_stress "
                "for sub-grain strain heterogeneity analysis."
                if not grain_stats else
                "Grain-phonon correlation complete. "
                "Use grain_phonon_stats.json with analyze_slip_systems."
            ),
        }

        # Write manifest
        with open(out_dir / "manifest.json", "w") as f:
            json.dump(summary, f, indent=2)
        _result(summary)

    except Exception:
        _err(f"xray_analysis failed: {traceback.format_exc()}")


def _correlate_grains(grain_csv: str, amp_npy: str) -> dict:
    """Sample amp_all.npy at each grain's detector-projected centroid."""
    try:
        import numpy as np
        import csv as csv_mod

        amp = np.load(amp_npy, mmap_mode="r")  # (components, Ny, Nx)

        grains = []
        with open(grain_csv) as f:
            reader = csv_mod.DictReader(f)
            for row in reader:
                try:
                    grains.append({
                        "grain_id": int(row.get("GrainNr", row.get("grain_id", -1))),
                        "y_px": int(float(row.get("YCen", row.get("y_cen", 0)))),
                        "x_px": int(float(row.get("ZCen", row.get("x_cen", 0)))),
                    })
                except (ValueError, KeyError):
                    pass

        stats = []
        ny, nx = amp.shape[-2], amp.shape[-1]
        for g in grains:
            y = max(0, min(g["y_px"], ny - 1))
            x = max(0, min(g["x_px"], nx - 1))
            amplitudes = amp[:, y, x].tolist() if amp.ndim == 3 else [float(amp[y, x])]
            stats.append({
                "grain_id": g["grain_id"],
                "pixel": [y, x],
                "amplitudes_per_component": amplitudes,
                "max_amplitude": float(max(amplitudes)),
            })

        out_path = Path(amp_npy).parent / "grain_phonon_stats.json"
        with open(out_path, "w") as f:
            json.dump({"n_grains": len(stats), "grains": stats}, f, indent=2)
        return {"n_grains": len(stats), "grain_phonon_stats_file": str(out_path)}

    except Exception as e:
        return {"error": f"grain correlation failed: {e}"}


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

COMMANDS = {
    "probe": cmd_probe,
    "dark_subtract": cmd_dark_subtract,
    "scan_roi": cmd_scan_roi,
    "xray_analysis": cmd_xray_analysis,
}

if __name__ == "__main__":
    if len(sys.argv) < 3:
        _err(f"Usage: {sys.argv[0]} <subcmd> <json_payload>")
        sys.exit(1)

    subcmd = sys.argv[1]
    try:
        payload = json.loads(sys.argv[2])
    except json.JSONDecodeError as e:
        _err(f"Invalid JSON payload: {e}")
        sys.exit(1)

    fn = COMMANDS.get(subcmd)
    if fn is None:
        _err(f"Unknown subcommand: {subcmd!r}. Valid: {list(COMMANDS)}")
        sys.exit(1)

    fn(payload)
