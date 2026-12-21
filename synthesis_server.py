#!/usr/bin/env python3
"""
APEXA In-situ Synthesis MCP Server — batch XRD analysis of thermal synthesis series
Phase evolution vs temperature for in-situ solid-state synthesis (e.g. Na-ion cathode
Na–Fe–P–O: NFPP / Na2FeP2O7 / NaFePO4), APS EDXRD, BNL and Rigaku lab data.

WHOSE METHODS
-------------
The analysis methods are I. A. Shkrob's (ANL CSE). His multiphase engine
(`XRD_gemmi.Gemmi`: gemmi structure factors + lmfit, global T-quadratic lattice model,
per-scan NNLS scales) is imported **unmodified** from `APEXA_SYNTH_CODE` — it is not
vendored, because it is unreleased. The pieces of his other modules that cannot be
imported headless (they build `tk.Tk()` and pull GSAS-II at import) are re-implemented
in `_synthesis_runner.py`, each cited to its source line; the next-ΔT recommender port
reproduces his own `SVD_control_table` output exactly.

WHY A SEPARATE SERVER (and not gsas2_server)
--------------------------------------------
He moved off GSAS-II for everything but indexing because it was a black box he could
not see into during automated processing. So this server's contract is transparency:
every fit returns its per-scan residuals, which parameters ended on a bound, which
lattices were frozen by constraints and which phases fell to zero — not just fractions.
And it works on **batches** (a whole temperature series per call), never pattern by
pattern.

ROUTE-TO-NATIVE
---------------
Like tomo (`APEXA_TOMO_PYTHON`) and GSAS-II (`APEXA_GSASII_PYTHON`), the heavy stack
lives in its own interpreter, `APEXA_SYNTH_PYTHON` (Python 3.12: gemmi, lmfit,
numpy>=2, h5py, pandas+tables, deap). Nothing enters APEXA's base `.venv`. Absent env →
structured error, never a crash. Setup: docs/INSTALL.md#optional-runtimes.

NOTHING IS ACTUATED. `synth_recommend_step` is advisory; APEXA has no furnace or gas
channel.
"""
from typing import Any, Dict, List, Optional
import asyncio
import json
import logging
import os
import subprocess
from pathlib import Path

from mcp.server.mcpserver import MCPServer  # mcp>=2: FastMCP was renamed

logging.getLogger("mcp").setLevel(logging.WARNING)
logger = logging.getLogger("synthesis_server")

mcp = MCPServer("APEXA In-situ Synthesis XRD")

# The APEXA client spawns servers with the MCP SDK's default environment (HOME, PATH,
# USER, ... only), so APEXA_* variables exported in the operator's shell never arrive.
# Configuration therefore comes from .env, as for the MIDAS server; existing variables
# still win (load_dotenv does not override).
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except Exception:  # noqa: BLE001 — absent python-dotenv: env vars or defaults only
    pass

import apexa_data_guard as _data_guard  # raw-data write guard (never write into data/)

DEFAULT_SYNTH_PYTHON = os.environ.get(
    "APEXA_SYNTH_PYTHON", str(Path.home() / ".apexa" / "envs" / "synth" / "bin" / "python"))
SYNTH_CODE = os.environ.get("APEXA_SYNTH_CODE", "")

_RUNNER = str(Path(__file__).resolve().parent / "_synthesis_runner.py")
_ENV_PROBE_CACHE: Optional[str] = None


def format_result(result: dict) -> str:
    return json.dumps(result, indent=2)


def _env_ok(need_engine: bool = False) -> Optional[str]:
    """Actionable error string if the synthesis env cannot run, else None.

    `need_engine` additionally requires his XRD_gemmi.py (only synth_fit_series uses
    it; inspect / pca / recommend / kinetics are APEXA code and run without it).
    """
    global _ENV_PROBE_CACHE
    py = Path(DEFAULT_SYNTH_PYTHON)
    if not py.exists():
        return (f"Synthesis python not found at {py}. Set APEXA_SYNTH_PYTHON to a Python "
                "3.12 env with gemmi, lmfit, numpy>=2, h5py, pandas, tables, deap. "
                "See docs/INSTALL.md#optional-runtimes.")
    if _ENV_PROBE_CACHE is None:
        try:
            p = subprocess.run(
                [str(py), "-I", "-c", "import numpy, h5py, pandas, tables, scipy, gemmi, lmfit; print('ok')"],
                capture_output=True, text=True, timeout=60)
            _ENV_PROBE_CACHE = "" if p.returncode == 0 else (
                "APEXA_SYNTH_PYTHON cannot import its stack: " + (p.stderr or "").strip()[-400:])
        except Exception as e:  # noqa: BLE001
            _ENV_PROBE_CACHE = f"probe of APEXA_SYNTH_PYTHON failed: {e}"
    if _ENV_PROBE_CACHE:
        return _ENV_PROBE_CACHE
    if need_engine and not (SYNTH_CODE and (Path(SYNTH_CODE) / "XRD_gemmi.py").is_file()):
        return ("APEXA_SYNTH_CODE must point at the directory containing the collaborator's "
                f"XRD_gemmi.py (currently {SYNTH_CODE or 'unset'}). The multiphase fit uses his "
                "engine unmodified and it is not shipped with APEXA.")
    return None


def _run_runner(subcmd: str, args: List[str], timeout: int = 600,
                need_engine: bool = False) -> Dict[str, Any]:
    """Run `_synthesis_runner.py <subcmd>` on the synthesis interpreter; parse the
    last `{` line of stdout (same contract as tomo_server._run_runner)."""
    err = _env_ok(need_engine)
    if err:
        return {"status": "error", "error": err}
    # Never write synthesis output into the raw-data tree. If an explicit --output-dir
    # resolves inside the protected data store, refuse before spawning the runner.
    if "--output-dir" in args:
        _od = args[args.index("--output-dir") + 1] if args.index("--output-dir") + 1 < len(args) else ""
        _refuse = _data_guard.check_write_target(
            Path(_od).expanduser(), what=f"run synthesis {subcmd} writing to") if _od else None
        if _refuse:
            return {"status": "refused", "error": _refuse}
    env = dict(os.environ, MPLBACKEND="Agg", PYTHONNOUSERSITE="1")
    for v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        env.setdefault(v, "4")
    try:
        # -I: isolated mode, so nothing in a data directory can shadow a stdlib module.
        p = subprocess.run([DEFAULT_SYNTH_PYTHON, "-I", _RUNNER, subcmd, *args],
                           capture_output=True, text=True, timeout=timeout, env=env,
                           cwd=str(Path.home()))
    except subprocess.TimeoutExpired:
        return {"status": "error",
                "error": f"Timed out after {timeout}s. A global map fit scales with scans × "
                         "phases × reflections — narrow the window (begin/end), the d range, "
                         "or the phase list, then retry."}
    if p.returncode != 0 and not p.stdout:
        return {"status": "error", "error": (p.stderr or "")[-1500:]}
    for line in reversed(p.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception:  # noqa: BLE001
                continue
    return {"status": "error", "error": "no JSON payload on stdout",
            "stdout_tail": p.stdout[-800:], "stderr_tail": (p.stderr or "")[-800:]}


def _window(args: List[str], begin: Optional[int], end: Optional[int],
            output_dir: str) -> List[str]:
    if begin is not None:
        args += ["--begin", str(begin)]
    if end is not None:
        args += ["--end", str(end)]
    if output_dir:
        args += ["--output-dir", output_dir]
    return args


def _tag(tool: str, out: Dict[str, Any]) -> Dict[str, Any]:
    out.setdefault("tool", tool)
    if out.get("status") == "error":
        out.setdefault("note", "Nothing was computed — do not report fractions, steps or "
                               "kinetics for this call.")
    return out


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
@mcp.tool()
async def synth_ingest_xy(xy_paths: List[str], p0: float, p1: float, p2: float,
                          two_theta_deg: float, name: str = "",
                          t_calibration: Optional[List[float]] = None,
                          d_min: float = 2.0, d_max: float = 6.0,
                          output_dir: str = "", temperature_log: str = "",
                          temperature_column: str = "") -> str:
    """Convert raw 6-BM EDXRD .xy scan files into a processed_<sample>.h5 series. Run FIRST.

    Reads motor_cam .xy files (headers: #COMMAND, #Scan, and the motor line carrying the
    furnace reading `tiltx`), converts channel → energy (E = p0 + p1·ch + p2·ch²) → d at
    the fixed 2θ, subtracts a p-spline baseline per scan, orders scans by time, and
    writes the HDF5 layout every other synth_* tool reads. Port of the collaborator's
    xy_reader + h5_loader (reproduces his processed_Sample16.h5 to 2e-10).

    Pass several files for a run split by a beam interruption — they are merged and
    time-ordered. Header-less per-scan split files (`*-001.xy`) are skipped (no
    temperature); point at the combined file or the folder.

    Args:
        xy_paths: .xy files and/or folders.
        p0, p1, p2: energy calibration, E(keV) = p0 + p1·channel + p2·channel².
        two_theta_deg: the fixed scattering angle (degrees).
        name: sample name for processed_<name>.h5 (default from the file name).
        t_calibration: [T0, T1, T2] for T_sample = T0 + T1·T_furnace + T2·T_furnace².
            Omit only if none is known — TC is then the RAW FURNACE reading, flagged.
        d_min, d_max: d window to keep (Å).
        output_dir: where processed_<name>.h5 goes (default: beside the first file).
        temperature_log: CSV with `epoch_s` and a furnace-temperature column, used INSTEAD
            of the header's tiltx (6-BM Dec 2026: tiltx is 0, no temperature recorded; a
            6bma1:ci94:temp log has it). Interpolated at mid-exposure; scans > 30 s from
            any reading get NaN. t_calibration is still applied on top.
        temperature_column: column to use (default: first header containing 'temp').
    """
    if not xy_paths:
        return format_result({"tool": "synth_ingest_xy", "status": "error",
                              "error": "xy_paths is required."})
    # '=' form: negative calibration values must not parse as flags
    args = ["--xy", *xy_paths, f"--p0={p0}", f"--p1={p1}", f"--p2={p2}",
            f"--two-theta={two_theta_deg}", f"--d-min={d_min}", f"--d-max={d_max}"]
    if name:
        args += ["--name", name]
    if t_calibration:
        if len(t_calibration) != 3:
            return format_result({"tool": "synth_ingest_xy", "status": "error",
                                  "error": "t_calibration needs exactly [T0, T1, T2]."})
        args += ["--t-cal=" + ",".join(str(v) for v in t_calibration)]
    if output_dir:
        args += ["--output-dir", output_dir]
    if temperature_log:
        args += ["--temperature-log", temperature_log]
        if temperature_column:
            args += ["--temperature-column", temperature_column]
    out = await asyncio.to_thread(_run_runner, "ingest", args, 900)
    return format_result(_tag("synth_ingest_xy", out))


@mcp.tool()
async def synth_position_map(xy_paths: List[str], p0: float, p1: float, p2: float,
                             two_theta_deg: float, detector: int = 1, motor: str = "",
                             d_min: float = 1.0, d_max: float = 6.0,
                             normalize_ic: bool = False,
                             phases: Optional[List[str]] = None, cif_dir: str = "",
                             name: str = "", output_dir: str = "") -> str:
    """Map intensity vs scan POSITION vs d-spacing for a 6-BM position scan (z-profile,
    crucible map, alignment): where the sample sits along the motor and which phases are
    where. Model-free; no fitting. For temperature series use synth_ingest_xy instead.

    Reads the combined motor_cam .xy file (or its folder; the numbered -001.xy split files
    carry no positions). Position comes from the scanned motor in each scan's header
    (default: the motor named in #COMMAND). Writes a publication figure as PDF + PNG
    (300 dpi) + editable SVG, plus the map (.npz) and a counts-vs-position profile (.csv),
    to ~/.apexa/synth_maps/<name>/ by default. Never into the raw-data folder.

    Optional reference ticks per phase from CIFs: positions exact for the CIF cell,
    heights as on a reference card (|F|²·m·LP, Cu Kα), not EDXRD intensities.

    Args:
        xy_paths: combined .xy files and/or folders.
        p0, p1, p2: energy calibration, E(keV) = p0 + p1·channel + p2·channel² for this
            detector (6-BM: Inst/detpar rows 2–4 of the edd_detinfo .mat).
        two_theta_deg: fixed scattering angle of this detector (degrees).
        detector: 1 or 2 (column in the .xy file).
        motor: header motor to use as position (default: the scanned motor).
        d_min, d_max: d window in Å.
        normalize_ic: divide each scan by its I1 monitor reading.
        phases: phase names for reference ticks (needs cif_dir; <phase>.cif, any case).
        cif_dir: folder holding the CIFs.
        name: output name (default: from the scan command).
        output_dir: where outputs go (default ~/.apexa/synth_maps/<name>).
    """
    if not xy_paths:
        return format_result({"tool": "synth_position_map", "status": "error",
                              "error": "xy_paths is required."})
    if detector not in (1, 2):
        return format_result({"tool": "synth_position_map", "status": "error",
                              "error": "detector must be 1 or 2."})
    if phases and not cif_dir:
        return format_result({"tool": "synth_position_map", "status": "error",
                              "error": "phases need cif_dir (folder with <phase>.cif)."})
    # '=' form: negative calibration values must not parse as flags
    args = ["--xy", *xy_paths, f"--p0={p0}", f"--p1={p1}", f"--p2={p2}",
            f"--two-theta={two_theta_deg}", f"--column={detector}",
            f"--d-min={d_min}", f"--d-max={d_max}"]
    if motor:
        args += ["--motor", motor]
    if normalize_ic:
        args += ["--normalize-ic"]
    if phases:
        args += ["--phases", ",".join(phases), "--cif-dir", cif_dir]
    if name:
        args += ["--name", name]
    if output_dir:
        args += ["--output-dir", output_dir]
    out = await asyncio.to_thread(_run_runner, "posmap", args, 600)
    return format_result(_tag("synth_position_map", out))


@mcp.tool()
async def synth_inspect_series(h5_path: str, d_min: float = 0.0,
                               d_max: Optional[float] = None,
                               output_dir: str = "") -> str:
    """Read a processed in-situ synthesis series and give a model-free quick look.

    Input is a `processed_<sample>.h5` (one group per scan with its diffractogram on a
    shared d-spacing axis, plus a table with temperature `TC` and time `t`). Returns the
    scan count, T and d ranges, metadata, and per-scan total counts + number of peaks vs
    T — the cheap signal for amorphization (counts drop, few peaks) and crystallization
    (peak count rises). Use it FIRST to choose the fit window (`begin`) for
    synth_fit_series. Read-only except a small quick-look CSV.

    Args:
        h5_path: path to processed_<sample>.h5.
        d_min, d_max: d-spacing window in Å (clamped to the data's range).
        output_dir: where the quick-look CSV goes (default <data>/apexa_synthesis/inspect).
    """
    args = ["--h5", h5_path, "--d-min", str(d_min)]
    if d_max is not None:
        args += ["--d-max", str(d_max)]
    out = await asyncio.to_thread(_run_runner, "inspect", _window(args, None, None, output_dir), 300)
    return format_result(_tag("synth_inspect_series", out))


@mcp.tool()
async def synth_pca_map(h5_path: str, n_pcs: int = 3, d_min: float = 0.0,
                        d_max: Optional[float] = None, begin: Optional[int] = None,
                        end: Optional[int] = None, accept: float = 0.0,
                        output_dir: str = "") -> str:
    """SVD/PCA of the (scans × d) map — where does the pattern change, vs temperature?

    Same normalisation as the collaborator's map analysis: each PC score divided by its
    largest-|value| entry. Kinks or sign changes in PC1/PC2 mark transitions. Frames whose
    maximum is below `accept` × global max are excluded. Writes SVD_table_<sample>.csv.

    Args:
        h5_path: processed_<sample>.h5.
        n_pcs: number of components to report.
        d_min, d_max: d window in Å (his temperature map used d_min=2.3).
        begin, end: scan index window.
        accept: frame-acceptance fraction of the global max (0 keeps all).
        output_dir: default <data>/apexa_synthesis/pca.
    """
    args = ["--h5", h5_path, "--n-pcs", str(n_pcs), "--d-min", str(d_min), "--accept", str(accept)]
    if d_max is not None:
        args += ["--d-max", str(d_max)]
    out = await asyncio.to_thread(_run_runner, "pca", _window(args, begin, end, output_dir), 300)
    return format_result(_tag("synth_pca_map", out))


@mcp.tool()
async def synth_track_reflection(h5_path: str, d_A: List[float], names: Optional[List[str]] = None,
                                 half_width_A: float = 0.02, begin: Optional[int] = None,
                                 end: Optional[int] = None,
                                 noise_T_range_C: Optional[List[float]] = None,
                                 sigma_threshold: float = 5.0, persist: int = 3,
                                 x_axis: str = "T", name: str = "",
                                 output_dir: str = "") -> str:
    """Integrated intensity of one or more reflections vs temperature or time, with an
    onset test per line. MODEL-FREE: no CIFs, no fit, and each line subtracts its own
    local background, so it does not depend on the global baseline that phase fractions
    from synth_fit_series are sensitive to. Use it to answer "has phase X appeared?",
    "has it stopped growing?" (plateau), and for isothermal holds (x_axis="time").

    Na-Fe-P-O lines that worked at 6-BM: NFPP (011) 5.603 Å (hot; clean — nothing else
    within ±0.05 Å), NFPP 5.34 Å (overlaps a Na2FeP2O7 shoulder ~5.37–5.42), Na2FeP2O7
    5.00 Å. With two lines of one phase, the returned `ratio` drifting means another
    phase overlaps one of them.

    Args:
        h5_path: processed_<sample>.h5 (from synth_ingest_xy).
        d_A: line centres in Å, e.g. [5.603, 5.34, 5.00].
        names: labels, same length as d_A (e.g. ["NFPP_011","NFPP_534","Na2FeP2O7_500"]).
        half_width_A: integration half-width; background from 1.6–2.6× it on both sides.
        begin, end: scan window (0-based, end exclusive). RESTRICT it to the reaction
            range — precursor peaks at low T sit on some lines and give a false onset.
        noise_T_range_C: [lo, hi] scans known to have no line, for σ; default is the
            scan-to-scan noise of the line itself.
        sigma_threshold, persist: onset = first scan above kσ for `persist` scans in a row.
        x_axis: "T" or "time" (minutes; use for holds).
        name: tag for output files. output_dir: default <data>/apexa_synthesis/track.
    """
    if not d_A:
        return format_result(_tag("synth_track_reflection",
                                  {"status": "error", "error": "d_A needs at least one line (Å)."}))
    if x_axis not in ("T", "time"):
        return format_result(_tag("synth_track_reflection",
                                  {"status": "error", "error": "x_axis must be 'T' or 'time'."}))
    args = ["--h5", h5_path, "--d", ",".join(str(float(v)) for v in d_A),
            "--half-width", str(half_width_A), "--sigma", str(sigma_threshold),
            "--persist", str(persist), "--x-axis", x_axis]
    if names:
        if len(names) != len(d_A):
            return format_result(_tag("synth_track_reflection",
                                      {"status": "error", "error": "names must match d_A in length."}))
        args += ["--names", ",".join(n.replace(",", "_") for n in names)]
    if noise_T_range_C:
        if len(noise_T_range_C) != 2:
            return format_result(_tag("synth_track_reflection",
                                      {"status": "error", "error": "noise_T_range_C needs [lo, hi]."}))
        args += ["--noise-T=" + ",".join(str(v) for v in noise_T_range_C)]
    if name:
        args += ["--name", name]
    out = await asyncio.to_thread(_run_runner, "track", _window(args, begin, end, output_dir), 300)
    return format_result(_tag("synth_track_reflection", out))


@mcp.tool()
async def synth_identify_phases(h5_path: str, cif_paths: List[str],
                                begin: Optional[int] = None, end: Optional[int] = None,
                                reference_begin: Optional[int] = None,
                                reference_end: Optional[int] = None,
                                d_min: float = 2.4, d_max: float = 6.0,
                                scale_min: float = 0.985, scale_max: float = 1.025,
                                top: int = 10, output_dir: str = "") -> str:
    """Rank candidate phases (CIF files) against the diffraction of a scan window — or,
    with a reference window, against only the signal that is NEW relative to it (e.g.
    peaks that appeared on cooling). Each candidate's stick pattern is broadened and
    correlated with the signal over a grid of isotropic cell scales (thermal
    expansion); the result lists cc, the best scale, how many of its strong lines match
    observed peaks, and the share of observed peak intensity it explains.

    Candidate heights are reference-card intensities (Cu Kα LP), not EDXRD ones, so cc
    RANKS candidates; positions are the evidence. Confirm the winner with one of its
    specific lines in synth_track_reflection before adding it to synth_fit_series.

    Args:
        h5_path: processed_<sample>.h5.
        cif_paths: CIF files and/or folders of CIFs (e.g. COD downloads).
        begin, end: target scans (0-based, end exclusive).
        reference_begin, reference_end: optional "before" scans; their scaled pattern is
            subtracted so only new peaks are scored.
        d_min, d_max: window in Å. scale_min/max: cell-scale search range.
        top: how many candidates to return. output_dir: default <data>/apexa_synthesis/identify.
    """
    if not cif_paths:
        return format_result(_tag("synth_identify_phases",
                                  {"status": "error", "error": "cif_paths is empty."}))
    args = ["--h5", h5_path, "--cifs", *cif_paths, "--d-min", str(d_min), "--d-max", str(d_max),
            "--scale-min", str(scale_min), "--scale-max", str(scale_max), "--top", str(top)]
    if reference_begin is not None:
        args += ["--ref-begin", str(reference_begin)]
    if reference_end is not None:
        args += ["--ref-end", str(reference_end)]
    out = await asyncio.to_thread(_run_runner, "identify", _window(args, begin, end, output_dir), 600)
    return format_result(_tag("synth_identify_phases", out))


@mcp.tool()
async def synth_fit_series(h5_path: str, phases: List[str],
                           abc_scale_permil: Optional[List[float]] = None,
                           begin: Optional[int] = None, end: Optional[int] = None,
                           d_min: float = 0.0, d_max: Optional[float] = None,
                           cif_dir: str = "", constraints: str = "",
                           sigma: float = 0.01, d_dependent_width: bool = False,
                           lattice_window: float = 0.05, output_dir: str = "") -> str:
    """Global multiphase fit of a WHOLE temperature series in one call (batch, not per scan).

    Runs the collaborator's engine (XRD_gemmi.fit_map_LM, unmodified): every lattice
    parameter follows p0 + p1·z + p2·z² with z = T/<T> − 1, peak width is shared per
    phase, and each scan's phase scales are solved by non-negative least squares. Cells
    are first seeded by fitting the first SVD loading, as in his recipe. Returns volume
    fractions, cells and volumes per scan vs T, and a TRANSPARENCY block: per-scan Rp and
    RMS residual, the worst scan, parameters that ended on a bound, lattices frozen by
    constraints, phases with zero scale. Writes a table CSV, the global-parameter JSON,
    an arrays .npz (observed/calculated/per-phase patterns) and a manifest for
    synth_report. Can take minutes.

    His Sample16 heating call: phases ["NFPP","Na2FeP2O7","NaFePO4"],
    abc_scale_permil [5,10,-10], begin 28, constraints "cooling", d_dependent_width True.

    Args:
        h5_path: processed_<sample>.h5.
        phases: CIF base names, e.g. ["NFPP", "Na2FeP2O7", "NaFePO4"]; resolved
            case-insensitively and recursively under cif_dir.
        abc_scale_permil: per-phase starting-cell inflation in parts per THOUSAND
            (thermal expansion head start; negative shrinks). Same length as phases.
        begin, end: scan window — fit only where the phases exist (use the quick look).
        d_min, d_max: d window in Å.
        cif_dir: directory holding the CIFs (default: the data directory).
        constraints: thermal-lattice constraints JSON (path, or a base name in cif_dir,
            e.g. "cooling") from a previous fit; matching phases' lattices are
            renormalised to this <T> and frozen. PASS IT when cif_dir ships one (the
            calibration folders do): without it those lattices refine freely and can
            drift far beyond thermal expansion. The result's `notes` name any unused one.
        sigma: initial Gaussian peak width in Å (bounded to [σ/10, 10σ]).
        d_dependent_width: add a quadratic-in-d width term (his `SD`).
        lattice_window: ± fractional window for p0 around the seeded cell.
        output_dir: default <data>/apexa_synthesis/fit.
    """
    if not phases:
        return format_result({"tool": "synth_fit_series", "status": "error",
                              "error": "phases is required (CIF base names)."})
    if abc_scale_permil is not None and len(abc_scale_permil) != len(phases):
        return format_result({"tool": "synth_fit_series", "status": "error",
                              "error": f"abc_scale_permil has {len(abc_scale_permil)} values "
                                       f"for {len(phases)} phases."})
    args = ["--h5", h5_path, "--phases", ",".join(phases), "--d-min", str(d_min),
            "--sigma", str(sigma), "--eps", str(lattice_window)]
    if d_max is not None:
        args += ["--d-max", str(d_max)]
    if abc_scale_permil is not None:
        args += ["--abc-scale", ",".join(str(v) for v in abc_scale_permil)]
    if cif_dir:
        args += ["--cif-dir", cif_dir]
    if constraints:
        args += ["--constraints", constraints]
    if d_dependent_width:
        args += ["--sd"]
    out = await asyncio.to_thread(_run_runner, "fit", _window(args, begin, end, output_dir),
                                  3600, True)
    return format_result(_tag("synth_fit_series", out))


@mcp.tool()
async def synth_recommend_step(signal: str = "pca", h5_path: str = "", table_csv: str = "",
                               box: int = 5, change_percent: float = 2.0,
                               min_step: float = 2.0, max_step: float = 20.0,
                               d_min: float = 2.3, begin: Optional[int] = None,
                               end: Optional[int] = None, replay: bool = False,
                               fixed_grid: Optional[int] = None,
                               output_dir: str = "") -> str:
    """Recommend the next temperature step from how the diffraction is evolving. ADVISORY.

    The collaborator's control rule (a faithful port that reproduces his own output):
    take the last `box` points of the PC trajectories, fit a quadratic, extrapolate
    forward, and step to the first ΔT where the mean |Δscore|/σ reaches
    `change_percent` — small steps where the pattern is about to change, large steps
    where it is quiet — clamped to [min_step, max_step]. `replay=True` also back-tests
    the rule over the recorded series (what it would have suggested at each scan).
    Nothing is actuated: APEXA has no furnace/gas channel; the operator applies it.

    Args:
        signal: "pca" (his method, needs h5_path) or "fractions" (APEXA extension: run
            the same rule on fitted phase fractions, needs a synth_fit_series table_csv).
        h5_path: processed_<sample>.h5 for signal="pca".
        table_csv: fit_series_table_<sample>.csv for signal="fractions".
        box: sliding window of recent scans for the extrapolation.
        change_percent: change threshold (his runs used 2).
        min_step, max_step: step clamp in °C (his runs: 2 and 20).
        d_min: d window floor for the PCA (his control runs used 2.3 Å).
        begin, end: scan window.
        replay: back-test over the whole series.
        fixed_grid: use a fixed step grid instead of his scan-count grid (reported).
        output_dir: where a replay CSV is written.
    """
    if signal not in ("pca", "fractions"):
        return format_result({"tool": "synth_recommend_step", "status": "error",
                              "error": "signal must be 'pca' or 'fractions'."})
    args = ["--signal", signal, "--box", str(box), "--change", str(change_percent),
            "--dmin", str(min_step), "--dmax", str(max_step), "--d-min", str(d_min)]
    if h5_path:
        args += ["--h5", h5_path]
    if table_csv:
        args += ["--table", table_csv]
    if replay:
        args += ["--replay"]
    if fixed_grid:
        args += ["--grid", str(fixed_grid)]
    out = await asyncio.to_thread(_run_runner, "recommend", _window(args, begin, end, output_dir), 300)
    return format_result(_tag("synth_recommend_step", out))


@mcp.tool()
async def synth_fit_kinetics(table_csv: str, phase_column: str, direction: str = "decay",
                             avrami_n: Optional[float] = None, model: str = "shkrob",
                             basis: str = "molar", start_temperature: Optional[float] = None,
                             normalize_points: Optional[int] = None,
                             parent_column: str = "", parent_yield: float = 1.0,
                             temperature_column: str = "TC", time_column: str = "t") -> str:
    """Fit Avrami kinetics to a phase's evolution over a heating ramp (replaces the Igor step).

    Default = the collaborator's own method, recovered from his Igor experiment:
    molar amount x = weight·Z/V, α = x/x(first point), fitted to
    α = exp(−[∫ from T₀ to T of A·exp(−Ea/RT′) dT′]ⁿ), integrated over temperature
    (constant ramp rate absorbed into A). His stored parameters reproduce his curves
    with this form to 1e-6. Fitted to convergence (his Igor fits had stopped
    unconverged), with a χ² profile over Ea — over a single ramp Ea and A are strongly
    correlated, so read the profile before quoting Ea.

    Args:
        table_csv: a synth_fit_series table (fit_series_table_<sample>.csv).
        phase_column: the fraction column, e.g. "weight1" (phase order = fit order).
        direction: "decay" (reactant consumed — usual) or "growth".
        avrami_n: fix n (his runs: e.g. 3 for NFPP, 1.5 for Na2FeP2O7) instead of fitting it.
        model: "shkrob" (his temperature-integral form, default) or "time" (integral over
            the measured time with a centred Arrhenius term).
        basis: "molar" (his: weight·Z/V) or "volume" (the raw volume fraction).
        start_temperature: drop scans below this sample T (°C). His Avrami window started
            one scan after the fit window (e.g. 480 °C for Sample16).
        normalize_points: median of the first N points as the α reference
            (default 1 for "shkrob" — his choice; 3 for "time").
        parent_column: for a phase that is also PRODUCED during the window, the phase it
            is made from (e.g. "weight1" for Na2FeP2O7 made from NFPP). Uses his
            scheme-aware α = x / (x0 + parent_yield·(p0 − p)) from Avrami kinetics.ipf —
            the remaining fraction of all of this phase that has existed. Without it,
            α = x/x0 understates consumption of an intermediate.
        parent_yield: moles of this phase per mole of parent (1 for NFPP → Na2FeP2O7).
        temperature_column, time_column: column names (°C, seconds).
    """
    if model not in ("shkrob", "time") or basis not in ("molar", "volume"):
        return format_result({"tool": "synth_fit_kinetics", "status": "error",
                              "error": "model must be 'shkrob'|'time'; basis 'molar'|'volume'."})
    args = ["--table", table_csv, "--phase-col", phase_column, "--direction", direction,
            "--T-col", temperature_column, "--t-col", time_column,
            "--model", model, "--basis", basis]
    if avrami_n is not None:
        args += ["--n-fixed", str(avrami_n)]
    if start_temperature is not None:
        args += ["--T-min", str(start_temperature)]
    if normalize_points is not None:
        args += ["--n-norm", str(normalize_points)]
    if parent_column:
        args += ["--parent-col", parent_column, f"--parent-yield={parent_yield}"]
    out = await asyncio.to_thread(_run_runner, "kinetics", args, 120)
    return format_result(_tag("synth_fit_kinetics", out))


@mcp.tool()
async def synth_report(fit_dir: str, output_path: str = "",
                       recommend_json: str = "", kinetics_json: str = "",
                       track_json: str = "") -> str:
    """Write the refinement-visualization report for a synth_fit_series run — or, when
    `fit_dir` holds only synth_track_reflection output (track_*.json), a reflection-
    tracking report (no multiphase fit needed: the usual case for an isothermal hold).

    One self-contained offline HTML (and a `report_spec` the APEXA UI renders live):
    observed vs calculated with per-phase components and residual for the first, middle,
    last and worst scans; a residual heat map across the whole series; phase fractions
    vs T; lattice volumes vs T; and the verdict — LOOK when a parameter railed on a
    bound, a phase vanished mid-series or the fit is poor in some scans, each with the
    lever to pull.

    Args:
        fit_dir: the synth_fit_series output directory (holds apexa_synthesis_manifest.json).
        output_path: HTML path (default <fit_dir>/synthesis_report_<sample>.html).
        recommend_json, kinetics_json: usually leave empty — synth_recommend_step and
            synth_fit_kinetics save their results beside the series and the newest ones
            are included automatically. Pass a path only to pick a specific result.
            Run kinetics and the recommendation BEFORE the report so they appear in it.
        track_json: a synth_track_reflection result to include as the "Reflection
            intensities" plate (onset, plateau, and the JMAK curve when synth_fit_kinetics
            was run on its CSV). Default: the newest track_*.json of the same sample beside
            the fit or under <data>/apexa_synthesis/track.

    The observed curve in the fit plate is smoothed for DISPLAY only (the fit used raw
    data). When most of the window sits at one temperature (a hold), fractions and the
    residual map are plotted against time instead of T.
    """
    try:
        from apexa_synthesis_report import write_report
        out = await asyncio.to_thread(write_report, fit_dir, output_path or None,
                                      recommend_json or None, kinetics_json or None,
                                      track_json or None)
        return format_result({"tool": "synth_report", **out})
    except Exception as e:  # noqa: BLE001
        return format_result({"tool": "synth_report", "status": "error", "error": str(e)})


# ---------------------------------------------------------------------------
# Live endpoint monitoring (shadow mode) + Linkam furnace (kmpeters/linkam3 IOC)
# ---------------------------------------------------------------------------
LIVE_DIR = Path(os.environ.get("APEXA_SYNTH_LIVE_DIR", str(Path.home() / ".apexa" / "synth_live")))
FURNACE_PREFIX = os.environ.get("APEXA_FURNACE_PREFIX", "")


def _live_path(run_id: str) -> Path:
    import re
    if not re.fullmatch(r"live-[0-9a-f]{10}", run_id or ""):
        raise ValueError("run_id must look like 'live-0123456789'")
    return LIVE_DIR / run_id


@mcp.tool()
async def synth_live_start(xy_paths: List[str], calibration_dir: str, p0: float, p1: float,
                           p2: float, two_theta_deg: float,
                           t_calibration: Optional[List[float]] = None,
                           target_phase: str = "NFPP", criterion: str = "decline",
                           drop_fraction: float = 0.05, target_amount: Optional[float] = None,
                           persist_scans: int = 2, max_rp: float = 0.6,
                           impurity_limits: Optional[Dict[str, float]] = None,
                           allow_extrapolation: bool = False, normalize_by_monitor: bool = False,
                           read_furnace: bool = True, poll_s: float = 5.0,
                           max_runtime_h: float = 12.0,
                           objective_weights: Optional[Dict[str, float]] = None,
                           hold_temperature_C: Optional[float] = None,
                           hold_band_C: float = 5.0, temperature_log: str = "",
                           temperature_column: str = "") -> str:
    """Start live SHADOW-MODE endpoint monitoring of an in-situ heating run. Never actuates.

    A background watcher reads each new 6-BM .xy scan as it is written (a half-written
    last scan is skipped until complete), estimates phase AMOUNTS in milliseconds from the
    temperature-dependent lattice model of a previous synth_fit_series run, applies the
    endpoint rule, and logs every decision with its reason. When the endpoint is reached it
    RECOMMENDS cooling; sending the command is a separate, operator-approved call
    (furnace_request_cool). Poll with synth_live_status; stop with synth_live_stop.

    Rule (absolute amounts, because the target FRACTION can fall while the target AMOUNT
    still grows): valid fit (Rp ≤ max_rp) AND temperature inside the calibrated range
    (unless allow_extrapolation) AND, for `persist_scans` consecutive scans,
    criterion="decline": target amount < (1 − drop_fraction) × its running maximum, or
    criterion="reached": target amount ≥ target_amount. impurity_limits ({"NaFePO4": 0.3})
    triggers early if a competing phase's fraction exceeds its limit.

    Args:
        xy_paths: the growing .xy file(s) or the data folder.
        calibration_dir: a synth_fit_series output directory (its phases, CIFs, d-window and
            T-model are reused). The calibrated temperature range is enforced.
        p0, p1, p2, two_theta_deg, t_calibration: energy and furnace→sample calibration, as
            for synth_ingest_xy (6-BM 2026: see the insitu-synthesis skill).
        target_phase: phase to maximise (default NFPP).
        allow_extrapolation: needed for a hold outside the calibrated range (e.g. 440 °C when
            calibrated on 463–701 °C) — say so in the run notes.
        normalize_by_monitor: divide amounts by the scan's I1 monitor.
        read_furnace: log the Linkam readbacks (APEXA_FURNACE_PREFIX) with each scan.
        objective_weights: J(t) = Σ weight·(crystalline weight fraction), logged per scan
            with the best valid J so far (Phase I plan: J = w_NFPP − λ₁w_NaFePO₄ −
            λ₂w_Na₂FeP₂O₇). Default +1 target, −1 every other phase. Reported only: the
            trigger stays on absolute amounts.
        hold_temperature_C: isothermal hold (e.g. 440); t_hold_s counts from the first scan
            whose sample temperature is within hold_band_C of it (t = 0 at arrival).
        temperature_log: growing CSV (epoch_s + furnace temperature) to use instead of the
            header's tiltx, re-read for each scan — e.g. a 6bma1:ci94:temp logger.
    """
    import uuid
    if criterion not in ("decline", "reached"):
        return format_result({"tool": "synth_live_start", "status": "error",
                              "error": "criterion must be 'decline' or 'reached'."})
    err = _env_ok(need_engine=True)
    if err:
        return format_result({"tool": "synth_live_start", "status": "error", "error": err})
    try:
        man = json.loads((Path(calibration_dir).expanduser() / "apexa_synthesis_manifest.json").read_text())
        phases = man["recipe"]["phases"]
    except Exception as e:  # noqa: BLE001
        return format_result({"tool": "synth_live_start", "status": "error",
                              "error": f"calibration_dir is not a synth_fit_series output: {e}"})
    if target_phase not in phases:
        return format_result({"tool": "synth_live_start", "status": "error",
                              "error": f"target_phase {target_phase!r} not in calibrated phases {phases}"})
    imp = []
    for name, lim in (impurity_limits or {}).items():
        if name not in phases:
            return format_result({"tool": "synth_live_start", "status": "error",
                                  "error": f"impurity phase {name!r} not in {phases}"})
        imp.append(f"{phases.index(name)}:{float(lim)}")
    for name in (objective_weights or {}):
        if name not in phases:
            return format_result({"tool": "synth_live_start", "status": "error",
                                  "error": f"objective phase {name!r} not in {phases}"})
    run_id = "live-" + uuid.uuid4().hex[:10]
    run = LIVE_DIR / run_id
    run.mkdir(parents=True, exist_ok=True)
    args = [DEFAULT_SYNTH_PYTHON, "-I", _RUNNER, "live", "--xy", *xy_paths,
            "--calibration", calibration_dir, "--run-dir", str(run),
            f"--p0={p0}", f"--p1={p1}", f"--p2={p2}", f"--two-theta={two_theta_deg}",
            "--target-phase", target_phase, "--criterion", criterion, f"--drop={drop_fraction}",
            f"--persist={persist_scans}", f"--rp-max={max_rp}", f"--poll-s={poll_s}",
            f"--max-runtime={max_runtime_h * 3600}"]
    if t_calibration:
        if len(t_calibration) != 3:
            return format_result({"tool": "synth_live_start", "status": "error",
                                  "error": "t_calibration needs exactly [T0, T1, T2]."})
        args.append("--t-cal=" + ",".join(str(v) for v in t_calibration))
    if target_amount is not None:
        args.append(f"--target-abs={target_amount}")
    if imp:
        args += ["--impurity-limits", ",".join(imp)]
    if allow_extrapolation:
        args.append("--allow-extrapolation")
    if normalize_by_monitor:
        args.append("--normalize-ic")
    if read_furnace and FURNACE_PREFIX:
        args += ["--furnace-prefix", FURNACE_PREFIX]
    if objective_weights:
        args.append("--objective=" + ",".join(f"{k}:{float(v)}" for k, v in objective_weights.items()))
    if hold_temperature_C is not None:
        args += [f"--hold-T={hold_temperature_C}", f"--hold-band={hold_band_C}"]
    if temperature_log:
        args += ["--temperature-log", temperature_log]
        if temperature_column:
            args += ["--temperature-column", temperature_column]
    env = dict(os.environ, MPLBACKEND="Agg", PYTHONNOUSERSITE="1")
    with open(run / "watcher.log", "w") as log:
        proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, env=env,
                                cwd=str(Path.home()), start_new_session=True)
    (run / "request.json").write_text(json.dumps({"args": args[3:], "pid": proc.pid}, indent=1))
    return format_result({"tool": "synth_live_start", "status": "submitted", "run_id": run_id,
                          "run_dir": str(run), "mode": "shadow — nothing is actuated",
                          "furnace_readback": bool(read_furnace and FURNACE_PREFIX),
                          "poll_with": "synth_live_status"})


@mcp.tool()
async def synth_live_status(run_id: str, last_n: int = 5) -> str:
    """Status of a live monitoring run: scans processed, latest phase fractions/amounts,
    the endpoint decision and its reason (if reached), and the last `last_n` decisions."""
    try:
        run = _live_path(run_id)
    except ValueError as e:
        return format_result({"tool": "synth_live_status", "status": "error", "error": str(e)})
    st = run / "status.json"
    if not st.exists():
        tail = (run / "watcher.log").read_text()[-1500:] if (run / "watcher.log").exists() else ""
        return format_result({"tool": "synth_live_status", "status": "starting_or_failed",
                              "run_id": run_id, "watcher_log_tail": tail})
    state = json.loads(st.read_text())
    alive = True
    try:
        os.kill(int(state.get("pid", 0)), 0)
    except Exception:  # noqa: BLE001
        alive = False
    if state.get("status") == "running" and not alive:
        state["status"] = "died"
        state["watcher_log_tail"] = (run / "watcher.log").read_text()[-1500:]
    recent = []
    log = run / "decisions.jsonl"
    if log.exists():
        lines = log.read_text().splitlines()[-max(1, last_n):]
        for l in lines:
            e = json.loads(l)
            recent.append({k: e.get(k) for k in ("scan_time", "t_hold_s", "T_sample_C", "Rp",
                                                  "valid", "fractions", "amounts", "J", "J_valid",
                                                  "persistence", "endpoint", "reason")})
    return format_result({"tool": "synth_live_status", "run_id": run_id, **state,
                          "recent_decisions": recent, "decisions_log": str(log)})


@mcp.tool()
async def synth_live_stop(run_id: str) -> str:
    """Stop a live monitoring run (the watcher finishes the scan in hand, then exits)."""
    try:
        run = _live_path(run_id)
    except ValueError as e:
        return format_result({"tool": "synth_live_stop", "status": "error", "error": str(e)})
    if not run.exists():
        return format_result({"tool": "synth_live_stop", "status": "error", "error": "no such run"})
    (run / "STOP").write_text("stop\n")
    return format_result({"tool": "synth_live_stop", "status": "success", "run_id": run_id,
                          "note": "stop requested; status will read 'stopped' within one poll."})


@mcp.tool()
async def furnace_status(prefix: str = "") -> str:
    """Read the Linkam furnace (EPICS IOC from kmpeters/linkam3): temperature, setpoint,
    ramp rate, heater power, heating on/off, status and controller error. Read-only."""
    p = prefix or FURNACE_PREFIX
    if not p:
        return format_result({"tool": "furnace_status", "status": "error",
                              "error": "no PV prefix: pass prefix or set APEXA_FURNACE_PREFIX in .env."})
    out = await asyncio.to_thread(_run_runner, "furnace", ["--action", "status", "--prefix", p], 60)
    return format_result(_tag("furnace_status", out))


@mcp.tool()
async def furnace_request_cool(target_temperature_C: float = 25.0, ramp_rate_C_per_min: float = 30.0,
                               command_id: str = "", reason: str = "", prefix: str = "",
                               verify_s: float = 10.0) -> str:
    """Request the approved cooling profile on the Linkam furnace — the ONLY furnace write.

    Sets the ramp rate, then the setpoint to the cooling target, verifies the controller's
    readback and watches for a temperature drop. Three locks: the operator must approve
    this call live (APEXA asks before it runs); the host must have APEXA_FURNACE_WRITE=1
    (enable only after the heater-response test); the profile must be within bounds.
    `command_id` makes it idempotent — the same id is never sent twice. Use it when
    synth_live_status reports an endpoint, or when the operator asks to stop heating.

    Args:
        target_temperature_C: cooling setpoint (−50…100 °C).
        ramp_rate_C_per_min: cooling rate (≤100 °C/min).
        command_id: unique id for this request (e.g. the live run_id).
        reason: why cooling is requested (logged; shown to the operator).
        prefix: PV prefix (default APEXA_FURNACE_PREFIX).
        verify_s: seconds to wait before checking that the temperature is falling.
    """
    p = prefix or FURNACE_PREFIX
    if not p:
        return format_result({"tool": "furnace_request_cool", "status": "error",
                              "error": "no PV prefix: pass prefix or set APEXA_FURNACE_PREFIX. Nothing was sent."})
    args = ["--action", "cool", "--prefix", p, f"--target-C={target_temperature_C}",
            f"--ramp-rate={ramp_rate_C_per_min}", f"--verify-s={verify_s}",
            "--ledger", str(LIVE_DIR / "furnace_commands.jsonl")]
    if command_id:
        args += ["--command-id", command_id]
    out = await asyncio.to_thread(_run_runner, "furnace", args, 120)
    out.setdefault("reason", reason)
    return format_result(_tag("furnace_request_cool", out))


if __name__ == "__main__":
    mcp.run()
