#!/usr/bin/env python3
"""
APEXA cuPhoton MCP Server — NVIDIA cuPhoton GPU-accelerated X-ray analysis
Wraps four cuPhoton capabilities for beamline data at APS 20-ID and similar:

  cuphoton_probe_hdf5     — schema detection, IPM pairs, load plan (pre-flight)
  cuphoton_dark_subtract  — GPU on/off pair reduction, beam-normalised ratio
  cuphoton_scan_roi       — GPU-scored ROI candidates (beam centre / peak region)
  cuphoton_xray_analysis  — full per-pixel phonon spectral maps (new science)
  cuphoton_gpu_profile    — Nsight Systems wrapper + parsed summary

RELATIONSHIP TO MIDAS
---------------------
cuPhoton and MIDAS answer different scientific questions from the same detector frames.
MIDAS → crystallographic reconstruction (grain orientations, strain tensors).
cuPhoton → time-resolved spectroscopy (phonon frequencies, amplitudes per pixel).
These tools ADD new science capabilities; they do not alter the MIDAS pipeline.

The highest-value integration: correlate cuPhoton's per-pixel ``amp_all.npy`` /
``freq_all.npy`` outputs with MIDAS FF-HEDM grain centroids (via
``compute_grain_stress`` / ``analyze_slip_systems``) for sub-grain strain
heterogeneity from phonon spectroscopy — a multi-scale observable neither tool
produces alone.

HDF5 SCHEMA (20-ID VarexE / Pilatus — verified on copland Dec 2026)
--------------------------------------------------------------------
  exchange/data        (N, Ny, Nx)  uint16  chunks=(1, Ny, Nx)  uncompressed
  exchange/data_dark   (1, Ny, Nx)  uint16
  exchange/data_white  (1, Ny, Nx)  uint16

Both VarexE (2880×2880) and Pilatus pg6 (1200×1920) match this schema exactly —
no conversion needed before passing to cuPhoton.

ROUTE-TO-NATIVE
---------------
cuPhoton requires CUDA 13 + Python 3.12–3.14 and is NOT part of APEXA's base .venv.
Like tomo (APEXA_TOMO_PYTHON) and synthesis (APEXA_SYNTH_PYTHON), this server routes
to a native cuPhoton env via APEXA_CUPHOTON_PYTHON. The runner (_cuphoton_runner.py)
executes there as a subprocess. With no env the tools return structured errors —
never crashes. Setup: docs/CUPHOTON_SETUP.md.

GPU PROFILING
-------------
cuphoton_gpu_profile wraps ``nsys profile`` (Nsight Systems) and parses the summary
so the agent can interpret bottlenecks without reading raw report files. It profiles
any APEXA shell command — not only cuPhoton calls — making it useful for benchmarking
the full pipeline (MIDAS integration, IndexerGPU, forward simulation).
"""
from typing import Any, Dict, List, Optional
import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from mcp.server.mcpserver import MCPServer

logging.getLogger("mcp").setLevel(logging.WARNING)
logger = logging.getLogger("cuphoton_server")

mcp = MCPServer("APEXA cuPhoton GPU Analysis")

# MCP SDK spawns servers with minimal env — config must come from .env, not shell exports.
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except Exception:
    pass

# ---------------------------------------------------------------------------
# Environment — route to the native cuPhoton interpreter
# ---------------------------------------------------------------------------

DEFAULT_CUPHOTON_PYTHON = os.environ.get(
    "APEXA_CUPHOTON_PYTHON",
    str(Path.home() / "miniconda3" / "envs" / "cuphoton" / "bin" / "python"))

_RUNNER = str(Path(__file__).resolve().parent / "_cuphoton_runner.py")

_ENV_PROBE_CACHE: Optional[str] = None  # None=unprobed, ""=ok, else error message


def _env_ok() -> Optional[str]:
    """Return actionable error string if the cuPhoton env is unavailable."""
    global _ENV_PROBE_CACHE
    py = Path(DEFAULT_CUPHOTON_PYTHON)
    if not py.exists():
        return (
            f"cuPhoton python not found at {py}. "
            "Set APEXA_CUPHOTON_PYTHON to a Python 3.12–3.14 env that has cuPhoton "
            "installed (pip install git+https://github.com/NVIDIA/cuPhoton.git[gpu]). "
            "CUDA 13-capable driver required. See docs/CUPHOTON_SETUP.md."
        )
    if _ENV_PROBE_CACHE is None:
        try:
            p = subprocess.run(
                [str(py), "-c", "import cuphoton; print('ok')"],
                capture_output=True, text=True, timeout=30)
            _ENV_PROBE_CACHE = "" if p.returncode == 0 else (
                "APEXA_CUPHOTON_PYTHON exists but cannot import cuphoton: "
                + (p.stderr or "").strip()[-400:]
                + " — is the [gpu] extra installed?")
        except Exception as e:
            _ENV_PROBE_CACHE = f"probe of APEXA_CUPHOTON_PYTHON failed: {e}"
    return _ENV_PROBE_CACHE or None


def _run_runner(subcmd: str, payload: Dict[str, Any],
                timeout: int = 1800) -> Dict[str, Any]:
    """Run ``_cuphoton_runner.py <subcmd> <json>`` in the cuPhoton env.

    The runner prints one JSON object on stdout (last ``{``-line wins).
    stderr is captured for diagnostics. Same contract as tomo/synthesis runners.
    """
    err = _env_ok()
    if err:
        return {"status": "error", "nothing_was_run": True, "error": err}
    try:
        p = subprocess.run(
            [DEFAULT_CUPHOTON_PYTHON, _RUNNER, subcmd, json.dumps(payload)],
            capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "error", "nothing_was_run": True,
                "error": f"cuPhoton runner timed out after {timeout}s."}
    except Exception as e:
        return {"status": "error", "nothing_was_run": True,
                "error": f"Failed to launch cuPhoton runner: {e}"}

    # Parse JSON from stdout — last brace-starting line wins
    result_line = ""
    for line in reversed(p.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            result_line = line
            break
    if result_line:
        try:
            result = json.loads(result_line)
        except json.JSONDecodeError:
            result = {"status": "error", "raw_stdout": p.stdout[-2000:]}
    else:
        result = {"status": "error",
                  "error": "cuPhoton runner produced no JSON output.",
                  "stdout": p.stdout[-1000:], "stderr": p.stderr[-1000:]}

    if p.returncode != 0 and "error" not in result:
        result["stderr"] = p.stderr[-500:]
    return result


def fmt(result: Dict[str, Any]) -> str:
    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# Tool 1: cuphoton_probe_hdf5
# ---------------------------------------------------------------------------

@mcp.tool()
async def cuphoton_probe_hdf5(
    h5_file: str,
    dark_file: str = "",
) -> str:
    """Pre-flight check for cuPhoton compatibility on a detector HDF5 file.

    Runs ``probe_hdf5_file`` + ``classify_hdf5_schema`` + ``detect_ipm_pairs``
    from ``cuphoton.xray.hdf5`` and returns the schema class, frame shape,
    chunk layout, compression codec, available IPM intensity-monitor pairs,
    and a go/no-go verdict for each cuPhoton tool.

    Use this BEFORE dispatching ``cuphoton_dark_subtract`` or
    ``cuphoton_xray_analysis`` to confirm the file matches the expected schema
    (``exchange/data``, uncompressed, single-frame chunks).

    Both APS 20-ID detectors are confirmed compatible:
      VarexE: (N, 2880, 2880) uint16, uncompressed, chunks=(1,2880,2880)
      Pilatus pg6: (N, 1200, 1920) uint16, uncompressed, chunks=(1,1200,1920)

    Args:
        h5_file: Path to the detector HDF5 file (.h5 or .vrx.h5).
        dark_file: Optional path to the dark/off-state HDF5 file.
                   When provided, checks pair compatibility for dark_subtract.
    """
    return fmt(_run_runner("probe", {"h5_file": h5_file, "dark_file": dark_file}))


# ---------------------------------------------------------------------------
# Tool 2: cuphoton_dark_subtract
# ---------------------------------------------------------------------------

@mcp.tool()
async def cuphoton_dark_subtract(
    on_file: str,
    off_file: str,
    output_dir: str,
    roi_lower: List[int] = None,
    roi_dim: List[int] = None,
    normalize_ipm: bool = True,
) -> str:
    """GPU-accelerated dark subtraction and beam normalisation via cuPhoton.

    Loads a matched on/off (sample/dark) HDF5 pair using
    ``load_hdf5_pair_trace``, applies GPU beam-intensity normalisation
    via IPM monitors (if available), and writes:
      - ``ratio_minus_one.npy``  — (on − off) / off per pixel or ROI
      - ``normalized_sum.npy``   — beam-corrected frame sum
      - ``probe_summary.json``   — schema, IPM pairs used, frame count

    This replaces CPU dark subtraction in ``midas_integrate_2d_to_1d`` for
    time-resolved / pump-probe scans. For standard HEDM scans (no on/off pair),
    use ``midas_integrate_2d_to_1d`` instead.

    For 20-ID VarexE files, ``on_file`` = sample scan (.vrx.h5),
    ``off_file`` = dark_before scan (.vrx.h5).

    Args:
        on_file:       Sample / laser-on HDF5 file path.
        off_file:      Dark / laser-off HDF5 file path.
        output_dir:    Directory to write output arrays and summary.
        roi_lower:     [x, y] pixel origin of ROI (default: full frame).
        roi_dim:       [width, height] of ROI in pixels (default: full frame).
        normalize_ipm: Apply IPM beam-intensity normalisation (default True).
    """
    payload = {
        "on_file": on_file,
        "off_file": off_file,
        "output_dir": output_dir,
        "roi_lower": roi_lower or [],
        "roi_dim": roi_dim or [],
        "normalize_ipm": normalize_ipm,
    }
    return fmt(_run_runner("dark_subtract", payload, timeout=600))


# ---------------------------------------------------------------------------
# Tool 3: cuphoton_scan_roi
# ---------------------------------------------------------------------------

@mcp.tool()
async def cuphoton_scan_roi(
    h5_file: str,
    n_candidates: int = 5,
    tile_size: int = 64,
) -> str:
    """GPU-scored ROI candidates — beam centre and peak region finding.

    Runs ``scan_roi_candidates`` from ``cuphoton.xray.hdf5`` to score
    detector tiles by signal strength, returning the top-N ROI candidates
    with their pixel coordinates, geometry, and quality metrics.

    Use this to:
      - Find the beam footprint before calibration
      - Identify high-signal regions for ``cuphoton_xray_analysis``
      - Cross-check ``estimate_parameters_from_image`` beam centre

    Args:
        h5_file:       Detector HDF5 file (.h5 or .vrx.h5).
        n_candidates:  Number of top ROI tiles to return (default 5).
        tile_size:     Tile size in pixels for the scoring grid (default 64).
    """
    payload = {
        "h5_file": h5_file,
        "n_candidates": n_candidates,
        "tile_size": tile_size,
    }
    return fmt(_run_runner("scan_roi", payload, timeout=300))


# ---------------------------------------------------------------------------
# Tool 4: cuphoton_xray_analysis
# ---------------------------------------------------------------------------

@mcp.tool()
async def cuphoton_xray_analysis(
    h5dir: str,
    on_file: str,
    off_file: str,
    output_dir: str,
    roi_lower: List[int] = None,
    roi_dim: List[int] = None,
    components: int = 6,
    fit_backend: str = "structured-gpu",
    grain_centroids_file: str = "",
) -> str:
    """Full GPU X-ray trace analysis — per-pixel phonon spectral maps.

    Runs ``build_detector_artifacts_cupy`` from ``cuphoton.xray.detector_artifacts``
    to extract per-pixel oscillatory modes from a pump/probe detector scan.

    Outputs written to ``output_dir``:
      - ``freq_all.npy``     — phonon frequencies per pixel (THz)
      - ``amp_all.npy``      — amplitudes per pixel
      - ``fft_all.npy``      — FFT spectra per pixel
      - ``fit_status.npy``   — per-pixel fit convergence
      - ``manifest.json``    — run metadata, timing, component count

    When ``grain_centroids_file`` is provided (a Grains.csv from FF-HEDM),
    the runner also computes per-grain phonon statistics by sampling
    ``amp_all.npy`` at each grain's detector-projected centroid — producing
    ``grain_phonon_stats.json`` for use with ``compute_grain_stress`` and
    ``analyze_slip_systems``.

    This is new science: sub-grain strain heterogeneity from phonon spectroscopy
    overlaid on crystallographic grain maps. Neither MIDAS nor any other APEXA
    tool produces this observable.

    Args:
        h5dir:               Directory containing the on/off HDF5 pair.
        on_file:             Filename of the sample / laser-on HDF5.
        off_file:            Filename of the dark / laser-off HDF5.
        output_dir:          Directory to write spectral maps and manifest.
        roi_lower:           [x, y] pixel origin of analysis ROI.
        roi_dim:             [width, height] of ROI in pixels.
        components:          Number of linear-prediction modes (default 6).
        fit_backend:         ``"structured-gpu"`` (default) or ``"native"`` (CPU).
        grain_centroids_file: Optional path to FF-HEDM Grains.csv for
                             per-grain phonon correlation.
    """
    payload = {
        "h5dir": h5dir,
        "on_file": on_file,
        "off_file": off_file,
        "output_dir": output_dir,
        "roi_lower": roi_lower or [],
        "roi_dim": roi_dim or [],
        "components": components,
        "fit_backend": fit_backend,
        "grain_centroids_file": grain_centroids_file,
    }
    return fmt(_run_runner("xray_analysis", payload, timeout=3600))


# ---------------------------------------------------------------------------
# Tool 5: cuphoton_gpu_profile
# ---------------------------------------------------------------------------

@mcp.tool()
async def cuphoton_gpu_profile(
    command: str,
    working_dir: str = "",
    output_dir: str = "",
    duration_seconds: int = 0,
    targets: List[str] = None,
) -> str:
    """Profile any APEXA pipeline command with NVIDIA Nsight Systems.

    Runs ``nsys profile`` on the given shell command and parses the summary
    into an agent-readable report: H→D transfer time, kernel time, top kernels
    by duration, memory bottlenecks, and a plain-language bottleneck diagnosis.

    Use this to:
      - Find whether a MIDAS step is compute- or memory-bandwidth-bound
      - Measure H→D transfer overhead in the integration pipeline
      - Benchmark IndexerGPU or FitPosOrStrainsGPU kernel utilisation
      - Validate GPU occupancy before/after an optimisation

    The report names the specific lever for the diagnosed bottleneck:
      - H→D dominates → switch to pinned memory / GPUDirect Storage
      - Kernel < 50% occupancy → check register pressure (--ptxas-options=-v)
      - Memory bandwidth bound → improve coalescing or increase arithmetic intensity

    ``nsys`` must be on PATH (Nsight Systems; part of CUDA toolkit ≥ 11.4).

    Args:
        command:          Full shell command to profile, e.g.
                          ``"python ff_MIDAS.py params.txt"``
        working_dir:      Working directory for the command (default: cwd).
        output_dir:       Where to write the .nsys-rep report file
                          (default: system temp dir, path returned in result).
        duration_seconds: Cap profiling after N seconds (0 = run to completion).
        targets:          Domains to trace, e.g. ``["cuda", "nvtx", "osrt"]``.
                          Default: ``["cuda", "nvtx"]``.
    """
    # nsys must be available on the host — check without the cuPhoton env
    nsys = shutil.which("nsys")
    if not nsys:
        return fmt({
            "status": "error",
            "nothing_was_run": True,
            "error": (
                "nsys (Nsight Systems) not found on PATH. Install via "
                "'apt install nsight-systems' or the CUDA toolkit. "
                "On copland: 'module load nsight-systems' or check "
                "/usr/local/cuda/bin/nsys."
            ),
        })

    out_dir = Path(output_dir) if output_dir else Path(tempfile.mkdtemp(prefix="apexa_nsys_"))
    out_dir.mkdir(parents=True, exist_ok=True)
    report_base = str(out_dir / "apexa_profile")

    trace_targets = targets or ["cuda", "nvtx"]
    nsys_cmd = [
        nsys, "profile",
        "--output", report_base,
        "--force-overwrite", "true",
        f"--trace={','.join(trace_targets)}",
        "--stats=true",
    ]
    if duration_seconds > 0:
        nsys_cmd += ["--duration", str(duration_seconds)]
    nsys_cmd += ["--", "bash", "-c", command]

    cwd = working_dir or None
    try:
        p = subprocess.run(
            nsys_cmd, capture_output=True, text=True,
            timeout=max(600, duration_seconds + 120), cwd=cwd)
    except subprocess.TimeoutExpired:
        return fmt({"status": "error", "nothing_was_run": False,
                    "error": "nsys profiling timed out."})
    except Exception as e:
        return fmt({"status": "error", "nothing_was_run": True,
                    "error": f"Failed to launch nsys: {e}"})

    # nsys --stats=true prints a summary to stderr; parse it
    summary = _parse_nsys_stats(p.stderr + p.stdout)
    report_file = report_base + ".nsys-rep"

    result = {
        "status": "success" if p.returncode == 0 else "warning",
        "report_file": report_file if Path(report_file).exists() else "",
        "command_profiled": command,
        "summary": summary,
        "diagnosis": _diagnose(summary),
        "nsys_returncode": p.returncode,
    }
    if p.returncode != 0:
        result["stderr_tail"] = (p.stderr or "")[-600:]
    return fmt(result)


def _parse_nsys_stats(text: str) -> Dict[str, Any]:
    """Extract key metrics from nsys --stats=true output."""
    summary: Dict[str, Any] = {
        "cuda_api_time_pct": {},
        "gpu_kernel_time_pct": {},
        "memcpy_h2d_pct": None,
        "memcpy_d2h_pct": None,
        "top_kernels": [],
    }
    lines = text.splitlines()
    section = None
    for line in lines:
        l = line.strip()
        if "CUDA API Statistics" in l:
            section = "api"
        elif "GPU Kernel Statistics" in l or "CUDA Kernel Statistics" in l:
            section = "kernel"
        elif "CUDA Memory Operation Statistics" in l or "Memory Operation" in l:
            section = "mem"
        elif not l or l.startswith("-"):
            continue
        elif section == "mem" and "%" in l:
            parts = l.split()
            if len(parts) >= 5:
                try:
                    pct = float(parts[0].rstrip("%"))
                    name = parts[-1]
                    if "HtoD" in name or "H2D" in name:
                        summary["memcpy_h2d_pct"] = pct
                    elif "DtoH" in name or "D2H" in name:
                        summary["memcpy_d2h_pct"] = pct
                except ValueError:
                    pass
        elif section == "kernel" and "%" in l:
            parts = l.split()
            if len(parts) >= 3:
                try:
                    pct = float(parts[0].rstrip("%"))
                    name = " ".join(parts[4:]) if len(parts) > 4 else parts[-1]
                    summary["top_kernels"].append({"pct": pct, "name": name})
                except ValueError:
                    pass
    summary["top_kernels"] = summary["top_kernels"][:8]
    return summary


def _diagnose(summary: Dict[str, Any]) -> str:
    """Plain-language bottleneck diagnosis from parsed nsys stats."""
    h2d = summary.get("memcpy_h2d_pct") or 0.0
    d2h = summary.get("memcpy_d2h_pct") or 0.0
    top = summary.get("top_kernels", [])

    lines = []
    if h2d > 40:
        lines.append(
            f"H→D transfer dominates ({h2d:.0f}% of GPU time). "
            "Fix: use pinned (page-locked) memory for the source buffer, "
            "or switch to GPUDirect Storage (kvikio) to bypass CPU staging entirely. "
            "Overlap transfers with compute using CUDA streams."
        )
    elif h2d > 15:
        lines.append(
            f"H→D transfer is significant ({h2d:.0f}%). "
            "Consider async cudaMemcpyAsync in a dedicated transfer stream."
        )
    if d2h > 20:
        lines.append(
            f"D→H transfer is high ({d2h:.0f}%). "
            "Ensure only final results are copied back, not intermediate arrays."
        )
    if top:
        top_pct = top[0]["pct"]
        top_name = top[0]["name"]
        if top_pct > 60:
            lines.append(
                f"Single kernel dominates ({top_pct:.0f}%: {top_name}). "
                "Profile with nsys compute to check occupancy and memory throughput. "
                "If memory-bandwidth bound: improve global memory coalescing or "
                "tile into shared memory. If compute bound: check register pressure."
            )
    if not lines:
        lines.append(
            "No dominant bottleneck detected from summary stats. "
            "Open the .nsys-rep file in Nsight Systems GUI for timeline detail."
        )
    return " ".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import asyncio
    mcp.run()
