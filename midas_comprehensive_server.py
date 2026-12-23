#!/usr/bin/env python3
"""
MIDAS Comprehensive MCP Server
Provides complete FF-HEDM, NF-HEDM, PF-HEDM, and utility tools for beamline operations

Author: Beamline Assistant Team
Organization: Argonne National Laboratory
"""

from typing import Any, Optional, List, Dict
import json
import sys
import os
from pathlib import Path
import numpy as np
import xrayutilities as xu
import re
import subprocess
import contextvars
import time
import shlex
import asyncio
import logging
# matplotlib's PDF/SVG font embedding runs fontTools, which logs every glyph
# subset at INFO; under the MCP server's logging that floods the operator's
# console with hundreds of lines per figure (1-ID-C, Dec 2026).
logging.getLogger("fontTools").setLevel(logging.WARNING)
import traceback
from apexa_mcp import TracedMCPServer as MCPServer
from apexa_subprocess import run as run_subprocess
from apexa_compute import ResourceUnavailable
from _idempotency import idempotent  # skip-if-done guard for heavy tools (Phase 0)
from apexa_remote_exec import (
    decide_exec_host, remote_run, remote_exists, remote_read_text,
    remote_midas_command, resolve_host_for_path, ssh_hint, is_local_host,
)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import apexa_data_guard as _data_guard  # raw-data write guard (never write into data/)

# Suppress verbose MCP server logging
logging.getLogger("mcp").setLevel(logging.WARNING)
logging.getLogger("fastmcp").setLevel(logging.WARNING)

# =============================================================================
# CONFIGURATION & PATHS
# =============================================================================

def find_midas_python() -> str:
    """Find Python interpreter with MIDAS dependencies (zarr, diplib, etc.).

    Priority order:
    1. conda midas_env environment (dedicated MIDAS environment with all deps)
    2. conda base environment (if it has MIDAS deps)
    3. Current Python (if it has ALL critical MIDAS deps)
    4. System python3
    5. Fallback to current Python with warning
    """
    import shutil

    # Helper function to check if a Python has required deps
    def check_python_deps(python_path: str) -> bool:
        """Check if a Python interpreter has required MIDAS dependencies."""
        try:
            result = subprocess.run(
                [python_path, "-c", "import zarr, diplib, numba, h5py, skimage"],
                capture_output=True,
                timeout=5
            )
            return result.returncode == 0
        except:
            return False

    # PRIORITY 0: Check for manual override via MIDAS_PYTHON environment variable
    midas_python_env = os.environ.get("MIDAS_PYTHON")
    if midas_python_env:
        midas_python_path = Path(midas_python_env)
        if midas_python_path.exists():
            return str(midas_python_path)
        else:
            print(f"⚠ MIDAS_PYTHON set but not found: {midas_python_path}", file=sys.stderr)

    # PRIORITY 0b: the operator's configured MIDAS env (APEXA_MIDAS_BIN). It is
    # trusted without the diplib probe below: a pip midas-suite env has no
    # diplib, and integrator.py does not need it. mostafaei_oct26 (copland,
    # Dec 2026): the C++ fallback refused with "no MIDAS Python env found"
    # while APEXA_MIDAS_BIN pointed at a working env.
    configured = midas_bin_python()
    if configured:
        return configured

    # PRIORITY 1: Look for conda midas_env (official MIDAS environment)
    conda_base = os.environ.get("CONDA_PREFIX_1") or os.environ.get("CONDA_PREFIX")

    # Try finding conda base from CONDA_EXE
    if not conda_base:
        conda_exe = os.environ.get("CONDA_EXE")
        if conda_exe:
            conda_base = Path(conda_exe).parent.parent

    # If not in conda, try common conda locations
    if not conda_base:
        for conda_loc in [
            Path.home() / "opt" / "miniconda3",  # Beamline common location
            Path.home() / "miniconda3",
            Path.home() / "anaconda3",
            Path.home() / ".conda",
            Path.home() / "conda",
            Path("/opt/conda"),
            Path("/opt/miniconda3"),
            Path("/opt/anaconda3")
        ]:
            if conda_loc.exists() and (conda_loc / "bin" / "conda").exists():
                conda_base = conda_loc
                break

    if conda_base:
        if isinstance(conda_base, str):
            conda_base = Path(conda_base)

        # Check for MIDAS conda environments (try multiple common names)
        for env_name in ["midas_202411", "midas_env", "midas", "MIDAS"]:
            midas_env_python = conda_base / "envs" / env_name / "bin" / "python"
            if midas_env_python.exists():
                return str(midas_env_python)

        # Check conda base environment
        conda_python = conda_base / "bin" / "python"
        if conda_python.exists() and check_python_deps(str(conda_python)):
            return str(conda_python)

    # PRIORITY 2: Check if current environment has ALL critical MIDAS deps
    try:
        import zarr
        import diplib
        import numba
        import h5py
        import skimage
        return sys.executable
    except ImportError:
        pass

    # PRIORITY 3: Try system python3
    python3_path = shutil.which("python3") or shutil.which("python")
    if python3_path and check_python_deps(python3_path):
        return python3_path

    # No suitable Python found — raise so the caller gets a clear error
    raise RuntimeError(
        "No Python with MIDAS dependencies found.\n"
        "Expected conda env 'midas_env' with zarr, diplib, numba, h5py, skimage.\n"
        f"Checked conda base: {conda_base}\n"
        "Set MIDAS_PYTHON env var to override, or run: conda env create -f MIDAS/environment.yml"
    )

def _find_gsasii_conda_base() -> Optional[str]:
    """Find conda base directory across common locations."""
    conda_base = os.environ.get("CONDA_PREFIX_1") or os.environ.get("CONDA_PREFIX")
    if not conda_base:
        conda_exe = os.environ.get("CONDA_EXE")
        if conda_exe:
            conda_base = str(Path(conda_exe).parent.parent)
    if not conda_base:
        for loc in [Path.home() / "miniconda3", Path.home() / "anaconda3",
                     Path.home() / "opt" / "miniconda3"]:
            if loc.exists():
                conda_base = str(loc)
                break
    return conda_base


def _find_gsasii_path() -> Optional[str]:
    """Auto-detect GSAS-II installation for subprocess env.

    Returns the parent directory of the GSASII package (the path to add to
    sys.path so that ``from GSASII import GSASIIscriptable`` works).

    Search order:
      1. GSASII_PATH environment variable
      2. Conda env named 'GSASII' with a GSAS-II checkout
      3. pip-installed GSASII in the current env
    """
    # 1. Explicit env var
    gsas_path = os.environ.get("GSASII_PATH")
    if gsas_path:
        p = Path(gsas_path)
        if (p / "GSASIIscriptable.py").exists():
            return str(p.parent)
        if (p / "GSASII" / "GSASIIscriptable.py").exists():
            return str(p)
        return str(p)

    # 2. Conda env named GSASII
    conda_base = _find_gsasii_conda_base()
    if conda_base:
        for sub in ["GSAS-II", "GSASII", "gsas2"]:
            candidate = Path(conda_base) / "envs" / "GSASII" / sub
            if (candidate / "GSASII" / "GSASIIscriptable.py").exists():
                return str(candidate)

    return None


def find_gsasii_python() -> Optional[str]:
    """Find Python interpreter from the GSASII conda env.

    GSAS-II binaries (pyspg, pypowder) are compiled against a specific
    Python version. The midas_env Python may be a different version, causing
    binary load failures. This function returns the GSASII env's own Python
    which is guaranteed to match the compiled binaries.

    Falls back to midas_env Python if no GSASII conda env exists (e.g.,
    pip-installed GSAS-II).
    """
    conda_base = _find_gsasii_conda_base()
    if conda_base:
        gsasii_python = Path(conda_base) / "envs" / "GSASII" / "bin" / "python"
        if gsasii_python.exists():
            return str(gsasii_python)
    return None


def get_midas_env() -> dict:
    """Get environment variables for all MIDAS operations (C++ and Python).

    MIDAS C++ binaries have @rpath set at build time so they find their own
    dylibs without DYLD_LIBRARY_PATH. Overriding DYLD_LIBRARY_PATH breaks
    h5py in midas_env (HDF5 symbol mismatch). Use this single function for
    all tools — both C++ executables and Python workflow scripts.
    """
    env = os.environ.copy()

    # PATH order is the pip-vs-C++ engine decision. `_resolve_midas_cli` picks an
    # engine with shutil.which(), so whatever is FIRST on PATH wins, and a pip
    # console script that is not on PATH is indistinguishable from one that does
    # not exist — the lookup silently degrades to the deprecated C++ tree.
    #
    # APEXA_MIDAS_BIN is the maintained `midas-suite` env's bin dir and goes
    # FIRST. Per the MIDAS developer (2026-09-14) the pip packages do everything
    # and no repo clone is needed; on copland that is:
    #     conda deactivate
    #     export PATH=/home/beams12/S1IDUSER/opt/envs/midas/bin:$PATH
    # Set APEXA_MIDAS_BIN to that directory (see .env.template). Unset => the
    # old C++-first behaviour, unchanged.
    midas_bin_paths = []
    _pip_bin = os.environ.get("APEXA_MIDAS_BIN", "").strip()
    if _pip_bin:
        midas_bin_paths.append(_pip_bin)
        # Prepending is NOT enough. Per the upstream install gate
        # (manuals/calibrate-integrate/README.md §1): "conda deactivate is
        # required: an active midas_env shadows that bin even after you set
        # PATH." A live conda env also exports CONDA_PREFIX/PYTHONHOME, which a
        # child python honours ahead of PATH. So when APEXA_MIDAS_BIN is set we
        # do the equivalent of `conda deactivate` for the subprocess: drop every
        # conda env bin from PATH and clear the vars that re-assert it.
        _conda_prefix = env.get("CONDA_PREFIX", "")
        _kept = []
        for _p in env.get("PATH", "").split(":"):
            if not _p:
                continue
            if _conda_prefix and _p.startswith(_conda_prefix):
                continue
            if "/miniconda" in _p or "/anaconda" in _p or "/envs/" in _p:
                if _p.rstrip("/") != _pip_bin.rstrip("/"):
                    continue
            _kept.append(_p)
        env["PATH"] = ":".join(_kept)
        for _v in ("CONDA_PREFIX", "CONDA_DEFAULT_ENV", "CONDA_PROMPT_MODIFIER",
                   "PYTHONHOME", "CONDA_SHLVL", "CONDA_PYTHON_EXE"):
            env.pop(_v, None)
    # C++ bins stay on PATH as the fallback for anything without a pip console.
    midas_bin_paths += [str(MIDAS_BIN), str(MIDAS_ROOT / "bin")]
    env["PATH"] = ":".join(midas_bin_paths + [env.get("PATH", "")])

    env["MIDAS_PATH"] = str(MIDAS_ROOT)

    # MIDAS/utils must be on PYTHONPATH for Python workflow scripts
    midas_utils = str(MIDAS_ROOT / "utils")
    if "PYTHONPATH" in env:
        env["PYTHONPATH"] = midas_utils + ":" + env["PYTHONPATH"]
    else:
        env["PYTHONPATH"] = midas_utils

    # Auto-detect GSAS-II so gsas_ii_refine.py can import GSASIIscriptable
    gsasii_path = _find_gsasii_path()
    if gsasii_path:
        env["GSASII_PATH"] = gsasii_path
        # Also add to PYTHONPATH so `from GSASII import ...` works directly
        env["PYTHONPATH"] = gsasii_path + ":" + env["PYTHONPATH"]

    return env


_DEPRECATION_WARNED: set = set()

def _clip_negative_float_tiff(img_path: Path, work_dir: Path):
    """(path to integrate, note). The C++ integrator's converter casts the image to
    uint32, so a negative pixel in a float TIFF (dark-subtracted outside MIDAS)
    wraps to ~4.29e9 and puts ~1e8 into its bin (mpe_dec26: 581-1722 pixels per
    frame down to -5786 turned the lineouts into millions). A float TIFF with
    negatives is integrated from a copy clipped at 0; the note says how many."""
    if img_path.suffix.lower() not in (".tif", ".tiff"):
        return img_path, None
    try:
        import tifffile
        a = tifffile.imread(str(img_path))
    except Exception:
        return img_path, None
    if a.dtype.kind != "f":
        return img_path, None
    neg = a < 0
    n = int(neg.sum())
    if not n:
        return img_path, None
    out = work_dir / "_clipped" / img_path.name
    out.parent.mkdir(parents=True, exist_ok=True)
    tifffile.imwrite(str(out), np.where(neg, 0, a).astype(np.float32))
    return out, (f"{n} negative pixel(s) (min {float(a.min()):.4g}) clipped to 0 before "
                 f"integration: the MIDAS converter casts to uint32 and a negative value "
                 f"would wrap to ~4.29e9 ({100 * n / a.size:.3g}% of pixels); integrated "
                 f"from {out}")


def _mask_override(param_path, mask_file=None):
    """['MaskFN', path] when the integrator.py path would otherwise miss the mask:
    its converter reads only MaskFN, so a parameter file with a MaskFile line (what
    APEXA's calibration and build_detector_mask write) integrated unmasked."""
    if mask_file:
        return ["MaskFN", str(Path(mask_file).expanduser().absolute())]
    try:
        fn = _read_param_value(param_path, "MaskFN")
        mf = _read_param_value(param_path, "MaskFile")
    except Exception:
        return []
    if mf and not fn:
        return ["MaskFN", str(mf).split()[0]]
    return []


def _warn_deprecated_cpp(what: str) -> None:
    """Flag use of the hand-built C++ MIDAS tree (MIDAS_ROOT scripts/binaries).

    The pip `midas-suite` Python packages are now the maintained default; the
    C++ tree is a deprecated fallback that will be removed. Warned once per
    distinct `what` per process to avoid log spam. Grep `_warn_deprecated_cpp`
    to find every remaining C++ execution site.
    """
    if what in _DEPRECATION_WARNED:
        return
    _DEPRECATION_WARNED.add(what)
    print(f"  ⚠ DEPRECATED C++ MIDAS engine ({what}) — will be removed; "
          f"pip midas-suite is the default.", file=sys.stderr)


def _fs_probe_timeout() -> float:
    try:
        return max(0.1, float(os.environ.get("APEXA_FS_PROBE_TIMEOUT", "3")))
    except ValueError:
        return 3.0


def _probe_within(fn, timeout_s: float):
    """Run a filesystem probe in a daemon thread; return None if it does not finish in time.

    A stat() on a hard-mounted NFS share whose server is unresponsive cannot be
    interrupted. On copland (Dec 2026) server startup waited minutes on such a stat of
    another beamline account's home. The probe thread may stay blocked, but the caller
    no longer waits for it. Exceptions are treated as a negative answer.
    """
    import threading
    box = {}

    def run():
        try:
            box["value"] = fn()
        except Exception:  # permission errors, broken mounts: not a usable path
            box["value"] = False

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        return None
    return box.get("value")


def find_midas_installation() -> Path:
    """Find MIDAS installation by checking common locations.

    Priority order:
    1. MIDAS_PATH environment variable (if valid)
    2. Search common locations and validate each
    3. Auto-detect from Git repositories

    Validation checks for each candidate:
    - Has utils/AutoCalibrateZarr.py (required for calibration)
    - Has FF_HEDM/bin/ or build/bin/ (required for executables)
    """
    def validate_midas_path(path: Path) -> bool:
        """Check if path is a valid MIDAS installation."""
        try:
            if not path.exists() or not path.is_dir():
                return False

            # Must have AutoCalibrateZarr.py for calibration
            autocal = path / "utils" / "AutoCalibrateZarr.py"

            # Must have executables (either in FF_HEDM/bin or build/bin)
            has_executables = (
                (path / "FF_HEDM" / "bin").exists() or
                (path / "build" / "bin").exists()
            )

            return autocal.exists() and has_executables
        except (PermissionError, OSError):
            # Skip paths we don't have permission to access
            return False

    probe_timeout = _fs_probe_timeout()

    def validated(path: Path) -> bool:
        ok = _probe_within(lambda: validate_midas_path(path), probe_timeout)
        if ok is None:
            print(f"⚠ Skipped {path}: no filesystem response within {probe_timeout:g} s "
                  f"(unresponsive network share).", file=sys.stderr)
            return False
        return bool(ok)

    # Check environment variable first
    if "MIDAS_PATH" in os.environ:
        midas_path = Path(os.environ["MIDAS_PATH"]).expanduser().absolute()
        if validated(midas_path):
            print(f"  MIDAS: {midas_path}", file=sys.stderr)
            return midas_path
        else:
            print(f"⚠ MIDAS_PATH set but invalid: {midas_path}", file=sys.stderr)

    # Search common installation locations
    # Build search paths dynamically
    common_paths = []

    # User home subdirectories
    for subdir in ["Git", "git", "src", "Documents", "opt", ""]:
        if subdir:
            common_paths.append(Path.home() / subdir / "MIDAS")
            common_paths.append(Path.home() / subdir / "Documents" / "MIDAS")

    # Other accounts' homes (/home/beams/S*USER) are deliberately NOT searched: each is a
    # separate network share, one unresponsive share froze server startup, and another
    # account's files are not this user's installation. Set MIDAS_PATH to use one.

    # System-wide installations
    for prefix in ["/opt", "/usr/local", "/usr", Path.home()]:
        common_paths.append(Path(prefix) / "MIDAS")
        common_paths.append(Path(prefix) / ".MIDAS")

    # Current directory
    common_paths.extend([
        Path.cwd() / "MIDAS",
        Path.cwd().parent / "MIDAS",
    ])

    # Remove duplicates while preserving order
    seen = set()
    common_paths = [p for p in common_paths if not (p in seen or seen.add(p))]

    valid_installations = []
    for path in common_paths:
        if validated(path):
            valid_installations.append(path)

    if valid_installations:
        selected = valid_installations[0]
        if len(valid_installations) > 1:
            print(f"⚠ Multiple MIDAS installations — using {selected}. "
                  f"Set MIDAS_PATH to override.", file=sys.stderr)
        else:
            print(f"  MIDAS: {selected}", file=sys.stderr)
        return selected

    # No source clone. That is the normal deployment when the pip midas-suite is
    # configured (APEXA_MIDAS_BIN): every typed tool runs from it, and only forward
    # simulation and the legacy AutoCalibrateZarr engine need a clone. Say which
    # MIDAS is in use instead of a red error that operators read as "MIDAS is broken".
    global _PIP_MIDAS_BIN
    _PIP_MIDAS_BIN = _pip_midas_bin()
    if _PIP_MIDAS_BIN:
        print(f"  MIDAS: pip suite at {_PIP_MIDAS_BIN} (no source clone: forward "
              f"simulation and the legacy calibration engine are unavailable)", file=sys.stderr)
    else:
        print("❌ No MIDAS found: APEXA_MIDAS_BIN is unset or has no midas-pipeline, and no "
              "source clone was found. Set APEXA_MIDAS_BIN to a midas-suite env's bin/ "
              "(see .env.template) or MIDAS_PATH to a built clone.", file=sys.stderr)
    return Path.home() / ".MIDAS"


_PIP_MIDAS_BIN = ""


def _pip_midas_bin() -> str:
    """APEXA_MIDAS_BIN when it holds a usable midas-pipeline, else ""."""
    pinned = os.environ.get("APEXA_MIDAS_BIN", "").strip()
    if not pinned:
        return ""
    exe = Path(pinned).expanduser() / "midas-pipeline"
    ok = _probe_within(lambda: exe.exists(), _fs_probe_timeout())
    return str(Path(pinned).expanduser()) if ok else ""

# MIDAS installation paths
MIDAS_ROOT = find_midas_installation()
MIDAS_BIN = MIDAS_ROOT / "build" / "bin"  # Executables are in build/bin
MIDAS_FF_BIN = MIDAS_ROOT / "FF_HEDM" / "bin"  # FF-HEDM specific executables
MIDAS_NF_BIN = MIDAS_ROOT / "NF_HEDM" / "bin"  # NF-HEDM specific executables
MIDAS_FF_V7 = MIDAS_ROOT / "FF_HEDM" / "v7"
MIDAS_NF_V7 = MIDAS_ROOT / "NF_HEDM" / "v7"
MIDAS_UTILS = MIDAS_ROOT / "utils"
STRESS_RUNNER_SCRIPT = Path(__file__).parent / "_stress_runner.py"
CAPABILITY_RUNNER_SCRIPT = Path(__file__).parent / "_capability_runner.py"
DETECTOR_PRESETS_FILE = (Path(__file__).parent / "knowledge_base" / "data"
                         / "detector_presets.json")

_DETECTOR_PRESETS_CACHE: Optional[dict] = None


def _load_detector_presets() -> dict:
    """Load the sourced detector-preset registry once (cached).

    Every numeric field in detector_presets.json is sourced from a real line in
    the MIDAS repo (see the file's _schema.sources). Returns the "detectors"
    sub-dict (alias→preset). Returns {} if the file is missing/unreadable rather
    than raising — masking still works when the caller passes dims directly.
    """
    global _DETECTOR_PRESETS_CACHE
    if _DETECTOR_PRESETS_CACHE is None:
        try:
            with open(DETECTOR_PRESETS_FILE) as fh:
                _DETECTOR_PRESETS_CACHE = json.load(fh).get("detectors", {})
        except Exception as e:
            print(f"⚠ detector_presets.json unavailable: {e}", file=sys.stderr)
            _DETECTOR_PRESETS_CACHE = {}
    return _DETECTOR_PRESETS_CACHE


def _resolve_detector_preset(name_or_alias: str):
    """Case-insensitive resolve of a detector name/alias to its preset dict.

    Returns (key, preset) on a hit, or (None, sorted_known_keys) on a miss so
    the caller can surface an actionable "known detectors" listing.
    """
    presets = _load_detector_presets()
    if not name_or_alias:
        return None, sorted(presets.keys())
    needle = name_or_alias.strip().lower()
    for key, preset in presets.items():
        if key.lower() == needle:
            return key, preset
        for alias in preset.get("aliases", []):
            if alias.strip().lower() == needle:
                return key, preset
    return None, sorted(presets.keys())

_autocal_script = MIDAS_UTILS / "AutoCalibrateZarr.py"
if not _autocal_script.exists() and not _PIP_MIDAS_BIN:
    # Not fatal: only the legacy engine uses this script. The canonical v2 recipe,
    # the in-process native engine and the pip console script all run from the pip
    # midas-suite with no repo clone.
    print(f"  AutoCalibrateZarr.py not found at {_autocal_script} — the legacy "
          f"calibration engine is unavailable; the pip engines are unaffected",
          file=sys.stderr)

# Add MIDAS Python modules to path
for path in [MIDAS_UTILS, MIDAS_FF_V7, MIDAS_NF_V7]:
    if path.exists():
        sys.path.insert(0, str(path))

# Initialize FastMCP server
mcp = MCPServer("midas-comprehensive-analysis")

# =============================================================================
# DEPENDENCY IMPORTS
# =============================================================================

# Import MIDAS Python APIs
MIDAS_PYTHON_AVAILABLE = False
try:
    # Core scientific libraries
    import fabio
    from scipy import ndimage
    from scipy.signal import find_peaks, peak_widths
    from scipy.optimize import curve_fit
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    MIDAS_AVAILABLE = True
except ImportError as e:
    MIDAS_AVAILABLE = False
    print(f"⚠ Scientific deps missing: {e}", file=sys.stderr)

# Try to import MIDAS Python workflow modules
try:
    # These may not exist depending on MIDAS installation
    # from ff_MIDAS import process_layer, read_parameter_file
    # from nf_MIDAS import run_preprocessing, run_fitting_and_postprocessing
    # from calcMiso import GetMisorientationAngle
    MIDAS_PYTHON_AVAILABLE = True
except ImportError:
    MIDAS_PYTHON_AVAILABLE = False

# =============================================================================
# UTILITY FUNCTIONS
# =============================================================================

def format_result(result: dict) -> str:
    """Format analysis results into readable JSON string."""
    return json.dumps(result, indent=2)

def validate_file(file_path: str, must_exist: bool = True) -> tuple[bool, str]:
    """Validate file path and return (success, message)."""
    path = Path(file_path).expanduser()
    if must_exist and not path.exists():
        return False, f"File not found: {path}"
    return True, str(path)


def validate_file_on(file_path: str, decision: dict = None,
                     must_exist: bool = True) -> tuple[bool, str]:
    """Validate an input path locally OR on the decided remote host.

    `decision` is a `decide_exec_host(...)` result. When it says the run is remote,
    existence is checked on that host over SSH (the local `.exists()` in
    `validate_file` would wrongly fail for a `/gdata` path that only lives on the
    analysis host — the original topology bug). When local (or no decision), this
    is exactly `validate_file`.
    """
    if not file_path:
        return True, ""
    if decision and decision.get("is_remote"):
        host = decision.get("host")
        if not must_exist:
            return True, file_path
        if remote_exists(host, file_path):
            return True, file_path
        return False, f"File not found on remote host '{host}': {file_path}"
    return validate_file(file_path, must_exist=must_exist)


def _run_midas_maybe_remote(cmd, *, data_paths, cwd=None, timeout=3600,
                            host: str = "") -> dict:
    """Run a MIDAS command locally, or route it to the host that owns the data.

    Returns a dict shaped like a CompletedProcess-lite:
        {success, return_code, stdout, stderr, is_remote, host}
    plus, on an unreachable remote host, an `error` string the model cannot
    mistake for success.

    The LOCAL branch is byte-for-byte the pre-existing `subprocess.run(...)` call
    (same env=get_midas_env(), cwd, timeout) — this is a pure superset. The REMOTE
    branch ships the same argv over SSH via a login shell, prefixed with the host
    record's `activate` snippet so the remote MIDAS env (conda/venv) resolves.
    """
    d = decide_exec_host(*[p for p in data_paths if p], host=host)
    if d.get("error"):
        return {"success": False, "return_code": None, "is_remote": False,
                "host": None, "stdout": "", "stderr": d.get("reason", ""),
                "error": d.get("reason", "host resolution error; NOTHING was run.")}
    if d.get("unreachable"):
        return {"success": False, "return_code": None, "is_remote": True,
                "host": d.get("host"), "stdout": "",
                "stderr": "remote data host unreachable; NOTHING was run.",
                "error": ssh_hint(d.get("host"))}
    if not d.get("is_remote"):
        # When APEXA runs ON the host that owns the data, decide_exec_host returns
        # local BUT still carries that host's registry record. Its `activate`
        # snippet must be applied here too: the MIDAS entry points live in a conda
        # env / venv that get_midas_env() does not source, so without it a local
        # run on the analysis host fails with `midas-pipeline: command not found`
        # even though the binary is installed. Observed on copland, 2026-08-26.
        _rec = d.get("record") or {}
        _act = (_rec.get("activate") or "").strip()
        if _act:
            bare = " ".join(shlex.quote(str(c)) for c in cmd)
            p = subprocess.run(["bash", "-lc", f"{_act} && {bare}"],
                               capture_output=True, text=True,
                               timeout=timeout, cwd=cwd, env=get_midas_env())
        else:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=timeout, cwd=cwd, env=get_midas_env())
        return {"success": p.returncode == 0, "return_code": p.returncode,
                "stdout": p.stdout, "stderr": p.stderr,
                "is_remote": False, "host": d.get("host"),
                "local_activate": bool(_act)}
    bare = " ".join(shlex.quote(str(c)) for c in cmd)
    r = remote_run(d["host"], remote_midas_command(bare, d.get("record")),
                   remote_dir=cwd, timeout=timeout)
    out = {"success": r.get("success", False), "return_code": r.get("return_code"),
           "stdout": r.get("stdout", ""), "stderr": r.get("stderr", ""),
           "is_remote": True, "host": d["host"]}
    if r.get("timed_out"):
        out["error"] = f"remote command timed out on '{d['host']}'; state may be partial."
    elif r.get("ssh_failed"):
        out["error"] = ssh_hint(d["host"])
    return out


def _collect_ff_outputs_local(result_path, start_layer, end_layer, run_started):
    """Local FF output collection (the original in-process path, unchanged logic).

    Returns (layer_outputs, fresh_grains, stale_grains, any_fresh_output). Extracted
    verbatim from run_ff_hedm_full_workflow so the remote path can slot in beside it
    without re-indenting the block; the local branch stays byte-for-byte equivalent.
    """
    def _is_fresh(p) -> bool:
        # 2 s tolerance for coarse-granularity filesystems; run_started was
        # captured before the subprocess, so any file written during the run
        # has mtime >= run_started.
        try:
            return p.stat().st_mtime >= run_started - 2
        except Exception:
            return False

    layer_outputs = []
    for layer in range(start_layer, end_layer + 1):
        layer_dir = result_path / f"LayerNr_{layer}"
        if not layer_dir.exists():
            continue
        info: dict = {"layer": layer, "layer_dir": str(layer_dir)}

        # 1. Grains.csv — present when process_grains ran (c-omp backend)
        for grains_name in ("Grains.csv", "GrainsReconstructed.csv",
                            "Grains_consolidated.csv"):
            gf = layer_dir / grains_name
            if gf.exists():
                try:
                    lines = gf.read_text().splitlines()
                    n = sum(1 for l in lines
                            if l.strip() and not l.startswith("%"))
                except Exception:
                    n = 0
                info["grains_file"] = str(gf)
                info["n_grains"] = n
                info["fresh"] = _is_fresh(gf)
                break

        # 2. IndexBest.bin — always written by the indexer regardless of backend.
        #    15 float64 columns per seed; column 14 = nMatches (>0 = solution).
        #    Use this as the grain count when Grains.csv is absent.
        ib_path = layer_dir / "IndexBest.bin"
        if ib_path.exists() and "n_grains" not in info:
            try:
                import numpy as _np
                ib = _np.fromfile(ib_path, dtype=_np.float64)
                if ib.size > 0 and ib.size % 15 == 0:
                    ib = ib.reshape(-1, 15)
                    solved = int((ib[:, 14] > 0).sum())
                    info["n_grains"] = solved
                    info["n_seeds"] = len(ib)
                    info["best_nMatches"] = float(ib[:, 14].max())
                    info["fresh"] = _is_fresh(ib_path)
                    info["note"] = (
                        "process_grains skipped (python refiner); "
                        "n_grains = seeds with nMatches>0 from IndexBest.bin. "
                        "Re-run with refine_backend='c-omp' to get Grains.csv."
                    )
            except Exception:
                pass

        # 3. OrientPosFit.bin — tells us refinement ran
        if (layer_dir / "OrientPosFit.bin").exists():
            info["refinement_complete"] = True
        if (layer_dir / "Results" / "OrientPosFit.bin").exists():
            info["refinement_complete"] = True

        # 4. processgrains_diagnostics.h5 — written by process_grains; the
        #    residual/strain plate + most auto-findings in the reconstruction
        #    report need it (FF §9). report_ready when a FRESH Grains.csv
        #    exists so the agent can chain generate_ff_reconstruction_report.
        diag = layer_dir / "processgrains_diagnostics.h5"
        if diag.exists():
            info["diagnostics_h5"] = str(diag)
        info["report_ready"] = "grains_file" in info and info.get("fresh", False)
        if "n_grains" in info and not info.get("fresh", False):
            info["stale"] = True
            info["note"] = (
                (info.get("note", "") + " ").strip()
                + " STALE: this file predates the current run — it is from a "
                  "PRIOR reconstruction, not this one."
            ).strip()

        layer_outputs.append(info)

    # Fresh grains = only counts from files THIS run wrote. Stale on-disk
    # counts are reported separately and never inflate total_grains.
    fresh_grains = sum(l.get("n_grains", 0) for l in layer_outputs
                       if l.get("fresh"))
    stale_grains = sum(l.get("n_grains", 0) for l in layer_outputs
                       if l.get("n_grains") and not l.get("fresh"))
    any_fresh_output = any(l.get("fresh") for l in layer_outputs)
    return layer_outputs, fresh_grains, stale_grains, any_fresh_output


def _collect_ff_outputs_remote(run_host, result_str, start_layer, end_layer,
                               run_started):
    """Light, shell-only FF output verify on a remote host (one SSH round-trip per
    layer). Mirrors the local collector's honest-status contract: a present-but-
    empty Grains.csv is caught, and only files fresh by remote mtime count toward
    total_grains.

    Coverage gap vs the local path (deferred follow-up): the numpy IndexBest.bin
    col-14>0 grain count and the full verify_ff_outputs .bin checks are NOT ported
    to remote yet — a `run_note` flags this whenever is_remote. Returns
    (layer_outputs, fresh_grains, stale_grains, any_fresh_output, remote_note).
    """
    layer_outputs = []
    # One portable shell probe per layer. `stat -c` (GNU/copland) with a `stat -f`
    # (BSD) fallback so the same script works if the analysis host is a Mac.
    script_tmpl = (
        'D={d}/LayerNr_{n}\n'
        'if [ ! -d "$D" ]; then echo MISSING; exit 0; fi\n'
        'G=""\n'
        'for f in Grains.csv GrainsReconstructed.csv Grains_consolidated.csv; do\n'
        '  if [ -f "$D/$f" ]; then G="$D/$f"; break; fi\n'
        'done\n'
        'if [ -n "$G" ]; then\n'
        '  echo "GRAINS=$G"\n'
        '  echo "NROWS=$(grep -v \'^%\' "$G" | grep -cve \'^[[:space:]]*$\')"\n'
        '  echo "GMTIME=$(stat -c %Y "$G" 2>/dev/null || stat -f %m "$G")"\n'
        'fi\n'
        'IB="$D/IndexBest.bin"\n'
        'if [ -f "$IB" ]; then\n'
        '  echo "IB_BYTES=$(stat -c %s "$IB" 2>/dev/null || stat -f %z "$IB")"\n'
        '  echo "IB_MTIME=$(stat -c %Y "$IB" 2>/dev/null || stat -f %m "$IB")"\n'
        'fi\n'
        'IA="$D/InputAll.csv"\n'
        'if [ -f "$IA" ]; then echo "IA_BYTES=$(stat -c %s "$IA" 2>/dev/null || stat -f %z "$IA")"; fi\n'
        'SP="$D/SpotsToIndex.csv"\n'
        'if [ -f "$SP" ]; then echo "SP_LINES=$(wc -l < "$SP")"; fi\n'
        'if [ -f "$D/OrientPosFit.bin" ] || [ -f "$D/Results/OrientPosFit.bin" ]; then echo REFINED=1; fi\n'
        'if [ -f "$D/processgrains_diagnostics.h5" ]; then echo "DIAG=$D/processgrains_diagnostics.h5"; fi\n'
    )

    def _fresh(mtime):
        # run_started==0 means the remote clock could not be read → we cannot tell
        # fresh from stale; treat as fresh (report output) but the run_note warns.
        if not run_started:
            return True
        try:
            return float(mtime) >= run_started - 2
        except Exception:
            return False

    for layer in range(start_layer, end_layer + 1):
        r = remote_run(run_host, script_tmpl.format(d=shlex.quote(result_str), n=layer),
                       timeout=120)
        out = (r.get("stdout") or "")
        if "MISSING" in out.splitlines() or not r.get("success"):
            continue
        kv = {}
        for line in out.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                kv[k.strip()] = v.strip()
        info = {"layer": layer, "layer_dir": f"{result_str}/LayerNr_{layer}"}
        if kv.get("GRAINS"):
            try:
                n = int(kv.get("NROWS", "0"))
            except Exception:
                n = 0
            info["grains_file"] = kv["GRAINS"]
            info["n_grains"] = n
            info["fresh"] = _fresh(kv.get("GMTIME"))
        elif kv.get("IB_BYTES"):
            # No Grains.csv (python backend / process_grains skipped). The col-14>0
            # count needs numpy on the bytes — deferred for remote. Record presence
            # + freshness so the honest-status contract still downgrades correctly.
            info["indexbest_bytes"] = int(kv["IB_BYTES"])
            info["fresh"] = _fresh(kv.get("IB_MTIME"))
            info["note"] = ("IndexBest.bin present but the remote path does not yet "
                            "count solved grains (numpy col-14 verifier deferred). "
                            "Re-run with refine_backend='c-omp' for a remote Grains.csv.")
        if kv.get("IA_BYTES"):
            info["inputall_bytes"] = int(kv["IA_BYTES"])
        if kv.get("SP_LINES"):
            info["spots_to_index_lines"] = int(kv["SP_LINES"])
        if kv.get("REFINED"):
            info["refinement_complete"] = True
        if kv.get("DIAG"):
            info["diagnostics_h5"] = kv["DIAG"]
        info["report_ready"] = "grains_file" in info and info.get("fresh", False)
        if "n_grains" in info and not info.get("fresh", False):
            info["stale"] = True
            info["note"] = ((info.get("note", "") + " ").strip()
                            + " STALE: predates this run (a prior reconstruction).").strip()
        layer_outputs.append(info)

    fresh_grains = sum(l.get("n_grains", 0) for l in layer_outputs if l.get("fresh"))
    stale_grains = sum(l.get("n_grains", 0) for l in layer_outputs
                       if l.get("n_grains") and not l.get("fresh"))
    any_fresh_output = any(l.get("fresh") for l in layer_outputs)
    remote_note = ("Outputs verified over SSH (shell-level: Grains.csv row count, "
                   "InputAll/SpotsToIndex sizes, mtime freshness). The numpy "
                   "IndexBest.bin col-14 grain count and binary verify_ff_outputs "
                   "checks are not yet ported to the remote path.")
    if not run_started:
        remote_note += (" NOTE: remote clock could not be read, so fresh/stale could "
                        "not be distinguished this run.")
    return layer_outputs, fresh_grains, stale_grains, any_fresh_output, remote_note


def midas_c_binary_dirs() -> list:
    """Directories to search for MIDAS C executables, in priority order.

    Covers every native-build layout AND an install located *anywhere* via the
    ``MIDAS_HOME`` env var. The forward-simulation manual
    (manuals/Forward_Simulation.md) states the C binaries self-locate their
    helpers (e.g. GetHKLList) relative to the executable or via ``MIDAS_HOME``,
    "so MIDAS does not need to be installed at a fixed path" — honouring it here
    lets a native build at a non-default location be found without editing env
    constants. pip ``midas-suite`` does NOT ship these binaries
    (ForwardSimulationCompressed / simulateNF are C-only), so the pip env bin
    (APEXA_MIDAS_BIN) is deliberately NOT searched here.

    Order: the git-clone constants (build/bin, FF_HEDM/bin, NF_HEDM/bin) first
    for backward-compatibility, then MIDAS_HOME-derived dirs. De-duplicated,
    order preserved.
    """
    dirs = [MIDAS_BIN, MIDAS_FF_BIN, MIDAS_NF_BIN]
    home = os.environ.get("MIDAS_HOME", "").strip()
    if home:
        hp = Path(home).expanduser()
        dirs += [hp / "build" / "bin", hp / "FF_HEDM" / "bin",
                 hp / "NF_HEDM" / "bin", hp / "bin", hp]
    seen, out = set(), []
    for d in dirs:
        s = str(d)
        if s not in seen:
            seen.add(s)
            out.append(d)
    return out


def run_midas_executable(executable: str, param_file: str, cwd: str = None,
                         timeout: int = 3600, env: dict = None,
                         extra_args: list = None) -> dict:
    """Run a MIDAS C executable and return results.

    `extra_args` are appended after the parameter file, in order, so a binary
    whose documented contract is more than `<exe> <ParameterFile>` can be driven
    faithfully. The manual (manuals/Forward_Simulation.md) requires
    `ForwardSimulationCompressed <ParameterFile> <nCPUs>` and
    `simulateNF <ParameterFile> <InputMicFile> <OutputPrefix> [nCPUs]`; with
    `extra_args=None` the command is byte-for-byte the original `[exe, param]`.
    """
    # Try every native-build location, including MIDAS_HOME (see
    # midas_c_binary_dirs) so a clone at a non-default path is still found.
    possible_paths = [d / executable for d in midas_c_binary_dirs()]

    exe_path = None
    for p in possible_paths:
        if p.exists():
            exe_path = p
            break

    if not exe_path:
        return {
            "success": False,
            "error": f"Executable not found: {executable}",
            "searched_paths": [str(p) for p in possible_paths],
            "executable": executable
        }

    try:
        # Use MIDAS environment with proper library paths
        if env is None:
            env = get_midas_env()
        _warn_deprecated_cpp(f"C++ binary {executable}")
        cmd = [str(exe_path), str(param_file)]
        if extra_args:
            cmd.extend(str(a) for a in extra_args)
        print(f"  $ {' '.join(cmd)}", file=sys.stderr)
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
            env=env
        )

        return {
            "success": result.returncode == 0,
            "return_code": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "executable": executable
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "error": f"Execution timed out after {timeout}s",
            "executable": executable
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "executable": executable
        }

def run_python_script(script_name: str, args: list, cwd: str = None,
                      timeout: int = 7200) -> dict:
    """Run a MIDAS Python script using the correct conda environment."""
    # Try multiple possible locations. MIDAS v11 removed FF_HEDM/v7 and
    # NF_HEDM/v7; the live Python scripts are under utils/, utils/converters/
    # (e.g. GE2Tiff.py), FF_HEDM/workflows/ (e.g. integrator.py),
    # NF_HEDM/workflows/, and gui/viewers/.
    possible_paths = [
        MIDAS_UTILS / script_name,
        MIDAS_UTILS / "converters" / script_name,
        MIDAS_ROOT / "FF_HEDM" / "workflows" / script_name,
        MIDAS_ROOT / "NF_HEDM" / "workflows" / script_name,
        MIDAS_ROOT / "gui" / "viewers" / script_name,
        MIDAS_FF_V7 / script_name,   # legacy v10 layout (kept for back-compat)
        MIDAS_NF_V7 / script_name,
        MIDAS_ROOT / script_name,
    ]

    script_path = None
    for p in possible_paths:
        if p.exists():
            script_path = p
            break

    if not script_path:
        return {
            "success": False,
            "error": f"Script not found: {script_name}",
            "searched_paths": [str(p) for p in possible_paths]
        }

    try:
        # Use MIDAS Python (conda midas_env) instead of "python"
        midas_python = find_midas_python()
        _warn_deprecated_cpp(f"MIDAS_ROOT script {script_name}")
        cmd = [midas_python, str(script_path)] + args
        print(f"  $ {' '.join(cmd)}", file=sys.stderr)
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
            env=get_midas_env()
        )

        return {
            "success": result.returncode == 0,
            "return_code": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "script": script_name,
            "command": " ".join(cmd)
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "error": f"Script timed out after {timeout}s",
            "script": script_name
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "script": script_name
        }

# =============================================================================
# COMPUTE DISPATCH — tier work to local CPU / local GPU / remote GPU endpoint.
# Standard-practice policy: docs/ARCHITECTURE.md#remote-execution-and-compute
# =============================================================================
# Cost = frames x megapixels. Ceiling below which a CPU-only host stays local;
# above it, a large job is routed to a GPU endpoint when one is configured.
_COST_LOCAL_CPU = float(os.environ.get("APEXA_COST_LOCAL_CPU", "40"))  # ~5 frames @ 2880^2

def _local_accelerator():
    """(has_accel, name) — reuse the native probe; fall back to a torch check."""
    try:
        from apexa_midas_native import _has_torch_accelerator
        return _has_torch_accelerator()
    except Exception:
        try:
            import torch
            if torch.cuda.is_available():
                return True, "cuda"
            if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
                return True, "mps"
        except Exception:
            pass
        return False, "cpu"

def _concrete_device(device: str, tool: str) -> str:
    """Resolve device="auto" before it reaches a MIDAS CLI.

    midas_nf_preprocess hands the string straight to torch.device(), which
    rejects "auto" (1-ID, Dec 2026: an NF Lsd-scan run died before preprocessing).
    CUDA only when the smoke-tested probe says it works -- on copland torch saw a
    GPU whose driver could not run kernels."""
    if str(device or "").strip().lower() not in ("", "auto"):
        return device
    accel, name = _local_accelerator()
    resolved = "cuda" if (accel and name == "cuda") else "cpu"
    print(f"[{tool}] device=auto -> {resolved} (local accelerator: {name})", file=sys.stderr)
    return resolved


def _pick_compute_target(n_frames: int = 1, megapixels: float = 8.3, prefer: str = "auto",
                         task: str = "") -> dict:
    """Explain placement without equating GPU availability with useful speedup.

    Automatic selection stays near the local data unless a task-specific measured
    profile supports a GPU. Remote execution is an explicit recommendation, not
    an assumption that an endpoint can see the input files or run this engine.
    """
    cost = max(1.0, float(n_frames)) * max(0.1, float(megapixels))
    prefer = (prefer or "auto").strip().lower()
    if prefer == "remote":
        return {"target": "remote-requested", "device": None, "cost": cost,
                "machine": os.environ.get("APEXA_GPU_MACHINE"),
                "endpoint": os.environ.get("APEXA_GPU_ENDPOINT"),
                "reason": "remote placement requested; data access and engine capability require preflight"}
    if prefer in ("cpu", "local"):
        return {"target": "local-cpu", "device": "cpu", "cost": cost,
                "reason": f"explicit {prefer}; keep computation with locally accessible data"}
    if prefer in ("cuda", "mps") or prefer.startswith("cuda:"):
        return {"target": "local-gpu", "device": prefer, "cost": cost,
                "reason": "explicit accelerator request; executor must validate capacity and engine support"}
    import apexa_compute as _AC
    prof = _AC.profile_for(task or "unknown")
    if prof.gpu_speedup < _AC.GPU_MIN_SPEEDUP:
        return {"target": "local-cpu", "device": "cpu", "cost": cost,
                "reason": f"{task or 'unmeasured task'}: measured GPU benefit not established "
                          f"(profile {prof.gpu_speedup:.2f}x); keep computation near data"}
    selected = _AC.plan(1, task, profile=prof)
    return {"target": "local-gpu" if selected.device.startswith("cuda:") else "local-cpu",
            "device": selected.device, "cost": cost, "reason": selected.reason}


async def _run_planned_subprocess(execution_plan, command, **kwargs):
    """Keep resource leases until process exit, including cancellation cleanup."""
    import apexa_compute as _AC
    with _AC.reserve_worker(execution_plan):
        return await run_subprocess(command, **kwargs)


def _resolve_calib_device(device: str = "") -> str:
    """Device for one calibration: explicit > env > measured profile.

    ``auto`` resolves the way the FF pipeline already does, except that the
    decision is gated on a MEASURED speedup rather than on a GPU merely being
    present — on copland the A6000 ran a four-stage fit in 224.7 s against
    230.0 s on CPU, so "a GPU exists" is not a reason to use it.

    Previously this was reachable only through the undocumented
    ``APEXA_MIDAS_DEVICE``, which defaulted to ``cpu`` with no auto path — so a
    GPU host silently never used its GPU and nobody could tell.
    """
    d = (device or os.environ.get("APEXA_MIDAS_DEVICE") or "auto").strip().lower()
    if d != "auto":
        return d
    try:
        import apexa_compute as _AC
        return _AC.plan(1, "calibration").device
    except Exception:
        return "cpu"


def _apexa_scratch_dir(subdir: str = "") -> Path:
    """Per-session scratch for throwaway scripts / temp params / working files.

    Claude-Code style: ephemeral files live here (under $APEXA_SCRATCH, else
    $TMPDIR/apexa_scratch), NEVER scattered into the user's data or output
    directories. Tools that need a temp param file or helper script should write
    it here; agents should not hand-write scripts into the data tree.
    """
    import tempfile as _tf
    root = Path(os.environ.get("APEXA_SCRATCH") or (Path(_tf.gettempdir()) / "apexa_scratch"))
    d = (root / subdir) if subdir else root
    d.mkdir(parents=True, exist_ok=True)
    return d


def _announce_output(tool: str, out_path, **extras) -> None:
    """One-line, up-front announcement of where a tool writes its output
    (Claude-Code style: say what + where before doing it). Prints to stderr so
    it appears immediately in the agent/CLI stream."""
    kv = "  ".join(f"{k}={v}" for k, v in extras.items() if v not in (None, "", []))
    print(f"[{tool}] → output: {out_path}" + (f"  ({kv})" if kv else ""), file=sys.stderr)


def _guard_output_dir(tool: str, *paths) -> Optional[str]:
    """Refuse (fail-closed) if a tool would write into the raw-data `data/` tree.

    Beamline convention: raw detector data lives in a ``data/`` folder; APEXA must
    never write analysis output there — not even when a MIDAS manual/capsule/example
    *instructs* it to (that is exactly how PF scattered intermediates into /gdata).
    Every tool that creates an output / result / work directory passes its resolved
    target(s) here BEFORE the first mkdir. Returns a ``format_result`` error string
    to return immediately, or ``None`` when all targets are safe. Operator override:
    ``APEXA_ALLOW_DATA_WRITE=1`` (see apexa_data_guard)."""
    for p in paths:
        if not p:
            continue
        msg = _data_guard.check_write_target(p, what=f"run {tool} writing to")
        if msg:
            return format_result({
                "tool": tool,
                "status": "error",
                "nothing_was_run": True,
                "error": msg,
                "hint": ("Re-run with result_folder/output_dir pointing at a non-'data' "
                         "folder (e.g. an 'analysis/' sibling of the data dir)."),
            })
    return None


# =============================================================================
# FF-HEDM PRODUCTION TOOLS
# =============================================================================

def _auto_cpus(requested: int, is_remote: bool = False, host: Optional[str] = None) -> tuple:
    """Core count for any compute tool (apexa_cpus.auto_cpus): an explicit request
    wins; 0 = a quarter of the analysis host's cores, clamped to 4..32."""
    import apexa_cpus
    return apexa_cpus.auto_cpus(requested, remote_host=host if is_remote else None,
                                remote_run=remote_run)


def _auto_ff_cpus(requested: int, is_remote: bool, host: Optional[str]) -> tuple:
    return _auto_cpus(requested, is_remote, host)


class _ProgressWatcher:
    """Print midas-pipeline's per-layer progress.txt as it changes, so a long FF
    run is not silent. Local runs only; a daemon thread, stopped when the run ends."""

    def __init__(self, result_dir: Path, layers, interval_s: float = 20.0):
        import threading
        self._files = [Path(result_dir) / f"LayerNr_{n}" / "progress.txt" for n in layers]
        self._last: Dict[str, str] = {}
        self._stop = threading.Event()
        self._interval = interval_s
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def poll(self) -> List[str]:
        out = []
        for f in self._files:
            try:
                lines = [ln.strip() for ln in f.read_text(errors="replace").splitlines()
                         if ln.strip()]
            except OSError:
                continue
            if lines and self._last.get(str(f)) != lines[-1]:
                self._last[str(f)] = lines[-1]
                out.append(f"[FF-HEDM progress] {f.parent.name}: {lines[-1][:200]}")
        return out

    def _run(self):
        while not self._stop.wait(self._interval):
            for line in self.poll():
                print(line, file=sys.stderr, flush=True)

    def stop(self):
        self._stop.set()


@mcp.tool()
@idempotent(
    engine_identity=lambda kw: None,  # external engine build is not yet fingerprinted
    tool="run_ff_hedm_full_workflow",
    anchor=lambda kw: kw.get("result_folder") or "",
    salient=lambda kw: {k: kw.get(k) for k in (
        "param_file", "data_file", "detectors_json", "indexer_backend",
        "refine_backend", "device", "start_layer", "end_layer",
        "grains_seed_file", "skip_stages")},
)
async def run_ff_hedm_full_workflow(
    result_folder: str,
    param_file: str,
    data_file: str = "",
    n_cpus: int = 0,
    start_layer: int = 1,
    end_layer: int = 1,
    indexer_backend: str = "c-omp",
    refine_backend: str = "c-omp",
    device: str = "cpu",
    machine: str = "",
    n_nodes: int = 1,
    shard_gpus: str = "",
    skip_stages: str = "",
    resume_from: str = "",
    grains_seed_file: str = "",
    detectors_json: str = "",
    process_grains: bool = True,
    ignore_handbook_traps: bool = False,
    host: str = "",
) -> str:
    """Run complete FF-HEDM grain reconstruction using midas-pipeline.

    Orchestrates the full Far-Field HEDM pipeline via `midas-pipeline run
    --scan-mode ff` from the midas-suite Python package. Stages (in order):
      zip_convert → hkl → peakfit → merge_overlaps → calc_radius →
      transforms → binning → indexing → refinement → process_grains →
      consolidation
    Output: LayerNr_<N>/Grains.csv with grain positions, orientations,
    completeness.

    Args:
        result_folder: Output directory. LayerNr_<N>/ subdirs created here.
        param_file: Path to Parameters.txt / paramstest.txt produced by
                    midas_auto_calibrate or midas-params build_paramstest.
        data_file: Optional. A pre-converted .MIDAS.zip archive (→ --zarr, skips
                   conversion) OR a raw detector file (.ge5.h5/.h5/.ge5/.tif →
                   --raw-dir on its folder, so the zip conversion runs). Leave
                   empty to let the pipeline discover raw data from the parameter
                   file's RawFolder/FileStem/StartNr/EndNr (the usual path), or if
                   detectors_json is provided for a multi-detector run.
        n_cpus: CPU cores. 0 (default) = automatic: a quarter of the analysis
                host's cores, between 4 and 32. -1 = every idle core on the run
                host (cores minus load) — use it when the user asks for max
                cores. Pass a number to override.
        start_layer: First layer number (default 1).
        end_layer: Last layer number (default 1 = single layer).
        indexer_backend: "c-omp" (default; the bundled OpenMP binary). This is the
                         only backend current MIDAS accepts — the "python" indexer
                         was removed (handbook rule 10b) and is rejected.
        refine_backend: "c-omp" (default; the handbook-preferred path to Grains.csv).
                        The "python" refiner is removed/known-broken and rejected by
                        current MIDAS; do not pass it.
        device: "cpu", "cuda", or "mps". Default: cpu.
        skip_stages: Comma-separated stage names to skip, e.g.
                     "refinement,process_grains". Valid names:
                     zip_convert, hkl, peakfit, merge_overlaps, calc_radius,
                     transforms, binning, indexing, refinement, process_grains,
                     consolidation.
        resume_from: Stage name to resume from (e.g. "indexing"). The pipeline
                     reads completed-stage state from the result_folder.
        grains_seed_file: Optional Grains.csv seed file (NF→FF handoff).
        detectors_json: Path to detectors.json for multi-detector runs.
        process_grains: Run process_grains + consolidation to produce
                        LayerNr_<N>/Grains.csv and processgrains_diagnostics.h5
                        (FF Handbook §8/§9 — the grain list + report inputs).
                        Default True. Set False to stop after indexing/refinement.
                        NOTE: process_grains only succeeds with
                        refine_backend='c-omp' (the handbook-preferred path). The
                        python refiner writes no FitBest.bin (known bug through
                        0.6.0), so process_grains is auto-skipped for python and
                        the grain count comes from IndexBest.bin — re-run with
                        c-omp to get Grains.csv + the reconstruction report.
        ignore_handbook_traps: Override the pre-dispatch handbook lint. By default
                        the run is BLOCKED if the parameter file has an unambiguous
                        unit/parameter error (e.g. Width/MarginRadius entered in
                        pixels instead of µm → empty InputAll.csv). Set True only
                        after reviewing the reported `handbook_traps` and confirming
                        the values are intentional. Softer `warning`/`info` traps
                        never block regardless of this flag.
        host: Force execution on this analysis host over SSH. Empty → infer from
                        the remote-host registry / data-path locality: if the data
                        (param_file/data_file) lives on a remote analysis host
                        (e.g. /gdata on copland), the whole pipeline runs THERE — one
                        lint-gated typed call instead of hand-driven run_remote_command
                        shells. The handbook lint still runs first, on the remote param
                        file. Result_folder must resolve to the same host as the data.

    Returns:
        JSON with status, layer-by-layer grain counts, output file paths
        (incl. processgrains_diagnostics.h5 and report_ready), and the exact
        midas-pipeline command that was run. When report_ready is true, chain
        generate_ff_reconstruction_report on the layer dir.

        Honest-status contract (do NOT report success without fresh grains):
        `total_grains` counts ONLY files this run wrote (fresh by mtime); a prior
        run's Grains.csv/IndexBest.bin is reported under `stale_grains_on_disk`
        and never inflates `total_grains`. `status` is "success" only when the
        pipeline exited 0 AND reconstructed >0 fresh grains; it is "warning" when
        the run exited 0 but wrote no new output (skip-all/no-op) or produced 0
        grains — with the reason in `run_note`. `produced_fresh_output` says
        whether this invocation wrote anything new. Cite `total_grains`/`run_note`,
        never `stale_grains_on_disk`, when reporting a reconstruction result.
    """
    try:
        import shutil as _shutil

        # ── Anti-hallucination: reject fabricated default MIDAS paths ────────
        # The model sometimes substitutes ~/opt/MIDAS (a common training-data
        # path) instead of the actual MIDAS location. This guard catches the
        # specific hallucination pattern without blocking legitimate local
        # MIDAS installs (e.g., ~/Git/MIDAS or /Users/.../Git/MIDAS).
        # Use module-level re — do NOT import re inside this function
        # (import re as _re inside a try block causes Python to treat 're' as
        # a local name, breaking all module-level re.* calls in the function)
        _HALLUCINATION_PATTERNS = [
            re.compile(r'~/opt/MIDAS'),
            re.compile(r'/opt/MIDAS(?:/|$)'),
            re.compile(r'~[/\\]MIDAS(?:/|$)'),
        ]
        for _pat in _HALLUCINATION_PATTERNS:
            for _argname, _argval in [
                ("result_folder", result_folder),
                ("param_file", param_file),
                ("data_file", data_file),
            ]:
                if _pat.search(str(_argval)):
                    return format_result({
                        "tool": "run_ff_hedm_full_workflow",
                        "status": "error",
                        "error": (
                            f"{_argname}='{_argval}' looks like a fabricated default path "
                            "(~/opt/MIDAS is not where MIDAS is installed on this machine). "
                            "Use the EXACT absolute paths from the directory listing above. "
                            f"The actual MIDAS installation is at {str(MIDAS_ROOT)}."
                        ),
                    })

        # Never write FF output into the raw-data tree — not even if result_folder
        # (from a user, a manifest, or a MIDAS example) points there. Host-agnostic:
        # the 'data/' segment rule applies to local and remote result paths alike.
        _blocked = _guard_output_dir("run_ff_hedm_full_workflow", result_folder)
        if _blocked:
            return _blocked

        # ── Decide execution locality (local vs a remote analysis host) ──────
        # Drive the decision off the must-exist INPUTS (param_file, data_file);
        # result_folder is an output and may not exist yet, so probing it here
        # would force a spurious SSH round-trip on every local run into a fresh
        # directory. `host=` forces a host; else the registry / data path decides.
        decision = decide_exec_host(param_file, data_file, host=host)
        if decision.get("error"):
            return format_result({"tool": "run_ff_hedm_full_workflow",
                                  "status": "error", "error": decision.get("reason")})
        is_remote = decision.get("is_remote", False)
        run_host = decision.get("host")

        # MIDAS writes outputs next to the inputs, so result_folder MUST resolve to
        # the same host as the data — a split would silently write to the wrong FS.
        # `rf_host` is a RAW registry lookup: it is truthy for the LOCAL machine too
        # when APEXA is deployed on the host that owns the registered data root
        # (the copland-on-copland deployment). is_local_host() collapses that case
        # to "local", so the guard fires only on a GENUINE host split, never on a
        # legitimate all-local run co-located with the data. (Bug: without the
        # is_local_host check, every local run on the analysis host was hard-blocked
        # with "result_folder resolves to remote host" and fell back to SSH-to-self.)
        rf_host = resolve_host_for_path(result_folder)
        rf_remote = bool(rf_host) and not is_local_host(rf_host)
        if is_remote and rf_remote and rf_host != run_host:
            return format_result({"tool": "run_ff_hedm_full_workflow", "status": "error",
                "error": (f"result_folder resolves to host '{rf_host}' but the data runs "
                          f"on '{run_host}'. A single FF run cannot span hosts — "
                          "co-locate result_folder with the data or pass host=.")})
        if not is_remote and rf_remote:
            return format_result({"tool": "run_ff_hedm_full_workflow", "status": "error",
                "error": (f"result_folder resolves to remote host '{rf_host}' but the "
                          "input data is local. Co-locate the inputs and output on one "
                          "host, or pass host= to force a remote run.")})

        if is_remote:
            # Remote: keep paths as-given (they are remote paths) and create the
            # output dir on the remote host — do not touch the local filesystem.
            result_str = result_folder
            mk = remote_run(run_host, f"mkdir -p {shlex.quote(result_folder)}", timeout=60)
            if mk.get("ssh_failed"):
                return format_result({"tool": "run_ff_hedm_full_workflow",
                                      "status": "error", "error": ssh_hint(run_host)})
            if not mk.get("success"):
                return format_result({"tool": "run_ff_hedm_full_workflow", "status": "error",
                    "error": f"could not create result_folder on '{run_host}': {mk.get('stderr','')}"})
        else:
            result_path = Path(result_folder).expanduser().absolute()
            result_path.mkdir(parents=True, exist_ok=True)
            result_str = str(result_path)
            _announce_output("run_ff_hedm_full_workflow", result_path,
                             layers=f"{start_layer}-{end_layer}", device=device)

        valid, param_path = validate_file_on(param_file, decision)
        if not valid:
            return format_result({"tool": "run_ff_hedm_full_workflow",
                                  "status": "error", "error": param_path})

        # ── Handbook lint gate (deterministic enforcement layer) ─────────────
        # Runs BEFORE any MIDAS dispatch. `error`-severity traps are unambiguous
        # unit/parameter mistakes that silently corrupt an irreversible run
        # (e.g. Width/MarginRadius in px → empty InputAll.csv); block unless the
        # caller explicitly overrides. `warning`/`info` traps are surfaced but
        # never block. Fail-open on lint exceptions — never break a run because
        # the linter itself errored.
        # When the param file lives on the remote host, pull it to a tempfile so the
        # linter (a local file reader) still runs — this is what closes the bypass
        # hole where hand-driven remote runs skipped the gate entirely.
        _lint_target = param_path
        _tmp_param = None
        if is_remote:
            ok_r, txt = remote_read_text(run_host, param_path)
            if ok_r:
                import tempfile as _tf
                fd, _tmp_param = _tf.mkstemp(suffix=".txt", prefix="ffparam_remote_")
                with os.fdopen(fd, "w") as _fh:
                    _fh.write(txt)
                _lint_target = _tmp_param
        try:
            ff_traps = _lint_handbook_traps(_lint_target, "ff")
        except Exception:
            ff_traps = []
        # Stale-stage-output check. zip_convert reuses an existing *.MIDAS.zip and
        # downstream stages read their parameters from the zarr, not from the
        # parameter file — so re-running into a folder whose artifacts predate a
        # parameter edit silently uses the OLD value and reports success. Live case
        # (1-ID, 2026-08-26): RingThresh patched 500 -> 10, resumed from peakfit,
        # zarr still had 500, peak search returned almost nothing.
        try:
            from handbook_guardrails import check_stale_stage_outputs
            ff_traps = list(ff_traps) + check_stale_stage_outputs(
                _lint_target, result_folder)
        except Exception:
            pass
        if _tmp_param:
            try:
                os.unlink(_tmp_param)
            except Exception:
                pass
        _blockers = [t for t in ff_traps if t.get("severity") == "error"]
        if _blockers and not ignore_handbook_traps:
            for _t in ff_traps:
                _mark = {"error": "⛔", "warning": "⚠"}.get(_t["severity"], "ℹ")
                _sec = f" [{_t['section']}]" if _t.get("section") else ""
                print(f"  {_mark} {_t['key']}{_sec}: {_t['message']}", file=sys.stderr)
            return format_result({
                "tool": "run_ff_hedm_full_workflow",
                "status": "error",
                "error": (
                    "Blocked by handbook lint before dispatch — the parameter file "
                    "has an unambiguous unit/parameter error that would corrupt the "
                    "run (see handbook_traps). Fix the parameter file, or pass "
                    "ignore_handbook_traps=True to override if the values are "
                    "intentional. NOTHING was run."
                ),
                "handbook_traps": ff_traps,
            })

        if is_remote:
            # Resolve on the remote host's PATH (via its activate snippet) — the
            # local .venv's midas-pipeline is the wrong binary for a remote run.
            _pipeline_bin = "midas-pipeline"
        else:
            _pipeline_bin = _shutil.which("midas-pipeline", path=midas_search_path())
            if not _pipeline_bin:
                return format_result({
                    "tool": "run_ff_hedm_full_workflow",
                    "status": "error",
                    "error": (
                        "midas-pipeline not found. Install with: "
                        "pip install 'midas-suite[ff]'  (or uv add 'midas-suite[ff]')"
                    ),
                })

        n_cpus, _cpu_note = _auto_ff_cpus(n_cpus, is_remote, run_host)
        print(f"[FF-HEDM] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)

        cmd = [
            _pipeline_bin, "run",
            "--scan-mode", "ff",
            "--params", param_path,
            "--result", result_str,
            "--n-cpus", str(n_cpus),
            "--device", device,
            "--indexer-backend", indexer_backend,
            "--refine-backend", refine_backend,
            "--layers", f"{start_layer}-{end_layer}",
        ]

        # Compute dispatch: send large jobs to a GPU cluster/endpoint via parsl.
        # --machine selects a midas_parsl_configs endpoint (e.g. 'polaris');
        # --shard-gpus fans grain seeds across GPUs. See docs/ARCHITECTURE.md#remote-execution-and-compute.
        if machine:
            cmd += ["--machine", machine]
        if n_nodes and n_nodes > 1:
            cmd += ["--n-nodes", str(n_nodes)]
        if shard_gpus:
            cmd += ["--shard-gpus", shard_gpus]

        if data_file:
            valid_d, data_path = validate_file_on(data_file, decision)
            if not valid_d:
                return format_result({"tool": "run_ff_hedm_full_workflow",
                                      "status": "error", "error": data_path})
            # --zarr means a PRE-CONVERTED single-detector .MIDAS.zip that
            # "overrides discovery" (midas-pipeline CLI). Routing a RAW detector
            # file (.ge5.h5/.h5/.ge5/.tif) here makes the pipeline treat it as a
            # finished zarr and SKIP the (multi-GB) zip conversion — then it fails
            # reading raw bytes as a zarr archive. Only send true archives to
            # --zarr; point --raw-dir at a raw file's folder so conversion runs
            # (convert_files defaults True; FileStem/StartNr/EndNr still come from
            # the parameter file).
            dp_low = data_path.lower()
            is_archive = (dp_low.endswith(".midas.zip") or dp_low.endswith(".zip")
                          or ".zarr" in dp_low)
            if is_archive:
                cmd += ["--zarr", data_path]
                # Pre-converted archive: RawFolder/FileStem/StartNr/EndNr are not
                # needed — skip midas-params preflight to avoid spurious errors.
                cmd += ["--skip-validation"]
            else:
                cmd += ["--raw-dir", str(Path(data_path).parent)]

        if detectors_json:
            valid_det, det_path = validate_file_on(detectors_json, decision)
            if valid_det:
                cmd += ["--detectors", det_path]

        if grains_seed_file:
            valid_s, seed_path = validate_file_on(grains_seed_file, decision)
            if valid_s:
                cmd += ["--ff-grains-file", seed_path]

        # Grain processing (FF Handbook §8/§9): process_grains + consolidation
        # produce LayerNr_<N>/Grains.csv and processgrains_diagnostics.h5 — the
        # grain list the user wants and the inputs the reconstruction report needs.
        #
        # KNOWN BUG (midas-process-grains 0.4.6 → still present 0.6.0): the python
        # refiner does not write FitBest.bin, so process_grains falls back to its
        # legacy path and exits 1 — no Grains.csv. So process_grains can only
        # succeed with refine_backend='c-omp' (the handbook-preferred path anyway).
        # We therefore auto-skip process_grains+consolidation when the refiner is
        # python (either explicitly disabled, or because it would only fail),
        # and run them for c-omp when process_grains=True (the default).
        report_note = ""
        _effective_skip = set(s.strip() for s in (skip_stages or "").split(",") if s.strip())
        if not process_grains:
            _effective_skip.update({"process_grains", "consolidation"})
            report_note = ("process_grains=False → no Grains.csv; "
                           "grain count from IndexBest.bin.")
            print("[FF-HEDM] process_grains=False: skipping process_grains + "
                  "consolidation.", file=sys.stderr)
        elif refine_backend == "python":
            _effective_skip.update({"process_grains", "consolidation"})
            report_note = (
                "Grains.csv NOT produced: the python refiner cannot run "
                "process_grains (missing FitBest.bin, known bug through 0.6.0). "
                "Re-run with refine_backend='c-omp' to get Grains.csv + the "
                "reconstruction report (FF §8/§9).")
            print("[FF-HEDM] refine_backend='python': auto-skipping process_grains "
                  "+ consolidation (python refiner writes no FitBest.bin → "
                  "process_grains fails). Use refine_backend='c-omp' for Grains.csv.",
                  file=sys.stderr)
        else:
            print("[FF-HEDM] process_grains enabled (c-omp) → will write "
                  "LayerNr_<N>/Grains.csv + processgrains_diagnostics.h5.",
                  file=sys.stderr)
        for stage in _effective_skip:
            cmd += ["--skip", stage]

        if resume_from:
            cmd += ["--resume", "from", "--from", resume_from]

        cmd_str = " ".join(cmd)
        print(f"[FF-HEDM] {cmd_str}", file=sys.stderr)

        # Stamp the run start so we can tell fresh outputs (written by THIS run)
        # from stale Grains.csv/IndexBest.bin left by a PRIOR run — otherwise a
        # skip-all/no-op run (which still exits 0) reports a prior run's grain
        # count as if it were this reconstruction's result. For a remote run the
        # freshness comparison must use the REMOTE clock (mtimes come from there),
        # so stamp it with `date +%s` on the analysis host; 0.0 means the clock
        # could not be read (verifier then treats output as fresh + warns).
        import time as _time
        if is_remote:
            _rs = remote_run(run_host, "date +%s", timeout=30)
            try:
                run_started = float((_rs.get("stdout") or "0").strip())
            except Exception:
                run_started = 0.0
        else:
            run_started = _time.time()

        _watch = None if is_remote else _ProgressWatcher(
            Path(result_str), range(start_layer, end_layer + 1))
        try:
            proc = await asyncio.to_thread(_run_midas_maybe_remote, cmd,
                                           data_paths=[param_file, data_file],
                                           cwd=None, timeout=14400, host=host)
        finally:
            if _watch:
                _watch.stop()
        if proc.get("error") and proc.get("return_code") is None:
            # SSH-layer failure / unreachable host / host-resolution error — nothing
            # ran. Surface the explicit error so the model cannot claim success.
            return format_result({
                "tool": "run_ff_hedm_full_workflow", "status": "error",
                "is_remote": proc.get("is_remote", is_remote),
                "host": proc.get("host", run_host),
                "command": cmd_str, "error": proc["error"],
                "stderr": proc.get("stderr", ""), "handbook_traps": ff_traps,
            })

        # ── Collect outputs ──────────────────────────────────────────────────
        # Works for both c-omp backend (Grains.csv produced by process_grains)
        # and python backend (Grains.csv skipped; grain count from IndexBest.bin).
        # Each output file is tagged fresh/stale by mtime vs run_started: only
        # files THIS run wrote count toward total_grains, so a prior run's
        # Grains.csv can never be reported as this reconstruction's result. Remote
        # runs use a shell-level verifier (numpy .bin checks deferred — see note).
        remote_note = ""
        if is_remote:
            (layer_outputs, fresh_grains, stale_grains, any_fresh_output,
             remote_note) = _collect_ff_outputs_remote(
                run_host, result_str, start_layer, end_layer, run_started)
        else:
            (layer_outputs, fresh_grains, stale_grains,
             any_fresh_output) = _collect_ff_outputs_local(
                result_path, start_layer, end_layer, run_started)

        # Honest status: returncode 0 alone is NOT success. midas-pipeline exits 0
        # for a skip-all/no-op run; a real reconstruction must have produced fresh
        # output this run. Downgrade to "warning" (never claim success) when the
        # command succeeded but wrote nothing new.
        ok = proc.get("return_code") == 0
        if not ok:
            status = "error"
            run_note = ""
        elif fresh_grains > 0:
            status = "success"
            run_note = ""
        elif any_fresh_output:
            status = "warning"
            run_note = (
                "Pipeline ran and wrote output this run but reconstructed 0 grains "
                "— check RingThresh/MinPeakSNR, the dark, and the geometry "
                "(Lsd/BC/tilts). Not a fabricated success.")
        else:
            status = "warning"
            run_note = (
                "midas-pipeline exited 0 but produced NO new output this run — "
                "every stage was skipped (--skip) or the run was a no-op. Any "
                "Grains.csv/IndexBest.bin present is STALE (from a prior run) and "
                "is NOT counted in total_grains. This is not a fresh reconstruction.")

        # Fold the remote-verifier caveat into run_note so the honest-status
        # contract also carries the (shell-only, .bin-deferred) coverage gap.
        if remote_note:
            run_note = (run_note + " " + remote_note).strip() if run_note else remote_note

        return format_result({
            "tool": "run_ff_hedm_full_workflow",
            "status": status,
            "engine": "midas-pipeline",
            "command": cmd_str,
            "is_remote": is_remote,
            "host": run_host,
            "return_code": proc.get("return_code"),
            "stdout": (proc.get("stdout") or "")[-3000:],
            "stderr": (proc.get("stderr") or "")[-2000:],
            "result_folder": result_str,
            "layers": f"{start_layer}-{end_layer}",
            "n_cpus": n_cpus,
            "n_cpus_reason": _cpu_note,
            "refine_backend": refine_backend,
            "process_grains": process_grains,
            "layer_outputs": layer_outputs,
            "total_grains": fresh_grains,
            "stale_grains_on_disk": stale_grains,
            "produced_fresh_output": any_fresh_output,
            "report_ready": any(l.get("report_ready") for l in layer_outputs),
            "grains_note": report_note,
            "run_note": run_note,
            "handbook_traps": ff_traps,
        })

    except subprocess.TimeoutExpired:
        return format_result({"tool": "run_ff_hedm_full_workflow",
                              "status": "error",
                              "error": "Pipeline timed out (>4 h). Use resume_from to restart."})
    except Exception as e:
        return format_result({"tool": "run_ff_hedm_full_workflow",
                              "status": "error", "error": str(e)})


def _ring_thresh_cmd(zpath: str, result_folder: str, n_frames: int) -> list:
    """Local command for midas-ring-thresh, native MIDAS first.

    APEXA routes to the operator's native MIDAS (APEXA_MIDAS_BIN) and no longer
    bundles midas-suite (it is an opt-in extra), so its own .venv usually has
    neither the console script nor midas_peakfit. The old order (.venv script,
    PATH, then ``sys.executable -c import midas_peakfit``) failed on copland and
    the agent ran the module by hand, outside the typed tool. Order now:
    console script on the native search path → native env's python running the
    module → .venv script → .venv python (dev laptops with the [midas] extra).
    """
    import shutil as _shutil
    tail = [zpath, "--result-folder", result_folder, "--n-frames", str(n_frames)]
    module = ["-c", "import sys; from midas_peakfit.ring_thresh import main; sys.exit(main())"]
    script = _shutil.which("midas-ring-thresh", path=midas_search_path())
    if script:
        return [script, *tail]
    pinned = os.environ.get("APEXA_MIDAS_BIN", "").strip()
    if pinned:
        for name in ("python", "python3"):
            py = Path(pinned).expanduser() / name
            if py.is_file():
                return [str(py), *module, *tail]
    venv_rt = Path(sys.executable).parent / "midas-ring-thresh"
    if venv_rt.exists():
        return [str(venv_rt), *tail]
    return [sys.executable, *module, *tail]


@mcp.tool()
async def calibrate_ring_thresholds(
    zarr_file: str,
    result_folder: str = "",
    n_frames: int = 40,
    host: str = "",
) -> str:
    """Recommend per-ring peak-search thresholds from the data (FF Handbook §6b).

    Wraps MIDAS `midas-ring-thresh`, which sweeps candidate thresholds on the
    first N frames of a converted .MIDAS.zip (zarr) and reports, per ring, a
    paste-ready `RingThresh <ring> <value>` line chosen so real Bragg blobs are
    kept while noise/false-positives stay bounded. Use this BEFORE an FF run to
    set RingThresh — never copy RingThresh from a template (a wrong value gives
    0 peaks and an empty grain list).

    Handbook caveat (§3d/§6b): the recommendation is meaningless if the dark is
    all-zero or mis-paired — the tell is threshold-invariant 0-peak output.
    Verify the dark (darkLoc/darkDataset) if every ring reports "NO SAFE VALUE".

    Args:
        zarr_file: The converted archive, typically
                   <run>/LayerNr_1/<name>.MIDAS.zip.
        result_folder: Where intermediates go (default: the zarr's parent).
        n_frames: Number of leading frames to analyze (default 40).
        host: Force execution on this analysis host (SSH). Empty → infer from the
              remote-host registry / data-path locality (runs locally if the data
              is local).

    Returns:
        JSON with parsed `ring_thresholds` (list of {ring, value, note}), the
        paste-ready block, and the raw stdout report.
    """
    try:
        import shutil as _shutil

        # Decide locality FIRST — the data may live only on a remote analysis host
        # (/gdata on copland), where a local validate_file().exists() would wrongly
        # fail. `host=` forces a host; otherwise the registry / data path decides.
        decision = decide_exec_host(zarr_file, host=host)
        if decision.get("error"):
            return format_result({"tool": "calibrate_ring_thresholds",
                                  "status": "error", "error": decision.get("reason")})

        valid, zpath = validate_file_on(zarr_file, decision)
        if not valid:
            return format_result({"tool": "calibrate_ring_thresholds",
                                  "status": "error", "error": zpath})

        if decision.get("is_remote"):
            # Remote: the zarr path is a remote path; the console script resolves on
            # the remote host's PATH via its activate snippet (bash -lc). Don't touch
            # the local interpreter's sys.executable-relative resolution.
            rf = result_folder or str(Path(zpath).parent)
            cmd = ["midas-ring-thresh", zpath, "--result-folder", rf,
                   "--n-frames", str(n_frames)]
        else:
            rf = result_folder or str(Path(zpath).expanduser().absolute().parent)

            cmd = _ring_thresh_cmd(zpath, rf, n_frames)

        print(f"[RING-THRESH] {' '.join(cmd)}", file=sys.stderr)
        proc = await asyncio.to_thread(_run_midas_maybe_remote, cmd, data_paths=[zarr_file], cwd=None,
                                       timeout=1800, host=host)

        if not proc.get("success"):
            return format_result({
                "tool": "calibrate_ring_thresholds",
                "status": "error",
                "error": proc.get("error") or "midas-ring-thresh failed (see stderr).",
                "return_code": proc.get("return_code"),
                "is_remote": proc.get("is_remote", False),
                "host": proc.get("host"),
                "command": " ".join(cmd),
                "stdout": (proc.get("stdout") or "")[-2000:],
                "stderr": (proc.get("stderr") or "")[-3000:],
            })

        # Parse paste-ready "RingThresh <ring> <value>  [# note]" lines.
        ring_thresholds = []
        paste_lines = []
        for line in (proc.get("stdout") or "").splitlines():
            s = line.strip()
            if not s.startswith("RingThresh"):
                continue
            paste_lines.append(s)
            body, _, note = s.partition("#")
            parts = body.split()
            if len(parts) >= 3:
                ring = parts[1]
                val = parts[2]
                entry = {"ring": ring, "value": val}
                if note.strip():
                    entry["note"] = note.strip()
                if val in ("??",):
                    entry["note"] = (entry.get("note", "")
                                     + " NO SAFE VALUE — inspect band/dark").strip()
                ring_thresholds.append(entry)

        return format_result({
            "tool": "calibrate_ring_thresholds",
            "status": "success",
            "zarr_file": zpath,
            "n_frames": n_frames,
            "is_remote": proc.get("is_remote", False),
            "host": proc.get("host"),
            "ring_thresholds": ring_thresholds,
            "paste_block": "\n".join(paste_lines),
            "command": " ".join(cmd),
            "stdout": (proc.get("stdout") or "")[-6000:],
            "note": (
                "Set these RingThresh values in the parameter file before the FF "
                "run. If every ring says NO SAFE VALUE, check the dark (§3d)."
            ),
        })

    except subprocess.TimeoutExpired:
        return format_result({"tool": "calibrate_ring_thresholds",
                              "status": "error",
                              "error": "midas-ring-thresh timed out (>30 min)."})
    except Exception as e:
        return format_result({"tool": "calibrate_ring_thresholds",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def run_pf_hedm_workflow(
    result_folder: str,
    param_file: str,
    n_scans: int = 1,
    scan_step_um: float = 0.0,
    beam_size_um: float = 0.0,
    n_cpus: int = 0,
    device: str = "cpu",
    machine: str = "",
    n_nodes: int = 1,
    shard_gpus: str = "",
    indexer_backend: str = "c-omp",
    refine_backend: str = "c-omp",
    one_sol_per_vox: bool = True,
    scan_work_dir: str = "",
    num_files_per_scan: int = 0,
    skip_stages: str = "",
    resume_from: str = "",
    ignore_handbook_traps: bool = False,
) -> str:
    """Run Point-Focus (scanning) HEDM via midas-pipeline --scan-mode pf.

    PF-HEDM uses a focused line/point beam that steps across the sample,
    producing voxel-level 3D orientation maps with sub-beam spatial resolution.
    Requires n_scans > 1 (one .MIDAS.zip per scan position, discovered via
    the RawFolder / FileStem convention in Parameters.txt).

    Args:
        result_folder: Output directory.
        param_file: Parameters.txt with RawFolder, FileStem, nScans, etc.
        n_scans: Number of scan positions.
        scan_step_um: Y-step between scan positions in µm.
        beam_size_um: Beam half-width in µm (used for scan-position filter).
        n_cpus: CPU cores. 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
        device: "cpu", "cuda", or "mps".
        indexer_backend: "c-omp" (default; only backend current MIDAS accepts —
                         "python" was removed per handbook rule 10b and is rejected).
        refine_backend: "c-omp" (default; same — do not pass "python").
        one_sol_per_vox: One orientation per voxel (default True).
        scan_work_dir: ABSOLUTE dir for per-scan intermediates (zarr, Temp/AllPeaks,
                       reduction CSVs). **Critical:** if omitted, midas-pipeline writes
                       these INTO THE RAW DATA TREE next to the detector files (pf
                       capsule phase-3-run.md:46) — polluting /gdata. APEXA therefore
                       ALWAYS passes it, defaulting to <result_folder>/scan_work so
                       nothing is written beside the raw data.
        num_files_per_scan: Files per scan position. Pass it for a per-frame
                       TIFF/.h5 series (e.g. 1440); it defaults to 1 in midas-pipeline,
                       which silently yields a 0-voxel layer (pf capsule phase-3).
        skip_stages: Comma-separated stages to skip.
        resume_from: Stage name to restart from.

    Returns:
        JSON with status, grain count, orientation-map file path.
    """
    try:
        n_cpus, _cpu_note = _auto_cpus(n_cpus)
        print(f"[run_pf_hedm_workflow] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
        import shutil as _shutil
        result_path = Path(result_folder).expanduser().absolute()
        _work_preview = (Path(scan_work_dir).expanduser().absolute() if scan_work_dir
                         else result_path / "scan_work")
        _blocked = _guard_output_dir("run_pf_hedm_workflow", result_path, _work_preview)
        if _blocked:
            return _blocked
        result_path.mkdir(parents=True, exist_ok=True)
        _announce_output("run_pf_hedm_workflow", result_path, n_scans=n_scans, device=device)

        # Per-scan intermediates must NOT land in the raw data tree. midas-pipeline
        # writes them next to the raw detector files unless --scan-work-dir is an
        # ABSOLUTE path (pf capsule phase-3-run.md:46). Default it under the result
        # folder (the designated output area) and ALWAYS pass it, so a PF run never
        # scatters zarr/Temp/CSVs into /gdata beside the data.
        work_path = (Path(scan_work_dir).expanduser().absolute() if scan_work_dir
                     else result_path / "scan_work")
        work_path.mkdir(parents=True, exist_ok=True)

        valid, param_path = validate_file(param_file)
        if not valid:
            return format_result({"tool": "run_pf_hedm_workflow",
                                  "status": "error", "error": param_path})

        # Pre-dispatch handbook lint (same gate as FF/NF): hard-block on an
        # unambiguous PF parameter error (e.g. missing RingNumbers, which MIDAS's
        # own validator does not catch) unless ignore_handbook_traps=True.
        try:
            pf_traps = _lint_handbook_traps(param_path, "pf")
        except Exception:
            pf_traps = []
        _blockers = [t for t in pf_traps if t.get("severity") == "error"]
        if _blockers and not ignore_handbook_traps:
            for _t in pf_traps:
                _mark = {"error": "⛔", "warning": "⚠"}.get(_t["severity"], "ℹ")
                _sec = f" [{_t['section']}]" if _t.get("section") else ""
                print(f"  {_mark} {_t['key']}{_sec}: {_t['message']}", file=sys.stderr)
            return format_result({
                "tool": "run_pf_hedm_workflow",
                "status": "error",
                "error": (
                    "Blocked by handbook lint before dispatch — the PF parameter file "
                    "has an unambiguous error that would corrupt the run (see "
                    "handbook_traps). Fix the parameter file, or pass "
                    "ignore_handbook_traps=True to override. NOTHING was run."
                ),
                "handbook_traps": pf_traps,
            })

        _pipeline_bin = _shutil.which("midas-pipeline", path=midas_search_path())
        if not _pipeline_bin:
            return format_result({
                "tool": "run_pf_hedm_workflow",
                "status": "error",
                "error": "midas-pipeline not found. Install: pip install 'midas-suite[ff]'",
            })

        cmd = [
            _pipeline_bin, "run",
            "--scan-mode", "pf",
            "--params", param_path,
            "--result", str(result_path),
            "--n-scans", str(n_scans),
            "--n-cpus", str(n_cpus),
            "--device", device,
            "--indexer-backend", indexer_backend,
            "--refine-backend", refine_backend,
            # ALWAYS redirect per-scan work out of the raw data tree (absolute path).
            "--scan-work-dir", str(work_path),
        ]
        if num_files_per_scan and num_files_per_scan > 0:
            cmd += ["--num-files-per-scan", str(num_files_per_scan)]
        # Compute dispatch (see docs/ARCHITECTURE.md#remote-execution-and-compute): route to a GPU cluster.
        if machine:
            cmd += ["--machine", machine]
        if n_nodes and n_nodes > 1:
            cmd += ["--n-nodes", str(n_nodes)]
        if shard_gpus:
            cmd += ["--shard-gpus", shard_gpus]
        if scan_step_um > 0:
            cmd += ["--scan-step", str(scan_step_um)]
        if beam_size_um > 0:
            cmd += ["--beam-size", str(beam_size_um)]
        if one_sol_per_vox:
            cmd += ["--one-sol-per-vox", "1"]
        for stage in (skip_stages or "").split(","):
            if stage.strip():
                cmd += ["--skip", stage.strip()]
        if resume_from:
            cmd += ["--resume", "from", "--from", resume_from]

        cmd_str = " ".join(cmd)
        print(f"[PF-HEDM] {cmd_str}", file=sys.stderr)

        from apexa_result_integrity import output_snapshot, changed_outputs
        before = output_snapshot(result_path.glob("LayerNr_*/Grains.csv"))
        proc = await asyncio.to_thread(subprocess.run,
            cmd, capture_output=True, text=True, timeout=14400,
            env=get_midas_env(),
        )

        # midas-pipeline pf writes LayerNr_1/Grains.csv (per layer)
        layer_outputs = []
        candidates = sorted(result_path.glob("LayerNr_*/Grains.csv"))
        fresh = changed_outputs(candidates, before)
        for gf in fresh:
            lines = gf.read_text().splitlines()
            n = 0
            for line in lines:
                try:
                    float(line.replace(",", " ").split()[0])
                    n += 1
                except (ValueError, IndexError):
                    continue
            layer_outputs.append({"grains_file": str(gf), "n_grains": n})

        ok = proc.returncode == 0
        total_grains = sum(l["n_grains"] for l in layer_outputs)
        return format_result({
            "tool": "run_pf_hedm_workflow",
            "status": "success" if ok and total_grains > 0 else "warning" if ok else "error",
            "engine": "midas-pipeline --scan-mode pf",
            "command": cmd_str,
            "return_code": proc.returncode,
            "stdout": proc.stdout[-3000:] if proc.stdout else "",
            "stderr": proc.stderr[-2000:] if proc.stderr else "",
            "result_folder": str(result_path),
            "layer_outputs": layer_outputs,
            "total_grains": total_grains,
            "produced_fresh_output": bool(fresh),
            "stale_grains_on_disk": [str(p) for p in candidates if p not in fresh],
            "run_note": "" if total_grains > 0 else "No fresh nonempty grain reconstruction was produced; existing results were not counted.",
        })

    except subprocess.TimeoutExpired:
        return format_result({"tool": "run_pf_hedm_workflow", "status": "error",
                              "error": "Pipeline timed out (>4 h)."})
    except Exception as e:
        return format_result({"tool": "run_pf_hedm_workflow",
                              "status": "error", "error": str(e)})

@mcp.tool()
async def run_ff_calibration(
    param_file: str,
    calibrant: str = "CeO2",
    use_omp: bool = True,
    fit_tilt: bool = True,
    fit_panel_shifts: bool = False
) -> str:
    """Run FF-HEDM detector calibration workflow.

    Calibrates detector parameters (distance, beam center, tilt) using
    a calibrant material with known diffraction pattern. In MIDAS v11 this
    runs the native-Python `midas-autocalibrate` CLI, which performs
    integrated tilt/BC/Lsd refinement, panel shifts, and outlier-ring
    rejection in a single call (falls back to the CalibrantIntegratorOMP
    C/OpenMP binary if the CLI is unavailable).

    For the higher-level "point at an image and go" calibration that
    auto-detects format/energy, prefer the `midas_auto_calibrate` tool.

    Args:
        param_file: Path to Parameters.txt file (must reference the calibrant
                    image via ImagePath, or have a sibling image).
        calibrant: Calibrant material (CeO2, LaB6, Si, etc.)
        use_omp: Deprecated (the native engine is always parallel).
        fit_tilt: Deprecated — tilt/BC/Lsd fitting is always-on in v11.
        fit_panel_shifts: Deprecated — panel shifts are always-on in v11.

    Returns:
        JSON with calibrated parameters and fit quality metrics
    """
    try:
        import shutil as _shutil
        valid, param_path = validate_file(param_file)
        if not valid:
            return format_result({"error": param_path, "status": "failed"})

        work_dir = Path(param_path).parent
        _announce_output("run_ff_calibration", work_dir, params=Path(param_path).name)
        results = {
            "tool": "run_ff_calibration",
            "workflow": "FF-HEDM Calibration",
            "steps": []
        }

        # MIDAS v11: detector calibration is the native-Python `midas-autocalibrate`
        # CLI (midas_calibrate package). It supersedes the archived C binaries
        # FitTiltBCLsdSample + CalibrantPanelShiftsOMP, doing integrated
        # tilt/BC/Lsd refinement + panel shifts + outlier-ring rejection in one
        # call. `fit_tilt`/`fit_panel_shifts` are now always-on inside the engine
        # and kept only for backward-compatible signatures.
        autocal_cli = _shutil.which("midas-autocalibrate", path=midas_search_path())
        if autocal_cli:
            cmd = [autocal_cli, param_path]
            cmd_str = " ".join(cmd)
            print(f"[FF-CAL] {cmd_str}", file=sys.stderr)
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=1800,
                cwd=str(work_dir), env=get_midas_env(),
            )
            results["engine"] = "midas-autocalibrate (native Python)"
            results["command"] = cmd_str
            results["steps"].append({
                "step": 1,
                "name": "Detector calibration (midas-autocalibrate)",
                "status": "completed" if proc.returncode == 0 else "failed",
                "calibrant": calibrant,
            })
            if proc.returncode != 0:
                results["status"] = "failed"
                results["error"] = (proc.stderr or proc.stdout or "")[-2000:]
                return format_result(results)
            results["stdout"] = (proc.stdout or "")[-2000:]
        else:
            # Fallback: CalibrantIntegratorOMP is the active C/OpenMP superset
            # (replaces both CalibrantPanelShiftsOMP and the separate tilt fit).
            exe = "CalibrantIntegratorOMP"
            print(f"[FF-CAL] midas-autocalibrate not on PATH; "
                  f"falling back to {exe} for {calibrant}", file=sys.stderr)
            result = run_midas_executable(exe, param_path, cwd=str(work_dir),
                                          timeout=600)
            results["engine"] = f"{exe} (C/OpenMP fallback)"
            results["steps"].append({
                "step": 1,
                "name": f"Calibrant fitting ({exe})",
                "status": "completed" if result["success"] else "failed",
                "calibrant": calibrant,
            })
            if not result["success"]:
                results["status"] = "failed"
                results["error"] = result.get(
                    "error", "Calibrant fitting failed")
                return format_result(results)

        # Try to read calibrated parameters
        calibrated_params = {}
        try:
            with open(param_path, 'r') as f:
                for line in f:
                    if line.strip() and not line.startswith('#'):
                        parts = line.split()
                        if len(parts) >= 2:
                            key = parts[0]
                            if key in ['Lsd', 'BC', 'tx', 'ty', 'tz', 'p0', 'p1', 'p2']:
                                calibrated_params[key] = ' '.join(parts[1:])
        except:
            pass

        results["status"] = "completed"
        results["calibrated_parameters"] = calibrated_params
        results["param_file"] = param_path

        return format_result(results)

    except Exception as e:
        return format_result({
            "tool": "run_ff_calibration",
            "status": "error",
            "error": str(e)
        })

@mcp.tool()
async def match_grains(
    grains_files: list,
    output_file: str = "matched_grains.csv",
    position_tolerance: float = 100.0,
    orientation_tolerance: float = 2.0,
    match_across_layers: bool = False,
    layer_spacing: float = None
) -> str:
    """Match grains across multiple datasets using Hungarian algorithm (v10).

    Uses match_grains.py to link grain IDs across load states, temperatures,
    or NF-HEDM layers using the Hungarian (linear sum assignment) algorithm.
    Supports both in-situ load matching and layer-to-layer stitching.

    Args:
        grains_files: List of Grains.csv files to match (in order)
        output_file: Output CSV with matched grain IDs across datasets
        position_tolerance: Max centroid distance for matching (microns)
        orientation_tolerance: Max misorientation for matching (degrees)
        match_across_layers: Match grains between NF-HEDM layers for stitching
        layer_spacing: Layer spacing in microns (required if match_across_layers=True)

    Returns:
        JSON with matching statistics and matched grain IDs
    """
    try:
        valid_files = []
        for gf in grains_files:
            valid, path = validate_file(gf)
            if valid:
                valid_files.append(path)
            else:
                return format_result({"error": f"File not found: {gf}", "status": "failed"})

        if len(valid_files) < 2:
            return format_result({"error": "Need at least 2 grains files", "status": "failed"})

        work_dir = Path(valid_files[0]).parent
        output_path = work_dir / output_file

        args = [
            "--files", *valid_files,
            "--output", str(output_path),
            "--positionTolerance", str(position_tolerance),
            "--orientationTolerance", str(orientation_tolerance)
        ]

        if match_across_layers:
            args.append("--matchLayers")
        if layer_spacing is not None:
            args.extend(["--layerSpacing", str(layer_spacing)])

        print(f"Matching grains across {len(valid_files)} datasets", file=sys.stderr)

        result = run_python_script("match_grains.py", args, cwd=str(work_dir), timeout=600)

        match_stats = {"n_datasets": len(valid_files), "datasets": valid_files}

        if output_path.exists():
            try:
                with open(output_path, 'r') as f:
                    match_stats["n_matched_grains"] = sum(1 for line in f) - 1
            except:
                pass

        return format_result({
            "tool": "match_grains",
            "status": "completed" if result["success"] else "failed",
            "workflow": "Grain Matching (Hungarian)",
            "execution": result,
            "parameters": {
                "n_datasets": len(valid_files),
                "position_tolerance_um": position_tolerance,
                "orientation_tolerance_deg": orientation_tolerance,
                "match_across_layers": match_across_layers
            },
            "statistics": match_stats,
            "output_file": str(output_path) if output_path.exists() else None
        })

    except Exception as e:
        return format_result({"tool": "match_grains", "status": "error", "error": str(e)})


# =============================================================================
# NF-HEDM RECONSTRUCTION TOOLS
# =============================================================================

@mcp.tool()
@idempotent(
    engine_identity=lambda kw: None,  # external engine build is not yet fingerprinted
    tool="run_nf_hedm_reconstruction",
    anchor=lambda kw: kw.get("result_folder") or "",
    salient=lambda kw: {k: kw.get(k) for k in (
        "param_file", "ff_seed_orientations", "do_image_processing",
        "start_layer", "end_layer", "min_confidence", "device", "dtype",
        "refine", "skip_validation", "install_dir", "ignore_handbook_traps")},
)
async def run_nf_hedm_reconstruction(
    param_file: str,
    result_folder: str = "",
    n_cpus: int = 0,
    device: str = "auto",
    ff_seed_orientations: bool = False,
    do_image_processing: bool = True,
    start_layer: int = 1,
    end_layer: int = 1,
    min_confidence: float = 0.6,
    resume_from: str = "",
    dtype: str = "auto",
    refine: str = "",
    skip_validation: bool = False,
    install_dir: str = "",
    ignore_handbook_traps: bool = False,
    force: bool = False,
) -> str:
    """Run NF-HEDM voxel-level microstructure reconstruction.

    Set force=True to bypass a previously completed run's idempotency record.

    Wraps `midas-nf-pipeline run` (pure-Python, from midas-suite). Produces a
    voxel orientation map — `<MicFileText>.mic` plus a consolidated
    `*_consolidated.h5` — from near-field diffraction images.

    Real stage order (single-resolution = NumLoops=0; multi-resolution driven
    by a `GridRefactor` triplet in the param file):
      preprocess (HKL list → seed orientations [FF Grains.csv or cache] → hex
      grid → tomo filter → grid mask → diffraction spots) → image_processing
      (ProcessImagesCombined, one pass per detector distance) → fitting
      (nm-triton on CUDA, else nm-batched) → parse_mic → consolidate
      [→ mic2grains for multi-layer]. Multi-resolution repeats loop_<k>_seeded
      → bad-voxel filter → loop_<k>_unseeded → binary merge per loop.

    Args:
        param_file: Path to NF-HEDM parameter file. Real keys (see the Au
                    example `NF_HEDM/Example/ps_au.txt`): DataDirectory (raw
                    image dir), nDistances, Lsd (one line per distance), BC
                    (two values per distance), tx/ty/tz, px, NrPixels,
                    MaxRingRad, OmegaStart, OmegaStep, StartNr, EndNr,
                    NrFilesPerDistance, LatticeParameter (6 values), Wavelength,
                    SpaceGroup, Rsample, GridSize, MinConfidence, NrOrientations,
                    SaveNSolutions, MicFileBinary, MicFileText. Inline `# ...`
                    comments after a value are tolerated by the run-path reader
                    but crash the final consolidation stage, so this tool
                    auto-strips them into a sanitized copy before running.
        result_folder: Output dir (overrides OutputDirectory in params).
                       Per-layer outputs go into <result_folder>/LayerNr_<N>/.
        n_cpus: CPU cores for image processing and orientation fitting. 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
        device: "auto" (CUDA if available, else CPU), "cpu", "cuda".
        ff_seed_orientations: Seed loop 0 from an FF-HEDM Grains.csv instead of
                    the packaged seedOrientations cache (default False = cache).
        do_image_processing: Run ProcessImagesCombined (default True). Set False
                    only when SpotsInfo.bin already exists in DataDirectory.
        start_layer: First layer number.
        end_layer: Last layer number.
        min_confidence: MinConfidence for the per-layer Mic2GrainsList run after
                    the last loop (default 0.6).
        resume_from: Stage label to restart from (e.g. "loop_1_seeded",
                    "loop_2_unseeded"); the tool auto-locates the pipeline H5.
        dtype: "auto" (fp32 on cuda/mps, fp64 on cpu), "fp32"/"float32",
               "fp64"/"float64". Only forwarded when not "auto".
        refine: Phase-2 refine strategy — "" (auto), "nm-triton", "nm-batched",
                "nm-serial", "lbfgs+nm", "lbfgs".
        skip_validation: Skip the midas-params preflight on the param file.
        install_dir: MIDAS install dir for the seedOrientations cache; defaults
                     to the detected MIDAS_PATH so cache-based seeding resolves.
        ignore_handbook_traps: Override the pre-dispatch NF handbook lint. By
                     default an `error`-severity trap (bad unit/convention that
                     would corrupt the run) hard-blocks before any compute;
                     set True to run anyway when the values are intentional.

    Returns:
        JSON with status, consolidated HDF5 path, voxel/grain counts (read from
        the consolidated H5), the mic files, and the command that was run.
    """
    try:
        n_cpus, _cpu_note = _auto_cpus(n_cpus)
        device = _concrete_device(device, "run_nf_hedm_reconstruction")
        print(f"[run_nf_hedm_reconstruction] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
        import shutil as _shutil
        valid, param_path = validate_file(param_file)
        if not valid:
            return format_result({"tool": "run_nf_hedm_reconstruction",
                                  "status": "error", "error": param_path})

        _nf_bin = _shutil.which("midas-nf-pipeline", path=midas_search_path())
        if not _nf_bin:
            return format_result({
                "tool": "run_nf_hedm_reconstruction",
                "status": "error",
                "error": (
                    "midas-nf-pipeline not found. "
                    "Install: pip install 'midas-suite' (includes midas-nf-pipeline)"
                ),
            })

        # Pre-dispatch handbook lint (NF) — parity with run_ff_hedm_full_workflow.
        # The NF parameter facts already exist (handbook_guardrails.load_param_facts
        # ("nf")); wire them in here so unit/convention traps (Euler-in-radians,
        # SkipFrame NF-vs-GE, SumFrames unit, dark group, degenerate bound pairs)
        # are caught BEFORE spending hours of NF compute, not after. Hard-block on
        # any `error`-severity trap unless the caller explicitly overrides.
        try:
            nf_traps = _lint_handbook_traps(param_path, "nf")
        except Exception:
            nf_traps = []
        _blockers = [t for t in nf_traps if t.get("severity") == "error"]
        if _blockers and not ignore_handbook_traps:
            for _t in nf_traps:
                _mark = {"error": "⛔", "warning": "⚠"}.get(_t["severity"], "ℹ")
                _sec = f" [{_t['section']}]" if _t.get("section") else ""
                print(f"  {_mark} {_t['key']}{_sec}: {_t['message']}", file=sys.stderr)
            return format_result({
                "tool": "run_nf_hedm_reconstruction",
                "status": "error",
                "error": (
                    "Blocked by handbook lint before dispatch — the NF parameter "
                    "file has an unambiguous unit/convention error that would "
                    "corrupt the run (see handbook_traps). Fix the parameter file, "
                    "or pass ignore_handbook_traps=True to override if the values "
                    "are intentional. NOTHING was run."
                ),
                "handbook_traps": nf_traps,
            })

        # Sanitize inline "# ..." comments. The run-path param reader
        # (parse_parameters) keeps only the first token so it tolerates them,
        # but the final consolidation stage (extract_nf_params) joins all
        # trailing tokens and calls float() → a commented param crashes the run
        # AFTER hours of compute. Strip trailing " # ..." (whitespace-hash) into
        # a sanitized copy beside the original (preserves relative DataDirectory/
        # OutputDirectory resolution). Full-line "#" comments are left as-is.
        import re as _re
        _param_note = None
        run_param = param_path
        try:
            _orig = Path(param_path).read_text()
            _clean_lines, _changed = [], False
            for _ln in _orig.splitlines():
                _stripped = _re.sub(r"\s+#.*$", "", _ln)
                if _stripped != _ln and _ln.lstrip()[:1] != "#":
                    _changed = True
                _clean_lines.append(_stripped)
            if _changed:
                _san = Path(param_path).with_name(
                    Path(param_path).stem + ".apexa_clean" + Path(param_path).suffix)
                _san.write_text("\n".join(_clean_lines) + "\n")
                run_param = str(_san)
                _param_note = (
                    f"stripped inline '#' comments → {_san.name} "
                    "(would otherwise crash the consolidation stage)")
        except Exception:
            pass  # non-fatal — fall back to the original param file

        cmd = [
            _nf_bin, "run",
            run_param,
            "--n-cpus", str(n_cpus),
            "--device", device,
            "--start-layer", str(start_layer),
            "--end-layer", str(end_layer),
            "--min-confidence", str(min_confidence),
        ]
        if result_folder:
            rp = Path(result_folder).expanduser().absolute()
            _blocked = _guard_output_dir("run_nf_hedm_reconstruction", rp)
            if _blocked:
                return _blocked
            rp.mkdir(parents=True, exist_ok=True)
            _announce_output("run_nf_hedm_reconstruction", rp)
            cmd += ["--result-folder", str(rp)]
        else:
            rp = Path(param_path).parent

        if dtype and dtype != "auto":
            cmd += ["--dtype", dtype]
        if refine:
            cmd += ["--refine", refine]
        if skip_validation:
            cmd += ["--skip-validation"]
        # seedOrientations cache lookup needs a MIDAS install dir; default to the
        # detected MIDAS tree so cache-based seeding (the default) resolves.
        _inst = install_dir or (str(MIDAS_ROOT) if MIDAS_ROOT else "")
        if _inst and Path(_inst).exists():
            cmd += ["--install-dir", _inst]
        if ff_seed_orientations:
            cmd += ["--ff-seed-orientations"]
        if not do_image_processing:
            cmd += ["--no-image-processing"]
        if resume_from:
            # midas-nf-pipeline semantics: --restart-from takes a STAGE label
            # (e.g. "loop_1_seeded"); --resume takes a PATH to the pipeline H5
            # to read completed-stage state from. Passing the stage name to
            # --resume (the old behavior) was wrong and always failed. Point
            # --resume at the per-layer pipeline H5 if one exists so the engine
            # can reuse prior outputs; always pass the stage via --restart-from.
            # The NF pipeline H5 (provenance ledger with a pipeline_state group)
            # is the per-layer *_consolidated.h5; older builds also wrote
            # pipeline*.h5. Prefer the consolidated ledger.
            _state_h5 = (sorted(rp.glob("**/*_consolidated.h5"))
                         + sorted(rp.glob("**/pipeline*.h5"))
                         + sorted(rp.glob("**/*pipeline*.hdf5")))
            if _state_h5:
                cmd += ["--resume", str(_state_h5[0])]
            cmd += ["--restart-from", resume_from]

        cmd_str = " ".join(cmd)
        print(f"[NF-HEDM] {cmd_str}", file=sys.stderr)

        from apexa_result_integrity import output_snapshot, changed_outputs
        before = output_snapshot(p for p in rp.rglob("*") if p.suffix.lower() in (".h5", ".hdf5", ".mic", ".csv"))
        proc = await asyncio.to_thread(subprocess.run,
            cmd, capture_output=True, text=True, timeout=28800,
            env=get_midas_env(),
        )

        # Locate outputs. The mic map is <MicFileText>.mic (NOT "Grains.mic");
        # the consolidated map is *_consolidated.h5.
        all_h5 = sorted(rp.glob("**/*.h5")) + sorted(rp.glob("**/*.hdf5"))
        consolidated = [h for h in all_h5 if h.name.endswith("_consolidated.h5")]
        candidates = consolidated or all_h5
        candidates += sorted(rp.glob("**/*.mic")) + sorted(rp.glob("**/GrainsLayer*.csv"))
        fresh = changed_outputs(candidates, before)
        h5_files = [p for p in fresh if p.suffix.lower() in (".h5", ".hdf5")]
        mic_files = [p for p in fresh if p.suffix.lower() == ".mic"]
        grains_csvs = [p for p in fresh if p.suffix.lower() == ".csv"]

        # Authoritative voxel/grain counts come from the consolidated H5
        # (voxels/position single-res, or the largest multi_resolution loop).
        # Fall back to counting non-% lines in the mic map only if no H5.
        voxel_count, grain_count = None, None
        if h5_files:
            try:
                import h5py as _h5py
                with _h5py.File(str(h5_files[0]), "r") as _f:
                    if "voxels/position" in _f:
                        voxel_count = int(_f["voxels/position"].shape[0])
                    elif "multi_resolution" in _f:
                        voxel_count = max(
                            (int(_f[f"multi_resolution/{lp}/voxels/position"].shape[0])
                             for lp in _f["multi_resolution"]
                             if f"multi_resolution/{lp}/voxels/position" in _f),
                            default=0)
                    if "grains/grain_id" in _f:
                        grain_count = int(_f["grains/grain_id"].shape[0])
            except Exception:
                pass
        if voxel_count is None:
            voxel_count = 0
            for mic in mic_files:
                try:
                    voxel_count += sum(
                        1 for l in mic.read_text().splitlines()
                        if l.strip() and not l.startswith("%"))
                except Exception:
                    pass

        # Honest status (parity with run_ff_hedm_full_workflow): return_code 0
        # alone is NOT success. midas-nf-pipeline exits 0 for a skip-all/no-op run,
        # and a stale *.mic / *_consolidated.h5 from a prior run must never be
        # reported as this run's result. A real reconstruction must have produced
        # fresh output this run AND resolved >0 voxels.
        any_fresh = bool(fresh)

        if proc.returncode != 0:
            status, run_note = "error", ""
        elif (voxel_count or 0) > 0 and any_fresh:
            status, run_note = "success", ""
        elif any_fresh:
            status = "warning"
            run_note = (
                "midas-nf-pipeline wrote output this run but reconstructed 0 voxels "
                "— check MinConfidence, the seed orientations, the geometry "
                "(Lsd/BC/tilts) and image processing. Not a fabricated success.")
        else:
            status = "warning"
            run_note = (
                "midas-nf-pipeline exited 0 but produced NO new output this run — "
                "every stage was skipped or the run was a no-op. Any .mic / "
                "*_consolidated.h5 present is STALE (from a prior run) and is NOT "
                "counted as this run's result.")

        payload = {
            "tool": "run_nf_hedm_reconstruction",
            "status": status,
            "engine": "midas-nf-pipeline",
            "stale_outputs_on_disk": [str(p) for p in candidates if p not in fresh],
            "command": cmd_str,
            "return_code": proc.returncode,
            "stdout": proc.stdout[-3000:] if proc.stdout else "",
            "stderr": proc.stderr[-2000:] if proc.stderr else "",
            "result_folder": str(rp),
            "consolidated_h5": str(h5_files[0]) if h5_files else None,
            "mic_files": [str(m) for m in mic_files],
            "grains_layer_csvs": [str(g) for g in grains_csvs],
            "total_voxels": voxel_count,
            "total_grains": grain_count,
        }
        if run_note:
            payload["run_note"] = run_note
        # Surface non-blocking lint findings (warnings/info) so the operator sees
        # them even when nothing hard-blocked.
        if nf_traps:
            payload["handbook_traps"] = nf_traps
        if _param_note:
            payload["param_sanitized"] = _param_note
        return format_result(payload)

    except subprocess.TimeoutExpired:
        return format_result({"tool": "run_nf_hedm_reconstruction", "status": "error",
                              "error": "NF pipeline timed out (>8 h)."})
    except Exception as e:
        return format_result({"tool": "run_nf_hedm_reconstruction",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def refine_nf_parameters(
    param_file: str,
    multi_point: bool = False,
    row_nr: int = 0,
    n_cpus: int = 0,
    device: str = "auto",
    objective: str = "hard",
) -> str:
    """Refine NF-HEDM detector geometry on a calibrant (NF Handbook §7).

    Wraps `midas-nf-pipeline refine-params`, which optimizes the NF geometry
    (Lsd/distance, beam center, detector tilts tx/ty/tz, Wedge) against a
    known calibrant orientation before the full reconstruction. Paste the
    refined values back into the parameter file, then run
    run_nf_hedm_reconstruction.

    Single-point (default) refines at one voxel (row_nr). Multi-point uses the
    GridPoints defined in the parameter file — objective 'hard' maximizes
    FracOverlap with C-parity conventions (recommended); 'soft' uses an L-BFGS
    differentiable objective.

    Args:
        param_file: NF MIDAS parameter file (defines the calibrant, geometry
                    seed, and — for multi-point — GridPoints).
        multi_point: Use the GridPoints multi-point refinement (default False =
                     single-point at row_nr).
        row_nr: Voxel index for single-point refinement (ignored when
                multi_point=True). Default 0.
        n_cpus: CPU cores. 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
        device: "auto", "cpu", or "cuda". Default "auto".
        objective: "hard" (FracOverlap, C-parity — recommended) or "soft"
                   (L-BFGS). Only used when multi_point=True.

    Returns:
        JSON with any refined geometry values parsed from stdout (Lsd, BC,
        tx/ty/tz, Wedge) for pasting back, plus the raw stdout and command.
    """
    try:
        n_cpus, _cpu_note = _auto_cpus(n_cpus)
        device = _concrete_device(device, "refine_nf_parameters")
        print(f"[refine_nf_parameters] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
        import shutil as _shutil

        valid, ppath = _resolve_param_file(param_file)
        if not valid:
            return format_result({"tool": "refine_nf_parameters",
                                  "status": "error", "error": ppath})

        nf_bin = _shutil.which("midas-nf-pipeline", path=midas_search_path())
        if nf_bin:
            cmd = [nf_bin, "refine-params", ppath]
        else:
            py = find_midas_python()
            cmd = [py, "-c",
                   "import sys; from midas_nf_pipeline.cli import main; "
                   "sys.exit(main())",
                   "refine-params", ppath]

        if multi_point:
            cmd += ["--multi-point", "--objective", objective]
        else:
            cmd += ["--row-nr", str(row_nr)]
        cmd += ["--n-cpus", str(n_cpus), "--device", device]

        print(f"[NF-REFINE] {' '.join(cmd)}", file=sys.stderr)
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=7200,
            env=get_midas_env(),
        )

        if proc.returncode != 0:
            return format_result({
                "tool": "refine_nf_parameters",
                "status": "error",
                "error": "midas-nf-pipeline refine-params failed (see stderr).",
                "return_code": proc.returncode,
                "command": " ".join(cmd),
                "stdout": proc.stdout[-2000:] if proc.stdout else "",
                "stderr": proc.stderr[-3000:] if proc.stderr else "",
            })

        # Best-effort parse of refined geometry from stdout for pasting back.
        refined = {}
        _keys = {
            "Lsd": r"Lsd", "BC": r"BC", "tx": r"tx", "ty": r"ty",
            "tz": r"tz", "Wedge": r"Wedge",
        }
        for line in (proc.stdout or "").splitlines():
            for name, key in _keys.items():
                if name in refined:
                    continue
                m = re.search(
                    rf"\b{key}\b\s*[:=]?\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?"
                    r"(?:\s*,\s*-?\d+(?:\.\d+)?)*)", line)
                if m:
                    refined[name] = m.group(1).strip()

        return format_result({
            "tool": "refine_nf_parameters",
            "status": "success",
            "param_file": ppath,
            "mode": "multi-point" if multi_point else "single-point",
            "objective": objective if multi_point else None,
            "refined_geometry": refined,
            "command": " ".join(cmd),
            "stdout": proc.stdout[-6000:] if proc.stdout else "",
            "note": (
                "Paste the refined geometry back into the NF parameter file, then "
                "run run_nf_hedm_reconstruction. If refined_geometry is empty, "
                "read stdout — the fitter's output format may differ."
            ),
        })

    except subprocess.TimeoutExpired:
        return format_result({"tool": "refine_nf_parameters",
                              "status": "error",
                              "error": "NF parameter refinement timed out (>2 h)."})
    except Exception as e:
        return format_result({"tool": "refine_nf_parameters",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def convert_nf_to_dream3d(
    nf_mic_file: str,
    output_hdf5: str = "nf_dream3d.h5",
    include_strain: bool = False,
    voxel_size: float = 1.0
) -> str:
    """Convert NF-HEDM output to DREAM.3D format for visualization.

    Converts a MIDAS NF .mic voxel map to DREAM.3D HDF5 format for
    visualization in Paraview, DREAM.3D, or other 3D visualization tools.

    Args:
        nf_mic_file: Path to an NF-HEDM .mic file (e.g. <MicFileText>.mic)
        output_hdf5: Output HDF5 file name
        include_strain: Include strain tensor data (if available)
        voxel_size: Voxel size in microns

    Returns:
        JSON with conversion status and file information
    """
    try:
        # Validate input
        valid, mic_path = validate_file(nf_mic_file)
        if not valid:
            return format_result({"error": mic_path, "status": "failed"})

        work_dir = Path(mic_path).parent
        output_path = work_dir / output_hdf5
        _announce_output("convert_nf_to_dream3d", output_path, mic=Path(mic_path).name)

        # Build command for conversion utility
        args = [
            mic_path,
            str(output_path),
            "--voxel-size", str(voxel_size)
        ]

        if include_strain:
            args.append("--include-strain")

        print(f"Converting {mic_path} to DREAM.3D format", file=sys.stderr)

        result = run_python_script("nf_paraview_gen.py", args, cwd=str(work_dir))

        # Check output
        conversion_info = {
            "input_file": mic_path,
            "output_file": None,
            "conversion_successful": False
        }

        if output_path.exists():
            conversion_info["output_file"] = str(output_path)
            conversion_info["file_size_mb"] = output_path.stat().st_size / (1024 * 1024)
            conversion_info["conversion_successful"] = True

            # Try to read basic info from HDF5
            try:
                import h5py
                with h5py.File(output_path, 'r') as h5f:
                    conversion_info["hdf5_structure"] = list(h5f.keys())
            except:
                pass

        return format_result({
            "tool": "convert_nf_to_dream3d",
            "status": "completed" if result["success"] else "failed",
            "execution": result,
            "parameters": {
                "voxel_size_um": voxel_size,
                "include_strain": include_strain
            },
            "conversion": conversion_info,
            "usage_note": "Open in Paraview or DREAM.3D for 3D visualization"
        })

    except Exception as e:
        return format_result({
            "tool": "convert_nf_to_dream3d",
            "status": "error",
            "error": str(e)
        })

@mcp.tool()
async def overlay_ff_nf_results(
    ff_grains_file: str,
    nf_mic_file: str,
    output_plot: str = "ff_nf_overlay.png",
    slice_position: str = "middle",
    space_group: int = 225,
    min_confidence: float = 0.7,
    max_misorientation_deg: float = 1.0,
    phase: int = 1,
) -> str:
    """Compare one FF layer and one NF section using symmetry-aware orientations.

    Produces headless side-by-side maps, a per-NF-row match table, and a JSON
    receipt with hashes, exact denominators and ambiguity counts. Many NF rows
    can match one FF orientation. Seed row numbers are never treated as grain
    correspondence. Agreement measures consistency, not independent accuracy.

    Establish the same specimen, phase and MIDAS orientation frame first. NF
    Euler angles must be in radians. No spatial transform or frame search is
    fitted; positions remain unregistered. Shared reconstruction inputs need a
    separate provenance audit. Uses the installed midas_stress routines through
    APEXA_MIDAS_BIN/python (when configured), otherwise MIDAS_PYTHON or the
    detected MIDAS environment.

    Args:
        ff_grains_file: MIDAS Grains.csv with named orientation-matrix columns.
        nf_mic_file: Text MIDAS MIC with named Eul1/Eul2/Eul3 and Confidence columns.
        output_plot: Fresh .png or .pdf path in an analysis workspace, outside
            both input directories. Relative paths resolve from the working
            directory. Also writes .json and .matches.tsv beside this plot.
        slice_position: Legacy argument; only "middle" is supported. Supply a
            single FF layer and NF section explicitly; no 3D slicing is done.
        space_group: Crystal space group for symmetry (225 for FCC).
        min_confidence: Include NF rows with confidence >= this value.
        max_misorientation_deg: Angular tolerance for reported correspondence.
        phase: Phase number selected in both files.
    """
    try:
        if slice_position != "middle":
            raise ValueError("Supply one FF layer and NF section; 3D slice selection is not supported")
        from _ff_nf_compare import output_paths
        ff_path = Path(ff_grains_file).expanduser().resolve(strict=True)
        nf_path = Path(nf_mic_file).expanduser().resolve(strict=True)
        plot, receipt, table = output_paths(output_plot, (ff_path, nf_path))
        pinned_bin = os.environ.get("APEXA_MIDAS_BIN", "").strip()
        solver_python = str(Path(pinned_bin).expanduser() / "python") if pinned_bin else find_midas_python()
        if not Path(solver_python).is_file():
            raise ValueError(f"Configured MIDAS Python does not exist: {solver_python}")
        cmd = [solver_python, str(Path(__file__).with_name("_ff_nf_compare.py")),
               str(ff_path), str(nf_path), str(plot),
               "--space-group", str(space_group), "--min-confidence", str(min_confidence),
               "--max-misorientation-deg", str(max_misorientation_deg), "--phase", str(phase)]
        result = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, text=True,
            timeout=600, env=get_midas_env())
        if result.returncode != 0:
            return format_result({"tool": "overlay_ff_nf_results", "status": "failed",
                                  "return_code": result.returncode, "error": result.stderr[-6000:]})
        if not all(p.is_file() and p.stat().st_size > 0 for p in (plot, receipt, table)):
            raise RuntimeError("Comparison process returned without all three nonempty output artifacts")
        comparison = json.loads(receipt.read_text())
        import hashlib
        for path in (plot, table):
            if hashlib.sha256(path.read_bytes()).hexdigest() != comparison["artifacts_sha256"].get(str(path)):
                raise RuntimeError(f"Output hash mismatch: {path}")
        return format_result({"tool": "overlay_ff_nf_results", **comparison})
    except Exception as e:
        return format_result({"tool": "overlay_ff_nf_results", "status": "error", "error": str(e)})

# =============================================================================
# ADVANCED ANALYSIS TOOLS
# =============================================================================

@mcp.tool()
async def calculate_misorientation(
    grains_file: str,
    grain_id_1: int,
    grain_id_2: int,
    space_group: int = 225
) -> str:
    """Calculate misorientation angle between two grains.

    Computes the crystallographic misorientation angle and axis between
    two grains based on their orientation matrices.

    Args:
        grains_file: Path to Grains.csv file
        grain_id_1: First grain ID
        grain_id_2: Second grain ID
        space_group: Crystal space group number (default: 225 for FCC)

    Returns:
        JSON with misorientation angle, axis, and grain boundary character
    """
    try:
        valid, grains_path = validate_file(grains_file)
        if not valid:
            return format_result({"error": grains_path, "status": "failed"})

        # Read grains file and extract orientations
        grains_data = {}
        try:
            import csv
            with open(grains_path, 'r') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    gid = int(float(row.get('GrainID', row.get('grainId', -1))))
                    if gid in [grain_id_1, grain_id_2]:
                        # Extract Euler angles (column names vary)
                        euler_cols = ['EulerAngle1', 'EulerAngle2', 'EulerAngle3']
                        alt_cols = ['phi1', 'Phi', 'phi2']

                        euler = None
                        for col_set in [euler_cols, alt_cols]:
                            if all(c in row for c in col_set):
                                euler = [float(row[c]) for c in col_set]
                                break

                        if euler:
                            grains_data[gid] = {
                                'grain_id': gid,
                                'euler_angles': euler
                            }
        except Exception as e:
            return format_result({
                "error": f"Failed to parse grains file: {e}",
                "status": "failed"
            })

        if grain_id_1 not in grains_data:
            return format_result({
                "error": f"Grain {grain_id_1} not found in file",
                "status": "failed"
            })

        if grain_id_2 not in grains_data:
            return format_result({
                "error": f"Grain {grain_id_2} not found in file",
                "status": "failed"
            })

        euler1 = grains_data[grain_id_1]['euler_angles']
        euler2 = grains_data[grain_id_2]['euler_angles']

        # Try to use MIDAS calcMiso utility
        args = [
            str(euler1[0]), str(euler1[1]), str(euler1[2]),
            str(euler2[0]), str(euler2[1]), str(euler2[2]),
            str(space_group)
        ]

        result = run_python_script("calcMiso.py", args)

        # Parse misorientation from output
        miso_angle = 0.0
        miso_axis = [0, 0, 0]

        if result["success"] and result.get("stdout"):
            # Try to parse output
            try:
                lines = result["stdout"].strip().split('\n')
                for line in lines:
                    if 'angle' in line.lower():
                        parts = line.split()
                        miso_angle = float(parts[-1])
                    elif 'axis' in line.lower():
                        parts = line.split()
                        miso_axis = [float(x) for x in parts[-3:]]
            except:
                pass

        # Classify grain boundary
        gb_type = "general"
        if miso_angle < 15:
            gb_type = "low-angle"
        elif 55 < miso_angle < 65 and space_group == 225:  # FCC
            # Check for special boundaries
            if abs(miso_angle - 60) < 5:
                gb_type = "Σ3 twin"
            elif abs(miso_angle - 38.9) < 2:
                gb_type = "Σ9"

        return format_result({
            "tool": "calculate_misorientation",
            "status": "completed" if result["success"] else "warning",
            "execution": result,
            "grain_pair": {
                "grain_1_id": grain_id_1,
                "grain_1_euler": euler1,
                "grain_2_id": grain_id_2,
                "grain_2_euler": euler2
            },
            "misorientation": {
                "angle_degrees": round(miso_angle, 3),
                "axis": [round(x, 4) for x in miso_axis],
                "space_group": space_group
            },
            "grain_boundary": {
                "type": gb_type,
                "classification": "Special" if "Σ" in gb_type else "Random"
            }
        })

    except Exception as e:
        return format_result({
            "tool": "calculate_misorientation",
            "status": "error",
            "error": str(e)
        })

# =============================================================================
# FORWARD SIMULATION (manuals/Forward_Simulation.md v11.0) — two C binaries:
#   FF: ForwardSimulationCompressed <ParameterFile> <nCPUs>
#   NF: simulateNF <ParameterFile> <InputMicFile> <OutputPrefix> [nCPUs]
# Both are C executables (FF_HEDM/bin, NF_HEDM/bin) — NOT pip entry points — so
# they require a built MIDAS clone (MIDAS_PATH) and run through
# run_midas_executable (which sets DYLD/LD paths via get_midas_env()).
# Methodology/traps inject via the midas-forward-sim skill (skill_registry).
# =============================================================================

def _fwdsim_remote_guard(tool: str, *data_paths: str, host: str = ""):
    """Fail-closed locality guard for the forward-sim C binaries.

    The simulators write their outputs next to the input param/grain files, so a
    wrong-host run silently writes to the wrong filesystem. These binaries are
    also not guaranteed to be *built* on a pip-only analysis host, and shipping a
    bare binary name over SSH is unverified. So — exactly like midas_auto_calibrate
    — when the data resolves to a remote host we REFUSE with an actionable message
    rather than simulate blind. Returns a format_result error string to return, or
    None when the run is local and may proceed.
    """
    d = decide_exec_host(*[p for p in data_paths if p], host=host)
    if d.get("error"):
        return format_result({"tool": tool, "status": "error",
                              "nothing_was_run": True,
                              "error": d.get("reason")})
    if d.get("is_remote"):
        _ch = d.get("host")
        return format_result({
            "tool": tool, "status": "error", "is_remote": True, "host": _ch,
            "nothing_was_run": True,
            "locality_reason": d.get("reason"),
            "diagnosis": d.get("diagnosis") or {},
            "if_this_is_the_data_host": (
                "Then this refusal is wrong and the registry name simply does not "
                "match this machine's hostname. Do NOT hand-drive the binary over "
                "run_remote_command (that bypasses the skill methodology and the "
                "output verifier). Set APEXA_FORCE_REMOTE_EXEC=0 (forces local) or "
                "APEXA_LOCAL_HOSTNAMES=<registry name for this host>, then re-run."),
            "error": (
                f"Simulation inputs resolve to remote host '{_ch}', but the forward-"
                "simulation C binaries are not routed over SSH (they are not pip "
                "entry points and may not be built on the data host). NOTHING was "
                "run — no wrong-host simulation was attempted. Options: (1) run the "
                "simulation on the analysis host directly, or (2) stage the param + "
                "input files locally and re-run this tool."),
        })
    return None


def _fwdsim_verify_outputs(files, run_start: float):
    """Classify simulation outputs as fresh (written this run) vs. stale.

    Honest-status contract: an output must be newer than the run start, else a
    pre-existing file from a prior run could be reported as this run's result.
    Returns (fresh, stale) lists of path strings. 2 s tolerance for coarse mtime.
    """
    fresh, stale = [], []
    for f in files:
        try:
            if f.stat().st_mtime >= run_start - 2:
                fresh.append(str(f))
            else:
                stale.append(str(f))
        except OSError:
            pass
    return fresh, stale


@mcp.tool()
async def run_forward_simulation(
    input_grains_file: str,
    param_file: str,
    output_prefix: str,
    n_cpus: int = 0,
    compressed: bool = True,
    scanning_mode: bool = False,
    host: str = ""
) -> str:
    """Far-field forward simulation (MIDAS `ForwardSimulationCompressed`).

    Simulates FF-HEDM detector images from a known microstructure (grain
    orientations/positions/strains) and experimental geometry — for testing
    reconstruction pipelines and validating experimental data. Follows
    manuals/Forward_Simulation.md §1: runs `ForwardSimulationCompressed
    <ParameterFile> <nCPUs>` and produces `<prefix>_scanNr_X.zip` (Zarr) plus
    an optional `SpotMatrixGen.csv` (when `WriteSpots 1`). `hkls.csv` is
    auto-generated by the bundled `GetHKLList` (needs SpaceGroup/LatticeConstant/
    Wavelength in the param file). For NEAR-FIELD, use `run_nf_forward_simulation`.

    Args:
        input_grains_file: Input grain data — Grains.csv, EBSD text
            (X Y Z Eul1 Eul2 Eul3, degrees), .vtk, or .bin (written as InFileName).
        param_file: Parameters.txt with geometry/detector/material keywords.
        output_prefix: Base name for outputs (written as OutFileName).
        n_cpus: CPU threads for the simulation (manual's required 2nd argument;. 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
            best set to the machine's physical core count). Default 4.
        compressed: Retained for back-compat; the non-compressed binary was
            archived in v11, so this always uses ForwardSimulationCompressed.
        scanning_mode: Deprecated — PF/scanning simulation was removed in v11.
        host: Force a specific exec host (locality decision); normally unset.

    Returns:
        JSON with simulation status, output files, and freshness verification.
    """
    tool = "run_forward_simulation"
    temp_params = None
    try:
        n_cpus, _cpu_note = _auto_cpus(n_cpus)
        print(f"[run_forward_simulation] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
        # Validate inputs
        valid, grains_path = validate_file(input_grains_file)
        if not valid:
            return format_result({"tool": tool, "error": grains_path, "status": "failed"})

        valid, param_path = validate_file(param_file)
        if not valid:
            return format_result({"tool": tool, "error": param_path, "status": "failed"})

        # PF/scanning simulation was removed in MIDAS v11.
        if scanning_mode:
            return format_result({
                "tool": tool, "status": "error",
                "error": (
                    "Scanning/PF forward simulation (SimulateScanning) was removed "
                    "in MIDAS v11. For NEAR-FIELD simulation use "
                    "run_nf_forward_simulation (simulateNF). For PF, use the "
                    "differentiable forward model in midas_diffract "
                    "(midas_diffract.simulate_panel_zarrs) or run a PF pipeline on "
                    "real data via run_pf_hedm_workflow."
                ),
            })

        # Fail-closed locality guard (outputs land next to the data).
        guard = _fwdsim_remote_guard(tool, param_path, grains_path, host=host)
        if guard is not None:
            return guard

        # Outputs land next to the param file. If that is inside the data/ tree,
        # refuse — point the param file / outputs at an analysis folder instead.
        work_dir = Path(param_path).parent
        _blocked = _guard_output_dir(tool, work_dir)
        if _blocked:
            return _blocked
        _announce_output(tool, work_dir, params=Path(param_path).name,
                         prefix=output_prefix, n_cpus=n_cpus)

        # Rewrite the param file: set InFileName/OutFileName. The manual makes
        # both param KEYWORDS (the binary itself takes only <param> <nCPUs>), so
        # unlike the old replace-only pass we APPEND either keyword if the
        # template omitted it — otherwise a silent drop left the binary with no
        # input/output name.
        saw_in = saw_out = False
        temp_params = work_dir / "sim_params.txt"
        with open(param_path, 'r') as fin, open(temp_params, 'w') as fout:
            for line in fin:
                if line.startswith('InFileName'):
                    fout.write(f'InFileName {grains_path}\n'); saw_in = True
                elif line.startswith('OutFileName'):
                    fout.write(f'OutFileName {output_prefix}\n'); saw_out = True
                else:
                    fout.write(line)
            if not saw_in:
                fout.write(f'InFileName {grains_path}\n')
            if not saw_out:
                fout.write(f'OutFileName {output_prefix}\n')

        # Multi-scan precondition (manual §1.2.1.B): nScans>1 needs positions.csv
        # in the working directory. Surface it rather than let the binary fail.
        notes = []
        n_scans = 1
        try:
            for line in Path(param_path).read_text().splitlines():
                if line.strip().startswith('nScans'):
                    parts = line.split()
                    if len(parts) > 1:
                        n_scans = int(float(parts[1]))
        except (ValueError, OSError):
            pass
        if n_scans > 1 and not (work_dir / "positions.csv").exists():
            notes.append(
                f"nScans={n_scans} but positions.csv is missing from {work_dir} — "
                "the manual requires one sample-offset value per scan (microns).")

        exe = "ForwardSimulationCompressed"
        if not compressed:
            print("[FWD-SIM] non-compressed ForwardSimulation archived in v11; "
                  "using ForwardSimulationCompressed.", file=sys.stderr)
        print(f"Running {exe} simulation ({n_cpus} cpus)", file=sys.stderr)

        run_start = time.time()
        result = run_midas_executable(
            exe, str(temp_params), cwd=str(work_dir), timeout=1800,
            extra_args=[int(n_cpus)])

        # Output discovery per manual §1.3: <prefix>_scanNr_X.zip (Zarr) and the
        # optional SpotMatrixGen.csv. (The old *.tif/*.h5 globs never matched.)
        output_files = sorted(work_dir.glob(f"{output_prefix}_scanNr_*.zip"))
        if not output_files:  # fall back to any prefix-zip, in case of naming drift
            output_files = sorted(work_dir.glob(f"{output_prefix}*.zip"))
        spot_matrix = work_dir / "SpotMatrixGen.csv"
        # Only report the spot CSV if THIS run wrote it (else a prior run's file
        # would be claimed as ours). WriteSpots 1 regenerates it each run.
        sm_fresh, _ = _fwdsim_verify_outputs([spot_matrix], run_start)
        fresh, stale = _fwdsim_verify_outputs(output_files, run_start)

        simulation_info = {
            "input_grains": grains_path,
            "param_file": param_path,
            "temp_param_file_used": str(temp_params),
            "output_prefix": output_prefix,
            "n_cpus": int(n_cpus),
            "n_scans": n_scans,
            "simulation_mode": "FF-HEDM",
            "n_output_files": len(output_files),
            "output_files": [str(f) for f in output_files[:10]],
            "fresh_outputs": fresh,
            "stale_outputs": stale,
            "spot_matrix_csv": sm_fresh[0] if sm_fresh else None,
        }
        try:
            with open(grains_path, 'r') as f:
                simulation_info["n_grains_simulated"] = sum(1 for _ in f) - 1
        except OSError:
            pass

        # Honest status: the binary can exit 0 yet write nothing new. A fresh
        # output is either a new ZIP (images) or a new SpotMatrixGen.csv (the
        # intended WriteImage 0 / WriteSpots 1 path). Downgrade only when neither
        # is fresh, so a stale file from a prior run is never claimed as ours.
        if result["success"] and (fresh or sm_fresh):
            status = "completed"
            if not fresh and sm_fresh:
                notes.append(
                    "No new ZIP, but a fresh SpotMatrixGen.csv — consistent with "
                    "WriteImage 0 (spots only, no images).")
        elif result["success"]:
            status = "warning"
            notes.append(
                "Binary exited 0 but no output ZIP or SpotMatrixGen.csv is newer "
                "than run start — the simulation produced nothing this run (check "
                "geometry/WriteImage/WriteSpots and that the grain file has data).")
        else:
            status = "failed"

        payload = {
            "tool": tool,
            "status": status,
            "workflow": "Far-Field Forward Diffraction Simulation",
            "command": f"ForwardSimulationCompressed {Path(temp_params).name} {int(n_cpus)}",
            "execution": result,
            "simulation": simulation_info,
            "usage_note": "Use simulated data to test FF reconstruction pipelines",
        }
        if notes:
            payload["notes"] = notes
        return format_result(payload)

    except Exception as e:
        return format_result({"tool": tool, "status": "error", "error": str(e)})
    finally:
        if temp_params is not None and Path(temp_params).exists():
            try:
                Path(temp_params).unlink()
            except OSError:
                pass


@mcp.tool()
async def run_nf_forward_simulation(
    param_file: str,
    mic_file: str,
    output_prefix: str,
    n_cpus: int = 0,
    host: str = ""
) -> str:
    """Near-field forward simulation (MIDAS `simulateNF`).

    The NF counterpart to run_forward_simulation. Produces hit-count images
    (each pixel = how many diffraction spots illuminated it) — the format the NF
    reconstruction pipeline expects. Follows manuals/Forward_Simulation.md §2:
    runs `simulateNF <ParameterFile> <InputMicFile> <OutputPrefix> [nCPUs]`.

    Args:
        param_file: NF Parameters.txt — per-layer nDistances/Lsd/BC, omega
            (StartNr/EndNr/OmegaStart/OmegaStep/OmegaRange/BoxSize), material
            (SpaceGroup/LatticeParameter/Wavelength/MaxRingRad/RingsToUse),
            detector (NrPixelsY/Z/px/tilts/Wedge). See skill midas-forward-sim.
        mic_file: Input .mic microstructure. IMPORTANT: Euler angles must be in
            RADIANS (manual §2.3); the code converts to degrees internally.
        output_prefix: Base name. Produces `<prefix>`, `<prefix>.bin`,
            `SpotsInfo.bin`, `SimulatedSpots.csv`, and (WriteImage 1) `<prefix>.zip`.
        n_cpus: OpenMP threads (optional 4th arg; manual default 1). 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
        host: Force a specific exec host; normally unset.

    Returns:
        JSON with simulation status, output files, and freshness verification.
    """
    tool = "run_nf_forward_simulation"
    try:
        n_cpus, _cpu_note = _auto_cpus(n_cpus)
        print(f"[run_nf_forward_simulation] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
        valid, param_path = validate_file(param_file)
        if not valid:
            return format_result({"tool": tool, "error": param_path, "status": "failed"})

        valid, mic_path = validate_file(mic_file)
        if not valid:
            return format_result({"tool": tool, "error": mic_path, "status": "failed"})
        if not str(mic_path).lower().endswith(".mic"):
            # Not fatal (the binary reads by content) but almost always a mistake.
            print(f"[NF-SIM] warning: input {mic_path} is not a .mic file",
                  file=sys.stderr)

        guard = _fwdsim_remote_guard(tool, param_path, mic_path, host=host)
        if guard is not None:
            return guard

        # Outputs land next to the param file; refuse if that is inside data/.
        work_dir = Path(param_path).parent
        _blocked = _guard_output_dir(tool, work_dir)
        if _blocked:
            return _blocked
        _announce_output(tool, work_dir, params=Path(param_path).name,
                         mic=Path(mic_path).name, prefix=output_prefix, n_cpus=n_cpus)

        print(f"Running simulateNF ({n_cpus} cpus)", file=sys.stderr)
        run_start = time.time()
        # simulateNF <ParameterFile> <InputMicFile> <OutputPrefix> [nCPUs]
        result = run_midas_executable(
            "simulateNF", str(param_path), cwd=str(work_dir), timeout=3600,
            extra_args=[str(mic_path), str(output_prefix), int(n_cpus)])

        # Output discovery per manual §2.4.
        candidates = [
            work_dir / output_prefix,
            work_dir / f"{output_prefix}.bin",
            work_dir / "SpotsInfo.bin",
            work_dir / "SimulatedSpots.csv",
            work_dir / f"{output_prefix}.zip",
        ]
        present = [p for p in candidates if p.exists()]
        fresh, stale = _fwdsim_verify_outputs(present, run_start)

        simulation_info = {
            "param_file": param_path,
            "mic_file": mic_path,
            "output_prefix": output_prefix,
            "n_cpus": int(n_cpus),
            "simulation_mode": "NF-HEDM",
            "n_output_files": len(present),
            "output_files": [str(p) for p in present],
            "fresh_outputs": fresh,
            "stale_outputs": stale,
        }

        notes = []
        if result["success"] and fresh:
            status = "completed"
        elif result["success"] and not fresh:
            status = "warning"
            notes.append(
                "simulateNF exited 0 but no expected output is newer than run "
                "start — the simulation may have produced no spots (check geometry/"
                "RingsToUse/OmegaRange) or the .mic Euler angles may be in degrees "
                "instead of radians (manual §2.3).")
        else:
            status = "failed"

        payload = {
            "tool": tool,
            "status": status,
            "workflow": "Near-Field Forward Diffraction Simulation",
            "command": (f"simulateNF {Path(param_path).name} {Path(mic_path).name} "
                        f"{output_prefix} {int(n_cpus)}"),
            "execution": result,
            "simulation": simulation_info,
            "usage_note": "Use simulated hit-count data to validate NF reconstruction",
        }
        if notes:
            payload["notes"] = notes
        return format_result(payload)

    except Exception as e:
        return format_result({"tool": tool, "status": "error", "error": str(e)})

@mcp.tool()
async def extract_grain_centroids(
    nf_mic_file: str,
    output_csv: str = "grain_centroids.csv",
    min_grain_size: int = 100
) -> str:
    """Extract grain centroids from NF reconstruction.

    Identifies individual grains in NF-HEDM voxel data and calculates
    their centroids, volumes, and average orientations.

    Args:
        nf_mic_file: Path to an NF-HEDM .mic file (e.g. <MicFileText>.mic)
        output_csv: Output CSV file with centroid data
        min_grain_size: Minimum grain size in voxels

    Returns:
        JSON with grain statistics and centroid data
    """
    try:
        valid, mic_path = validate_file(nf_mic_file)
        if not valid:
            return format_result({"error": mic_path, "status": "failed"})

        work_dir = Path(mic_path).parent
        output_path = work_dir / output_csv
        _announce_output("extract_grain_centroids", output_path, mic=Path(mic_path).name)

        # MIDAS v11: the standalone NFGrainCentroids binary was removed. Grain
        # centroids/volumes/orientations are produced by Mic2GrainsList, exposed
        # as `midas-nf-pipeline mic2grains` (and run automatically at the end of
        # run_nf_hedm_reconstruction, which writes GrainsLayer*.csv). Prefer the
        # CLI; fall back to the legacy binary only if it somehow still exists.
        # mic2grains needs a NF parameter file: paramFN micFile outFile
        # [doNeighborSearch] [nCPUs] [minConfOverride] — auto-detect a sibling.
        import shutil as _shutil
        nf_cli = _shutil.which("midas-nf-pipeline", path=midas_search_path())
        legacy_bin = MIDAS_BIN / "NFGrainCentroids"
        if nf_cli and not legacy_bin.exists():
            nf_param = None
            for cand in ("Parameters.txt", "parameters.txt", "params.txt"):
                if (work_dir / cand).exists():
                    nf_param = str(work_dir / cand)
                    break
            if nf_param is None:
                hits = (sorted(work_dir.glob("*[Pp]arams*.txt")) +
                        sorted(work_dir.glob("ps_*.txt")))
                nf_param = str(hits[0]) if hits else None
            if nf_param is None:
                return format_result({
                    "tool": "extract_grain_centroids",
                    "status": "error",
                    "error": (
                        "midas-nf-pipeline mic2grains needs a NF parameter file "
                        "(LatticeConstant, SpaceGroup, etc.) alongside the .mic, "
                        "but none was found in "
                        f"{work_dir}. Provide one, or just use "
                        "run_nf_hedm_reconstruction — it writes GrainsLayer*.csv "
                        "(centroids + orientations) automatically."
                    ),
                })
            # mic2grains: paramFN micFile outFile doNeighborSearch nCPUs minConf
            cmd = [nf_cli, "mic2grains", nf_param, mic_path, str(output_path),
                   "0", "4", "0.6"]
            cmd_str = " ".join(cmd)
            print(f"[NF-CENTROIDS] {cmd_str}", file=sys.stderr)
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=600,
                cwd=str(work_dir), env=get_midas_env(),
            )
            result = {
                "success": proc.returncode == 0,
                "return_code": proc.returncode,
                "stdout": proc.stdout, "stderr": proc.stderr,
                "executable": "midas-nf-pipeline mic2grains",
                "error": (proc.stderr or proc.stdout or "")[-1000:]
                         if proc.returncode != 0 else "",
            }
        else:
            # Legacy fallback (v10 binary) — kept for old installations.
            temp_params = work_dir / "centroid_params.txt"
            with open(temp_params, 'w') as f:
                f.write(f"MicFile {mic_path}\n")
                f.write(f"OutputFile {output_csv}\n")
                f.write(f"MinGrainSize {min_grain_size}\n")
            print("Extracting grain centroids (legacy NFGrainCentroids)",
                  file=sys.stderr)
            result = run_midas_executable("NFGrainCentroids", str(temp_params),
                                          cwd=str(work_dir), timeout=600)

        # Parse output
        centroid_info = {
            "input_file": mic_path,
            "output_file": None,
            "n_grains_found": 0,
            "min_grain_size_voxels": min_grain_size
        }

        if output_path.exists():
            centroid_info["output_file"] = str(output_path)

            # Count grains
            try:
                with open(output_path, 'r') as f:
                    centroid_info["n_grains_found"] = sum(1 for line in f) - 1
            except:
                pass

            # Read some statistics
            try:
                import csv
                with open(output_path, 'r') as f:
                    reader = csv.DictReader(f)
                    volumes = []
                    for row in reader:
                        if 'Volume' in row:
                            volumes.append(float(row['Volume']))

                    if volumes:
                        centroid_info["grain_statistics"] = {
                            "mean_volume_voxels": round(np.mean(volumes), 1),
                            "median_volume_voxels": round(np.median(volumes), 1),
                            "total_volume_voxels": int(np.sum(volumes))
                        }
            except:
                pass

        # Clean up temp file
        if temp_params.exists():
            temp_params.unlink()

        return format_result({
            "tool": "extract_grain_centroids",
            "status": "completed" if result["success"] else "failed",
            "execution": result,
            "centroid_analysis": centroid_info
        })

    except Exception as e:
        return format_result({
            "tool": "extract_grain_centroids",
            "status": "error",
            "error": str(e)
        })

# =============================================================================
# DATA MANAGEMENT & UTILITIES
# =============================================================================

@mcp.tool()
async def batch_convert_ge_to_tiff(
    ge_folder: str,
    output_folder: str,
    file_pattern: str = "*.ge*",
    parallel: bool = True,
    n_processes: int = 4
) -> str:
    """Batch convert GE detector files to TIFF format.

    Converts proprietary GE detector format to standard TIFF images
    for processing with MIDAS or other tools.

    Args:
        ge_folder: Directory containing GE files
        output_folder: Output directory for TIFF files
        file_pattern: Glob pattern for GE files (e.g., "*.ge2", "*.ge3")
        parallel: Use parallel processing
        n_processes: Number of parallel processes

    Returns:
        JSON with conversion statistics
    """
    try:
        # Validate directories
        ge_path = Path(ge_folder).expanduser()
        if not ge_path.exists():
            return format_result({
                "error": f"GE folder not found: {ge_path}",
                "status": "failed"
            })

        output_path = Path(output_folder).expanduser()
        output_path.mkdir(parents=True, exist_ok=True)
        _announce_output("batch_convert_ge_to_tiff", output_path)

        # Find GE files
        ge_files = list(ge_path.glob(file_pattern))

        if not ge_files:
            return format_result({
                "warning": f"No files matching '{file_pattern}' found in {ge_path}",
                "status": "warning",
                "n_files_found": 0
            })

        print(f"Converting {len(ge_files)} GE files to TIFF", file=sys.stderr)

        # Build command
        args = [
            str(ge_path),
            str(output_path),
            "--pattern", file_pattern
        ]

        if parallel:
            args.extend(["--parallel", "--n-processes", str(n_processes)])

        result = run_python_script("GE2Tiff.py", args, timeout=3600)

        # Count output files
        tiff_files = list(output_path.glob("*.tif")) + list(output_path.glob("*.tiff"))

        conversion_stats = {
            "input_folder": str(ge_path),
            "output_folder": str(output_path),
            "n_input_files": len(ge_files),
            "n_output_files": len(tiff_files),
            "conversion_rate": len(tiff_files) / len(ge_files) if ge_files else 0,
            "parallel_processing": parallel,
            "n_processes": n_processes if parallel else 1
        }

        return format_result({
            "tool": "batch_convert_ge_to_tiff",
            "status": "completed" if result["success"] else "partial",
            "execution": result,
            "conversion": conversion_stats
        })

    except Exception as e:
        return format_result({
            "tool": "batch_convert_ge_to_tiff",
            "status": "error",
            "error": str(e)
        })

@mcp.tool()
async def create_midas_parameter_file(
    lattice_constants: list,
    space_group: int,
    detector_distance: float,
    beam_center: list,
    wavelength: float,
    omega_step: float,
    output_file: str = "Parameters.txt",
    pixel_size: float = 200.0,
    beam_thickness: float = 200.0,
    wedge: float = 0.0,
    detector_tilt: list = None,
    additional_params: dict = None
) -> str:
    """Generate MIDAS parameter file programmatically.

    Creates a properly formatted Parameters.txt file with validated
    crystallographic and experimental parameters.

    Args:
        lattice_constants: [a, b, c, alpha, beta, gamma] in Å and degrees
        space_group: Space group number (1-230)
        detector_distance: Sample-detector distance in microns
        beam_center: [x, y] beam center in pixels
        wavelength: X-ray wavelength in Angstroms
        omega_step: Rotation step in degrees
        output_file: Output parameter file name
        pixel_size: Detector pixel size in microns
        beam_thickness: Beam height in microns
        wedge: Wedge angle in degrees
        detector_tilt: [tx, ty, tz] detector tilt in degrees
        additional_params: Dictionary of additional parameters

    Returns:
        JSON with parameter file path and validation status
    """
    try:
        # Validate inputs
        if len(lattice_constants) != 6:
            return format_result({
                "error": "lattice_constants must be [a, b, c, alpha, beta, gamma]",
                "status": "failed"
            })

        if len(beam_center) != 2:
            return format_result({
                "error": "beam_center must be [x, y]",
                "status": "failed"
            })

        if not (1 <= space_group <= 230):
            return format_result({
                "error": "space_group must be between 1 and 230",
                "status": "failed"
            })

        if detector_tilt is None:
            detector_tilt = [0.0, 0.0, 0.0]

        if len(detector_tilt) != 3:
            return format_result({
                "error": "detector_tilt must be [tx, ty, tz]",
                "status": "failed"
            })

        output_path = Path(output_file).expanduser()
        _announce_output("create_midas_parameter_file", output_path)

        # Write parameter file
        with open(output_path, 'w') as f:
            f.write("# MIDAS Parameters File\n")
            f.write(f"# Generated by Beamline Assistant\n\n")

            # Crystal structure
            f.write("# Crystal Structure\n")
            lc = lattice_constants
            f.write(f"LatticeConstant {lc[0]:.6f} {lc[1]:.6f} {lc[2]:.6f} ")
            f.write(f"{lc[3]:.6f} {lc[4]:.6f} {lc[5]:.6f}\n")
            f.write(f"SpaceGroup {space_group}\n\n")

            # Detector configuration
            f.write("# Detector Configuration\n")
            f.write(f"Lsd {detector_distance:.4f}\n")
            f.write(f"BC {beam_center[0]:.4f} {beam_center[1]:.4f}\n")
            f.write(f"tx {detector_tilt[0]:.6f}\n")
            f.write(f"ty {detector_tilt[1]:.6f}\n")
            f.write(f"tz {detector_tilt[2]:.6f}\n")
            f.write(f"p0 0\n")  # Distortion parameters
            f.write(f"p1 0\n")
            f.write(f"p2 0\n")
            f.write(f"px {pixel_size:.4f}\n\n")

            # Experimental setup
            f.write("# Experimental Setup\n")
            f.write(f"Wavelength {wavelength:.6f}\n")
            f.write(f"Wedge {wedge:.6f}\n")
            f.write(f"OmegaStep {omega_step:.6f}\n")
            f.write(f"BeamThickness {beam_thickness:.4f}\n\n")

            # Analysis parameters (defaults)
            f.write("# Analysis Parameters\n")
            f.write("MinNrSpots 3\n")
            f.write("Completeness 0.8\n")
            f.write("OverAllRingToIndex 2\n\n")

            # Additional parameters
            if additional_params:
                f.write("# Additional Parameters\n")
                for key, value in additional_params.items():
                    f.write(f"{key} {value}\n")

        # Validate created file
        validation = {
            "file_created": output_path.exists(),
            "file_path": str(output_path),
            "file_size_bytes": output_path.stat().st_size if output_path.exists() else 0,
            "parameters_validated": True
        }

        # Read back and validate
        if output_path.exists():
            with open(output_path, 'r') as f:
                content = f.read()
                validation["contains_lattice"] = "LatticeConstant" in content
                validation["contains_spacegroup"] = "SpaceGroup" in content
                validation["contains_detector"] = "Lsd" in content and "BC" in content
                validation["contains_wavelength"] = "Wavelength" in content

        # Handbook trap lint (FF/NF Handbook = source of truth). This template
        # intentionally omits SkipFrame / MinPeakSNR / RingThresh / dark keys —
        # the lint reminds the caller to fill them in before an FF run.
        try:
            traps = _lint_handbook_traps(output_path, "ff")
        except Exception as _e:
            traps = []
        if traps:
            print("[create_midas_parameter_file] Handbook traps (FF/NF source of truth):",
                  file=sys.stderr)
            for t in traps:
                mark = {"error": "⛔", "warning": "⚠"}.get(t["severity"], "ℹ")
                sec = f" [{t['section']}]" if t.get("section") else ""
                print(f"  {mark} {t['key']}{sec}: {t['message']}", file=sys.stderr)

        return format_result({
            "tool": "create_midas_parameter_file",
            "status": "completed",
            "output_file": str(output_path),
            "validation": validation,
            "handbook_traps": traps,
            "parameters": {
                "lattice_constants": lattice_constants,
                "space_group": space_group,
                "detector_distance_um": detector_distance,
                "beam_center": beam_center,
                "wavelength_angstrom": wavelength,
                "omega_step_deg": omega_step
            }
        })

    except Exception as e:
        return format_result({
            "tool": "create_midas_parameter_file",
            "status": "error",
            "error": str(e)
        })

@mcp.tool()
async def validate_midas_installation(
    midas_path: str = None
) -> str:
    """Validate MIDAS installation and dependencies.

    Checks for required executables, Python packages, and configuration files.

    Args:
        midas_path: Path to MIDAS installation (default: ~/opt/MIDAS)

    Returns:
        JSON with installation validation results
    """
    try:
        # Determine MIDAS path
        if midas_path:
            midas_root = Path(midas_path).expanduser()
        else:
            midas_root = MIDAS_ROOT

        validation = {
            "midas_root": str(midas_root),
            "root_exists": midas_root.exists(),
            "executables": {},
            "python_modules": {},
            "dependencies": {},
            "overall_status": "unknown"
        }

        if not midas_root.exists():
            validation["overall_status"] = "failed"
            validation["error"] = f"MIDAS root directory not found: {midas_root}"
            return format_result({
                "tool": "validate_midas_installation",
                "validation": validation
            })

        # Resolve executables the SAME way APEXA actually locates them at run
        # time, so this preflight can never disagree with the runner and never
        # hard-codes one machine's layout. A MIDAS install can take several forms:
        #   * pip `midas-suite`  -> console scripts on PATH (APEXA_MIDAS_BIN) —
        #                           the preferred install; no repo clone at all
        #   * CMake build        -> <clone>/build/bin   (where ./build.sh writes)
        #   * classic make build -> <clone>/FF_HEDM/bin, <clone>/NF_HEDM/bin
        #   * flat install       -> <clone>/bin
        # Two complementary lookups cover every host:
        #   (1) shutil.which() against get_midas_env()'s PATH — this is the exact
        #       search APEXA uses to run binaries (APEXA_MIDAS_BIN first, then
        #       build/bin, then MIDAS/bin, then the system PATH), so it finds a
        #       pip/system install wherever it lives.
        #   (2) the conventional build-output dirs under the *supplied* midas_path,
        #       so validating a clone at a non-default location (not on PATH) also
        #       works, in any build layout.
        # (Checking only midas_root/bin was the bug: it produced a FALSE
        # "0/N executables -> rebuild MIDAS" halt on a perfectly good build/bin or
        # pip install.)
        import shutil as _shutil
        runtime_path = get_midas_env().get("PATH", "")
        bin_candidates = [
            midas_root / "build" / "bin",
            midas_root / "FF_HEDM" / "bin",
            midas_root / "NF_HEDM" / "bin",
            midas_root / "bin",
        ]
        # Also search any MIDAS_HOME-located build (the same dirs the runner
        # probes via midas_c_binary_dirs), so a native clone at a non-default
        # path validates too.
        for _d in midas_c_binary_dirs():
            if _d not in bin_candidates:
                bin_candidates.append(_d)
        existing_bins = [b for b in bin_candidates if b.exists()]
        bin_path = existing_bins[0] if existing_bins else bin_candidates[0]
        validation["bin_directory"] = str(bin_path)
        validation["bin_directories_searched"] = [str(b) for b in bin_candidates]
        validation["bin_resolution"] = "shutil.which(get_midas_env PATH) + build-output dirs"
        validation["bin_exists"] = bool(existing_bins) or bool(_shutil.which("ForwardSimulationCompressed", path=runtime_path))

        def _exe_exists(name: str) -> bool:
            """True if `name` is runnable: on APEXA's runtime PATH (pip/system
            install) OR present in a conventional build-output dir under
            midas_path. Matches how run_midas_executable / the pip CLIs resolve."""
            if _shutil.which(name, path=runtime_path):
                return True
            return any((b / name).exists() for b in bin_candidates)

        # MIDAS v11 reality: most workflows now run through pip-package CLIs /
        # in-process native engines (see native_packages above), NOT raw C
        # binaries. These binaries are only the C/OpenMP fallback path. Some
        # were archived in v11 (CalibrantPanelShiftsOMP, FitTiltBCLsdSample,
        # ForwardSimulation, SimulateScanning, NFGrainCentroids, GrainTracking,
        # CalcStrains) and GPU builds require CUDA (absent on macOS). Flagging
        # those as hard failures produced false alarms, so they're split out as
        # "optional" and reported separately.
        key_executables = [
            # FF-HEDM CPU (active in v11)
            "IndexerOMP", "FitPosOrStrainsOMP", "ProcessGrains",
            "GetHKLListZarr", "PeaksFittingOMPZarrRefactor",
            "CalibrantIntegratorOMP", "ForwardSimulationCompressed",
            # Calibration & Integration (active in v11)
            "IntegratorZarrOMP",
            # NF-HEDM (active in v11)
            "FitOrientationOMP", "GetHKLListNF",
            "MakeHexGrid", "ParseMic", "ProcessImagesCombined",
            "FitWedgeParallel",
        ]
        optional_executables = [
            # GPU builds (need CUDA; absent on macOS/CPU-only installs)
            "IndexerGPU", "FitPosOrStrainsGPU", "FitOrientationGPU",
            # Archived in v11 (superseded by CLIs / native engines)
            "CalibrantPanelShiftsOMP", "GrainTracking", "CalcStrains",
        ]

        for exe in key_executables:
            validation["executables"][exe] = _exe_exists(exe)
        validation["optional_executables"] = {
            exe: _exe_exists(exe) for exe in optional_executables
        }

        # --- Capability modes (route-aware preflight) --------------------------
        # APEXA routes to whatever MIDAS the host has, and the two install paths
        # provide DIFFERENT capabilities, so a single pass/fail is misleading:
        #   * pip `midas-suite` CLIs -> calibration, integration, FF/PF/NF/tomo
        #     reconstruction. Does NOT ship the forward-sim C binaries.
        #   * native C build         -> the full C binary set, and the ONLY source
        #     of forward simulation (ForwardSimulationCompressed / simulateNF).
        #     No pip CLI exists for forward sim.
        # Report each mode independently so a pip-only host reads as
        # "reconstruction ready" (not "rebuild MIDAS"), and forward sim is only
        # flagged when its C binaries are genuinely absent.
        recon_clis = ("midas-pipeline", "midas-nf-pipeline", "midas-calibrate-v2")
        pip_recon_ready = any(
            _shutil.which(c, path=midas_search_path()) for c in recon_clis
        )
        fwdsim_bins = {
            "ForwardSimulationCompressed": _exe_exists("ForwardSimulationCompressed"),
            "simulateNF": _exe_exists("simulateNF"),
        }
        fwdsim_ready = all(fwdsim_bins.values())
        validation["modes"] = {
            "pip_reconstruction": {
                "available": pip_recon_ready,
                "provides": "calibration, integration, FF/PF/NF/tomo reconstruction",
                "clis": list(recon_clis),
                "how": ("pip install 'midas-suite[all]', or point APEXA_MIDAS_BIN "
                        "at its bin/"),
            },
            "forward_simulation": {
                "available": fwdsim_ready,
                "binaries": fwdsim_bins,
                "requires": ("native C build — ForwardSimulationCompressed / "
                             "simulateNF are C-only, not shipped by pip midas-suite"),
                "how": ("build a MIDAS clone (./build.sh) and set MIDAS_PATH or "
                        "MIDAS_HOME"),
            },
        }

        # Check Python workflows (legacy scripts — may be superseded by pip packages)
        workflow_scripts = {
            "ff_MIDAS.py": midas_root / "FF_HEDM" / "ff_MIDAS.py",
            "pf_MIDAS.py": midas_root / "FF_HEDM" / "pf_MIDAS.py",
            "nf_MIDAS.py": midas_root / "NF_HEDM" / "nf_MIDAS.py",
            "match_grains.py": midas_root / "utils" / "match_grains.py",
            "AutoCalibrateZarr.py": midas_root / "utils" / "AutoCalibrateZarr.py"
        }

        for script, path in workflow_scripts.items():
            validation["python_modules"][script] = path.exists()

        # Check native pip packages (midas-suite — preferred over legacy scripts)
        try:
            from apexa_midas_native import native_engine_status
            native_status = native_engine_status()
            validation["native_packages"] = native_status
            n_installed = sum(1 for v in native_status.values() if v["installed"])
            n_total = len(native_status)
            validation["native_summary"] = (
                f"{n_installed}/{n_total} midas-suite packages installed"
            )
            # Report which CLIs are available
            import shutil as _sh
            for cli in ("midas-pipeline", "midas-autocalibrate",
                        "midas-integrate", "midas-calibrate"):
                validation[f"cli_{cli.replace('-', '_')}"] = bool(_sh.which(cli, path=midas_search_path()))
        except Exception as _ne:
            validation["native_packages"] = {"error": str(_ne)}

        # Check Python dependencies (both legacy and native paths)
        required_packages = [
            "numpy", "scipy", "matplotlib", "fabio",
            "h5py", "zarr", "numcodecs", "parsl", "numba"
        ]

        for package in required_packages:
            try:
                __import__(package)
                validation["dependencies"][package] = True
            except ImportError:
                validation["dependencies"][package] = False

        # Overall assessment
        exe_found = sum(validation["executables"].values())
        exe_total = len(validation["executables"])
        scripts_found = sum(validation["python_modules"].values())
        scripts_total = len(validation["python_modules"])
        deps_found = sum(validation["dependencies"].values())
        deps_total = len(validation["dependencies"])

        validation["statistics"] = {
            "executables": f"{exe_found}/{exe_total}",
            "python_scripts": f"{scripts_found}/{scripts_total}",
            "dependencies": f"{deps_found}/{deps_total}",
            "pip_reconstruction": "ready" if pip_recon_ready else "unavailable",
            "forward_simulation": "ready" if fwdsim_ready else "unavailable",
        }

        # Determine overall status (route-aware). A host is USABLE if EITHER
        # route works: the pip reconstruction CLIs, or a native C build. Forward
        # sim being unavailable is one missing capability (reported in `modes`),
        # not a broken install — so it no longer forces "insufficient" / a
        # blanket rebuild.
        deps_ok = deps_found >= deps_total * 0.8
        c_build_present = exe_found >= exe_total * 0.5
        any_mode = pip_recon_ready or c_build_present
        if (pip_recon_ready and fwdsim_ready and deps_ok) or (
                exe_found == exe_total and deps_found == deps_total):
            validation["overall_status"] = "excellent"
        elif any_mode and deps_ok:
            validation["overall_status"] = "good"
        elif any_mode:
            validation["overall_status"] = "partial"
        else:
            validation["overall_status"] = "insufficient"

        # Recommendations — honest and mode-specific (never a blanket "rebuild").
        validation["recommendations"] = []
        if not any_mode:
            validation["recommendations"].append(
                "No usable MIDAS found. Install the pip suite "
                "(pip install 'midas-suite[all]' and set APEXA_MIDAS_BIN), or "
                f"build a native clone (cd {midas_root} && ./build.sh)."
            )
        if not fwdsim_ready:
            validation["recommendations"].append(
                "Forward simulation unavailable: ForwardSimulationCompressed / "
                "simulateNF are C-only (not shipped by pip midas-suite). Build a "
                "native MIDAS clone (./build.sh) and set MIDAS_PATH or MIDAS_HOME. "
                "Calibration / integration / reconstruction are unaffected."
            )
        if deps_found < deps_total:
            validation["recommendations"].append(
                "Install missing Python packages: conda env create -f environment.yml"
            )

        # Check MIDAS Python packages (midas-params and midas-stress)
        validation["packages"] = {}
        midas_python = find_midas_python()
        for pkg_name, import_name in [
            ("midas_params", "midas_params"),
            ("midas_stress", "midas_stress"),
        ]:
            try:
                check = subprocess.run(
                    [midas_python, "-c", f"import {import_name}; print({import_name}.__version__)"],
                    capture_output=True, text=True, timeout=15,
                    env=get_midas_env(),
                )
                if check.returncode == 0:
                    validation["packages"][pkg_name] = {
                        "installed": True,
                        "version": check.stdout.strip(),
                    }
                else:
                    validation["packages"][pkg_name] = {"installed": False}
            except Exception:
                validation["packages"][pkg_name] = {"installed": False}

        pkgs_missing = [p for p, v in validation["packages"].items() if not v.get("installed")]
        if pkgs_missing:
            for pkg in pkgs_missing:
                validation["recommendations"].append(
                    f"Install {pkg}: pip install -e $MIDAS_PATH/packages/{pkg}"
                )

        return format_result({
            "tool": "validate_midas_installation",
            "validation": validation
        })

    except Exception as e:
        return format_result({
            "tool": "validate_midas_installation",
            "status": "error",
            "error": str(e)
        })

@mcp.tool()
async def verify_ff_reconstruction(
    result_folder: str,
    layers: str = ""
) -> str:
    """Independently verify an FF reconstruction's on-disk artifacts.

    Reads the artifacts under ``result_folder/LayerNr_<N>/`` and checks them
    against the FF Lab Notebook's documented silent-failure chains — WITHOUT
    running MIDAS or trusting the workflow's own summary. Surfaces the failure at
    its real cause, not the crash two stages downstream:
      • empty / all-zero InputAll.csv   → bad Width or collapsed BoxSize
      • 0 rows in SpotsToIndex.csv       → dead ω seed-window
      • 4-byte IndexBest*.bin            → indexer got 0 seeds → 0 grains
      • empty Data.bin/nData.bin, 0 Grains.csv rows

    Args:
        result_folder: FF result directory (holding LayerNr_<N> subdirs).
        layers: Optional comma-separated layer numbers (e.g. "0,1"); empty = all.

    Returns:
        JSON ``{status: ok|fail|incomplete|error, layers:[...], summary}``. Each
        check cites its notebook source. Deterministic, fail-open.
    """
    try:
        import handbook_guardrails as _hg
        layer_list = None
        if layers.strip():
            layer_list = [int(x) for x in re.split(r"[,\s]+", layers.strip()) if x]
        return format_result({
            "tool": "verify_ff_reconstruction",
            **_hg.verify_ff_outputs(result_folder, layer_list),
        })
    except Exception as e:
        return format_result({
            "tool": "verify_ff_reconstruction", "status": "error", "error": str(e)})


@mcp.tool()
async def get_midas_workflow_status(
    result_folder: str,
    workflow_type: str = "ff"
) -> str:
    """Check status of running MIDAS workflow.

    Monitors workflow progress by parsing log files and checking output files.

    Args:
        result_folder: Workflow result directory
        workflow_type: Workflow type (ff, nf, pf)

    Returns:
        JSON with current workflow status and progress
    """
    try:
        result_path = Path(result_folder).expanduser()

        if not result_path.exists():
            return format_result({
                "error": f"Result folder not found: {result_path}",
                "status": "not_found"
            })

        status = {
            "result_folder": str(result_path),
            "workflow_type": workflow_type.upper(),
            "status": "unknown",
            "progress": {},
            "output_files": [],
            "errors": []
        }

        # Check for log directory
        log_dirs = [result_path / "midas_log", result_path / "output"]
        log_dir = None
        for ld in log_dirs:
            if ld.exists():
                log_dir = ld
                break

        if log_dir:
            status["log_directory"] = str(log_dir)
            log_files = list(log_dir.glob("*.log"))
            status["n_log_files"] = len(log_files)

            # Parse latest log file for status
            if log_files:
                latest_log = max(log_files, key=lambda f: f.stat().st_mtime)
                status["latest_log"] = str(latest_log)

                try:
                    with open(latest_log, 'r') as f:
                        log_content = f.read()

                        # Look for completion markers
                        if "completed" in log_content.lower() or "finished" in log_content.lower():
                            status["status"] = "completed"
                        elif "error" in log_content.lower() or "failed" in log_content.lower():
                            status["status"] = "failed"
                            # Extract error lines
                            for line in log_content.split('\n'):
                                if 'error' in line.lower() or 'failed' in line.lower():
                                    status["errors"].append(line.strip())
                        elif "running" in log_content.lower() or "processing" in log_content.lower():
                            status["status"] = "running"

                        # Try to extract progress
                        for line in log_content.split('\n'):
                            if 'progress' in line.lower() or '%' in line:
                                status["progress"]["latest"] = line.strip()
                except:
                    pass

        # Check for output files based on workflow type
        if workflow_type.lower() == "ff":
            # FF-HEDM outputs
            output_patterns = [
                "LayerNr_*/GrainsReconstructed.csv",
                "*.MIDAS.zip",
                "Grains.csv"
            ]
        elif workflow_type.lower() == "nf":
            # NF-HEDM outputs (mic map is <MicFileText>.mic, not "Grains.mic")
            output_patterns = [
                "*.mic",
                "*_consolidated.h5",
                "GrainsLayer*.csv"
            ]
        else:
            output_patterns = ["*.csv", "*.mic"]

        for pattern in output_patterns:
            matches = list(result_path.glob(pattern))
            for match in matches:
                status["output_files"].append({
                    "file": str(match),
                    "size_kb": match.stat().st_size / 1024,
                    "modified": match.stat().st_mtime
                })

        status["n_output_files"] = len(status["output_files"])

        # If we found output files but no log info, assume completed
        if status["status"] == "unknown" and status["n_output_files"] > 0:
            status["status"] = "likely_completed"

        return format_result({
            "tool": "get_midas_workflow_status",
            "status_check": status
        })

    except Exception as e:
        return format_result({
            "tool": "get_midas_workflow_status",
            "status": "error",
            "error": str(e)
        })

# =============================================================================
# BASIC ANALYSIS TOOLS (from original server)
# =============================================================================

# =============================================================================
# FF-HEDM CALIBRATION (MIDAS Official)
# =============================================================================
# Tools moved to analysis_utilities_server.py:
# - detect_rings_quick (was: detect_diffraction_rings) - Custom NumPy diagnostic tool
# - identify_phases_basic (was: identify_crystalline_phases) - Basic phase matching
#
# This server now contains ONLY official MIDAS tools
# =============================================================================

def _read_param_value(param_path: Path, key: str) -> str | None:
    """Return the first whitespace-separated value for ``key`` in a MIDAS params file, or None."""
    try:
        for line in param_path.read_text().splitlines():
            s = line.strip()
            if not s or s.startswith('#'):
                continue
            parts = s.split(None, 1)
            if len(parts) == 2 and parts[0] == key:
                return parts[1].split('#', 1)[0].strip()
    except Exception:
        return None
    return None


def _resolve_image_transform(image_path: Path, user_arg: str,
                             params_file: Path | None) -> tuple[str, str]:
    """Pick the right ImTransOpt for calibration.

    Per MIDAS manual (manuals/README.md §Image Transformation), ImTransOpt is
    detector-mount specific — there is no extension-based rule. Resolution order:

      1. Explicit ``user_arg`` wins (honour what the operator said).
      2. ``ImTransOpt`` from the parameter file if present (re-use prior calibration).
      3. Sibling ``parameters.txt`` / ``Parameters.txt`` next to the image (auto-pick).
      4. Fall back to ``"0"`` (no transform) and emit a warning.

    Returns ``(transform_str, source)``. ``transform_str`` is "" when no override
    should be passed (i.e. params already has it). ``source`` is a short tag for
    diagnostics ("user" / "params" / "sibling" / "default-warned").
    """
    if user_arg:
        # Every other branch below announces what it picked; this one did not, so
        # the single case where the operator explicitly set ImTransOpt was the one
        # case with no confirmation in the log -- exactly when you most want it,
        # since a wrong transform produces a converged, wrong geometry.
        print(f"  ImTransOpt={user_arg.strip()} (explicit, from the caller)", file=sys.stderr)
        return user_arg.strip(), "user"

    # Check the explicit params file we're about to use
    if params_file and params_file.exists():
        v = _read_param_value(params_file, "ImTransOpt")
        if v is not None:
            print(f"  ImTransOpt={v} (from params {params_file.name})", file=sys.stderr)
            return "", "params"  # already in params, do not pass on CLI

    # Check sibling params files in the image directory
    for sibling_name in ("parameters.txt", "Parameters.txt", "params.txt"):
        sibling = image_path.parent / sibling_name
        if sibling.exists():
            v = _read_param_value(sibling, "ImTransOpt")
            if v is not None:
                print(f"  ImTransOpt={v} (auto-detected from {sibling.name})", file=sys.stderr)
                return v, "sibling"

    # Capsule-sourced station proposal from the data path (e.g. '…/data/varexE/…'
    # → 20-ID-E s20varex2 → ImTransOpt 1, cited to the capsule). This is a PROPOSAL,
    # not an auto-apply: the orientation can differ from the hutch (a 20-ID-E Varex in
    # the D-hutch orientation needs 2; bucsek_dec26, Peter 2026-12-08), so we surface
    # the cited value + warning and let the operator confirm — never silently default.
    try:
        import apexa_station as _station
        prop = _station.resolve_station(str(image_path))
    except Exception:  # noqa: BLE001 — fail open to the old default-0 behaviour
        prop = None
    if prop and prop.get("im_trans") is not None:
        print(f"  ⚠ ImTransOpt not in params/siblings. Capsule PROPOSES "
              f"{prop['im_trans']} for {prop['station']} ({prop['citation']}).", file=sys.stderr)
        print(f"    {prop['warning']}", file=sys.stderr)
        print(f"    CONFIRM the orientation before trusting the fit (pass im_trans= to override).", file=sys.stderr)
        return str(prop["im_trans"]), "capsule-proposed-confirm"

    print("  ⚠ ImTransOpt not specified and not found in params/siblings — defaulting to 0 (no transform).", file=sys.stderr)
    print("    If calibration fails or geometry looks wrong, verify ImTransOpt against a", file=sys.stderr)
    print("    physical fiducial (beam-stop wire, fiducial marker). See MIDAS manuals/README.md.", file=sys.stderr)
    return "0", "default-warned"


def _strip_empty_value_lines(param_path: Path):
    """Remove lines with a key but no value (e.g. 'Dark \\n') that crash ffGenerateZipRefactor.py."""
    try:
        lines = param_path.read_text().splitlines()
        cleaned = []
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                cleaned.append(line)
                continue
            parts = stripped.split(None, 1)
            if len(parts) == 1 and not stripped[0].isdigit():
                continue
            cleaned.append(line)
        param_path.write_text('\n'.join(cleaned) + '\n')
    except Exception:
        pass


# ── Calibrant integration postcondition (apexa_integration_check) ────────────
# 1-ID, Dec 2026 (GE5, LaB6): an excellent calibration was followed by a FLAT
# lineout (throwaway frame integrated) that nothing flagged; the agent then
# peak-fitted noise and reported railed fits as offsets. When the image is a
# calibrant and the param file states its lattice, check the lineout against
# the predicted rings before reporting success.
_POSTCONDITION_FAIL_VERDICTS = ("NO_SIGNAL", "OFFSET", "UNRELIABLE")


def _calibrant_in_name(name) -> str | None:
    """Calibrant named in a file name, token-bounded so 'Si'/'Au'/'W' do not
    match inside ordinary words ('tension', 'Aug', 'wire')."""
    low = Path(str(name)).name.lower()
    for nm in sorted(_CALIBRANT_DB, key=len, reverse=True):
        if re.search(r"(?<![a-z])" + re.escape(nm.lower()) + r"(?![a-z])", low):
            return nm
    return None


def _calibrant_postcondition(image_path, param_path, lineout_xy):
    """Run the calibrant lineout check when applicable. Returns the check dict,
    or None when the image is not a calibrant / the params state no lattice.
    Never raises (fail-open: an internal error comes back as verdict ERROR)."""
    try:
        if not lineout_xy:
            return None
        cal = _calibrant_in_name(image_path)
        if not cal:
            return None
        import apexa_integration_check as _ic
        if not _ic.has_calibrant_lattice(param_path):
            return None
        return _ic.check_calibrant_lineout(str(lineout_xy), str(param_path),
                                           calibrant=cal)
    except Exception as e:  # fail-open
        return {"check": "calibrant_lineout", "verdict": "ERROR",
                "message": f"postcondition check could not run: {type(e).__name__}: {e}"}


def _apply_calibrant_postcondition(payload: dict, image_path, param_path) -> dict:
    """Attach ``postcondition`` to an integration payload; a failing verdict
    downgrades ``success`` to ``warning`` and leads the message with the check's."""
    try:
        if not isinstance(payload, dict) or payload.get("status") != "success":
            return payload
        pc = _calibrant_postcondition(image_path, param_path, payload.get("lineout_xy"))
        if pc is None:
            return payload
        payload["postcondition"] = pc
        if pc.get("verdict") in _POSTCONDITION_FAIL_VERDICTS:
            payload["status"] = "warning"
            payload["message"] = (f"POSTCONDITION {pc['verdict']}: {pc.get('message', '')} "
                                  f"| {payload.get('message', '')}").strip(" |")
        elif pc.get("verdict") == "ERROR":
            payload["postcondition_note"] = ("calibrant lineout check did not run; "
                                             "integration result is unverified")
    except Exception as e:  # never break the tool on the check
        payload["postcondition_note"] = f"calibrant lineout check failed: {e}"
    return payload


@mcp.tool()
async def verify_calibrant_integration(
    lineout_file: str,
    param_file: str,
) -> str:
    """Independently check a calibrant 1-D lineout against its predicted rings.

    Reads ``lineout_file`` (``*_lineout.xy``: 2θ in degrees, intensity) and the
    MIDAS parameter file (Wavelength, LatticeConstant, SpaceGroup, Lsd, px) and,
    for every allowed cubic reflection (SG 221/225/227/229) inside the lineout
    range, tests (a) whether a peak is present at all and (b) where it is —
    pseudo-Voigt + linear-background fit in a window sized from the ring spacing.
    A fitted centre in the outer quarter of its window is ``edge_railed`` and is
    NOT an offset. Run this BEFORE writing any peak-fit script on a calibrant
    lineout.

    Verdicts: PASS (peaks present, median |offset| < 0.25 px) | NO_SIGNAL (no
    peaks at predicted rings — wrong frame/SkipFrame, wrong dark, or wrong data
    location, NOT geometry) | OFFSET (peaks displaced — geometry) | UNRELIABLE
    (most fits railed) | NOT_CHECKED | ERROR.

    Args:
        lineout_file: integrated calibrant lineout (*_lineout.xy).
        param_file: MIDAS parameter file used for the integration.

    Returns:
        JSON with verdict, ring counts, median offset (px, deg), per-ring detail.
    """
    try:
        import apexa_integration_check as _ic
        for f in (lineout_file, param_file):
            if not Path(f).expanduser().is_file():
                return format_result({"tool": "verify_calibrant_integration",
                                      "status": "error", "error": f"file not found: {f}"})
        res = await asyncio.to_thread(
            _ic.check_calibrant_lineout, str(Path(lineout_file).expanduser()),
            str(Path(param_file).expanduser()),
            calibrant=_calibrant_in_name(lineout_file) or "")
        v = res.get("verdict")
        status = ("success" if v == "PASS" else
                  "error" if v == "ERROR" else
                  "incomplete" if v == "NOT_CHECKED" else "warning")
        return format_result({"tool": "verify_calibrant_integration",
                              "status": status, **res})
    except Exception as e:
        return format_result({"tool": "verify_calibrant_integration",
                              "status": "error", "error": str(e)})


def _report_elapsed(fn):
    """Add measured wall time (``elapsed_s``) to a tool's JSON result.

    Users ask "how long did that take?" and the model could only answer from
    file timestamps (mostafaei_oct26: a CPU pixel-map build took ~1 h unnoticed).
    """
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        t0 = time.monotonic()
        out = await fn(*args, **kwargs)
        try:
            data = json.loads(out)
        except (TypeError, ValueError):
            return out
        if isinstance(data, dict):
            data["elapsed_s"] = round(time.monotonic() - t0, 1)
            return format_result(data)
        return out
    return wrapper


@mcp.tool()
@_report_elapsed
async def midas_integrate_2d_to_1d(
    image_file: str,
    calibration_file: str = None,
    dark_file: str = None,
    result_folder: str = None,
    n_cpus: int = 0,
    convert_files: bool = True,
    bright_file: str = None,
    csv_output: bool = False,
    out_name: str = None,
    short_names: bool = True,
    r_min: float = None,
    r_max: float = None,
    r_bin_size: float = None,
    eta_min: float = None,
    eta_max: float = None,
    eta_bin_size: float = None,
    force_native: bool = False,
    output_format: str = "csv",
    mask_file: str = None,
) -> str:
    """Integrate a single 2D diffraction image to a 1D lineout, following the MIDAS manual.

    Engine order: ``midas-integrate-v2`` from the configured MIDAS env (manual
    calibrate-integrate §5, with a detector mask) → native midas_integrate (GPU
    only) → C++ integrator.py. The result's ``engine`` says which one ran.

    calibration_file is optional — if omitted, auto-searches the image directory for
    refined_MIDAS_params*.txt produced by midas_auto_calibrate.

    v11 executable chain:
      integrator.py (FF_HEDM/workflows/) → IntegratorZarrOMP

    Outputs written to result_folder (default: image_dir/integration/):
      *_lineout.xy   — 2θ (degrees) vs intensity text file
      *_lineout.bin  — binary lineout
      <stem>.zarr.zip — caked output (GSAS-II compatible; short-name default)
      *_lineouts.csv / *_REtaMap.csv — when csv_output=True
      Map.bin / nMap.bin / maskMap.bin — geometry maps (generated once)

    Args:
        image_file: Path to 2D diffraction image (.tif/.tiff, .ge/.ge1-.ge5, .h5/.hdf5, .zip)
        calibration_file: MIDAS parameter file (refined_MIDAS_params*.txt). Auto-detected if omitted.
        dark_file: Optional dark field image for background subtraction
        result_folder: Output directory (default: <image_dir>/integration)
        n_cpus: OMP threads for IntegratorZarrOMP (default: 4). 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
        convert_files: Convert input to Zarr before integrating (default: True)
        bright_file: Optional bright/flat-field image; integrated profiles embedded under processed/bright/ in zarr (v11, issue #20)
        csv_output: Also export per-frame lineouts and REtaMap as CSVs (v11, issue #23)
        out_name: Override the output zarr stem (single-file only — clobbers on multi-file)
        short_names: Use short v11 output naming (<stem>.zarr.zip). False = legacy suffix-stacking
        r_min, r_max, r_bin_size: Radial integration range overrides (pixels). Defaults: from params file.
        eta_min, eta_max, eta_bin_size: Azimuthal range overrides (degrees). Defaults: from params file.
        output_format: 'csv' (default; manual §5a, also writes lineout.bin /
            lineout_simple_mean.bin / Int2D.bin), or 'h5' (one HDF5 file with the
            1-D profiles), 'h5-stacked' (HDF5 with 2-D cakes + geometry maps;
            needs an HDF5 input), 'zarr', 'xye'. Non-csv formats cannot subtract
            a dark (the MIDAS batch integrator has no dark option) and are refused
            with dark_file set.
        mask_file: Detector mask TIFF (1 = masked). Default: MaskFile from the
            parameter file, else built from the image with read_image
            (return_mask=True), as the manual requires for detectors with gaps.
            'none' disables masking deliberately.
        force_native: Explicitly allow native integration above the default CPU
            pixel budget. Useful on CPU hosts with midas-suite but no legacy
            integrator.py. Can be slower; retain a bounded CPU/thread budget.
            Native errors are returned without switching engines in this mode.

    The agent SHOULD prompt the user to confirm R/eta ranges and result_folder before
    invoking this tool — those values control what 2θ window and azimuthal slice get
    integrated, which depends on what the user wants to study (specific rings, full eta,
    sub-sector, etc.). See midas-integrate SKILL.md for the recommended prompting flow.
    """
    n_cpus, _cpu_note = _auto_cpus(n_cpus)
    if force_native and (bright_file or csv_output or os.environ.get("APEXA_USE_NATIVE_MIDAS") == "0"):
        return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                              "error": "force_native conflicts with disabled native integration or legacy-only bright/CSV options"})
    print(f"[midas_integrate_2d_to_1d] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
    # Binning is not APEXA's to choose either. r_bin_size / eta_bin_size and the
    # ranges set what the 1-D pattern IS; left unset they fall through to MIDAS
    # defaults that nobody saw, and two runs of "the same" integration can differ.
    # Beamline scientists asked for the same confirmation as the energy, for the
    # same reason: the parameter file is a statement, a default is an assumption.
    _int_need = []
    _calib_for_bins = calibration_file or ""
    for _arg, _key, _param, _desc in (
            (r_bin_size,   "RBinSize",   "r_bin_size",   "radial bin size (px)"),
            (eta_bin_size, "EtaBinSize", "eta_bin_size", "azimuthal bin size (deg)"),
    ):
        if _arg is not None:
            continue
        _in_file = False
        try:
            if _calib_for_bins and Path(_calib_for_bins).expanduser().exists():
                _in_file = _read_param_value(
                    Path(_calib_for_bins).expanduser(), _key) not in (None, "")
        except Exception:
            _in_file = False
        if not _in_file:
            _int_need.append({
                "parameter": _param,          # the tool argument to pass
                "param_file_key": _key,       # the parameter-file key it maps to
                "inferred_value": None,
                "inferred_from": "MIDAS built-in default",
                "why": (f"{_desc} was not given and is not in the parameter file, "
                        "so the integrator's own default would silently define the "
                        "pattern"),
            })
    if _int_need and not _assume_ok():
        return _needs_confirmation(
            "midas_integrate_2d_to_1d", _int_need,
            image=str(image_file), calibration_file=_calib_for_bins or None,
            hint=("Ask the beamline scientist for the radial and azimuthal "
                  "binning, or point calibration_file at a parameter file that "
                  "states RBinSize / EtaBinSize (a refined_MIDAS_params*.txt "
                  "from calibration normally does)."))

    try:
        image_path = Path(image_file).expanduser().absolute()

        if not image_path.exists():
            return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                  "error": f"Image not found: {image_path}"})

        # Auto-find calibration file if not provided
        if calibration_file is None:
            candidates = sorted(image_path.parent.glob("refined_MIDAS_params*.txt"),
                                key=lambda p: p.stat().st_mtime, reverse=True)
            if not candidates:
                return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                      "error": "No refined_MIDAS_params*.txt found in image directory. "
                                               "Run midas_auto_calibrate first, or pass calibration_file explicitly."})
            param_path = candidates[0]
            print(f"  Auto-detected calibration file: {param_path.name}", file=sys.stderr)
        else:
            param_path = Path(calibration_file).expanduser().absolute()
            if not param_path.exists():
                return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                      "error": f"Parameter file not found: {param_path}"})

        # Validate param file is actually a MIDAS parameter file (not CSV/JSON/etc.)
        if param_path.suffix.lower() in ('.csv', '.json', '.log', '.bin', '.h5', '.hdf', '.tif'):
            return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                  "error": f"Invalid parameter file: {param_path.name} (suffix {param_path.suffix}). "
                                           f"Use refined_MIDAS_params*.txt from midas_auto_calibrate."})
        try:
            with open(param_path) as f:
                param_text = f.read()
            if not any(kw in param_text for kw in ["Lsd", "Wavelength", "NrPixels", "BC "]):
                return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                      "error": f"Parameter file {param_path.name} is missing critical keys "
                                               f"(Lsd, Wavelength, NrPixels, BC). "
                                               f"Use refined_MIDAS_params*.txt from midas_auto_calibrate."})
        except UnicodeDecodeError:
            return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                  "error": f"Parameter file {param_path.name} is a binary file, not a text param file."})

        # Strip empty-value lines that crash ffGenerateZipRefactor.py
        _strip_empty_value_lines(param_path)

        # Guard the output folder BEFORE any engine runs. The default
        # (<image dir>/integration) lands inside the raw data tree when the image
        # is in a data/ folder; the v2 engine below writes there directly.
        _planned_out = (Path(result_folder).expanduser().absolute() if result_folder
                        else image_path.parent / "integration")
        _blocked = _guard_output_dir("midas_integrate_2d_to_1d", _planned_out)
        if _blocked:
            return _blocked

        # ── MIDAS manual engine (calibrate-integrate §5: midas-integrate-v2) ──
        _v2_fallback_reason = None
        _v2_ok_input = image_path.suffix.lower() in (".tif", ".tiff") or (
            output_format == "h5-stacked")
        if (not force_native and not bright_file and not csv_output
                and os.environ.get("APEXA_USE_MIDAS_V2", "1") != "0"):
            import apexa_integrate_v2 as _v2
            try:
                if not _v2_ok_input:
                    raise _v2.V2Unavailable(
                        f"midas-integrate-v2 reads TIFF here; {image_path.suffix} goes to "
                        "the older engines")
                _over = {k: v for k, v in (("RMin", r_min), ("RMax", r_max),
                                           ("RBinSize", r_bin_size), ("EtaMin", eta_min),
                                           ("EtaMax", eta_max), ("EtaBinSize", eta_bin_size))
                         if v is not None}
                _res = _v2.run(
                    image=image_path, params=param_path,
                    out_dir=_planned_out,
                    output_format=output_format,
                    dark=Path(dark_file).expanduser() if dark_file else None,
                    mask_file=mask_file, overrides=_over,
                    search_path=midas_search_path(), python=midas_bin_python(),
                    env=get_midas_env(),
                    timeout=int(os.environ.get("APEXA_INTEGRATE_TIMEOUT", "1800")))
                try:
                    _write_integration_outcome(Path(_res["result_folder"]), _res)
                except Exception as _e:   # manifest is best-effort; the run stands
                    _res["manifest_note"] = f"outcome manifest not written: {_e}"
                return format_result(_res)
            except _v2.V2Refused as e:
                return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                      "nothing_was_run": True, "error": str(e),
                                      "engine": "midas-integrate-v2"})
            except _v2.V2Unavailable as e:
                _v2_fallback_reason = str(e)
                print(f"[engine] midas-integrate-v2 unavailable: {e}", file=sys.stderr)
        if output_format != "csv":
            return format_result({
                "tool": "midas_integrate_2d_to_1d", "status": "error", "nothing_was_run": True,
                "error": (f"output_format={output_format!r} needs midas-integrate-v2, which "
                          f"could not run: {_v2_fallback_reason or 'disabled'}. The older "
                          "engines write zarr + lineout only.")})

        # ── Native engine attempt (Strategy C: PyTorch compute + dual-format) ──
        # Native-first: if midas_integrate is pip-installed (midas-suite),
        # run the pure-Python/PyTorch engine. Fall back to integrator.py
        # when the package is missing or the hardware/size gate fails.
        # Set APEXA_USE_NATIVE_MIDAS=0 to force the subprocess path.
        _native_disabled = os.environ.get("APEXA_USE_NATIVE_MIDAS") == "0"
        _native_fallback_reason = None
        if (not _native_disabled
                and not bright_file and not csv_output):
            try:
                from apexa_midas_native import (
                    native_integrate_2d_to_1d, MidasEngineUnavailable,
                )
                print("[engine] trying native midas_integrate first…",
                      file=sys.stderr)
                _out = (str(Path(result_folder).expanduser().absolute())
                        if result_folder
                        else str(image_path.parent / "integration"))
                # Hybrid by design (NOT force-pip): native PyTorch only when a
                # GPU/accelerator is present; on CPU hosts the native engine's
                # pixel-budget gate refuses and we fall through to the legacy
                # C++ integrator.py. This is deliberate — the C++ integrator is
                # the fast CPU path at batch scale (e.g. 1900+ frame echem
                # scans) AND matches the engine human pipelines use, keeping an
                # APEXA-vs-expert benchmark apples-to-apples. (Calibration, which
                # runs once, does force-pip; integration does not.)
                _native_request = dict(
                    image_file=str(image_path),
                    calibration_file=str(param_path),
                    dark_file=dark_file or "",
                    result_folder=_out,
                    out_name=out_name,
                    r_min=r_min, r_max=r_max, r_bin_size=r_bin_size,
                    eta_min=eta_min, eta_max=eta_max, eta_bin_size=eta_bin_size,
                    force_native=force_native,
                )
                result_dict = native_integrate_2d_to_1d(**_native_request)
                if _v2_fallback_reason:
                    result_dict["v2_fallback_reason"] = _v2_fallback_reason
                result_dict = _apply_calibrant_postcondition(
                    result_dict, image_path, param_path)
                return format_result(result_dict)
            except MidasEngineUnavailable as e:
                _native_fallback_reason = e.install_hint
                # MCP and scientific packages can live in different Python
                # environments. Use the configured MIDAS environment before
                # looking for legacy source-tree scripts.
                _solver_python = os.environ.get("APEXA_MIDAS_PYTHON") or midas_bin_python()
                if _solver_python and Path(_solver_python).resolve() != Path(sys.executable).resolve():
                    _env = dict(os.environ)
                    for _key in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH"):
                        _env.pop(_key, None)
                    _env.update(OMP_NUM_THREADS=str(n_cpus), MKL_NUM_THREADS=str(n_cpus),
                                OPENBLAS_NUM_THREADS=str(n_cpus))
                    try:
                        _worker = await run_subprocess(
                            [str(_solver_python), str(Path(__file__).with_name("_native_integration_runner.py"))],
                            input=json.dumps(_native_request), env=_env,
                            timeout=int(os.environ.get("APEXA_INTEGRATE_TIMEOUT", "1800")))
                        _result = json.loads(_worker.stdout)
                        if _worker.returncode == 0:
                            return format_result(_apply_calibrant_postcondition(_result, image_path, param_path))
                        _native_fallback_reason = _result.get("error", "Native integration worker failed")
                    except subprocess.TimeoutExpired:
                        return format_result({"tool": "midas_integrate_2d_to_1d", "status": "timeout",
                                              "error": "Configured native integration worker timed out and was stopped"})
                    except Exception as _exc:
                        _native_fallback_reason = f"Configured native integration failed: {type(_exc).__name__}: {_exc}"
                if force_native:
                    return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                          "error": _native_fallback_reason, "engine": "native"})
                print(f"[engine] native unavailable: {e.install_hint}",
                      file=sys.stderr)
                print("[engine] falling back to subprocess (integrator.py)",
                      file=sys.stderr)
            except Exception as e:
                _native_fallback_reason = f"native call raised {type(e).__name__}: {e}"
                if force_native:
                    return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                          "error": _native_fallback_reason, "engine": "native"})
                print(f"[engine] native call raised {type(e).__name__}: {e}",
                      file=sys.stderr)
                print("[engine] falling back to subprocess (integrator.py)",
                      file=sys.stderr)

        # Find integrator.py — v10 location: FF_HEDM/workflows/
        integrator_script = MIDAS_ROOT / "FF_HEDM" / "workflows" / "integrator.py"
        if not integrator_script.exists():
            return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                  "error": f"integrator.py not found at {integrator_script}",
                                  "native_fallback_reason": _native_fallback_reason,
                                  "hint": "If native integration was refused only for CPU image size, retry with force_native=True and a bounded CPU budget."})
        _warn_deprecated_cpp("integration: integrator.py")

        out_dir = Path(result_folder).expanduser().absolute() if result_folder \
                  else image_path.parent / "integration"
        # The default (image_path.parent/integration) lands INSIDE the data tree when
        # the image is in a data/ folder — refuse rather than pollute it.
        _blocked = _guard_output_dir("midas_integrate_2d_to_1d", out_dir)
        if _blocked:
            return _blocked
        out_dir.mkdir(parents=True, exist_ok=True)
        _announce_output("midas_integrate_2d_to_1d", out_dir)

        # Extract file number from basename only (not full path) to avoid
        # matching numbers in parent directories (e.g. /Users/b324240/ → 324240)
        basename = image_path.stem
        file_nr_match = re.search(r'(\d{6})', basename)
        file_nr = int(file_nr_match.group(1)) if file_nr_match else None

        midas_python = find_midas_python()
        _cpp_image, _clip_note = _clip_negative_float_tiff(image_path, out_dir)
        if _clip_note:
            print(f"  {_clip_note}", file=sys.stderr)
        cmd = [
            midas_python, str(integrator_script),
            "-paramFN",      str(param_path),
            "-dataFN",       str(_cpp_image),
            "-resultFolder", str(out_dir),
            "-nCPUsLocal",   str(n_cpus),
            "-nCPUs",        "1",
            "-mapDetector",  "1",
            "-convertFiles", "1" if convert_files else "0",
            "-writeMat",     "0",
            "-shortNames",   "1" if short_names else "0",
            "-csvOutput",    "1" if csv_output else "0",
        ]
        if file_nr is not None:
            cmd += ["-startFileNr", str(file_nr), "-endFileNr", str(file_nr)]
        if dark_file:
            dark_path = Path(dark_file).expanduser().absolute()
            if not dark_path.exists():
                return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                      "error": f"Dark file not found: {dark_path}"})
        # Which dark, and which dataset inside it: without -darkLoc the converter reads
        # exchange/dark, so a dark kept in exchange/data_dark (Varex) was silently not
        # subtracted (mpe_dec26: background 631k instead of ~800). Same lookup as the
        # classifier: explicit file (its non-blank dataset), a non-blank dark inside
        # the image, else the mean of the nearest separate before/after dark files.
        _dark_note = None
        if image_path.suffix.lower() in (".h5", ".hdf5", ".hdf", ".nxs") or dark_file:
            try:
                import apexa_pattern_classify as _PC
                _dk = _PC.resolve_dark(str(image_path), str(out_dir),
                                       dark_file=str(dark_path) if dark_file else "")
            except Exception as _exc:
                _dk = {"dark_file": str(dark_path) if dark_file else "", "dark_location": "",
                       "description": f"dark lookup failed ({_exc}); "
                                      + ("given file used as is" if dark_file else "no dark")}
            _dark_note = _dk.get("description")
            if _dk.get("dark_location"):
                cmd += ["-darkFN", str(image_path), "-darkLoc", _dk["dark_location"]]
            elif _dk.get("dark_file"):
                cmd += ["-darkFN", _dk["dark_file"]]
                if str(_dk["dark_file"]).lower().endswith((".h5", ".hdf5", ".hdf", ".nxs")):
                    cmd += ["-darkLoc", "exchange/data"]
            if _dark_note:
                print(f"  dark: {_dark_note}", file=sys.stderr)
        if bright_file:
            bright_path = Path(bright_file).expanduser().absolute()
            if not bright_path.exists():
                return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                      "error": f"Bright file not found: {bright_path}"})
            cmd += ["-brightFN", str(bright_path)]
        if out_name:
            cmd += ["-outName", str(out_name)]

        _tr_codes, _tr_source = _transform_for_params(param_path)
        if _tr_codes and not _read_param_value(param_path, "ImTransOpt"):
            cmd += ["ImTransOpt", " ".join(_tr_codes)]
            print(f"  ImTransOpt {' '.join(_tr_codes)} from {_tr_source} (the parameter "
                  "file does not record it)", file=sys.stderr)

        # Trailing parameter overrides — integrator.py treats unknown KEY VALUE pairs
        # at end of argv as parameter-file overrides written to a temp params copy.
        cmd += _mask_override(param_path, mask_file)
        for key, val in (("RMin", r_min), ("RMax", r_max), ("RBinSize", r_bin_size),
                         ("EtaMin", eta_min), ("EtaMax", eta_max),
                         ("EtaBinSize", eta_bin_size)):
            if val is not None:
                cmd += [key, str(val)]

        # integrator.py silently reuses any Map.bin in the result folder, whatever
        # geometry it was built for (apexa_detector_map). Verify or move it aside.
        import apexa_detector_map as _dmap
        _map_overrides = {"RMin": r_min, "RMax": r_max, "RBinSize": r_bin_size,
                          "EtaMin": eta_min, "EtaMax": eta_max, "EtaBinSize": eta_bin_size}
        _map_decision = _dmap.prepare(out_dir, param_path, _map_overrides)
        if _map_decision["action"] == "refuse":
            return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                  "nothing_was_run": True, "detector_map": _map_decision,
                                  "error": _map_decision["error"]})

        print(f"\n  $ {' '.join(cmd)}", file=sys.stderr)

        _run_t0 = time.time()
        result = subprocess.run(cmd, cwd=str(image_path.parent),
                                capture_output=True, text=True,
                                timeout=600, env=get_midas_env())
        if result.returncode == 0:
            _dmap.record(out_dir, param_path, _map_overrides)

        if result.returncode != 0:
            print(f"❌ Integration failed (exit {result.returncode})", file=sys.stderr)
            for line in result.stderr.strip().splitlines()[-20:]:
                print(f"  {line}", file=sys.stderr)
            return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                                  "error": f"integrator.py exited {result.returncode}",
                                  "stderr": result.stderr, "stdout": result.stdout})

        lineout = sorted(out_dir.glob("*_lineout.xy"), key=lambda p: p.stat().st_mtime, reverse=True)
        # v11 short-name default is <stem>.zarr.zip; legacy is *_caked.hdf.zarr.zip
        # Also catch *.MIDAS.zip output when input already had .zip extension (double-suffix bug)
        zarr_out = sorted(out_dir.glob("*.zarr.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not zarr_out:
            zarr_out = sorted(
                (p for p in out_dir.glob("*.zip") if not p.name.endswith(".old")),
                key=lambda p: p.stat().st_mtime, reverse=True
            )
        csv_files = sorted(out_dir.glob("*_lineouts.csv"), key=lambda p: p.stat().st_mtime, reverse=True) \
                    if csv_output else []

        # Verify before reporting: exit-0 with no lineout/zarr means the run did
        # NOT actually produce an integrated profile — report that, don't claim
        # success (and never fabricate an output filename). A lineout FILE that is
        # header-only (0 data rows) is an equally false success: the integrator can
        # exit 0 and write just the "# 2theta_deg  intensity" header when no pixel
        # falls in any 2θ bin — seen on real data when the calibration params file
        # has NrPixelsY/NrPixelsZ transposed or is missing the detector panel/mask
        # description, so the R-Eta map is empty (Map.bin ~64 bytes). Count rows.
        def _lineout_data_rows(p) -> int:
            try:
                n = 0
                with open(p) as _fh:
                    for _ln in _fh:
                        s = _ln.strip()
                        if s and not s.startswith("#"):
                            n += 1
                return n
            except Exception:
                return -1  # unreadable → unknown, don't over-claim
        lineout_rows = _lineout_data_rows(lineout[0]) if lineout else 0
        produced = bool(lineout or zarr_out)
        empty_lineout = bool(lineout) and lineout_rows == 0
        _fatal = (_integrator_fatal_lines(out_dir, result.stdout, result.stderr, _run_t0)
                  if (empty_lineout or not produced) else [])
        if _fatal:
            status = "error"
            message = ("integrator stopped early although it exited 0: "
                       + " | ".join(_fatal[-3:]))
            if any("TransformationOptions" in l for l in _fatal):
                message += (" — the parameter file needs a valid ImTransOpt (0, 1 or 2), "
                            "the same transform the calibration applied")
        elif not produced:
            status = "incomplete"
            message = ("integrator.py exited 0 but produced no *_lineout.xy / *.zarr.zip "
                       "in result_folder — treat as not integrated")
        elif empty_lineout:
            status = "incomplete"
            message = (f"integrator.py exited 0 and wrote {lineout[0].name}, but it has no "
                       "data rows (header only) — no pixels fell in any 2θ bin, so the "
                       "R-Eta map is empty. Verify the calibration params file: a common "
                       "cause is NrPixelsY/NrPixelsZ transposed or a missing detector "
                       "panel/mask description (DataType/NPanelsY/PanelSize/MaskFile).")
        else:
            status = "success"
            message = f"Integration complete. Lineout: {lineout[0].name}"
        payload = {
            "tool": "midas_integrate_2d_to_1d",
            "status": status,
            "input_image": str(image_path),
            "calibration_file": str(param_path),
            "result_folder": str(out_dir),
            "lineout_xy": str(lineout[0]) if lineout else None,
            "lineout_data_rows": lineout_rows if lineout else 0,
            "zarr_zip": str(zarr_out[0]) if zarr_out else None,
            "csv_files": [str(p) for p in csv_files] if csv_files else None,
            "message": message,
            "detector_map": _map_decision,
        }
        if _native_fallback_reason:
            # Why the native engine was not used (e.g. CUDA failed its smoke test).
            payload["native_fallback_reason"] = _native_fallback_reason
        if _v2_fallback_reason:
            payload["v2_fallback_reason"] = _v2_fallback_reason
        if _dark_note:
            payload["dark"] = _dark_note
        if _clip_note:
            payload["clipped"] = _clip_note
        payload = _apply_calibrant_postcondition(payload, image_path, param_path)
        _write_integration_outcome(out_dir, payload)
        return format_result(payload)

    except subprocess.TimeoutExpired:
        return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error",
                              "error": "integrator.py timed out (>10 min)"})
    except Exception as e:
        return format_result({"tool": "midas_integrate_2d_to_1d", "status": "error", "error": str(e)})


def _strip_all_suffixes(name: str) -> str:
    """Reduce a filename to its base frame id by removing ALL dotted suffixes —
    general, with no detector/format whitelist to maintain. A raw double
    extension and a single one collapse to the same base:
      'JL_0Nb_002603.vrx.h5'  → 'JL_0Nb_002603'
      'JL_0Nb_002603.vrx.xye' → 'JL_0Nb_002603'
      'JL_0Nb_002603.xye'     → 'JL_0Nb_002603'
      'scan_00042.ge3'        → 'scan_00042'
    This is what makes an APEXA output name match a reference name that used a
    different container extension, without assuming which extension either used.
    (Beamline frame ids use '_' separators, not bare dots, so this never eats a
    meaningful name part in practice; callers that key on this guard against the
    pathological collision by falling back to exact-name matching.)"""
    base = name
    while "." in base:
        stem = base.rsplit(".", 1)[0]
        if not stem:            # leading-dot / dotfile — leave it alone
            break
        base = stem
    return base


def _nearest_dark(image_path, dark_files):
    """Match a sample frame to its dark by file number — the dark_after_<n+1>
    convention: prefer the closest dark numbered >= the sample, else the nearest.
    Returns a Path or None."""
    m = re.search(r'(\d{6})', Path(image_path).stem)
    if not m or not dark_files:
        return None
    n = int(m.group(1))
    def _num(p):
        mm = re.search(r'(\d{6})', Path(p).stem)
        return int(mm.group(1)) if mm else -10**9
    after = [d for d in dark_files if _num(d) >= n]
    pool = after or list(dark_files)
    return min(pool, key=lambda d: abs(_num(d) - n))


def _probe_dark_dataset(h5_path, explicit=None, data_location=None):
    """Pick the HDF5 dataset in a dark file that actually holds nonzero frames.

    A fixed default path is wrong across layouts: some `.h5` darks store their
    frame at ``exchange/data`` (with ``exchange/data_dark`` absent), while others
    (e.g. the `dark_after_*.vrx.h5` files here) store the real counts at
    ``exchange/data_dark`` and leave ``exchange/data`` as a zero placeholder.
    Reading the wrong one yields ``darkMean 0.0`` — a silent no-op subtraction.

    Strategy: try candidates in order and return the FIRST that exists with a
    nonzero-mean first frame. An ``explicit`` path is tried first but is NOT
    trusted blindly — if it reads as all-zero we fall through to auto-detection
    (that is exactly the failure this guards against). Returns ``(path, mean)``
    where ``path`` is the chosen dataset (or the best-available fallback), and
    ``mean`` is its first-frame mean (None if nothing could be read).
    """
    cands = []
    for c in (explicit, "exchange/data_dark", data_location, "exchange/data", "exchange/dark"):
        if c and c.strip("/") not in {x.strip("/") for x in cands}:
            cands.append(c)
    try:
        import h5py
        import numpy as _np
    except Exception:
        return (explicit or data_location or "exchange/data", None)

    best_zero = None   # first existing-but-zero dataset, used only as last resort
    try:
        with h5py.File(str(Path(h5_path).expanduser()), "r") as h:
            for c in cands:
                key = c.strip("/")
                if key not in h:
                    continue
                dset = h[key]
                try:
                    frame = dset[0] if getattr(dset, "ndim", 2) == 3 else dset[()]
                    mean = float(_np.asarray(frame).mean())
                except Exception:
                    continue
                if mean != 0.0:
                    return ("/" + key, mean)
                if best_zero is None:
                    best_zero = ("/" + key, mean)
    except Exception:
        return (explicit or data_location or "exchange/data", None)
    if best_zero is not None:
        return best_zero
    return (explicit or data_location or "exchange/data", None)


def _in_file_dark_dataset(h5_path, explicit="", data_location=""):
    """Dataset inside an image file that holds a real dark, or "".

    Only dark-named datasets are candidates (``exchange/data_dark``,
    ``exchange/dark``, or the caller's ``explicit`` path) -- never the image's
    own data. A dataset that exists but reads all-zero is rejected: some
    layouts ship ``data_dark``/``data_white`` as zero placeholders, and
    subtracting one is a silent no-op.
    """
    try:
        import h5py
        import numpy as _np
    except Exception:
        return ""
    img_key = (data_location or "exchange/data").strip("/")
    cands = [c for c in (explicit, "exchange/data_dark", "exchange/dark") if c]
    try:
        with h5py.File(str(Path(h5_path).expanduser()), "r") as h:
            for c in cands:
                key = c.strip("/")
                if key == img_key or key not in h:
                    continue
                d = h[key]
                try:
                    frame = d[-1] if getattr(d, "ndim", 2) == 3 else d[()]
                    if float(_np.asarray(frame, dtype=float).mean()) != 0.0:
                        return key
                except Exception:
                    continue
    except Exception:
        return ""
    return ""


_FRAME_SUFFIXES = (".h5", ".hdf5", ".tif", ".tiff", ".zip")


def _series_frames(pat: str) -> list:
    """Frames named by ``pat``: a directory, a glob, or several of either
    separated by whitespace, commas or newlines (frames that live in different
    folders -- one per scan -- cannot be named by a single glob)."""
    import glob as _glob

    def _one(q):
        if Path(q).is_dir():
            return [p for p in Path(q).iterdir()
                    if p.suffix.lower() in _FRAME_SUFFIXES and p.is_file()]
        return [Path(p) for p in _glob.glob(q) if Path(p).is_file()]

    got = _one(pat)
    if not got and re.search(r"[\s,]", pat):
        for q in (t for t in re.split(r"[\s,]+", pat) if t):
            got += _one(q)
    return sorted(set(got))


@mcp.tool()
async def combine_detector_backgrounds(
    images: list = None,
    input_dir: str = "",
    pattern: str = "*.tiff",
    method: str = "mean",
    output_file: str = "",
    acquisition_context: str = "",
) -> str:
    """Combine a verified group of same-shape TIFF background frames.

    Writes a float32 TIFF plus a JSON provenance manifest. This computes a
    pixelwise mean or median only; it does not establish whether those frames
    are a detector dark, empty-beam background, or suitable for a sample with
    different exposure, attenuation, gain, or beam conditions.

    Supply either an explicit image list (kept in the supplied order) or a
    directory and glob. Review acquisition metadata and group matching frames
    before calling. The output may be passed as dark_file to
    midas_integrate_series only after confirming that the MIDAS runtime reads
    the generated TIFF and that pixelwise subtraction is the intended correction.
    """
    try:
        import hashlib as _hashlib
        import tifffile as _tifffile
        from datetime import datetime as _datetime, timezone as _timezone

        if method not in ("mean", "median"):
            raise ValueError("method must be 'mean' or 'median'")
        if images and input_dir:
            raise ValueError("provide images or input_dir, not both")
        if images:
            files = [Path(p).expanduser().absolute() for p in images]
            missing = [str(path) for path in files if not path.is_file()]
            if missing:
                raise ValueError(f"input TIFF not found: {missing[0]}")
        elif input_dir:
            directory = Path(input_dir).expanduser().absolute()
            if not directory.is_dir():
                raise ValueError(f"input_dir not found: {directory}")
            files = sorted(p for p in directory.glob(pattern) if p.is_file())
        else:
            raise ValueError("provide images=[...] or input_dir=...")
        if len(files) < 2:
            raise ValueError("at least two background frames are required")
        if len(files) > 100:
            raise ValueError("combine at most 100 TIFF frames per call")
        if len({p.resolve() for p in files}) != len(files):
            raise ValueError("images contains duplicate paths")
        non_tiff = [p.name for p in files if p.suffix.lower() not in (".tif", ".tiff")]
        if non_tiff:
            raise ValueError(f"expected TIFF input frames; got {non_tiff[0]}")

        if not output_file:
            raise ValueError("output_file is required; choose a derived-data path outside the raw input folder")
        destination = Path(output_file).expanduser().absolute()
        if destination.suffix.lower() not in (".tif", ".tiff"):
            raise ValueError("output_file must use .tif or .tiff")
        if destination.resolve() in {p.resolve() for p in files}:
            raise ValueError("output_file must not replace an input image")
        if destination.exists() or destination.with_suffix(destination.suffix + ".json").exists():
            raise ValueError(f"output already exists; choose a new output_file: {destination}")

        def _combine():
            reference_shape = None
            reference_dtype = None
            running_mean = None
            stack = [] if method == "median" else None
            input_records = []
            for index, path in enumerate(files):
                frame = np.asarray(_tifffile.imread(str(path)))
                if frame.ndim != 2:
                    raise ValueError(
                        f"{path.name} has {frame.ndim} dimensions; expected one 2D frame per TIFF")
                if frame.size == 0:
                    raise ValueError(f"{path.name} contains no pixels")
                if not np.all(np.isfinite(frame)):
                    raise ValueError(f"{path.name} contains non-finite pixel values")
                if reference_shape is None:
                    reference_shape, reference_dtype = frame.shape, str(frame.dtype)
                elif frame.shape != reference_shape:
                    raise ValueError(
                        f"shape mismatch: {path.name} is {frame.shape}, expected {reference_shape}")
                values = frame.astype(np.float64, copy=False)
                if method == "mean":
                    if running_mean is None:
                        running_mean = values.copy()
                    else:
                        running_mean += (values - running_mean) / (index + 1)
                else:
                    stack.append(frame.copy())
                stat = path.stat()
                input_records.append({
                    "path": str(path), "size_bytes": stat.st_size,
                    "mtime": _datetime.fromtimestamp(stat.st_mtime, _timezone.utc).isoformat(),
                })
            combined = running_mean if method == "mean" else np.median(np.stack(stack), axis=0)
            result = np.asarray(combined, dtype=np.float32)
            destination.parent.mkdir(parents=True, exist_ok=True)
            _tifffile.imwrite(str(destination), result, photometric="minisblack")
            digest = _hashlib.sha256(destination.read_bytes()).hexdigest()
            manifest = {
                "tool": "combine_detector_backgrounds",
                "status": "success",
                "method": method,
                "input_count": len(files),
                "input_images": input_records,
                "input_shape": list(reference_shape),
                "input_dtype": reference_dtype,
                "output_file": str(destination),
                "output_dtype": str(result.dtype),
                "output_sha256": digest,
                "acquisition_context": acquisition_context or None,
                "correction_suitability": (
                    "not assessed; verify exposure, attenuation, detector settings, "
                    "beam conditions, and intended subtraction method"),
            }
            manifest_path = destination.with_suffix(destination.suffix + ".json")
            manifest_path.write_text(json.dumps(manifest, indent=2))
            return {
                **manifest,
                "manifest": str(manifest_path),
                "pixel_mean": float(np.mean(result)),
                "pixel_min": float(np.min(result)),
                "pixel_max": float(np.max(result)),
                "warning": (
                    "This is a pixelwise image combine, not a correction-suitability "
                    "check. Do not subtract it unless acquisition conditions match and "
                    "the experiment's reduction method calls for that subtraction."),
            }

        result = await asyncio.to_thread(_combine)
        return format_result(result)
    except Exception as e:
        return format_result({"tool": "combine_detector_backgrounds",
                              "status": "error", "error": str(e)})


@mcp.tool()
@idempotent(
    engine_identity=lambda kw: None,  # external engine build is not yet fingerprinted
    tool="midas_integrate_series",
    anchor=lambda kw: kw.get("result_folder") or kw.get("image_dir") or "",
    salient=lambda kw: {k: kw.get(k) for k in (
        "parameter_file", "images", "image_dir", "pattern", "exclude_substring",
        "dark_file", "dark_dir", "dark_pattern", "dark_kind", "dark_source",
        "data_location", "dark_location", "max_files", "convert_files",
        "short_names", "csv_output", "r_min", "r_max", "r_bin_size",
        "eta_min", "eta_max", "eta_bin_size", "two_theta_min", "two_theta_max",
        "q_min", "q_max", "n_channels")},
)
@_report_elapsed
async def midas_integrate_series(
    parameter_file: str,
    images: list = None,
    image_dir: str = None,
    pattern: str = "*.h5",
    exclude_substring: str = "dark",
    dark_file: str = None,
    dark_dir: str = None,
    dark_pattern: str = "*dark*",
    dark_kind: str = "after",
    dark_source: str = "file",
    data_location: str = None,
    dark_location: str = None,
    max_files: int = None,
    result_folder: str = None,
    n_cpus: int = 0,
    n_parallel: int = None,
    compute_target: str = "auto",
    convert_files: bool = True,
    short_names: bool = True,
    csv_output: bool = False,
    r_min: float = None, r_max: float = None, r_bin_size: float = None,
    eta_min: float = None, eta_max: float = None, eta_bin_size: float = None,
    two_theta_min: float = None, two_theta_max: float = None,
    q_min: float = None, q_max: float = None, n_channels: int = None,
) -> str:
    """Integrate a SERIES of separate 2D image files in ONE tool call.

    USE THIS instead of calling ``midas_integrate_2d_to_1d`` in a loop over many
    files. Looping the single-file tool burns the agent's iteration budget and
    leads to aborted runs that get summarised from memory (fabricated file lists).
    This tool processes the whole series in one call, verifies each output on
    disk, and writes ``APEXA_integration_series.json`` so results are cited, not
    reconstructed. Only files that actually produced a ``*_lineout.xy`` are
    reported ``success``.

    Output layout (written by the tool — do NOT hand-copy with run_command):
      <result_folder>/<frame>/*_lineout.xy   (raw per-frame integrator output)
      <result_folder>/xye/<frame>.xye        (TOPAS: 2θ°,  I, σ=√I)
      <result_folder>/fxye/<frame>.fxye      (GSAS:  2θ×100, I, σ=√I)
      <result_folder>/APEXA_integration_series.json  (manifest)
    The consolidated xye/ + fxye/ dirs mirror the expert per-sample layout and are
    byte-format-identical to midas_batch_integrate. Pass ``result_folder`` to write
    directly where you want it (e.g. an APEXA_benchmark dir) — never integrate to a
    default then copy. Darks are excluded from the sample set, so xye/ + fxye/
    contain samples only.

    Output grid — specify in WHATEVER convention you use (none is privileged):
      • radius (px):  ``r_min`` / ``r_max`` / ``r_bin_size``   (integrator-native)
      • 2θ (degrees): ``two_theta_min`` / ``two_theta_max`` / ``n_channels``
      • Q (1/Å):      ``q_min`` / ``q_max`` / ``n_channels``
    2θ and Q are converted to the radius grid the integrator needs, using Lsd/px
    (and Wavelength for Q) from the parameter file — R=(Lsd/px)·tan(2θ),
    Q=4π·sin(θ)/λ. Use this to reproduce a reference/desired grid exactly instead of
    leaving RMin/RMax at calibration defaults (which yields a different range). If
    you're matching someone else's output, read THEIR grid from their script/params
    — don't guess; if there's no reference, ask the user for their preferred grid.

    File selection:
      • ``images``: explicit list of image paths, OR
      • ``image_dir`` + ``pattern``: glob (files whose name contains
        ``exclude_substring`` — e.g. darks — are skipped).
      • ``max_files``: cap to a representative, evenly-spaced subset (e.g. 3 →
        start/middle/end). Omit to integrate every matched file.

    Performance:
      • ``n_parallel``: how many files integrate CONCURRENTLY (they're independent).
        Default (omit) uses the common CPU/RAM planner, capped at 16 workers.
        Insufficient capacity returns resource_unavailable before execution. This is the main speed lever for
        a large CPU series — the old path ran strictly one file at a time. Pass
        ``n_parallel=1`` to force serial (e.g. to leave cores free during live
        acquisition). ``n_cpus`` stays the per-file thread count.

    Dark handling (generalizes across data layouts — not every beamtime is
    structured the same):
      • ``dark_source="file"`` (default): a separate dark file per frame. Either
        pass one ``dark_file`` for all, or let the tool discover darks in
        ``dark_dir`` (default = image dir) via ``dark_pattern``, scoped to THIS
        sample's prefix and to ``dark_kind`` ("after"/"before"/"any"), then match
        each frame to the nearest-numbered dark (the dark_after_<n+1> convention,
        with graceful fallback to nearest).
      • ``dark_source="embedded"``: each frame's own file carries its dark
        (e.g. HDF5 ``exchange/data_dark``); set ``dark_location`` accordingly.
      • ``dark_source="none"``: integrate without dark subtraction.
      • ``data_location`` / ``dark_location``: HDF5 dataset paths. A separate .h5
        dark's frame is read from ``dark_location`` (defaults to ``data_location``
        or ``exchange/data`` — NOT integrator's ``exchange/dark`` default, which
        is wrong for files that store the dark at ``exchange/data``).
    """
    n_cpus, _cpu_note = _auto_cpus(n_cpus)
    print(f"[midas_integrate_series] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
    if compute_target == "remote":
        arguments = dict(locals())
        from apexa_slurm import request_remote
        if not os.environ.get("APEXA_SLURM_CONFIG"):
            return format_result({"tool": "midas_integrate_series", "status": "needs_input", "nothing_was_run": True,
                                  "error": "Configure APEXA_SLURM_CONFIG for the data-host scheduler worker."})
        try:
            return format_result(await request_remote("submit", arguments=arguments))
        except Exception:
            return format_result({"tool": "midas_integrate_series", "status": "unknown", "scientific_verdict": "unassessed",
                                  "error": "Remote submission was not confirmed. Reconcile the Slurm worker before retrying; work may have started."})
    try:
        param_path = Path(parameter_file).expanduser().absolute()
        if not param_path.exists():
            return format_result({"tool": "midas_integrate_series", "status": "error",
                                  "error": f"Parameter file not found: {param_path}"})
        # 1) resolve the image list. Darks are NEVER samples: a file that the dark
        # layer would treat as a dark must not be integrated as data. This is
        # driven by the configurable `dark_pattern` (the single knob for "what is a
        # dark" — default *dark*, override for other conventions like *bg*/*empty*),
        # NOT a hardcoded name; `dark_kind` only chooses WHICH darks to subtract,
        # it never affects this exclusion. Independent of `exclude_substring`.
        # (Generic fix for the observed dark_before leak that doubled 192→384.)
        import fnmatch as _fnm
        _dpat = (dark_pattern or "").lower()
        def _is_dark(name: str) -> bool:
            n = name.lower()
            if _dpat:
                return _fnm.fnmatch(n, _dpat)     # configurable dark identifier
            return "dark" in n                    # fallback only if no dark_pattern set
        excl = (exclude_substring or "").lower()
        if images:
            allp = sorted(Path(p).expanduser().absolute() for p in images)
        elif image_dir:
            d = Path(image_dir).expanduser().absolute()
            if not d.is_dir():
                return format_result({"tool": "midas_integrate_series", "status": "error",
                                      "error": f"image_dir not found: {d}"})
            allp = sorted(p for p in d.glob(pattern) if p.is_file())
        else:
            return format_result({"tool": "midas_integrate_series", "status": "error",
                                  "error": "provide either images=[...] or image_dir=..."})
        files = [p for p in allp if p.exists() and not _is_dark(p.name)
                 and (not excl or excl not in p.name.lower())]
        n_darks_excluded = len(allp) - len(files)
        if not files:
            return format_result({"tool": "midas_integrate_series", "status": "error",
                                  "error": f"no sample image files matched (excluded {n_darks_excluded} darks)"})
        if len({p.stem for p in files}) != len(files):
            return format_result({"tool": "midas_integrate_series", "status": "error",
                                  "nothing_was_run": True,
                                  "error": "input filenames collide in per-frame output directories; select unique stems"})
        n_matched = len(files)
        # This adapter executes the CPU integrator.py backend. Never advertise a
        # GPU merely because the workstation has one, or run against remote-blind data.
        locality = await asyncio.to_thread(decide_exec_host, str(files[0]), str(param_path), dark_file or "")
        if locality.get("error") or locality.get("is_remote"):
            return format_result({"tool": "midas_integrate_series", "status": "needs_input",
                                  "nothing_was_run": True, "host": locality.get("host"),
                                  "error": locality.get("reason"),
                                  "recommendation": "Run this CPU series adapter on the data host or stage a complete local copy."})
        if compute_target not in ("auto", "", "cpu", "local", "remote"):
            return format_result({"tool": "midas_integrate_series", "status": "error",
                                  "nothing_was_run": True,
                                  "error": "This series adapter supports CPU execution only; a GPU requires a separately qualified backend."})
        plan = await asyncio.to_thread(_pick_compute_target, n_frames=n_matched,
                                       megapixels=8.3, prefer=compute_target, task="integration")
        plan["target"], plan["device"] = "local-cpu", "cpu"
        plan["reason"] = "CPU integrator.py backend; execution stays with local data"
        # 2) representative, evenly-spaced subset when capped
        subset_note = None
        if max_files and max_files < n_matched:
            if max_files == 1:
                idx = [0]
            else:
                idx = sorted({round(i * (n_matched - 1) / (max_files - 1))
                              for i in range(max_files)})
            files = [files[i] for i in idx]
            subset_note = f"{len(files)} of {n_matched} matched files (evenly-spaced subset)"
        # 3) dark candidates (only if no single dark given). Scope to THIS sample
        # (the prefix before the 6-digit frame number, e.g. "JL_0Nb_") AND to the
        # requested dark_kind ("after"/"before"/"any"), so a JL_0Nb frame is never
        # matched to a WY5/JL_Nb dark or the wrong before/after set in a directory
        # that interleaves many samples and both dark kinds.
        dark_files = []
        dark_scope = "n/a"
        if not dark_file and dark_source == "file":
            import os as _os
            base = (Path(dark_dir).expanduser().absolute() if dark_dir
                    else (Path(image_dir).expanduser().absolute() if image_dir else files[0].parent))
            prefix = _os.path.commonprefix([re.sub(r'\d{6}.*$', '', p.stem) for p in files])
            sample_tok = prefix.rstrip('_').lower()
            kind = (dark_kind or "").lower().strip()
            cand = sorted(base.glob(dark_pattern))
            def _same_sample(p):
                return (not sample_tok) or p.name.startswith(prefix) or sample_tok in p.name.lower()
            def _of_kind(pool):
                # Filter to the requested before/after set; fall back to any-kind
                # if the directory doesn't tag darks that way.
                if kind in ("after", "before"):
                    k = [p for p in pool if f"dark_{kind}" in p.name.lower()]
                    return k or pool
                return pool
            scoped = [p for p in cand if _same_sample(p)]
            if scoped:
                # This sample has darks under its OWN prefix — use only those, so a
                # directory interleaving many samples (each with its own darks) never
                # cross-matches. This is the common per-sample-dark case.
                dark_files = _of_kind(scoped)
                dark_scope = "sample-prefix"
            else:
                # No dark under this sample's prefix → the darks are SHARED across
                # samples: collected per-LOOP (e.g. one before/after set bracketing a
                # whole set of cells cycled in turn), and therefore named for a
                # different sample than the one being integrated. Fall back to ALL
                # darks of the requested kind in the directory and let _nearest_dark
                # pick the right loop's dark by frame number. General, not
                # dataset-specific: this branch only runs when the sample has no dark
                # of its own, so it can't steal a sample's dedicated darks.
                dark_files = _of_kind(cand)
                dark_scope = "shared/per-loop (no sample-prefix dark)"
        # 4) integrator setup (CPU subprocess engine — the batch-scale path)
        integrator_script = MIDAS_ROOT / "FF_HEDM" / "workflows" / "integrator.py"
        if not integrator_script.exists():
            return format_result({"tool": "midas_integrate_series", "status": "error",
                                  "error": f"integrator.py not found at {integrator_script}"})
        _warn_deprecated_cpp("integration series: integrator.py")
        midas_python = await asyncio.to_thread(find_midas_python)
        out_root = (Path(result_folder).expanduser().absolute() if result_folder
                    else files[0].parent / "integration_series")
        # Default lands beside the raw frames (inside data/) — refuse unless the
        # operator pointed result_folder at a real output area.
        _blocked = _guard_output_dir("midas_integrate_series", out_root)
        if _blocked:
            return _blocked
        out_root.mkdir(parents=True, exist_ok=True)
        # Flag when output landed at the DEFAULT location (inside the raw data dir)
        # because result_folder was not passed. Surfaced in the returned summary —
        # not just stderr — so the agent/user notices instead of assuming it went to
        # the intended benchmark/output folder (recurring "wrote to the wrong place").
        _used_default_out = not result_folder
        env = get_midas_env()

        # Grid convention → radius grid. The integrator bins in detector RADIUS
        # (px), but users specify the grid in whichever convention THEY prefer —
        # radius (r_min/r_max, pass through), 2θ degrees (two_theta_*), or Q inverse-
        # Å (q_*). No convention is privileged: convert the one that's given to the
        # radius grid using the geometry in the param file, so APEXA reproduces the
        # user's/reference's grid exactly instead of leaving RMin/RMax at calibration
        # defaults. R=(Lsd/px)·tan(2θ);  Q=4π·sin(θ)/λ ⇒ 2θ=2·asin(Qλ/4π).
        grid_info = None
        if any(v is not None for v in (two_theta_min, two_theta_max, q_min, q_max)):
            import math as _m
            _lsd = _px = _wl = None
            for _ln in param_path.read_text().splitlines():
                _t = _ln.split()
                if len(_t) >= 2 and _t[0] == "Lsd":
                    _lsd = float(_t[1])
                elif len(_t) >= 2 and _t[0] in ("px", "PixelSize", "pxY"):
                    _px = float(_t[1])
                elif len(_t) >= 2 and _t[0] in ("Wavelength", "wavelength", "Lambda"):
                    _wl = float(_t[1])
            if not _lsd or not _px:
                return format_result({"tool": "midas_integrate_series", "status": "error",
                                      "error": "grid spec needs Lsd and px in the parameter file "
                                               "to convert to the radius grid; none found."})
            def _tt_to_r(tt_deg):
                return (_lsd / _px) * _m.tan(_m.radians(tt_deg))
            def _q_to_r(q):
                if not _wl:
                    raise ValueError("Q grid needs Wavelength in the parameter file")
                two_theta = 2.0 * _m.degrees(_m.asin(q * _wl / (4.0 * _m.pi)))
                return _tt_to_r(two_theta)
            try:
                if q_min is not None or q_max is not None:      # Q convention
                    convention = "Q(1/Å)"
                    lo, hi = q_min, q_max
                    if q_min is not None:
                        r_min = _q_to_r(q_min)
                    if q_max is not None:
                        r_max = _q_to_r(q_max)
                else:                                            # 2θ convention
                    convention = "2θ(deg)"
                    lo, hi = two_theta_min, two_theta_max
                    if two_theta_min is not None:
                        r_min = _tt_to_r(two_theta_min)
                    if two_theta_max is not None:
                        r_max = _tt_to_r(two_theta_max)
            except ValueError as _ve:
                return format_result({"tool": "midas_integrate_series", "status": "error",
                                      "error": str(_ve)})
            if n_channels and r_min is not None and r_max is not None:
                r_bin_size = (r_max - r_min) / float(n_channels)
            grid_info = {"convention": convention, "min": lo, "max": hi,
                         "n_channels": n_channels, "Lsd_um": _lsd, "px_um": _px,
                         "wavelength_A": _wl, "r_min_px": r_min, "r_max_px": r_max,
                         "r_bin_px": r_bin_size}

        import apexa_compute as _AC
        _profile = _AC.replace(_AC.profile_for("integration"), threads_per_worker=max(1, n_cpus))
        _exec_plan = await asyncio.to_thread(_AC.plan, len(files), "integration", profile=_profile,
                                            max_workers=n_parallel if n_parallel and n_parallel > 0 else 16,
                                            device="cpu")
        if _exec_plan.n_workers == 0:
            return format_result({"tool": "midas_integrate_series", "status": "resource_unavailable", "success": False,
                                  "nothing_was_run": True, "error": _exec_plan.reason,
                                  "compute": _exec_plan.as_dict()})
        n_parallel, n_cpus = _exec_plan.n_workers, _exec_plan.threads_per_worker
        env = _AC.worker_env(_exec_plan, base=env)
        plan["allocation"] = _exec_plan.as_dict()
        _cores = _exec_plan.resources

        # Announce BEFORE running (Claude-Code style: say what + where up front).
        _dscheme = (f"{dark_source}/{dark_kind}" if dark_source == "file" else dark_source)
        if dark_source == "file" and not dark_file and dark_scope != "n/a":
            _dscheme += f" [{dark_scope}]"   # flag shared/per-loop cross-prefix matching
        print(f"[integrate_series] {len(files)} file(s) → {out_root}", file=sys.stderr)
        print(f"[integrate_series] params={param_path.name}  darks={_dscheme}  "
              f"compute={plan['target']}  parallel={n_parallel}×{n_cpus}cpu "
              f"({_cores} cores)", file=sys.stderr)
        if grid_info:
            print(f"[integrate_series] grid {grid_info['min']}–{grid_info['max']} "
                  f"{grid_info['convention']} / {n_channels} ch → R {r_min:.1f}–{r_max:.1f}px "
                  f"bin {r_bin_size:.4f}px", file=sys.stderr)

        # ── Pre-flight: resolve the dark dataset ONCE and abort on a zero dark ──
        # The correct HDF5 dark dataset varies by layout (some store the frame at
        # exchange/data, others at exchange/data_dark with exchange/data a zero
        # placeholder). Probe a representative dark up front so a wrong/zero dark
        # fails LOUDLY here — never after silently integrating 192 zero-subtracted
        # frames and reporting plain "success" (the exact trap that bit JL_0Nb).
        # Reject bogus dark_source values (e.g. a model passing "paired_dark_after"
        # by conflating dark_source with dark_kind) rather than silently falling
        # through every branch and matching NO dark.
        _VALID_DARK_SOURCES = {"file", "embedded", "none"}
        if dark_source not in _VALID_DARK_SOURCES:
            return format_result({
                "tool": "midas_integrate_series", "status": "error",
                "error": (
                    f"Unknown dark_source={dark_source!r}. Valid values: "
                    f"'file' (separate dark file per frame; set dark_dir/dark_file and "
                    f"dark_kind='after'|'before'), 'embedded' (dark inside each frame's "
                    f"own file; set dark_location), or 'none'. For paired dark-after "
                    f"files use dark_source='file', dark_kind='after'."),
            })

        _dkloc_resolved = None    # chosen dark dataset (uniform layout → resolve once)
        _dmean = None             # first-frame mean of the chosen dark dataset
        if dark_source != "none" and files:
            if dark_source == "embedded":
                _rep_dark, _explicit = files[0], (dark_location or "exchange/data_dark")
            elif dark_file:
                _rep_dark, _explicit = Path(dark_file).expanduser().absolute(), dark_location
            else:
                _nd = _nearest_dark(files[0], dark_files)
                _rep_dark, _explicit = (Path(_nd) if _nd else None), dark_location
            # Dark requested but none could be matched → abort. Integrating without a
            # dark must be an explicit choice (dark_source='none'), never an accident
            # of an empty dark_dir or a naming mismatch.
            if not (_rep_dark and Path(_rep_dark).exists()):
                return format_result({
                    "tool": "midas_integrate_series", "status": "error",
                    "error": (
                        f"dark_source={dark_source!r} requested but NO dark file was "
                        f"matched (dark_scope={dark_scope}; dark_dir/dark_file empty or "
                        f"no *_dark_{dark_kind}_* files in the directory). Aborting before "
                        f"integrating {len(files)} frames with no dark. Shared/per-loop "
                        f"darks under a different sample prefix ARE matched automatically "
                        f"when the sample has none of its own, so this means the directory "
                        f"holds no matching dark at all. Fix: set dark_dir to the folder "
                        f"holding the dark files (e.g. *_dark_after_*.h5) with "
                        f"dark_kind='after', or pass dark_source='none' to integrate "
                        f"without a dark on purpose."),
                    "dark_file": None, "dark_dataset": None,
                    "dark_first_frame_mean": None, "dark_applied": False,
                })
            if _rep_dark and Path(_rep_dark).exists():
                _dkloc_resolved, _dmean = await asyncio.to_thread(
                    _probe_dark_dataset, _rep_dark, explicit=_explicit, data_location=data_location)
                print(f"[integrate_series] dark dataset: {_dkloc_resolved} "
                      f"(first-frame mean={_dmean}) from {Path(_rep_dark).name}",
                      file=sys.stderr)
                if _dmean == 0.0:
                    return format_result({
                        "tool": "midas_integrate_series", "status": "error",
                        "error": (
                            f"Dark subtraction would be a NO-OP: the dark dataset "
                            f"{_dkloc_resolved} reads all-zero (first-frame mean 0.0) in "
                            f"{Path(_rep_dark).name}. Aborting BEFORE integrating "
                            f"{len(files)} frames with an effectively absent dark. Fix: "
                            f"set dark_location to the dataset holding real dark counts "
                            f"(e.g. 'exchange/data_dark'), or pass dark_source='none' to "
                            f"integrate without a dark on purpose."),
                        "dark_file": str(_rep_dark),
                        "dark_dataset": _dkloc_resolved,
                        "dark_first_frame_mean": _dmean,
                    })

        # Integrate one file in an owned subprocess; event-loop status and cancellation
        # remain responsive while the numerical engine runs.
        async def _integrate_one(img):
            out_dir = out_root / img.stem
            out_dir.mkdir(parents=True, exist_ok=True)
            if dark_source == "none":
                this_dark = None
            elif dark_source == "embedded":
                this_dark = img          # the frame's own file carries its dark
            elif dark_file:
                this_dark = Path(dark_file).expanduser().absolute()
            else:
                nd = _nearest_dark(img, dark_files)
                this_dark = Path(nd) if nd else None
            rec = {"input_image": str(img),
                   "dark_file": str(this_dark) if this_dark else None,
                   "result_folder": str(out_dir)}
            m = re.search(r'(\d{6})', img.stem)
            file_nr = int(m.group(1)) if m else None
            _cpp_img, _clip_note = await asyncio.to_thread(_clip_negative_float_tiff, img, out_dir)
            if _clip_note:
                rec["clipped"] = _clip_note
            cmd = [midas_python, str(integrator_script),
                   "-paramFN", str(param_path), "-dataFN", str(_cpp_img),
                   "-resultFolder", str(out_dir),
                   "-nCPUsLocal", str(n_cpus), "-nCPUs", "1", "-mapDetector", "1",
                   "-convertFiles", "1" if convert_files else "0", "-writeMat", "0",
                   "-shortNames", "1" if short_names else "0",
                   "-csvOutput", "1" if csv_output else "0"]
            if file_nr is not None:
                cmd += ["-startFileNr", str(file_nr), "-endFileNr", str(file_nr)]
            if data_location:
                cmd += ["-dataLoc", data_location]
            if this_dark and this_dark.exists():
                cmd += ["-darkFN", str(this_dark)]
                # Dark dataset was resolved (and zero-dark aborted) in the pre-flight
                # above; fall back to the layout default only if the probe returned
                # nothing (e.g. h5py unavailable).
                dkloc = _dkloc_resolved or dark_location or (
                    "exchange/data_dark" if dark_source == "embedded"
                    else (data_location or "exchange/data"))
                cmd += ["-darkLoc", dkloc]
            cmd += _mask_override(param_path)
            for key, val in (("RMin", r_min), ("RMax", r_max), ("RBinSize", r_bin_size),
                             ("EtaMin", eta_min), ("EtaMax", eta_max), ("EtaBinSize", eta_bin_size)):
                if val is not None:
                    cmd += [key, str(val)]
            import apexa_detector_map as _dmap
            _map_overrides = {"RMin": r_min, "RMax": r_max, "RBinSize": r_bin_size,
                              "EtaMin": eta_min, "EtaMax": eta_max, "EtaBinSize": eta_bin_size}
            rec["detector_map"] = _dmap.prepare(out_dir, param_path, _map_overrides)
            if rec["detector_map"]["action"] == "refuse":
                rec.update(status="error", nothing_was_run=True,
                           error=rec["detector_map"]["error"])
                return rec
            try:
                started = time.time_ns()
                res = await _run_planned_subprocess(_exec_plan, cmd, cwd=str(img.parent), capture_output=True,
                                           text=True, timeout=600, env=env)
                if res.returncode == 0:
                    _dmap.record(out_dir, param_path, _map_overrides)
                lineout = sorted(out_dir.glob("*_lineout.xy"),
                                 key=lambda p: p.stat().st_mtime, reverse=True)
                lineout = [p for p in lineout if p.stat().st_mtime_ns >= started]
                if res.returncode == 0 and lineout:
                    rec["status"] = "success"
                    rec["lineout_xy"] = str(lineout[0])
                else:
                    rec["status"] = "error"
                    rec["error"] = (f"integrator.py exit {res.returncode}"
                                    if res.returncode != 0 else "no *_lineout.xy produced")
                    rec["stderr_tail"] = "\n".join(res.stderr.strip().splitlines()[-5:])
            except ResourceUnavailable as exc:
                rec.update(status="resource_unavailable", success=False, nothing_was_run=True, error=str(exc))
            except subprocess.TimeoutExpired:
                rec["status"] = "error"; rec["error"] = "timeout (>10 min)"
            except Exception as _e:
                rec["status"] = "error"; rec["error"] = str(_e)
            return rec

        # Each coroutine owns an asynchronous subprocess and cancellation drains
        # every sibling. The shared batch executor bounds fan-out and restores order.
        batch = await _AC.run_batch_async(files, _integrate_one, _exec_plan, label=lambda p: p.name)
        per_file = batch.records
        n_ok = sum(1 for r in per_file if r.get("status") == "success")

        n_fail = len(per_file) - n_ok
        # Consolidate into the expert's per-sample layout at result_folder:
        #   <result_folder>/xye/<frame>.xye   (TOPAS: 2θ°,  I, σ=√I)
        #   <result_folder>/fxye/<frame>.fxye (GSAS:  2θ×100, I, σ=√I)
        # Each successful *_lineout.xy (2-col: 2θ°, I) is read and re-written in
        # BOTH formats with the SAME _write_xye/_write_fxye helpers midas_batch_
        # integrate uses — so a series is byte-format-identical to the operando
        # batch tool and directly GSAS/TOPAS-ready. Only the samples reach here
        # (darks were excluded from `files`), and the tool writes them itself — the
        # agent never hand-copies, so darks cannot leak back in (the 384-xye /
        # 0-fxye mess came entirely from agent run_command copying).
        def _read_lineout_xy(p):
            tth, inten = [], []
            with open(p) as fh:
                for ln in fh:
                    ln = ln.strip()
                    if not ln or ln[0] in "#Rr":     # skip blank/header
                        continue
                    parts = ln.replace(",", " ").split()
                    if len(parts) >= 2:
                        try:
                            tth.append(float(parts[0])); inten.append(float(parts[1]))
                        except ValueError:
                            continue
            return tth, inten
        xye_dir, fxye_dir = out_root / "xye", out_root / "fxye"
        consolidated = []
        for rec in per_file:
            if rec.get("status") == "success" and rec.get("lineout_xy"):
                # Clean base name: strip ALL extensions (.h5 AND any container
                # token like .vrx) so consolidated files are '<frame>.xye',
                # matching the standard reference convention — NOT '<frame>.vrx.xye',
                # whose spurious token made filename-matched comparison find 0
                # common files. General: no per-format token list.
                stem = _strip_all_suffixes(Path(rec["input_image"]).name)
                try:
                    tth, inten = _read_lineout_xy(rec["lineout_xy"])
                    if not tth:
                        raise RuntimeError("empty/unreadable lineout")
                    xye_dir.mkdir(parents=True, exist_ok=True)
                    fxye_dir.mkdir(parents=True, exist_ok=True)
                    xye_p = xye_dir / f"{stem}.xye"
                    fxye_p = fxye_dir / f"{stem}.fxye"
                    _write_xye(xye_p, tth, inten)
                    _write_fxye(fxye_p, tth, inten, title=stem)
                    rec["xye"] = str(xye_p); rec["fxye"] = str(fxye_p)
                    consolidated.append(stem)
                except Exception as _e:
                    rec.update(status="error", success=False, failed_stage="export",
                               consolidate_error=str(_e), error=f"pattern export failed: {_e}")
        n_ok = sum(rec.get("status") == "success" for rec in per_file)
        n_fail = len(per_file) - n_ok
        # Calibrant postcondition on calibrant-named frames (bounded; a sample
        # series is never touched). Per-file status stays "success" (the file
        # was integrated); the series status is downgraded to "warning".
        _pc_results = []
        for rec in per_file:
            if len(_pc_results) >= 10:
                break
            if rec.get("status") != "success" or not rec.get("lineout_xy"):
                continue
            _pc = _calibrant_postcondition(rec.get("input_image", ""), param_path,
                                           rec["lineout_xy"])
            if _pc is not None:
                rec["postcondition"] = _pc
                _pc_results.append((rec, _pc))
        _pc_failed = [(r, p) for r, p in _pc_results
                      if p.get("verdict") in _POSTCONDITION_FAIL_VERDICTS]
        summary = {
            "tool": "midas_integrate_series",
            "status": "success" if n_fail == 0 else ("partial" if n_ok else "error"),
            "parameter_file": str(param_path),
            "matched_files": n_matched,
            "darks_excluded": n_darks_excluded,
            "dark_scheme": _dscheme,
            "dark_scope": dark_scope,   # sample-prefix vs shared/per-loop (cross-prefix)
            # Provenance the "did you grab the dark?" question needs: the dataset
            # actually read and its first-frame mean. mean==0.0 ⇒ subtraction was a
            # no-op (wrong path / zero placeholder), even though a dark was "found".
            "dark_dataset": _dkloc_resolved,
            "dark_first_frame_mean": _dmean,
            "dark_applied": bool(_dkloc_resolved and _dmean not in (None, 0.0)),
            "processed_files": len(per_file),
            "succeeded": n_ok,
            "failed": n_fail,
            "subset": subset_note,
            "compute": plan,
            "n_parallel": n_parallel,
            "output_root": str(out_root),
            "output_location_warning": (
                f"result_folder was not set — output was written to a DEFAULT location "
                f"inside the data directory ({out_root}). If you meant it to go to a "
                f"specific folder (e.g. an APEXA_benchmark dir), re-run with result_folder "
                f"set; do NOT report a different location than this."
                if _used_default_out else None),
            "grid": grid_info,
            "xye_dir": str(xye_dir) if consolidated else None,
            "fxye_dir": str(fxye_dir) if consolidated else None,
            "consolidated_count": len(consolidated),
            "results": per_file,
        }
        if _pc_results:
            summary["postcondition"] = {
                "check": "calibrant_lineout",
                "files_checked": len(_pc_results),
                "verdicts": {Path(r.get("input_image", "")).name: p.get("verdict")
                             for r, p in _pc_results},
                "failed": len(_pc_failed),
            }
            if _pc_failed:
                if summary["status"] == "success":
                    summary["status"] = "warning"
                _r0, _p0 = _pc_failed[0]
                summary["message"] = (
                    f"POSTCONDITION {_p0['verdict']} on {len(_pc_failed)}/{len(_pc_results)} "
                    f"calibrant file(s) (first: {Path(_r0.get('input_image', '')).name}): "
                    f"{_p0.get('message', '')}")
        manifest = _write_integration_outcome(
            out_root, summary, filename="APEXA_integration_series.json")
        _announce_output("midas_integrate_series", out_root,
                         xye=summary["xye_dir"], fxye=summary["fxye_dir"],
                         succeeded=n_ok, failed=n_fail)
        # Return a COMPACT payload: all failures + a few successes; full list is on disk.
        summary["manifest"] = manifest
        summary["results"] = ([r for r in per_file if r["status"] != "success"] +
                              [r for r in per_file if r["status"] == "success"][:5])
        summary["note"] = ("Cite only outputs listed here or in the manifest; files "
                           "not marked 'success' produced NO lineout and were not integrated.")
        return format_result(summary)
    except Exception as e:
        return format_result({"tool": "midas_integrate_series", "status": "error", "error": str(e)})


def _read_xy_grid(path: Path):
    """Read a 1D pattern (.xy/.xye/.fxye/.dat): return (n_rows, x_min, x_max, x[], y[]).
    Skips comment/header lines; takes the first two numeric columns."""
    xs, ys = [], []
    for ln in path.read_text().splitlines():
        ln = ln.strip()
        if not ln or ln[0] in "#;Bb":          # comment / BANK header
            continue
        t = ln.replace(",", " ").split()
        if len(t) >= 2:
            try:
                xs.append(float(t[0])); ys.append(float(t[1]))
            except ValueError:
                continue
    if not xs:
        return 0, None, None, [], []
    return len(xs), min(xs), max(xs), xs, ys


@mcp.tool()
async def compare_integrated_series(apexa_dir: str, reference_dir: str,
                                    pattern: str = "*.xye",
                                    x_tol: float = 0.02,
                                    bin_frac: float = 0.25) -> str:
    """Verify one set of integrated 1D patterns against a reference — grid, count,
    and peak alignment — and REFUSE to claim parity unless they actually match.

    Convention-agnostic: it compares whatever x-axis the files use (radius, 2θ, Q,
    or d) by reading the first two numeric columns — it does not assume degrees.
    ``pattern`` selects the format to compare (``*.xye``, ``*.xy``, ``*.fxye``,
    ``*.dat``, ``*.chi``, …); compare like-for-like.

    Grid tolerance is judged **relative to the bin width**, because an absolute
    threshold cannot serve every x-unit at once: 0.02 is generous in 2θ-degrees but
    punishing in radius-pixels, so the SAME physical grid would pass as .xye and
    fail as .fxye. Two grids count as the same when the row counts are equal AND
    each endpoint agrees within ``max(x_tol, bin_frac × bin_width)`` — i.e. a small
    fraction of one bin. ``x_tol`` is the absolute floor (files' own x units);
    ``bin_frac`` is the scale-relative allowance (default 0.25 bin). Sub-bin float /
    rounding drift on an otherwise identical grid therefore reads as parity, as it
    should — every sample lands within a fraction of a bin of its counterpart.

    Compares two per-sample directories (``apexa_dir`` vs ``reference_dir``, matched
    by filename) and reports, over the common files:
      • file-count agreement,
      • x-grid agreement: row count + min/max within ``x_tol``,
      • strongest-peak position offset (a cheap alignment sanity check).
    Returns ``grid_match``/``parity`` booleans — the guard against reporting a
    comparison as "matching" when the grids differ. If ``grid_match`` is false,
    re-run the integration on the reference grid (midas_integrate_series accepts the
    grid in radius, 2θ, or Q) before any comparison is trustworthy.
    """
    try:
        ad, rd = Path(apexa_dir).expanduser(), Path(reference_dir).expanduser()
        if not ad.is_dir() or not rd.is_dir():
            return format_result({"tool": "compare_integrated_series", "status": "error",
                                  "error": f"directory not found: {ad if not ad.is_dir() else rd}"})
        a_paths = sorted(ad.glob(pattern))
        r_paths = sorted(rd.glob(pattern))
        # Match on a NORMALIZED key (base frame id, all extensions stripped), not
        # the raw filename — so APEXA's 'JL_0Nb_002603.vrx.xye' pairs with the
        # reference's 'JL_0Nb_002603.xye' instead of yielding 0 common files (the
        # double-extension false negative that forced a manual rename/copy detour).
        # General: no per-format token list. If stripping suffixes collapses two
        # distinct files to one key (bare dots in a frame name), that side is
        # ambiguous — fall back to exact-name matching so we never mis-pair.
        def _keyed(paths):
            keyed, collided = {}, False
            for p in paths:
                k = _strip_all_suffixes(p.name)
                if k in keyed:
                    collided = True
                keyed[k] = p
            return keyed, collided
        _a_norm, _a_coll = _keyed(a_paths)
        _r_norm, _r_coll = _keyed(r_paths)
        if _a_coll or _r_coll:
            a_files = {p.name: p for p in a_paths}
            r_files = {p.name: p for p in r_paths}
            matched_by = "exact-name (normalized keys collided)"
        else:
            a_files, r_files = _a_norm, _r_norm
            _raw_common = {p.name for p in a_paths} & {p.name for p in r_paths}
            matched_by = ("normalized-stem"
                          if len(set(a_files) & set(r_files)) > len(_raw_common)
                          else "exact-name")
        common = sorted(set(a_files) & set(r_files))
        result = {
            "tool": "compare_integrated_series", "status": "success",
            "apexa_dir": str(ad), "reference_dir": str(rd), "pattern": pattern,
            "apexa_count": len(a_files), "reference_count": len(r_files),
            "common_count": len(common),
            "matched_by": matched_by,
            "count_match": len(a_files) == len(r_files) and len(a_files) > 0,
        }
        if not common:
            result.update({"grid_match": False, "parity": False,
                           "note": "no filename-matched pairs to compare"})
            return format_result(result)
        # Compare the grid on a representative pair (first common file).
        probe = common[0]
        an, amin, amax, ax, ay = _read_xy_grid(a_files[probe])
        rn, rmin, rmax, rx, ry = _read_xy_grid(r_files[probe])
        def _peak(xs, ys):
            if not ys:
                return None
            i = max(range(len(ys)), key=lambda k: ys[k])
            return xs[i]
        apk, rpk = _peak(ax, ay), _peak(rx, ry)
        # Scale-relative tolerance: a fraction of one bin, floored by the absolute
        # x_tol. Bin width is taken from the reference grid (rows-1 intervals).
        have_range = (amin is not None and rmin is not None
                      and amax is not None and rmax is not None)
        bin_w = (abs(rmax - rmin) / (rn - 1)) if (rn and rn > 1 and have_range) else None
        eff_tol = max(x_tol, bin_frac * bin_w) if bin_w else x_tol
        d_min = abs(amin - rmin) if have_range else None
        d_max = abs(amax - rmax) if have_range else None
        range_match = bool(have_range and d_min <= eff_tol and d_max <= eff_tol)
        grid_match = bool(an == rn and range_match)
        result.update({
            "probe_file": probe,
            "apexa_grid": {"rows": an, "x_min": amin, "x_max": amax},
            "reference_grid": {"rows": rn, "x_min": rmin, "x_max": rmax},
            "row_match": an == rn,
            "bin_width": (round(bin_w, 6) if bin_w else None),
            "eff_tol": round(eff_tol, 6),
            # Endpoint offsets in bin-width units — the scale-free "how far off" that
            # reads the same across 2θ / radius / Q (≲0.25 bin ⇒ same grid).
            "endpoint_offset_bins": (
                [round(d_min / bin_w, 3), round(d_max / bin_w, 3)]
                if (bin_w and d_min is not None) else None),
            "range_match": range_match,
            "grid_match": grid_match,
            "peak_offset": (round(abs(apk - rpk), 5) if (apk is not None and rpk is not None) else None),
            "parity": bool(grid_match and result["count_match"]),
        })
        if not grid_match:
            result["recommendation"] = (
                f"Grids differ (dir-A {an} rows {amin}–{amax} vs reference {rn} rows "
                f"{rmin}–{rmax}, in the files' own x units; endpoints off by "
                f"{result['endpoint_offset_bins']} bin(s), tol {round(eff_tol,6)}). "
                "Re-run the integration on the reference grid (midas_integrate_series "
                "takes the grid in radius, 2θ, or Q) BEFORE claiming any parity.")
        return format_result(result)
    except Exception as e:
        return format_result({"tool": "compare_integrated_series", "status": "error", "error": str(e)})

# Phase identification tool moved to analysis_utilities_server.py as identify_phases_basic
# Use GSAS-II server for comprehensive phase identification

def _probe_wavelength_from_hdf5(h5_path):
    """Best-effort scan of an HDF5 file for the instrument's recorded incident
    energy or wavelength, so calibration can proceed when the energy is not in
    the filename. Returns (wavelength_angstrom, source_str) or (None, None).

    Reading it from the instrument's own file (rather than the human's analysis
    output) keeps an APEXA-vs-expert benchmark fair. Conservative by design:
    only physically plausible scalar values are accepted (wavelength 0.05–3.0 Å,
    energy 1–500 keV, with eV→keV auto-scaling), and the source path is reported
    so the value can be sanity-checked rather than silently trusted.
    """
    try:
        import h5py
        import numpy as _np
        from apexa_units import kev_to_angstrom
    except Exception:
        return None, None

    WL_KEYS = ("wavelength", "lambda")
    EN_KEYS = ("energy", "monochromator", "mono_energy",
               "incident_energy", "beam_energy", "kev")
    found = {"wl": None, "en": None}

    def _scalar(v):
        try:
            if isinstance(v, bytes):
                v = v.decode("utf-8", "ignore")
            if isinstance(v, str):
                return float(v.strip().split()[0])
            arr = _np.asarray(v).ravel()
            return float(arr[0]) if arr.size else None
        except Exception:
            return None

    def _consider(name, value):
        low = name.lower()
        val = _scalar(value)
        if val is None or val <= 0:
            return
        if any(k in low for k in WL_KEYS):
            if 0.05 <= val <= 3.0 and found["wl"] is None:
                found["wl"] = (val, f"HDF5 '{name}'")
        elif any(k in low for k in EN_KEYS):
            e = val / 1000.0 if val > 1000 else val   # eV → keV
            if 1.0 <= e <= 500.0 and found["en"] is None:
                found["en"] = (kev_to_angstrom(e), f"HDF5 '{name}' ({e:.4f} keV)")

    try:
        with h5py.File(str(h5_path), "r") as f:
            for ak, av in f.attrs.items():
                _consider(f"@{ak}", av)

            def visit(name, obj):
                try:
                    if isinstance(obj, h5py.Dataset) and 0 < obj.size <= 16:
                        _consider(name, obj[()])
                except Exception:
                    pass
                try:
                    for ak, av in obj.attrs.items():
                        _consider(f"{name}@{ak}", av)
                except Exception:
                    pass

            f.visititems(visit)
    except Exception as e:
        print(f"[wavelength probe] HDF5 scan failed: {e}", file=sys.stderr)
        return None, None

    # Prefer a directly-stored wavelength over one derived from energy.
    return found["wl"] or found["en"] or (None, None)


# ── pip midas-suite migration helpers ───────────────────────────────────────
# Cubic calibrant standards → (SpaceGroup, lattice a in Å). Used to synthesize a
# CalibrationParams .txt for the pip `midas-autocalibrate` console script when no
# parameter file is supplied (the legacy AutoCalibrateZarr.py auto-detected these
# itself; the pip CLI requires them in a params file).
# CeO2 and LaB6 are the NIST-certified values (22.5 °C): SRM 674b CeO2 a = 0.541153 nm
# (certificate 15 Nov 2017, Table 3) and SRM 660c LaB6 a = 0.4156826 nm (certificate
# 29 Oct 2015). The previous 5.411651 / 4.156890 (the SRM 660b value) were 22 / 15 ppm
# high. A beamline using a different lot should pass its own parameter file.
_CALIBRANT_DB = {
    "CeO2": (225, 5.41153), "LaB6": (221, 4.156826), "Si": (227, 5.431020),
    "Ni":   (225, 3.523870), "Al":   (225, 4.049500), "Au": (225, 4.078250),
    "Cu":   (225, 3.615000), "W":    (229, 3.165000),
}


def midas_search_path() -> str:
    """PATH used to locate MIDAS console scripts: APEXA_MIDAS_BIN first.

    `shutil.which()` defaults to the *process* PATH, which is not the PATH
    `get_midas_env()` builds for subprocesses — so without this the two
    disagree: the engine gets picked against one PATH and then run with
    another. Both now consult APEXA_MIDAS_BIN first.
    """
    parts = []
    _pip_bin = os.environ.get("APEXA_MIDAS_BIN", "").strip()
    if _pip_bin:
        parts.append(_pip_bin)
    parts.append(os.environ.get("PATH", ""))
    return ":".join(p for p in parts if p)


def _resolve_midas_cli(console_name: str, legacy_script=None):
    """Prefer the pip `midas-suite` console script; fall back to a legacy
    MIDAS_ROOT script ONLY when the console script is genuinely absent.
    Returns (kind, path) where kind is "pip" | "legacy" | None."""
    import shutil as _sh
    exe = _sh.which(console_name, path=midas_search_path())
    if exe:
        return ("pip", exe)
    if legacy_script and Path(legacy_script).exists():
        return ("legacy", str(legacy_script))
    return (None, None)


def _detect_calibrant_from_name(stem: str):
    """Best-effort calibrant id from a filename stem (CeO2, LaB6, Si, …)."""
    # Whole-word match only. A substring test read "ss_cal_sam" (stainless
    # steel) as Al, and would read any "sim" as Si and any "w" as W.
    for name in sorted(_CALIBRANT_DB, key=len, reverse=True):
        if re.search(rf"(?<![A-Za-z]){re.escape(name)}(?![a-z])", stem, re.IGNORECASE):
            return name
    return "CeO2"   # overwhelmingly the default beamline calibrant


def _detector_shape_and_px(image_path: Path):
    """Return (ny, nz, px_microns) for a detector frame, best-effort.

    Reads the array shape from HDF5 (largest 2D dataset) or a TIFF/GE header.
    Pixel size: Varex 2880² → 150 µm, Pilatus/Eiger-ish → 172 µm, else 200 µm.
    Conservative defaults so synthesis never hard-fails on a readable image."""
    ny = nz = 2048
    try:
        suf = image_path.suffix.lower()
        if suf in (".h5", ".hdf5", ".nxs"):
            import h5py
            with h5py.File(str(image_path), "r") as f:
                best = [0, (2048, 2048)]
                def _v(name, obj):
                    try:
                        if hasattr(obj, "shape") and len(obj.shape) >= 2:
                            yx = obj.shape[-2:]
                            if yx[0] * yx[1] > best[0]:
                                best[0] = yx[0] * yx[1]
                                best[1] = (int(yx[0]), int(yx[1]))
                    except Exception:
                        pass
                f.visititems(_v)
                ny, nz = best[1]
        else:
            try:
                import fabio
                arr = fabio.open(str(image_path)).data
                ny, nz = int(arr.shape[0]), int(arr.shape[1])
            except Exception:
                pass
    except Exception:
        pass
    if (ny, nz) == (2880, 2880):
        px = 150.0
    elif max(ny, nz) in (1475, 1679, 2167, 981, 1043):  # common Pilatus/Eiger
        px = 172.0
    else:
        px = 200.0
    return ny, nz, px


def _synthesize_calibration_params(out_path: Path, *, calibrant: str,
                                   wavelength: float, px_um: float,
                                   ny: int, nz: int, lsd_um: float,
                                   bc_y: float, bc_x: float,
                                   eta_bin: float, n_iter: int, mult: float):
    """Write a minimal MIDAS CalibrationParams .txt the pip `midas-autocalibrate`
    CLI can consume. Returns (ok, error_str). Validates required fields are >0."""
    try:
        sg, a = _CALIBRANT_DB.get(calibrant, _CALIBRANT_DB["CeO2"])
        wl = float(wavelength or 0.0)
        if wl <= 0:
            return False, "no wavelength available to synthesize params"
        lsd = float(lsd_um) if lsd_um and lsd_um < 1_000_000 else 1_000_000.0
        max_ring = 0.5 * (ny ** 2 + nz ** 2) ** 0.5
        r_min = 10.0
        lines = [
            f"SpaceGroup {sg}",
            f"LatticeConstant {a:.6f} {a:.6f} {a:.6f} 90 90 90",
            f"Wavelength {wl:.6f}",
            f"Lsd {lsd:.1f}",
            f"BC {bc_y:.2f} {bc_x:.2f}",
            f"px {px_um:.2f}",
            f"NrPixelsY {int(ny)}",
            f"NrPixelsZ {int(nz)}",
            f"MaxRingRad {max_ring:.1f}",
            f"MinRingRad {r_min:.1f}",
            # Integration-cake bounds — REQUIRED by midas_integrate.build_map
            # (which midas-autocalibrate calls internally). Omitting RBinSize
            # makes n_r_bins = (RMax-RMin)/RBinSize divide by zero.
            f"RMin {r_min:.1f}",
            f"RMax {max_ring:.1f}",
            "RBinSize 1.0",
            "EtaMin -180.0",
            "EtaMax 180.0",
            f"EtaBinSize {eta_bin}",
            f"nIterations {int(n_iter)}",
            f"OutlierFactor {mult}",
        ]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("\n".join(lines) + "\n")
        # Optional validation if midas_calibrate is importable (never fatal).
        try:
            from midas_calibrate.params import CalibrationParams  # type: ignore
            CalibrationParams.from_file(str(out_path)).validate()
        except ImportError:
            pass
        except Exception as ve:
            return False, f"synthesized params failed validation: {ve}"
        return True, ""
    except Exception as e:
        return False, f"param synthesis error: {e}"


def _find_dark_for_image(image_path: Path):
    """Auto-resolve a dark-field frame from the dataset tree when the caller
    didn't pass one. Calibration datasets ship a dark (e.g. dark_1p0s_*.h5) and
    dark subtraction is REQUIRED for reliable ring fitting on attenuated
    calibrants — without it v2's E-step finds no peaks ("no fitted points").

    Searches the image's directory and up to 4 parent levels (calibrant images
    are often placed in per-run subfolders like .../calibration/ceria_att3/
    while the dark sits at the dataset root .../ai_tune/), plus the symlink
    target's directory. Prefers a dark whose exposure token (e.g. '1p0s')
    matches the calibrant image. Returns an absolute path string or "".
    """
    # The dark must be readable by the SAME code path as the main image.
    # AutoCalibrateZarr reads a TIFF image's dark with PIL (Image.open), so a raw
    # GE (.ge*) or HDF5 dark handed to a TIFF calibration crashes with
    # "cannot load this image". Restrict candidates to the image's own format
    # family instead of any dark that merely matches the exposure token.
    fmt_groups = (
        {".tif", ".tiff"},
        {".h5", ".hdf5", ".hdf", ".nxs"},
        {".ge", ".ge1", ".ge2", ".ge3", ".ge5"},
    )
    img_suffix = image_path.suffix.lower()
    compat = next((g for g in fmt_groups if img_suffix in g), None)
    if compat is None:                       # unknown image type → allow any
        compat = set().union(*fmt_groups)
    m = re.search(r'(\d+p\d+s)', image_path.stem.lower())
    exp_tok = m.group(1) if m else None
    # Build the search directory list (dedup, order = nearest first).
    seen, dirs = set(), []
    for start in (image_path.parent, image_path.resolve().parent):
        d = start
        for _ in range(5):   # image dir + 4 parents
            try:
                rp = d.resolve()
            except Exception:
                break
            if rp not in seen and d.is_dir():
                seen.add(rp); dirs.append(d)
            if d.parent == d:
                break
            d = d.parent
    cands, skipped = [], 0
    for d in dirs:
        try:
            for p in d.iterdir():
                name = p.name.lower()
                if not (p.is_file() and "dark" in name):
                    continue
                # Skip MIDAS-generated intermediates (derived artifacts from a
                # prior run, e.g. dark_*.tif.ge.analysis.MIDAS.ge5) — not raw darks.
                if ".analysis." in name or ".midas." in name:
                    continue
                if p.suffix.lower() not in compat:
                    skipped += 1
                    continue
                cands.append(p)
        except Exception:
            continue
    if not cands:
        if skipped:
            print(f"  ⚠ found {skipped} dark(s) but none in the image's format "
                  f"({img_suffix}); proceeding without dark subtraction.",
                  file=sys.stderr)
        return ""
    if exp_tok:   # prefer exposure-matched dark within the compatible set
        for p in cands:
            if exp_tok in p.name.lower():
                return str(p.resolve())
    return str(cands[0].resolve())


#: Wall-clock start of the calibration running in THIS async task. A ContextVar
#: rather than a module global because a series fans out many calibrations
#: concurrently and each must time itself. Until now no calibration recorded a
#: runtime anywhere, which is precisely why a 2.7-hour serial loop over 43
#: frames was invisible to everyone involved.
_CALIB_T0: "contextvars.ContextVar[float]" = contextvars.ContextVar("_CALIB_T0", default=0.0)


def _calibration_phase_metadata(payload: dict, seed_calibrant: str) -> dict:
    """Do not present a ring-pattern seed label as the phase used in the fit."""
    phase = payload.get("phase_provenance") or {}
    fitted = phase.get("effective_calibrant")
    if not fitted:
        fitted = "template-defined" if phase.get("fit_phase_source") == "template" else "see phase_provenance"
    return {"calibrant": fitted,
            "seed_calibrant": phase.get("seed_calibrant") or seed_calibrant,
            "calibrant_note": "calibrant describes the fitted phase; seed_calibrant only labels the ring-pattern seeder. "
                              "For a template-defined phase, inspect phase_provenance and the exported SpaceGroup/LatticeConstant."}


def _write_calibration_outcome(out_dir, payload: dict):
    """Drop a uniform machine-readable per-run outcome manifest
    (``APEXA_calibration.json``) into the calibration output directory.

    Architectural purpose: APEXA was *stateless about results* — it ran a
    calibration but, when later asked "what's the outcome?", had to re-discover
    scattered MIDAS artifacts (refined_MIDAS_params*.txt, autocal.log, *.zarr.zip)
    and often found nothing (e.g. after a timeout). A single authoritative
    manifest per run fixes that: the tool returns it immediately, it persists on
    disk, and every benchmark run becomes trivially comparable across
    attenuation / calibrant / engine. Terminal states (success, error, timeout)
    all write one. Never raises — manifest writing must not break calibration.
    Returns the manifest path, or None.
    """
    try:
        from datetime import datetime, timezone
        d = Path(out_dir)
        d.mkdir(parents=True, exist_ok=True)
        rec = dict(payload)
        rec.setdefault("manifest", "APEXA_calibration.json")
        rec.setdefault("written_at", datetime.now(timezone.utc).isoformat())
        _t0 = _CALIB_T0.get()
        if _t0:
            rec.setdefault("elapsed_s", round(time.monotonic() - _t0, 1))
        p = d / "APEXA_calibration.json"
        p.write_text(json.dumps(rec, indent=2, default=str))
        print(f"  ↳ outcome manifest: {p}", file=sys.stderr)
        return str(p)
    except Exception as _e:
        print(f"  ⚠ could not write outcome manifest: {_e}", file=sys.stderr)
        return None


CALIBRATE_RUNNER_SCRIPT = Path(__file__).parent / "_calibrate_runner.py"

# Zarr is an AutoCalibrateZarr-only capability: midas_calibrate_v2.io.readers
# dispatches on extension and has no .zip/.zarr branch, so "auto" must never send
# a zarr store to the canonical engine.
_CALIB_ZARR_SUFFIXES = (".zip", ".zarr")

# What the canonical recipe needs in whichever interpreter runs it. scikit-image is
# imported by make_seed at call time and was only DECLARED by midas-calibrate-v2 from
# 0.22.0, so an older build installs cleanly without it and fails mid-fit.
_CANONICAL_V2_PROBE = (
    "import midas_calibrate_v2, skimage, midas_calibrate.params; "
    "from midas_calibrate_v2.pipelines.four_stage import autocalibrate_four_stage; "
    "import importlib.metadata as m; print(m.version('midas-calibrate-v2'))"
)

_CALIB_INTERP_CACHE = None


def _suggest_midas_bin(limit: int = 5) -> list:
    """Bounded, glob-only hunt for an env that could run the canonical recipe.

    Returns candidate ``bin/`` directories for a HUMAN to choose from. It never
    executes a candidate, deliberately: the thing an agent reaches for when the
    engine is missing is ``find /home/beams* -path '*/bin/python' | <run each>``,
    which walks every user's home on a shared beamline host and executes up to a
    couple of hundred interpreters. That is slow, noisy, and not something that
    should happen unprompted — a short list of paths answers the same question.
    """
    import glob as _g
    pats = []
    mp = (os.environ.get("MIDAS_PATH") or "").strip()
    if mp:
        pats.append(str(Path(mp) / "bin"))
    pats += ["/home/beams*/*/opt/envs/midas/bin",
             "/home/beams*/*/opt/*/envs/midas/bin",
             str(Path.home() / "opt" / "envs" / "*" / "bin")]
    out = []

    def search():
        for p in pats:
            try:
                for d in sorted(_g.glob(p)):
                    if (Path(d) / "python").exists() and d not in out:
                        out.append(d)
                    if len(out) >= limit:
                        return
            except Exception:
                continue

    # The wildcards touch every account's home share; bound the walk so one
    # unresponsive share returns the candidates found so far instead of hanging.
    _probe_within(search, max(_fs_probe_timeout(), 5.0))
    return list(out[:limit])


def _calibration_interpreter():
    """Pick the interpreter that can run the canonical four-stage recipe.

    Prefers ``APEXA_MIDAS_BIN``'s python — the blessed MIDAS pip environment, which
    is where a current midas-calibrate-v2 actually lives — and falls back to APEXA's
    own. Probing beats trusting a version pin: the operator gate-checks one env while
    APEXA may be running in another, which is exactly how a 0.22.0 gate-check ended up
    executing 0.5.3. Returns ``(python_exe, version, ok, why)``; cached per process.
    """
    global _CALIB_INTERP_CACHE
    if _CALIB_INTERP_CACHE is not None:
        return _CALIB_INTERP_CACHE

    candidates = []
    _bin = os.environ.get("APEXA_MIDAS_BIN", "").strip()
    if _bin:
        candidates.append(str(Path(_bin) / "python"))
    candidates.append(sys.executable)

    last_why = "no candidate interpreter was probed"
    probed_midas_bin = bool(_bin)
    for exe in candidates:
        try:
            probe = subprocess.run([exe, "-c", _CANONICAL_V2_PROBE],
                                   capture_output=True, text=True, timeout=90,
                                   env=dict(os.environ))
        except Exception as e:
            last_why = f"{exe}: probe failed ({type(e).__name__}: {e})"
            continue
        if probe.returncode == 0:
            ver = (probe.stdout or "").strip().splitlines()[-1:] or ["unknown"]
            _CALIB_INTERP_CACHE = (exe, ver[0], True, "")
            return _CALIB_INTERP_CACHE
        last_why = f"{exe}: {(probe.stderr or '').strip().splitlines()[-1:] or ['no detail']}"[:300]

    # The overwhelmingly common cause is APEXA_MIDAS_BIN not being set, so APEXA
    # probes its OWN venv -- which carries whatever midas-calibrate-v2 was locked,
    # typically older than the environment the beamline actually maintains. Say so
    # here rather than leaving the operator to infer it from a ModuleNotFoundError.
    if not probed_midas_bin:
        last_why += ("  [APEXA_MIDAS_BIN is not set, so only APEXA's own .venv was "
                     "probed. Set it to the MIDAS pip environment's bin/ -- in "
                     "APEXA's .env, not a shell export -- and restart.]")
    _CALIB_INTERP_CACHE = (sys.executable, "unknown", False, last_why)
    return _CALIB_INTERP_CACHE


#: Element K-edge energies (keV), same table and same source as
#: beamline_core_server.ELEMENT_EDGE_KEV -- the beamline's own e2lambda.sh.
_EDGE_KEV = {"ho": 55.615, "yb": 61.332, "lu": 63.314, "hf": 65.350,
             "ta": 67.411, "w": 69.525, "re": 71.676, "ir": 76.112,
             "au": 80.726, "pb": 88.005, "bi": 90.529}


def _edge_energy_check(energy_kev, source_text=""):
    """Is this energy a ROUNDED label for a monochromator parked on a K edge?

    Hard rule 9: lambda and Lsd are degenerate, so a wrong wavelength is absorbed
    into the fitted distance and the strain gate still passes. The rule also says
    where the right number comes from -- at an edge-tuned station the mono is set
    to a foil K edge and left there, and over 116 beamtimes 74 of the 82 with a
    logged energy sat within 0.3 % of one.

    A filename says what someone typed. `Ceria_63keV_...` is 63.000 to a parser
    and 63.314 keV (Lu) to the beamline. Measured at 20-ID: that 0.496 % gap put
    the fitted Lsd at 895.44 mm on a 900 mm setup -- within 98 um of exactly what
    the degeneracy predicts.

    Returns None, or a dict describing the suspicion. Never raises, never changes
    the value: only the operator knows whether the mono was on an edge.
    """
    try:
        e = float(energy_kev)
        if e <= 0:
            return None
        # Only flag values that look like a LABEL: integral, or one decimal.
        rounded = abs(e - round(e)) < 1e-9 or abs(e * 10 - round(e * 10)) < 1e-9
        if not rounded:
            return None
        best = min(_EDGE_KEV.items(), key=lambda kv: abs(kv[1] - e))
        el, edge = best
        rel = abs(edge - e) / edge
        if rel == 0 or rel > 0.01:          # within 1 %, but not already exact
            return None
        return {
            "given_kev": e,
            "nearest_edge": el.capitalize(),
            "edge_kev": edge,
            "relative_error": round(rel, 5),
            "lsd_bias_percent": round(rel * 100, 3),
            "note": (f"{e:g} keV looks like a rounded label and sits "
                     f"{rel*100:.3f} % from the {el.capitalize()} K edge "
                     f"({edge} keV). Wavelength and Lsd are degenerate (hard rule "
                     f"9), so if the monochromator is parked on that edge this "
                     f"biases the fitted distance by the same {rel*100:.3f} % "
                     f"and the strain gate will not catch it. Pass "
                     f"energy_kev={edge} if the run is edge-tuned."),
            "source": source_text,
        }
    except Exception:
        return None


def _assume_ok() -> bool:
    """Batch escape hatch for the confirmation gates below.

    Unattended reprocessing of a known dataset should not stop to ask. Set
    APEXA_ASSUME_SCAN_METADATA=1 and APEXA accepts inferred values again, with
    the inference still reported in the payload.
    """
    return str(os.environ.get("APEXA_ASSUME_SCAN_METADATA", "")).strip().lower() \
        in ("1", "true", "yes", "on")


def _needs_confirmation(tool: str, items: list, **extra) -> str:
    """Refuse, and say exactly what APEXA would have assumed and where from.

    Beamline scientists asked for this after a measured failure: the filename
    read `Ceria_63keV_...`, APEXA took 63.000 keV, and the monochromator was on
    the Lu K edge at 63.314. Wavelength and Lsd are degenerate (hard rule 9), so
    the 0.496 % error went into the fitted distance and the strain gate did not
    catch it -- 3057 ue, and ~5 ue once the real energy was supplied.

    A filename records what somebody typed. Acquisition metadata records what the
    file contains, not always what the instrument did. Neither is a measurement of
    the beam, so APEXA states its inference and stops rather than quietly adopting
    it. The agent relays the question, the operator answers once, and the value is
    then explicit for every downstream run -- which also makes it citable.
    """
    return format_result({
        "tool": tool,
        "status": "needs_confirmation",
        "nothing_was_run": True,
        "needs_confirmation": items,
        "error": ("APEXA will not assume these values. " +
                  "; ".join(f"{i['parameter']}: {i['why']}" for i in items)),
        "fix": ("Ask the operator, then pass them explicitly. They are then "
                "recorded in the run manifest and citable. For unattended "
                "reprocessing of a known dataset, set "
                "APEXA_ASSUME_SCAN_METADATA=1 to accept the inferred values."),
        **extra,
    })


def _calibration_handbook_rules(refs):
    """Resolve handbook rule NUMBERS to their text from the vendored capsule.

    The rules live in knowledge_base/capsules/calibrate-integrate/HARD_RULES.md,
    synced from MIDAS. Resolving them at report time rather than restating them in
    Python is the same principle the parameter guardrails already follow: a rule is
    changed by editing the handbook, never by editing a per-failure branch here. A
    rule edited upstream changes what APEXA says on the next capsule sync.

    Never raises; an unavailable capsule simply yields no rule text.
    """
    if not refs:
        return []
    try:
        from capsule_registry import hard_rules
        by_n = {r.get("n"): r.get("text", "") for r in hard_rules("calibrate-integrate")}
    except Exception:
        return []
    out = []
    for n in refs:
        txt = by_n.get(n)
        if txt:
            out.append({"n": n, "rule": txt,
                        "source": "calibrate-integrate/HARD_RULES.md"})
    return out


def _choose_calibration_engine(requested, image_path, resolved_wavelength):
    """Resolve ONE calibration engine, with the reason recorded.

    Replaces a four-branch cascade in which the first branch (the in-process native
    engine) ignored ``calibration_engine`` entirely — so ``calibration_engine="v2"``
    could silently run the v1 native engine instead, and return before output_dir
    handling and the outcome manifest were reached.

    Returns ``{engine, reason, interpreter, v2_version, fallbacks}`` where engine is
    one of ``canonical-v2`` | ``native`` | ``pip-console`` | ``legacy``.
    """
    req = (str(requested) or "auto").strip().lower()
    suffix = Path(image_path).suffix.lower()
    is_zarr = suffix in _CALIB_ZARR_SUFFIXES
    exe, ver, ok, why = _calibration_interpreter()
    fallbacks = []

    def _pick(engine, reason):
        return {"engine": engine, "reason": reason, "interpreter": exe,
                "v2_version": ver, "fallbacks": fallbacks}

    if req == "legacy":
        return _pick("legacy", "caller forced the legacy AutoCalibrateZarr engine")

    if req == "v2":
        # Explicit means explicit: never silently downgrade. The caller asked for the
        # canonical engine, so an unmet precondition is a refusal, not a different run.
        if is_zarr:
            return _pick("refuse", f"calibration_engine='v2' but the input is {suffix} — "
                                   "midas_calibrate_v2 has no zarr reader")
        if not resolved_wavelength:
            return _pick("refuse", "calibration_engine='v2' but no wavelength could be "
                                   "resolved from the arguments, filename or file metadata")
        if not ok:
            return _pick("refuse", f"calibration_engine='v2' but the canonical recipe is "
                                   f"not runnable: {why}")
        return _pick("canonical-v2", "caller requested the canonical v2 engine")

    if req == "v1":
        return _pick("native", "caller requested the v1 cascade "
                               "(native -> pip-console -> legacy)")

    # "auto" (the default): prefer canonical v2, record every reason it is not used.
    if is_zarr:
        fallbacks.append(f"canonical-v2 skipped: {suffix} is a zarr store, which "
                         "midas_calibrate_v2 cannot read")
    elif not resolved_wavelength:
        fallbacks.append("canonical-v2 skipped: no wavelength resolved")
    elif not ok:
        fallbacks.append(f"canonical-v2 skipped: {why}")
    else:
        return _pick("canonical-v2", "auto: the canonical four-stage recipe is available")
    return _pick("native", "auto: fell back to the v1 cascade")


_FIT_PRODUCT_KEYS = ("ResidualCorrectionMap", "PanelShiftsFile")
_TEMPLATE_PATH_KEYS = ("MaskFile",)


def _merge_refined_params(template_path, paramstest_path, out_path, im_trans=None):
    """Merge the refined geometry onto the full template and write it where every
    downstream consumer already looks.

    Two reasons this cannot just ship ``paramstest_v2.txt`` directly:
    ``write_v1_paramstest`` deliberately drops DATA_LOCATION_KEYS -- including
    ``MaskFile`` -- and ``CalibrationParams.to_text()`` omits MinRingRad/MaxRingRad/
    Width/EtaBinSize/RBinSize. Both are needed by integration. The template is the
    only place they survive.

    Returns ``(path, notes)``. Never raises; on failure returns ``(None, [why])``.
    """
    notes = []
    try:
        from apexa_lib import read_params, write_params
    except Exception as e:
        return None, [f"could not import apexa_lib for the param merge: {e}"]
    try:
        merged = read_params(template_path)
        refined = read_params(paramstest_path)

        # to_text() emits `px` twice -- once from the typed pxY field, once from the
        # passthrough `extra` dict. A line-by-line parse keeps the LAST, which is the
        # stale passthrough copy. px is not refined, so they normally agree; say so
        # loudly if they ever do not.
        px_vals = [ln.split()[1] for ln in Path(paramstest_path).read_text().splitlines()
                   if ln.strip().startswith("px ")]
        if len(px_vals) > 1 and len({float(v) for v in px_vals}) > 1:
            refined["px"] = float(px_vals[0])
            notes.append(f"paramstest_v2.txt carried conflicting px values {px_vals}; "
                         "kept the typed one")

        merged.update(refined)          # refined geometry wins over the template
        for k in ("bc_x", "bc_y", "lsd_um"):
            merged.pop(k, None)         # read_params conveniences, not file keys
        # Products of the fit that WROTE the template describe that geometry, not
        # this one. Carried over, a residual-correction map from an earlier
        # calibration would be applied on top of the new geometry -- and its
        # relative path no longer resolves from the new run folder anyway (20-ID:
        # 'ResidualCorrectionMap calib_ome0/residual_corr.bin' in six new files).
        dropped = [k for k in _FIT_PRODUCT_KEYS if k in merged and k not in refined]
        for k in dropped:
            merged.pop(k, None)
        if dropped:
            notes.append("not carried over from the template (products of the fit "
                         "that wrote it): " + ", ".join(dropped))
        # Inputs that ARE carried over must still resolve from the new folder.
        tdir = Path(template_path).expanduser().absolute().parent
        for k in _TEMPLATE_PATH_KEYS:
            v = merged.get(k)
            if isinstance(v, str) and v and not Path(v).expanduser().is_absolute():
                cand = tdir / v
                merged[k] = str(cand)
                notes.append(f"{k} made absolute against the template folder: {cand}"
                             + ("" if cand.exists() else " (NOT FOUND)"))
        # The image transform the fit applied at read time belongs to this geometry:
        # without it the next consumer reads ImTransOpt -1 (unset) and the C
        # integrator exits ("TransformationOptions can only be 0, 1, 2"), or a
        # tool that defaults to 0 integrates a mirrored frame (1-ID-C, Dec 2026:
        # ImTransOpt 2 passed as an argument, absent from the template and output).
        codes = [str(int(c)) for c in (im_trans or []) if str(c).strip() != ""]
        if codes:
            prev = str(merged.get("ImTransOpt", "")).split()
            merged["ImTransOpt"] = " ".join(codes)
            if prev and prev != codes:
                notes.append(f"ImTransOpt {' '.join(prev)} in the template replaced by "
                             f"{' '.join(codes)}, the transform the fit applied")
            elif not prev:
                notes.append(f"ImTransOpt {' '.join(codes)} written (the transform the "
                             "fit applied; it was not in the template)")
        write_params(merged, out_path)
        restored = [k for k in ("MaskFile", "MinRingRad", "MaxRingRad", "Width",
                                "EtaBinSize", "RBinSize")
                    if k in merged and k not in refined]
        if restored:
            notes.append("restored from the template (dropped by write_v1_paramstest "
                         "or to_text): " + ", ".join(restored))
        return str(out_path), notes
    except Exception as e:
        return None, [f"param merge failed: {type(e).__name__}: {e}"]


def _transform_for_params(param_path) -> tuple:
    """ImTransOpt for a calibration parameter file: its own line, else the transform
    recorded in the calibration manifest written beside it (APEXA_calibration.json,
    ``im_trans_applied``). Returns (codes, source) or ([], "")."""
    try:
        v = _read_param_value(Path(param_path), "ImTransOpt")
        if v:
            return str(v).split(), Path(param_path).name
        man = Path(param_path).parent / "APEXA_calibration.json"
        if man.is_file():
            d = json.loads(man.read_text())
            names = {str(d.get(k) or "") for k in ("refined_param_file",
                                                    "calibrated_parameters_file")}
            if str(Path(param_path).expanduser().absolute()) in names or Path(param_path).name in {
                    Path(n).name for n in names if n}:
                codes = [str(int(c)) for c in (d.get("im_trans_applied") or [])]
                if codes:
                    return codes, f"{man.name} (im_trans_applied)"
    except Exception:
        pass
    return [], ""


_INTEGRATOR_FATAL = re.compile(r"(can only be|Exiting\.|Segmentation fault|"
                               r"Could not|could not|Error|ERROR|Aborted)")


def _integrator_fatal_lines(out_dir, stdout: str, stderr: str, since: float) -> list:
    """Fatal lines from the integrator. integrator.py exits 0 even when its C child
    gives up, and the child's own words go to stdout/*.csv in the result folder."""
    lines = []
    texts = [stdout or "", stderr or ""]
    try:
        for f in sorted(Path(out_dir, "stdout").glob("*integrator_*.csv")):
            if f.stat().st_mtime >= since - 1:
                texts.append(f.read_text(errors="ignore"))
    except Exception:
        pass
    for t in texts:
        for ln in t.splitlines():
            ln = ln.strip()
            if ln and _INTEGRATOR_FATAL.search(ln) and len(ln) < 300:
                lines.append(ln)
    seen, out = set(), []
    for ln in lines:
        if ln not in seen:
            seen.add(ln)
            out.append(ln)
    return out


def _write_integration_outcome(out_dir, payload: dict,
                               filename: str = "APEXA_integration.json"):
    """Per-run integration outcome manifest — the same on-disk-truth pattern as
    ``_write_calibration_outcome``. Lets "what was integrated?" be answered from a
    single authoritative file (real output paths + per-file status), so the agent
    cites verified results instead of reconstructing plausible filenames after a
    forced finalize. Never raises. Returns the manifest path, or None.
    """
    try:
        from datetime import datetime, timezone
        d = Path(out_dir)
        d.mkdir(parents=True, exist_ok=True)
        rec = dict(payload)
        rec.setdefault("manifest", filename)
        rec.setdefault("written_at", datetime.now(timezone.utc).isoformat())
        p = d / filename
        p.write_text(json.dumps(rec, indent=2, default=str))
        print(f"  ↳ integration manifest: {p}", file=sys.stderr)
        return str(p)
    except Exception as _e:
        print(f"  ⚠ could not write integration manifest: {_e}", file=sys.stderr)
        return None


@mcp.tool()
@idempotent(
    engine_identity=lambda kw: None,  # external engine build is not yet fingerprinted
    tool="midas_auto_calibrate",
    anchor=lambda kw: (kw.get("output_dir")
                       or os.path.dirname(os.path.expanduser(kw.get("image_file") or ""))),
    salient=lambda kw: {k: kw.get(k) for k in (
        "image_file", "parameters_file", "dark_file", "calibration_engine",
        "energy_kev", "wavelength_angstrom", "seed_from_params", "threshold",
        "first_ring_nr", "lsd_guess", "bc_x_guess", "bc_y_guess",
        "image_transform", "data_loc", "template_param_file", "detector",
        "strain_gate_ue", "ignore_calibration_gate", "px_um",
        "lsd_tol_um", "trust_seed_lsd", "refine_distortion", "tol_tilts_deg",
        "calibration_pipeline", "skip_frame", "frame_count", "frame_reduce",
        "dark_location")},
)
@_report_elapsed
async def midas_auto_calibrate(
    image_file: str,
    parameters_file: str = "",
    dark_file: str = "",
    output_dir: str = "",
    lsd_guess: float = 1000000.0,
    bc_x_guess: float = 0.0,
    bc_y_guess: float = 0.0,
    n_iterations: int = 40,
    tol_shifts: float = 3.0,
    tol_rotation: float = 1.0,
    mult_factor: float = 2.5,
    first_ring_nr: int = 1,
    eta_bin_size: float = 5.0,
    threshold: int = 0,
    make_plots: int = 0,
    save_plots_hdf: str = "",
    image_transform: str = "",
    data_loc: str = "",
    energy_kev: float = 0.0,
    wavelength_angstrom: float = 0.0,
    calibration_engine: str = "auto",  # auto → canonical v2 when available, else the v1 cascade
    seed_from_params: str = "",        # trusted neighbour refined_MIDAS_params*.txt → seed BC/Lsd (robust fallback for low-SNR frames)
    host: str = "",
    template_param_file: str = "",     # v1 params supplying detector size/px/lattice for the canonical recipe
    detector: str = "",                # preset alias (see detector_presets.json) → tiled panel layout
    px_um: float = 0.0,                # detector pixel size in µm; overrides every guess
    lsd_tol_um: float = 0.0,           # override the Lsd bound (µm); default = template tolLsd (MIDAS: 15000)
    refine_distortion: str = "full",   # full | radial | none | "p2,p4,p5" — hard rule 11
    device: str = "",                  # "" / auto → measured gate (cpu unless a GPU is
                                       # measurably faster); cpu | cuda | cuda:N to force
    tol_tilts_deg: float = 0.0,        # ty/tz bound in degrees; default = template tolTilts (MIDAS: 3.0)
    trust_seed_lsd: bool = False,      # take the seeder's distance even if it contradicts the recorded one
    strain_gate_ue: float = 100.0,     # held-out strain cap, µε (handbook §4)
    ignore_calibration_gate: bool = False,  # accept a result that fails the strain gate
    threads_per_worker: int = 0,       # 0 = task profile; series supplies its admitted budget
    calibration_pipeline: str = "four-stage",
    skip_frame: int = 0,
    frame_count: int = 0,
    frame_reduce: str = "median",
    dark_location: str = "",           # HDF5 dataset of a dark stored INSIDE the image file
) -> str:
    """Calibrate a powder diffraction detector with MIDAS and save geometry plus validation.

    Call this native tool on the ORIGINAL image; it handles image reading, frame
    reduction, orientation, scope checking, solver execution and output persistence.
    Use explicit operator values for energy, pixel pitch, image transform and frames.
    Do not pre-average the image or assemble MIDAS Python objects in shell scripts.

    calibration_engine="auto" prefers canonical MIDAS v2 when available and
    reports fallback reasons. "v2" requires that engine; "v1" and "legacy"
    explicitly select older routes. The default is auto, not v1.

    calibration_pipeline="four-stage" retains the existing multi-stage/spline
    recipe and supports detector panels and explicit parameter restrictions.
    "tilted" uses MIDAS's single-panel pipeline for unknown or substantial detector
    tilt, with its ring-position gate. It requires CPU, one phase, square pixels
    and the built-in refinement settings. PASS is accepted, WARN provisional,
    FAIL rejected. Ring agreement does not establish absolute geometry accuracy.

    Args:
        image_file: Exact original detector file path. HDF5, TIFF and other MIDAS formats.
        output_dir: Explicit analysis directory for results; do not use the raw-data directory.
        calibration_engine: auto, v2, v1, or legacy.
        calibration_pipeline: four-stage (default) or tilted. Pipeline/frame controls require v2.
        data_loc: Exact HDF5 detector dataset path; v2 defaults to exchange/data.
        skip_frame: Number of initial IMAGE frames to omit (default 0); not applied to a separate dark.
        frame_count: Exact number of image frames after skipping; 0 uses all remaining. Bounded counts require HDF5.
        frame_reduce: mean or median (default median). Follow the operator's specified reduction.
        image_transform: MIDAS codes: 0 none, 1 flip columns, 2 flip rows, 3 transpose; applied once.
        energy_kev: Independently supplied beam energy, in keV; takes precedence over filename labels.
        wavelength_angstrom: Independently supplied wavelength; do not infer it by optimizing fit quality.
        px_um: Detector pixel pitch in micrometres; an explicit value overrides shape heuristics.
        dark_file: Optional measured dark file; separate dark frames are not skipped with image frames.
        parameters_file: Optional template providing detector/lattice settings, not a fitted-geometry target.
        template_param_file: Explicit template, taking precedence over parameters_file.
        lsd_guess: Nominal distance in micrometres when known; not a ground-truth scoring reference.
        trust_seed_lsd: True uses the data-derived seed instead of any supplied or filename distance hint.
            This discards the hint; it does not test whether that hint is wrong.
        detector: Optional detector-layout preset, required when appropriate for panel refinement.
        refine_distortion: Four-stage only: full, radial, none, or an explicit p-key list.
        tol_tilts_deg: Four-stage only: explicit tilt-bound override.
        lsd_tol_um: Four-stage only: explicit distance-bound override.
        device: Use cpu for tilted; four-stage also supports qualified accelerator devices.
        threads_per_worker: Explicit thread budget, or 0 for the admitted task profile.
        strain_gate_ue: Four-stage strain threshold; tilted uses its own ring-position gate.
        ignore_calibration_gate: Four-stage override only; tilted retains PASS/WARN/FAIL.

    Returns:
        JSON with effective inputs, frame selection, applied transform, gate,
        artifact paths and hashes, scientific decision when available, and an
        APEXA_calibration.json outcome record. Use these returned facts to write
        any requested final decision manifest and report limitations promptly.
    """
    _CALIB_T0.set(time.monotonic())     # every terminal payload records elapsed_s
    if (calibration_pipeline not in ("four-stage", "tilted") or skip_frame < 0
            or frame_count < 0 or frame_reduce not in ("mean", "median")):
        return format_result({"tool": "midas_auto_calibrate", "status": "error",
                              "nothing_was_run": True,
                              "error": "Invalid pipeline or frame-selection controls"})
    try:
        print(f"\n{'='*70}", file=sys.stderr)
        print(f"🔧 midas_auto_calibrate called:", file=sys.stderr)
        print(f"   Image: {image_file}", file=sys.stderr)
        print(f"   Params: {parameters_file}", file=sys.stderr)
        print(f"{'='*70}\n", file=sys.stderr)

        # ── Remote-locality guard (fail-closed) ─────────────────────────────
        # Calibration is the ONE MIDAS tool not yet routed over SSH: its driver is
        # deeply local-FS-coupled (in-process native engine, local image-header
        # probe for detector shape, symlink-based calibrant auto-detection,
        # cwd-relative outputs, glob read-back). Silently running it local-blind on
        # a /gdata image would either error confusingly or, worse, calibrate the
        # wrong thing. So when the data resolves to a remote analysis host, REFUSE
        # with an actionable message instead of guessing — same fail-closed
        # principle as the deletion gate. (Full remote routing is the tracked
        # follow-up; ring-thresh and run_ff_hedm_full_workflow ARE remote-capable.)
        _cal_decision = decide_exec_host(image_file, parameters_file, dark_file,
                                         host=host)
        if _cal_decision.get("error"):
            return format_result({"tool": "midas_auto_calibrate", "status": "error",
                                  "error": _cal_decision.get("reason")})
        if _cal_decision.get("is_remote"):
            _ch = _cal_decision.get("host")
            _diag = _cal_decision.get("diagnosis") or {}
            return format_result({
                "tool": "midas_auto_calibrate", "status": "error",
                "is_remote": True, "host": _ch,
                "nothing_was_run": True,
                # Say WHY this fired. The common false positive is APEXA running ON
                # the data host under a name the registry does not use -- in which
                # case nothing is remote and no SSH is needed at all.
                "locality_reason": _cal_decision.get("reason"),
                "diagnosis": _diag,
                "if_this_is_the_data_host": (
                    "Then this refusal is wrong and the registry name simply does "
                    "not match this machine's hostname. Do NOT work around it with "
                    "run_remote_command -- that bypasses the lint gate, the strain "
                    "gate and the output verifier. Set APEXA_FORCE_REMOTE_EXEC=0 "
                    "(forces local, beats the registry) or APEXA_LOCAL_HOSTNAMES="
                    "<the registry's name for this host>, then re-run this tool."),
                "error": (
                    f"The calibrant data resolves to remote host '{_ch}', but "
                    "midas_auto_calibrate does not yet run over SSH (remote routing "
                    "is the tracked follow-up — its driver is local-FS-coupled). "
                    "NOTHING was run — no local-blind calibration was attempted. "
                    "Options: (1) run the calibration on the analysis host and point "
                    "APEXA at the resulting refined_MIDAS_params*.txt, or "
                    "(2) stage the calibrant image locally and re-run. Note: "
                    "calibrate_ring_thresholds and run_ff_hedm_full_workflow ARE "
                    "remote-capable and route to the data host automatically."
                ),
            })

        # ── Trusted-seed fallback ──────────────────────────────────────────
        # Robust path for low-SNR frames (e.g. CeO2 att5): seed BC + Lsd from a
        # neighbour's known-good refined_MIDAS_params*.txt so auto ring-detection
        # can't wander into a false basin. Reads the CORRECT complete geometry
        # (both BC coords, Lsd already in µm) — the seed the agent tried to hand-
        # write and got wrong. Only fills guesses the caller left at defaults.
        # A seed file's tilts are NOT applied: seed_from_params seeds BC and Lsd,
        # and the canonical recipe starts ty/tz at 0. That used to happen
        # silently -- at 20-ID an agent "seeded tz = -3.5" to test a railed scan,
        # the box stayed [-3, 3], and the test was another default run that
        # nobody could tell apart from a real result. Now the payload says so.
        _seed_tilt_note = ""
        # lsd_guess defaults to 1,000,000 um, which is also a real 1 m setup; a
        # value from the caller or a seed file must not be mistaken for "unset".
        _lsd_given = float(lsd_guess) != 1000000.0
        if seed_from_params:
            _sp = Path(seed_from_params).expanduser().absolute()
            if not _sp.exists():
                return format_result({"tool": "midas_auto_calibrate", "status": "error",
                                      "error": f"seed_from_params not found: {_sp}"})
            try:
                _seed = {}
                for _ln in _sp.read_text().splitlines():
                    _p = _ln.split()
                    if not _p:
                        continue
                    if _p[0] == "BC" and len(_p) >= 3:
                        _seed["bc_y"] = float(_p[1]); _seed["bc_x"] = float(_p[2])
                    elif _p[0] == "Lsd" and len(_p) >= 2:
                        _seed["lsd"] = float(_p[1])
                    elif _p[0] in ("ty", "tz") and len(_p) >= 2:
                        _seed[_p[0]] = float(_p[1])
                if not _lsd_given and "lsd" in _seed:
                    lsd_guess = _seed["lsd"]            # µm, as written in the params file
                    _lsd_given = True
                if bc_x_guess == 0.0 and "bc_x" in _seed:
                    bc_x_guess = _seed["bc_x"]
                if bc_y_guess == 0.0 and "bc_y" in _seed:
                    bc_y_guess = _seed["bc_y"]
                print(f"  ↳ seeded from {_sp.name}: Lsd={_seed.get('lsd')} µm, "
                      f"BC (Y, Z)=({_seed.get('bc_y')}, {_seed.get('bc_x')}) px",
                      file=sys.stderr)
                _tilts = {k: _seed[k] for k in ("ty", "tz") if abs(_seed.get(k, 0.0)) > 1e-6}
                if _tilts:
                    _seed_tilt_note = (
                        f"seed_from_params tilts {_tilts} were NOT applied: only BC and Lsd "
                        f"are seeded, and the canonical recipe starts ty/tz at 0, so the "
                        f"tilt box is 0 +/- tol_tilts_deg. To reach a tilt outside that "
                        f"box, raise tol_tilts_deg; do not read this run as a tilt-seed test.")
                    print(f"  ⚠ {_seed_tilt_note}", file=sys.stderr)
            except Exception as _e:
                return format_result({"tool": "midas_auto_calibrate", "status": "error",
                                      "error": f"could not parse seed_from_params {_sp}: {_e}"})

        # AutoCalibrateZarr.py is the LEGACY engine's driver and needs a MIDAS
        # repo clone. Only the legacy path uses it -- canonical v2, the in-process
        # native engine and the pip console script all run from the pip midas-suite
        # with no clone at all. This check used to run here, unconditionally, and
        # early-return -- so on a pip-only host (the deployment MIDAS now specifies:
        # "no repo clone needed") calibration was refused outright even though the
        # engine that would have run needs nothing from the clone. Deferred to the
        # legacy branch, where it is actually a precondition.
        autocal_script = MIDAS_ROOT / "utils" / "AutoCalibrateZarr.py"

        # Expand paths
        image_path = Path(image_file).expanduser().absolute()
        print(f"✓ Image path: {image_path} (exists: {image_path.exists()})", file=sys.stderr)

        param_path = None
        if parameters_file:
            param_path = Path(parameters_file).expanduser().absolute()
            print(f"✓ Param path: {param_path} (exists: {param_path.exists()})", file=sys.stderr)
        elif template_param_file:
            print(f"✓ Template: {Path(template_param_file).expanduser().absolute()}",
                  file=sys.stderr)
        else:
            print("  No parameter or template file provided — detector settings come "
                  "from the image and the detector registry", file=sys.stderr)

        # Auto-search for image file if not found
        if not image_path.exists():
            print(f"⚠ Image file not found at: {image_path}", file=sys.stderr)

            # Search the specified directory AND up the dataset tree. The agent
            # often points calibration at a per-run subfolder
            # (.../calibration/lab6_att3/IMG.h5) without copying the raw frame
            # there, while the frame lives at the dataset root (.../ai_tune/).
            # Walk up a few parents so the exact-basename match finds it, instead
            # of falling back to CWD and picking nothing.
            specified_dir = image_path.parent
            search_dirs = []
            _d = specified_dir
            for _ in range(5):   # subfolder + up to 4 parents
                if _d.exists() and _d not in search_dirs:
                    search_dirs.append(_d)
                if _d.parent == _d:
                    break
                _d = _d.parent
            if not search_dirs:   # bare filename / nothing on disk → last resort
                search_dirs = [Path.cwd()]

            print(f"  Searching in: {', '.join(str(d) for d in search_dirs)}", file=sys.stderr)

            search_patterns = ["*.tif", "*.tiff", "*.ge", "*.ge1", "*.ge2", "*.ge3", "*.ge4", "*.ge5", "*.h5", "*.hdf5", "*.nxs"]
            found_files = []
            for search_dir in search_dirs:
                if search_dir.exists():
                    for pattern in search_patterns:
                        found_files.extend(search_dir.glob(pattern))

            # Filter symlinks to avoid duplicates
            found_files = [f for f in found_files if not f.is_symlink()]

            if found_files:
                # Try exact stem match first, then partial match
                search_stem = image_path.stem.lower()
                exact_match = next((f for f in found_files if f.stem.lower() == search_stem), None)
                if exact_match:
                    image_path = exact_match
                    print(f"  ✓ Exact match: {image_path}", file=sys.stderr)
                else:
                    partial_match = next((f for f in found_files if search_stem in f.stem.lower()), None)
                    if partial_match:
                        image_path = partial_match
                        print(f"  ✓ Partial match: {image_path}", file=sys.stderr)
                    else:
                        # List what was found so the user can pick
                        file_list = "\n".join(f"  - {f.parent.name}/{f.name}" for f in found_files[:10])
                        return format_result({
                            "tool": "midas_auto_calibrate",
                            "status": "error",
                            "error": f"File '{image_path.name}' not found. Files in {specified_dir}:\n{file_list}\n\nPlease provide the exact filename."
                        })
            else:
                return format_result({
                    "tool": "midas_auto_calibrate",
                    "status": "error",
                    "error": f"No diffraction images found in {specified_dir}. Please provide the full absolute path to the image file."
                })

        # Auto-search for parameters file if specified but not found
        if param_path and not param_path.exists():
            print(f"⚠ Parameters file not found at: {param_path}", file=sys.stderr)

            # Search in image directory and cwd
            search_dirs = {param_path.parent, image_path.parent, Path.cwd()}
            param_patterns = ["*arameters*.txt", "*params*.txt", "*Params*.txt", "refined_MIDAS_params*.txt"]
            found_params = []
            for search_dir in search_dirs:
                if search_dir.exists():
                    for pattern in param_patterns:
                        found_params.extend(search_dir.glob(pattern))

            # Filter out obvious non-parameter files (< 10KB)
            found_params = [p for p in found_params if p.stat().st_size < 10000]

            if found_params:
                found_params.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                search_basename = param_path.stem.lower()
                basename_match = next(
                    (f for f in found_params if search_basename in f.stem.lower() or "param" in f.stem.lower()),
                    None
                )
                param_path = basename_match if basename_match else found_params[0]
                print(f"  ✓ Using: {param_path}", file=sys.stderr)
            else:
                # No param file found — let AutoCalibrateZarr.py auto-detect
                print(f"  No parameter file found — falling back to auto-detection from filename", file=sys.stderr)
                param_path = None

        # Determine file type for ConvertFile flag
        suffix = image_path.suffix.lower()
        # v10: format is auto-detected from extension — ConvertFile is optional.
        # We still pass it explicitly so the conversion path is unambiguous.
        if suffix in ['.zip']:
            convert_file = 0  # Zarr zip
        elif suffix in ['.h5', '.hdf5', '.hdf', '.nxs']:
            convert_file = 1  # HDF5 / NeXus
        elif suffix in ['.ge', '.ge1', '.ge2', '.ge3', '.ge4', '.ge5']:
            convert_file = 2  # GE binary
        elif suffix in ['.tif', '.tiff']:
            convert_file = 3  # TIFF
        else:
            return format_result({
                "tool": "midas_auto_calibrate",
                "status": "error",
                "error": f"Unsupported file format: {suffix}. Supported: .zip (Zarr), .h5/.hdf5 (HDF5), .ge/.ge1-.ge5 (GE binary), .tif/.tiff (TIFF)"
            })

        # Save original filename before symlink creation (for energy extraction)
        original_filename = image_path.name
        if image_path.is_symlink():
            original_filename = image_path.resolve().name

        # ── Resolve X-ray wavelength (Å) from the best available source ──────
        # Priority: explicit arg > filename keV token > HDF5 instrument metadata.
        # A param file carries its own Wavelength, so we only inject --wavelength
        # when none was supplied. Every source is logged so the value can be
        # sanity-checked — APEXA never silently guesses (MIDAS rightly refuses).
        from apexa_units import kev_to_angstrom
        original_stem = Path(original_filename).stem
        _resolved_wl = None
        _wl_source = None

        # 1. Explicit override from the caller (energy_kev or wavelength_angstrom).
        if wavelength_angstrom and wavelength_angstrom > 0:
            _resolved_wl = float(wavelength_angstrom)
            _wl_source = f"wavelength_angstrom arg ({_resolved_wl:.6f} Å)"
        elif energy_kev and energy_kev > 0:
            _resolved_wl = kev_to_angstrom(float(energy_kev))
            _wl_source = f"energy_kev arg ({float(energy_kev):.4f} keV)"

        # 2. keV token in the original filename (e.g. 61p332keV, 71.676keV).
        if _resolved_wl is None:
            energy_match = re.search(
                r'(?:^|[_\-])([\d]+(?:[p.][\d]+)?)keV(?:[_\-.]|$)',
                original_stem, re.IGNORECASE
            )
            if energy_match:
                _kev_fn = float(energy_match.group(1).replace('p', '.'))
                if _kev_fn > 0:
                    _resolved_wl = kev_to_angstrom(_kev_fn)
                    _wl_source = f"filename keV token ({_kev_fn} keV)"

        # 3. Instrument metadata inside the HDF5 file itself. Fair for an
        #    APEXA-vs-expert benchmark — it reads the scan's own recorded energy,
        #    not the expert's analysis output. Only when no param file supplies it.
        if _resolved_wl is None and not param_path:
            _wl_probe, _probe_src = await asyncio.to_thread(_probe_wavelength_from_hdf5, image_path)
            if _wl_probe:
                _resolved_wl = _wl_probe
                _wl_source = _probe_src

        _edge_warn = None
        if _resolved_wl:
            print(f"✓ Wavelength resolved from {_wl_source}: λ = {_resolved_wl:.6f} Å",
                  file=sys.stderr)
            # Cross-check against the foil K edges, as hard rule 9 instructs.
            try:
                from apexa_units import angstrom_to_kev as _a2k
                _edge_warn = _edge_energy_check(_a2k(_resolved_wl), _wl_source or "")
            except Exception:
                _edge_warn = None
            if _edge_warn:
                print(f"  ⚠ energy check: {_edge_warn['note']}", file=sys.stderr)
        else:
            print("  ⚠ No wavelength from arg / filename / HDF5 metadata. MIDAS "
                  "will need a param file or will error. Pass energy_kev=<value> "
                  "to set it explicitly.", file=sys.stderr)

        # The energy is not APEXA's to guess. A filename token and an HDF5 probe
        # are both inferences; only an explicit argument or a parameter file is a
        # statement. Hard rule 9 makes this consequential rather than pedantic:
        # lambda is degenerate with Lsd, so a wrong energy is absorbed into the
        # distance and the gate still passes.
        _wl_inferred = bool(_wl_source) and (
            "filename" in _wl_source or "HDF5" in _wl_source or "hdf5" in _wl_source)
        if _resolved_wl and _wl_inferred and not param_path and not _assume_ok():
            _cands = []
            if _edge_warn:
                _cands.append(f"{_edge_warn['edge_kev']} keV "
                              f"({_edge_warn['nearest_edge']} K edge — "
                              f"{_edge_warn['lsd_bias_percent']}% Lsd bias if this "
                              f"is the right one)")
            try:
                from apexa_units import angstrom_to_kev as _a2k
                _cands.append(f"{_a2k(_resolved_wl):.4f} keV (as inferred)")
            except Exception:
                pass
            return _needs_confirmation(
                "midas_auto_calibrate",
                [{"parameter": "energy_kev",
                  "inferred_value": round(_a2k(_resolved_wl), 4),
                  "inferred_from": _wl_source,
                  "candidates": _cands,
                  "why": (f"taken from {_wl_source}, which records what someone "
                          "typed, not what the monochromator was set to")}],
                image=str(image_path),
                energy_edge_check=_edge_warn,
                hint=("Ask the beamline scientist for the incident energy. If the "
                      "station is edge-tuned, it is the tabulated K edge of the "
                      "foil, not the rounded number in the filename."))

        # Extract Lsd guess from original filename if present (e.g. 650mm, 210mm)
        lsd_match = re.search(
            r'(?:^|[_\-])([\d]+(?:[p.][\d]+)?)mm(?:[_\-.]|$)',
            original_stem, re.IGNORECASE
        )
        if lsd_match and lsd_guess >= 1000000:  # Only if user didn't provide one
            dist_mm = float(lsd_match.group(1).replace('p', '.'))
            lsd_from_filename = int(dist_mm * 1000)  # mm → µm
            print(f"✓ Extracted Lsd from original filename: {dist_mm} mm → {lsd_from_filename} µm", file=sys.stderr)

        # ── Auto-resolve the dark frame if the caller didn't pass one ─────────
        # Dark subtraction is required for reliable ring fitting; when it's
        # missing, v2's E-step finds no peaks on attenuated calibrants
        # ("E-step produced no fitted points"). The model should pass dark_file,
        # but calibration must not depend on it remembering — same poka-yoke as
        # auto-detecting wavelength/calibrant/Lsd from the filename.
        # A caller-supplied dark gets the SAME sanity checks as an auto-resolved
        # one. _find_dark_for_image already refuses MIDAS intermediates and
        # format-incompatible files -- it names dark_*.tif.ge.analysis.MIDAS.ge5 in
        # its own comment -- but nothing applied those rules to an explicit
        # dark_file, so a model that had merely SEEN such a file in a directory
        # listing could hand it straight to an engine that cannot read it. Observed:
        # the pip console died with "unknown image extension: .ge5" and the legacy
        # engine with PIL's "cannot load this image", neither naming the real
        # problem.
        if dark_file and Path(dark_file).expanduser().exists():
            _dk = Path(dark_file).expanduser()
            _dname = _dk.name.lower()
            _why = ""
            if ".analysis." in _dname or ".midas." in _dname:
                _why = ("it is a MIDAS-generated intermediate from a previous run, "
                        "not a raw dark frame")
            elif _dk.suffix.lower() != image_path.suffix.lower():
                _why = (f"its format ({_dk.suffix}) does not match the image "
                        f"({image_path.suffix}); the calibration engines read the "
                        "dark with the image's reader")
            if _why:
                return format_result({
                    "tool": "midas_auto_calibrate", "status": "error",
                    "error": f"the supplied dark_file cannot be used: {_why}.",
                    "dark_file": str(_dk), "image_file": str(image_path),
                    "nothing_was_run": True,
                    "fix": ("Pass a raw dark frame in the same format as the image, "
                            "or omit dark_file entirely — APEXA auto-resolves one "
                            "when a compatible raw dark exists beside the data. A "
                            "wrong dark does not fail loudly in every engine: a "
                            "wrong-exposure one moved a fitted Lsd from 1052 mm to "
                            "578 mm without erroring."),
                })

        if not (dark_file and Path(dark_file).expanduser().exists()):
            _auto_dark = await asyncio.to_thread(_find_dark_for_image, image_path)
            if _auto_dark:
                dark_file = _auto_dark
                print(f"✓ Auto-resolved dark frame (none passed): {dark_file}",
                      file=sys.stderr)
            else:
                print("  ⚠ No separate dark file passed or found beside the data; "
                      "an HDF5 image is checked next for a dark stored inside it "
                      "(exchange/data_dark). Without either, the fit runs on raw "
                      "counts.", file=sys.stderr)

        # Output location is GENERIC: if the caller gives output_dir, use it;
        # otherwise fall back to the MIDAS-natural default (the image's dir, as
        # AutoCalibrateZarr does). APEXA does NOT invent a subfolder scheme here
        # — when the location matters and isn't specified, the AGENT asks the
        # user for it before calling this tool (see APEXA_AGENT prompt).
        _calib_out = (Path(output_dir).expanduser().absolute()
                      if output_dir else image_path.parent)
        # The default (image_path.parent) lands next to the detector image, inside the
        # data/ tree. Refuse rather than write refined params/outputs there — ask the
        # agent for an analysis/output dir (handbook: calibration output is NOT raw data).
        _blocked = _guard_output_dir("midas_auto_calibrate", _calib_out)
        if _blocked:
            return _blocked
        _announce_output("midas_auto_calibrate", _calib_out,
                         engine=str(calibration_engine), image=image_path.name)

        # ── Engine resolution: ONE decision, with the reason recorded ──────────
        # Previously four branches were tried in sequence and the FIRST (the
        # in-process native engine, below) ignored calibration_engine entirely, so
        # calibration_engine="v2" could silently run the v1 native engine instead.
        _eng = await asyncio.to_thread(_choose_calibration_engine, calibration_engine, image_path, _resolved_wl)
        if (_eng['engine'] != 'canonical-v2' and
                (calibration_pipeline != 'four-stage' or skip_frame or frame_count or frame_reduce != 'median')):
            return format_result({"tool": "midas_auto_calibrate", "status": "error",
                                  "nothing_was_run": True,
                                  "error": "Explicit pipeline/frame controls require the canonical v2 engine",
                                  "engine_reason": _eng['reason']})
        print(f"[engine] {_eng['engine']} — {_eng['reason']}", file=sys.stderr)
        for _fb in _eng["fallbacks"]:
            print(f"[engine]   {_fb}", file=sys.stderr)
        # A silent downgrade is how a 43-file series ends up computed by the engine
        # you were trying to stop using. Falling back is legitimate, but it is not a
        # detail: say plainly which engine will produce the numbers.
        if _eng["engine"] != "canonical-v2" and _eng["fallbacks"]:
            print("[engine]   ⚠ NOT using the canonical handbook recipe — this run's "
                  f"geometry will come from the '{_eng['engine']}' path. Fix the "
                  "reason above before trusting a series.", file=sys.stderr)

        if _eng["engine"] == "refuse":
            return format_result({
                "tool": "midas_auto_calibrate", "status": "error",
                "error": _eng["reason"],
                "engine_requested": str(calibration_engine),
                "interpreter": _eng["interpreter"],
                "midas_calibrate_v2": _eng["v2_version"],
                "nothing_was_run": True,
                "image": str(image_path),
                "fix": ("Use calibration_engine=\"auto\" to let APEXA fall back to the "
                        "v1 cascade, or fix the precondition named above. An explicit "
                        "\"v2\" never downgrades silently — that is the point."),
            })

        # ── Canonical v2: the four-stage recipe from the calibrate-integrate ──
        # capsule (phase-4-calibrate.md §4), run via _calibrate_runner.py.
        import apexa_compute as _AC
        _prof = _AC.profile_for("calibration")
        if threads_per_worker > 0:
            _prof = _AC.replace(_prof, threads_per_worker=threads_per_worker)
        _exec_plan = await asyncio.to_thread(
            _AC.plan, 1, "calibration", profile=_prof,
            device=device or os.environ.get("APEXA_MIDAS_DEVICE", ""),
            # A stand-alone call may use idle cores; a frame inside a series
            # (threads_per_worker given) keeps the share the series planned.
            spread_spare=not threads_per_worker)
        if _exec_plan.n_workers == 0:
            return format_result({"tool": "midas_auto_calibrate",
                                  "status": "resource_unavailable", "success": False, "nothing_was_run": True,
                                  "error": _exec_plan.reason, "compute": _exec_plan.as_dict()})
        _worker_env = _AC.worker_env(_exec_plan)
        device = _exec_plan.device

        # ── Native engine attempt ──────────────────────────────────────────
        # Native-first: if midas_calibrate is pip-installed (midas-suite),
        # run the pure-Python engine. Fall back to AutoCalibrateZarr.py
        # when the package is missing or the hardware gate fails (CPU-only).
        # Set APEXA_USE_NATIVE_MIDAS=0 to force the subprocess path.
        # Gated on the RESOLVED engine. This branch used to run whenever a
        # parameters_file was present, ignoring calibration_engine entirely — so
        # calibration_engine="v2" silently executed the v1 native engine, and
        # returned before output_dir handling, wavelength resolution and the
        # outcome manifest were ever reached.
        _native_disabled = os.environ.get("APEXA_USE_NATIVE_MIDAS") == "0"
        _req_engine = str(calibration_engine).strip().lower()
        if _req_engine in ("v1", "native"):
            _allow_native = True
        elif _req_engine == "auto":
            # Under "auto" the canonical recipe wins when it can run; native is the
            # first fallback, so only try it here when canonical-v2 is ruled out.
            # _calibration_interpreter() is cached, so this costs one probe.
            _allow_native = not (
                (await asyncio.to_thread(_calibration_interpreter))[2]
                and Path(image_file).suffix.lower() not in _CALIB_ZARR_SUFFIXES)
        else:
            _allow_native = False   # "v2" / "legacy" never take this path
        if (not _native_disabled and _allow_native and device != "cpu"
                and parameters_file and not image_transform):
            try:
                _native_out = Path(output_dir).expanduser().absolute() if output_dir else Path(image_file).expanduser().absolute().parent
                _native_out.mkdir(parents=True, exist_ok=True)
                _native_request = {"image_file": image_file, "parameters_file": parameters_file,
                                   "dark_file": dark_file, "n_iterations": n_iterations,
                                   "output_file": str(_native_out / "refined_MIDAS_params_native.txt")}
                print("[engine] trying native midas_calibrate in an owned worker…", file=sys.stderr)
                _native = await _run_planned_subprocess(_exec_plan,
                    [sys.executable, str(Path(__file__).with_name("_native_calibration_runner.py"))],
                    input=json.dumps(_native_request),
                    env=_worker_env,
                    timeout=int(os.environ.get("APEXA_CALIB_TIMEOUT", "7200")))
                result_dict = json.loads(_native.stdout)
                if _native.returncode == 0:
                    return format_result(result_dict)
                print(f"[engine] native unavailable/failed: {result_dict.get('error')}", file=sys.stderr)
            except subprocess.TimeoutExpired:
                return format_result({"tool": "midas_auto_calibrate", "status": "timeout",
                                      "error": "native calibration worker timed out and was stopped",
                                      "nothing_was_run": False})
            except ResourceUnavailable:
                raise
            except Exception as e:
                # Any other native failure → fall back; don't lose the user.
                print(f"[engine] native call raised {type(e).__name__}: {e}",
                      file=sys.stderr)
                print("[engine] falling back to subprocess (AutoCalibrateZarr.py)",
                      file=sys.stderr)

        if _eng["engine"] == "canonical-v2":
            _v2_out = (Path(output_dir).expanduser().absolute()
                       if output_dir else image_path.parent)
            _v2_out.mkdir(parents=True, exist_ok=True)
            _calib_v2 = _detect_calibrant_from_name(original_stem)
            _ny2, _nz2, _px2 = await asyncio.to_thread(_detector_shape_and_px, image_path)

            # Template: explicit -> caller's parameters_file -> synthesized from the
            # sourced detector registry. It supplies detector size, pixel size,
            # lattice and thresholds; the recipe overwrites all geometry from the
            # seed, so nothing is inherited from a previous answer (hard rule 2).
            _tmpl = ""
            if template_param_file and Path(template_param_file).expanduser().exists():
                _tmpl = str(Path(template_param_file).expanduser().absolute())
            elif param_path and Path(param_path).exists():
                _tmpl = str(param_path)
            else:
                _auto_tmpl = _v2_out / f"{original_stem}_v2_template.txt"
                _dk0, _dpre0 = _resolve_detector_preset(detector)
                if not isinstance(_dpre0, dict):
                    _dpre0 = {}          # a miss returns the known-key LIST, not a dict
                _syn_px = (float(px_um) if px_um and float(px_um) > 0
                           else float(_dpre0.get("px_um") or _px2))
                _ok_t, _err_t = _synthesize_calibration_params(
                    _auto_tmpl, calibrant=_calib_v2, wavelength=float(_resolved_wl),
                    px_um=_syn_px, ny=int(_ny2), nz=int(_nz2),
                    lsd_um=float(lsd_guess if lsd_guess < 1_000_000
                                 else (lsd_from_filename if lsd_match else 1_000_000.0)),
                    bc_y=float(_nz2) / 2.0, bc_x=float(_ny2) / 2.0,
                    eta_bin=float(eta_bin_size), n_iter=int(n_iterations),
                    mult=float(mult_factor))
                if not _ok_t:
                    return format_result({
                        "tool": "midas_auto_calibrate", "status": "error",
                        "error": f"could not build a template parameter file: {_err_t}",
                        "nothing_was_run": True, "image": str(image_path),
                        "fix": "Pass parameters_file= or template_param_file=.",
                    })
                _tmpl = str(_auto_tmpl)

            # ImTransOpt is resolved HERE and applied exactly once, at read time,
            # inside the runner. It must not also reach the pipeline via the
            # template's `extra` — the runner clears spec.im_trans for that reason.
            _tr, _tr_src = _resolve_image_transform(image_path, image_transform,
                                                    Path(_tmpl))

            _dark_abs = (str(Path(dark_file).expanduser().absolute())
                         if dark_file and Path(dark_file).expanduser().exists() else "")
            # No separate dark: many HDF5 layouts (APS exchange, Varex at 20-ID)
            # carry the dark inside the image file. Use it rather than fitting raw
            # counts; a caller-named dataset is still checked for real counts.
            _dark_loc = ""
            if not _dark_abs and image_path.suffix.lower() in (".h5", ".hdf5", ".nxs"):
                _dark_loc = await asyncio.to_thread(
                    _in_file_dark_dataset, image_path, dark_location, data_loc)
                if _dark_loc:
                    print(f"✓ Using the dark stored in the image file: {_dark_loc}",
                          file=sys.stderr)
                elif dark_location:
                    return format_result({
                        "tool": "midas_auto_calibrate", "status": "error",
                        "nothing_was_run": True,
                        "error": (f"dark_location {dark_location!r} is absent from "
                                  f"{image_path.name} or holds no counts."),
                        "fix": "Name the dataset that holds real dark counts, or omit it."})
            _run_started = time.time()
            # Pixel size precedence: explicit argument > the template's own `px`
            # line > a detector preset > the shape guess. Never let the guess
            # override a stated value: _detector_shape_and_px maps 2880² to 150 µm
            # (Varex 2923), and a detector with the same frame size but a different
            # pixel would get a silent Lsd error. (The `100x100` in some 20-ID file
            # names is the beam size, not the pixel: those VarexD frames are 150 µm.)
            _dk, _dpre = _resolve_detector_preset(detector)
            if not isinstance(_dpre, dict):
                _dpre = {}               # ditto: a miss yields the known-key list
            _tmpl_px = _read_param_value(Path(_tmpl), "px")
            if px_um and float(px_um) > 0:
                _px_use, _px_src = float(px_um), "px_um argument"
            elif _tmpl_px:
                _px_use, _px_src = 0.0, f"template ({_tmpl_px} µm) — left to the runner"
            elif _dpre and _dpre.get("px_um"):
                _px_use, _px_src = float(_dpre["px_um"]), f"detector preset {_dk!r}"
            else:
                # Last resort. Dimensions alone do NOT determine pixel size, so say
                # which presets share these dimensions rather than presenting a guess
                # as a fact.
                _same = [k for k, v in _load_detector_presets().items()
                         if (v.get("NrPixelsY"), v.get("NrPixelsZ")) == (_ny2, _nz2)]
                _px_use = float(_px2)
                _px_src = ("image-shape heuristic (VERIFY THIS — dimensions do not "
                           "determine pixel size"
                           + (f"; {_ny2}x{_nz2} also matches {_same}" if _same else "")
                           + "; pass px_um= or a template with `px`)")

            _cmd_v2 = [_eng["interpreter"], str(CALIBRATE_RUNNER_SCRIPT),
                       "--image", str(image_path),
                       "--template", _tmpl,
                       "--output-dir", str(_v2_out),
                       "--calibrant", _calib_v2,
                       "--wavelength", f"{float(_resolved_wl):.8f}",
                       "--strain-gate-ue", str(float(strain_gate_ue)),
                       "--device", _exec_plan.child_device,
                       "--pipeline", calibration_pipeline,
                       "--skip-frame", str(skip_frame),
                       "--frame-count", str(frame_count),
                       "--frame-reduce", frame_reduce]
            if _px_use > 0:
                _cmd_v2 += ["--px-um", f"{_px_use:.4f}"]

            # The recorded sample-to-detector distance. make_seed infers Lsd from
            # ring radii with no distance hint, so an aliasing pattern seeds a false
            # basin -- 20-ID measured a 900 mm setup seeding 595 mm. Passing the
            # known distance is hard rule 9's lever, and it is the difference
            # between that and 894 mm on the same frame.
            _exp_lsd = (float(lsd_guess) if lsd_guess and _lsd_given
                        else (float(lsd_from_filename) if lsd_match else 0.0))
            if _exp_lsd > 0:
                _cmd_v2 += ["--expected-lsd-um", f"{_exp_lsd:.1f}"]
            if lsd_tol_um and float(lsd_tol_um) > 0:
                _cmd_v2 += ["--lsd-tol-um", f"{float(lsd_tol_um):.1f}"]
            if trust_seed_lsd:
                _cmd_v2 += ["--trust-seed-lsd"]
            if refine_distortion and str(refine_distortion).strip().lower() != "full":
                _cmd_v2 += ["--refine-distortion", str(refine_distortion).strip()]
            if tol_tilts_deg and float(tol_tilts_deg) > 0:
                _cmd_v2 += ["--tol-tilts-deg", f"{float(tol_tilts_deg):.4f}"]
            if _tr:
                _cmd_v2 += ["--im-trans", str(_tr)]
            if _dark_abs:
                _cmd_v2 += ["--dark", _dark_abs]
            elif _dark_loc:
                _cmd_v2 += ["--dark-loc", _dark_loc]
            # The beam centre of an earlier calibration of this setup (bc_*_guess,
            # or seed_from_params). MIDAS BC order is (Y, Z) = (bc_y_guess, bc_x_guess).
            if bc_x_guess and bc_y_guess:
                _cmd_v2 += ["--bc-guess", f"{float(bc_y_guess):.4f}", f"{float(bc_x_guess):.4f}"]
            if data_loc:
                _cmd_v2 += ["--data-loc", data_loc]
            if ignore_calibration_gate:
                _cmd_v2 += ["--ignore-gate"]
            # Tiled detectors: the layout comes from the sourced registry, which is
            # the only place a concrete panel geometry exists (Pilatus 2M today).
            if _dpre and isinstance(_dpre, dict) and _dpre.get("module_gaps"):
                _mg = _dpre["module_gaps"]
                _cmd_v2 += ["--panel-ny", str(_mg["NPanelsY"]),
                            "--panel-nz", str(_mg["NPanelsZ"]),
                            "--panel-sy", str(_mg["PanelSizeY"]),
                            "--panel-sz", str(_mg["PanelSizeZ"]),
                            "--panel-gaps-y", " ".join(map(str, _mg["PanelGapsY"])),
                            "--panel-gaps-z", " ".join(map(str, _mg["PanelGapsZ"]))]

            print(f"[engine] canonical v2 ({_eng['v2_version']}) via "
                  f"{_eng['interpreter']}: calibrant={_calib_v2} wl={_resolved_wl:.6f} "
                  f"px<-{_px_src} imtrans={_tr or 'none'}({_tr_src}) "
                  f"expected_lsd={(_exp_lsd/1000 if _exp_lsd else 0):.1f}mm out={_v2_out}",
                  file=sys.stderr)

            # Clean env: the pip torch stack breaks under the C++ DYLD/LD injection
            # get_midas_env() applies (h5py/libhdf5 symbol mismatch).
            _pv2 = None
            try:
                _pv2 = await _run_planned_subprocess(_exec_plan,
                    _cmd_v2, capture_output=True, text=True,
                    timeout=int(os.environ.get("APEXA_CALIB_TIMEOUT", "7200")),
                    env=_worker_env)
            except subprocess.TimeoutExpired:
                _out_t = {"tool": "midas_auto_calibrate", "status": "timeout",
                          "engine": f"canonical-v2:{_eng['v2_version']}",
                          "error": "the canonical v2 calibration timed out",
                          "image_file": str(image_path), "output_dir": str(_v2_out),
                          "nothing_was_run": False}
                _out_t["outcome_manifest"] = _write_calibration_outcome(_v2_out, _out_t)
                return format_result(_out_t)

            # Keep the solver's own trace -- every capture iteration, each tilt-box
            # re-centring and why capture stopped. It used to be dropped (only a
            # 12-line tail survived, and only on error), so "why did this scan rail
            # at exactly 3.000 while its neighbour at 4.5 converged?" could not be
            # answered from the run that produced it.
            _solver_log = None
            if _pv2 is not None and (_pv2.stderr or "").strip():
                try:
                    _solver_log = _v2_out / "calibrate_runner.log"
                    _solver_log.write_text(_pv2.stderr)
                except Exception:
                    _solver_log = None
            _payload = None
            if _pv2 is not None and (_pv2.stdout or "").strip():
                try:
                    _payload = json.loads(_pv2.stdout)
                except Exception:
                    _payload = None
            if isinstance(_payload, dict):
                if _solver_log is not None:
                    _payload["solver_log"] = str(_solver_log)
                if _seed_tilt_note:
                    _payload.setdefault("notes", []).append(_seed_tilt_note)
                    _payload["seed_tilts_applied"] = False
            if _payload is None:
                _tail = "\n".join((_pv2.stderr or "").strip().splitlines()[-12:]) \
                    if _pv2 is not None else ""
                _out_e = {
                    "tool": "midas_auto_calibrate", "status": "error",
                    "engine": f"canonical-v2:{_eng['v2_version']}",
                    "error": "the canonical v2 runner produced no JSON payload",
                    "returncode": (_pv2.returncode if _pv2 is not None else None),
                    "stderr": _tail, "image_file": str(image_path),
                    "output_dir": str(_v2_out), "nothing_was_run": False,
                }
                _out_e["outcome_manifest"] = _write_calibration_outcome(_v2_out, _out_e)
                return format_result(_out_e)

            # Merge the refined geometry onto the full template and write it under
            # the name every downstream consumer already globs. Without this the
            # calibration is a dead end: integration auto-discovers
            # refined_MIDAS_params*.txt and errors when it is absent.
            _merged_path, _merge_notes = (None, [])
            _pt = _payload.get("paramstest_file")
            if _pt and Path(_pt).exists():
                _merged_path, _merge_notes = _merge_refined_params(
                    _tmpl, _pt, _v2_out / "refined_MIDAS_params_v2.txt",
                    im_trans=_payload.get("im_trans_applied"))

            _geo = {}
            try:
                from apexa_lib import read_params as _rp
                if _merged_path:
                    _g = _rp(_merged_path)
                    _geo = {"lsd": _g.get("lsd_um"), "bc_y": _g.get("bc_y"),
                            "bc_x": _g.get("bc_x"), "tx": _g.get("tx"),
                            "ty": _g.get("ty"), "tz": _g.get("tz"),
                            "wavelength": _g.get("Wavelength"), "px": _g.get("px")}
            except Exception:
                pass

            _gate = _payload.get("gate") or {}
            _seed = _payload.get("seed") or {}
            _fresh = bool(_merged_path
                          and Path(_merged_path).stat().st_mtime >= _run_started - 1)

            _out = {
                "tool": "midas_auto_calibrate",
                "status": _payload.get("status", "error"),
                "engine": _payload.get("engine",
                                       f"canonical-v2:{_eng['v2_version']}"),
                "engine_reason": _eng["reason"],
                "recipe": _payload.get("recipe"),
                **_calibration_phase_metadata(_payload, _calib_v2),
                "image_file": str(image_path),
                "dark_file": _dark_abs or None,
                "input_parameters_file": _tmpl,
                # v1 key names on purpose: apexa_ffhedm_graph, the web server, the
                # benchmark and midas_integrate_2d_to_1d all key on these.
                "calibrated_parameters_file": _merged_path,
                "refined_param_file": _merged_path,
                "calibrated_parameters": _geo,
                "convergence_metrics": {
                    "final_mean_strain": _gate.get("stage4_strain_uE_test"),
                    "strain_uE_test": _gate.get("stage4_strain_uE_test"),
                    "strain_uE_full": _gate.get("stage4_strain_uE_full"),
                    "held_out_vs_full_gap_uE": _gate.get("held_out_vs_full_gap_uE"),
                    "gate_threshold_uE": _gate.get("threshold_uE"),
                    "gate_passed": _gate.get("passed"),
                    "seed_method": _seed.get("method"),
                    "seed_threshold_rung": _seed.get("threshold_rung"),
                    "converged": bool(_gate.get("passed")),
                },
                "paramstest_file": _pt,
                "panelshifts_file": _payload.get("panelshifts_file"),
                "im_trans_applied": _payload.get("im_trans_applied"),
                "im_trans_source": _tr_src,
                "px_um_source": _px_src,
                "wavelength_source": _wl_source,
                "energy_edge_check": _edge_warn,
                "scope_gate": _payload.get("scope_gate"),
                "frame_selection": _payload.get("frame_selection"),
                "phase_provenance": _payload.get("phase_provenance"),
                "scientific_status": _payload.get("scientific_status"),
                "solver_result": _payload.get("solver_result"),
                "solver_log": _payload.get("solver_log"),
                "candidate_geometry": _payload.get("candidate_geometry"),
                "mask_file": _payload.get("mask_file"),
                "mask_coordinates": _payload.get("mask_coordinates"),
                "seed": _seed,
                "lsd": _payload.get("lsd"),
                "at_bounds": _payload.get("at_bounds"),
                "refine_distortion": _payload.get("refine_distortion"),
                "distortion_verification": _payload.get("distortion_verification"),
                "constraint_execution": _payload.get("constraint_execution"),
                "tol_tilts_deg": _payload.get("tol_tilts_deg"),
                "gate": _gate,
                "capabilities": _payload.get("capabilities"),
                "output_dir": str(_v2_out),
                "notes": list(_payload.get("notes", [])) + _merge_notes,
                "handbook_rules": _calibration_handbook_rules(
                    _payload.get("handbook_rule_refs") or []),
            }
            for _k in ("error", "fix", "next_step", "nothing_was_run", "missing_dependencies"):
                if _k in _payload:
                    _out[_k] = _payload[_k]

            # Honest status: returncode 0 and a file on disk are not the same as a
            # file THIS run wrote. Without the freshness check a stale
            # refined_MIDAS_params*.txt is reported as the current result.
            if _out["status"] == "success" and not _fresh:
                _out["status"] = "warning"
                _out["scientific_status"] = "provisional"
                _out["run_note"] = (
                    "the run reported success but no freshly-written parameter file "
                    "was found — do not cite these numbers as this run's result")
            if _out["status"] == "success":
                _out["message"] = (
                    f"Canonical v2 calibration complete (fitted phase {_out['calibrant']}; "
                    f"seed pattern {_out['seed_calibrant']}, "
                    f"{_eng['v2_version']}). Held-out strain "
                    f"{_gate.get('stage4_strain_uE_test')} µε "
                    f"(gate {_gate.get('threshold_uE')} µε). "
                    f"Refined parameters: {_merged_path}")
                if calibration_pipeline == 'tilted':
                    _out['message'] = (f"MIDAS tilted calibration: {_gate.get('verdict')}; "
                                       f"ring residual median {_gate.get('median_px')} px. "
                                       f"Refined parameters: {_merged_path}")
            if _fresh:
                import hashlib as _hashlib
                _out['artifact_path'] = _merged_path
                _out['artifact_sha256'] = _hashlib.sha256(Path(_merged_path).read_bytes()).hexdigest()
            _out["outcome_manifest"] = _write_calibration_outcome(_v2_out, _out)
            return format_result(_out)

        # Build command with all parameters according to MIDAS manual
        # Use MIDAS Python (conda midas_env) instead of current Python (UV)
        if not autocal_script.exists():
            _utils = MIDAS_ROOT / "utils"
            _alts = [str(_utils / n) for n in
                     ("AutoCalibrateZarr.py", "deprecated_AutoCalibrate.py",
                      "AutoCalibrate.py") if (_utils / n).exists()]
            return format_result({
                "tool": "midas_auto_calibrate", "status": "error",
                "error": (f"the legacy engine needs AutoCalibrateZarr.py, which is not "
                          f"at {autocal_script}. MIDAS_ROOT={MIDAS_ROOT}, "
                          f"utils/ exists={_utils.exists()}."),
                "alternatives_found": _alts,
                "nothing_was_run": True,
                "fix": ("The legacy engine is the only one that needs a MIDAS repo "
                        "clone. Prefer the canonical engine, which does not: set "
                        "APEXA_MIDAS_BIN to the pip midas-suite environment's bin/ "
                        "and use calibration_engine=\"auto\" (or \"v2\"). To keep "
                        "using the legacy path, set MIDAS_PATH to a MIDAS checkout."),
            })
        # Only legacy drivers need a simplified numeric filename. Canonical v2
        # reads the original path. A shared CeO2_000001.tif alias in the input
        # directory was unsafe when two calibrations ran concurrently.
        if suffix in (".tif", ".tiff"):
            import hashlib
            prefix_match = re.match(r"^([A-Za-z]+[0-9]*)", image_path.stem)
            prefix = prefix_match.group(1) if prefix_match else "calib"
            token = int(hashlib.sha256(str(image_path.resolve()).encode()).hexdigest()[:12], 16)
            alias_dir = Path(output_dir).expanduser().absolute() if output_dir else image_path.parent
            alias_dir.mkdir(parents=True, exist_ok=True)
            alias = alias_dir / f"{prefix}_{token:015d}{suffix}"
            if alias.is_symlink():
                if alias.resolve() != image_path.resolve():
                    return format_result({"tool": "midas_auto_calibrate", "status": "error",
                                          "nothing_was_run": True, "error": "calibration alias points at another input"})
            elif alias.exists():
                return format_result({"tool": "midas_auto_calibrate", "status": "error",
                                      "nothing_was_run": True, "error": "calibration alias would overwrite a real file"})
            else:
                alias.symlink_to(image_path.resolve())
            image_path = alias

        midas_python = await asyncio.to_thread(find_midas_python)
        cmd = [
            midas_python,
            str(autocal_script),
            "-dataFN", str(image_path),
        ]
        if param_path:
            cmd.extend(["-paramFN", str(param_path)])

        # Inject the resolved wavelength when no param file carries one.
        if _resolved_wl and not param_path:
            cmd.extend(["--wavelength", f"{_resolved_wl:.6f}"])

        # Pass Lsd from original filename if no user-provided guess
        if lsd_match and lsd_guess >= 1000000 and not param_path:
            cmd.extend(["-LsdGuess", str(lsd_from_filename)])

        cmd.extend([
            "-ConvertFile", str(convert_file),
            "--n-iterations", str(n_iterations),
            "--tol-shifts", str(tol_shifts),
            "--tol-rotation", str(tol_rotation),
            "-MultFactor", str(mult_factor),
            "-FirstRingNr", str(first_ring_nr),
            "-EtaBinSize", str(eta_bin_size),
            "-MakePlots", str(make_plots)
        ])

        # Add optional parameters
        if dark_file:
            dark_path = Path(dark_file).expanduser().absolute()
            if dark_path.exists():
                cmd.extend(["-darkFN", str(dark_path)])
                # AutoCalibrateZarr reads a SEPARATE dark .h5 at `dark_loc or
                # 'exchange/dark'` with NO existence guard
                # (read_image_for_estimation line 768) → a hard KeyError crash
                # when the dark file stores its frames elsewhere. GE5 darks keep
                # the real dark at exchange/data and have no exchange/dark, and
                # exchange/data_dark is an all-zero placeholder — so the default
                # both crashes AND (if it existed) would subtract nothing. Probe
                # the dark file for the dataset that actually holds nonzero counts
                # and pass it as -darkLoc so the read targets real dark data.
                if dark_path.suffix.lower() in (".h5", ".hdf5", ".hdf", ".nxs"):
                    _dkloc, _dkmean = await asyncio.to_thread(
                        _probe_dark_dataset, dark_path, data_location=(data_loc or None))
                    if _dkmean is not None:   # a real, readable dataset was found
                        _dkloc = _dkloc.lstrip("/")
                        cmd.extend(["-darkLoc", _dkloc])
                        print(f"✓ Dark dataset resolved in dark file: {_dkloc} "
                              f"(mean {_dkmean:.0f})", file=sys.stderr)
                        if _dkmean == 0.0:
                            print("  ⚠ chosen dark dataset reads all-zero — dark "
                                  "subtraction will be a no-op and rings may be "
                                  "too weak to fit. Verify the dark file.",
                                  file=sys.stderr)
                    else:
                        print("  ⚠ could not read any dark dataset from the dark "
                              "file; leaving -darkLoc unset (AutoCalibrateZarr "
                              "defaults to exchange/dark).", file=sys.stderr)

        if lsd_guess < 1000000:  # User provided a real guess (not the auto sentinel)
            # Unit guard: Lsd is µm here, but callers routinely pass mm (e.g. 895
            # meaning 895 mm). A value < 10000 is physically impossible as µm for a
            # real detector (<10 mm) → it's mm; convert. This prevented a real
            # failure: '-LsdGuess 895' (0.9 mm) collapsed a seeded att5 retry.
            lsd_um = lsd_guess * 1000.0 if 0 < lsd_guess < 10000 else lsd_guess
            if 0 < lsd_guess < 10000:
                print(f"  ⚠ LsdGuess {lsd_guess} looks like mm — interpreting as "
                      f"{int(lsd_um)} µm", file=sys.stderr)
            cmd.extend(["-LsdGuess", str(int(lsd_um))])

        # Beam-center seed: MIDAS -BCGuess needs BOTH coordinates (order Y X). A
        # partial seed (one coord 0) puts the beam centre at the detector edge and
        # sends the fit into a false minimum — refuse it rather than pass a bad 0.
        if bc_x_guess != 0.0 and bc_y_guess != 0.0:
            cmd.extend(["-BCGuess", str(bc_y_guess), str(bc_x_guess)])
        elif bc_x_guess != 0.0 or bc_y_guess != 0.0:
            print("  ⚠ partial beam-center seed ignored — provide BOTH bc_y_guess "
                  "and bc_x_guess (or neither); MIDAS -BCGuess needs both.",
                  file=sys.stderr)

        if threshold > 0:  # Manual threshold specified
            cmd.extend(["-Threshold", str(threshold)])

        if save_plots_hdf:  # Save diagnostic HDF5
            hdf_path = Path(save_plots_hdf).expanduser().absolute()
            cmd.extend(["-SavePlotsHDF", str(hdf_path)])

        if data_loc:  # Non-standard HDF5 dataset location
            cmd.extend(["-dataLoc", data_loc])

        # Image transformation: explicit user_arg → params file → sibling params → 0+warn
        # (per MIDAS manuals/README.md, ImTransOpt is detector-mount specific — no extension rule)
        resolved_transform, transform_source = _resolve_image_transform(
            image_path, image_transform, param_path
        )
        if resolved_transform:
            transforms = resolved_transform.strip().split()
            if transforms:
                cmd.extend(["-ImTransOpt"] + transforms)

        # Add beamline-standard bad pixel and gap intensity markers
        cmd.extend(["-BadPxIntensity", "-2"])
        cmd.extend(["-GapIntensity", "-1"])

        # ── Output directory handling ─────────────────────────────────────────
        # AutoCalibrateZarr.py writes all outputs (refined_MIDAS_params*.txt,
        # autocal.log, calibrant_screen_out.csv) into the working directory
        # (cwd). When output_dir is specified we:
        #   1. Create the directory.
        #   2. Symlink the image (and param/dark files if present) into it so
        #      MIDAS can find them via relative paths.
        #   3. Set cwd = output_dir so all outputs land there.
        # This lets the caller batch-calibrate multiple files, one per subdir,
        # without results clobbering each other.
        work_dir = image_path.parent   # default: same dir as image

        if output_dir:
            out_path = Path(output_dir).expanduser().absolute()
            out_path.mkdir(parents=True, exist_ok=True)
            print(f"✓ Output directory: {out_path}", file=sys.stderr)

            # Symlink image into output dir so MIDAS can read it from cwd.
            img_link = out_path / image_path.name
            if not img_link.exists() and not img_link.is_symlink():
                img_link.symlink_to(image_path.resolve())
                print(f"  ↳ symlink: {image_path.name} → {image_path.resolve()}", file=sys.stderr)

            # Update the image path the command receives so MIDAS uses the link
            cmd_image_path = img_link
            # Replace the -dataFN argument already appended above
            datafn_idx = cmd.index("-dataFN")
            cmd[datafn_idx + 1] = str(cmd_image_path)

            # Symlink param file if present
            if param_path and param_path.exists():
                p_link = out_path / param_path.name
                if not p_link.exists() and not p_link.is_symlink():
                    p_link.symlink_to(param_path.resolve())

            # Symlink dark file if present
            if dark_file:
                dark_path_sym = Path(dark_file).expanduser().absolute()
                if dark_path_sym.exists():
                    d_link = out_path / dark_path_sym.name
                    if not d_link.exists() and not d_link.is_symlink():
                        d_link.symlink_to(dark_path_sym.resolve())

            work_dir = out_path

        # ── Engine selection: pip midas-autocalibrate (DEFAULT) → legacy C++ ──
        # "Force pip everywhere": prefer the versioned pip console script over the
        # hand-built C++ AutoCalibrateZarr.py (which drifts out of date). The pip
        # CLI needs a CalibrationParams .txt, which we synthesize from the
        # detected calibrant/wavelength/geometry when no param file was supplied.
        # Falls back to legacy ONLY when the console script is absent or its
        # setup/run fails — so this never breaks worse than the C++ path.
        # Set APEXA_FORCE_LEGACY_MIDAS=1 to pin the C++ engine.
        _force_legacy = os.environ.get("APEXA_FORCE_LEGACY_MIDAS") == "1"
        # The pip console midas-autocalibrate (v1) cannot load HDF5 frames — it
        # passes the path through as a STRING, so its dark subtraction crashes
        # ("ufunc 'subtract' did not contain a loop ... dtype('<U20')"). Only the
        # legacy AutoCalibrateZarr path converts HDF5 (-ConvertFile 1). So for
        # .h5/.hdf5 images skip pip-console v1 and use legacy directly. (v2 above
        # DOES read HDF5 via h5py and is tried first, so it remains the default.)
        _img_is_hdf5 = image_path.suffix.lower() in (".h5", ".hdf5", ".hdf", ".nxs")
        if _img_is_hdf5 and not _force_legacy:
            print("[engine] image is HDF5 — pip-console v1 cannot convert it; "
                  "using legacy AutoCalibrateZarr (-ConvertFile 1).", file=sys.stderr)
        _ac_kind, _ac_cli = (None, None) if (_force_legacy or _img_is_hdf5) else \
            _resolve_midas_cli("midas-autocalibrate")

        # Preflight the legacy C++ engine BEFORE dispatching to it. AutoCalibrateZarr
        # is a Python driver that shells out to compiled binaries, so it can be
        # present and importable while the binaries it needs are not built — the
        # failure then surfaces deep in its own traceback as
        # "FileNotFoundError: .../FF_HEDM/bin/GetHKLList", once per frame. On a
        # 42-frame series that is 42 identical, guaranteed failures.
        #
        # The pip midas-suite env ships no compiled binaries at all (it is pure
        # Python; `midas-hkls` is the console replacement for GetHKLList), so on a
        # pip-only host this branch can never succeed. Refuse it with an actionable
        # message instead of letting each frame rediscover the same missing file.
        _v2_available = _resolve_midas_cli("midas-calibrate-v2")[1] is not None
        if _ac_cli is None and _v2_available:
            _gethkl = Path(MIDAS_ROOT) / "FF_HEDM" / "bin" / "GetHKLList"
            if not _gethkl.exists():
                return format_result({
                    "tool": "midas_auto_calibrate",
                    "status": "error",
                    "error": "legacy C++ calibration engine unavailable",
                    "detail": (
                        f"This image ({image_path.suffix}) routes to the deprecated "
                        f"AutoCalibrateZarr engine, which needs the compiled binary "
                        f"{_gethkl} — not present. The maintained pip midas-suite env "
                        f"ships no compiled binaries by design."),
                    "fix": ("Re-run with calibration_engine=\"v2\" (midas-calibrate-v2 "
                            "reads HDF5 directly via h5py and is a pip console script). "
                            "If you must use the C++ engine, point MIDAS_PATH at a built "
                            "MIDAS checkout and set APEXA_FORCE_LEGACY_MIDAS=1."),
                    "nothing_was_run": True,
                    "image": str(image_path),
                })
        result = None
        engine_used = None

        if _ac_cli:
            try:
                _pip_params = param_path
                if _pip_params is None:
                    _calib = _detect_calibrant_from_name(original_stem)
                    _ny, _nz, _px = _detector_shape_and_px(image_path)
                    _bcy = bc_y_guess or (_nz / 2.0)
                    _bcx = bc_x_guess or (_ny / 2.0)
                    # same mm→µm unit guard as the subprocess path
                    if 0 < lsd_guess < 10000:
                        _lsd_um = int(lsd_guess * 1000)
                    elif lsd_guess < 1_000_000:
                        _lsd_um = int(lsd_guess)
                    else:
                        _lsd_um = (lsd_from_filename if lsd_match else 1_000_000)
                    _pip_params = work_dir / f"{image_path.stem}_autogen_calib_params.txt"
                    _ok, _err = _synthesize_calibration_params(
                        _pip_params, calibrant=_calib, wavelength=_resolved_wl,
                        px_um=_px, ny=_ny, nz=_nz, lsd_um=_lsd_um,
                        bc_y=_bcy, bc_x=_bcx, eta_bin=eta_bin_size,
                        n_iter=n_iterations, mult=mult_factor)
                    if not _ok:
                        raise RuntimeError(_err)
                    print(f"✓ Synthesized CalibrationParams for pip CLI: {_pip_params}"
                          f" (calibrant={_calib}, λ={_resolved_wl})", file=sys.stderr)
                _out_params = work_dir / "refined_MIDAS_params.txt"
                _pip_cmd = [_ac_cli, str(_pip_params), "--image", str(image_path),
                            "--n-iters", str(n_iterations),
                            "--output", str(_out_params)]
                if dark_file and Path(dark_file).expanduser().exists():
                    _pip_cmd.extend(["--dark", str(Path(dark_file).expanduser().absolute())])
                print("="*70, file=sys.stderr)
                print("🔧 MIDAS CALIBRATION (pip midas-autocalibrate):", file=sys.stderr)
                print(f"   Working directory: {work_dir}", file=sys.stderr)
                print(f"   {' '.join(str(x) for x in _pip_cmd)}", file=sys.stderr)
                print("="*70, file=sys.stderr)
                # PyTorch calibration on CPU is slow — generous timeout (user
                # accepted the CPU cost when choosing force-pip).
                result = await _run_planned_subprocess(_exec_plan, _pip_cmd, cwd=str(work_dir),
                                        capture_output=True, text=True,
                                        timeout=3600, env=_AC.worker_env(_exec_plan, base=get_midas_env()))
                if result.returncode == 0:
                    engine_used = "pip-console:midas-autocalibrate"
                else:
                    print(f"[engine] midas-autocalibrate exit {result.returncode}; "
                          "falling back to legacy AutoCalibrateZarr.py", file=sys.stderr)
                    for line in (result.stderr or "").strip().splitlines()[-12:]:
                        print(f"  {line}", file=sys.stderr)
                    result = None
            except subprocess.TimeoutExpired:
                return format_result({"tool": "midas_auto_calibrate", "status": "timeout",
                                      "error": "pip calibration worker timed out and was stopped",
                                      "nothing_was_run": False})
            except ResourceUnavailable:
                raise
            except Exception as e:
                print(f"[engine] pip console path error: {type(e).__name__}: {e};"
                      " falling back to legacy", file=sys.stderr)
                result = None

        if result is None:
            # ── Legacy C++ AutoCalibrateZarr.py (fallback) ────────────────────
            cmd_str = " ".join(str(x) for x in cmd)
            print("="*70, file=sys.stderr)
            print("🔧 MIDAS AUTO-CALIBRATION COMMAND (legacy AutoCalibrateZarr.py):", file=sys.stderr)
            print(f"   Working directory: {work_dir}", file=sys.stderr)
            print(f"   Python: {cmd[0]}", file=sys.stderr)
            print(f"   Script: {cmd[1]}", file=sys.stderr)
            print(f"   Parameters:", file=sys.stderr)
            for i in range(2, len(cmd), 2):
                if i+1 < len(cmd) and cmd[i].startswith("-"):
                    print(f"      {cmd[i]} {cmd[i+1]}", file=sys.stderr)
            print("="*70, file=sys.stderr)
            result = await _run_planned_subprocess(_exec_plan,
                cmd,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                # 30 min: AutoCalibrateZarr converts the HDF5 (-ConvertFile 1)
                # AND runs N iterations — a 348 MB Varex frame at 40 iters on a
                # CPU beamline routinely exceeds 10 min. The old 600 s ceiling is
                # exactly why the deployed run "produced no outputs": it timed out.
                timeout=int(os.environ.get("APEXA_CALIB_TIMEOUT", "1800")),
                env=_AC.worker_env(_exec_plan, base=get_midas_env())
            )
            engine_used = "legacy-cpp:AutoCalibrateZarr.py"
            _warn_deprecated_cpp("calibration: AutoCalibrateZarr.py")

        print(f"[engine] calibration engine: {engine_used}", file=sys.stderr)

        if result.returncode != 0:
            error_msg = f"Calibration failed with exit code {result.returncode}"

            # Print raw stderr to terminal so operator can see the real error
            print(f"❌ Calibration failed (exit code {result.returncode})", file=sys.stderr)
            if result.stderr:
                print("--- stderr (last 20 lines) ---", file=sys.stderr)
                for line in result.stderr.strip().splitlines()[-20:]:
                    print(f"  {line}", file=sys.stderr)
            if result.stdout:
                print("--- stdout (last 5 lines) ---", file=sys.stderr)
                for line in result.stdout.strip().splitlines()[-5:]:
                    print(f"  {line}", file=sys.stderr)

            _err_out = {
                "tool": "midas_auto_calibrate",
                "status": "error",
                "engine": engine_used,
                "image_file": str(image_path),
                "output_dir": str(work_dir),
                "error": error_msg,
                "stderr": (result.stderr or "")[-2000:],
                "stdout": (result.stdout or "")[-1000:],
            }
            _err_out["outcome_manifest"] = _write_calibration_outcome(work_dir, _err_out)
            return format_result(_err_out)

        # v10 names the output refined_MIDAS_params_<material>.txt (e.g. _CeO2.txt)
        # so glob for any matching file rather than hardcoding the name.
        # Search in work_dir (= output_dir if specified, else image_path.parent).
        output = result.stdout
        candidates = sorted(work_dir.glob("refined_MIDAS_params*.txt"),
                            key=lambda p: p.stat().st_mtime, reverse=True)
        refined_params_file = candidates[0] if candidates else work_dir / "refined_MIDAS_params.txt"

        # AutoCalibrateZarr.py writes "Dark " (key with no value) when no dark file
        # is provided. ffGenerateZipRefactor.py crashes on empty-value lines.
        # Strip them from the output file so integration doesn't fail.
        if refined_params_file.exists():
            lines = refined_params_file.read_text().splitlines()
            cleaned = [ln for ln in lines if len(ln.split()) >= 2 or not ln.split()]
            if len(cleaned) != len(lines):
                refined_params_file.write_text("\n".join(cleaned) + "\n")
                removed = [ln for ln in lines if ln not in cleaned]
                print(f"  Cleaned {len(removed)} empty-value line(s) from params: {removed}", file=sys.stderr)

        calibrated_params = {
            "bc_x": None,
            "bc_y": None,
            "lsd": None,
            "tx": None,
            "ty": None,
            "tz": None,
            "p0": None,
            "p1": None,
            "p2": None,
            "p3": None,
            "wavelength": None,
            "px": None
        }

        if refined_params_file.exists():
            # Parse the refined parameters file
            with open(refined_params_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue

                    parts = line.split()
                    if len(parts) < 2:
                        continue

                    key = parts[0]
                    if key == 'BC':
                        # BC format: "BC y x" (MIDAS uses Y X order)
                        if len(parts) >= 3:
                            calibrated_params['bc_y'] = float(parts[1])
                            calibrated_params['bc_x'] = float(parts[2])
                    elif key == 'Lsd':
                        calibrated_params['lsd'] = float(parts[1])
                    elif key == 'tx':
                        calibrated_params['tx'] = float(parts[1])
                    elif key == 'ty':
                        calibrated_params['ty'] = float(parts[1])
                    elif key == 'tz':
                        calibrated_params['tz'] = float(parts[1])
                    elif key == 'p0':
                        calibrated_params['p0'] = float(parts[1])
                    elif key == 'p1':
                        calibrated_params['p1'] = float(parts[1])
                    elif key == 'p2':
                        calibrated_params['p2'] = float(parts[1])
                    elif key == 'p3':
                        calibrated_params['p3'] = float(parts[1])
                    elif key == 'Wavelength':
                        calibrated_params['wavelength'] = float(parts[1])
                    elif key == 'px':
                        calibrated_params['px'] = float(parts[1])

        # Parse convergence metrics from autocal.log
        # Outputs land in work_dir (the per-run output dir when output_dir was
        # given), NOT next to the original image. Prefer work_dir, fall back.
        autocal_log = (work_dir / "autocal.log") if (work_dir / "autocal.log").exists() \
                      else image_path.parent / "autocal.log"
        convergence_metrics = {
            "num_iterations": None,
            "final_mean_strain": None,
            "excluded_rings": [],
            "converged": False
        }

        if autocal_log.exists():
            with open(autocal_log, 'r') as f:
                log_content = f.read()

                # Count iterations
                iterations = log_content.count('INFO - Iteration')
                if iterations > 0:
                    convergence_metrics["num_iterations"] = iterations

                # Parse final mean strain from last INFO line
                info_lines = [l for l in log_content.split('\n') if 'INFO -' in l and 'Mean Strain' in l]
                if info_lines:
                    last_line = info_lines[-1]
                    try:
                        # Format: "INFO - Mean Strain: 0.000123"
                        strain_val = float(last_line.split('Mean Strain:')[-1].strip())
                        convergence_metrics["final_mean_strain"] = strain_val
                        convergence_metrics["converged"] = strain_val < 0.0001
                    except:
                        pass

                # Parse excluded rings
                excluded_lines = [l for l in log_content.split('\n') if 'Excluding ring' in l]
                for line in excluded_lines:
                    try:
                        ring_num = int(line.split('ring')[-1].strip().split()[0])
                        if ring_num not in convergence_metrics["excluded_rings"]:
                            convergence_metrics["excluded_rings"].append(ring_num)
                    except:
                        pass

        # Also check stdout for INFO messages (if autocal.log not found)
        if not autocal_log.exists():
            for line in output.split('\n'):
                if 'INFO -' in line and 'Mean Strain' in line:
                    try:
                        strain_val = float(line.split('Mean Strain')[-1].replace(':', '').strip())
                        convergence_metrics["final_mean_strain"] = strain_val
                        convergence_metrics["converged"] = strain_val < 0.0001
                    except:
                        pass

        # Look for generated zarr file (in work_dir first, then image dir)
        zarr_file = None
        for _zdir in (work_dir, image_path.parent):
            for f in _zdir.glob("*.zarr.zip"):
                if f.stat().st_mtime > (image_path.stat().st_mtime - 60):  # recent
                    zarr_file = str(f)
                    break
            if zarr_file:
                break

        # Build success message
        bc_x = calibrated_params.get('bc_x')
        bc_y = calibrated_params.get('bc_y')
        lsd_mm = calibrated_params.get('lsd')

        if lsd_mm is not None and lsd_mm > 1000:  # Convert from µm to mm
            lsd_mm = lsd_mm / 1000.0

        message = f"✓ Auto-calibration completed successfully!\n\n"
        message += f"Refined Parameters:\n"
        message += f"  Beam Center: BC_Y={bc_y:.2f}, BC_X={bc_x:.2f} pixels\n"
        message += f"  Distance (Lsd): {lsd_mm:.2f} mm\n"
        if calibrated_params.get('tx'):
            message += f"  Tilts: tx={calibrated_params['tx']:.6f}, ty={calibrated_params['ty']:.6f}, tz={calibrated_params['tz']:.6f} rad\n"

        message += f"\nConvergence:\n"
        if convergence_metrics["num_iterations"]:
            message += f"  Iterations: {convergence_metrics['num_iterations']}\n"
        if convergence_metrics["final_mean_strain"]:
            message += f"  Final Mean Strain: {convergence_metrics['final_mean_strain']:.6f}\n"
            message += f"  Status: {'CONVERGED ✓' if convergence_metrics['converged'] else 'HIGH STRAIN — consider increasing --n-iterations'}\n"
        if convergence_metrics["excluded_rings"]:
            message += f"  Excluded Rings: {', '.join(map(str, convergence_metrics['excluded_rings']))}\n"

        message += f"\nOutput Files:\n"
        message += f"  • {refined_params_file.name} - Use this for ff_MIDAS.py\n"
        if autocal_log.exists():
            message += f"  • autocal.log - Detailed iteration history\n"
        if save_plots_hdf:
            message += f"  • {Path(save_plots_hdf).name} - Diagnostic plots and arrays\n"

        _outcome = {
            "tool": "midas_auto_calibrate",
            "status": "success",
            "engine": engine_used,
            "calibrant": _detect_calibrant_from_name(original_stem),
            "image_file": str(image_path),
            "dark_file": str(dark_file) if dark_file else None,
            "input_parameters_file": str(param_path),
            "calibrated_parameters_file": str(refined_params_file) if refined_params_file.exists() else None,
            "calibrated_parameters": calibrated_params,
            "convergence_metrics": convergence_metrics,
            "zarr_file": zarr_file,
            "output_dir": str(work_dir),
            "message": message
        }
        # Architectural fix: drop a uniform per-run outcome manifest so a later
        # "what's the outcome?" is answered from this record (and benchmark runs
        # are comparable), instead of re-discovering scattered MIDAS artifacts.
        _outcome["outcome_manifest"] = _write_calibration_outcome(work_dir, _outcome)
        message += f"\n  • APEXA_calibration.json - machine-readable outcome record\n"
        _outcome["message"] = message
        return format_result(_outcome)

    except subprocess.TimeoutExpired:
        # Record the timeout as a real outcome so the agent reports it (and does
        # not silently "find nothing"). work_dir is set before any subprocess.
        _to = {
            "tool": "midas_auto_calibrate", "status": "timeout",
            "engine": locals().get("engine_used"),
            "image_file": str(image_path),
            "output_dir": str(locals().get("work_dir", image_path.parent)),
            "error": (f"Calibration timed out (limit "
                      f"{os.environ.get('APEXA_CALIB_TIMEOUT', '1800')}s). The CPU "
                      "PyTorch/AutoCalibrateZarr path is slow on large HDF5 frames. "
                      "Retry with fewer --n-iterations, set APEXA_CALIB_TIMEOUT "
                      "higher, or APEXA_FORCE_LEGACY_MIDAS=1 for the fast C++ path."),
        }
        _to["outcome_manifest"] = _write_calibration_outcome(
            locals().get("work_dir", image_path.parent), _to)
        return format_result(_to)
    except ResourceUnavailable as e:
        # A prior engine attempt may already have failed before a fallback loses
        # admission. Do not claim the entire invocation executed nothing.
        return format_result({"tool": "midas_auto_calibrate", "status": "resource_unavailable", "success": False,
                              "new_worker_was_started": False, "error": str(e)})
    except Exception as e:
        return format_result({
            "tool": "midas_auto_calibrate",
            "status": "error",
            "error": str(e)
        })

# =============================================================================
# BATCH INTEGRATION (MULTI-PANEL DETECTOR SUPPORT)
# =============================================================================

# ── Python-default batch integration helpers (operando: dark + xye/fxye) ─────
def _radius_px_to_two_theta_deg(r_px, lsd_um, px_um):
    """Convert detector radius (px) to 2θ (deg): 2θ = atan(R·px / Lsd)."""
    import math
    return [math.degrees(math.atan((r * px_um) / lsd_um)) for r in r_px]


def _write_xye(path, tth_deg, inten):
    """TOPAS .xye: 2θ(deg)  I  σ(=√max(I,0)), space-separated."""
    import math
    with open(path, "w") as f:
        for t, i in zip(tth_deg, inten):
            f.write(f"{t:.6f} {i:.6f} {math.sqrt(i) if i > 0 else 0.0:.6f}\n")


def _write_fxye(path, tth_deg, inten, title="APEXA integrated"):
    """GSAS/Jana .fxye: 2θ in centidegrees, I, σ(=√max(I,0)). Minimal header."""
    import math
    with open(path, "w") as f:
        f.write(f"{title}\n")
        for t, i in zip(tth_deg, inten):
            f.write(f"{t * 100.0:.2f} {i:.4f} {math.sqrt(i) if i > 0 else 0.0:.4f}\n")


def _read_profile_csv(csv_path):
    """Read a midas-integrate-v2 CSV (R_px, intensity) → (r_px[], inten[])."""
    r_px, inten = [], []
    with open(csv_path) as f:
        for line in f:
            line = line.strip()
            if not line or line[0] in "#Rr":      # skip blank/header
                continue
            parts = line.replace(",", " ").split()
            if len(parts) >= 2:
                try:
                    r_px.append(float(parts[0])); inten.append(float(parts[1]))
                except ValueError:
                    continue
    return r_px, inten


def _batch_integrate_v2_python(frames, params_file, dark_file, out_dir,
                               lsd_um, px_um, mode="subpixel", timeout=600):
    """Python-default operando batch: per frame run `midas-integrate-v2 --dark`
    (dark subtracted by the maintained CLI), then write per-frame .xye (TOPAS,
    2θ°) + .fxye (GSAS, centidegrees, σ=√I). Raises on any failure so the caller
    can fall back to the legacy C++ integrator. PyTorch — slow on CPU at scale.
    """
    import shutil as _sh
    cli = _sh.which("midas-integrate-v2", path=midas_search_path())
    if not cli:
        raise RuntimeError("midas-integrate-v2 not found (pip midas-suite)")
    out_dir = Path(out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    for frame in frames:
        stem = Path(frame).stem
        csv_out = out_dir / f"{stem}.profile.csv"
        cmd = [cli, str(params_file), "--image", str(frame),
               "--mode", mode, "--out", str(csv_out)]
        if dark_file:
            cmd += ["--dark", str(dark_file)]
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, env=get_midas_env())
        if p.returncode != 0 or not csv_out.exists():
            raise RuntimeError(f"midas-integrate-v2 failed on {stem}: "
                               f"{(p.stderr or '')[-300:]}")
        r_px, inten = _read_profile_csv(csv_out)
        tth = _radius_px_to_two_theta_deg(r_px, lsd_um, px_um)
        xye, fxye = out_dir / f"{stem}.xye", out_dir / f"{stem}.fxye"
        _write_xye(xye, tth, inten)
        _write_fxye(fxye, tth, inten, title=stem)
        outputs += [str(xye), str(fxye)]
    return outputs



async def _benchmark_calibration(files, plan, _AC, run_one, resolved_device: str) -> str:
    """Measure this host's calibration profile and persist it.

    Three measurements, each answering a question the planner would otherwise
    have to assume:

      * one frame on CPU          -> the serial baseline
      * the same frame on GPU     -> gpu_speedup, the gate that decides whether a
                                     GPU is used at all (copland measured 1.02x,
                                     i.e. no benefit, despite two idle A6000s)
      * a small concurrent sweep  -> that fan-out actually scales here

    Writes ``~/.apexa/task_profiles.json``. This opt-in mode performs real
    calibrations in isolated trial directories; it is not a dry run.
    """
    import time as _t
    from datetime import datetime, timezone
    img = files[0]
    out: dict = {"tool": "midas_calibrate_series", "mode": "benchmark",
                 "status": "success", "frame": img.name, "n_frames_available": len(files),
                 "resources": plan.resources}

    t0 = _t.monotonic()
    rec_cpu = await run_one(img, device_override="cpu", trial_id="benchmark_cpu")
    t_cpu = round(_t.monotonic() - t0, 1)
    out["cpu_s"] = t_cpu
    out["cpu_status"] = rec_cpu.get("status")
    if rec_cpu.get("status") not in ("success", "warning"):
        out["status"] = "error"
        out["error"] = ("the CPU baseline frame did not calibrate, so nothing can be "
                        "measured from it: " + str(rec_cpu.get("error"))[:200])
        return format_result(out)

    # GPU trial, only if the host has one at all.
    gpu_speedup = 1.0
    try:
        res = await asyncio.to_thread(_AC.inventory)
        if res.gpus:
            t0 = _t.monotonic()
            rec_gpu = await run_one(img, device_override=f"cuda:{res.gpus[0].index}",
                                    trial_id="benchmark_gpu")
            t_gpu = round(_t.monotonic() - t0, 1)
            out["gpu_s"] = t_gpu
            out["gpu_name"] = res.gpus[0].name
            if rec_gpu.get("status") in ("success", "warning") and t_gpu > 0:
                gpu_speedup = round(t_cpu / t_gpu, 2)
            else:
                out["gpu_note"] = "GPU trial did not produce a usable result: " + str(rec_gpu.get("error", ""))
        else:
            out["gpu_note"] = "no GPU on this host"
    except Exception as e:                                   # noqa: BLE001
        out["gpu_note"] = f"GPU trial skipped: {type(e).__name__}: {e}"
    out["gpu_speedup"] = gpu_speedup

    # Concurrency sweep: does fan-out actually scale on THIS host?
    k = min(4, len(files), plan.n_workers)
    if k > 1:
        sweep_plan = _AC.ExecutionPlan(n_workers=k,
                                       threads_per_worker=plan.threads_per_worker)
        t0 = _t.monotonic()
        async def sweep_one(frame):
            return await run_one(frame, device_override="cpu", trial_id="benchmark_sweep")
        b = await _AC.run_batch_async(files[:k], sweep_one, sweep_plan,
                                      label=lambda p: p.name, progress=False)
        t_k = round(_t.monotonic() - t0, 1)
        out["sweep_n"] = k
        out["sweep_s"] = t_k
        out["sweep_speedup"] = round(k * t_cpu / t_k, 1) if t_k > 0 else None
        out["sweep_ok"] = b.n_ok

    prof = _AC.profile_for("calibration")
    prof = _AC.replace(prof, gpu_speedup=gpu_speedup,
                       measured_on=(plan.host or "local"),
                       measured_at=datetime.now(timezone.utc).date().isoformat(),
                       note=(f"benchmark: cpu {t_cpu}s"
                             + (f", gpu {out.get('gpu_s')}s" if out.get("gpu_s") else "")
                             + (f", {out.get('sweep_n')}-way {out.get('sweep_speedup')}x"
                                if out.get("sweep_speedup") else "")))
    out["profile_saved"] = _AC.save_profile(prof)
    out["device_the_planner_will_now_use"] = _AC.plan(1, "calibration").device
    return format_result(out)


@mcp.tool()
async def midas_calibrate_series(
    images: str,
    output_root: str = "",
    template_param_file: str = "",
    dark_file: str = "",
    calibrant: str = "CeO2",
    energy_kev: float = 0.0,
    wavelength_angstrom: float = 0.0,
    px_um: float = 0.0,
    lsd_guess: float = 1000000.0,
    lsd_tol_um: float = 0.0,
    refine_distortion: str = "full",
    strain_gate_ue: float = 100.0,
    image_transform: str = "",
    data_loc: str = "",
    detector: str = "",
    seed_from_params: str = "",
    n_parallel: int = 0,
    device: str = "",
    host: str = "",
    benchmark: bool = False,
) -> str:
    """Calibrate MANY frames in ONE call, fanned out across the host's cores.

    Use this for a rotation series or any multi-frame calibrant sweep. Do NOT
    loop ``midas_auto_calibrate`` per file — the same rule that already applies
    to ``midas_integrate_series``. A 43-frame loop costs 43 agent iterations and
    ends in a forced finalize (the failure mode that produces fabricated file
    lists), and it runs serially: measured on copland, 43 frames took ~2.7 hours
    while 95 of 96 cores sat idle.

    Concurrency is decided by ``apexa_compute`` from what the host actually has
    free, not from a fixed number: one fit occupies ~1 effective core and ~7 GB,
    so many run at once. Measured fan-out on copland was 1/4/12 concurrent ->
    225/250/317 s, i.e. 8.5x at 12 workers, putting 43 frames at ~19 minutes.

    ``images`` is a glob (``/path/*_avg.vrx.h5``) or a directory. Each frame goes
    through the ordinary ``midas_auto_calibrate`` path, so every handbook lint,
    the detector scope gate, the strain acceptance gate, the output-freshness
    check and the per-run manifest all still apply, per frame.

    Args:
        images: glob or directory of calibrant frames, or several separated by
            spaces/commas when the frames sit in different folders, e.g.
            "/data/CeO2_a_*/*.h5 /data/CeO2_b_*/*.h5". Never symlink inputs.
        output_root: parent for per-frame output dirs (default: alongside each image).
        n_parallel: 0 = let the planner decide from free cores/RAM; >0 to force.
        device: "" / auto = measured gate (CPU unless a GPU is measurably
            faster); cpu | cuda | cuda:N to force.
        host: explicit execution host (otherwise inferred from data locality).
        benchmark: instead of calibrating the series, MEASURE this host — one
            frame on CPU, the same frame on GPU if one exists, then a small
            concurrent sweep — and save the result as the host's calibration
            profile. This is what keeps the planner honest when hardware or
            MIDAS versions change, and it is how the shipped numbers were
            obtained. Published capability flags have been wrong in both
            directions here before (Metis, Minerva), so capability is measured.
    """
    import glob as _glob
    _t_series = time.monotonic()
    try:
        import apexa_compute as _AC
    except Exception as _e:
        return format_result({"tool": "midas_calibrate_series", "status": "error",
                              "nothing_was_run": True,
                              "error": f"apexa_compute unavailable: {_e}"})

    # ---- discover frames -------------------------------------------------------
    pat = str(images).strip()
    if not pat:
        return format_result({"tool": "midas_calibrate_series", "status": "error",
                              "nothing_was_run": True, "error": "images is required"})
    files = _series_frames(pat)
    if not files:
        return format_result({"tool": "midas_calibrate_series", "status": "error",
                              "nothing_was_run": True,
                              "error": f"no calibrant frames matched {pat!r}"})

    if output_root and len({p.stem for p in files}) != len(files):
        return format_result({"tool": "midas_calibrate_series", "status": "error",
                              "nothing_was_run": True,
                              "error": "input filenames collide under output_root; select unique stems"})

    # ---- engine preflight: ASK ONCE, never grind --------------------------------
    # Without this the series fans out and every frame fails identically at engine
    # selection — 86 consecutive failures on 2026-10-19, all reading
    # "No module named 'skimage'  [APEXA_MIDAS_BIN is not set]". The information
    # needed to stop was available before the first frame, so the batch should ask
    # for it instead of proving it 86 times. Same rule as the locality guard below.
    _exe, _ver, _ok, _why = await asyncio.to_thread(_calibration_interpreter)
    if not _ok:
        _cands = _suggest_midas_bin()
        return format_result({
            "tool": "midas_calibrate_series",
            "status": "needs_input",
            "nothing_was_run": True,
            "n_frames": len(files),
            "question": (
                "Which MIDAS environment should run the canonical four-stage recipe? "
                "APEXA cannot reach one, so NOTHING was run — all "
                f"{len(files)} frames would have failed identically."),
            "why": _why,
            "fix": ("Set APEXA_MIDAS_BIN to a MIDAS pip environment's bin/ directory "
                    "in APEXA's .env (NOT a shell export — the MCP servers are spawned "
                    "by the client and do not inherit your shell), then restart APEXA."),
            "candidates": _cands,
            "suggested_env_line": (f"APEXA_MIDAS_BIN={_cands[0]}" if _cands else
                                   "APEXA_MIDAS_BIN=<path to a midas env's bin/>"),
            "note": ("The environment must provide BOTH midas_calibrate_v2 and "
                     "scikit-image — make_seed hard-requires skimage, and an env "
                     "missing it installs cleanly then dies mid-fit."),
        })

    # ---- locality: refuse ONCE, not once per frame ------------------------------
    # midas_auto_calibrate fails closed on remote data (its driver is
    # local-FS-coupled). Fanning out first would turn one comprehensible refusal
    # into 43 identical ones and burn the batch for nothing.
    try:
        _d = decide_exec_host(str(files[0]), template_param_file, host=host)
        if _d.get("is_remote"):
            return format_result({
                "tool": "midas_calibrate_series", "status": "error",
                "is_remote": True, "host": _d.get("host"),
                "nothing_was_run": True, "n_frames": len(files),
                "locality_reason": _d.get("reason"),
                "error": (f"These {len(files)} frames live on remote host "
                          f"'{_d.get('host')}', and calibration does not yet run over "
                          f"SSH. NOTHING was run — refusing once rather than failing "
                          f"{len(files)} times. Options: (1) run APEXA on that host, "
                          f"(2) stage the frames locally, or (3) set "
                          f"APEXA_LOCAL_HOSTNAMES if APEXA is already ON the data host "
                          f"under another name."),
            })
    except Exception:
        pass            # locality is advisory here; the per-frame guard still applies

    # ---- plan ------------------------------------------------------------------
    plan = await asyncio.to_thread(_AC.plan, len(files), "calibration", host="",
                                   max_workers=n_parallel, device=device or os.environ.get("APEXA_MIDAS_DEVICE", ""),
                                   spread_spare=True)
    if plan.n_workers == 0:
        return format_result({"tool": "midas_calibrate_series", "status": "resource_unavailable", "success": False,
                              "nothing_was_run": True, "n_frames": len(files),
                              "error": plan.reason, "compute": plan.as_dict()})
    _dev = plan.device
    print(f"[midas_calibrate_series] {len(files)} frames  |  {plan.reason}  |  "
          f"device={_dev}", file=sys.stderr)
    print(f"[midas_calibrate_series] resources: {plan.resources}", file=sys.stderr)

    out_root = Path(output_root) if output_root else None
    if out_root:
        out_root.mkdir(parents=True, exist_ok=True)


    async def _one(img: Path, *, device_override: str = "", trial_id: str = ""):
        od_path = (out_root / img.stem) if out_root else (img.parent / f"{img.stem}_calib")
        od = str(od_path / trial_id if trial_id else od_path)
        raw = await midas_auto_calibrate(
            image_file=str(img), output_dir=od,
            template_param_file=template_param_file, dark_file=dark_file,
            energy_kev=energy_kev, wavelength_angstrom=wavelength_angstrom,
            px_um=px_um, lsd_guess=lsd_guess, lsd_tol_um=lsd_tol_um,
            refine_distortion=refine_distortion, strain_gate_ue=strain_gate_ue,
            image_transform=image_transform, data_loc=data_loc, detector=detector,
            seed_from_params=seed_from_params, device=device_override or _dev, host=host,
            threads_per_worker=plan.threads_per_worker)
        try:
            rec = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        except Exception:
            rec = {"status": "error", "error": "unparseable calibration payload"}
        rec["input_image"] = str(img)
        return rec

    if benchmark:
        return await _benchmark_calibration(files, plan, _AC, _one, _dev)

    batch = await _AC.run_batch_async(files, _one, plan, label=lambda p: p.name)

    # ---- summarise -------------------------------------------------------------
    # Same columns as the hand-built rotation_series_calibration_summary.csv that
    # already exists at 20-ID, so a parallel run is directly diff-able against the
    # serial baseline -- the check that matters is "did concurrency change any
    # answer", not merely "was it faster".
    rows = []
    for rec in batch.records:
        cp = rec.get("calibrated_parameters") or {}
        cm = rec.get("convergence_metrics") or {}
        gate = rec.get("gate") or {}
        rows.append({
            "image": Path(rec.get("input_image", "")).name,
            "status": rec.get("status"),
            "elapsed_s": rec.get("elapsed_s"),
            "lsd_um": cp.get("lsd_um", cp.get("lsd", rec.get("lsd"))),
            "bc_x": cp.get("bc_x"), "bc_y": cp.get("bc_y"),
            "ty_deg": cp.get("ty_deg", cp.get("ty")), "tz_deg": cp.get("tz_deg", cp.get("tz")),
            "heldout_uE": cm.get("stage4_strain_uE_test", cm.get("strain_uE_test")),
            "gate_passed": gate.get("passed"),
            # Full-turn phases (+-180 is one point) are not bounds; older
            # manifests list them, so filter rather than trust the list length.
            "at_bounds": len([b for b in (rec.get("at_bounds") or [])
                              if not (isinstance(b, dict) and len(b.get("bounds") or []) == 2
                                      and (b["bounds"][1] - b["bounds"][0]) >= 359.999)]) or None,
            "param_file": rec.get("refined_param_file"),
            "manifest": rec.get("outcome_manifest", rec.get("manifest")),
            "error": rec.get("error"),
        })

    n_gate = sum(1 for r in rows if r.get("gate_passed"))
    n_rail = sum(1 for r in rows if r.get("at_bounds"))
    elapsed = round(time.monotonic() - _t_series, 1)
    serial_est = sum(r["elapsed_s"] or 0 for r in rows)

    payload = {
        "tool": "midas_calibrate_series",
        "status": "success" if batch.n_fail == 0 else ("partial" if batch.n_ok else "error"),
        "success": batch.n_fail == 0,
        "n_frames": len(files), "n_ok": batch.n_ok, "n_failed": batch.n_fail,
        "n_gate_passed": n_gate,
        # A railed parameter and a converged fit have the same residual, so a
        # gate pass alone cannot separate them (23 of 35 gate-passed runs in the
        # 20-ID series had a parameter pinned to a bound). Surface it up front.
        "n_with_railed_parameter": n_rail,
        "elapsed_s": elapsed,
        "serial_equivalent_s": round(serial_est, 1),
        "speedup": (round(serial_est / elapsed, 1) if elapsed > 0 and serial_est else None),
        "compute": plan.as_dict(),
        "per_frame": rows,
    }
    if n_rail:
        payload["warning"] = (f"{n_rail} frame(s) finished with a parameter at a search "
                              f"bound — run generate_run_report on those before trusting "
                              f"the geometry.")
    return format_result(payload)


@mcp.tool()
@_report_elapsed
async def midas_batch_integrate(
    data_file: str,
    dark_file: str,
    parameter_file: str,
    start_frame: int,
    end_frame: int,
    result_folder: str = "./integration_results",
    map_detector: bool = True,
    num_cpus: int = 0,
    num_frame_chunks: int = 10,
    convert_files: bool = True,
    write_mat: bool = False,
    data_location: str = "/exchange/data",
    dark_location: str = "/exchange/data",
    bright_file: str = None,
    csv_output: bool = False,
    short_names: bool = True,
    r_min: float = None,
    r_max: float = None,
    r_bin_size: float = None,
    eta_min: float = None,
    eta_max: float = None,
    eta_bin_size: float = None,
) -> str:
    """
    Batch integrate 2D diffraction images using MIDAS Python integrator.

    This is the PRODUCTION workflow used at beamlines for multi-panel detectors
    like Hydra (4 panels). Uses integrator.py which supports:
    - Multi-panel detector mapping
    - Dark file correction
    - Batch frame processing
    - Parallel CPU processing
    - HDF5 input/output

    ✨ AUTOMATED: Runs DetectorMapper if Map.bin missing (handled by integrator.py)

    Based on cake_ge_v2.sh workflow from 1-ID beamline.

    Args:
        data_file: Path to HDF5 data file (e.g., sample_003083.ge1.h5)
        dark_file: Path to HDF5 dark file for background subtraction
        parameter_file: MIDAS parameter file (refined_MIDAS_params.txt)
        start_frame: First frame number to process
        end_frame: Last frame number to process
        result_folder: Output directory for results (default: ./integration_results)
        map_detector: Enable detector mapping for multi-panel detectors (default: True)
        num_cpus: Number of CPU cores for parallel processing (default: 10). 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
        num_frame_chunks: Number of chunks to divide frames into (default: 10)
        convert_files: Convert files to MIDAS analysis format (default: True)
        write_mat: Write MATLAB .mat files (default: False, saves disk space)
        data_location: Location within data HDF5 file (default: /exchange/data)
        dark_location: Location within dark HDF5 file (default: /exchange/data)
        bright_file: Optional bright/flat-field image (v11, issue #20) — embedded under processed/bright/ in zarr
        csv_output: Also export per-frame lineouts and REtaMap as CSVs (v11, issue #23)
        short_names: Use short v11 output naming (<stem>.zarr.zip). False = legacy suffix-stacking
        r_min, r_max, r_bin_size: Radial integration range overrides (pixels). Defaults: from params file.
        eta_min, eta_max, eta_bin_size: Azimuthal range overrides (degrees). Defaults: from params file.

    The agent SHOULD show the params-file R/eta values back to the user and confirm
    result_folder before invoking this tool. See midas-integrate SKILL.md.

    Returns:
        JSON with integration status, output files (.zarr.zip), and processing details

    Example:
        midas_batch_integrate(
            data_file="/path/to/CeO2_003083.ge1.h5",
            dark_file="/path/to/dark_003084.ge1.h5",
            parameter_file="refined_MIDAS_params_ge1_Tx_cake_partial.txt",
            start_frame=3083,
            end_frame=3085,
            map_detector=True,
            num_cpus=80
        )
    """
    try:
        num_cpus, _cpu_note = _auto_cpus(num_cpus)
        print(f"[midas_batch_integrate] num_cpus={num_cpus} ({_cpu_note})", file=sys.stderr)
        # Validate inputs
        data_path = Path(data_file).resolve()
        dark_path = Path(dark_file).resolve()
        param_path = Path(parameter_file).resolve()

        if not data_path.exists():
            return format_result({
                "tool": "midas_batch_integrate",
                "status": "error",
                "error": f"Data file not found: {data_path}"
            })

        if not dark_path.exists():
            return format_result({
                "tool": "midas_batch_integrate",
                "status": "error",
                "error": f"Dark file not found: {dark_path}"
            })

        if not param_path.exists():
            return format_result({
                "tool": "midas_batch_integrate",
                "status": "error",
                "error": f"Parameter file not found: {param_path}"
            })

        if param_path.suffix.lower() in ('.csv', '.json', '.log', '.bin', '.h5', '.hdf', '.tif'):
            return format_result({"tool": "midas_batch_integrate", "status": "error",
                                  "error": f"Invalid parameter file: {param_path.name} (suffix {param_path.suffix}). "
                                           f"Use refined_MIDAS_params*.txt from midas_auto_calibrate."})

        _strip_empty_value_lines(param_path)
        _blocked = _guard_output_dir("midas_batch_integrate", Path(result_folder).resolve())
        if _blocked:
            return _blocked
        _announce_output("midas_batch_integrate", Path(result_folder).resolve(),
                         frames=f"{start_frame}-{end_frame}", data=data_path.name)

        # ── Python default (operando): per-frame dark-subtract + v2 integrate ──
        # Preferred when a dark is given (v2-batch can't dark-subtract). Resolves
        # the frame list from data_file + range (excluding dark/background files),
        # runs `midas-integrate-v2 --dark` per frame, and writes .xye + .fxye.
        # On ANY uncertainty/error it falls through to the deprecated C++
        # integrator below (which also handles mixed dirs). Slow on CPU at scale.
        import shutil as _sh2
        _force_legacy = os.environ.get("APEXA_FORCE_LEGACY_MIDAS") == "1"
        if not _force_legacy and dark_file and _sh2.which("midas-integrate-v2", path=midas_search_path()):
            try:
                _df = Path(data_file)
                if _df.is_dir():
                    _cands = sorted(
                        p for pat in ("*.h5", "*.hdf5", "*.tif", "*.tiff")
                        for p in _df.glob(pat)
                        if "dark" not in p.name.lower()
                        and "background" not in p.name.lower())

                    def _fnum(p):
                        nums = re.findall(r"\d+", p.name)
                        return int(nums[-1]) if nums else -1
                    _frames = [str(p) for p in _cands
                               if start_frame <= _fnum(p) <= end_frame]
                else:
                    _frames = [str(_df)]
                if not _frames:
                    raise RuntimeError("no data frames resolved (dir layout?)")
                _lsd_um = _px_um = None
                for _ln in Path(param_path).read_text().splitlines():
                    _t = _ln.split()
                    if len(_t) >= 2 and _t[0] == "Lsd":
                        _lsd_um = float(_t[1])
                    elif len(_t) >= 2 and _t[0] in ("px", "PixelSize", "pxY"):
                        _px_um = float(_t[1])
                if not _lsd_um or not _px_um:
                    raise RuntimeError("Lsd/px not in params (needed for 2θ)")
                _out = Path(result_folder).resolve()
                print("=" * 70, file=sys.stderr)
                print("🔧 BATCH (python default: midas-integrate-v2 --dark per frame "
                      "→ xye/fxye):", file=sys.stderr)
                print(f"   {len(_frames)} frames · dark={Path(dark_file).name} · out={_out}",
                      file=sys.stderr)
                if len(_frames) > 200:
                    print(f"   ⚠ {len(_frames)} frames on CPU PyTorch is slow — set "
                          "APEXA_FORCE_LEGACY_MIDAS=1 for the fast C++ path.", file=sys.stderr)
                print("=" * 70, file=sys.stderr)
                _outs = _batch_integrate_v2_python(
                    _frames, str(param_path), str(Path(dark_file).expanduser()),
                    _out, _lsd_um, _px_um)
                print("[engine] batch engine: pip-v2:midas-integrate-v2 (python, per-frame dark)",
                      file=sys.stderr)
                return format_result({
                    "tool": "midas_batch_integrate", "status": "success",
                    "engine": "pip-v2:midas-integrate-v2-python",
                    "result_folder": str(_out), "n_frames": len(_frames),
                    "n_outputs": len(_outs), "outputs": _outs[:20],
                    "message": f"Batch integrated {len(_frames)} frames via python v2 "
                               "(per-frame dark subtraction); wrote .xye + .fxye."})
            except Exception as _e:
                print(f"[engine] python batch path unavailable ({type(_e).__name__}: {_e}) "
                      "— falling back to legacy C++ integrator.", file=sys.stderr)

        # ── Latest-first: midas-integrate-v2-batch when applicable ──────────
        # The modern pip batch engine (subpixel binning, xye/csv/h5 output) is
        # the default — BUT it cannot dark-subtract and ingests only 3-D stacks
        # (zarr / hdf5-with-frames / tiff-glob). Per the latest-first +
        # auto-fallback policy, use it ONLY when no dark/bright correction is
        # requested and the input is a stack; any dark subtraction or MIDAS
        # lineout/zarr (GSAS) need falls back to the legacy C++ integrator below.
        import shutil as _sh
        _v2b = _sh.which("midas-integrate-v2-batch", path=midas_search_path())
        _suffix = Path(data_file).suffix.lower()
        _is_stack = _suffix in (".zip", ".zarr", ".h5", ".hdf5")
        if _v2b and _is_stack and not dark_file and not bright_file:
            try:
                _out = Path(result_folder).resolve()
                _out.mkdir(parents=True, exist_ok=True)
                _cmd = [_v2b, str(Path(parameter_file).resolve())]
                if _suffix in (".zip", ".zarr"):
                    _cmd += ["--zarr", str(Path(data_file).resolve())]
                else:
                    _cmd += ["--hdf5", str(Path(data_file).resolve())]
                    if data_location:
                        _cmd += ["--hdf5-dataset",
                                 data_location.strip("/").split("/")[-1] or "frames"]
                _cmd += ["--out-dir", str(_out), "--mode", "subpixel",
                         "--out-format", "xye"]
                print("=" * 70, file=sys.stderr)
                print("🔧 BATCH INTEGRATION (latest — midas-integrate-v2-batch, subpixel):",
                      file=sys.stderr)
                print("   " + " ".join(_cmd), file=sys.stderr)
                print("   (PyTorch — slow on CPU for large stacks)", file=sys.stderr)
                print("=" * 70, file=sys.stderr)
                _pp = subprocess.run(_cmd, capture_output=True, text=True,
                                     timeout=14400, env=get_midas_env())
                if _pp.returncode == 0:
                    _outs = sorted(str(p) for p in _out.glob("*.xye")) or \
                        sorted(str(p) for p in _out.glob("*"))
                    print("[engine] batch engine: pip-v2:midas-integrate-v2-batch",
                          file=sys.stderr)
                    return format_result({
                        "tool": "midas_batch_integrate", "status": "success",
                        "engine": "pip-v2:midas-integrate-v2-batch",
                        "result_folder": str(_out), "n_outputs": len(_outs),
                        "outputs": _outs[:20],
                        "message": "Batch integrated via latest midas-integrate-v2-batch "
                                   "(subpixel binning, xye output)."})
                print(f"[engine] v2-batch exit {_pp.returncode}; falling back to legacy "
                      "integrator.py", file=sys.stderr)
                for _l in (_pp.stderr or "").strip().splitlines()[-10:]:
                    print(f"  {_l}", file=sys.stderr)
            except Exception as _e:
                print(f"[engine] v2-batch error {type(_e).__name__}: {_e}; falling back "
                      "to legacy integrator.py", file=sys.stderr)
        elif _v2b and (dark_file or bright_file):
            print("[engine] dark/bright correction requested → legacy integrator.py "
                  "(midas-integrate-v2-batch cannot dark-subtract).", file=sys.stderr)

        # Find MIDAS integrator.py via MIDAS_ROOT (set from .env)
        if not MIDAS_ROOT:
            return format_result({"tool": "midas_batch_integrate", "status": "error",
                                  "error": "MIDAS_PATH not set. Add MIDAS_PATH to .env"})
        midas_integrator = MIDAS_ROOT / "FF_HEDM" / "workflows" / "integrator.py"
        if not midas_integrator.exists():
            return format_result({"tool": "midas_batch_integrate", "status": "error",
                                  "error": f"integrator.py not found at {midas_integrator}"})
        _warn_deprecated_cpp("batch integration: integrator.py")

        # Create result folder
        result_path = Path(result_folder).resolve()
        result_path.mkdir(parents=True, exist_ok=True)

        # Build integrator command
        # Based on: python ~/opt/MIDAS/utils/integrator.py -resultFolder ./ge1_cake -paramFN params.txt -dataFN data.h5 -dataLoc /exchange/data -darkFN dark.h5 -darkLoc /exchange/data -startFileNr 3083 -endFileNr 3085 -convertFiles 1 -mapDetector 1 -nCPUs 80 -writeMat 0 -numFrameChunks 10

        midas_python = find_midas_python()
        cmd = [
            midas_python,
            str(midas_integrator),
            "-resultFolder", str(result_path),
            "-paramFN", str(param_path),
            "-dataFN", str(data_path),
            "-dataLoc", data_location,
            "-darkFN", str(dark_path),
            "-darkLoc", dark_location,
            "-startFileNr", str(start_frame),
            "-endFileNr", str(end_frame),
            "-convertFiles", "1" if convert_files else "0",
            "-mapDetector", "1" if map_detector else "0",
            "-nCPUs", str(num_cpus),
            "-writeMat", "1" if write_mat else "0",
            "-numFrameChunks", str(num_frame_chunks),
            "-shortNames", "1" if short_names else "0",
            "-csvOutput", "1" if csv_output else "0",
        ]
        if bright_file:
            bright_path = Path(bright_file).expanduser().resolve()
            if not bright_path.exists():
                return format_result({"tool": "midas_batch_integrate", "status": "error",
                                      "error": f"Bright file not found: {bright_path}"})
            cmd += ["-brightFN", str(bright_path)]

        # Trailing parameter overrides (R/Eta range — see integrator.py override syntax)
        for key, val in (("RMin", r_min), ("RMax", r_max), ("RBinSize", r_bin_size),
                         ("EtaMin", eta_min), ("EtaMax", eta_max),
                         ("EtaBinSize", eta_bin_size)):
            if val is not None:
                cmd += [key, str(val)]

        import apexa_detector_map as _dmap
        _map_overrides = {"RMin": r_min, "RMax": r_max, "RBinSize": r_bin_size,
                          "EtaMin": eta_min, "EtaMax": eta_max, "EtaBinSize": eta_bin_size}
        _map_decision = _dmap.prepare(result_path, param_path, _map_overrides,
                                      map_detector=bool(map_detector))
        if _map_decision["action"] == "refuse":
            return format_result({"tool": "midas_batch_integrate", "status": "error",
                                  "nothing_was_run": True, "detector_map": _map_decision,
                                  "error": _map_decision["error"]})

        cmd_str = " ".join(cmd)
        print(f"\n  $ {cmd_str}", file=sys.stderr)

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=1800,  # 30 minute timeout for batch processing
            env=get_midas_env()
        )
        if result.returncode == 0 and _map_decision["action"] != "unverified":
            _dmap.record(result_path, param_path, _map_overrides)

        if result.returncode != 0:
            print(f"❌ Batch integration failed (exit {result.returncode})", file=sys.stderr)
            for line in result.stderr.strip().splitlines()[-20:]:
                print(f"  {line}", file=sys.stderr)
            return format_result({
                "tool": "midas_batch_integrate",
                "status": "error",
                "command": cmd_str,
                "exit_code": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "error": f"Integration failed with exit code {result.returncode}"
            })

        # Find output files
        zarr_files = list(result_path.glob("*.zarr.zip"))
        hdf_files = list(result_path.glob("*.hdf"))
        mat_files = list(result_path.glob("*.mat"))

        # Count processed frames
        num_frames = end_frame - start_frame + 1

        # Build success message
        message = f"✓ Batch integration completed successfully!\n\n"
        message += f"Processing Details:\n"
        message += f"  Frames processed: {num_frames} ({start_frame} to {end_frame})\n"
        message += f"  Data file: {data_path.name}\n"
        message += f"  Dark file: {dark_path.name}\n"
        message += f"  Parameters: {param_path.name}\n"
        message += f"  Detector mapping: {'ENABLED' if map_detector else 'DISABLED'}\n"
        message += f"  CPUs used: {num_cpus}\n"

        message += f"\nOutput Files ({result_path}):\n"
        if zarr_files:
            message += f"  • {len(zarr_files)} ZARR files (.zarr.zip)\n"
            for zf in zarr_files[:3]:  # Show first 3
                message += f"    - {zf.name}\n"
            if len(zarr_files) > 3:
                message += f"    ... and {len(zarr_files) - 3} more\n"

        if hdf_files:
            message += f"  • {len(hdf_files)} HDF5 files\n"

        if mat_files:
            message += f"  • {len(mat_files)} MATLAB files\n"

        message += f"\nNext Steps:\n"
        message += f"  1. ZARR files contain integrated 1D patterns\n"
        message += f"  2. For multi-panel detectors, repeat for all panels (ge1, ge2, ge3, ge4)\n"
        message += f"  3. Convert ZARR to MAT if needed using zarr_tomat.py\n"
        message += f"  4. Use ff_MIDAS.py for grain indexing with refined parameters\n"

        return format_result({
            "tool": "midas_batch_integrate",
            "status": "success",
            "method": "MIDAS integrator.py",
            "command": cmd_str,
            "data_file": str(data_path),
            "dark_file": str(dark_path),
            "parameter_file": str(param_path),
            "result_folder": str(result_path),
            "frame_range": {"start": start_frame, "end": end_frame, "count": num_frames},
            "detector_mapping": map_detector,
            "detector_map": _map_decision,
            "cpus": num_cpus,
            "output_files": {
                "zarr": [str(f) for f in zarr_files],
                "hdf": [str(f) for f in hdf_files],
                "mat": [str(f) for f in mat_files]
            },
            "stdout": result.stdout,
            "stderr": result.stderr,
            "message": message
        })

    except subprocess.TimeoutExpired:
        return format_result({
            "tool": "midas_batch_integrate",
            "status": "error",
            "error": "Integration timed out (>30 minutes). Try reducing frame count or increase timeout."
        })
    except Exception as e:
        return format_result({
            "tool": "midas_batch_integrate",
            "status": "error",
            "error": str(e),
            "traceback": traceback.format_exc()
        })

# =============================================================================
# KNOWLEDGE BASE & DOMAIN EXPERTISE
# =============================================================================

# Canonical retrieval service; public MCP schema remains below.
from apexa_knowledge_service import get_knowledge_base, _apply_offline_hf_env

_materials_db = None
_typical_params = None


def get_materials_db():
    """Get materials database"""
    global _materials_db
    if _materials_db is None:
        try:
            import json
            from pathlib import Path
            kb_path = Path(__file__).parent / "knowledge_base"
            materials_file = kb_path / "data" / "materials.json"

            if materials_file.exists():
                with open(materials_file) as f:
                    _materials_db = json.load(f)
            else:
                _materials_db = {}
        except Exception as e:
            _materials_db = {}

    return _materials_db


def get_typical_parameters():
    """Get typical HEDM parameters"""
    global _typical_params
    if _typical_params is None:
        try:
            import json
            from pathlib import Path
            kb_path = Path(__file__).parent / "knowledge_base"
            params_file = kb_path / "data" / "typical_parameters.json"

            if params_file.exists():
                with open(params_file) as f:
                    _typical_params = json.load(f)
            else:
                _typical_params = {}
        except Exception as e:
            _typical_params = {}

    return _typical_params


@mcp.tool()
async def query_knowledge(
    question: str,
    max_results: int = 3,
    domain: Optional[str] = None,
    source_type: Optional[str] = None,
    technique: Optional[str] = None,
    retrieval_mode: str = "dense",
    min_similarity: float = 0.6,
) -> str:
    """Search APEXA's beamline knowledge base — papers, logbooks, books, vendored
    MIDAS technique capsules, and tool docs (GSAS-II, TomoPy) — and answer with inline
    [N] citations. Covers ALL techniques, not just HEDM.

    ROUTING — go to the right corpus, not the HEDM-dominant default:
      domain: the technique/tool to scope the search to, e.g. "gsas-ii", "tomo",
              "bcdi", "ff-hedm", "nf-hedm", "pf-hedm", "dfxm", "xrd-ct", "pdf",
              "calibrate-integrate". Use it so a GSAS-II question searches GSAS-II docs
              and a BCDI question searches BCDI content — not MIDAS/HEDM by default.
              Pass "all" to search every domain. When omitted, APEXA scopes to the
              session's ACTIVE technique if one is known (auto-routing), else all.
      (domain is the friendly name for the technique/source_type filters below; an
       explicit technique= or source_type= still composes and wins.)

    Args:
        question: Natural language question about the technique, crystallography, etc.
        max_results: Number of relevant excerpts to return (default: 3)
        domain: Technique/tool to scope to (see ROUTING above), or "all".
        source_type: Filter by document type: "paper", "logbook", "book", "capsule",
                 "gsas-ii", "tomo-doc", or None.
        technique: Explicit technique-capsule id (composes with/overrides domain).
        min_similarity: Confidence floor (default 0.6). Excerpts below it are dropped;
                 if none clear it, the tool returns status="no_match" rather than
                 marginal chunks — so an out-of-corpus question is answered honestly,
                 not with a low-confidence citation. Set 0 to disable the floor.

    This tool searches through indexed research papers, experimental logbooks,
    crystallography textbooks, and vendored MIDAS technique capsules to answer
    questions about HEDM theory, best practices, and past experiments.

    Args:
        question: Natural language question about HEDM, crystallography, calibration, etc.
                 Examples:
                 - "What is a good calibration strain value?"
                 - "How was sample XYZ processed in 2019?"
                 - "Explain Bragg's law for 61keV beam"
        max_results: Number of relevant excerpts to return (default: 3)
        source_type: Filter by document type: "paper", "logbook", "book", "capsule",
                 or None for all
        technique: Filter to a single MIDAS technique capsule id (e.g. "ff-hedm",
                 "nf-hedm", "pf-hedm", "dfxm", "tomo", "xrd-ct", "dct-tt",
                 "calibrate-integrate"), or None for all techniques. Composes with
                 source_type. Only capsule chunks carry a technique tag; non-capsule
                 chunks are tagged "" at index time, so a technique filter narrows to
                 that technique's capsule content.
        retrieval_mode: "dense" (default, semantic embedding search — unchanged
                 behaviour) or "hybrid" (fuse dense with sparse BM25 keyword search
                 via Reciprocal Rank Fusion; better for exact tokens like flag/param
                 names). Hybrid needs no network or model beyond what dense uses, and
                 falls back to dense on any error. The technique/source_type filters
                 apply to both retrievers.

    Returns:
        JSON with excerpts, [N] markers, a references list, and sources/scores.
    """
    from apexa_knowledge_service import query_knowledge as _kb_query
    # Resolve the friendly `domain` into the engine's source_type/technique filters.
    # An explicit technique=/source_type= wins; domain="all" clears any scope.
    st, tq = source_type, technique
    d = (domain or "").strip().lower()
    if d and d != "all" and not technique and not source_type:
        st2, tq2 = _resolve_knowledge_domain(d)
        st, tq = st2, tq2
    elif d == "all":
        st, tq = None, None
    return await asyncio.to_thread(_kb_query, question, max_results, st, tq,
                                   retrieval_mode, min_similarity)


# domain → (source_type, technique). A domain is either a document class the indexer
# tags (gsas-ii docs, tomo-doc) or a capsule technique id. One place to add a domain.
_DOMAIN_MAP = {
    "gsas-ii": ("gsas-ii", None), "gsas2": ("gsas-ii", None), "gsasii": ("gsas-ii", None),
    "tomo-doc": ("tomo-doc", None), "tomopy": ("tomo-doc", None),
}
# Capsule-technique domains resolve to a technique filter (the chunk's `technique` tag).
_CAPSULE_DOMAINS = {
    "tomo", "bcdi", "ff-hedm", "nf-hedm", "pf-hedm", "dfxm", "xrd-ct", "dct-tt",
    "pdf", "defect", "calibrate-integrate", "solve-cell", "sx", "snapshot-xrd",
    "column-content", "powder-refinement", "beamline-alignment",
}


def _resolve_knowledge_domain(domain: str):
    """Map a friendly domain name to (source_type, technique). Unknown → technique
    filter (fail-open: a capsule id we don't list still scopes correctly)."""
    if domain in _DOMAIN_MAP:
        return _DOMAIN_MAP[domain]
    if domain in _CAPSULE_DOMAINS:
        return (None, domain)
    return (None, domain)   # treat any other token as a technique id


@mcp.tool()
async def query_hedm_knowledge(
    question: str,
    max_results: int = 3,
    source_type: Optional[str] = None,
    technique: Optional[str] = None,
    retrieval_mode: str = "dense",
) -> str:
    """Back-compat alias for query_knowledge (the KB is no longer HEDM-only). Prefer
    query_knowledge with a `domain` to route to the right corpus."""
    from apexa_knowledge_service import query_knowledge as _kb_query
    return await asyncio.to_thread(_kb_query, question, max_results,
                                   source_type, technique, retrieval_mode)


@mcp.tool()
async def get_bibtex(source: str) -> str:
    """Return the BibTeX entry for a paper in the knowledge base.

    Reads the sibling .bib sidecar (e.g. HEDM-I.pdf -> HEDM-I.bib) for the
    requested source. Use this after query_hedm_knowledge to cite a result
    in a manuscript or report.

    Args:
        source: PDF filename returned by query_hedm_knowledge (e.g. "HEDM-I.pdf"),
                or the bare stem ("HEDM-I"), or a bibkey ("Sharma2012a").

    Returns:
        JSON with the BibTeX entry text, or an error if unavailable.
    """
    try:
        from pathlib import Path
        papers_dir = Path(__file__).parent / "knowledge_base" / "papers"

        # Normalize: try as filename, stem, then bibkey-search
        candidates = []
        s = source.strip()
        if s.endswith(".pdf"):
            candidates.append(papers_dir / (s[:-4] + ".bib"))
        if s.endswith(".bib"):
            candidates.append(papers_dir / s)
        candidates.append(papers_dir / f"{s}.bib")

        bib_path = next((c for c in candidates if c.exists()), None)

        if bib_path is None:
            # Fallback: scan all .bib files for matching bibkey
            for bib in papers_dir.glob("*.bib"):
                text = bib.read_text(encoding="utf-8", errors="ignore")
                if f"{{{s}," in text or f"{{ {s}," in text:
                    bib_path = bib
                    break

        if bib_path is None:
            return json.dumps({
                "status": "error",
                "error": f"No BibTeX entry found for '{source}'",
                "available": sorted(p.stem for p in papers_dir.glob("*.bib")),
            }, indent=2)

        return json.dumps({
            "status": "success",
            "source": source,
            "bib_file": str(bib_path.name),
            "bibtex": bib_path.read_text(encoding="utf-8"),
        }, indent=2)

    except Exception as e:
        return json.dumps({
            "status": "error",
            "error": str(e),
            "traceback": traceback.format_exc(),
        }, indent=2)


@mcp.tool()
async def get_material_properties(material_name: str) -> str:
    """Get crystallographic properties and metadata for a material.

    Provides authoritative data from Materials Project including lattice parameters,
    space group, density, and HEDM-specific metadata like typical ring counts and
    calibration usage.

    Args:
        material_name: Chemical formula or name (e.g., "CeO2", "LaB6", "Ti", "Steel_316L")

    Returns:
        JSON string with complete material properties
    """
    try:
        materials_db = get_materials_db()

        # Try exact match first
        material = materials_db.get(material_name)

        # Try case-insensitive match
        if not material:
            for key in materials_db.keys():
                if key.upper() == material_name.upper():
                    material = materials_db[key]
                    break

        if not material:
            # List available materials
            available = [k for k in materials_db.keys() if not k.startswith("_")]
            return json.dumps({
                "status": "not_found",
                "requested": material_name,
                "available_materials": available[:20],
                "total_available": len(available)
            }, indent=2)

        return json.dumps({
            "status": "success",
            "material": material
        }, indent=2)

    except Exception as e:
        return json.dumps({
            "status": "error",
            "error": str(e)
        }, indent=2)


@mcp.tool()
async def get_typical_hedm_parameters(
    beam_energy_kev: Optional[float] = None,
    geometry_type: Optional[str] = None
) -> str:
    """Get typical HEDM experimental parameters and quality thresholds.

    Provides guidelines for detector distances, calibration quality metrics,
    integration parameters, and processing recommendations based on experimental
    geometry and beam energy.

    Args:
        beam_energy_kev: Beam energy in keV (e.g., 30, 61.3, 90, 120)
        geometry_type: "ff_hedm" or "nf_hedm" (optional)

    Returns:
        JSON string with typical parameter ranges and quality thresholds
    """
    try:
        params = get_typical_parameters()

        if not params:
            return json.dumps({
                "status": "error",
                "error": "Typical parameters database not loaded"
            }, indent=2)

        result = {"status": "success"}

        # Get relevant beam energy info
        if beam_energy_kev:
            from apexa_units import kev_to_angstrom
            wavelength_angstrom = kev_to_angstrom(beam_energy_kev)
            result["beam_info"] = {
                "energy_kev": beam_energy_kev,
                "wavelength_angstrom": round(wavelength_angstrom, 4)
            }

            # Find closest standard energy
            energies = params.get("beam_energies", {})
            for energy_type, energy_data in energies.items():
                if abs(energy_data["value_kev"] - beam_energy_kev) < 5:
                    result["beam_info"]["type"] = energy_type
                    result["beam_info"]["typical_use"] = energy_data["use_case"]
                    break

        # Get geometry-specific parameters
        if geometry_type and "detector_geometries" in params:
            geom_params = params["detector_geometries"].get(geometry_type)
            if geom_params:
                result["detector_geometry"] = geom_params

        # Always include quality thresholds
        result["calibration_quality"] = params.get("calibration_quality", {})
        result["data_quality_thresholds"] = params.get("data_quality_thresholds", {})

        # Include integration parameters if FF-HEDM
        if geometry_type == "ff_hedm" or not geometry_type:
            result["integration_parameters"] = params.get("integration_parameters", {})

        return json.dumps(result, indent=2)

    except Exception as e:
        return json.dumps({
            "status": "error",
            "error": str(e)
        }, indent=2)


@mcp.tool()
async def estimate_parameters_from_image(
    wavelength_angstrom: float,
    ring_radii_px: List[float],
    pixel_size_um: float,
    material: Optional[str] = "CeO2"
) -> str:
    """Estimate detector geometry (Lsd, beam center) from observed diffraction rings.

    Uses ring positions and known d-spacings to calculate detector distance.
    Helpful for initial parameter estimation before auto-calibration.

    Args:
        wavelength_angstrom: X-ray wavelength in Angstroms
        ring_radii_px: List of observed ring radii in pixels (e.g., [412, 478, 675])
        pixel_size_um: Detector pixel size in microns (typically 172 for GE)
        material: Calibrant material (default: "CeO2")

    Returns:
        JSON string with estimated Lsd and quality metrics
    """
    try:
        import numpy as np

        materials_db = get_materials_db()
        mat_data = materials_db.get(material)

        if not mat_data:
            return json.dumps({
                "status": "error",
                "error": f"Material {material} not found in database"
            }, indent=2)

        # Get d-spacings for this material
        d_spacings = mat_data.get("d_spacings_angstrom")
        if not d_spacings:
            return json.dumps({
                "status": "error",
                "error": f"No d-spacings available for {material}"
            }, indent=2)

        # Calculate Lsd for each ring
        lsd_estimates = []
        for r_px in ring_radii_px[:len(d_spacings)]:
            r_mm = r_px * pixel_size_um / 1000  # Convert px to mm

            # Bragg's law: 2*d*sin(theta) = lambda
            # theta = arcsin(lambda / (2*d))
            # R = Lsd * tan(2*theta)
            # Therefore: Lsd = R / tan(2*theta)

            for d in d_spacings:
                theta_rad = np.arcsin(wavelength_angstrom / (2 * d))
                two_theta_rad = 2 * theta_rad
                expected_lsd_mm = r_mm / np.tan(two_theta_rad)

                # Only consider reasonable Lsd values (100mm to 3000mm)
                if 100 < expected_lsd_mm < 3000:
                    lsd_estimates.append({
                        "ring_radius_px": r_px,
                        "d_spacing_angstrom": d,
                        "estimated_lsd_mm": round(expected_lsd_mm, 2)
                    })

        if not lsd_estimates:
            return json.dumps({
                "status": "error",
                "error": "Could not estimate Lsd from provided rings"
            }, indent=2)

        # Calculate average and std
        lsd_values = [est["estimated_lsd_mm"] for est in lsd_estimates]
        mean_lsd = np.mean(lsd_values)
        std_lsd = np.std(lsd_values)

        return json.dumps({
            "status": "success",
            "material": material,
            "wavelength_angstrom": wavelength_angstrom,
            "estimated_lsd_mm": round(mean_lsd, 2),
            "std_lsd_mm": round(std_lsd, 2),
            "confidence": "high" if std_lsd < 10 else "medium" if std_lsd < 50 else "low",
            "individual_estimates": lsd_estimates,
            "recommendation": f"Use Lsd guess: {round(mean_lsd * 1000)} microns (±{round(std_lsd)}mm)"
        }, indent=2)

    except Exception as e:
        return json.dumps({
            "status": "error",
            "error": str(e),
            "traceback": traceback.format_exc()
        }, indent=2)


# =============================================================================
# MIDAS VIEWER LAUNCHER
# =============================================================================

# Map of viewer short names → relative paths in MIDAS repo.
# CLI conventions per viewer (from script headers — verified against MIDAS repo):
#
#   plot_calibrant_results   positional: [file.corr.csv]  — Qt GUI, detach
#   plot_lineout_results     positional: [directory]       — Qt GUI, detach
#   plot_lineout_comparison  positional: file.lineout.xy [integrator.xy]
#                            flag:       --paramFN params.txt
#   plot_integrator_peaks    positional: file.caked.hdf.zarr.zip [options]
#   plot_caked_peaks         positional: /path/to/results/ OR zarr.zip — Qt GUI, detach
#   viz_caking               flag: -fn zarr.zip (required) — Dash web app, detach
#   live_viewer              flags: --lineout lineout.bin --nRBins N (required)
#                                   [--fit fit.bin] [--nPeaks N] — PyQt5 GUI, detach
#   interactiveFFplotting    flag: -resultFolder <dir> [-dataFileName zarr] — Dash app, detach
#   ff_asym_qt               no required args (opens file dialog)
#   nf_qt                    positional: [.mic file]       — Qt GUI, detach
#   PlotFFNF                 positional: directory
#   plot_phase_id_results    positional: file
#   plotGrains3d             flag: -resultFolder <dir>  (reads Grains.csv)
#   plotFFSpots3d            flag: -resultFolder <dir>  (reads InputAll.csv)
#   plotFFSpots3dGrains      flag: -resultFolder <dir>  (reads SpotMatrix.csv+Grains.csv)
#   pfIntensityViewer        flag: -paramFile <txt> [-resultDir <dir>]  — Dash web app
#   peak_sigma_statistics    positional: results_dir (LayerNr_* parent)
_VIEWER_SCRIPTS = {
    "plot_calibrant_results":   "gui/viewers/plot_calibrant_results.py",
    "plot_lineout_results":     "gui/viewers/plot_lineout_results.py",
    "plot_lineout_comparison":  "gui/viewers/plot_lineout_comparison.py",
    "plot_integrator_peaks":    "gui/viewers/plot_integrator_peaks.py",
    "plot_caked_peaks":         "gui/viewers/plot_caked_peaks.py",
    "viz_caking":               "gui/viewers/viz_caking.py",
    "live_viewer":              "gui/viewers/live_viewer.py",
    "interactiveFFplotting":    "gui/viewers/interactiveFFplotting.py",
    "ff_asym_qt":               "gui/ff_asym_qt.py",
    "nf_qt":                    "gui/nf_qt.py",
    "PlotFFNF":                 "gui/viewers/PlotFFNF.py",
    "plot_phase_id_results":    "gui/viewers/plot_phase_id_results.py",
    # 3D grain/spot visualizers (Plotly → standalone .html, run to completion)
    "plotGrains3d":             "gui/viewers/plotGrains3d.py",
    "plotFFSpots3d":            "gui/viewers/plotFFSpots3d.py",
    "plotFFSpots3dGrains":      "gui/viewers/plotFFSpots3dGrains.py",
    # PF-HEDM sinogram / intensity viewer (Dash web app)
    "pfIntensityViewer":        "gui/viewers/pfIntensityViewer.py",
    # Peak sigma statistics (writes PNG/CSV, run to completion)
    "peak_sigma_statistics":    "gui/viewers/peak_sigma_statistics.py",
}

# Viewers that are pure Qt GUIs: launched detached — do NOT wait for them.
_GUI_VIEWERS = {
    "plot_calibrant_results", "plot_lineout_results", "plot_caked_peaks",
    "ff_asym_qt", "nf_qt", "PlotFFNF",
    "plot_phase_id_results", "live_viewer",
}

# Viewers launched as web apps (Dash/Plotly): also detached, open browser.
_WEB_VIEWERS = {"viz_caking", "pfIntensityViewer", "interactiveFFplotting"}

# Plotly viewers that write standalone .html into the result folder and exit.
# Run to completion (cwd = result folder) and report the generated .html files.
_HTML_VIEWERS = {"plotGrains3d", "plotFFSpots3d", "plotFFSpots3dGrains"}

# Viewers that take a result FOLDER via -resultFolder instead of a positional file.
_RESULTFOLDER_VIEWERS = {"plotGrains3d", "plotFFSpots3d", "plotFFSpots3dGrains"}

def _build_viewer_cmd(viewer: str, script_path: Path,
                      data_file: str, param_file: str,
                      extra_args: str) -> list:
    """Build the correct command for each viewer based on its CLI signature."""
    data_path = Path(data_file).expanduser().absolute()
    cmd: list = []

    if viewer in _RESULTFOLDER_VIEWERS:
        # plotGrains3d / plotFFSpots3d / plotFFSpots3dGrains: -resultFolder <dir>.
        # data_file is the FF/PF result folder containing Grains.csv / InputAll.csv
        # / SpotMatrix.csv. If a file was passed, use its parent directory.
        target = data_path if data_path.is_dir() else data_path.parent
        cmd = [str(script_path), "-resultFolder", str(target)]

    elif viewer == "pfIntensityViewer":
        # PF sinogram/intensity Dash app: -paramFile <txt> [-resultDir <dir>].
        # data_file is the parameter file; param_file (optional) is the result dir.
        cmd = [str(script_path), "-paramFile", str(data_path)]
        if param_file:
            rd = Path(param_file).expanduser().absolute()
            if rd.exists():
                cmd.extend(["-resultDir", str(rd)])

    elif viewer == "peak_sigma_statistics":
        # positional: results_dir (parent of LayerNr_* folders); --paramFN optional
        target = data_path if data_path.is_dir() else data_path.parent
        cmd = [str(script_path), str(target)]
        if param_file:
            pf = Path(param_file).expanduser().absolute()
            if pf.exists():
                cmd.extend(["--paramFN", str(pf)])

    elif viewer == "live_viewer":
        # live_viewer uses --lineout / --fit flags, not positional args, and
        # --nRBins is REQUIRED by its argparse. It cannot be derived from
        # lineout.bin alone (the file is a stream of frames), so refuse rather
        # than launch a window that exits at once with an argparse error.
        if "--nRBins" not in (extra_args or ""):
            raise ValueError(
                "live_viewer requires the number of radial bins: pass "
                "extra_args=\"--nRBins N\" (N = radial bins per lineout).")
        cmd = [str(script_path), "--lineout", str(data_path)]
        if param_file:
            # param_file repurposed as fit.bin path for live_viewer
            fit_path = Path(param_file).expanduser().absolute()
            if fit_path.exists():
                cmd.extend(["--fit", str(fit_path)])

    elif viewer == "plot_lineout_comparison":
        # positional: calibrant.lineout.xy [integrator.xy] --paramFN params.txt
        cmd = [str(script_path), str(data_path)]
        if param_file:
            param_path = Path(param_file).expanduser().absolute()
            if param_path.exists():
                # If param_file is a .txt it's the parameter file; if .xy it's
                # the second lineout positional arg
                if param_path.suffix.lower() in (".txt",):
                    cmd.extend(["--paramFN", str(param_path)])
                else:
                    cmd.insert(2, str(param_path))  # second positional

    elif viewer == "plot_integrator_peaks":
        # positional: zarr.zip [--min-height N --prominence N ...]
        cmd = [str(script_path), str(data_path)]

    elif viewer == "viz_caking":
        # Dash app — its argparse requires -fn <zarr.zip>; a positional is ignored
        # and the app exits with "the following arguments are required: -fn".
        cmd = [str(script_path), "-fn", str(data_path)]

    elif viewer == "interactiveFFplotting":
        # Dash app — -resultFolder <dir> (defaults to cwd); a positional is ignored.
        target = data_path if data_path.is_dir() else data_path.parent
        cmd = [str(script_path), "-resultFolder", str(target)]

    elif viewer == "plot_lineout_results":
        # Takes a DIRECTORY and scans for *_lineout.xy files with a dropdown.
        # If the user passed a .xy file, use its parent directory so the
        # viewer can discover all lineouts in that folder.
        target = data_path if data_path.is_dir() else data_path.parent
        cmd = [str(script_path), str(target)]

    else:
        # Default: positional data file (calibrant, caked, ff_asym, nf)
        cmd = [str(script_path), str(data_path)]

    if extra_args:
        import shlex as _shlex
        cmd.extend(_shlex.split(extra_args))

    return cmd


def _lineout_frame_number(path: Path) -> int:
    import re as _re
    values = _re.findall(r"\d+", path.stem)
    return int(values[-1]) if values else -1


def _resolve_lineout_series(input_dir: str, images: list, pattern: str) -> list[Path]:
    if images:
        files = [Path(p).expanduser().absolute() for p in images]
        # An explicit list is an acquisition-order contract supplied by the
        # caller; never reorder it using filename tokens.
        missing = [str(p) for p in files if not p.is_file()]
        if missing:
            raise ValueError(f"lineout file not found: {missing[0]}")
    elif input_dir:
        directory = Path(input_dir).expanduser().absolute()
        if not directory.is_dir():
            raise ValueError(f"input_dir not found: {directory}")
        files = [p for p in directory.glob(pattern) if p.is_file()]
        # Directory discovery has no caller-supplied order, so use the numeric
        # suffix and stable lexical tie-break for a repeatable scan sequence.
        files = sorted(
            files,
            key=lambda p: (
                _lineout_frame_number(p) < 0,
                _lineout_frame_number(p) if _lineout_frame_number(p) >= 0 else 0,
                p.name.casefold(),
            ),
        )
    else:
        raise ValueError("provide input_dir=... or images=[...]")
    if not files:
        raise ValueError(f"no lineout files matched {pattern!r}")
    return files


def _read_lineout_columns(path: Path, x_col: int, y_col: int,
                          sigma_col: int | None = None):
    import numpy as _np
    x_values, y_values, sigmas = [], [], []
    for raw in path.read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line or line[0] in "#;Bb":
            continue
        parts = line.replace(",", " ").split()
        if len(parts) <= max(x_col, y_col):
            continue
        try:
            x_values.append(float(parts[x_col]))
            y_values.append(float(parts[y_col]))
        except ValueError:
            continue
        if sigma_col is not None:
            try:
                sigmas.append(float(parts[sigma_col]) if len(parts) > sigma_col else float("nan"))
            except ValueError:
                sigmas.append(float("nan"))
    x = _np.asarray(x_values, dtype=float)
    y = _np.asarray(y_values, dtype=float)
    sigma = _np.asarray(sigmas, dtype=float) if sigma_col is not None else None
    finite = _np.isfinite(x) & _np.isfinite(y)
    if sigma is not None:
        sigma = sigma[finite]
    return x[finite], y[finite], sigma


def _lineout_axis(files: list[Path], axis_values: list = None,
                  axis_csv: str = "", axis_key_column: str = "filename",
                  axis_value_column: str = "position_mm",
                  axis_label: str = "") -> tuple[list[float], str, str]:
    import csv as _csv
    import io as _io
    import math as _math

    if axis_values is not None and axis_csv:
        raise ValueError("provide axis_values or axis_csv, not both")
    label = axis_label.strip()
    if axis_values is not None:
        if len(axis_values) != len(files):
            raise ValueError(f"axis_values has {len(axis_values)} values for {len(files)} patterns")
        values = [float(v) for v in axis_values]
        if not all(_math.isfinite(v) for v in values):
            raise ValueError("axis_values must all be finite numbers")
        return values, label or "scan coordinate", "explicit axis_values in resolved file order"

    if axis_csv:
        csv_path = Path(axis_csv).expanduser().absolute()
        if not csv_path.is_file():
            raise ValueError(f"axis_csv not found: {csv_path}")
        text = csv_path.read_text(encoding="utf-8-sig", errors="replace")
        try:
            dialect = _csv.Sniffer().sniff(text[:4096], delimiters=",\t;")
        except _csv.Error:
            dialect = _csv.excel
        reader = _csv.DictReader(_io.StringIO(text), dialect=dialect)
        if not reader.fieldnames or axis_key_column not in reader.fieldnames:
            raise ValueError(f"axis_csv needs key column {axis_key_column!r}")
        if axis_value_column not in reader.fieldnames:
            raise ValueError(f"axis_csv needs value column {axis_value_column!r}")
        mapping = {}
        for row in reader:
            key = (row.get(axis_key_column) or "").strip()
            if not key:
                continue
            try:
                value = float(row[axis_value_column])
            except (TypeError, ValueError):
                continue
            if not _math.isfinite(value):
                continue
            if key in mapping:
                raise ValueError(f"axis_csv has duplicate key {key!r}")
            mapping[key] = value
        key_name = axis_key_column.strip().lower()
        ordinal_key = key_name in {"index", "sequence_index", "pattern_index"}
        frame_key = key_name == "frame_index"
        # Ordinal maps are either zero-based (contain key 0) or one-based.
        # Trying both index and index+1 per row aliases adjacent frames.
        ordinal_base = 0 if "0" in mapping else 1
        values = []
        missing = []
        for index, path in enumerate(files):
            if ordinal_key:
                candidates = [path.name, path.stem, str(index + ordinal_base)]
            elif frame_key:
                candidates = [path.name, path.stem, str(_lineout_frame_number(path))]
            else:
                candidates = [path.name, path.stem, str(_lineout_frame_number(path))]
            match = next((mapping[key] for key in candidates if key in mapping), None)
            if match is None:
                missing.append(path.name)
            else:
                values.append(match)
        if missing:
            raise ValueError(
                f"axis_csv did not map {len(missing)} patterns; first missing: "
                f"{', '.join(missing[:5])}. Match by filename/frame number or use "
                "axis_key_column='sequence_index' for ordinal rows.")
        return values, label or axis_value_column, str(csv_path)

    numbers = [_lineout_frame_number(path) for path in files]
    if all(value >= 0 for value in numbers) and len(set(numbers)) == len(numbers):
        return [float(value) for value in numbers], label or "frame number", "numeric filename suffix"
    return [float(index) for index in range(len(files))], label or "pattern index", "sorted file order"


def _robust_profile_noise(y):
    import numpy as _np
    if len(y) < 3:
        return 0.0
    delta = _np.diff(y)
    center = _np.median(delta)
    return float(_np.median(_np.abs(delta - center)) / 0.67448975 / _np.sqrt(2.0))


def _fit_local_gaussian(x, y, sigma, index: int, half_width_bins: int):
    import numpy as _np
    from scipy.optimize import curve_fit

    lo = max(0, index - half_width_bins)
    hi = min(len(x), index + half_width_bins + 1)
    if hi - lo < 5:
        return {"position": float(x[index]), "position_sigma": None,
                "height": float(y[index]), "fit_status": "too few local bins"}
    xx = x[lo:hi] - x[index]
    yy = y[lo:hi]
    dx = float(_np.median(_np.diff(x)))
    if not _np.isfinite(dx) or dx <= 0:
        return {"position": float(x[index]), "position_sigma": None,
                "height": float(y[index]), "fit_status": "non-increasing x grid"}
    edge = _np.r_[yy[:2], yy[-2:]]
    baseline = float(_np.median(edge))
    amplitude = max(float(y[index]) - baseline, _np.finfo(float).eps)
    width0 = max(1.5 * dx, 0.51 * dx)

    def model(x_local, b0, slope, height, center, width):
        return b0 + slope * x_local + height * _np.exp(
            -0.5 * ((x_local - center) / width) ** 2)

    local_sigma = sigma[lo:hi] if sigma is not None else None
    if local_sigma is None or not _np.all(_np.isfinite(local_sigma) & (local_sigma > 0)):
        noise = max(_robust_profile_noise(yy), _np.finfo(float).eps)
        local_sigma = _np.full(yy.shape, noise, dtype=float)
    try:
        fit, covariance = curve_fit(
            model, xx, yy,
            p0=[baseline, 0.0, amplitude, 0.0, width0],
            sigma=local_sigma, absolute_sigma=True,
            bounds=([-_np.inf, -_np.inf, 0.0, float(xx[0]), dx * 0.25],
                    [_np.inf, _np.inf, _np.inf, float(xx[-1]),
                     max(float(xx[-1] - xx[0]), dx)]),
            maxfev=3000,
        )
        center = float(fit[3] + x[index])
        center_sigma = (float(_np.sqrt(covariance[3, 3]))
                        if covariance.shape == (5, 5) and covariance[3, 3] >= 0
                        and _np.isfinite(covariance[3, 3]) else None)
        return {"position": center, "position_sigma": center_sigma,
                "height": float(fit[2]), "fit_status": "weighted local Gaussian"}
    except Exception as exc:
        return {"position": float(x[index]), "position_sigma": None,
                "height": float(y[index]), "fit_status": f"fit failed: {type(exc).__name__}"}


@mcp.tool()
async def plot_lineout_series_contour(
    input_dir: str = "",
    images: list = None,
    pattern: str = "*.xye",
    output_file: str = "",
    x_col: int = 0,
    y_col: int = 1,
    x_label: str = "2θ (deg)",
    title: str = "",
    log_scale: bool = False,
    axis_values: list = None,
    axis_csv: str = "",
    axis_key_column: str = "filename",
    axis_value_column: str = "position_mm",
    axis_label: str = "",
    web_preview: bool = True,
    interactive: bool = True,
    open_it: bool = True,
) -> str:
    """Operando contour / waterfall of a SERIES of 1D patterns (.xye/.xy/.dat/.chi).

    Use this for "contour / waterfall / operando plot of a folder of lineouts" —
    MIDAS has NO series viewer, and .xye is not a MIDAS-native lineout format (its
    Qt lineout viewer opens BLANK on .xye), so do NOT route these through
    run_midas_viewer and do NOT hand-roll a matplotlib script via run_command.

    Builds a 2D map across all files — x = radial axis (column ``x_col``), y =
    acquisition order or a supplied physical coordinate (``axis_values`` or
    ``axis_csv``), colour = intensity (column ``y_col``) — writes a PNG and, by
    default, an interactive Plotly HTML (zoom/pan/hover). Without scan metadata,
    the y axis is the numeric filename suffix or sorted pattern index; it is not
    physical time or position.
    Convention-agnostic: point x_col/y_col at whatever columns your files use
    (default col0 = x, col1 = intensity).

    Args:
        input_dir:  directory of 1D pattern files (with ``pattern``), OR
        images:     explicit list of file paths (overrides input_dir).
        pattern:    glob for input_dir (default ``*.xye``).
        output_file: PNG path (default ``<input_dir>/<name>_contour.png``).
        x_col/y_col: 0-based columns for the radial axis and intensity.
        x_label:    axis label for the radial axis.
        log_scale:  log-scale the intensity colour (log1p) for weak features.
        axis_values: physical scan coordinate for each file in sorted file order.
        axis_csv: CSV mapping filenames/frame numbers to physical scan coordinates.
        web_preview: include a downsampled Plotly payload for APEXA's canvas.
        interactive: also write an interactive Plotly HTML alongside the PNG.
        open_it:    best-effort open the result in the OS default app/browser.
    """
    try:
        import numpy as _np
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as _plt
        files = _resolve_lineout_series(input_dir, images, pattern)
        y_values, y_axis_label, y_axis_source = _lineout_axis(
            files, axis_values, axis_csv, axis_key_column,
            axis_value_column, axis_label)
        if not files:
            return format_result({"tool": "plot_lineout_series_contour", "status": "error",
                                  "error": f"no files matched {pattern!r}"})

        # 2) Read each pattern and interpolate onto the first usable x grid.
        #    Values outside a frame's measured range remain missing, not clamped.
        x_ref = None
        rows, frames, skipped, used_files = [], [], [], []
        used_y = []
        for index, p in enumerate(files):
            xs, ys, _ = _read_lineout_columns(p, x_col, y_col)
            if xs.size == 0:
                skipped.append(f"{p.name}: no numeric data")
                continue
            if _np.any(_np.diff(xs) <= 0):
                skipped.append(f"{p.name}: x axis is not strictly increasing")
                continue
            if x_ref is None:
                x_ref = xs
            row = (ys if (xs.shape == x_ref.shape and _np.allclose(xs, x_ref))
                   else _np.interp(x_ref, xs, ys, left=_np.nan, right=_np.nan))
            if not _np.any(_np.isfinite(row)):
                skipped.append(f"{p.name}: x range does not overlap reference grid")
                continue
            rows.append(row)
            frames.append(y_values[index])
            used_y.append(y_values[index])
            used_files.append(p)
        if not rows or x_ref is None:
            return format_result({"tool": "plot_lineout_series_contour", "status": "error",
                                  "error": "no usable patterns with increasing, overlapping x grids",
                                  "skipped": skipped})
        Z = _np.vstack(rows)
        if log_scale:
            Z = _np.log1p(_np.clip(Z, 0, None))
        physical_y = _np.asarray(used_y, dtype=float)
        y_steps = _np.diff(physical_y)
        monotonic_y = (len(y_steps) == 0 or _np.all(y_steps > 0)
                       or _np.all(y_steps < 0))
        if monotonic_y:
            plot_y = physical_y
            plot_y_label = y_axis_label
            y_ticks = y_tick_labels = None
        else:
            # Repeated or reversing coordinates do not define a monotonic mesh.
            # Keep acquisition order on the axis and label ticks with the
            # measured coordinates instead of drawing crossed/zero-height cells.
            plot_y = _np.arange(len(rows), dtype=float)
            plot_y_label = f"pattern order ({y_axis_label} at ticks)"
            y_tick_indices = _np.unique(_np.linspace(
                0, len(rows) - 1, min(len(rows), 12), dtype=int))
            y_ticks = plot_y[y_tick_indices].tolist()
            y_tick_labels = [f"{physical_y[i]:.6g}" for i in y_tick_indices]

        # 3) output paths
        base_dir = Path(input_dir).expanduser().absolute() if input_dir else files[0].parent
        stem = (Path(output_file).stem if output_file
                else f"{_os_common_prefix(files)}contour")
        png_path = (Path(output_file).expanduser().absolute() if output_file
                    else base_dir / f"{stem}.png")
        png_path.parent.mkdir(parents=True, exist_ok=True)
        _announce_output("plot_lineout_series_contour", png_path,
                         files=len(rows), interactive=interactive)

        # 4) static PNG (always). A contour needs ≥2 frames; a
        #    single pattern renders as a blank mesh, so fall back to a 1D line plot
        #    (2θ vs intensity) — same as MIDAS's own plot_lineout_results.py viewer.
        single = len(rows) == 1
        fig, ax = _plt.subplots(figsize=(9, 6))
        if single:
            ax.plot(x_ref, Z[0], linewidth=0.9, color="#1f77b4")
            ax.set_xlabel(x_label)
            ax.set_ylabel("log(1+I)" if log_scale else "intensity")
            ax.set_title(title or f"Lineout — {used_files[0].name}")
            ax.margins(x=0.01)
        else:
            mesh = ax.pcolormesh(x_ref, plot_y, Z, shading="auto", cmap="viridis")
            ax.set_xlabel(x_label)
            ax.set_ylabel(plot_y_label)
            if y_ticks is not None:
                ax.set_yticks(y_ticks, y_tick_labels)
            ax.set_title(title or f"Operando contour — {len(rows)} patterns "
                                  f"({frames[0]}–{frames[-1]})")
            fig.colorbar(mesh, ax=ax, label="log(1+I)" if log_scale else "intensity")
        fig.tight_layout(); fig.savefig(png_path, dpi=150); _plt.close(fig)

        outputs = {"png": str(png_path)}
        # 5) interactive Plotly HTML (renders .xye that the MIDAS Qt viewer can't)
        if interactive:
            try:
                import plotly.graph_objects as _go
                html_path = png_path.with_suffix(".html")
                if single:
                    figp = _go.Figure(data=_go.Scatter(
                        x=x_ref.tolist(), y=Z[0].tolist(), mode="lines",
                        line=dict(width=1.3)))
                    figp.update_layout(
                        title=title or f"Lineout — {used_files[0].name}",
                        xaxis_title=x_label,
                        yaxis_title="log(1+I)" if log_scale else "intensity",
                        template="plotly_dark")
                else:
                    figp = _go.Figure(data=_go.Heatmap(
                        z=Z.tolist(), x=x_ref.tolist(), y=plot_y.tolist(),
                        colorscale="Viridis",
                        colorbar=dict(title="log(1+I)" if log_scale else "intensity")))
                    figp.update_layout(
                        title=title or f"Operando contour — {len(rows)} patterns",
                        xaxis_title=x_label, yaxis_title=plot_y_label,
                        template="plotly_dark")
                    if y_ticks is not None:
                        figp.update_yaxes(tickmode="array", tickvals=y_ticks, ticktext=y_tick_labels)
                # NOT "cdn": APEXA's default network tier is `internal` (the
                # copland deployment has the ANL network and no public
                # internet), so a CDN reference renders this as a blank page on
                # the machine the report is for -- silently, with a valid file
                # on disk. Inlining costs ~4.7 MB and always renders.
                figp.write_html(str(html_path), include_plotlyjs=True)
                outputs["html"] = str(html_path)
            except Exception as _e:
                outputs["html_error"] = str(_e)

        # 6) best-effort open (the analog of a viewer "launching")
        opened = None
        if open_it:
            target = outputs.get("html") or outputs["png"]
            try:
                import subprocess as _sp, sys as _sys
                if _sys.platform == "darwin":
                    _sp.Popen(["open", target])
                elif _sys.platform.startswith("win"):
                    os.startfile(target)  # type: ignore[attr-defined]
                else:
                    _sp.Popen(["xdg-open", target])
                opened = target
            except Exception:
                opened = None

        plotly_preview = None
        if web_preview:
            row_indices = _np.linspace(0, len(rows) - 1, min(len(rows), 240), dtype=int)
            col_indices = _np.linspace(0, len(x_ref) - 1, min(len(x_ref), 700), dtype=int)
            x_preview = x_ref[col_indices]
            z_preview = Z[_np.ix_(row_indices, col_indices)]
            y_preview = plot_y[row_indices]
            preview_y_axis = {"title": plot_y_label}
            if y_ticks is not None:
                tick_rows = _np.unique(_np.linspace(
                    0, len(row_indices) - 1, min(len(row_indices), 12), dtype=int))
                preview_y_axis.update({
                    "tickmode": "array",
                    "tickvals": y_preview[tick_rows].tolist(),
                    "ticktext": [f"{physical_y[row_indices[i]]:.6g}" for i in tick_rows],
                })
            if single:
                plotly_preview = {
                    "data": [{"type": "scattergl", "mode": "lines",
                              "x": x_preview.tolist(), "y": z_preview[0].tolist(),
                              "line": {"width": 1.3}}],
                    "layout": {"title": title or f"Lineout — {used_files[0].name}",
                               "xaxis": {"title": x_label},
                               "yaxis": {"title": "log(1+I)" if log_scale else "intensity"},
                               "template": "plotly_dark"},
                }
            else:
                plotly_preview = {
                    "data": [{"type": "heatmap", "x": x_preview.tolist(),
                              "y": y_preview.tolist(), "z": z_preview.tolist(),
                              "colorscale": "Viridis",
                              "colorbar": {"title": "log(1+I)" if log_scale else "intensity"},
                              **({"customdata": _np.repeat(
                                  physical_y[row_indices, None], len(col_indices), axis=1).tolist()}
                                 if y_ticks is not None else {}),
                              "hovertemplate": (f"{x_label}: %{{x:.5g}}<br>"
                                                f"{y_axis_label}: %{{customdata:.5g}}<br>"
                                                if y_ticks is not None else
                                                f"{y_axis_label}: %{{y:.5g}}<br>") +
                                                "intensity: %{z:.5g}<extra></extra>"}],
                    "layout": {"title": title or f"Diffraction evolution — {len(rows)} patterns",
                               "xaxis": {"title": x_label}, "yaxis": preview_y_axis,
                               "template": "plotly_dark"},
                }

        frame_ids = [_lineout_frame_number(path) for path in used_files]
        frame_range = ([frame_ids[0], frame_ids[-1]]
                       if frame_ids and all(value >= 0 for value in frame_ids)
                       else ([0, len(frame_ids) - 1] if frame_ids else None))
        return format_result({
            "tool": "plot_lineout_series_contour", "status": "success",
            "title": title or f"Diffraction evolution — {len(rows)} patterns",
            "plot_kind": "line" if single else "contour",
            "n_patterns": len(rows), "n_x": int(x_ref.size),
            "frame_range": frame_range,
            "scan_axis_range": [frames[0], frames[-1]] if frames else None,
            "x_range": [float(x_ref.min()), float(x_ref.max())],
            "axis_label": y_axis_label, "axis_source": y_axis_source,
            "plot_axis_mode": "physical" if monotonic_y else "pattern order with physical-coordinate ticks",
            "outputs": outputs, "opened": opened,
            "plotly": plotly_preview,
            "skipped_patterns": skipped or None,
            "note": ("Single pattern → a 1D line plot (2θ vs intensity); a contour "
                     "needs ≥2 frames. Open the .html for interactive zoom/pan/hover."
                     if single else
                     "Open the .html for an interactive contour (zoom/pan/hover); the "
                     ".png is a static copy. MIDAS has no native viewer for a series "
                     "of .xye patterns."),
        })
    except Exception as e:
        return format_result({"tool": "plot_lineout_series_contour", "status": "error", "error": str(e)})


@mcp.tool()
async def track_diffraction_peak_series(
    input_dir: str = "",
    images: list = None,
    pattern: str = "*.xye",
    x_col: int = 0,
    y_col: int = 1,
    sigma_col: int | None = 2,
    axis_values: list = None,
    axis_csv: str = "",
    axis_key_column: str = "filename",
    axis_value_column: str = "position_mm",
    axis_label: str = "",
    min_prominence: float = None,
    max_shift: float = None,
    max_gap: int = 0,
    fit_half_width_bins: int = 5,
    max_peaks_per_pattern: int = 300,
    plot_track_limit: int = 60,
    output_dir: str = "",
) -> str:
    """Detect and track diffraction peak candidates through an ordered series.

    Local maxima are selected by prominence, refined by a local Gaussian fit,
    and linked between patterns by one-to-one minimum-distance assignment.
    Outputs are candidate trajectories, not phase identifications. Position
    errors are local-fit covariance estimates and omit calibration, background,
    overlap and model systematics.

    Supply a scan-axis CSV or values when the x axis should represent time or
    sample position. Otherwise numeric filename suffixes are used as frame IDs.
    """
    try:
        import csv as _csv
        import json as _json
        import numpy as _np
        from scipy.optimize import linear_sum_assignment as _assignment
        from scipy.signal import find_peaks as _find_peaks

        if max_gap < 0 or fit_half_width_bins < 2:
            raise ValueError("max_gap must be >=0 and fit_half_width_bins >=2")
        if max_peaks_per_pattern < 1 or plot_track_limit < 1:
            raise ValueError("peak and plot limits must be positive")
        if min_prominence is not None and min_prominence < 0:
            raise ValueError("min_prominence must be non-negative")
        if max_shift is not None and max_shift <= 0:
            raise ValueError("max_shift must be positive when supplied")

        files = _resolve_lineout_series(input_dir, images, pattern)
        axis, axis_name, axis_source = _lineout_axis(
            files, axis_values, axis_csv, axis_key_column,
            axis_value_column, axis_label)
        records = []
        thresholds, bin_widths = [], []

        for frame_index, path in enumerate(files):
            x, y, sigma = _read_lineout_columns(path, x_col, y_col, sigma_col)
            record = {"path": path, "frame_index": frame_index,
                      "axis": axis[frame_index], "peaks": [], "error": None}
            if len(x) < 5:
                record["error"] = "fewer than five numeric profile points"
                records.append(record)
                continue
            if _np.any(_np.diff(x) <= 0):
                record["error"] = "x axis must be strictly increasing"
                records.append(record)
                continue

            bin_widths.append(float(_np.median(_np.diff(x))))
            noise = _robust_profile_noise(y)
            threshold = (float(min_prominence) if min_prominence is not None
                         else max(5.0 * noise, _np.finfo(float).eps))
            indices, properties = _find_peaks(y, prominence=threshold)
            prominences = properties.get("prominences", _np.zeros(len(indices)))
            selected = _np.argsort(prominences)[::-1][:max_peaks_per_pattern]
            for candidate in selected:
                index = int(indices[candidate])
                fit = _fit_local_gaussian(x, y, sigma, index, fit_half_width_bins)
                record["peaks"].append({
                    "pattern_index": frame_index,
                    "frame": _lineout_frame_number(path),
                    "axis": axis[frame_index],
                    "filename": path.name,
                    "bin_index": index,
                    "position": fit["position"],
                    "position_sigma": fit["position_sigma"],
                    "height": fit["height"],
                    "prominence": float(prominences[candidate]),
                    "fit_status": fit["fit_status"],
                    "track_id": None,
                })
            record["peaks"].sort(key=lambda peak: peak["position"])
            thresholds.append(threshold)
            records.append(record)

        if not bin_widths:
            raise ValueError("no usable patterns with a strictly increasing x axis")
        link_radius = (float(max_shift) if max_shift is not None
                       else 5.0 * float(_np.median(bin_widths)))
        tracks = []
        for record in records:
            peaks = record["peaks"]
            active = [track for track in tracks
                      if record["frame_index"] - track["points"][-1]["pattern_index"]
                      <= max_gap + 1]
            if active and peaks:
                raw_cost = _np.asarray([
                    [abs(point["position"] - track["points"][-1]["position"])
                     for point in peaks]
                    for track in active
                ], dtype=float)
                cost = _np.where(raw_cost <= link_radius, raw_cost, link_radius * 1e6)
                rows, cols = _assignment(cost)
                for row, col in zip(rows, cols):
                    if raw_cost[row, col] <= link_radius:
                        track = active[int(row)]
                        point = peaks[int(col)]
                        point["track_id"] = track["track_id"]
                        track["points"].append(point)
            for point in peaks:
                if point["track_id"] is None:
                    track = {"track_id": len(tracks) + 1, "points": [point]}
                    point["track_id"] = track["track_id"]
                    tracks.append(track)

        for track in tracks:
            points = track["points"]
            track["summary"] = {
                "track_id": track["track_id"],
                "observations": len(points),
                "axis_start": points[0]["axis"],
                "axis_end": points[-1]["axis"],
                "position_start": points[0]["position"],
                "position_end": points[-1]["position"],
                "mean_prominence": float(_np.mean([p["prominence"] for p in points])),
            }
        tracks.sort(key=lambda track: (
            -track["summary"]["observations"],
            -track["summary"]["mean_prominence"],
            track["track_id"],
        ))
        if not tracks:
            raise ValueError("no peaks met the prominence threshold")

        if output_dir:
            out = Path(output_dir).expanduser().absolute()
        else:
            base = Path(input_dir).expanduser().absolute() if input_dir else files[0].parent
            out = base / "peak_tracking"
        out.mkdir(parents=True, exist_ok=True)
        csv_path = out / "peak_trajectories.csv"
        columns = ["track_id", "pattern_index", "frame", "axis", "filename",
                   "position", "position_sigma", "height", "prominence", "fit_status"]
        with csv_path.open("w", newline="") as stream:
            writer = _csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            for record in records:
                for point in record["peaks"]:
                    writer.writerow({key: point.get(key) for key in columns})

        plotted = tracks[:plot_track_limit]
        traces = []
        for track in plotted:
            points = sorted(track["points"], key=lambda point: point["pattern_index"])
            traces.append({
                "type": "scattergl", "mode": "lines+markers",
                "name": f"Feature {track['track_id']} ({len(points)} patterns)",
                "x": [point["axis"] for point in points],
                "y": [point["position"] for point in points],
                "customdata": [[point["frame"], point["height"], point["prominence"],
                                point["position_sigma"]] for point in points],
                "connectgaps": False,
                "hovertemplate": (
                    f"{axis_name}: %{{x:.6g}}<br>peak position: %{{y:.6g}}<br>"
                    "frame: %{customdata[0]}<br>height: %{customdata[1]:.5g}<br>"
                    "prominence: %{customdata[2]:.5g}<br>"
                    "fit position σ: %{customdata[3]:.4g}<extra></extra>"),
            })
        plotly = {
            "data": traces,
            "layout": {
                "title": "Unassigned diffraction feature trajectories",
                "xaxis": {"title": axis_name},
                "yaxis": {"title": "Diffraction peak position"},
                "template": "plotly_dark",
            },
        }
        manifest = {
            "tool": "track_diffraction_peak_series",
            "status": "success",
            "input_files": len(files),
            "usable_patterns": sum(record["error"] is None for record in records),
            "patterns_with_candidates": sum(bool(record["peaks"]) for record in records),
            "candidate_peaks": sum(len(record["peaks"]) for record in records),
            "tracks": len(tracks),
            "axis_label": axis_name,
            "axis_source": axis_source,
            "link_radius": link_radius,
            "min_prominence": min_prominence,
            "prominence_threshold_range": (
                [float(min(thresholds)), float(max(thresholds))] if thresholds else None),
            "max_gap": max_gap,
            "fit_method": "local Gaussian weighted by profile sigma when available",
            "position_uncertainty_scope": (
                "local-fit covariance only; excludes calibration, background, overlap "
                "and model systematics"),
            "phase_assignment": "not performed; feature tracks require phase interpretation",
            "unusable_patterns": [
                {"filename": record["path"].name, "reason": record["error"]}
                for record in records if record["error"]
            ],
            "trajectory_csv": str(csv_path),
            "plot_tracks_shown": len(plotted),
        }
        manifest_path = out / "peak_trajectory_manifest.json"
        manifest_path.write_text(_json.dumps(manifest, indent=2))
        return format_result({
            **manifest,
            "title": "Diffraction peak trajectories",
            "tracks_preview": [track["summary"] for track in tracks[:100]],
            "tracks_omitted_from_preview": max(0, len(tracks) - 100),
            "plotly": plotly,
            "manifest": str(manifest_path),
        })
    except Exception as e:
        return format_result({"tool": "track_diffraction_peak_series",
                              "status": "error", "error": str(e)})


def _os_common_prefix(files) -> str:
    """Common filename prefix (before the frame number) for naming outputs."""
    import os as _os, re as _re
    pref = _os.path.commonprefix([_re.sub(r"\d.*$", "", f.stem) for f in files])
    return (pref.rstrip("_") + "_") if pref.strip("_") else ""


@mcp.tool()
async def run_midas_viewer(
    viewer: str,
    data_file: str,
    param_file: str = "",
    extra_args: str = "",
) -> str:
    """Launch a MIDAS viewer/plotting script on a data file.

    GUI viewers (Qt) are launched detached — the window opens and APEXA
    returns immediately without waiting for it to close. Web viewers (Dash)
    are also launched detached; they print a localhost URL to stderr.
    Non-GUI viewers (plot_integrator_peaks, plot_lineout_comparison) run
    to completion and return their output.

    Available viewers:
    - plot_calibrant_results:  Calibration ring fit (*_corr.csv) [Qt GUI]
    - plot_lineout_results:    Qt GUI for 4-column *_lineout.xy from extract_lineouts.py
                               (NOT for 2-col MIDAS integrator lineouts — use plot_lineout_comparison)
    - plot_lineout_comparison: 2-col lineout vs calibrant rings (*_lineout.xy --paramFN params.txt)
                               Works with MIDAS integrator lineouts (2-column format)
    - plot_integrator_peaks:   Peak fitting on caked data (*_caked.hdf.zarr.zip)
    - plot_caked_peaks:        Caked peak-fit viewer (*_caked.hdf.zarr.zip or dir) [Qt GUI]
    - viz_caking:              Dash web viewer for zarr caked data (*_caked.hdf.zarr.zip)
    - live_viewer:             Real-time GPU stream viewer (--lineout lineout.bin; needs extra_args="--nRBins N") [Qt GUI]
    - interactiveFFplotting:   FF-HEDM grain map viewer (directory with Grains.csv) [Dash web app]
    - ff_asym_qt:              Raw 2D diffraction image viewer [Qt GUI]
    - nf_qt:                   NF-HEDM microstructure viewer (.mic file) [Qt GUI]
    - PlotFFNF:                FF+NF overlay viewer (directory) [Qt GUI]
    - plot_phase_id_results:   Phase identification results viewer [Qt GUI]
    - plotGrains3d:            3D grain map from Grains.csv (result folder) → Plotly HTML
    - plotFFSpots3d:           3D diffraction spots from InputAll.csv (result folder) → Plotly HTML
    - plotFFSpots3dGrains:     3D spots colored by grain from SpotMatrix.csv (result folder) → Plotly HTML
    - pfIntensityViewer:       PF-HEDM sinogram/intensity viewer (paramFile) [Dash web app]
    - peak_sigma_statistics:   Peak-width (sigma) statistics over LayerNr_* (results dir)

    Args:
        viewer:     Viewer name (see list above)
        data_file:  Path to the primary input. For plotGrains3d/plotFFSpots3d/
                    plotFFSpots3dGrains/peak_sigma_statistics this is the FF/PF
                    RESULT FOLDER (containing Grains.csv/InputAll.csv/SpotMatrix.csv
                    or LayerNr_* dirs). For pfIntensityViewer it is the parameter file.
        param_file: Secondary input — meaning depends on viewer:
                    - plot_lineout_comparison: path to params.txt (for ring overlay)
                                               OR second lineout .xy file
                    - live_viewer:             path to fit.bin (peak evolution panel)
                    - pfIntensityViewer:       result directory (-resultDir)
                    - peak_sigma_statistics:   path to params.txt (--paramFN)
                    - others: ignored
        extra_args: Extra CLI flags forwarded verbatim (e.g. "--nRBins 2000 --nPeaks 5")

    Returns:
        JSON confirming the viewer was launched and the command used
    """
    try:
        rel_path = _VIEWER_SCRIPTS.get(viewer)
        if not rel_path:
            return format_result({
                "tool": "run_midas_viewer",
                "status": "error",
                "error": f"Unknown viewer: '{viewer}'",
                "available_viewers": list(_VIEWER_SCRIPTS.keys()),
            })

        script_path = MIDAS_ROOT / rel_path
        if not script_path.exists():
            return format_result({
                "tool": "run_midas_viewer",
                "status": "error",
                "error": (
                    f"Viewer script not found: {script_path}\n"
                    f"Make sure MIDAS is up to date: cd $MIDAS_PATH && git pull"
                ),
            })

        data_path = Path(data_file).expanduser().absolute()
        if not data_path.exists():
            return format_result({
                "tool": "run_midas_viewer",
                "status": "error",
                "error": f"Data file/directory not found: {data_path}",
            })

        midas_python = find_midas_python()
        try:
            viewer_args = _build_viewer_cmd(viewer, script_path,
                                            str(data_path), param_file, extra_args)
        except ValueError as exc:
            return format_result({"tool": "run_midas_viewer", "status": "error",
                                  "nothing_was_run": True, "viewer": viewer,
                                  "error": str(exc)})
        cmd = [midas_python] + viewer_args
        env = get_midas_env()

        print(f"  Launching viewer: {viewer} → {data_path.name}", file=sys.stderr)
        print(f"  Command: {' '.join(cmd)}", file=sys.stderr)

        is_gui = viewer in _GUI_VIEWERS
        is_web = viewer in _WEB_VIEWERS

        if is_gui or is_web:
            # Detach — open the window and return immediately.
            # Do NOT use capture_output or wait() — that blocks until the GUI closes.
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,   # detach from APEXA's process group
            )
            return format_result({
                "tool": "run_midas_viewer",
                "status": "launched",
                "viewer": viewer,
                "data_file": str(data_path),
                "command": " ".join(cmd),
                "pid": proc.pid,
                "message": (
                    f"{'Web app' if is_web else 'GUI window'} launched "
                    f"(PID {proc.pid}). "
                    + ("Check your browser for the Dash URL (usually http://127.0.0.1:8050)."
                       if is_web else
                       "The window should appear on your display shortly.")
                ),
            })

        else:
            # Non-GUI: run to completion (plot_integrator_peaks, plot_lineout_comparison,
            # live_viewer non-interactive, and the Plotly HTML 3D viewers).
            # HTML viewers (plotGrains3d/...) write their .html into CWD, so run
            # them inside the result folder and report the generated files.
            is_html = viewer in _HTML_VIEWERS
            run_cwd = str(data_path if data_path.is_dir() else data_path.parent) \
                      if is_html else None
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=300, env=env,
                cwd=run_cwd,
            )
            payload = {
                "tool": "run_midas_viewer",
                "status": "success" if result.returncode == 0 else "error",
                "viewer": viewer,
                "data_file": str(data_path),
                "command": " ".join(cmd),
                "return_code": result.returncode,
                "stdout": result.stdout[-1000:] if result.stdout else "",
                "stderr": result.stderr[-500:] if result.stderr else "",
            }
            if is_html and result.returncode == 0 and run_cwd:
                html_files = sorted(
                    str(p) for p in Path(run_cwd).glob("*.html")
                )
                payload["html_files"] = html_files
                payload["message"] = (
                    f"Generated {len(html_files)} interactive Plotly HTML file(s) "
                    f"in {run_cwd}. Open them in a browser."
                )
            return format_result(payload)

    except subprocess.TimeoutExpired:
        return format_result({
            "tool": "run_midas_viewer",
            "status": "error",
            "error": "Viewer timed out after 300s (non-GUI mode only).",
        })
    except Exception as e:
        return format_result({
            "tool": "run_midas_viewer",
            "status": "error",
            "error": str(e),
            "traceback": traceback.format_exc(),
        })


@mcp.tool()
async def classify_diffraction_pattern(
    image_file: str,
    param_file: str,
    out_dir: str,
    phases: str = "",
    dark_file: str = "",
    skip_frame: int = 0,
    frame_count: int = 1,
    eta_bin_deg: float = 0.25,
    beam_h_um: float = 0.0,
    beam_v_um: float = 0.0,
    thickness_um: float = 0.0,
    omega_range_deg: float = 0.0,
    acceptance_deg: float = -1.0,
    sample_width_um: float = 0.0,
    dark_location: str = "auto",
    ignore_detector_position: bool = False,
    mask_file: str = "",
) -> str:
    """Classify one CALIBRATED 2-D diffraction image: what analysis does it need?

    J. Almer's decision tree: below threshold (stop) / amorphous (PDF) /
    crystalline -> phases from d-spacings -> per phase and per ring, spotty
    (grain-resolved HEDM) vs smooth (powder/Rietveld) vs textured. For a spotty
    ring with beam size and thickness given, a rough grain size from Poisson spot
    counting -- only where spots are resolved (the ring returns to background
    between them); overlapped rings say so instead of giving a number. Rings are located with
    MIDAS's forward geometry from the calibrated parameter file (tilts,
    distortion, ImTransOpt); without MIDAS it falls back to beam-centre +
    distance geometry and says so. Thresholds are provisional (returned).

    Args:
        image_file: frame file (.ge*, .tif, .h5; .bz2 is decompressed into out_dir/_input).
        param_file: CALIBRATED MIDAS parameter file (refined geometry).
        out_dir: new analysis folder (not the raw-data tree); gets
            pattern_classification.json/.npz. Run generate_run_report on it for figures.
        phases: candidate phases 'name:spacegroup:lattice', ';'-separated, e.g.
            'Ni:225:3.524' or 'Ti:194:2.95,4.686'. Empty: d-spacings only.
        dark_file: one separate dark file to subtract from every image.
        dark_location: dark stored INSIDE each image file (HDF5 dataset, e.g.
            exchange/data_dark on Varex), so every file uses its own. "auto"
            (default) uses exchange/data_dark or exchange/dark when present and
            not blank; when it is blank or missing, the mean of the nearest
            separate dark files in the same folder (<prefix>_dark_before_<n>,
            <prefix>_dark_after_<n>, ...); the result's "dark" says which.
            "none" turns it off. Ignored when dark_file is given.
        skip_frame, frame_count: frames to average (default one frame; 0 = all
            after skip). Averaging frames of a rotation series smooths grain spots
            into rings and biases the call toward 'smooth': for a rotation series
            keep frame_count small and set omega_range_deg = frame_count x OmegaStep.
            Only the frames used are decompressed from a .bz2.
        eta_bin_deg: azimuthal bin (adaptively widened to ~60 pixels per bin).
        beam_h_um, beam_v_um, thickness_um: illuminated volume for the grain estimate.
        sample_width_um: sample width across the beam (0 = beam inside the sample);
            a beam wider than the sample illuminates only the sample's width.
        omega_range_deg: rotation covered by the averaged frames (0 = still frame).
        acceptance_deg: angular acceptance (divergence + mosaic + energy spread) if
            measured; -1 = unknown (not guessed: still frames then give no grain
            size, rotations give a lower bound).
        mask_file: MIDAS mask TIFF (1 = masked, image orientation as the calibration
            wrote it), e.g. the calibration's calibration_mask.tif. Pass it here;
            do NOT copy the parameter file to add a MaskFile line -- a copy loses
            the ImTransOpt recorded beside the original. Empty: the parameter
            file's MaskFile line if any.
        ignore_detector_position: the image's detector stage position (HDF5
            DetX/DetY/DetZ) is compared with the calibration image's (named in
            APEXA_calibration.json beside param_file); a moved detector (another
            distance, or shifted sideways for PDF) is REFUSED because the
            calibration does not hold there -- calibrate at that position. True
            runs anyway (only when the motor reading is known to be wrong).

    Comparing several files: present all of them in ONE table (file, ring, class,
    spots, grain size or the reason there is none) from these results.
    """
    try:
        import apexa_pattern_classify as PC
        from apexa_calib_plates import run_geometry
        od = Path(out_dir).expanduser()
        _blocked = _guard_output_dir("classify_diffraction_pattern", od)
        if _blocked:
            return _blocked
        if mask_file and not Path(mask_file).expanduser().is_file():
            return format_result({"tool": "classify_diffraction_pattern", "status": "error",
                                  "nothing_was_run": True, "error": f"mask_file not found: {mask_file}"})
        for f, label in ((image_file, "image_file"), (param_file, "param_file")):
            if not Path(f).expanduser().is_file():
                return format_result({"tool": "classify_diffraction_pattern", "status": "error",
                                      "nothing_was_run": True, "error": f"{label} not found: {f}"})
        res = await asyncio.to_thread(
            PC.run_on_file, str(Path(image_file).expanduser()), str(Path(param_file).expanduser()),
            str(od), phases=phases, dark_file=dark_file, dark_location=dark_location or "auto",
            skip_frame=int(skip_frame),
            frame_count=int(frame_count), eta_bin_deg=float(eta_bin_deg),
            beam_um=(float(beam_h_um), float(beam_v_um)), thickness_um=float(thickness_um),
            omega_range_deg=float(omega_range_deg),
            acceptance_deg=float(acceptance_deg) if float(acceptance_deg) >= 0 else None,
            sample_width_um=float(sample_width_um) or None,
            geometry_runner=run_geometry, ignore_detector_position=bool(ignore_detector_position),
            mask_file=str(Path(mask_file).expanduser()) if mask_file else "")
        if res.get("status") == "error":
            return format_result({"tool": "classify_diffraction_pattern", **res})
        brief = {k: res.get(k) for k in ("category", "recommendation", "geometry", "outputs",
                                          "frames", "wavelength_A", "detector_position",
                                          "mask", "transform_source", "findings")}
        brief["phases"] = [{"name": p["name"], "class": p["class"],
                            "matched_rings": p.get("matched_rings"),
                            "grain_diameter_um_median": p.get("grain_diameter_um_median"),
                            "rings": [{**{k: r.get(k) for k in ("hkl", "class", "cv", "median_over_mean",
                                                                 "lowfreq_fraction", "n_spots", "coverage",
                                                                 "spot_counting", "spot_counting_borderline",
                                                                 "n_spots_corrected",
                                                                 "grain_estimate_unavailable")},
                                       "grain_estimate": {k: r["grain_estimate"].get(k) for k in
                                                          ("grain_diameter_um", "diameter_is_lower_bound",
                                                           "window_deg", "assumption", "caution")}
                                       if r.get("grain_estimate") else None}
                                      for r in p.get("rings", [])]}
                           for p in res.get("phases", [])]
        brief["sharp_peaks_d_A"] = [round(p["d_A"], 4) for p in res.get("peaks", [])][:40]
        brief["unassigned_peaks"] = len(res.get("unassigned_peaks", []))
        brief["thresholds"] = res.get("thresholds")
        return format_result({"tool": "classify_diffraction_pattern", "status": "success", **brief,
                              "note": "Run generate_run_report on out_dir for the figures "
                                      "(raw frame, cake, radial profile, per-ring azimuthal profiles)."})
    except Exception as e:
        return format_result({"tool": "classify_diffraction_pattern", "status": "error",
                              "error": f"{type(e).__name__}: {e}"})


@mcp.tool()
async def estimate_phase_fractions(
    image_files: str,
    param_file: str,
    out_dir: str,
    phases: str,
    dark_file: str = "",
    skip_frame: int = 0,
    frame_count: int = 1,
    dark_location: str = "auto",
    ignore_detector_position: bool = False,
    mask_file: str = "",
    lattice_tolerance: float = 0.005,
    texture_two_theta: str = "",
    texture_half_width_deg: float = 0.05,
) -> str:
    """Phase VOLUME FRACTIONS from the integrated intensity of every Debye ring, for
    one or many calibrated frames (each sample's frame) in ONE call.

    Direct comparison method: a ring's power is K * v_phase * R_hkl, with
    R_hkl = sum|F|^2 / V_cell^2 * (1 + cos^2 2theta) / (2 sin theta) computed from the
    structure (gemmi; multiplicity and Debye-Waller included). Every ring of every
    phase is measured at its predicted radius, including faint precipitate rings
    (nitrides, carbides, ...) that the peak search would miss; overlapping rings of
    different phases are fitted jointly. Each ring gets its own estimate, so the
    output shows whether a phase's rings agree. A ring's error bar comes from its
    intensity scatter around the ring (16 sectors), so graininess and texture widen
    it; a phase whose rings disagree beyond that is flagged. TEXTURE is measured on
    every ring from its 5-degree azimuthal profile: texture (broad maxima, equal at
    eta and eta+180) is told apart from graininess (random narrow spots); each phase
    gets a texture class and the eta of its maxima, and rings of different phases
    with the same texture pattern are flagged as a possible misassignment. Each
    phase also gets I1/I2 ring ratios against the random-powder ratio, and each file
    an I-vs-azimuth figure (one panel per phase; PDF/PNG/SVG) plus its CSV. A phase not detected
    gets a 3-sigma upper limit on its volume fraction. Weight fractions from the
    densities. Not corrected: texture, microabsorption, extinction (stated).

    Args:
        image_files: one file, a comma-separated list, or a glob ('/data/x/*.h5').
        param_file: CALIBRATED MIDAS parameter file (refined geometry, wavelength).
        out_dir: new analysis folder; gets <file>/phase_fractions.json per frame and
            phase_fractions.csv (one row per file and phase).
        phases: ';'-separated phases WITH atoms (the structure sets the intensities):
            'name=/path/file.cif' or 'name:spacegroup:lattice:El x y z [Biso], ...',
            e.g. 'Ni:225:3.524:Ni 0 0 0 0.4;TiN:225:4.24:Ti 0 0 0, N 0.5 0.5 0.5'.
            Ask the user for the candidate phases (matrix and precipitates) and their
            CIFs; never invent atom positions.
        dark_file: one separate dark file to subtract from every image.
        dark_location: dark stored INSIDE each image file (HDF5 dataset, e.g.
            exchange/data_dark on Varex), so every file uses its own. "auto"
            (default) uses exchange/data_dark or exchange/dark when present and
            not blank; when it is blank or missing, the mean of the nearest
            separate dark files in the same folder (<prefix>_dark_before_<n>,
            <prefix>_dark_after_<n>, ...); the result's "dark" says which.
            "none" turns it off. Ignored when dark_file is given.
        skip_frame, frame_count: frames averaged per file (0 = all after skip).
        mask_file: MIDAS mask TIFF (1 = masked, image orientation as the calibration
            wrote it), e.g. the calibration's calibration_mask.tif. Pass it here;
            do NOT copy the parameter file to add a MaskFile line -- a copy loses
            the ImTransOpt recorded beside the original. Empty: the parameter
            file's MaskFile line if any.
        texture_two_theta: 2theta values (deg, e.g. "5.71, 8.08, 9.90") at which to
            measure texture in a band the user chooses: 2theta +/- texture_half_width_deg,
            NOT moved to a peak, so every peak inside (nearby rings, spots slightly off
            the ring) is counted. Integrated intensity in 1-degree azimuth bins,
            I1/I2/TI as for the per-phase texture. Writes texture_selected.{png,pdf,svg,
            csv} + texture_selected_1deg_bins.csv; shown first in the report.
        texture_half_width_deg: half-width of each chosen band in 2theta (deg).
            Default 0.05 (about 6 detector pixels at 1 m, 150 um pixels).
        lattice_tolerance: how far (fraction) one phase's ring positions may move
            from the common scale (sample-detector distance), which is fitted on the
            best-aligned phase. Default 0.005. Wider lets a dense minor-phase pattern
            slide onto the matrix rings; widen only for a known solid solution
            (e.g. (Nb,V)C).
        ignore_detector_position: the image's detector stage position (HDF5
            DetX/DetY/DetZ) is compared with the calibration image's (named in
            APEXA_calibration.json beside param_file); a moved detector (another
            distance, or shifted sideways for PDF) is REFUSED because the
            calibration does not hold there -- calibrate at that position. True
            runs anyway (only when the motor reading is known to be wrong).
    """
    try:
        import glob as _glob
        import apexa_phase_fractions as PF
        from apexa_calib_plates import run_geometry
        from apexa_pattern_classify import NO_TRANSFORM_WARNING as PC_NO_TRANSFORM
        od = Path(out_dir).expanduser()
        _blocked = _guard_output_dir("estimate_phase_fractions", od)
        if _blocked:
            return _blocked
        if mask_file and not Path(mask_file).expanduser().is_file():
            return format_result({"tool": "estimate_phase_fractions", "status": "error",
                                  "nothing_was_run": True, "error": f"mask_file not found: {mask_file}"})
        files: List[str] = []
        for item in [x.strip() for x in image_files.split(",") if x.strip()]:
            item = str(Path(item).expanduser())
            files.extend(sorted(_glob.glob(item)) if any(c in item for c in "*?[") else [item])
        missing = [f for f in files if not Path(f).is_file()]
        if not files or missing or not Path(param_file).expanduser().is_file():
            return format_result({"tool": "estimate_phase_fractions", "status": "error",
                                  "nothing_was_run": True,
                                  "error": ("no image files matched" if not files else
                                            f"not found: {missing[:5]}" if missing else
                                            f"param_file not found: {param_file}")})
        try:
            parsed = PF.parse_phases(phases)
        except ValueError as e:
            return format_result({"tool": "estimate_phase_fractions", "status": "error",
                                  "nothing_was_run": True, "error": str(e)})
        for p in parsed:
            if p.get("cif") and not Path(p["cif"]).expanduser().is_file():
                return format_result({"tool": "estimate_phase_fractions", "status": "error",
                                      "nothing_was_run": True, "error": f"CIF not found: {p['cif']}"})
        try:
            import gemmi  # noqa: F401
        except ImportError:
            return format_result({"tool": "estimate_phase_fractions", "status": "error",
                                  "nothing_was_run": True,
                                  "error": "gemmi is not installed in APEXA's environment "
                                           "(structure factors); install it with uv"})
        res = await asyncio.to_thread(
            PF.run_on_files, files, str(Path(param_file).expanduser()), str(od),
            phases=phases, dark_file=dark_file, dark_location=dark_location or "auto",
            skip_frame=int(skip_frame),
            frame_count=int(frame_count), geometry_runner=run_geometry,
            ignore_detector_position=bool(ignore_detector_position),
            mask_file=str(Path(mask_file).expanduser()) if mask_file else "",
            lattice_tolerance=float(lattice_tolerance),
            texture_two_theta=texture_two_theta or "",
            texture_half_width_deg=float(texture_half_width_deg))
        out_files = []
        for r in res["files"]:
            if r.get("status") == "error":
                out_files.append({"file": r["image_file"], "status": "error", "error": r["error"],
                                  **({"nothing_was_run": True} if r.get("nothing_was_run") else {})})
                continue
            out_files.append({
                "file": r["image_file"], "geometry": r.get("geometry"), "dark": r.get("dark"),
                "detector_position": {k: (r.get("detector_position") or {}).get(k)
                                      for k in ("status", "message")},
                "mask": r.get("mask"), "transform_source": r.get("transform_source"),
                "fit_chi2_reduced": r.get("fit_chi2_reduced"), "fit_rwp": r.get("fit_rwp"),
                "findings": r.get("findings"),
                "azimuthal_profiles": r.get("azimuthal_outputs"),
                "whole_pattern_fit": r.get("fit_outputs"),
                "ring_comparison_figure": r.get("ring_comparison_outputs"),
                "texture_figure": {k: v for k, v in (r.get("texture_outputs") or {}).items() if k != "rings"},
                "texture_rings": (r.get("texture_outputs") or {}).get("rings"),
                "texture_selected_figure": {k: v for k, v in (r.get("texture_selected_outputs") or {}).items()
                                            if k not in ("rings",)},
                "texture_selected": (r.get("texture_selected_outputs") or {}).get("rings"),
                "ring_clusters_figure": r.get("ring_cluster_outputs"),
                "ring_clusters": [{"strongest": c["strongest"], "others": c["others"]}
                                  for c in (r.get("ring_clusters") or [])[:10]],
                "phase_ids": r.get("phase_ids"),
                "texture_pattern_matches_across_phases": [
                    pr for pr in (r.get("texture_correlations") or [])
                    if not pr["same_phase"] and pr["corr"] >= 0.8],
                "phases": [{k: p.get(k) for k in (
                    "name", "phase_id", "significance_at_entry", "chi2_gain_at_entry", "texture_index", "volume_fraction", "volume_fraction_sigma", "weight_fraction",
                    "detected", "volume_fraction_upper_3sigma", "rings_measured_alone",
                    "rings_shared", "ring_agreement_chi2_reduced", "ring_spread_relative",
                    "debye_waller")} | {
                    "texture": (p.get("texture") or {}).get("summary"),
                    "texture_detail": (p.get("texture") or {}).get("detail"),
                    "ring_comparison": [{k: (round(v, 4) if isinstance(v, float) else v)
                                         for k, v in c.items() if k != "_ring"}
                                        for c in p.get("ring_comparison") or []],
                    "ring_ratios": [{k: (round(v, 4) if isinstance(v, float) else v)
                                     for k, v in rr.items()} for rr in p.get("ring_ratios") or []],
                    "per_ring": [
                        {"hkl": x["hkl"], "two_theta_deg": round(x["two_theta_deg"], 3),
                         "k_v": x["k_v"], "k_v_sigma": x["k_v_sigma"],
                         "significance": round(x["significance"], 1),
                         "texture": x.get("texture_class"),
                         "maxima_eta_deg": x.get("maxima_eta_deg")} for x in p["per_ring"]]}
                    for p in r.get("phases", [])]})
        n_err = sum(1 for f in out_files if f.get("status") == "error")
        no_trans = [f["file"] for f in out_files if f.get("transform_source") == "none found"]
        return format_result({"tool": "estimate_phase_fractions",
                              "status": ("success" if not (n_err or no_trans) else
                                         "warning" if n_err < len(out_files) else "error"),
                              **({"warning": "NO IMAGE TRANSFORM FOUND for " + ", ".join(
                                  Path(f).name for f in no_trans) + ": " + PC_NO_TRANSFORM}
                                 if no_trans else {}),
                              "files": out_files, "table": res.get("table"),
                              "report": res.get("report"),
                              "summary_heatmap": res.get("summary_heatmap"),
                              "assumptions": (res["files"][0].get("assumptions") if res["files"] else None),
                              "note": "Present one table: file x phase (volume fraction +/- sigma, or "
                                      "the upper limit when not detected) and its texture class, "
                                      "then each phase's per-ring k_v to show whether its rings "
                                      "agree, and its I1/I2 ring ratios against the random-powder "
                                      "ratio (1 = random). A textured phase's fraction from a still "
                                      "frame is only as good as its modulation: say so. Compare "
                                      "each phase's ring_comparison (main/medium/faint ring "
                                      "fractions) and give the report path."})
    except Exception as e:
        return format_result({"tool": "estimate_phase_fractions", "status": "error",
                              "error": f"{type(e).__name__}: {e}"})


@mcp.tool()
async def plan_diffraction_measurement(
    space_group: int,
    lattice: str,
    wavelength_A: float,
    lsd_um: float,
    px_um: float,
    grain_diameter_um: float,
    beam_h_um: float,
    beam_v_um: float,
    thickness_um: float,
    sample_width_um: float = 0.0,
    omega_step_deg: float = 0.1,
    acceptance_deg: float = -1.0,
    spot_px: float = 0.0,
    spot_omega_deg: float = 0.0,
    min_beam_h_um: float = 0.0,
    min_beam_v_um: float = 0.0,
    r_max_px: float = 1024.0,
    target_isolated: float = 0.9,
) -> str:
    """Before measuring: will this sample's spots be resolvable, ring by ring, and
    what should be measured -- grain-resolved (FF-HEDM), with a smaller beam, or powder?

    Ring crowding scales with multiplicity x cos(theta) / ring radius, so rings
    saturate in a definite order (for FCC, 311 before 111/220, 200 last). Returns per
    ring the expected spots (still/summed image and FF rotation series), the fraction
    of spots free of neighbours, the largest grain count that keeps target_isolated of
    them free, and a recommendation with the beam size that would work. Spot counts use
    n = N m cos(theta)/2 (a + 2 rotation/pi), checked against MIDAS's forward model.
    Inputs not given (spot sizes, acceptance, smallest beam) are listed as assumptions.

    Args:
        lattice: 'a' or 'a,b,c,alpha,beta,gamma'.
        grain_diameter_um: expected grain size (e.g. from classify_diffraction_pattern
            on a small beam, or from an earlier FF reconstruction).
        sample_width_um: sample width across the beam (0 = beam inside the sample).
        acceptance_deg: angular acceptance if measured (-1 = unknown).
        spot_px / spot_omega_deg: spot size on the detector / in rotation (0 = derived,
            listed as an assumption). A measured radial peak width is the best spot_px.
        min_beam_h_um / min_beam_v_um: smallest beam the station can make (0 = unknown).
        target_isolated: fraction of spots that must be free of neighbours.
    """
    try:
        import apexa_diffraction_limits as DL
        lat = [float(x) for x in str(lattice).replace(";", ",").split(",") if x.strip()]
        res = await asyncio.to_thread(
            DL.advise, space_group=int(space_group), lattice=lat, wavelength_A=float(wavelength_A),
            lsd_um=float(lsd_um), px_um=float(px_um), grain_diameter_um=float(grain_diameter_um),
            beam_h_um=float(beam_h_um), beam_v_um=float(beam_v_um), thickness_um=float(thickness_um),
            sample_width_um=float(sample_width_um) or None, omega_step_deg=float(omega_step_deg),
            acceptance_deg=float(acceptance_deg) if float(acceptance_deg) >= 0 else None,
            spot_px=float(spot_px) or None, spot_omega_deg=float(spot_omega_deg) or None,
            min_beam_h_um=float(min_beam_h_um) or None, min_beam_v_um=float(min_beam_v_um) or None,
            r_max_px=float(r_max_px), target_isolated=float(target_isolated))
        return format_result({"tool": "plan_diffraction_measurement", "status": "success", **res})
    except Exception as e:
        return format_result({"tool": "plan_diffraction_measurement", "status": "error",
                              "error": f"{type(e).__name__}: {e}"})


@mcp.tool()
async def validate_spot_counts(
    classification_json: str,
    grains_csv: str,
    out_dir: str,
    phase: str = "",
    beam_y_um: float = 0.0,
    beam_z_um: str = "",
    omega_start_deg: str = "",
    n_windows: int = 36,
    acceptance_deg: str = "",
    spot_px: float = 0.0,
) -> str:
    """Check a classify_diffraction_pattern result against a grain map of the same
    sample, with MIDAS's forward model (midas-diffract).

    The grain map (FF/NF-HEDM Grains.csv) is cut to the beam footprint and forward-
    modelled; spots in the exposure window are merged at the measured spot width and
    counted per ring, like the classifier. The angular acceptance (unknown to the
    classifier) is fitted per ring; agreement between rings tests the model, and the
    fitted value can then be passed as acceptance_deg to the classifier. More measured
    spots than the map can produce is reported with its candidate causes. Overlapped
    rings are not compared. Beam size and rotation are read from the classification.

    Args:
        classification_json: pattern_classification.json from classify_diffraction_pattern.
        grains_csv: Grains.csv of the same sample (orientation matrix, X Y Z, GrainRadius).
        out_dir: new analysis folder for the job, the forward counts and the comparison.
        phase: phase name in the classification (default: the first with a lattice).
        beam_y_um: horizontal beam centre from the rotation axis, grain-map units (default 0).
        beam_z_um: beam height in grain-map coordinates; empty = unknown, then the
            prediction is averaged over beam centres across the map's z extent.
        omega_start_deg: rotation angle at the start of the exposure; empty = unknown,
            then the prediction is the spread over n_windows positions.
        acceptance_deg: comma-separated grid to fit over (default 0 ... 2 deg).
        spot_px: spot width for merging, only for rings without a measured azimuthal spot
            width (0 = median measured radial peak width). Normally each ring is merged
            at the classifier's own measured azimuthal width + one bin.
    """
    try:
        import apexa_forward_validation as FVAL
        od = Path(out_dir).expanduser()
        _blocked = _guard_output_dir("validate_spot_counts", od)
        if _blocked:
            return _blocked
        for f, label in ((classification_json, "classification_json"), (grains_csv, "grains_csv")):
            if not Path(f).expanduser().is_file():
                return format_result({"tool": "validate_spot_counts", "status": "error",
                                      "nothing_was_run": True, "error": f"{label} not found: {f}"})
        grid = ([float(x) for x in acceptance_deg.split(",") if x.strip()]
                if acceptance_deg.strip() else list(FVAL.DEFAULT_ACCEPTANCE))
        w0 = float(omega_start_deg) if str(omega_start_deg).strip() else None
        res = await asyncio.to_thread(
            FVAL.validate, str(Path(classification_json).expanduser()),
            str(Path(grains_csv).expanduser()), str(od), phase=phase,
            beam_y_um=float(beam_y_um),
            beam_z_um=float(beam_z_um) if str(beam_z_um).strip() else None, omega_start_deg=w0,
            n_windows=int(n_windows), acceptance_deg=grid, spot_px=float(spot_px) or None)
        return format_result({"tool": "validate_spot_counts", **res})
    except Exception as e:
        return format_result({"tool": "validate_spot_counts", "status": "error",
                              "error": f"{type(e).__name__}: {e}"})


@mcp.tool()
async def generate_run_report(run_dir: str, out: str = "", esaf_file: str = "",
                              logbook: str = "", logbook_host: str = "",
                              logbook_entries: int = 8, title: str = "",
                              open_it: bool = False, esaf_id: str = "",
                              esaf_host: str = "") -> str:
    """Write ONE self-contained HTML report for a finished run, for a human to glance at.

    Use this after a calibration, an integration series, or any run that left a
    manifest, when the user wants to SEE how it went, share it, or decide what to
    do next. The file embeds every figure, references nothing external, and opens
    in any browser on an air-gapped machine.

    It leads with a verdict, then shows what the verdict does NOT cover. That is
    the point: a calibration that stopped on a search bound reports the same
    residual as one that converged, so the acceptance number cannot separate them
    — but the parameter-rail plate shows it at a glance. Each problem it finds
    carries the specific lever to fix it.

    Args:
        run_dir: Directory holding the run's manifest (APEXA_calibration.json,
                 APEXA_integration_series.json, ...). Also where the report is
                 written unless `out` says otherwise.
        out: Output .html path or directory. Default: inside run_dir, named
             <esaf>_<sample>_<stage>_<scans>_<timestamp>.html.
        esaf_file: Exported ESAF (.json/.csv/.txt/.pdf/.docx) for the report
             header. Default: searched for at and above run_dir.
        esaf_id: ESAF number. Reads the live record from the APS Data
             Management service (dm-get-esaf on the beamline DM host) instead
             of a file. Ask the user for it; never guess one.
        esaf_host: Host with the DM install for esaf_id. Default
             $APEXA_ESAF_HOST, else the host that owns run_dir.
        logbook: Logbook path, "host:/path", or URL. Default $APEXA_LOGBOOK.
        logbook_host: Remote host for the logbook, if not inline.
        logbook_entries: How many recent logbook entries to embed verbatim.
        title: Override the report title (default: the ESAF title).
        open_it: Also open it in the desktop browser.

    Returns:
        JSON with `report` (path), verdict, findings/action counts, and the
        plates drawn. Cite the returned path; do not construct one.
    """
    try:
        import apexa_report as R
        from apexa_experiment import FileESAFSource, report_filename, unique_path, slug
        from apexa_lib import read_manifest

        rp = Path(run_dir).expanduser().resolve()
        if not rp.exists():
            return format_result({"error": f"run_dir does not exist: {rp}"})

        manifest = None
        try:
            manifest = read_manifest(str(rp))
        except Exception:
            manifest = None
        if not manifest:
            # No manifest is not a failure: a directory listing still beats
            # nothing, and refusing here would make the tool useless exactly
            # when the user is trying to work out what went wrong.
            files = sorted(x.name for x in rp.iterdir())[:40] if rp.is_dir() else []
            manifest = {"tool": "", "status": "", "message":
                        f"No APEXA manifest found in {rp}. "
                        f"{len(files)} file(s) present.", "files": files}

        esaf_note = None
        if str(esaf_id).strip():
            from apexa_experiment import DmESAFSource
            _dm = DmESAFSource(esaf_id, host=esaf_host)
            esaf = _dm.fetch(rp)
            esaf_note = _dm.last_error
        else:
            esaf = FileESAFSource().get(rp, esaf_file or None)

        lb = None
        try:
            from apexa_logbook import resolve_logbook_source
            src = resolve_logbook_source(logbook, host=logbook_host)
            if src is not None:
                lb = src.read(n_entries=int(logbook_entries))
        except Exception:
            lb = None   # a missing logbook never blocks the report

        ledger = []
        # A calibration report runs MIDAS forward geometry in a subprocess (the
        # ring overlay), so keep it off the event loop.
        spec = await asyncio.to_thread(
            R.build_report, manifest, esaf=esaf, logbook=lb,
            ledger_entries=ledger,
            source_path=str(manifest.get("outcome_manifest") or rp),
            run_dir=str(rp))
        if title:
            spec.title = title

        op = Path(out).expanduser() if out else None
        if op and op.suffix.lower() in (".html", ".htm"):
            op.parent.mkdir(parents=True, exist_ok=True)
            out_path = op
        else:
            dest = op if op else rp
            dest.mkdir(parents=True, exist_ok=True)
            base = report_filename(
                esaf,
                sample=slug(Path(str(manifest.get("image_file", ""))).stem, 24) or None,
                stage=R._STAGE_FOR_TOOL.get(str(manifest.get("tool", "")), "run"),
            )
            out_path = unique_path(dest, base)

        _announce_output("generate_run_report", out_path, verdict=spec.verdict)
        out_path.write_text(R.render_html(spec), encoding="utf-8")

        opened = None
        if open_it:
            try:
                import subprocess as _sp, sys as _sys
                if _sys.platform == "darwin":
                    _sp.Popen(["open", str(out_path)])
                elif _sys.platform.startswith("win"):
                    os.startfile(str(out_path))  # type: ignore[attr-defined]
                else:
                    _sp.Popen(["xdg-open", str(out_path)])
                opened = str(out_path)
            except Exception:
                opened = None

        # Every report must carry figures (raw snapshots, intermediate checks,
        # final maps). A text-only report is flagged, not passed off as complete.
        no_figs = not spec.plates
        return format_result({
            "tool": "generate_run_report",
            "status": "warning" if no_figs else "success",
            "figures": len(spec.plates),
            **({"warning": ("The report has NO figures: no plate provider recognised this "
                            "run's files. Do not present it as a full report; point "
                            "generate_run_report at the run folder that holds the outputs "
                            "(e.g. the NF result folder with LayerNr_*/*.mic.map), or say "
                            "which workflow's plates are missing.")} if no_figs else {}),
            "report": str(out_path),
            "size_bytes": out_path.stat().st_size,
            "verdict": spec.verdict, "verdict_note": spec.verdict_note,
            "plates": [p.key for p in spec.plates],
            "n_findings": len(spec.findings),
            "actions": [a.label for a in spec.actions],
            "esaf": esaf.to_dict() if esaf else None,
            **({"esaf_note": esaf_note + " The report was written without an ESAF "
                             "header; do not fill one in from memory."} if esaf_note else {}),
            # The spec as well as the path: the written file is the deliverable,
            # but a UI cannot open a path, and shipping the spec means the live
            # view needs no file-serving endpoint (there is none today, and
            # adding one would need the path sandboxing web_server lacks).
            "report_spec": spec.to_dict(),
            "logbook_entries": len(spec.logbook.get("entries", [])) if spec.logbook else 0,
            "opened": opened,
            "note": ("Self-contained HTML — every figure is embedded, nothing is "
                     "fetched. Cite this path; do not construct a different one."),
        })
    except Exception as e:
        return format_result({"error": f"generate_run_report failed: "
                                       f"{type(e).__name__}: {e}"})


def _ff_report_runtime(report_script: Path) -> tuple:
    """Interpreter and provenance for utils/midas_ff_report.py.

    The script lives only in a MIDAS clone, but imports pip MIDAS packages:
    midas_plotting (IPF colours; the old formula was not an IPF, fixed upstream
    2026-10-15) and midas_stress. Run under the conda interpreter
    find_midas_python() returns (midas_202411 on copland), those were missing or
    older than the midas-pipeline that wrote the run. Prefer the native pip env
    (APEXA_MIDAS_BIN) when it can run the script, and record which script copy
    and interpreter produced the report."""
    info: Dict[str, Any] = {}

    def probe(py: str) -> Optional[Dict[str, bool]]:
        code = ("import importlib.util as u, numpy, matplotlib; "
                "print(int(bool(u.find_spec('midas_plotting'))), "
                "int(bool(u.find_spec('midas_stress'))))")
        try:
            r = subprocess.run([py, "-c", code], capture_output=True, text=True,
                               timeout=60, env=get_midas_env())
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode != 0:
            return None
        try:
            a, b = r.stdout.split()[:2]
            return {"midas_plotting": a == "1", "midas_stress": b == "1"}
        except ValueError:
            return None

    py, caps = None, None
    pinned = os.environ.get("APEXA_MIDAS_BIN", "").strip()
    if pinned:
        for name in ("python", "python3"):
            cand = Path(pinned).expanduser() / name
            if cand.is_file():
                caps = probe(str(cand))
                if caps is not None:
                    py, info["interpreter_source"] = str(cand), "APEXA_MIDAS_BIN"
                    break
    if py is None:
        py = find_midas_python()
        info["interpreter_source"] = "find_midas_python"
        caps = probe(py) or {}
    info["interpreter"] = py
    info.update({k: bool(v) for k, v in (caps or {}).items()})
    try:
        r = subprocess.run(["git", "-C", str(report_script.parent.parent), "log", "-1",
                            "--format=%h %ad", "--date=short", "--",
                            "utils/midas_ff_report.py"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            info["script_version"] = r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    missing = [k for k in ("midas_plotting", "midas_stress") if not info.get(k)]
    if missing:
        info["warning"] = (f"The report ran without {', '.join(missing)} in {py}; panels that "
                           "need them (IPF colours, stress) may be missing or use older "
                           "formulas. Set APEXA_MIDAS_BIN to the native MIDAS env.")
    return py, info


@mcp.tool()
async def generate_ff_reconstruction_report(
    run_dir: str,
    material: str = "",
    title: str = "",
    out: str = "report.html",
    c11: float = 0.0,
    c12: float = 0.0,
    beam_height: float = 0.0,
    figdir: str = "",
) -> str:
    """Generate a self-contained FF-HEDM reconstruction report (FF Handbook §9).

    Wraps MIDAS `utils/midas_ff_report.py`, which reads a completed FF run's
    Grains.csv (and, if present, processgrains_diagnostics.h5) and emits ONE
    standalone report.html with all figures base64-embedded — grain-count and
    completeness stats, orientation/IPF maps, position maps, per-grain strain,
    and (with the diagnostics H5) spot-residual plates and auto-findings. The
    UI renders the returned HTML path.

    Prerequisite: the run must have produced Grains.csv. That comes from
    run_ff_hedm_full_workflow with process_grains=True (the default) — ideally
    refine_backend='c-omp', the handbook-preferred path. If Grains.csv is
    missing this tool returns an actionable error instead of a report.

    Args:
        run_dir: A LayerNr_<N> folder containing Grains.csv (the per-layer
                 result dir, NOT the parent result folder).
        material: Material name for the report header (default: derived from
                  the Grains.csv spacegroup, e.g. "SG225").
        title: Report title (default: auto).
        out: Output HTML filename. Relative paths are written inside run_dir
             (default: report.html → <run_dir>/report.html).
        c11, c12: Optional cubic elastic constants (GPa) to bias the d0
                  equilibrium for per-grain stress; 0 = omit (strain only).
        beam_height: Optional beam height (µm) for the vertical extent panel;
                     0 = omit.
        figdir: Scratch dir for intermediate figures (default:
                <run_dir>/_report_figs).

    Returns:
        JSON with the absolute report path, size, has_diagnostics, and the
        exact command run.
    """
    try:
        rp = Path(run_dir).expanduser().absolute()
        if not rp.exists() or not rp.is_dir():
            return format_result({
                "tool": "generate_ff_reconstruction_report",
                "status": "error",
                "error": f"run_dir not found or not a directory: {rp}",
            })

        grains = rp / "Grains.csv"
        if not grains.exists():
            return format_result({
                "tool": "generate_ff_reconstruction_report",
                "status": "error",
                "error": (
                    f"Grains.csv not found in {rp}. The FF run did not produce a "
                    "grain list. Re-run run_ff_hedm_full_workflow with "
                    "process_grains=True (default) and refine_backend='c-omp' "
                    "(the handbook-preferred, most-reliable path to Grains.csv), "
                    "then point run_dir at the LayerNr_<N> folder it writes."
                ),
            })

        has_diag = (rp / "processgrains_diagnostics.h5").exists()

        # Resolve output path: relative → inside run_dir so we can verify it.
        out_path = Path(out).expanduser()
        if not out_path.is_absolute():
            out_path = rp / out_path

        report_script = MIDAS_ROOT / "utils" / "midas_ff_report.py"
        if not report_script.exists():
            return format_result({
                "tool": "generate_ff_reconstruction_report",
                "status": "error",
                "error": f"Report generator not found: {report_script}",
            })

        py, runtime = _ff_report_runtime(report_script)
        print(f"[FF-REPORT] interpreter {py} ({runtime['interpreter_source']}); "
              f"script {runtime.get('script_version') or 'version unknown'}", file=sys.stderr)
        cmd = [py, str(report_script), str(rp), "--out", str(out_path)]
        if material:
            cmd += ["--material", material]
        if title:
            cmd += ["--title", title]
        if c11:
            cmd += ["--c11", str(c11)]
        if c12:
            cmd += ["--c12", str(c12)]
        if beam_height:
            cmd += ["--beam-height", str(beam_height)]
        if figdir:
            cmd += ["--figdir", figdir]

        _announce_output("generate_ff_reconstruction_report", out_path,
                         has_diagnostics=has_diag)
        print(f"[FF-REPORT] {' '.join(cmd)}", file=sys.stderr)

        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=1800,
            env=get_midas_env(),
        )

        if proc.returncode != 0 or not out_path.exists():
            return format_result({
                "tool": "generate_ff_reconstruction_report",
                "status": "error",
                "error": "Report generation failed (see stderr).",
                "return_code": proc.returncode,
                "command": " ".join(cmd),
                "stdout": proc.stdout[-2000:] if proc.stdout else "",
                "stderr": proc.stderr[-3000:] if proc.stderr else "",
            })

        _announce_output("generate_ff_reconstruction_report", out_path,
                         status="written")
        return format_result({
            "tool": "generate_ff_reconstruction_report",
            "status": "success",
            "report_html": str(out_path),
            "size_bytes": out_path.stat().st_size,
            "has_diagnostics": has_diag,
            "run_dir": str(rp),
            "command": " ".join(cmd),
            "report_runtime": runtime,
            "note": (
                "Standalone report.html with embedded figures."
                + (" " + runtime["warning"] if runtime.get("warning") else "")
                + ("" if has_diag else
                   " No processgrains_diagnostics.h5 — spot-residual plates and "
                   "some auto-findings are omitted (grain/orientation/strain "
                   "panels still render).")
            ),
        })

    except subprocess.TimeoutExpired:
        return format_result({
            "tool": "generate_ff_reconstruction_report",
            "status": "error",
            "error": "Report generation timed out (>30 min).",
        })
    except Exception as e:
        return format_result({
            "tool": "generate_ff_reconstruction_report",
            "status": "error",
            "error": str(e),
        })


# =============================================================================
# GSAS-II REFINEMENT & LIVE ANALYSIS
# =============================================================================

def _extract_instprm_from_zarr(zarr_path: str, output_dir: str) -> Optional[str]:
    """Extract instrument parameters from a MIDAS .zarr.zip and write a .instprm file.

    GSAS-II .xye import requires an instrument parameter file. MIDAS stores
    these in the zarr under InstrumentParameters/ (Distance, Lam, U, V, W, etc.).
    """
    try:
        instprm_path = Path(output_dir) / "_midas_extracted.instprm"

        # Use the GSASII or midas_env Python to read the zarr (handles compression)
        extract_script = (
            "import sys, json\n"
            "data_file = sys.argv[1]\n"
            "try:\n"
            "    import zarr\n"
            "    try:\n"
            "        fp = zarr.open(data_file, mode='r')\n"
            "    except Exception:\n"
            "        import asyncio\n"
            "        async def _o():\n"
            "            s = await zarr.storage.ZipStore.open(data_file, mode='r')\n"
            "            return zarr.open_group(s, mode='r')\n"
            "        fp = asyncio.run(_o())\n"
            "    import numpy as np\n"
            "    ip = fp['InstrumentParameters']\n"
            "    params = {}\n"
            "    for k in ['Lam','Polariz','U','V','W','X','Y','Z','SH_L','Distance']:\n"
            "        if k in ip:\n"
            "            params[k] = float(np.array(ip[k]).flat[0])\n"
            "    print(json.dumps(params))\n"
            "except Exception as e:\n"
            "    print(json.dumps({'error': str(e)}))\n"
        )

        gsasii_python = find_gsasii_python()
        python_exe = gsasii_python or find_midas_python()
        env = get_midas_env()

        result = subprocess.run(
            [python_exe, "-c", extract_script, zarr_path],
            capture_output=True, text=True, timeout=30, env=env,
        )
        if result.returncode != 0:
            return None

        params = json.loads(result.stdout.strip())
        if "error" in params or "Lam" not in params:
            return None

        lines = [
            "#GSAS-II instrument parameter file; do not add/delete items!",
            "Type:PXC",
            f"Lam:{params.get('Lam', 0.2):.6f}",
            "Zero:0.0",
            f"Polariz.:{params.get('Polariz', 0.99):.4f}",
            f"U:{params.get('U', 1.163):.6f}",
            f"V:{params.get('V', -0.126):.6f}",
            f"W:{params.get('W', 0.063):.6f}",
            f"X:{params.get('X', 0.0):.6f}",
            f"Y:{params.get('Y', 0.0):.6f}",
            f"Z:{params.get('Z', 0.0):.6f}",
            f"SH/L:{params.get('SH_L', 0.002):.6f}",
            "Azimuth:0.0",
            "Bank:1",
        ]
        instprm_path.write_text("\n".join(lines) + "\n")
        return str(instprm_path)
    except Exception as e:
        print(f"  Warning: Could not extract instprm from zarr: {e}", file=sys.stderr)
        return None

async def _gsas_refine_xy(data_path: Path, cif_files: List[str],
                          output_dir: str, bkg_terms: int,
                          two_theta_limits: Optional[List[float]],
                          wavelength_A: Optional[float],
                          experimental_a: Optional[float] = None) -> str:
    """Lattice parameter refinement from a plain .xy powder pattern.

    FF-HEDM derived .xy files are sparse spot projections (not azimuthal
    integrations), so full Rietveld diverges.  We use peak-position least-
    squares instead, which is the correct method for this data type:
      1. Find local maxima above background.
      2. Compute d-spacings via Bragg's law.
      3. Assign hkl from the CIF-derived space group + trial cell.
      4. Weighted least-squares on 1/d² = (h²+k²+l²)/a²  (cubic) or
         general metric tensor for other crystal systems.
    Also attempts a GSAS-II Rietveld via GSASIIscriptable as a secondary
    result if GSAS-II is installed.
    """
    gsas_python = find_gsasii_python()

    out_path = Path(output_dir).expanduser().absolute()
    out_path.mkdir(parents=True, exist_ok=True)
    _announce_output("run_gsas_refinement", out_path, data=data_path.name)
    gpx_path = out_path / (data_path.stem + "_refine.gpx")

    wl = wavelength_A or 0.22291
    tth_lo = two_theta_limits[0] if two_theta_limits else 2.0
    tth_hi = two_theta_limits[1] if two_theta_limits else 20.0

    # ── Locate GSAS-II parent directory ───────────────────────────────────
    gsasii_parent = _find_gsasii_path()
    if not gsasii_parent:
        for _cand in [
            os.path.expanduser("~/miniconda3/envs/GSASII/GSAS-II"),
            os.path.expanduser("~/opt/miniconda3/envs/GSASII/GSAS-II"),
        ]:
            if os.path.isfile(os.path.join(_cand, "GSASII", "GSASIIscriptable.py")):
                gsasii_parent = _cand
                break

    # ── Build synchrotron instrument parameter file ───────────────────────
    # Profile params (U,V,W) tuned for synchrotron CW at short wavelength:
    # FWHM_G = sqrt(U·tan²θ + V·tanθ + W) ≈ 0.05-0.08° at 2θ≈10°.
    prm_path = str(out_path / "synchrotron_inst.prm")
    prm_content = (
        "            123456789012345678901234567890123456789012345678901234567890\n"
        f"INS   BANK      1                                                               \n"
        f"INS   HTYPE   PXCR                                                              \n"
        f"INS  1 IRAD     0                                                               \n"
        f"INS  1 ICONS  {wl:.6f}  0.000000       0.0         0       1.0    0       0.0   \n"
        f"INS  1I HEAD  SYNCHROTRON APS BEAMLINE POWDER DATA                             \n"
        f"INS  1I ITYP    0    0.0000  180.0000         1                                 \n"
        f"INS  1PRCF1     3    8      0.01                                                \n"
        f"INS  1PRCF11   1.000000E-03   0.000000E+00   5.000000E-03   0.000000E+00        \n"
        f"INS  1PRCF12   0.000000E+00   0.000000E+00   0.000000E+00   0.000000E+00        \n"
    )
    with open(prm_path, "w") as _f:
        _f.write(prm_content)

    cif_list_repr = repr([str(Path(c).expanduser().absolute()) for c in cif_files])

    # ── Inline script: peak-position lattice refinement + optional Rietveld ─
    script = f"""
import sys, os, json
import numpy as np
sys.path.insert(0, r"{gsasii_parent or ''}")

# ── 1. Peak-position lattice parameter refinement ───────────────────────
data = np.loadtxt(r"{data_path}", comments='#')
tth_all, I_all = data[:, 0], data[:, 1]
mask = (tth_all >= {tth_lo}) & (tth_all <= {tth_hi})
tth, I = tth_all[mask], I_all[mask]

def find_peaks(tth, I, threshold=None):
    thresh = threshold or (max(I) * 0.05 if max(I) > 0 else 1)
    peaks = []
    for i in range(2, len(tth) - 2):
        if I[i] > I[i-1] and I[i] > I[i+1] and I[i] > thresh:
            lo, hi = max(0, i-3), min(len(tth), i+4)
            s, t = I[lo:hi], tth[lo:hi]
            cen = float(np.sum(s * t) / np.sum(s)) if np.sum(s) > 0 else tth[i]
            peaks.append((cen, float(I[i])))
    return peaks

peaks = find_peaks(tth, I)

wl = {wl}
def tth_to_d(t2): return wl / (2.0 * np.sin(np.radians(t2 / 2.0)))

# Cluster peaks that belong to the same reflection (within 0.1 deg)
clustered = []
used = [False] * len(peaks)
for i, (t2i, ii) in enumerate(peaks):
    if used[i]: continue
    group = [(t2i, ii)]
    for j, (t2j, ij) in enumerate(peaks):
        if j != i and not used[j] and abs(t2i - t2j) < 0.12:
            group.append((t2j, ij))
            used[j] = True
    used[i] = True
    # intensity-weighted centroid
    wts = np.array([g[1] for g in group])
    t2c = float(np.average([g[0] for g in group], weights=wts))
    clustered.append((t2c, float(wts.max())))

# Load trial cell — prefer user-supplied experimental_a, fall back to CIF regex
cif_files = {cif_list_repr}
a_trial = {repr(experimental_a) if experimental_a is not None else 'None'}
lattice_type = 'cubic'

import re as _re
if a_trial is None:
    a_trial = 4.0
    try:
        if cif_files:
            with open(cif_files[0]) as _cf:
                _cif = _cf.read()
            _ma = _re.search(r'_cell_length_a\\s+([\\d.]+)', _cif)
            _mb = _re.search(r'_cell_length_b\\s+([\\d.]+)', _cif)
            if _ma:
                a_trial = float(_ma.group(1))
            if _mb and abs(float(_mb.group(1)) - a_trial) > 0.02:
                lattice_type = 'general'
    except Exception:
        pass

# Generate allowed reflections for FCC (or general cubic hkl)
def gen_reflections_cubic_fcc(a, max_n2=30):
    hkls = []
    for h in range(0, 7):
        for k in range(h, 7):
            for l in range(k, 7):
                n2 = h*h + k*k + l*l
                if n2 == 0 or n2 > max_n2: continue
                # All-odd or all-even (FCC systematic absence rule)
                parities = {{h % 2, k % 2, l % 2}}
                if len(parities) > 1: continue
                d = a / n2**0.5
                hkls.append((h, k, l, n2, d))
    return hkls

# Assign peaks to hkl
def assign_peaks(peaks, a_trial, wl, tol_frac=0.025):
    hkls = gen_reflections_cubic_fcc(a_trial)
    assigned = []
    for t2, inten in peaks:
        d_obs = tth_to_d(t2)
        best = min(hkls, key=lambda x: abs(x[4] - d_obs))
        if best[4] > 0 and abs(best[4] - d_obs) / best[4] < tol_frac:
            assigned.append((t2, d_obs, best[0], best[1], best[2], best[3], inten))
    return assigned

# Self-correcting pass: if no experimental_a was provided, derive a rough estimate
# from the data before the final assignment.  DFT-relaxed CIF cells can be
# 1-2% inflated vs experiment (e.g. Au mp-81: 4.17 vs experimental 4.08 Å),
# which shifts peak-hkl assignments across n2 boundaries.
# Use median(d_obs * sqrt(n2)) over a preliminary assignment with generous
# tolerance to get a data-driven trial that avoids systematic CIF bias.
if {repr(experimental_a) if experimental_a is not None else 'None'} is None and len(clustered) >= 3:
    _pre = assign_peaks(clustered, a_trial, wl, tol_frac=0.05)
    if len(_pre) >= 3:
        _a_estimates = [_d * _n2**0.5 for _, _d, _h, _k, _l, _n2, _ in _pre]
        _a_data = float(np.median(_a_estimates))
        # Accept the data-driven estimate only when it differs meaningfully from
        # the CIF value (>0.5%) and is in a plausible range (2.5–10 Å)
        if 2.5 < _a_data < 10.0 and abs(_a_data - a_trial) / a_trial > 0.005:
            a_trial = _a_data

assigned = assign_peaks(clustered, a_trial, wl)

# Weighted least-squares: A = 1/a^2, constraint: 1/d^2 = n2 * A
# => A_fit = sum(w * n2 * 1/d^2) / sum(w * n2^2)
result_peaks = []
if len(assigned) >= 2:
    d_obs_arr = np.array([x[1] for x in assigned])
    n2_arr = np.array([x[5] for x in assigned], dtype=float)
    w_arr = np.array([x[6] for x in assigned])
    inv_d2 = 1.0 / d_obs_arr**2
    A_fit = np.sum(w_arr * n2_arr * inv_d2) / np.sum(w_arr * n2_arr**2)
    a_fit = float(A_fit**-0.5)
    d_calc_arr = a_fit / n2_arr**0.5
    residuals = d_obs_arr - d_calc_arr
    # Uncertainty via bootstrap-like propagation
    sigma_d = float(np.std(residuals))
    sigma_a = sigma_d / np.sqrt(len(assigned)) * a_fit / float(np.mean(d_obs_arr))
    for t2, d_obs_v, h, k, l, n2, inten in assigned:
        result_peaks.append({{'hkl': f'({{h}}{{k}}{{l}})', '2theta_deg': round(t2, 4),
                              'd_obs': round(d_obs_v, 5), 'd_calc': round(a_fit/n2**0.5, 5)}})
else:
    a_fit, sigma_a = float(a_trial or 4.0), 0.0

peak_result = {{
    'method': 'peak-position least-squares',
    'a_refined_angstrom': round(a_fit, 5),
    'sigma_a_angstrom': round(sigma_a, 5),
    'n_peaks_used': len(assigned),
    'peaks': result_peaks,
}}

# ── 2. Attempt GSAS-II Rietveld (secondary) ─────────────────────────────
# Remove stale gpx/bak files so newgpx truly starts fresh
import glob as _glob
for _stale in _glob.glob(r"{str(gpx_path).replace('.gpx', '')}*.gpx"):
    try: os.remove(_stale)
    except: pass

gsas_result = None
try:
    from GSASII import GSASIIscriptable as G2sc
    gpx = G2sc.G2Project(newgpx=r"{gpx_path}")
    hist = gpx.add_powder_histogram(r"{data_path}", iparams=r"{prm_path}")
    hist.Limits('lower', {tth_lo})
    hist.Limits('upper', {tth_hi})
    for cif in {cif_list_repr}:
        gpx.add_phase(cif, histograms=[hist])
    gpx.set_Controls('cycles', 8)
    hist.set_refinements({{'Background': {{'no. coeffs': {bkg_terms}, 'refine': True}}}})
    gpx.refine(makeBack=True)
    for ph in gpx.phases():
        ph.set_refinements({{'Cell': True}})
    gpx.set_Controls('cycles', 12)
    gpx.refine(makeBack=True)
    cell = gpx.phases()[0].get_cell()
    rwp = hist.residuals.get('wR', 999.0)
    a_gsas = cell.get('length_a', a_fit)
    if rwp < 50.0:  # only report if refinement actually converged
        gsas_result = {{'Rwp': round(rwp, 2), 'a_angstrom': round(a_gsas, 5), 'gpx': r"{gpx_path}"}}
    gpx.save()
except Exception as _e:
    gsas_result = {{'note': f'Rietveld not attempted or failed: {{_e}}'}}

out = {{'peak_fit': peak_result, 'gsas_rietveld': gsas_result}}
print(json.dumps(out))
"""
    try:
        interpreter = gsas_python or sys.executable
        res = subprocess.run([interpreter, "-c", script],
                             capture_output=True, text=True, timeout=300)
        # parse last JSON line from stdout
        lines = [l for l in res.stdout.strip().splitlines() if l.startswith("{")]
        if not lines:
            # Return stderr for debugging
            return format_result({"tool": "run_gsas_refinement", "status": "error",
                                  "error": "No JSON result from refinement script",
                                  "stderr": res.stderr[-2000:],
                                  "stdout": res.stdout[-500:]})
        import json as _json
        r = _json.loads(lines[-1])
        pk = r.get("peak_fit", {})
        gsas = r.get("gsas_rietveld")
        a_val = pk.get("a_refined_angstrom", 0)
        sigma_a = pk.get("sigma_a_angstrom", 0)
        n_pk = pk.get("n_peaks_used", 0)
        msg = (f"Lattice parameter from {n_pk} peaks: a = {a_val:.5f} ± {sigma_a:.5f} Å  "
               f"(peak-position least-squares, λ={wl} Å)")
        if gsas and "Rwp" in gsas:
            msg += f"  |  Rietveld cross-check: a={gsas['a_angstrom']:.5f} Å, Rwp={gsas['Rwp']:.1f}%"
        return format_result({"tool": "run_gsas_refinement", "status": "success",
                              "data_file": str(data_path),
                              "method": "peak-position least-squares",
                              "a_refined_angstrom": a_val,
                              "sigma_a_angstrom": sigma_a,
                              "n_peaks_used": n_pk,
                              "peaks": pk.get("peaks", []),
                              "gsas_rietveld": gsas,
                              "message": msg})
    except subprocess.TimeoutExpired:
        return format_result({"tool": "run_gsas_refinement", "status": "error",
                              "error": "Refinement timed out (>5 min)"})
    except Exception as e:
        return format_result({"tool": "run_gsas_refinement", "status": "error",
                              "error": str(e)})


@mcp.tool()
async def run_gsas_refinement(
    data_file: str,
    cif_files: List[str],
    output_dir: str = "refinement",
    bkg_terms: int = 6,
    two_theta_limits: Optional[List[float]] = None,
    no_atoms: bool = False,
    no_export: bool = False,
    n_cpus: int = 0,
    instprm_file: Optional[str] = None,
    robust: bool = True,
    wavelength_A: Optional[float] = None,
    experimental_a: Optional[float] = None,
    engine: str = "gsas2",
) -> str:
    """Run Rietveld refinement on MIDAS caked output via GSAS-II, MAUD, or both.

    The `engine` parameter selects the backend; the historical name
    `run_gsas_refinement` is retained for backward compatibility but the tool
    now dispatches to one of two drivers (with `engine="both"` running both
    engines and writing a cross-validation summary). When `robust=False` the
    engine selector is ignored and the legacy MIDAS `gsas_ii_refine.py` script
    is invoked exactly as before.

    By default (robust=True, engine="gsas2") APEXA's robust GSAS-II driver
    `apexa_gsas_robust.py` is invoked instead of the raw MIDAS
    `gsas_ii_refine.py`. The robust driver fixes two real-data failure modes
    encountered on the cross-detector benchmark (see
    benchmark/detector_zoo/ground_truth.json):

      * NaN-safe extraction — pixel-array detectors with module gaps (Pilatus,
        Eiger) leave NaN bins in the lineout. The MIDAS extractor passes them
        through and they bias the residual; we drop them per-slice. On Pilatus
        this took |Δa| from 63 mAangstrom to 0.56 mAangstrom and recovered all
        360/360 slices.

      * Data-aware starting cell — Materials Project DFT-relaxed CIFs sit
        ~50 mAangstrom above experimental lattice constants. For low-statistics
        single-frame data (GE) the per-slice landscape does not pull the cell
        across that gap, locking refinement near the wrong minimum. The robust
        driver substitutes a NIST experimental cell when the CIF names a known
        calibrant (CeO2 / LaB6 / Si / Al2O3), or uses the user-supplied
        ``experimental_a``. On GE this took |Δa| from 65 mAangstrom to
        0.07 mAangstrom and recovered 81/81 slices.

    Set robust=False to fall back to the legacy MIDAS script (n_cpus parallelism
    is only available in the legacy path; the robust path runs serially per
    histogram but completes a 360-slice run in ~10 min).

    Stages: Background+Scale → Cell → U,V,W → X,Y,SH/L → (Atoms, optional).

    Prerequisites:
    - GSAS-II installed (conda install gsas2pkg -c briantoby)
    - zarr==2.18.3 in midas_env

    Args:
        data_file: Path to MIDAS .zarr.zip caked output file
        cif_files: One or more CIF files defining crystallographic phase(s)
        output_dir: Output directory for .gpx projects and exports (default: refinement/)
        bkg_terms: Number of Chebyshev background coefficients (default: 6)
        two_theta_limits: Optional 2θ limits in degrees as [LOW, HIGH] (default: full range)
        no_atoms: Skip atomic position / thermal parameter refinement (default: False)
        no_export: Skip CIF and CSV exports after refinement (default: False)
        n_cpus: Number of parallel workers (legacy path only; default: 8). 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
        instprm_file: Optional .instprm file for GSAS-II instrument parameters
        robust: Use APEXA robust driver with NaN filter + calibrant cell fix (default: True)
        wavelength_A: X-ray wavelength in Angstroms — used by robust driver to
            estimate starting cell from lineout peak positions when CIF cell
            disagrees with data by >20 mAangstrom (default: None, no estimation)
        experimental_a: Explicit override for starting cell a parameter in
            Angstroms (robust driver only). Overrides auto-calibrant detection.
        engine: Rietveld engine to use when robust=True. One of:
            - "gsas2" (default): GSAS-II via `apexa_gsas_robust.py`.
            - "maud":  MAUD via `apexa_maud_milk.py` (MILK Python wrapper;
                      requires MAUD + a JDK on PATH; install hint surfaced
                      automatically when missing).
            - "both":  run gsas2 then maud, write `refinement_crossvalidation.json`
                      reporting |Δa_engines|, the Rwp ratio, and an agreement
                      verdict. If MAUD is unavailable, the call silently falls
                      back to gsas2-only and tags the response.
            Ignored when robust=False (the legacy MIDAS path runs unchanged).

    Returns:
        JSON with refinement summary: Rwp values, lattice parameters, output file paths.
        When robust=True, includes "extraction_stats", "cif_preparation", and
        "robust_features_applied" diagnostics. When engine="both", also includes
        a top-level "crossvalidation" object.
    """
    try:
        n_cpus, _cpu_note = _auto_cpus(n_cpus)
        print(f"[run_gsas_refinement] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
        data_path = Path(data_file).expanduser().absolute()
        if not data_path.exists():
            return format_result({"tool": "run_gsas_refinement", "status": "error",
                                  "error": f"Data file not found: {data_path}"})

        # .xy / .xye powder pattern — refine directly via GSASIIscriptable
        if str(data_path).endswith(".xy") or str(data_path).endswith(".xye"):
            return await _gsas_refine_xy(data_path, cif_files, output_dir,
                                         bkg_terms, two_theta_limits, wavelength_A,
                                         experimental_a)

        if not (str(data_path).endswith(".zarr.zip") or str(data_path).endswith(".MIDAS.zip")):
            return format_result({"tool": "run_gsas_refinement", "status": "error",
                                  "error": f"Expected .zarr.zip, .MIDAS.zip, .xy, or .xye file, "
                                           f"got: {data_path.name}"})

        # Validate CIF files
        resolved_cifs = []
        for cif in cif_files:
            cif_path = Path(cif).expanduser().absolute()
            if not cif_path.exists():
                return format_result({"tool": "run_gsas_refinement", "status": "error",
                                      "error": f"CIF file not found: {cif_path}"})
            resolved_cifs.append(str(cif_path))

        # === Engine + driver-script resolution ================================
        # `engine` selects between the two robust drivers; `robust=False`
        # forces the legacy MIDAS path regardless of `engine`.
        if engine not in ("gsas2", "maud", "both"):
            return format_result({"tool": "run_gsas_refinement", "status": "error",
                                  "error": f"Unknown engine={engine!r}. Use 'gsas2', 'maud', or 'both'."})

        apexa_root = Path(__file__).resolve().parent
        gsas2_script  = apexa_root / "apexa_gsas_robust.py"
        maud_script   = apexa_root / "apexa_maud_milk.py"
        legacy_script = MIDAS_ROOT / "utils" / "gsas_ii_refine.py"

        if not robust and not legacy_script.exists():
            return format_result({"tool": "run_gsas_refinement", "status": "error",
                                  "error": f"Legacy gsas_ii_refine.py not found at {legacy_script}. "
                                           "Requires MIDAS v11+."})
        if robust and engine in ("gsas2", "both") and not gsas2_script.exists():
            return format_result({"tool": "run_gsas_refinement", "status": "error",
                                  "error": f"GSAS-II robust driver missing at {gsas2_script}."})

        # MAUD-engine availability is a soft fail (degrade rather than error).
        # Discovery checks the filesystem; the script itself raises EngineUnavailable
        # at import time if MILK / JDK are missing.
        from apexa_engines import find_maud_installation, maud_install_hint, cross_validate, load_summary
        maud_available = maud_script.exists() and find_maud_installation() is not None
        maud_unavailable_msg = None
        if engine == "maud" and not maud_available:
            return format_result({
                "tool": "run_gsas_refinement",
                "status": "engine_unavailable",
                "engine": "maud",
                "install_hint": maud_install_hint(),
                "maud_script_exists": maud_script.exists(),
            })
        if engine == "both" and not maud_available:
            # Fall back to gsas2-only, but flag it in the response.
            maud_unavailable_msg = (
                "MAUD engine unavailable; cross-validation skipped. "
                + maud_install_hint()
            )

        out_path = Path(output_dir).expanduser().absolute()
        out_path.mkdir(parents=True, exist_ok=True)
        _announce_output("run_gsas_refinement", out_path, data=data_path.name)

        # Auto-extract instrument parameters from the zarr if no instprm provided
        generated_instprm = None
        if not instprm_file:
            generated_instprm = _extract_instprm_from_zarr(str(data_path), str(out_path))
            if generated_instprm:
                instprm_file = generated_instprm
                print(f"  Auto-extracted instrument params from zarr", file=sys.stderr)

        # Prefer GSASII env Python for the GSAS-II driver — its binaries match
        # the compiled .so ABI. The MAUD driver runs in the apexa env.
        gsasii_python = find_gsasii_python()
        python_for_gsas2 = gsasii_python or find_midas_python()
        python_for_maud  = sys.executable  # apexa env (MILK + JDK)
        python_for_legacy = python_for_gsas2

        # ------------------------------------------------------------------
        # Inner: build command + execute one driver, return a result dict.
        # The same shape is reused for gsas2, maud, and the legacy path.
        # ------------------------------------------------------------------
        def _invoke(script: Path, python_exe: str, sub_out: Path, label: str) -> dict:
            sub_out.mkdir(parents=True, exist_ok=True)
            cmd = [
                python_exe, str(script),
                "--data", str(data_path),
                "--cif", *resolved_cifs,
                "--out", str(sub_out),
                "--bkg-terms", str(bkg_terms),
            ]
            if script == legacy_script:
                cmd.extend(["--nCPUs", str(n_cpus)])
            if two_theta_limits and len(two_theta_limits) == 2:
                cmd.extend(["--limits", str(two_theta_limits[0]), str(two_theta_limits[1])])
            # Robust drivers (gsas2, maud): atom refinement OFF by default; legacy: ON by default.
            if script != legacy_script:
                if not no_atoms:
                    cmd.append("--refine-atoms")
                if wavelength_A is not None:
                    cmd.extend(["--wavelength", str(wavelength_A)])
                if experimental_a is not None:
                    cmd.extend(["--experimental-a", str(experimental_a)])
            else:
                if no_atoms:
                    cmd.append("--no-atoms")
                if no_export:
                    cmd.append("--no-export")
            if instprm_file:
                instprm_path = Path(instprm_file).expanduser().absolute()
                if instprm_path.exists():
                    cmd.extend(["--instprm", str(instprm_path)])

            env = get_midas_env()
            print(f"  [{label}] {data_path.name} → {sub_out}", file=sys.stderr)
            print(f"  [{label}] python: {python_exe}", file=sys.stderr)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, env=env)

            # Read whichever summary file the driver writes.
            summary = {}
            for cand in ("summary.json", "refinement_summary.json"):
                f = sub_out / cand
                if f.exists():
                    try:
                        summary = json.load(open(f))
                        break
                    except Exception:
                        pass

            ok = proc.returncode == 0
            stderr = proc.stderr[-1500:] if proc.stderr else ""
            res = {
                "label": label,
                "driver": script.name,
                "status": "success" if ok else "error",
                "returncode": proc.returncode,
                "output_dir": str(sub_out),
                "summary": summary,
                "python_used": python_exe,
                "stderr": stderr if not ok else "",
                "stdout_tail": (proc.stdout or "")[-500:],
                "command": " ".join(cmd),
            }
            if not ok:
                hint = ""
                if "Cannot import GSASIIscriptable" in stderr or "ModuleNotFoundError" in stderr:
                    hint = (" GSAS-II import failed — install via: "
                            "conda install gsas2full -c briantoby -c conda-forge")
                if "milk" in stderr.lower() or "MAUD" in stderr or "JAVA_HOME" in stderr:
                    hint = " " + maud_install_hint()
                res["error"] = f"{script.name} failed (exit {proc.returncode}).{hint}"
            return res

        # === Dispatch =========================================================
        if not robust:
            _warn_deprecated_cpp("GSAS refinement: gsas_ii_refine.py")
            res = _invoke(legacy_script, python_for_legacy, out_path, "legacy")
            return format_result({
                "tool": "run_gsas_refinement",
                "status": res["status"],
                "engine": "midas_legacy",
                "driver": "midas_gsas_ii_refine",
                "data_file": str(data_path),
                "cif_files": resolved_cifs,
                "output_dir": str(out_path),
                "summary": res["summary"],
                "python_used": res["python_used"],
                "stdout": res["stdout_tail"],
                "stderr": res.get("stderr", ""),
                **({"error": res["error"]} if "error" in res else {}),
            })

        if engine == "gsas2":
            res = _invoke(gsas2_script, python_for_gsas2, out_path, "gsas2")
            return format_result({
                "tool": "run_gsas_refinement",
                "status": res["status"],
                "engine": "gsas2",
                "driver": "apexa_gsas_robust",
                "data_file": str(data_path),
                "cif_files": resolved_cifs,
                "output_dir": str(out_path),
                "summary": res["summary"],
                "python_used": res["python_used"],
                "stdout": res["stdout_tail"],
                "stderr": res.get("stderr", ""),
                **({"error": res["error"]} if "error" in res else {}),
            })

        if engine == "maud":
            res = _invoke(maud_script, python_for_maud, out_path, "maud")
            return format_result({
                "tool": "run_gsas_refinement",
                "status": res["status"],
                "engine": "maud",
                "driver": "apexa_maud_milk",
                "data_file": str(data_path),
                "cif_files": resolved_cifs,
                "output_dir": str(out_path),
                "summary": res["summary"],
                "python_used": res["python_used"],
                "stdout": res["stdout_tail"],
                "stderr": res.get("stderr", ""),
                **({"error": res["error"]} if "error" in res else {}),
            })

        # engine == "both": run gsas2, then maud (if available), then cross-validate.
        gsas2_dir = out_path / "gsas2"
        maud_dir  = out_path / "maud"
        gsas2_res = _invoke(gsas2_script, python_for_gsas2, gsas2_dir, "gsas2")

        if not maud_available:
            return format_result({
                "tool": "run_gsas_refinement",
                "status": gsas2_res["status"],
                "engine": "both",
                "fallback_used": "gsas2",
                "fallback_reason": maud_unavailable_msg,
                "data_file": str(data_path),
                "cif_files": resolved_cifs,
                "output_dir": str(out_path),
                "gsas2": gsas2_res,
                "maud": None,
                "crossvalidation": None,
            })

        maud_res = _invoke(maud_script, python_for_maud, maud_dir, "maud")

        # Cross-validate when both engines wrote a usable summary.
        cv = None
        if gsas2_res["summary"] and maud_res["summary"]:
            try:
                g = load_summary(gsas2_dir / "summary.json", engine="gsas2") \
                    if (gsas2_dir / "summary.json").exists() \
                    else load_summary(gsas2_dir / "refinement_summary.json", engine="gsas2")
                m = load_summary(maud_dir / "summary.json", engine="maud") \
                    if (maud_dir / "summary.json").exists() \
                    else load_summary(maud_dir / "refinement_summary.json", engine="maud")
                cv = cross_validate(g, m)
                (out_path / "refinement_crossvalidation.json").write_text(
                    json.dumps(cv, indent=2)
                )
            except Exception as e:
                cv = {"verdict": "incomplete", "error": str(e)}

        overall_status = (
            "success" if gsas2_res["status"] == "success" and maud_res["status"] == "success"
            else "partial_success"
        )
        return format_result({
            "tool": "run_gsas_refinement",
            "status": overall_status,
            "engine": "both",
            "data_file": str(data_path),
            "cif_files": resolved_cifs,
            "output_dir": str(out_path),
            "gsas2": gsas2_res,
            "maud": maud_res,
            "crossvalidation": cv,
        })

    except subprocess.TimeoutExpired:
        return format_result({"tool": "run_gsas_refinement", "status": "error",
                              "error": "Refinement timed out after 1800s. Try fewer histograms with two_theta_limits or more n_cpus."})
    except Exception as e:
        return format_result({"tool": "run_gsas_refinement", "status": "error",
                              "error": str(e), "traceback": traceback.format_exc()})


@mcp.tool()
async def run_live_analysis(
    backend: str,
    cif_files: List[str],
    param_file: str,
    data_file: Optional[str] = None,
    folder: Optional[str] = None,
    pva: bool = False,
    pva_ip: Optional[str] = None,
    output_dir: str = "refinement",
    dark_file: Optional[str] = None,
    n_cpus: int = 0,
    bkg_terms: int = 6,
    two_theta_limits: Optional[List[float]] = None,
    no_atoms: bool = False,
    skip_integration: bool = False,
    zarr_file: Optional[str] = None,
    skip_refinement: bool = False,
    output_h5: Optional[str] = None,
    data_location: str = "exchange/data",
    dark_location: str = "exchange/dark",
) -> str:
    """Run combined MIDAS integration + GSAS-II refinement pipeline.

    Two-stage pipeline:
      Stage 1: Integration (batch CPU or GPU streaming) → .zarr.zip
      Stage 2: GSAS-II refinement on the caked output → .gpx + summary

    Backends:
    - "batch": CPU-based integrator.py (requires data_file + param_file)
    - "stream": GPU-based integrator_batch_process.py (requires folder or pva + param_file)

    Use --skip-integration with --zarr-file to refine an existing .zarr.zip.
    Use --skip-refinement to only integrate without GSAS-II fitting.

    Args:
        backend: Integration backend: "batch" (CPU) or "stream" (GPU)
        cif_files: CIF file(s) for the crystallographic phase(s)
        param_file: MIDAS parameter file (refined_MIDAS_params*.txt)
        data_file: Path to first data file (batch backend, HDF5 or image)
        folder: Source folder of images (stream backend)
        pva: Enable PVA live-streaming mode (stream backend)
        pva_ip: PVA server IP address (stream backend)
        output_dir: Output directory for refinement results (default: refinement/)
        dark_file: Dark field file for background subtraction
        n_cpus: Number of CPUs for integration and refinement (default: 4). 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
        bkg_terms: Chebyshev background terms for GSAS-II (default: 6)
        two_theta_limits: Optional 2θ limits as [LOW, HIGH]
        no_atoms: Skip atomic position refinement (default: False)
        skip_integration: Skip Stage 1, use existing zarr_file (default: False)
        zarr_file: Path to existing .zarr.zip (use with skip_integration)
        skip_refinement: Run only Stage 1, no GSAS-II (default: False)
        output_h5: HDF5 output filename for stream backend
        data_location: HDF5 dataset path for batch backend (default: exchange/data)
        dark_location: HDF5 dark dataset path (default: exchange/dark)

    Returns:
        JSON with pipeline results: integration output, refinement summary, file paths
    """
    try:
        n_cpus, _cpu_note = _auto_cpus(n_cpus)
        print(f"[run_live_analysis] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
        # Validate backend
        if backend not in ("batch", "stream"):
            return format_result({"tool": "run_live_analysis", "status": "error",
                                  "error": f"Invalid backend '{backend}'. Use 'batch' or 'stream'."})

        # Find the pipeline script
        pipeline_script = MIDAS_ROOT / "FF_HEDM" / "workflows" / "integrate_and_refine.py"
        if not pipeline_script.exists():
            return format_result({"tool": "run_live_analysis", "status": "error",
                                  "error": f"integrate_and_refine.py not found at {pipeline_script}. "
                                           "Requires MIDAS v11+."})

        # Validate param file
        param_path = Path(param_file).expanduser().absolute()
        if not skip_integration and not param_path.exists():
            return format_result({"tool": "run_live_analysis", "status": "error",
                                  "error": f"Parameter file not found: {param_path}"})

        # Validate CIF files
        resolved_cifs = []
        if not skip_refinement:
            for cif in cif_files:
                cif_path = Path(cif).expanduser().absolute()
                if not cif_path.exists():
                    return format_result({"tool": "run_live_analysis", "status": "error",
                                          "error": f"CIF file not found: {cif_path}"})
                resolved_cifs.append(str(cif_path))

        out_path = Path(output_dir).expanduser().absolute()
        out_path.mkdir(parents=True, exist_ok=True)
        _announce_output("run_live_analysis", out_path)

        env = get_midas_env()
        midas_python = find_midas_python()
        integration_stdout = ""
        integration_stderr = ""
        zarr_output = None

        # ── Stage 1: Integration (midas_env Python — has diplib/skimage/h5py) ──
        if not skip_integration:
            int_cmd = [
                midas_python, str(pipeline_script),
                "--backend", backend,
                "-nCPUs", str(n_cpus),
                "--skip-refinement",
            ]

            if backend == "batch":
                if not data_file:
                    return format_result({"tool": "run_live_analysis", "status": "error",
                                          "error": "batch backend requires data_file"})
                data_path = Path(data_file).expanduser().absolute()
                if not data_path.exists():
                    return format_result({"tool": "run_live_analysis", "status": "error",
                                          "error": f"Data file not found: {data_path}"})
                int_cmd.extend(["-paramFN", str(param_path), "-dataFN", str(data_path)])
                int_cmd.extend(["-dataLoc", data_location, "-darkLoc", dark_location])
            elif backend == "stream":
                int_cmd.extend(["--param-file", str(param_path)])
                if pva:
                    int_cmd.append("--pva")
                    if pva_ip:
                        int_cmd.extend(["--pva-ip", pva_ip])
                elif folder:
                    folder_path = Path(folder).expanduser().absolute()
                    if not folder_path.exists():
                        return format_result({"tool": "run_live_analysis", "status": "error",
                                              "error": f"Folder not found: {folder_path}"})
                    int_cmd.extend(["--folder", str(folder_path)])
                else:
                    return format_result({"tool": "run_live_analysis", "status": "error",
                                          "error": "stream backend requires --folder or --pva"})
                if output_h5:
                    int_cmd.extend(["--output-h5", output_h5])

            if dark_file:
                dark_path = Path(dark_file).expanduser().absolute()
                if dark_path.exists():
                    if backend == "batch":
                        int_cmd.extend(["-darkFN", str(dark_path)])
                    else:
                        int_cmd.extend(["--dark", str(dark_path)])

            print(f"  Stage 1: Integration ({backend}): {param_path.name}", file=sys.stderr)
            int_result = subprocess.run(int_cmd, capture_output=True, text=True,
                                        timeout=1200, env=env)
            integration_stdout = int_result.stdout
            integration_stderr = int_result.stderr

            if int_result.returncode != 0:
                return format_result({
                    "tool": "run_live_analysis",
                    "status": "error",
                    "stage": "integration",
                    "error": f"Integration failed (exit {int_result.returncode})",
                    "stderr": integration_stderr[-1500:] if integration_stderr else "",
                    "command": " ".join(int_cmd),
                })

            # Find the produced .zarr.zip file
            data_dir = data_path.parent if backend == "batch" else Path(folder).expanduser().absolute()
            for zf in sorted(data_dir.rglob("*_caked.hdf.zarr.zip")):
                zarr_output = str(zf)
                break
            if not zarr_output:
                for zf in sorted(data_dir.rglob("*.zarr.zip")):
                    zarr_output = str(zf)
                    break
        else:
            # skip_integration: use provided zarr_file
            if zarr_file:
                zarr_path = Path(zarr_file).expanduser().absolute()
                if not zarr_path.exists():
                    return format_result({"tool": "run_live_analysis", "status": "error",
                                          "error": f"Zarr file not found: {zarr_path}"})
                zarr_output = str(zarr_path)

        # ── Stage 2: Refinement (GSASII env Python — has matching binaries) ──
        summary = {}
        refinement_stdout = ""
        if not skip_refinement and resolved_cifs and zarr_output:
            refine_script = MIDAS_ROOT / "utils" / "gsas_ii_refine.py"
            if not refine_script.exists():
                return format_result({"tool": "run_live_analysis", "status": "error",
                                      "error": f"gsas_ii_refine.py not found at {refine_script}"})

            gsasii_python = find_gsasii_python()
            refine_python = gsasii_python or midas_python

            # Extract instrument params from zarr for GSAS-II
            live_instprm = _extract_instprm_from_zarr(zarr_output, str(out_path))

            ref_cmd = [
                refine_python, str(refine_script),
                "--data", zarr_output,
                "--cif", *resolved_cifs,
                "--out", str(out_path),
                "--bkg-terms", str(bkg_terms),
                "--nCPUs", str(n_cpus),
            ]
            if live_instprm:
                ref_cmd.extend(["--instprm", live_instprm])
            if two_theta_limits and len(two_theta_limits) == 2:
                ref_cmd.extend(["--limits", str(two_theta_limits[0]), str(two_theta_limits[1])])
            if no_atoms:
                ref_cmd.append("--no-atoms")

            print(f"  Stage 2: GSAS-II refinement → {out_path}", file=sys.stderr)
            print(f"  Python: {refine_python}", file=sys.stderr)
            ref_result = subprocess.run(ref_cmd, capture_output=True, text=True,
                                        timeout=1800, env=env)
            refinement_stdout = ref_result.stdout

            if ref_result.returncode != 0:
                return format_result({
                    "tool": "run_live_analysis",
                    "status": "error",
                    "stage": "refinement",
                    "error": f"GSAS-II refinement failed (exit {ref_result.returncode})",
                    "stderr": ref_result.stderr[-1500:] if ref_result.stderr else "",
                    "zarr_file": zarr_output,
                    "python_used": refine_python,
                    "command": " ".join(ref_cmd),
                })

            summary_file = out_path / "refinement_summary.json"
            if summary_file.exists():
                with open(summary_file) as f:
                    summary = json.load(f)

        mode_desc = "skip→refine" if skip_integration else f"{backend}→refine"
        if skip_refinement:
            mode_desc = f"{backend}→integrate-only"

        output_files = sorted(str(p) for p in out_path.iterdir() if p.is_file()) if out_path.exists() else []

        return format_result({
            "tool": "run_live_analysis",
            "status": "success",
            "mode": mode_desc,
            "backend": backend,
            "param_file": str(param_path),
            "output_dir": str(out_path),
            "zarr_file": zarr_output,
            "output_files": output_files[:30],
            "refinement_summary": summary,
            "stdout": (refinement_stdout or integration_stdout)[-500:],
        })

    except subprocess.TimeoutExpired:
        return format_result({"tool": "run_live_analysis", "status": "error",
                              "error": "Pipeline timed out after 1800s"})
    except Exception as e:
        return format_result({"tool": "run_live_analysis", "status": "error",
                              "error": str(e), "traceback": traceback.format_exc()})


# =============================================================================
# CIF FILE FETCHER (MATERIALS PROJECT)
# =============================================================================

@mcp.tool()
async def fetch_cif_from_mp(
    formula: str,
    output_dir: str = ".",
    mp_api_key: Optional[str] = None,
) -> str:
    """Fetch CIF files from the Materials Project database for a given chemical formula.

    Uses the Materials Project REST API (mp-api) to download crystallographic
    information files (CIF) for use with GSAS-II refinement or MIDAS workflows.

    The API key is read from (in order): mp_api_key parameter, MP_API_KEY env var,
    or ~/.config/.pmgrc.yaml (set by `pmg init`).

    Args:
        formula: Chemical formula (e.g., "CeO2", "LaB6", "Fe", "Ti-6Al-4V" → "Ti")
        output_dir: Directory to save CIF files (default: current directory)
        mp_api_key: Materials Project API key (optional if set in env or config)

    Returns:
        JSON with downloaded CIF file paths and material metadata
    """
    try:
        # Network-tier self-gate (defence-in-depth). The client surface already
        # hides this tool below the `web` tier (apexa_network.disabled_tools),
        # but a non-standard MCP client that skips surface/client gating could
        # still call it — and Materials Project is public-internet-only, so on an
        # air-gapped beamline host the request would HANG rather than fail. Refuse
        # here too, with the same explicit "do not fabricate" message the client
        # gate uses, so nothing blocks and the model can't invent a CIF.
        try:
            from apexa_network import tool_unavailable_reason
            _reason = tool_unavailable_reason("fetch_cif_from_mp")
        except Exception:
            _reason = None  # fail-open: network module missing → behave as before
        if _reason:
            return format_result({
                "tool": "fetch_cif_from_mp",
                "status": "error",
                "error": _reason,
            })

        # Try importing mp_api
        try:
            from mp_api.client import MPRester
        except ImportError:
            return format_result({
                "tool": "fetch_cif_from_mp",
                "status": "error",
                "error": "mp-api not installed. Install with: uv pip install mp-api",
                "suggestion": "Run: uv sync --extra extra"
            })

        out_path = Path(output_dir).expanduser().absolute()
        out_path.mkdir(parents=True, exist_ok=True)

        # Resolve API key
        api_key = mp_api_key or os.environ.get("MP_API_KEY")

        if not api_key:
            return format_result({
                "tool": "fetch_cif_from_mp",
                "status": "error",
                "error": "No Materials Project API key provided.",
                "suggestion": "Set MP_API_KEY in .env or pass mp_api_key parameter. "
                              "Get a key at https://next-gen.materialsproject.org/api"
            })

        # Set env var so MPRester always finds it (some versions ignore the kwarg)
        os.environ["MP_API_KEY"] = api_key

        results = []
        with MPRester(api_key) as mpr:
            # Query for structures matching the formula
            docs = mpr.materials.summary.search(
                formula=formula,
                fields=["material_id", "formula_pretty", "structure",
                         "symmetry", "energy_above_hull", "is_stable"]
            )

            if not docs:
                return format_result({
                    "tool": "fetch_cif_from_mp",
                    "status": "not_found",
                    "formula": formula,
                    "error": f"No structures found for '{formula}' in Materials Project"
                })

            # Sort: stable structures first, then by energy above hull
            docs_sorted = sorted(docs, key=lambda d: (
                0 if d.is_stable else 1,
                d.energy_above_hull or 999
            ))
            for doc in docs_sorted[:3]:
                # Convert to conventional standard cell with proper space group
                # (MP stores primitive P1 cells; GSAS-II needs conventional with symmetry)
                try:
                    from pymatgen.symmetry.analyzer import SpacegroupAnalyzer
                    from pymatgen.io.cif import CifWriter
                    sga = SpacegroupAnalyzer(doc.structure)
                    conv_struct = sga.get_conventional_standard_structure()
                    cif_str = str(CifWriter(conv_struct, symprec=0.1))
                except Exception:
                    cif_str = doc.structure.to(fmt="cif")
                mp_id = doc.material_id
                cif_filename = f"{doc.formula_pretty}_{mp_id}.cif"
                cif_path = out_path / cif_filename

                with open(cif_path, "w") as f:
                    f.write(cif_str)

                results.append({
                    "material_id": str(mp_id),
                    "formula": doc.formula_pretty,
                    "space_group": doc.symmetry.symbol if doc.symmetry else "unknown",
                    "crystal_system": str(doc.symmetry.crystal_system) if doc.symmetry else "unknown",
                    "energy_above_hull_eV": doc.energy_above_hull,
                    "is_stable": doc.is_stable,
                    "cif_file": str(cif_path),
                })

        return format_result({
            "tool": "fetch_cif_from_mp",
            "status": "success",
            "formula": formula,
            "structures_found": len(docs),
            "downloaded": len(results),
            "files": results,
        })

    except Exception as e:
        return format_result({
            "tool": "fetch_cif_from_mp",
            "status": "error",
            "error": str(e),
            "traceback": traceback.format_exc()
        })


# =============================================================================
# PARAMETER VALIDATION TOOLS (midas-params)
# =============================================================================

def _resolve_param_file(path_str: str) -> tuple[bool, str]:
    """Resolve a parameter file path — accepts a file OR a directory.

    If a directory is given, searches for parameter files in priority order:
    Parameters.txt, refined_MIDAS_params*.txt, ps_*.txt, *.txt (param-like).
    """
    path = Path(path_str).expanduser()
    if path.is_file():
        return True, str(path)

    if path.is_dir():
        candidates = []
        # Priority 1: Parameters.txt / parameters.txt (standard names)
        # Use os.listdir for case-exact matching (macOS FS is case-insensitive)
        try:
            actual_names = set(os.listdir(path))
        except OSError:
            actual_names = set()
        for name in ["Parameters.txt", "parameters.txt"]:
            if name in actual_names:
                return True, str(path / name)
        # Priority 2: refined_MIDAS_params*.txt (calibration output)
        candidates.extend(sorted(path.glob("refined_MIDAS_params*.txt"), reverse=True))
        # Priority 3: ps_*.txt (parameter set files)
        candidates.extend(sorted(path.glob("ps_*.txt")))
        if candidates:
            return True, str(candidates[0])
        # Priority 4: any .txt file that looks like a param file (has key=value lines)
        for txt in sorted(path.glob("*.txt")):
            try:
                with open(txt) as f:
                    first_lines = f.read(500)
                if any(kw in first_lines for kw in ["Lsd", "Wavelength", "NrPixels", "SpaceGroup"]):
                    return True, str(txt)
            except Exception:
                continue
        return False, f"No parameter file found in directory: {path}"

    return False, f"Path not found: {path}"


def midas_bin_python() -> Optional[str]:
    """The interpreter inside APEXA_MIDAS_BIN, when that is configured and real.

    find_midas_python() probes for `zarr, diplib, numba, h5py, skimage` — the
    dependency set of the legacy C++-era scripts. A modern pip `midas-suite`
    environment has no diplib, so it FAILS that probe and every caller that falls
    back to it lands on an interpreter without the MIDAS packages, reporting
    "No Python with MIDAS dependencies found" on a host where MIDAS is installed
    and working. Prefer the configured environment; fall back only after it.
    """
    _bin = os.environ.get("APEXA_MIDAS_BIN", "").strip()
    if not _bin:
        return None
    for name in ("python", "python3"):
        cand = Path(_bin) / name
        if cand.exists():
            return str(cand)
    return None


def _find_midas_params_cli() -> str:
    """Locate the midas-params console script.

    midas-params ships with the pip `midas-suite` packages, which live in the
    APEXA uv .venv — NOT the conda midas_env. Prefer shutil.which (finds
    .venv/bin/midas-params, like midas-autocalibrate), then fall back to the
    conda-adjacent path for older layouts. Without this, _run_midas_params fell
    back to the conda python and raised ModuleNotFoundError: 'midas_params'."""
    import shutil as _sh
    exe = _sh.which("midas-params", path=midas_search_path())
    if exe:
        return exe
    for base in (midas_bin_python(), find_midas_python()):
        if not base:
            continue
        cli_path = Path(base).parent / "midas-params"
        if cli_path.exists():
            return str(cli_path)
    return None


def _run_midas_params(subcommand_args: list, timeout: int = 60) -> dict:
    """Run a midas-params CLI subcommand and return parsed JSON output."""
    cli = _find_midas_params_cli()
    if cli is None:
        midas_python = midas_bin_python() or find_midas_python()
        cmd = [midas_python, "-c",
               "from midas_params.cli import main; import sys; sys.exit(main())",
               ] + subcommand_args
    else:
        cmd = [cli] + subcommand_args

    result = subprocess.run(
        cmd, capture_output=True, text=True,
        timeout=timeout, env=get_midas_env(),
    )
    if result.stdout.strip():
        return json.loads(result.stdout)
    raise RuntimeError(result.stderr or "midas-params produced no output")


@mcp.tool()
async def validate_parameter_file(
    param_file: str,
    pipeline: str = "ff"
) -> str:
    """Validate a MIDAS parameter file against pipeline-specific rules.

    Checks required keys, value ranges (wavelength, LSD, beam center),
    omega consistency, 12 cross-field rules, and detects typos with
    edit-distance suggestions. Run this BEFORE any HEDM workflow to
    catch configuration errors early and save beamtime.

    Args:
        param_file: Path to MIDAS Parameters.txt file, OR a directory
                   (auto-finds Parameters.txt / refined_MIDAS_params*.txt)
        pipeline: Pipeline to validate against: ff, nf, pf, or ri

    Returns:
        JSON with validation status, error/warning counts, and issues
        with line numbers, severity, and fix suggestions
    """
    try:
        valid, param_path = _resolve_param_file(param_file)
        if not valid:
            return format_result({"tool": "validate_parameter_file",
                                  "status": "error", "error": param_path})

        if pipeline not in ("ff", "nf", "pf", "ri"):
            return format_result({"tool": "validate_parameter_file",
                                  "status": "error",
                                  "error": f"Invalid pipeline '{pipeline}'. Must be ff, nf, pf, or ri"})

        report = _run_midas_params(["validate", param_path, "--path", pipeline, "--json"])

        return format_result({
            "tool": "validate_parameter_file",
            "status": "valid" if report.get("ok") else "invalid",
            "param_file": param_path,
            "pipeline": pipeline,
            "errors": report.get("errors", 0),
            "warnings": report.get("warnings", 0),
            "issues": report.get("issues", []),
        })

    except FileNotFoundError:
        return format_result({"tool": "validate_parameter_file", "status": "error",
                              "error": "midas-params not installed. Run: pip install -e $MIDAS_PATH/packages/midas_params"})
    except Exception as e:
        return format_result({"tool": "validate_parameter_file", "status": "error", "error": str(e)})


@mcp.tool()
async def diagnose_parameter_file(
    param_file: str,
    pipeline: str = "ff",
    output_format: str = "json"
) -> str:
    """Generate LLM-optimized diagnosis of a MIDAS parameter file.

    Produces a structured payload with validation issues, pipeline primer
    context, parameter registry info, and actionable suggestions designed
    for AI-assisted debugging. Use this after validate_parameter_file
    reports errors to get detailed fix guidance.

    Args:
        param_file: Path to MIDAS Parameters.txt file, OR a directory
                   (auto-finds Parameters.txt / refined_MIDAS_params*.txt)
        pipeline: Pipeline to diagnose against: ff, nf, pf, or ri
        output_format: Output format — 'json' (structured) or 'prompt' (LLM-ready text)

    Returns:
        JSON or text with complete diagnosis including line-level issues,
        parameter specs, and fix suggestions
    """
    try:
        valid, param_path = _resolve_param_file(param_file)
        if not valid:
            return format_result({"tool": "diagnose_parameter_file",
                                  "status": "error", "error": param_path})

        if pipeline not in ("ff", "nf", "pf", "ri"):
            return format_result({"tool": "diagnose_parameter_file",
                                  "status": "error",
                                  "error": f"Invalid pipeline '{pipeline}'. Must be ff, nf, pf, or ri"})

        fmt = "json" if output_format not in ("json", "prompt") else output_format
        args = ["diagnose", param_path, "--path", pipeline, "--format", fmt]

        # APEXA-side handbook trap lint (source of truth: FF/NF Handbooks) —
        # catches silent-corruption rules midas-params doesn't check.
        try:
            traps = _lint_handbook_traps(param_path, pipeline)
        except Exception as _e:
            traps = [{"severity": "info", "key": "_lint",
                      "message": f"handbook trap lint unavailable: {_e}",
                      "section": ""}]

        if fmt == "prompt":
            cli = _find_midas_params_cli()
            if cli is None:
                midas_python = find_midas_python()
                cmd = [midas_python, "-c",
                       "from midas_params.cli import main; import sys; sys.exit(main())"
                       ] + args
            else:
                cmd = [cli] + args
            result = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=60, env=get_midas_env(),
            )
            diag_text = result.stdout
            if traps:
                lines = ["", "## Handbook traps (APEXA — FF/NF Handbook source of truth)"]
                for t in traps:
                    mark = {"error": "⛔", "warning": "⚠"}.get(t["severity"], "ℹ")
                    sec = f" [{t['section']}]" if t.get("section") else ""
                    lines.append(f"{mark} {t['key']}{sec}: {t['message']}")
                diag_text = diag_text + "\n" + "\n".join(lines)
            return format_result({
                "tool": "diagnose_parameter_file",
                "status": "success",
                "param_file": param_path,
                "pipeline": pipeline,
                "format": "prompt",
                "diagnosis": diag_text,
                "handbook_traps": traps,
            })

        diagnosis = _run_midas_params(args)
        return format_result({
            "tool": "diagnose_parameter_file",
            "status": "success",
            "param_file": param_path,
            "pipeline": pipeline,
            "format": "json",
            "diagnosis": diagnosis,
            "handbook_traps": traps,
        })

    except FileNotFoundError:
        return format_result({"tool": "diagnose_parameter_file", "status": "error",
                              "error": "midas-params not installed. Run: pip install -e $MIDAS_PATH/packages/midas_params"})
    except Exception as e:
        return format_result({"tool": "diagnose_parameter_file", "status": "error", "error": str(e)})


# Core MIDAS geometry keys — a .txt carrying a couple of these IS a parameter file,
# regardless of its name (so ps_au.txt / an oddly-named param file is still caught).
_CORE_PARAM_KEYS = {
    "lsd", "wavelength", "bc", "spacegroup", "latticeparameter", "latticeconstant",
    "px", "nrpixels", "nrpixelsy", "nrpixelsz", "omegastart", "omegastep",
    "omegarange", "tx", "ty", "tz",
}


def _looks_like_param_file(p: Path) -> bool:
    """Content sniff: does this .txt hold MIDAS parameter keys? (name-independent)."""
    try:
        keyset = set()
        with p.open(errors="ignore") as fh:
            for i, raw in enumerate(fh):
                if i > 200:                      # params are short; cap the read
                    break
                line = raw.split("#", 1)[0].strip()
                if line:
                    keyset.add(line.split()[0].lower())
    except Exception:
        return False
    # Any FF/NF discriminator, or ≥2 core geometry keys → it's a param file.
    return bool(keyset & (_NF_PARAM_KEYS | _FF_PARAM_KEYS)) or \
        len(keyset & _CORE_PARAM_KEYS) >= 2


def _classify_input(p: Path) -> dict:
    """Read-only, fast classification of a data path (for recommend_workflow).

    Globs + a light HDF5 key peek only — no heavy reads. Distinguishes single
    images, a series directory (with dark_before/after detection and calibrant
    vs sample split), grains/mic/param/CIF/zarr files, and HDF5 layout (incl.
    embedded darks).
    """
    info = {"path": str(p), "exists": p.exists(), "kind": "unknown"}
    if not p.exists():
        return info
    # Strict calibrant test: only True when the name LITERALLY contains a known
    # calibrant token. (_detect_calibrant_from_name defaults to CeO2 and would
    # mislabel every sample as a calibrant.)
    def _explicit_calibrant(stem: str):
        low = stem.lower()
        for nm in _CALIBRANT_DB:
            if nm.lower() in low:
                return nm
        return None
    IMG_PATS = ("*.h5", "*.hdf5", "*.hdf", "*.nxs", "*.tif", "*.tiff",
                "*.ge", "*.ge2", "*.ge3", "*.ge5", "*.cbf")
    if p.is_dir():
        info["kind"] = "directory"
        imgs = sorted({q for pat in IMG_PATS for q in p.glob(pat) if q.is_file()})
        darks = [q for q in imgs if "dark" in q.name.lower()]
        samples = [q for q in imgs if "dark" not in q.name.lower()]
        cal = [q for q in samples if _explicit_calibrant(q.stem)]
        # Param files: MIDAS ships several naming conventions — refined_MIDAS_params*,
        # *Parameters*, and the ps_*.txt style used for NF/FF scan configs (e.g.
        # ps_nfdev.txt). Dedupe while preserving order.
        _pf = []
        for _pat in ("refined_MIDAS_params*.txt", "*[Pp]aram*.txt", "ps_*.txt"):
            _pf += sorted(p.glob(_pat))
        _pf = list(dict.fromkeys(_pf))
        # Subdirectories: a scan collection (…/varexD/<many scan dirs>) keeps its
        # images one level down, so top-level image counts are 0 — record the subdir
        # shape so recommend_workflow can still classify a container directory.
        try:
            subdirs = sorted(q for q in p.iterdir() if q.is_dir())
        except Exception:
            subdirs = []
        info.update({
            "n_images": len(imgs), "n_samples": len(samples), "n_darks": len(darks),
            "has_dark_before": any("dark_before" in q.name.lower() for q in darks),
            "has_dark_after": any("dark_after" in q.name.lower() for q in darks),
            "calibrant_files": [q.name for q in cal[:3]],
            "n_test_samples": sum(1 for q in samples
                                  if q.name.lower().startswith("test") or "_test" in q.name.lower()),
            "sample_example": samples[0].name if samples else (imgs[0].name if imgs else None),
            "sample_first": str(samples[0]) if samples else None,
            "grains_csv": [q.name for q in sorted(p.glob("*[Gg]rains*.csv"))[:3]],
            "mic_files": [q.name for q in sorted(p.glob("*.mic"))[:3]],
            "param_files": [q.name for q in _pf[:3]],
            "n_subdirs": len(subdirs),
            "subdir_examples": [q.name for q in subdirs[:6]],
        })
        return info
    # single file
    suf = p.suffix.lower(); name = p.name.lower()
    info["suffix"] = suf
    info["calibrant"] = _explicit_calibrant(p.stem)
    # Recognize HDF5 by its signature even when its filename is misleading.
    try:
        import h5py
        if h5py.is_hdf5(p):
            suf = ".h5"
            info["format_evidence"] = "HDF5 signature"
    except (ImportError, OSError):
        pass
    if "grains" in name and suf == ".csv":
        info["kind"] = "grains_csv"
    elif suf == ".mic":
        info["kind"] = "mic"
    elif suf == ".cif":
        info["kind"] = "cif"
    elif name.endswith(".zarr.zip"):
        info["kind"] = "zarr_integration"
    elif suf == ".txt" and (("param" in name or "midas" in name)
                            or _looks_like_param_file(p)):
        info["kind"] = "param_file"
    elif suf in (".h5", ".hdf5", ".hdf", ".nxs"):
        info["kind"] = "hdf5_metadata"
        try:
            import h5py
            dsets = []
            with h5py.File(p, "r") as h:
                def _v(n, o):
                    if len(dsets) >= 256:
                        info["inspection_truncated"] = True
                        return True  # bound the number of candidate arrays inspected
                    if (isinstance(o, h5py.Dataset) and o.ndim in (2, 3)
                            and o.dtype.kind in "uif" and all(o.shape)):
                        dsets.append((n, list(o.shape)))
                h.visititems(_v)
            info["hdf5_datasets"] = [{"path": n, "shape": s} for n, s in dsets[:6]]
            info["embedded_dark"] = any("dark" in n.lower() for n, _ in dsets)
            candidates = [n for n, _ in dsets if "dark" not in n.lower()]
            preferred = [n for n in candidates if n.lower().endswith("/data")]
            choices = preferred or candidates
            info["data_location_guess"] = choices[0] if len(choices) == 1 else None
            info["dataset_ambiguous"] = len(choices) > 1
            info["inspection_scope"] = "array structure only; pixel integrity and acquisition completeness unverified"
            if choices:
                info["kind"] = "hdf5_image"
        except Exception as e:
            info["hdf5_peek_error"] = str(e)
            info["kind"] = "unreadable_hdf5"
    elif suf in (".tif", ".tiff", ".cbf"):
        info["kind"] = "tiff_image"
    elif suf in (".ge", ".ge2", ".ge3", ".ge5"):
        info["kind"] = "ge_image"
    return info


# Parameter-file KEYS that are unique to each pipeline (from the MIDAS v11 example
# param files: NF_HEDM/Example/ps_au.txt vs FF_HEDM/Example/Parameters.txt). These
# are the authoritative, name-independent modality signal — a param file's contents
# say what it is regardless of what it's called or where it lives. All lowercased.
_NF_PARAM_KEYS = {
    "ndistances", "nrfilesperdistance", "gridsize", "gridmask", "edgelength",
    "minconfidence", "minfracaccept", "nrorientations", "savensolutions",
    "orienttol", "micfilebinary", "micfiletext", "onlyspotsinfo",
    "globalpositionfirstlayer", "layerthickness", "maxringrad", "lsdtol",
    "lsdrelativetol", "bctol", "tiltstol", "extreduced", "extorig",
    "medfiltradius", "gaussfiltradius", "logmaskradius", "blanketsubtraction",
}
_FF_PARAM_KEYS = {
    "ringthresh", "overallringtoindex", "completeness", "minnrspots",
    "usefriedelpairs", "stepsizeorient", "stepsizepos", "marginradial",
    "margineta", "marginome", "marginradius", "omebinsize", "etabinsize",
    "margabc", "margabg", "nrfilespersweep", "imtransopt", "hbeam", "vsample",
    "tint", "tgap", "upperboundthreshold", "width",
}


def _parse_param_multi(param_path: Path) -> dict:
    """Parse a MIDAS parameter file into {lowercased_key: [value-token-lists]}.

    Keys can repeat (RingThresh, Lsd, …), so every occurrence is kept. Each
    value is the list of whitespace tokens after the key (comments stripped).
    Also returns "_raw_keys" with original-case first-token spellings.
    """
    out: dict = {}
    raw_keys: dict = {}
    try:
        text = param_path.read_text(errors="ignore")
    except Exception:
        return {"_raw_keys": {}}
    for line in text.splitlines():
        s = line.split("#", 1)[0].strip()
        if not s:
            continue
        parts = s.split()
        k = parts[0].lower()
        out.setdefault(k, []).append(parts[1:])
        raw_keys.setdefault(k, parts[0])
    out["_raw_keys"] = raw_keys
    return out


def _lint_handbook_traps(param_path, pipeline: str = "ff", source_h5: str = "") -> list:
    """Check a parameter file against the FF/NF Handbook silent-corruption traps.

    Thin wrapper over the generic, handbook-sourced guardrail engine in
    ``handbook_guardrails.evaluate_param_guardrails``. Returns the same list of
    ``{severity, key, message, section}`` dicts as before (error/warning/info) —
    all call sites (the FF pre-dispatch gate + the two renderers) are unchanged.

    The rules are no longer hand-typed here: unit/degenerate traps come from
    generic primitives fed by facts parsed from ``manuals/FF_Parameters_Reference.md``
    (units/defaults/arity) plus the ``FF_HEDM/Example/Parameters.txt`` recommended
    magnitudes; relational/outcome traps come from a curated, per-rule **cited**
    spec. See ``handbook_guardrails`` for the design. Fail-open to ``[]``.
    """
    try:
        import handbook_guardrails as _hg
        return _hg.evaluate_param_guardrails(param_path, pipeline, source_h5)
    except Exception:
        return []

    return traps


def _read_param_modality(param_path: Path) -> dict:
    """Classify ONE MIDAS parameter file as FF/NF/PF from its KEYS (not its name).

    Reads the first whitespace token of each non-comment line and scores it against
    the NF/FF key sets. Point-focus is a far-field-format file with ``nScans > 1``;
    near-field is decided by NF-only keys or multiple detector distances
    (``nDistances`` / repeated ``Lsd``). Returns
    {"modality": ..., "why": ..., "nf": <count>, "ff": <count>}.
    """
    try:
        text = param_path.read_text(errors="ignore")
    except Exception as e:
        return {"modality": None, "why": f"{param_path.name}: unreadable ({e})",
                "nf": 0, "ff": 0}
    keyset = set()
    n_lsd = 0
    n_scans = None
    n_dist = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()      # strip inline + full-line comments
        if not line:
            continue
        parts = line.split()
        k = parts[0].lower()
        keyset.add(k)
        if k == "lsd":
            n_lsd += 1
        elif k == "nscans" and len(parts) > 1:
            try:
                n_scans = int(float(parts[1]))
            except ValueError:
                pass
        elif k == "ndistances" and len(parts) > 1:
            try:
                n_dist = int(float(parts[1]))
            except ValueError:
                pass
    nf = len(keyset & _NF_PARAM_KEYS)
    ff = len(keyset & _FF_PARAM_KEYS)
    name = param_path.name
    # Point-focus: FF-format scanning file with more than one scan position.
    if n_scans and n_scans > 1:
        return {"modality": "pf",
                "why": f"{name}: nScans={n_scans} (>1 → point-focus/scanning)",
                "nf": nf, "ff": ff}
    multi_dist = (n_dist and n_dist > 1) or n_lsd > 1
    if multi_dist or (nf and nf > ff):
        why = f"{name}: {nf} NF-only key(s)"
        if multi_dist:
            why += f" + {n_dist or n_lsd} detector distances"
        return {"modality": "nf", "why": why, "nf": nf, "ff": ff}
    if ff and ff > nf:
        return {"modality": "ff",
                "why": f"{name}: {ff} FF-only key(s) (RingThresh/indexing/margins)",
                "nf": nf, "ff": ff}
    return {"modality": None, "why": f"{name}: no decisive FF/NF/PF keys",
            "nf": nf, "ff": ff}


def _modality_from_param_files(param_paths) -> dict:
    """Aggregate per-file param classifications into one modality decision.

    PF is decisive if any file scans; otherwise the unambiguous majority of NF/FF
    votes wins. Returns the standard {"modality", "source", "why", ...} shape with
    modality None when the param files carry no decisive keys.
    """
    votes = {"nf": 0, "ff": 0, "pf": 0}
    reasons = []
    for pp in param_paths:
        d = _read_param_modality(pp)
        if d["modality"]:
            votes[d["modality"]] += 1
            reasons.append(d["why"])
    if votes["pf"]:
        return {"modality": "pf", "source": "paramfile", "votes": votes,
                "why": "; ".join(r for r in reasons if "nScans" in r)
                       or "scanning parameter file"}
    cand = {k: v for k, v in (("nf", votes["nf"]), ("ff", votes["ff"])) if v}
    if cand:
        best = max(cand, key=cand.get)
        if list(cand.values()).count(cand[best]) == 1:      # unambiguous majority
            return {"modality": best, "source": "paramfile", "votes": votes,
                    "why": "; ".join(reasons)}
    return {"modality": None, "source": None, "votes": votes,
            "why": "parameter file(s) carry no decisive FF/NF/PF keys"}


# Powder detector-calibration standards (refine Lsd/BC/out-of-plane ty/tz). Au is a
# single-crystal standard used for a DIFFERENT calibration — the IN-PLANE tilt tx,
# which Debye-Scherrer rings can't see — so an Au_FF scan is a geometry-check /
# in-plane-calibration dataset, NOT a sample FF pilot.
_POWDER_CALIBRANTS = {"ceo2", "ceria", "lab6", "si", "al2o3"}
_INPLANE_CALIBRANTS = {"au", "gold", "ruby"}


def _read_param_target(param_path: Path) -> dict:
    """Parse what a MIDAS param file actually points AT: RawFolder / FileStem and,
    from those names, whether the target is a calibration standard.

    Returns {"rawfolder", "filestem", "calibrant", "calib_kind"} where calib_kind is
    "powder" (CeO2/LaB6/Si → detector geometry), "inplane" (Au single-crystal → tx),
    or None (a real sample). calibrant is the matched token, else None.
    """
    raw = filestem = None
    try:
        with param_path.open(errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.split()
                k = parts[0].lower()
                if k == "rawfolder" and len(parts) > 1:
                    raw = parts[1]
                elif k == "filestem" and len(parts) > 1:
                    filestem = parts[1]
    except Exception:
        return {"rawfolder": None, "filestem": None, "calibrant": None,
                "calib_kind": None}
    # Match a calibrant token in the target's basename (FileStem preferred).
    hay = " ".join(x for x in (filestem, (Path(raw).name if raw else None)) if x).lower()
    calib, kind = None, None
    for tok in _POWDER_CALIBRANTS:
        if tok in hay:
            calib, kind = tok, "powder"
            break
    if not calib:
        # Whole-word only for short tokens like "au" (avoid matching "gauss", "aug").
        toks = set(re.split(r"[^a-z0-9]+", hay))
        for tok in _INPLANE_CALIBRANTS:
            if tok in toks:
                calib, kind = tok, "inplane"
                break
    return {"rawfolder": raw, "filestem": filestem, "calibrant": calib,
            "calib_kind": kind}


# Whole-word modality tags — the FALLBACK signal used only when goal, parameter-file
# contents, and reconstruction outputs are all silent. Literal near-/far-field /
# point-focus markers plus the "nfdev" development-dir convention. (Detector-family
# guessing is deliberately excluded: Varex/GE/Dexela panels serve both FF and NF.)
_NF_TOKENS = {"nf", "nfdev", "nearfield", "nfhedm"}
_FF_TOKENS = {"ff", "farfield", "ffhedm"}
_PF_TOKENS = {"pf", "pointfocus", "pfhedm", "scanning"}


def _infer_hedm_modality(p: Path, info: dict, goal: str = "") -> dict:
    """Infer FF vs NF vs PF from the goal first, then data-side signals.

    Goal keywords win when present. Otherwise decide from the DATA — in order:
    (2) the parameter file's own KEYS (read the file, authoritative — a param file's
    contents say what pipeline it is regardless of name/location), (3) reconstruction
    output already on disk (.mic → NF), then the name-based fallbacks: (4) whole-word
    modality tokens in the path components, (5) a child-name majority (a container of
    scan dirs). Returns {"modality": "ff"|"nf"|"pf"|None, "source": ..., "why": ...};
    modality is None only when nothing is decisive, and the caller keeps FF as the
    documented default (but flags it as a fallback, not evidence).
    """
    import re
    g = (goal or "").lower()

    # 1) Explicit goal keyword wins (check NF/PF before FF).
    if re.search(r"\bnf\b", g) or any(k in g for k in
                                      ("near-field", "near field", "nearfield")):
        return {"modality": "nf", "source": "goal", "why": "goal names near-field"}
    if re.search(r"\bpf\b", g) or any(k in g for k in
                                      ("point-focus", "point focus", "pointfocus", "scanning")):
        return {"modality": "pf", "source": "goal",
                "why": "goal names point-focus/scanning"}
    if re.search(r"\bff\b", g) or any(k in g for k in
                                      ("far-field", "far field", "farfield")):
        return {"modality": "ff", "source": "goal", "why": "goal names far-field"}

    def _toks(strings):
        out = set()
        for s in strings:
            out.update(t for t in re.split(r"[^a-z0-9]+", s.lower()) if t)
        return out

    # 2) READ the parameter file(s) and classify from their keys — the authoritative
    #    signal. This is what makes recommend_workflow decide from data, not names.
    param_paths = []
    if p.is_dir():
        param_paths = [p / n for n in (info.get("param_files") or []) if n]
    elif info.get("kind") == "param_file" or p.suffix.lower() == ".txt":
        param_paths = [p]
    if param_paths:
        pm = _modality_from_param_files(param_paths)
        if pm.get("modality"):
            return pm

    # 3) Reconstruction output already present → decisive.
    if info.get("mic_files"):
        return {"modality": "nf", "source": "data",
                "why": f".mic reconstruction output present ({info['mic_files'][0]})"}

    # 4) Whole-word modality tokens in the path components (+ multiword substrings).
    pl = str(p).lower()
    path_toks = _toks(list(p.parts) + [p.name])
    nf = bool(path_toks & _NF_TOKENS) or any(s in pl for s in ("near-field", "near_field", "nearfield"))
    pf = bool(path_toks & _PF_TOKENS) or any(s in pl for s in ("point-focus", "point_focus", "pointfocus"))
    ff = bool(path_toks & _FF_TOKENS) or any(s in pl for s in ("far-field", "far_field", "farfield"))
    hits = [m for m, on in (("nf", nf), ("pf", pf), ("ff", ff)) if on]
    if len(hits) == 1:
        m = hits[0]
        return {"modality": m, "source": "path",
                "why": f"'{m}' signalled by the data path"}

    # 5) Child-name majority (e.g. many *_scans* NF dirs beside one Au_FF reference).
    fam = {"nf": 0, "ff": 0, "pf": 0}
    if p.is_dir():
        try:
            for c in p.iterdir():
                ct = _toks([c.name])
                if ct & _NF_TOKENS:
                    fam["nf"] += 1
                if ct & _FF_TOKENS:
                    fam["ff"] += 1
                if ct & _PF_TOKENS:
                    fam["pf"] += 1
        except Exception:
            pass
    best = max(fam, key=fam.get)
    if fam[best] > 0 and list(fam.values()).count(fam[best]) == 1:
        return {"modality": best, "source": "children",
                "why": f"{fam[best]} child item(s) tagged '{best}'"}

    return {"modality": None, "source": None,
            "why": "no explicit FF/NF/PF signal in goal, path, or contents"}


# Map _infer_hedm_modality output → capsule id (guarded by has_technique at use).
_MODALITY_TO_CAPSULE = {"ff": "ff-hedm", "nf": "nf-hedm", "pf": "pf-hedm"}

# Curated, CITED data-signature discriminators for the non-HEDM techniques. Each
# entry is inert until its capsule is vendored (gated on has_technique) and is
# superseded automatically if a capsule ships a machine-readable
# '## Data signatures' table (capsule_registry.signatures() wins by precedence).
#   goal   : distinctive goal substrings (unambiguous — NOT the shared
#            'calibrate'/'integrate' words, which are handled in the fallback)
#   files  : fnmatch globs of config/output filenames that mark the technique
#   tokens : whole-word path/dir/file name tokens
#   cite   : the capsule doc + lines the signature is drawn from
# NOTE: calibrate-integrate is matched ONLY on its distinctive config filenames,
# never on RhoD/RBinSize/EtaBinSize — those integration keys also appear inside FF
# param files, so keying on them would steal FF datasets (this step runs before
# the FF/NF/PF check). Filenames like paramstest_v2.txt / midas_calibrate.par are
# unambiguous.
_TECHNIQUE_SIGNATURES = {
    "tomo": {
        "goal": ["tomo", "tomography", "tomocupy", "sinogram"],
        "files": ["tomocupy_args.yml", "*_TomoFastScan.dat", "BEST_SHIFT_*"],
        "tokens": ["tomo", "tomocupy"],
        "cite": "tomo/ENVELOPE.md:24-28,64",
    },
    "xrd-ct": {
        "goal": ["xrd-ct", "xrdct", "diffraction tomography"],
        "files": ["cake_cache*.h5", "geometry_for_dt.json", "ps_dt.txt"],
        "tokens": ["xrdct"],
        "cite": "xrd-ct/ENVELOPE.md:1-5; README.md:13",
    },
    "dct-tt": {
        "goal": ["dct", "topotomo", "topo-tomo", "diffraction contrast tomography"],
        "files": [],
        "tokens": ["dct", "topotomo"],
        "cite": "dct-tt/README.md:15-25,53-60",
    },
    "calibrate-integrate": {
        "goal": [],   # shared 'calibrate'/'integrate' words → _SHARED_PHASE_GOAL fallback
        "files": ["midas_calibrate.par", "paramstest_v2.txt", "exp_setup.yml"],
        "tokens": [],
        "cite": "calibrate-integrate/README.md:158-255; ENVELOPE.md:12-14",
    },
    "dfxm": {
        "goal": ["dfxm", "dark-field x-ray", "dark field x-ray"],
        "files": [],
        "tokens": ["dfxm"],
        "cite": "dfxm/ENVELOPE.md; phase-0-survey.md",
    },
}

# Shared-phase goal keywords → capsule, tried ONLY after the FF/NF/PF check comes
# up empty. Calibration/integration is a phase *within* ff/nf/pf, so a goal like
# "calibrate the FF detector" must resolve to ff-hedm (via _infer_hedm_modality),
# not to the standalone calibrate-integrate technique.
_SHARED_PHASE_GOAL = {"calibrate-integrate": ["calibrat", "integrat", "caking", "azimuthal"]}


def _infer_technique(p: Path, info: dict, goal: str = "") -> dict:
    """Recognize the analysis TECHNIQUE (capsule id) from the goal + raw data.

    Generalizes _infer_hedm_modality (FF/NF/PF only) to every vendored capsule by
    WRAPPING it — all existing FF/NF/PF behavior is preserved. Precedence:
      1. distinctive goal keywords for tomo / xrd-ct / dct-tt / dfxm
      2. data-file / path-token signatures (a capsule's own signatures() table if
         it ships one, else the curated, cited _TECHNIQUE_SIGNATURES dict)
      3. FF/NF/PF via _infer_hedm_modality → _MODALITY_TO_CAPSULE
      4. shared-phase goal fallback (calibrate/integrate) — only if 1-3 are empty
      5. None (caller keeps its documented default)
    Every capsule id is gated on capsule_registry.has_technique, so an entry is
    inert until that capsule is vendored. Returns
    {"technique": <id|None>, "source", "why"}. Fail-open on any error.
    """
    try:
        import capsule_registry as _cr
    except Exception:
        return {"technique": None, "source": None, "why": "capsule_registry unavailable"}
    try:
        import fnmatch
        g = (goal or "").lower()
        _ok = _cr.has_technique

        # Candidate filenames (bounded) + name tokens from the path + children.
        names: list = []
        try:
            if p.is_dir():
                names = [c.name for c in list(p.iterdir())[:4000]]
            elif p.exists():
                names = [p.name]
        except Exception:
            names = []
        name_toks: set = set()
        for nm in names + list(p.parts):
            name_toks.update(t for t in re.split(r"[^a-z0-9]+", nm.lower()) if t)

        # 1) Distinctive goal keywords (calibrate-integrate has none here).
        for tech, sig in _TECHNIQUE_SIGNATURES.items():
            if _ok(tech) and any(kw in g for kw in sig.get("goal", [])):
                return {"technique": tech, "source": "goal", "why": f"goal names {tech}"}

        # 2) Data signatures — a capsule's own table wins, else the curated dict.
        for tech, sig in _TECHNIQUE_SIGNATURES.items():
            if not _ok(tech):
                continue
            try:
                if _cr.signatures(tech):   # future upstream schema; [] today
                    # Upstream declares its own signatures → let it drive via the
                    # generic accessor. (No capsule ships this yet.)
                    ups = " ".join(s.get("signature", "") for s in _cr.signatures(tech)).lower()
                    if any(nm.lower() in ups or nm.lower() in g for nm in names):
                        return {"technique": tech, "source": "data",
                                "why": f"capsule-declared signature ({tech})"}
            except Exception:
                pass
            for gl in sig.get("files", []):
                if any(fnmatch.fnmatch(nm, gl) for nm in names):
                    return {"technique": tech, "source": "data",
                            "why": f"file signature '{gl}' present ({sig['cite']})"}
            toks = set(sig.get("tokens", []))
            if toks and (name_toks & toks):
                hit = sorted(name_toks & toks)[0]
                return {"technique": tech, "source": "path",
                        "why": f"'{hit}' token in the data path ({sig['cite']})"}

        # 3) FF/NF/PF — the existing, unchanged classifier.
        mod = _infer_hedm_modality(p, info, goal)
        if mod.get("modality"):
            cap = _MODALITY_TO_CAPSULE.get(mod["modality"])
            if cap and _ok(cap):
                return {"technique": cap, "source": mod.get("source") or "data",
                        "why": mod.get("why") or f"{mod['modality']} data"}

        # 4) Shared-phase goal fallback — only reached when nothing above matched.
        for tech, kws in _SHARED_PHASE_GOAL.items():
            if _ok(tech) and any(kw in g for kw in kws):
                return {"technique": tech, "source": "goal",
                        "why": f"goal names {tech} (no HEDM modality signalled)"}

        return {"technique": None, "source": None,
                "why": "no decisive technique signal in goal, path, or contents"}
    except Exception as e:
        return {"technique": None, "source": None, "why": f"infer error: {e}"}


# Grouped, grounded capability summary (real tool names) — returned when
# recommend_workflow is called with no path, or the user asks "what can you do".
_CAPABILITY_GROUPS = {
    "Calibrate detector geometry": [
        "midas_auto_calibrate — refine Lsd/beam-center/tilts from a CeO2/LaB6/Si ring image (→ refined_MIDAS_params*.txt)",
        "run_ff_calibration — CalibrantOMP FF calibration from a param file",
        "estimate_parameters_from_image — first-guess Lsd/BC from measured ring radii",
    ],
    "Integrate 2D → 1D": [
        "midas_integrate_series — a SERIES of separate files in ONE call (auto dark-match, xye/fxye per sample)",
        "midas_batch_integrate — a frame RANGE inside one file",
        "midas_integrate_2d_to_1d — a single image",
    ],
    "FF / NF / PF HEDM": [
        "run_ff_hedm_full_workflow — full FF grain reconstruction (→ Grains.csv)",
        "run_nf_hedm_reconstruction / convert_nf_to_dream3d / extract_grain_centroids",
        "run_pf_hedm_workflow, run_forward_simulation, match_grains, calculate_misorientation",
    ],
    "Phase / strain / refinement": [
        "run_gsas_refinement — Rietveld/lattice refinement from an integrated pattern + CIF",
        "compute_grain_stress, get_material_stiffness, correct_d0_equilibrium, analyze_slip_systems",
        "fetch_cif_from_mp, get_material_properties, read_grains_summary",
    ],
    "Inspect / validate / advise": [
        "recommend_workflow — inspect data and recommend the next tool + parameters (this tool)",
        "inspect_dataset_file, validate_parameter_file, diagnose_parameter_file, get_typical_hedm_parameters",
    ],
    "Visualize": [
        "run_midas_viewer — caked heatmaps, lineouts, calibrant/peak overlays",
    ],
}


# Map a recommended tool → the Agent Skill (.agents/skills/<name>/SKILL.md) that
# documents its exact v11 flags/paths/outputs. recommend_workflow attaches the
# right skill to every recommendation so the agent loads the canonical procedure
# (not just the tool) when the user exposes data. First token of the tool string
# is matched, so "read_grains_summary / compute_grain_stress" resolves on the head.
# tool name -> Agent Skill dir. Single source of truth lives in skill_registry
# (also imported by the agent loop, which pre-loads the SKILL.md body into a
# specialist's system prompt). Imported here so recommend_workflow keeps naming
# the right skill without the map drifting between the two consumers.
from skill_registry import SKILL_FOR_TOOL as _SKILL_FOR_TOOL


# One-line index of the Agent Skills, returned in the capability summary so the
# agent knows which procedure doc to load for each task class.
_SKILL_INDEX = {
    "midas-calibrate": "Detector-geometry calibration (Lsd, beam center, in-plane/out-of-plane tilts tx/ty/tz) from a CeO2/LaB6/Si calibrant",
    "midas-integrate": "2D→1D azimuthal integration / caking (single image, frame range, or a whole series)",
    "midas-ff-hedm": "Far-field HEDM grain reconstruction via the unified midas-pipeline (→ Grains.csv)",
    "midas-ffpipeline": "Differentiable PyTorch FF-HEDM pipeline + per-grain lattice refinement (checkpoint/resume, multi-GPU)",
    "midas-hedm": "Full HEDM umbrella — FF/NF/PF reconstruction, grain matching, misorientation, forward simulation, stress/slip",
    "midas-gsasii": "GSAS-II peak fitting / Rietveld & lattice refinement on integrated patterns + a CIF",
    "midas-validate": "Validate/diagnose MIDAS parameter files & datasets; inspect geometry before a heavy run",
    "midas-visualize": "Caked heatmaps, lineouts, calibrant/peak overlays, HEDM grain maps",
    "motor-control": "EPICS motor control (position, move, jog, tweak, home) at APS beamlines",
}


def _skill_for(tool: str) -> str:
    """Resolve the Agent Skill for a recommendation's tool string (first token)."""
    if not tool:
        return None
    head = tool.strip().split()[0].split("/")[0].strip()
    return _SKILL_FOR_TOOL.get(head)


def _attach_skills(recs: list) -> list:
    """Annotate each recommendation dict with its 'skill' (in place, then return)."""
    for r in recs:
        if isinstance(r, dict) and "skill" not in r:
            sk = _skill_for(r.get("tool", ""))
            if sk:
                r["skill"] = sk
    return recs


@mcp.tool()
async def recommend_workflow(path: str = "", goal: str = "") -> str:
    """Inspect input data and recommend the APEXA tool + parameters to run next.

    READ-ONLY advisory — nothing is executed. Classifies what `path` is (single
    image, a series directory, calibrant, HDF5 with/without embedded dark, grains
    file, param file, CIF, zarr), then returns a GROUNDED recommendation: the
    primary tool to call, its key parameters (dark scheme, HDF5 data location,
    compute tier from frame count), a suggested output location, 1–2 alternatives
    with trade-offs, and the natural next step. Use this to answer "what should I
    do with this data?" or "what can you do?" BEFORE committing to a heavy run.

    Args:
        path: file or directory to inspect. Empty → return a capability summary.
        goal: optional steer — "calibrate" / "integrate" / "index" / "refine" /
              "convert" — biases which recommendation is ranked first.
    """
    try:
        if not path:
            return format_result({
                "tool": "recommend_workflow", "status": "success",
                "mode": "capability_summary",
                "capabilities": _CAPABILITY_GROUPS,
                "skills": _SKILL_INDEX,
                "hint": "Call recommend_workflow with a path to a file or directory "
                        "for a data-specific recommendation. Each capability maps to "
                        "an Agent Skill (see 'skills') carrying the exact v11 procedure.",
            })
        p = Path(path).expanduser().absolute()
        info = _classify_input(p)
        if not info["exists"]:
            return format_result({"tool": "recommend_workflow", "status": "error",
                                  "error": f"path not found: {p}"})

        recs = []          # ranked list of {tool, why, params, output, alternative}
        kind = info["kind"]
        g = (goal or "").lower()

        if kind == "directory":
            ns = info["n_samples"]
            if info["calibrant_files"] and (ns <= 5 or "calibrat" in g):
                recs.append({
                    "tool": "midas_auto_calibrate",
                    "why": f"calibrant image(s) present ({', '.join(info['calibrant_files'])})",
                    "params": {"image_file": "<the calibrant image>",
                               "output_dir": "<where to write refined_MIDAS_params*.txt>"},
                    "note": "energy/pixel auto-detected from filename; dark auto-resolved.",
                })
            # HEDM frames are not powder patterns: integrating near-field (or far-field)
            # rotation frames to 1D lineouts is not a meaningful analysis. A rollett_dec26
            # nf/ folder of ten test_NF TIFFs was recommended midas_integrate_series
            # because the HEDM branch below requires a parameter file.
            hedm_mod = (_infer_hedm_modality(p, info, goal)
                        if ns >= 2 and not info.get("param_files") else {})
            powder_goal = any(k in g for k in ("integrat", "powder", "lineout", "cake"))
            hedm_frames = (hedm_mod.get("modality") in ("nf", "ff", "pf")
                           and hedm_mod.get("source") in ("goal", "data", "path", "children")
                           and not powder_goal)
            if hedm_frames:
                technique = f"{hedm_mod['modality']}-hedm"
                rec = {
                    "tool": f"learn_technique('{technique}')",
                    "why": (f"{ns} image(s) look like {hedm_mod['modality'].upper()}-HEDM frames "
                            f"({hedm_mod.get('why', 'path evidence')}) and no MIDAS parameter "
                            "file is present"),
                    "note": ("Reconstruction needs the full rotation scan, a parameter file and a "
                             "calibrated geometry for this detector. Integrating HEDM frames to 1D "
                             "patterns is not a meaningful analysis."),
                    "capsule_technique": technique,
                }
                n_test = info.get("n_test_samples", 0)
                if n_test and n_test == ns:
                    rec["frames_note"] = (f"All {ns} file(s) are named 'test…': these look like "
                                          "test or alignment shots, not a rotation scan.")
                recs.append(rec)
            elif ns >= 2:
                dark_kind = ("after" if info["has_dark_after"]
                             else "before" if info["has_dark_before"] else "any")
                dark_source = "file" if info["n_darks"] else "none"
                plan = _pick_compute_target(n_frames=ns, megapixels=8.3)
                recs.append({
                    "tool": "midas_integrate_series",
                    "why": f"{ns} sample files → integrate the whole series in one call",
                    "params": {"image_dir": str(p),
                               "dark_source": dark_source, "dark_kind": dark_kind,
                               "result_folder": "<an analysis folder you choose, outside the raw-data directory>",
                               "compute_target": plan["target"]},
                    "output": "writes xye/ + fxye/ per sample (darks excluded automatically)",
                    "compute": plan,
                    "alternative": "midas_batch_integrate — only if all frames live INSIDE one file",
                })
            if info["grains_csv"]:
                recs.append({"tool": "read_grains_summary / compute_grain_stress",
                             "why": f"grains file(s) present: {', '.join(info['grains_csv'])}"})
                recs.append({
                    "tool": "midas-joint-ff-calibrate grain-tx",
                    "why": "single-crystal spots in Grains.csv make the IN-PLANE tilt tx "
                           "refinable — it is invisible to powder calibration",
                    "note": "in-plane tx (rotation about the beam) is NOT observable from "
                            "Debye-Scherrer rings; refine it post-reconstruction from these "
                            "grains (angular loss, >=50 grains). MIDAS CLI — not yet wrapped "
                            "as an APEXA @mcp.tool (tracked gap).",
                    "manual_step": True,
                })
            # FF/NF/PF-HEDM: a MIDAS parameter file + rotation frames (or a
            # collection of scan subdirectories) → grain reconstruction is on the
            # table. Modality is decided DATA-FIRST — reconstruction outputs, then
            # path tokens (…/nfdev_jul26/…), then a child-name majority — with goal
            # keywords overriding. This stops near-field data being misrouted to the
            # far-field default. (A container dir has its frames one level down, so
            # accept n_subdirs when there are no top-level images.)
            if info.get("param_files") and (ns >= 1 or info.get("n_subdirs")):
                mod = _infer_hedm_modality(p, info, goal)
                modality = mod["modality"]
                # Rank grains first when asked OR when the data itself points at a
                # modality (positive evidence, not the bare fallback).
                wants_grains = (
                    any(k in g for k in ("hedm", "ff", "nf", "pf", "grain", "index",
                                         "reconstruct", "orientation", "refine"))
                    or mod["source"] in ("data", "path", "children"))
                pf = info["param_files"][0]
                frames_note = (f"{ns} rotation frame(s)" if ns >= 1
                               else f"{info.get('n_subdirs')} scan subdirectorie(s)")

                # What do the param files TARGET (RawFolder/FileStem), and is that a
                # calibration standard? An Au single-crystal FF scan is an in-plane
                # (tx) calibration dataset, NOT a sample — so don't pilot on it.
                param_targets = {nm: _read_param_target(p / nm)
                                 for nm in info["param_files"]} if p.is_dir() else {}
                chosen_tgt = param_targets.get(pf, {})
                try:
                    subdir_names = ([q.name for q in sorted(p.iterdir()) if q.is_dir()]
                                    if p.is_dir() else [])
                except Exception:
                    subdir_names = []

                def _is_cal_dir(nm):
                    low = nm.lower()
                    return low in ("cali", "calib", "calibration") or "calibrant" in low
                cal_dir = next((n for n in subdir_names if _is_cal_dir(n)), None)
                # Sample FF folders = *_FF_* subdirs that are NOT a calibrant/dark.
                sample_ffs = []
                for n in subdir_names:
                    low = n.lower()
                    if "dark" in low or _is_cal_dir(n):
                        continue
                    toks = set(re.split(r"[^a-z0-9]+", low))
                    if toks & (_POWDER_CALIBRANTS | _INPLANE_CALIBRANTS):
                        continue
                    if "ff" in toks:
                        sample_ffs.append(n)
                # A param file whose target is a real sample (not a calibrant), if any.
                sample_param = next((n for n in info["param_files"]
                                     if param_targets.get(n, {}).get("calib_kind") is None),
                                    None)

                if modality is None:
                    hedm_rec = {
                        "tool": "inspect_dataset_file",
                        "why": "FF/NF/PF modality is unresolved; inspect detector metadata "
                               "and acquisition geometry before choosing reconstruction",
                        "params": {"dataset_file": "<representative raw detector file>"},
                        "requires": ["confirmed modality", "rotation axis and units",
                                     "detector geometry", "matching parameter file"],
                    }
                elif modality == "nf":
                    hedm_rec = {
                        "tool": "run_nf_hedm_reconstruction",
                        "why": f"near-field data — {mod['why']} — + parameter file ({pf}) "
                               f"→ spatial grain map",
                        "params": {"param_file": f"<{pf}>",
                                   "result_folder": "<output dir>"},
                        "output": "LayerNr_*/<MicFileText>.mic (voxel grain map) "
                                  "+ *_consolidated.h5 → convert_nf_to_dream3d",
                        "next_step": "validate_parameter_file(pipeline='nf') first; "
                                     "inspect one scan subdir with inspect_dataset_file "
                                     "to confirm frames/omega before the full run",
                        "alternative": "run_ff_hedm_full_workflow — only if this is actually far-field",
                    }
                elif modality == "pf":
                    hedm_rec = {
                        "tool": "run_pf_hedm_workflow",
                        "why": f"point-focus/scanning data — {mod['why']} — + parameter file ({pf})",
                        "params": {"param_file": f"<{pf}>",
                                   "result_folder": "<where to write per-layer Grains.csv>"},
                        "output": "LayerNr_*/Grains.csv + v_map.h5",
                        "alternative": "run_ff_hedm_full_workflow (far-field) | "
                                       "run_nf_hedm_reconstruction (near-field)",
                    }
                elif chosen_tgt.get("calib_kind") == "inplane":
                    # The chosen param file targets an Au single-crystal dataset →
                    # this is an IN-PLANE (tx) calibration run, not a sample pilot.
                    _tgt = chosen_tgt.get("filestem") or chosen_tgt.get("rawfolder") or "Au"
                    hedm_rec = {
                        "tool": "run_ff_hedm_full_workflow",
                        "role": "in-plane (tx) calibration / geometry check",
                        "why": f"{pf} targets an Au single-crystal dataset ({_tgt}) — this is "
                               f"an IN-PLANE (tx) calibration / geometry-check run, NOT a "
                               f"sample FF pilot",
                        "params": {"param_file": f"<{pf}>",
                                   "result_folder": "<in-plane-calibration output>"},
                        "note": "run AFTER powder detector calibration (CeO2/LaB6 → Lsd/BC + "
                                "out-of-plane ty/tz); the Au grains refine the in-plane tilt "
                                "tx that Debye-Scherrer rings cannot see. Do not treat these "
                                "grains as sample science.",
                    }
                else:
                    ff_why = (f"far-field data — {mod['why']} — " if mod["modality"] == "ff"
                              else "no explicit FF/NF/PF signal — FF is the DEFAULT, not a "
                                   "detection (pass goal='nf'/'pf' or check the data path if "
                                   "this is near-field/point-focus) — ")
                    hedm_rec = {
                        "tool": "run_ff_hedm_full_workflow",
                        "why": f"{ff_why}+ parameter file ({pf}) + {frames_note} "
                               f"→ full FF-HEDM grain reconstruction",
                        "params": {"param_file": f"<{pf}>",
                                   "result_folder": "<where to write Grains.csv>",
                                   "refine_backend": "c-omp"},
                        "output": "Grains.csv (grain centroid / orientation / strain)",
                        "alternative": "run_nf_hedm_reconstruction (near-field grain map) | "
                                       "run_pf_hedm_workflow (point-focus scanning)",
                    }
                hedm_rec["modality_inference"] = mod
                recs.insert(0, hedm_rec) if wants_grains else recs.append(hedm_rec)

                # For FF containers, add the ACTUAL sample pilot + calibrate-first
                # steps so the container isn't presented as one monolithic Au run.
                if modality == "ff" and sample_ffs:
                    _sp = sample_param or pf
                    _sp_note = ("" if sample_param else
                                " (both param files here target the Au calibration dataset — "
                                "copy one and set RawFolder/FileStem to the sample)")
                    recs.insert(0, {
                        "tool": "run_ff_hedm_full_workflow",
                        "role": "sample FF-HEDM pilot",
                        "why": "real FF-HEDM pilot — run on an actual sample folder, not the "
                               "Au in-plane-calibration dataset",
                        "params": {"param_file": f"<{_sp}{_sp_note}>",
                                   "data_file": f"<raw detector file within {sample_ffs[0]}>",
                                   "result_folder": "<Grains.csv output>",
                                   "refine_backend": "c-omp"},
                        "sample_candidates": sample_ffs[:6],
                        "output": "Grains.csv (grain centroid / orientation / strain)",
                    })
                if cal_dir or any(t.get("calib_kind") == "powder"
                                  for t in param_targets.values()):
                    recs.insert(0, {
                        "tool": "midas_auto_calibrate",
                        "role": "detector calibration (do first)",
                        "why": ("calibrate detector geometry first"
                                + (f" — '{cal_dir}/' calibration folder present" if cal_dir
                                   else "")),
                        "params": {"image_file": f"<CeO2/LaB6 image in {cal_dir or 'cali'}/>"},
                        "note": "powder standard → Lsd/BC + out-of-plane tilts ty/tz; the "
                                "in-plane tilt tx is refined afterwards from the Au "
                                "single-crystal FF scan.",
                    })
        elif kind == "hdf5_image":
            dl = info.get("data_location_guess")
            dsrc = "embedded" if info.get("embedded_dark") else "file"
            if dl is None or info.get("inspection_truncated"):
                recs.append({
                    "tool": "inspect_dataset_file",
                    "why": "multiple detector arrays or truncated inspection; select the detector dataset before integration",
                    "params": {"dataset_file": str(p)},
                    "requires": ["explicit detector dataset path", "confirmed geometry and units"],
                })
            else:
                recs.append({
                "tool": "midas_integrate_series (image_dir=parent) or midas_integrate_2d_to_1d",
                "why": "HDF5 detector image",
                "params": {"data_location": dl,
                           "dark_source": dsrc,
                           **({"dark_location": next((d["path"] for d in info.get("hdf5_datasets", [])
                                                      if "dark" in d["path"].lower()), None)}
                              if dsrc == "embedded" else {})},
                "note": f"HDF5 datasets: {[d['path'] for d in info.get('hdf5_datasets', [])]}",
                })
            if info.get("calibrant"):
                _cal = info["calibrant"]
                _powder = _cal in ("CeO2", "LaB6", "Si", "Al2O3")
                recs.insert(0, {
                    "tool": "midas_auto_calibrate",
                    "why": f"filename looks like a {_cal} calibrant",
                    "note": (f"{_cal} is a standard powder calibrant → refines Lsd/BC "
                             "+ OUT-OF-PLANE tilts ty/tz (in-plane tx is not powder-"
                             "observable; see the tx note below)." if _powder else
                             f"{_cal} is a single-crystal standard → used for NF "
                             "beam-position calibration (gui/nf_qt.py), not FF powder "
                             "geometry. For FF powder use CeO2/LaB6/Si."),
                })
        elif kind in ("tiff_image", "ge_image"):
            if info.get("calibrant"):
                _cal = info["calibrant"]
                _powder = _cal in ("CeO2", "LaB6", "Si", "Al2O3")
                recs.append({
                    "tool": "midas_auto_calibrate",
                    "why": f"{_cal} calibrant image",
                    "note": ("powder standard → Lsd/BC + out-of-plane ty/tz" if _powder
                             else f"{_cal} single-crystal standard → NF beam-position "
                                  "calibration, not FF powder geometry"),
                })
            recs.append({"tool": "midas_integrate_2d_to_1d",
                         "why": "single 2D image → 1D pattern",
                         "alternative": "batch_convert_ge_to_tiff first if downstream needs TIFF"})
        elif kind == "grains_csv":
            recs.append({"tool": "read_grains_summary",
                         "why": "grain table → summary, then compute_grain_stress / analyze_slip_systems"})
            recs.append({
                "tool": "midas-joint-ff-calibrate grain-tx",
                "why": "refine the IN-PLANE tilt tx from these single-crystal grains "
                       "(powder calibration cannot see tx)",
                "note": "in-plane tx (about the beam axis) is invisible to Debye-Scherrer "
                        "rings; it is refined from grain spots via angular loss (>=50 grains). "
                        "MIDAS CLI — not yet an APEXA @mcp.tool (tracked gap).",
                "manual_step": True,
            })
        elif kind == "mic":
            recs.append({"tool": "extract_grain_centroids / convert_nf_to_dream3d",
                         "why": "NF .mic reconstruction output"})
        elif kind == "cif":
            recs.append({"tool": "run_gsas_refinement",
                         "why": "CIF phase → pair with an integrated pattern (.xy/.xye/.zarr.zip) to refine"})
        elif kind == "zarr_integration":
            recs.append({"tool": "run_gsas_refinement",
                         "why": "zarr integration output → refine with a CIF",
                         "alternative": "run_midas_viewer — caked heatmap + lineout"})
        elif kind == "param_file":
            # Read the file's KEYS to decide which pipeline it belongs to, then
            # recommend validating against THAT pipeline and running it.
            pm = _modality_from_param_files([p])
            pipe = pm.get("modality") or "ff"
            recs.append({
                "tool": "validate_parameter_file → diagnose_parameter_file",
                "why": "MIDAS parameter file → validate before using it in a pipeline",
                "params": {"param_file": str(p), "pipeline": pipe},
                "modality_inference": pm,
            })
            if pm.get("modality") == "nf":
                recs.append({
                    "tool": "run_nf_hedm_reconstruction",
                    "why": f"parameter file reads as near-field — {pm['why']}",
                    "params": {"param_file": str(p),
                               "result_folder": "<output dir>"},
                    "output": "LayerNr_*/<MicFileText>.mic + *_consolidated.h5",
                })
            elif pm.get("modality") == "pf":
                recs.append({
                    "tool": "run_pf_hedm_workflow",
                    "why": f"parameter file reads as point-focus/scanning — {pm['why']}",
                    "params": {"param_file": str(p),
                               "result_folder": "<where to write per-layer Grains.csv>"},
                    "output": "LayerNr_*/Grains.csv + v_map.h5",
                })
            elif pm.get("modality") == "ff":
                recs.append({
                    "tool": "run_ff_hedm_full_workflow",
                    "why": f"parameter file reads as far-field — {pm['why']}",
                    "params": {"param_file": str(p),
                               "data_file": "<.analysis.MIDAS.zip zarr>",
                               "result_folder": "<where to write Grains.csv>"},
                    "output": "Grains.csv / IndexBest.bin",
                })
        else:
            recs.append({"tool": "inspect_dataset_file",
                         "why": "unrecognized type — inspect to extract geometry/metadata first"})

        _attach_skills(recs)
        skills_used = sorted({r["skill"] for r in recs if isinstance(r, dict) and r.get("skill")})
        # Recognize the analysis TECHNIQUE from goal + raw data (generic across all
        # vendored capsules). This machine-readable field is the bridge that lets the
        # agent loop inject the right MIDAS methodology (spine + halt checklist)
        # immediately after this first classification — before calibrate/integrate/
        # workflow tools fire. Additive; never renames/removes an existing field.
        _tech = _infer_technique(p, info, goal)
        return format_result({
            "tool": "recommend_workflow", "status": "success",
            "mode": "recommendation",
            "input": info,
            "goal": goal or None,
            "capsule_technique": _tech.get("technique"),
            "technique_source": _tech.get("source"),
            "technique_why": _tech.get("why"),
            "recommendations": recs,
            "skills": skills_used,
            "note": "Advisory only — nothing was run. Each recommendation names the "
                    "Agent Skill (.agents/skills/<name>) with the exact v11 flags, "
                    "paths, and outputs — load it before running. Confirm parameters "
                    "+ output location, then call the recommended tool with "
                    "result_folder/output_dir set to where you want the output.",
        })
    except Exception as e:
        return format_result({"tool": "recommend_workflow", "status": "error", "error": str(e)})


@mcp.tool()
async def inspect_dataset_file(
    dataset_file: str
) -> str:
    """Auto-extract parameters from a raw dataset file.

    Reads GE, HDF5, Zarr, or TIFF files and extracts detector geometry,
    beam energy, pixel size, image dimensions, and other parameters
    embedded in the file headers or metadata. Useful for pre-populating
    parameter files or verifying consistency.

    Args:
        dataset_file: Path to data file (GE2/GE3/GE5, HDF5, Zarr, TIFF)

    Returns:
        JSON with extracted parameters, confidence levels, and sources
    """
    try:
        valid, dataset_path = validate_file(dataset_file)
        if not valid:
            return format_result({"tool": "inspect_dataset_file",
                                  "status": "error", "error": dataset_path})

        report = _run_midas_params(["inspect", dataset_path, "--json"])

        # Bridge field: recognize the technique from the file/path when decisive
        # (additive; None when nothing unambiguous). Lets the agent loop inject the
        # right methodology after an inspect, same as after recommend_workflow.
        try:
            _dp = Path(dataset_path)
            _tech = _infer_technique(_dp, _classify_input(_dp), "")
        except Exception:
            _tech = {"technique": None, "source": None, "why": ""}

        return format_result({
            "tool": "inspect_dataset_file",
            "status": "success",
            "dataset_file": dataset_path,
            "capsule_technique": _tech.get("technique"),
            "technique_source": _tech.get("source"),
            "extracted": report,
        })

    except FileNotFoundError:
        return format_result({"tool": "inspect_dataset_file", "status": "error",
                              "error": "midas-params not installed. Run: pip install -e $MIDAS_PATH/packages/midas_params"})
    except Exception as e:
        return format_result({"tool": "inspect_dataset_file", "status": "error", "error": str(e)})


@mcp.tool()
async def enumerate_bragg_rings(
    param_file: str
) -> str:
    """List Bragg rings that fall on the detector for a given crystal/geometry.

    Reads wavelength, detector distance, lattice parameters, and space group
    from a MIDAS parameter file and enumerates all Bragg rings with their
    hkl indices, d-spacing, 2theta, and detector radius. Helps verify correct
    RingThresh and OverAllRingToIndex settings.

    Args:
        param_file: Path to MIDAS Parameters.txt with crystal/geometry info,
                   OR a directory (auto-finds the param file)

    Returns:
        JSON with ring list (hkl, d-spacing, 2theta, radius, on-detector flag)
    """
    try:
        valid, param_path = _resolve_param_file(param_file)
        if not valid:
            return format_result({"tool": "enumerate_bragg_rings",
                                  "status": "error", "error": param_path})

        report = _run_midas_params(["rings", "--from", param_path, "--json"])

        return format_result({
            "tool": "enumerate_bragg_rings",
            "status": "success",
            "param_file": param_path,
            "rings": report,
        })

    except FileNotFoundError:
        return format_result({"tool": "enumerate_bragg_rings", "status": "error",
                              "error": "midas-params not installed. Run: pip install -e $MIDAS_PATH/packages/midas_params"})
    except Exception as e:
        return format_result({"tool": "enumerate_bragg_rings", "status": "error", "error": str(e)})


# =============================================================================
# STRESS / STRAIN ANALYSIS TOOLS (midas-stress)
# =============================================================================

def _run_stress_runner(subcommand_args: list, timeout: int = 120) -> dict:
    """Run a _stress_runner.py subcommand and return parsed JSON output."""
    midas_python = find_midas_python()
    cmd = [midas_python, str(STRESS_RUNNER_SCRIPT)] + subcommand_args

    result = subprocess.run(
        cmd, capture_output=True, text=True,
        timeout=timeout, env=get_midas_env(),
    )
    if result.stdout.strip():
        return json.loads(result.stdout)
    raise RuntimeError(result.stderr or "_stress_runner.py produced no output")


def _run_capability_runner(subcommand_args: list, timeout: int = 1800) -> dict:
    """Run a _capability_runner.py subcommand and return parsed JSON.

    Regime 3 (see CLAUDE.md): the 8 new MIDAS capability packages install their
    torch stack into the APEXA .venv, so run under THIS interpreter
    (sys.executable) with a CLEAN env (no get_midas_env C++ DYLD/LD injection —
    that triggers an h5py/libhdf5 symbol mismatch for the pip torch stack).
    Mirrors the calibrate-v2 call site, NOT _run_stress_runner (conda + injected
    env). The runner keeps stdout clean (JSON only); chatter goes to stderr.
    """
    # Sites may stage the torch-based capability packages in a separate env.
    # Never install them while a beamline request is running.
    interpreter = os.environ.get("APEXA_CAPABILITY_PYTHON", sys.executable)
    cmd = [interpreter, str(CAPABILITY_RUNNER_SCRIPT)] + subcommand_args
    result = subprocess.run(
        cmd, capture_output=True, text=True,
        timeout=timeout, env=dict(os.environ),
    )
    if result.stdout.strip():
        return json.loads(result.stdout)
    raise RuntimeError(result.stderr.strip().splitlines()[-1]
                       if result.stderr.strip()
                       else "_capability_runner.py produced no output")


@mcp.tool()
async def compute_pair_distribution(
    pattern_file: str,
    composition: str,
    wavelength: float,
    x_is_two_theta: bool = False,
    q_max: float = 0.0,
    window: str = "lorch",
    r_min: float = 0.0,
    r_max: float = 20.0,
    n_r: int = 500,
    output_file: str = "",
) -> str:
    """Compute a pair distribution function G(r) from an integrated 1D pattern.

    REAL-DATA tool (midas-pdf 0.1.0). Takes an integrate-v2 / integrated 1D
    pattern (2 columns: Q in Å⁻¹ or 2θ in deg, then intensity) plus the sample
    composition, and returns the Faber-Ziman S(Q) → G(r) via a windowed Fourier
    sine transform, with a propagated 1σ band. Use after midas_integrate_series /
    midas_integrate_2d_to_1d to get local structure (nearest-neighbour distances)
    from total scattering.

    Args:
        pattern_file: 1D pattern (.xy/.xye/.dat/.csv/.txt), 2 numeric columns.
        composition: element:fraction list, e.g. "Ni:1" or "Ce:1,O:2".
        wavelength: X-ray wavelength in Å (also converts 2θ→Q when needed).
        x_is_two_theta: True if column 1 is 2θ (deg) rather than Q (Å⁻¹).
        q_max: truncate the transform at this Q (Å⁻¹); 0 = use all data.
        window: FT window — "lorch" (default) or "none".
        r_min, r_max, n_r: output r-grid (Å) range and sample count.
        output_file: optional path to write a 2-column r, G(r) table.

    Returns:
        JSON with G(r)/S(Q) statistics, a canvas plot, and the strongest peak
        above 0.5 Å. Nearest-neighbour assignment requires separate validation.
    """
    try:
        valid, ppath = validate_file(pattern_file)
        if not valid:
            return format_result({"tool": "compute_pair_distribution",
                                  "status": "error", "error": ppath})
        cargs = ["pdf", "--pattern", ppath, "--composition", composition,
                 "--wavelength", str(wavelength), "--window", window,
                 "--r-min", str(r_min), "--r-max", str(r_max), "--n-r", str(n_r)]
        if x_is_two_theta:
            cargs.append("--x-is-two-theta")
        if q_max:
            cargs += ["--q-max", str(q_max)]
        if output_file:
            cargs += ["--out", output_file]
        out = await asyncio.to_thread(_run_capability_runner, cargs, timeout=600)
        # Bridge to the technique capsule (apexa_agents._maybe_capsule_msg
        # precedence 1). The tool NAME carries no capsule token — 'pdf' does not
        # appear in 'compute_pair_distribution' — so without this the PDF
        # methodology (normalization refinement, the sigma trap, the low-r
        # first-peak trap) would never inject on the one tool that needs it.
        return format_result({"tool": "compute_pair_distribution",
                              "capsule_technique": "pdf", **out})
    except Exception as e:
        return format_result({"tool": "compute_pair_distribution",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def analyze_grain_defects(
    voxels_file: str,
    mode: str = "rods",
    out_dir: str = "",
    grains_file: str = "",
    no_html: bool = False,
) -> str:
    """Analyze crystal defects from FF-HEDM diffuse scattering (midas-defect).

    REAL-DATA tool (midas-defect 0.1.0). Runs the midas_defect pipeline on a
    q-space voxel cloud (NPZ from FF-HEDM diffuse scattering) to detect
    dislocation ⟨111⟩ rods, asterism, or stacking-fault polytypes; the
    "inventory" mode reproduces the full defect budget (needs the indexed
    Grains.csv too). Requires a real voxel NPZ — there is no synthetic demo.

    Args:
        voxels_file: q-space voxel NPZ (indices/values) from diffuse scattering.
        mode: "rods" (dislocation rods) | "asterism" | "polytype" | "inventory".
        out_dir: directory for HTML/report artifacts (rods/asterism/polytype).
        grains_file: MIDAS Grains.csv — required only for mode="inventory".
        no_html: skip HTML report generation (faster).

    Returns:
        JSON with the CLI status, return code, and stdout/stderr tails.
    """
    try:
        valid, vpath = validate_file(voxels_file)
        if not valid:
            return format_result({"tool": "analyze_grain_defects",
                                  "status": "error", "error": vpath})
        odir = out_dir or str(Path(vpath).parent / "defect_out")
        cargs = ["defect", "--voxels", vpath, "--mode", mode, "--out-dir", odir]
        if grains_file:
            gvalid, gpath = validate_file(grains_file)
            if not gvalid:
                return format_result({"tool": "analyze_grain_defects",
                                      "status": "error", "error": gpath})
            cargs += ["--grains", gpath]
        if no_html:
            cargs.append("--no-html")
        out = await asyncio.to_thread(_run_capability_runner, cargs, timeout=3600)
        return format_result({"tool": "analyze_grain_defects", **out})
    except Exception as e:
        return format_result({"tool": "analyze_grain_defects",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def fit_grain_odf(
    geometry_file: str,
    grains_file: str,
    spots_file: str,
    frames_file: str,
    output_file: str = "grain_odf.h5",
    odf_type: str = "bingham",
) -> str:
    """Fit a per-grain orientation distribution function from FF-HEDM data.

    REAL-DATA tool (midas-grain-odf 0.1.0). Inverts each grain's intra-grain
    orientation spread (ODF) from FF-HEDM spot patches via the differentiable
    midas_grain_odf model. Needs the detector geometry, the indexed grains,
    the extracted spots, and the raw frame stack.

    Args:
        geometry_file: JSON with detector geometry + lattice.
        grains_file: grains.csv path.
        spots_file: spots.csv path.
        frames_file: frame stack (.npy / .npz / .h5).
        output_file: output .h5 path for the fitted ODFs.
        odf_type: "particle" | "bingham" (default) | "voxel".

    Returns:
        JSON with the CLI status, return code, and stdout/stderr tails.
    """
    try:
        for f in (geometry_file, grains_file, spots_file, frames_file):
            v, msg = validate_file(f)
            if not v:
                return format_result({"tool": "fit_grain_odf",
                                      "status": "error", "error": msg})
        cargs = ["grain_odf", "--geometry", geometry_file, "--grains", grains_file,
                 "--spots", spots_file, "--frames", frames_file,
                 "--out", output_file, "--odf-type", odf_type]
        out = await asyncio.to_thread(_run_capability_runner, cargs, timeout=7200)
        return format_result({"tool": "fit_grain_odf", **out})
    except Exception as e:
        return format_result({"tool": "fit_grain_odf",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def simulate_2d_diffraction(
    out_dir: str,
    tutorial: str = "tutorial_coherent_rsm",
    seed: int = 0,
) -> str:
    """Forward-model 2D / ultrafast coherent diffraction (midas-2d).

    SYNTHETIC demonstration (midas-2d 0.1.0; real-data ingestion deferred
    upstream). Runs one of the midas_2d shipped tutorials — coherent RSM,
    nanoplatelet thickness fringes, transient MD disorder, depth-strain, etc. —
    writing figures/arrays to out_dir. Use to demonstrate the coherent /
    few-layer / ultrafast forward models.

    Args:
        out_dir: directory to write the tutorial's artifacts.
        tutorial: one of tutorial_coherent_rsm (default), tutorial_npl_fringes,
                  tutorial_depth_strain, tutorial_md_transient_disorder,
                  tutorial_ml_and_detector, tutorial_stiffness_and_phonon,
                  tutorial_transport_and_md, tutorial_frontier.
        seed: RNG seed (ignored by tutorials that take none).

    Returns:
        JSON with the artifacts written and honest mode/real_data flags.
    """
    try:
        cargs = ["twod", "--tutorial", tutorial, "--out-dir", out_dir,
                 "--seed", str(seed)]
        out = await asyncio.to_thread(_run_capability_runner, cargs, timeout=1800)
        return format_result({"tool": "simulate_2d_diffraction", **out})
    except Exception as e:
        return format_result({"tool": "simulate_2d_diffraction",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def design_xaf_experiment(
    energy_kev: float = 80.0,
    opening_deg: float = 15.0,
    n_grains: int = 50,
    n_mountings: int = 2,
    material: str = "zirconia_monoclinic",
    sample_radius_um: float = 50.0,
    seed: int = 0,
) -> str:
    """Design / simulate a Cross-Axis Faceted (anvil-cell) HEDM experiment.

    SYNTHETIC design tool (midas-xaf 0.1.0; real-data ingestion deferred
    upstream). Builds a synthetic grain population for a limited-opening
    anvil-cell geometry and runs the XAF forward + indexing pipeline to report
    coverage / determinability — for planning cross-axis mounting strategies
    before beamtime.

    Args:
        energy_kev: beam energy (keV).
        opening_deg: full angular opening of the pressure cell (deg).
        n_grains: number of grains in the synthetic sample.
        n_mountings: number of cross-axis remountings.
        material: material key (e.g. "zirconia_monoclinic").
        sample_radius_um: sample radius (µm).
        seed: RNG seed.

    Returns:
        JSON with the config, pipeline summary, and coverage fraction.
    """
    try:
        cargs = ["xaf", "--energy-keV", str(energy_kev),
                 "--opening-deg", str(opening_deg), "--n-grains", str(n_grains),
                 "--n-mountings", str(n_mountings), "--material", material,
                 "--sample-radius-um", str(sample_radius_um), "--seed", str(seed)]
        out = await asyncio.to_thread(_run_capability_runner, cargs, timeout=1800)
        return format_result({"tool": "design_xaf_experiment", **out})
    except Exception as e:
        return format_result({"tool": "design_xaf_experiment",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def simulate_dfxm_image(
    grid: int = 64,
    strain: float = 0.001,
    hkl: str = "1,1,1",
    two_theta_deg: float = 10.0,
    d_spacing_a: float = 2.0,
    output_file: str = "",
) -> str:
    """Forward-model a Dark-Field X-ray Microscopy (DFXM) image (midas-dfxm).

    SYNTHETIC forward model (midas-dfxm 0.1.0; real strain/orientation-field
    ingestion deferred upstream). Builds a uniform-strain deformation field on a
    grid and renders the DFXM image through the resolution function + objective
    optics — a demonstration of the imaging forward operator.

    Args:
        grid: image grid size (grid × grid).
        strain: uniform εxx applied to the synthetic field.
        hkl: reflection as "h,k,l".
        two_theta_deg: scattering angle (deg).
        d_spacing_a: reflection d-spacing (Å) for the nominal Q.
        output_file: optional .npy path to save the rendered image.

    Returns:
        JSON with image shape/statistics and honest mode/real_data flags.
    """
    try:
        cargs = ["dfxm", "--grid", str(grid), "--strain", str(strain),
                 "--hkl", hkl, "--two-theta-deg", str(two_theta_deg),
                 "--d-spacing-A", str(d_spacing_a)]
        if output_file:
            cargs += ["--out", output_file]
        out = await asyncio.to_thread(_run_capability_runner, cargs, timeout=1800)
        return format_result({"tool": "simulate_dfxm_image", **out})
    except Exception as e:
        return format_result({"tool": "simulate_dfxm_image",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def invert_pf_grain_odf(
    layer_dir: str = "",
    grain_id: int = -1,
    n_pixels_y: int = 2048,
    n_pixels_z: int = 2048,
) -> str:
    """Joint per-grain peak-shape ODF inversion for pf-HEDM (midas-pf-odf).

    DEFERRED capability (midas-pf-odf 0.1.0): the differentiable joint
    peak-shape / ODF inversion is present, but a turnkey synthetic self-test is
    not shipped upstream and the real-data reader is still being finalized. With
    no arguments this confirms the capability and lists what a real run needs;
    given a pf-HEDM layer dir + grain id it attempts to load the grain dataset.

    Args:
        layer_dir: pf-HEDM layer directory (Grains.csv + frames), optional.
        grain_id: grain id to load (>=0 to attempt a real load).
        n_pixels_y, n_pixels_z: detector dimensions for the loader.

    Returns:
        JSON describing the capability, required inputs, and any load attempt.
    """
    try:
        cargs = ["pf_odf", "--n-pixels-y", str(n_pixels_y),
                 "--n-pixels-z", str(n_pixels_z)]
        if layer_dir:
            cargs += ["--layer-dir", layer_dir]
        if grain_id >= 0:
            cargs += ["--grain-id", str(grain_id)]
        out = await asyncio.to_thread(_run_capability_runner, cargs, timeout=1800)
        return format_result({"tool": "invert_pf_grain_odf", **out})
    except Exception as e:
        return format_result({"tool": "invert_pf_grain_odf",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def invert_pink_beam(
    energy_kev: float = 55.0,
    half_bw: float = 0.02,
) -> str:
    """Pink-beam spectrum-aware differentiable grain-state inversion (midas-pink).

    DEFERRED capability (midas-pink 0.1.0): the spectrum-aware differentiable
    inversion (build_pink_bank → recover_grain_state / recover_two_stage) is
    present, but a turnkey synthetic self-test is not shipped upstream and real
    pink-beam ROI ingestion is deferred. This confirms the capability and
    exercises spectrum construction as a smoke test.

    Args:
        energy_kev: central beam energy (keV).
        half_bw: spectral half-bandwidth (relative).

    Returns:
        JSON describing the capability, required inputs, and the spectrum smoke test.
    """
    try:
        cargs = ["pink", "--energy-keV", str(energy_kev), "--half-bw", str(half_bw)]
        out = await asyncio.to_thread(_run_capability_runner, cargs, timeout=600)
        return format_result({"tool": "invert_pink_beam", **out})
    except Exception as e:
        return format_result({"tool": "invert_pink_beam",
                              "status": "error", "error": str(e)})


def _lint_mask_request(mode_list: list, ny: int, nz: int, param_file: str,
                       sentinels: str, module_gaps_json: str,
                       detector: str, combine_files: str = "",
                       image_path: str = "", output_path: str = "") -> list:
    """Deterministic pre-run lint for build_detector_mask requests.

    Returns {severity, key, message, section} dicts (same shape as
    _lint_handbook_traps). `error` severity hard-blocks the run (like the FF
    unit traps); `warning`/`info` are surfaced but never block. Covers the
    unambiguous ways a mask request produces garbage: wrong geometry, diff mode
    without a calibrated param file, value mode without sentinels, module_gap
    with no geometry.
    """
    traps = []
    S = "Detector masking (build_detector_mask)"
    if "differentiable" in mode_list and not param_file:
        traps.append({"severity": "error", "key": "param_file",
                      "message": ("differentiable mode needs a calibrated param "
                                  "file (Lsd/BC/tilts/px/binning) for the forward "
                                  "geometry — none given."), "section": S})
    if "value" in mode_list and not sentinels:
        traps.append({"severity": "error", "key": "sentinels",
                      "message": ("value mode needs sentinels (e.g. '-1,-2'); none "
                                  "given and the detector has no default_sentinels."),
                      "section": S})
    if "module_gap" in mode_list and not module_gaps_json:
        traps.append({"severity": "warning", "key": "module_gap",
                      "message": (f"module_gap requested but detector '{detector or '?'}' "
                                  "has no module_gaps geometry in the registry — this "
                                  "mode will no-op (flat panel, or gaps not sourced in "
                                  "MIDAS)."), "section": S})
    if "combine" in mode_list:
        if not [f for f in combine_files.split(",") if f.strip()]:
            traps.append({"severity": "error", "key": "combine_files",
                          "message": ("combine mode needs combine_files: a comma-separated "
                                      "list of existing mask TIFFs (1 = masked)."),
                          "section": S})
        if not (image_path or output_path):
            traps.append({"severity": "error", "key": "output_path",
                          "message": ("combine mode with no image_path needs an explicit "
                                      "output_path; there is no image to name the mask "
                                      "after."), "section": S})
    need_dims = {"module_gap"} & set(mode_list)
    if need_dims and not (ny and nz):
        traps.append({"severity": "error", "key": "dims",
                      "message": ("module_gap mode needs detector dims — pass a "
                                  "`detector` alias or nr_pixels_y/nr_pixels_z."),
                      "section": S})
    return traps


def _patch_maskfile_param(param_file: str, mask_path: str) -> dict:
    """Back up the param file, then insert/replace its MaskFile line in place.

    Report-only is the default in build_detector_mask; this runs ONLY on
    write_param=True. Backs up to <param>.bak.<n> (never overwriting an existing
    .bak) BEFORE editing, then patches (or appends) `MaskFile <abs path>`. An
    existing `MaskFile`/`MaskFN` line is replaced. Returns backup path + a diff.
    """
    import shutil
    p = Path(param_file).expanduser()
    lines = p.read_text().splitlines()
    # Pick the first free backup slot — never clobber an existing .bak.
    n = 0
    while (bak := p.with_name(p.name + f".bak.{n}")).exists():
        n += 1
    shutil.copy2(p, bak)

    new_line = f"MaskFile {mask_path}"
    old_line = None
    out_lines, replaced = [], False
    for ln in lines:
        tok = ln.strip().split()
        key = tok[0] if tok else ""
        if key in ("MaskFile", "MaskFN") and not replaced:
            old_line, replaced = ln, True
            out_lines.append(new_line)
        else:
            out_lines.append(ln)
    action = "replaced"
    if not replaced:
        out_lines.append(new_line)
        action = "appended"
    p.write_text("\n".join(out_lines) + "\n")
    return {"param_file": str(p), "backup": str(bak), "action": action,
            "old_line": old_line, "new_line": new_line}


@mcp.tool()
async def build_detector_mask(
    image_path: str = "",
    detector: str = "",
    nr_pixels_y: int = 0,
    nr_pixels_z: int = 0,
    modes: str = "statistical",
    sentinels: str = "",
    param_file: str = "",
    output_path: str = "",
    diff_iterations: int = 300,
    diff_lr: float = 0.5,
    diff_threshold: float = 0.5,
    diff_sparsity: float = 1e-4,
    diff_smoothness: float = 0.0,
    diff_crop_rings: bool = True,
    write_param: bool = False,
    combine_files: str = "",
) -> str:
    """Build a detector MaskFile (uint8 TIFF, 1=masked) for MIDAS FF/NF/integration.

    Beamline detector frames carry defects that corrupt HEDM analysis: dead
    pixels, module strides/gaps (Pilatus/Eiger tiles), hot pixels/zingers, NaNs,
    and diffuse blobs. This builds a downstream-correct MaskFile — uint8 TIFF,
    convention **1 = masked**, DataType code 7, in RAW detector orientation — from
    one or more detection modes, OR-combined. Report-only by default: it always
    returns a paste-ready `MaskFile <path>` line and patches a param file only on
    explicit `write_param=True` (backing up the original first).

    Detector geometry (dims, pixel size, module-gap layout, typical sentinels) is
    resolved from a sourced registry (knowledge_base/data/detector_presets.json —
    every value traced to a MIDAS repo line). Pass `detector` (name/alias) OR the
    dims directly via `nr_pixels_y`/`nr_pixels_z`.

    Args:
        image_path: dark/data frame (TIFF or HDF5). Required for value/statistical/
            differentiable/convert modes. For HDF5 the dataset defaults to
            exchange/data. A 3-D stack is averaged per-pixel.
        detector: registry alias (e.g. "pilatus 2m", "ge", "varex", "eiger2 4m")
            → resolves NrPixelsY/Z, module_gaps, default sentinels, DataType. Or
            omit and pass dims directly.
        nr_pixels_y: detector width (fast axis) — overrides/supplies dims.
        nr_pixels_z: detector height (slow axis) — overrides/supplies dims.
        modes: csv of modes: value, statistical (default), module_gap,
            differentiable, convert, combine. Multiple → OR-combined.
        sentinels: for `value` mode, csv like "-1,-2". Defaults to the detector's
            registry default_sentinels if a detector is resolved.
        param_file: calibrated MIDAS param file. REQUIRED for `differentiable`
            (geometry: Lsd/BC/tilts/px/binning) and the target of `write_param`.
        output_path: mask TIFF path. Default: <image_stem>_mask.tif.
        diff_iterations: differentiable mode Adam steps (default 300; 200-500).
        diff_lr: differentiable Adam learning rate (default 0.5).
        diff_threshold: hard-mask threshold on the learned weight (default 0.5).
        diff_sparsity: sparsity prior weight (default 1e-4).
        diff_smoothness: smoothness prior weight (default 0.0; >0 for clustered blobs).
        diff_crop_rings: focus the η-uniformity loss on ring bands (default True).
        write_param: if True, back up param_file → param_file.bak.<n> then insert/
            replace its `MaskFile` line. Default False (report-only).
        combine_files: for `combine` mode, comma-separated paths of existing mask
            TIFFs (1 = masked, same shape) to OR together. With no image_path,
            output_path is required.

    Returns:
        JSON with output_path, mask stats (n_masked/pct/per-mode breakdown), the
        paste-ready MaskFile line, the resolved detector preset, and — on
        write_param — the backup path + diff. Values are always uint8 ⊆ {0,1}.
    """
    try:
        mode_list = [m.strip().lower() for m in modes.split(",") if m.strip()]
        preset_used = None
        module_gaps_json = ""
        ny, nz = nr_pixels_y, nr_pixels_z
        sent = sentinels

        # Resolve detector preset → dims / module_gaps / default sentinels.
        if detector:
            key, preset = _resolve_detector_preset(detector)
            if key is None:
                return format_result({
                    "tool": "build_detector_mask", "status": "error",
                    "error": f"Unknown detector '{detector}'.",
                    "known_detectors": preset})
            preset_used = {"key": key, **preset}
            if not ny:
                ny = int(preset.get("NrPixelsY", 0))
            if not nz:
                nz = int(preset.get("NrPixelsZ", 0))
            if preset.get("module_gaps"):
                module_gaps_json = json.dumps(preset["module_gaps"])
            if not sent and preset.get("default_sentinels"):
                sent = ",".join(str(s) for s in preset["default_sentinels"])

        # Pre-dispatch lint (hard-block on `error` traps).
        traps = _lint_mask_request(mode_list, ny, nz, param_file, sent,
                                   module_gaps_json, detector, combine_files,
                                   image_path, output_path)
        errors = [t for t in traps if t.get("severity") == "error"]
        if errors:
            return format_result({
                "tool": "build_detector_mask", "status": "error",
                "error": "Handbook lint blocked the mask request.",
                "handbook_traps": traps, "detector_preset": preset_used})

        # Validate the image where a mode needs it.
        needs_image = {"value", "statistical", "differentiable", "convert"} & set(mode_list)
        if needs_image:
            if not image_path:
                return format_result({
                    "tool": "build_detector_mask", "status": "error",
                    "error": f"modes {sorted(needs_image)} require image_path."})
            v, msg = validate_file(image_path)
            if not v:
                return format_result({"tool": "build_detector_mask",
                                      "status": "error", "error": msg})

        combine_list = [f.strip() for f in combine_files.split(",") if f.strip()] \
            if "combine" in mode_list else []
        for _cf in combine_list:
            v, msg = validate_file(_cf)
            if not v:
                return format_result({"tool": "build_detector_mask",
                                      "status": "error", "nothing_was_run": True,
                                      "error": f"combine_files: {msg}"})

        # Never write the mask TIFF into the raw-data tree. Guard the explicit
        # output_path, and the implicit default (<image_stem>_mask.tif next to the
        # image, which is inside data/ when the image is).
        _mask_target = (Path(output_path).expanduser() if output_path
                        else (Path(image_path).expanduser().with_name(
                              Path(image_path).stem + "_mask.tif") if image_path else None))
        if _mask_target is not None:
            _blocked = _guard_output_dir("build_detector_mask", _mask_target)
            if _blocked:
                return _blocked

        # Build CLI args. Use `--flag=value` for anything that may start with '-'
        # (argparse treats a bare leading-dash value as an option — see plan).
        cargs = ["mask", "--modes", ",".join(mode_list)]
        if image_path:
            cargs += ["--image", str(Path(image_path).expanduser())]
        if output_path:
            cargs += ["--output", str(Path(output_path).expanduser())]
        if ny:
            cargs += ["--nr-pixels-y", str(ny)]
        if nz:
            cargs += ["--nr-pixels-z", str(nz)]
        if sent:
            cargs += [f"--sentinels={sent}"]
        if module_gaps_json:
            cargs += [f"--module-gaps={module_gaps_json}"]
        if param_file:
            cargs += ["--param-file", str(Path(param_file).expanduser())]
        if combine_list:
            cargs += ["--combine-files=" + ",".join(
                str(Path(f).expanduser()) for f in combine_list)]
        cargs += [
            f"--diff-iterations={diff_iterations}",
            f"--diff-lr={diff_lr}",
            f"--diff-threshold={diff_threshold}",
            f"--diff-sparsity={diff_sparsity}",
            f"--diff-smoothness={diff_smoothness}",
        ]
        if diff_crop_rings:
            cargs += ["--diff-crop-rings"]

        # Differentiable mode recomputes the full forward each step → allow time.
        timeout = 7200 if "differentiable" in mode_list else 900
        out = await asyncio.to_thread(_run_capability_runner, cargs, timeout=timeout)

        result = {"tool": "build_detector_mask", **out,
                  "detector_preset": preset_used}
        if traps:
            result["handbook_traps"] = traps

        # Opt-in param patch (report-only otherwise).
        if write_param and out.get("status") == "success":
            if not param_file:
                result["param_patch"] = {"status": "skipped",
                                         "reason": "write_param=True but no param_file given."}
            else:
                pv, pmsg = validate_file(param_file)
                if not pv:
                    result["param_patch"] = {"status": "error", "reason": pmsg}
                else:
                    result["param_patch"] = {"status": "success",
                                             **_patch_maskfile_param(param_file,
                                                                     out["output_path"])}
        return format_result(result)
    except Exception as e:
        return format_result({"tool": "build_detector_mask",
                              "status": "error", "error": str(e)})


@mcp.tool()
async def read_grains_summary(
    grains_file: str
) -> str:
    """Read a MIDAS Grains.csv or HDF5 file and return a statistical summary.

    Reports grain count, position ranges, orientation spread, strain tensor
    statistics, lattice parameters, and confidence distribution. A quick
    "what's in this file" diagnostic for post-reconstruction data.

    Args:
        grains_file: Path to Grains.csv or consolidated .h5 file

    Returns:
        JSON with grain population statistics
    """
    try:
        valid, grains_path = validate_file(grains_file)
        if not valid:
            return format_result({"tool": "read_grains_summary",
                                  "status": "error", "error": grains_path})

        output = await asyncio.to_thread(_run_stress_runner, ["read_grains", "--grains", grains_path])
        return format_result({"tool": "read_grains_summary", **output})

    except Exception as e:
        return format_result({"tool": "read_grains_summary", "status": "error", "error": str(e)})


@mcp.tool()
async def compute_grain_stress(
    grains_file: str,
    material: str,
    applied_stress: str = "",
    min_confidence: float = 0.0
) -> str:
    """Compute per-grain stress from HEDM reconstruction output.

    Reads grain orientations and strains from a MIDAS Grains.csv file,
    applies single-crystal Hooke's law with equilibrium correction, and
    returns stress decomposition (hydrostatic, deviatoric, von Mises) with
    uncertainty estimates.

    Supported materials: Au, Cu, Al, Fe, Ni, Ti, W, Si, CeO2

    Args:
        grains_file: Path to Grains.csv or consolidated .h5 file
        material: Material name (e.g., "Cu", "Fe", "Ti")
        applied_stress: Applied macroscopic stress as 6 comma-separated Voigt
                       components in GPa (e.g., "0.1,0,0,0,0,0" for uniaxial).
                       Empty string = free-standing sample.
        min_confidence: Minimum grain confidence for equilibrium averaging (0-1)

    Returns:
        JSON with von Mises statistics, hydrostatic shift (d0 proxy), and uncertainty
    """
    try:
        valid, grains_path = validate_file(grains_file)
        if not valid:
            return format_result({"tool": "compute_grain_stress",
                                  "status": "error", "error": grains_path})

        cmd_args = ["compute_stress", "--grains", grains_path,
                    "--material", material,
                    "--min-confidence", str(min_confidence)]
        if applied_stress:
            cmd_args.extend(["--applied-stress", applied_stress])

        output = await asyncio.to_thread(_run_stress_runner, cmd_args)
        return format_result({"tool": "compute_grain_stress", **output})

    except Exception as e:
        return format_result({"tool": "compute_grain_stress", "status": "error", "error": str(e)})


@mcp.tool()
async def get_material_stiffness(
    material: str
) -> str:
    """Look up single-crystal elastic stiffness matrix and d0 sensitivity.

    Returns the full 6x6 stiffness matrix in Voigt-Mandel notation (GPa),
    independent elastic constants, bulk modulus, and d0 sensitivity (how
    much stress error results from a given d0 uncertainty).

    Supported materials: Au, Cu, Al, Fe, Ni, Ti, W, Si, CeO2

    Args:
        material: Material name (e.g., "Cu", "Fe", "Ti")

    Returns:
        JSON with stiffness matrix, elastic constants, d0 sensitivity, and
        list of all available materials
    """
    try:
        output = await asyncio.to_thread(_run_stress_runner, ["material_info", "--material", material])
        return format_result({"tool": "get_material_stiffness", **output})

    except Exception as e:
        return format_result({"tool": "get_material_stiffness", "status": "error", "error": str(e)})


@mcp.tool()
async def correct_d0_equilibrium(
    grains_file: str,
    material: str,
    applied_stress: str = "",
    min_confidence: float = 0.0
) -> str:
    """Apply two-step d0 correction to grain stress data.

    The d0 reference lattice parameter is the dominant systematic error
    in HEDM stress analysis. This tool applies:
    1. Strain-level correction: fits isotropic strain offset (eps_iso)
    2. Stress-level correction: enforces mechanical equilibrium

    Reports the correction magnitude, residual norms before/after, and
    corrected stress statistics.

    Args:
        grains_file: Path to Grains.csv or consolidated .h5 file
        material: Material name (e.g., "Cu", "Fe", "Ti")
        applied_stress: Applied macroscopic stress as 6 comma-separated Voigt
                       components in GPa. Empty = free-standing.
        min_confidence: Minimum grain confidence for equilibrium averaging (0-1)

    Returns:
        JSON with eps_iso correction (ppm), residual improvement, corrected stress stats
    """
    try:
        valid, grains_path = validate_file(grains_file)
        if not valid:
            return format_result({"tool": "correct_d0_equilibrium",
                                  "status": "error", "error": grains_path})

        cmd_args = ["correct_d0", "--grains", grains_path,
                    "--material", material,
                    "--min-confidence", str(min_confidence)]
        if applied_stress:
            cmd_args.extend(["--applied-stress", applied_stress])

        output = await asyncio.to_thread(_run_stress_runner, cmd_args)
        return format_result({"tool": "correct_d0_equilibrium", **output})

    except Exception as e:
        return format_result({"tool": "correct_d0_equilibrium", "status": "error", "error": str(e)})


@mcp.tool()
async def analyze_slip_systems(
    grains_file: str,
    material: str,
    load_direction: str = "0,0,1",
    crss: float = 0.0
) -> str:
    """Compute Schmid factors, Taylor factor, and yield proximity for grains.

    Performs slip-system analysis from HEDM stress data:
    - Schmid factors for each grain and slip system
    - Dominant slip system per grain
    - Taylor factor (polycrystal average)
    - Yield proximity ranking (if CRSS provided)

    Automatically selects slip families by material (FCC, BCC, or HCP).

    Args:
        grains_file: Path to Grains.csv or consolidated .h5 file
        material: Material name (e.g., "Cu" for FCC, "Fe" for BCC, "Ti" for HCP)
        load_direction: Loading direction in sample frame as 3 comma-separated
                       values (e.g., "0,0,1" for z-axis loading)
        crss: Critical resolved shear stress in MPa. Set > 0 to compute
              yield proximity (which grains yield first). Default 0 = skip.

    Returns:
        JSON with Schmid factor statistics, Taylor factor, and yield proximity
    """
    try:
        valid, grains_path = validate_file(grains_file)
        if not valid:
            return format_result({"tool": "analyze_slip_systems",
                                  "status": "error", "error": grains_path})

        cmd_args = ["plasticity", "--grains", grains_path,
                    "--material", material,
                    "--load-direction", load_direction,
                    "--crss", str(crss)]

        output = await asyncio.to_thread(_run_stress_runner, cmd_args)
        return format_result({"tool": "analyze_slip_systems", **output})

    except Exception as e:
        return format_result({"tool": "analyze_slip_systems", "status": "error", "error": str(e)})


# =============================================================================
# MIDAS v11 PYTORCH PIPELINE WRAPPERS
# (packages/midas_ff_pipeline, midas_fit_grain, midas_nf_preprocess)
# =============================================================================

def _run_midas_module(module: str, args: list, timeout: int = 7200) -> dict:
    """Invoke `python -m <module>` with MIDAS env. Returns dict with status/stdout/stderr."""
    midas_python = midas_bin_python() or find_midas_python()
    cmd = [midas_python, "-m", module] + [str(a) for a in args]
    print(f"\n  $ {' '.join(cmd)}", file=sys.stderr)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=timeout, env=get_midas_env())
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": f"{module} timed out (>{timeout}s)"}
    if result.returncode != 0:
        for line in result.stderr.strip().splitlines()[-20:]:
            print(f"  {line}", file=sys.stderr)
        return {"status": "error", "exit_code": result.returncode,
                "stdout": result.stdout, "stderr": result.stderr,
                "error": f"{module} exited {result.returncode}"}
    return {"status": "success", "stdout": result.stdout, "stderr": result.stderr}


@mcp.tool()
async def run_ff_pipeline(
    params: str,
    result: str,
    zarr: str = None,
    detectors: str = None,
    layers: str = "1-1",
    n_cpus: int = 0,
    device: str = "auto",
    dtype: str = "auto",
    resume: str = "auto",
    resume_from: str = None,
    only: list = None,
    skip: list = None,
    solver: str = "lbfgs",
    loss: str = "pixel",
    mode: str = "",
    group_size: str = "auto",
    shard_gpus: str = "auto",
    pg_mode: str = "c_parity",
    raw_dir: str = None,
    grains_file: str = None,
    nf_result_dir: str = None,
    batch: bool = False,
    generate_h5: bool = False,
    extra_args: list = None,
) -> str:
    """Run the FF-HEDM pipeline through the retired ``midas-ff-pipeline`` shim.

    ``midas-ff-pipeline`` no longer orchestrates anything: it rewrites its argv
    into ``midas-pipeline run --scan-mode ff`` and drops ``--solver``/``--loss``/
    ``--mode`` (refinement is c-omp only). Prefer ``run_ff_hedm_full_workflow``,
    which calls ``midas-pipeline`` directly with the handbook lint gate. This
    wrapper is kept for its lower-level flags (``--pg-mode``, ``--raw-dir``,
    ``--batch``).

    Args:
        params: Path to Parameters.txt (required).
        result: Result directory for this run (required).
        zarr: Override zarr.zip path (auto-derived if omitted).
        detectors: Detector spec (e.g. "1" or "1,2,3,4" for Hydra).
        layers: Layer range, e.g. "1-1" or "1-3".
        n_cpus: CPU thread count for non-GPU stages. 0 (default) = automatic, chosen from the host's cores. -1 = every idle core (for 'use max cores').
        device: "auto" (default) | "cuda" | "cpu" | "mps". "auto" resolves to
            "cuda" only when a real CUDA GPU is present, else "cpu" — never
            "mps" here (this pipeline uses float64, which MPS can't do, so mps
            would fail at the first torch stage). Do NOT default to "cuda":
            CPU-only beamline hosts have no CUDA and the pipeline aborts.
        dtype: "auto" | "float32" | "float64".
        resume: Resume policy — "none" | "auto" | "from".
        resume_from: Stage to resume from when resume="from".
        only: Stage allow-list (one per --only flag).
        skip: Stage skip-list (one per --skip flag).
        solver: NO EFFECT. Kept for call compatibility. The retired shim drops
            ``--solver``: refinement is c-omp only. For solver choice use
            ``refine_grain_lattice``.
        loss: NO EFFECT (dropped by the shim, same reason).
        mode: NO EFFECT (dropped by the shim, same reason).
        group_size: Per-grain batch group size or "auto".
        shard_gpus: GPU sharding spec or "auto".
        pg_mode: Grain-determination algorithm: "c_parity" (default; replicates C
            ProcessGrains), "legacy" or "paper_claim". "spot_aware" was removed
            from midas-pipeline and is refused here.
        raw_dir: Raw data directory (when not in params).
        grains_file: Pre-computed grains file (skip indexing).
        nf_result_dir: Companion NF reconstruction directory (for FF↔NF cross-checks).
        batch: Enable batched execution.
        generate_h5: Emit consolidated HDF5 output.
        extra_args: Any additional argv to forward verbatim (advanced).
    """
    _PG_MODES = ("legacy", "paper_claim", "c_parity")
    if pg_mode not in _PG_MODES:
        return format_result({
            "tool": "run_ff_pipeline", "status": "error", "nothing_was_run": True,
            "error": (f"pg_mode={pg_mode!r} is not accepted by midas-pipeline; "
                      f"use one of {', '.join(_PG_MODES)} (c_parity is the default)."),
        })
    ignored = [k for k, v, d in (("solver", solver, "lbfgs"), ("loss", loss, "pixel"),
                                 ("mode", mode, "")) if v != d]
    n_cpus, _cpu_note = _auto_cpus(n_cpus)
    print(f"[run_ff_pipeline] n_cpus={n_cpus} ({_cpu_note})", file=sys.stderr)
    # Resolve device="auto" to a concrete backend the host actually has. Resolve
    # here (not by passing "auto" to the CLI, which may not accept it) so the
    # choice is logged and never silently defaults to cuda on a CPU-only host.
    if str(device).lower() == "auto":
        accel, name = _local_accelerator()
        device = "cuda" if (accel and name == "cuda") else "cpu"
        print(f"[FF-pipeline] device=auto → resolved to '{device}' "
              f"(local accelerator: {name})", file=sys.stderr)

    args = ["run", "--params", params, "--result", result, "--layers", layers,
            "--n-cpus", n_cpus, "--device", device, "--dtype", dtype,
            "--resume", resume,
            "--group-size", group_size, "--shard-gpus", shard_gpus,
            "--pg-mode", pg_mode]
    if zarr:           args += ["--zarr", zarr]
    if detectors:      args += ["--detectors", detectors]
    if resume_from:    args += ["--from", resume_from]
    if raw_dir:        args += ["--raw-dir", raw_dir]
    if grains_file:    args += ["--grains-file", grains_file]
    if nf_result_dir:  args += ["--nf-result-dir", nf_result_dir]
    if batch:          args += ["--batch"]
    if generate_h5:    args += ["--generate-h5"]
    for s in (only or []):  args += ["--only", s]
    for s in (skip or []):  args += ["--skip", s]
    if extra_args:     args += list(extra_args)

    out = await asyncio.to_thread(_run_midas_module, "midas_ff_pipeline.cli", args, timeout=14400)
    payload = {"tool": "run_ff_pipeline", "result_dir": str(Path(result).expanduser().absolute()), **out}
    if ignored:
        payload["ignored_arguments"] = {
            k: "dropped: midas-ff-pipeline is a retired shim and refinement is c-omp only"
            for k in ignored}
    return format_result(payload)


@mcp.tool()
async def refine_grain_lattice(
    param_file: str,
    block_nr: int = 0,
    num_blocks: int = 1,
    num_lines: int = 0,
    num_procs: int = 0,
    solver: str = "lbfgs",
    mode: str = None,
    loss: str = "full3d",
    device: str = None,
    dtype: str = None,
    max_iter: int = 200,
    ftol: float = 1e-7,
    xtol: float = 1e-9,
    csv: bool = False,
    verbose: int = 0,
) -> str:
    """Refine grain position/orientation/strain with the PyTorch fitter
    (midas_fit_grain — drop-in for FitPosOrStrainsOMP / FitPosOrStrainsGPU).

    Mirrors the legacy C-binary positional argv:
        param_file blockNr numBlocks numLines numProcs

    Args:
        param_file: paramstest.txt produced by FitSetupParamsAllZarr / ff_MIDAS.
        block_nr: 0-based block index.
        num_blocks: Total number of blocks.
        num_lines: Number of grain seeds in SpotsToIndex.csv (0 = read from disk).
        num_procs: CPU thread count for torch.set_num_threads (0 = auto).
        solver: "lbfgs" | "adam" | "lm" | "nelder_mead" | "lm_batched".
        mode: "iterative" | "all_at_once" (default: iterative if FitAllAtOnce=0).
        loss: "full3d" (C parity, renamed from "pixel" in fit-grain 0.5.x) |
              "angular" | "internal_angle".
        device: Override MIDAS_FIT_GRAIN_DEVICE ("cuda"|"mps"|"cpu").
        dtype: Override MIDAS_FIT_GRAIN_DTYPE ("float32"|"float64").
        max_iter: Outer-iteration cap per phase.
        ftol: Relative-loss convergence threshold.
        xtol: Parameter-delta convergence threshold.
        csv: Also dump human-readable FitBest.csv next to the binary.
        verbose: 0=warning, 1=info, 2=debug.
    """
    args = [param_file, block_nr, num_blocks, num_lines, num_procs,
            "--solver", solver, "--loss", loss,
            "--max-iter", max_iter, "--ftol", ftol, "--xtol", xtol]
    if mode:    args += ["--mode", mode]
    if device:  args += ["--device", device]
    if dtype:   args += ["--dtype", dtype]
    if csv:     args += ["--csv"]
    for _ in range(min(verbose, 2)):
        args += ["-v"]

    out = await asyncio.to_thread(_run_midas_module, "midas_fit_grain.cli", args, timeout=3600)
    payload = {"tool": "refine_grain_lattice",
               "param_file": str(Path(param_file).expanduser().absolute()),
               "block": f"{block_nr}/{num_blocks}",
               **out}
    return format_result(payload)


@mcp.tool()
async def preprocess_nf_data(
    subcommand: str,
    args: list = None,
) -> str:
    """Run the NF-HEDM PyTorch preprocessing umbrella CLI (midas_nf_preprocess).

    Subcommands (mirror the standalone modules):
      - hex-grid           : generate the voxel grid (port of MakeHexGrid)
      - tomo-filter        : mask the grid by a tomography image / bbox
      - diffr-spots        : forward-simulate diffraction spots (port of MakeDiffrSpots)
      - process-images     : raw TIFF -> SpotsInfo.bin (port of ProcessImagesCombined)
      - seed-orientations  : seed grain orientations

    Args:
        subcommand: Which subcommand to run (see list above).
        args: Argv list for the subcommand. Pass exactly as you would on the
              shell (e.g. ["--paramFN", "params.txt", "--output", "grid.bin"]).
              Each subcommand has its own flag set — call with
              args=["--help"] to discover them.
    """
    valid = {"hex-grid", "tomo-filter", "diffr-spots", "process-images", "seed-orientations"}
    if subcommand not in valid:
        return format_result({"tool": "preprocess_nf_data", "status": "error",
                              "error": f"Unknown subcommand '{subcommand}'. "
                                       f"Valid: {sorted(valid)}"})

    cli_args = [subcommand] + [str(a) for a in (args or [])]
    out = await asyncio.to_thread(_run_midas_module, "midas_nf_preprocess.cli", cli_args, timeout=3600)
    payload = {"tool": "preprocess_nf_data", "subcommand": subcommand, **out}
    return format_result(payload)


# =============================================================================
# SERVER MAIN
# =============================================================================

if __name__ == "__main__":
    # Pre-warm the knowledge base (loads ~700MB Nomic embedder + ChromaDB client)
    # so the first query_hedm_knowledge call doesn't pay a ~6 s cold start.
    #
    # GATED ON NETWORK TIER. On a host with no public internet and no pre-staged
    # HF cache this call BLOCKS on a HuggingFace HEAD request — and a block is not
    # an exception, so the try/except below never fires, mcp.run() is never
    # reached, and APEXA fails to launch at all. That is exactly what happened on
    # copland. A slow first query is strictly better than a server that never
    # starts, so below `web` tier we skip the warmup unless the operator has
    # explicitly staged the cache (APEXA_KB_PREWARM=1).
    import sys as _sys
    try:
        from apexa_network import prewarm_allowed as _prewarm_ok, describe as _net_desc
        print(f"[midas] {_net_desc()}", file=_sys.stderr, flush=True)
        _do_warm = _prewarm_ok()
    except Exception:
        _do_warm = False        # unknown tier → assume the risky one is unsafe
    if _do_warm:
        try:
            kb = get_knowledge_base()
            if kb.get("available"):
                print("[midas] knowledge base pre-warmed", file=_sys.stderr, flush=True)
        except Exception as _e:
            print(f"[midas] kb warmup skipped: {_e}", file=_sys.stderr, flush=True)
    else:
        print("[midas] kb pre-warm skipped (no web tier) — first RAG query will be "
              "slower; set APEXA_KB_PREWARM=1 once the embedder cache is staged",
              file=_sys.stderr, flush=True)

    mcp.run(transport='stdio')
