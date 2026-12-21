#!/usr/bin/env python3
"""
Beamline Core Operations MCP Server
Unified server combining filesystem, command execution, and X-ray utilities

This server consolidates:
- filesystem_server.py → File operations
- command_executor_server.py → Safe command execution
- analysis_utilities_server.py → X-ray calculations and utilities

Author: Beamline Assistant Team
Organization: Argonne National Laboratory
Created: 2025 (Unified architecture)
"""

from typing import Any, Optional, List, Dict
import hashlib
import json
import sys
import os
import logging
# matplotlib's PDF/SVG font embedding runs fontTools, which logs every glyph
# subset at INFO; under the MCP server's logging that floods the operator's
# console with hundreds of lines per figure (1-ID-C, Dec 2026).
logging.getLogger("fontTools").setLevel(logging.WARNING)
from pathlib import Path

# Load .env so operator settings reach THIS server. The MCP client spawns each
# server with env=None (a minimal env: HOME/PATH/USER-ish), so shell `export`s do
# NOT propagate here — .env is the only channel. Without this, operator flags read
# below (notably APEXA_ALLOW_UNSANDBOXED_COMMANDS, which gates mkdir/find/cp/mv and
# remote exec) are permanently invisible and un-settable. midas/synthesis already
# do this; the core server must too.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# Suppress noisy third-party library startup messages
logging.getLogger("numexpr").setLevel(logging.WARNING)
logging.getLogger("numexpr.utils").setLevel(logging.WARNING)
import asyncio
import math
import re
import shlex
import subprocess
import stat
import time
import platform
import shutil
import numpy as np
import logging
from apexa_mcp import TracedMCPServer as MCPServer

from apexa_remote_exec import remote_run, ssh_hint, is_local_host, _SSH_OPTS, _wrap_login
from apexa_subprocess import run as run_subprocess
import apexa_data_guard as _data_guard  # raw-data write guard (never write into data/)

# Suppress verbose MCP server logging
logging.getLogger("mcp").setLevel(logging.WARNING)
logging.getLogger("fastmcp").setLevel(logging.WARNING)

# =============================================================================
# INITIALIZATION
# =============================================================================

mcp = MCPServer("beamline-core")

# Try to import X-ray utilities (domain-specific package)
try:
    import xrayutilities as xu
    import xrayutilities.materials as xumaterials
    XRAYUTILITIES_AVAILABLE = True
except ImportError:
    XRAYUTILITIES_AVAILABLE = False
    print("⚠️ xrayutilities not available - install with: pip install xrayutilities", file=sys.stderr)

# Try to import optional dependencies for image analysis
try:
    import fabio
    from scipy.signal import find_peaks
    SCIPY_AVAILABLE = True
except ImportError:
    SCIPY_AVAILABLE = False
    print("⚠️ scipy/fabio not available - some image analysis features limited", file=sys.stderr)

# =============================================================================
# SECURITY: ALLOWED COMMANDS
# =============================================================================

ALLOWED_COMMANDS = {
    # Exploratory analysis commands require an operator-enabled, separately
    # contained analysis identity. This list is not an OS security boundary.
    'bash', 'sh', 'zsh',
    # Basic system commands
    'ls', 'pwd', 'cat', 'head', 'tail', 'less', 'more',
    'grep', 'find', 'wc', 'sort', 'uniq', 'diff', 'sed', 'awk',
    'cp', 'mv', 'mkdir', 'rmdir', 'touch', 'chmod', 'ln', 'readlink',
    # Available only in explicitly enabled exploratory analysis mode. Client
    # confirmation is an additional UX gate, not filesystem containment.
    'rm', 'unlink',
    'echo', 'date', 'hostname', 'uname', 'whoami', 'env', 'which',
    'file', 'stat', 'tree', 'du', 'df', 'free', 'ps', 'nproc', 'lscpu', 'uptime',
    # Read-only storage diagnosis. At 1-ID an HDF5 write failed with "No space left
    # on device" while df showed 11 PB free; the quota check that would separate a
    # quota from a full scratch area was blocked here. `lfs` is deliberately absent
    # (it also has subcommands that change settings; this list matches names only).
    'quota', 'mmlsquota', 'findmnt',
    # Read-only text/binary inspection + comparison utilities (safe, no mutation)
    'md5sum', 'sha1sum', 'sha256sum', 'cksum', 'cmp', 'comm', 'cut', 'paste',
    'tr', 'tee', 'xargs', 'column', 'basename', 'dirname', 'realpath', 'seq',
    'tac', 'nl', 'od', 'xxd', 'hexdump', 'jq',
    'tar', 'gzip', 'gunzip', 'zip', 'unzip',
    'curl', 'wget', 'ssh', 'scp', 'rsync',
    'python', 'python3', 'pip', 'pip3', 'uv', 'conda', 'git',
    'make', 'cmake', 'gcc', 'g++',
    'caget', 'camonitor', 'cainfo',

    # ── FF-HEDM CPU executables ──────────────────────────────────────────────
    'GetHKLListZarr',
    'PeaksFittingOMPZarrRefactor',
    'MergeOverlappingPeaksAllZarr',
    'CalcRadiusAllZarr',
    'FitSetupZarr',
    'SaveBinData',
    'SaveBinDataScanning',
    'IndexerOMP',
    'IndexerScanningOMP',
    'FitPosOrStrainsOMP',
    'FitOrStrainsScanningOMP',
    'FitPosOrStrainsDoubleDataset',
    'FitMultipleGrains',
    'FitWedgeParallel',
    'ProcessGrains',
    'ProcessGrainsScanningHEDM',
    'MatchGrains',
    'MergeMultipleScans',
    'mergeScansScanning',

    # ── FF-HEDM GPU executables (v10) ────────────────────────────────────────
    'IndexerGPU',
    'IndexerScanningGPU',
    'FitPosOrStrainsGPU',
    'FitOrStrainsScanningGPU',
    'IntegratorFitPeaksGPUStream',

    # ── FF-HEDM calibration & integration ───────────────────────────────────
    'CalibrantIntegratorOMP',       # primary calibrant integrator (v10)
    'CalibrantPanelShiftsOMP',      # multi-panel shift calibration (v10)
    'CalibrantOMP',                 # legacy (keep for compatibility)
    'FitTiltBCLsdSample',
    'IntegratorZarrOMP',            # primary integrator (v10)
    'IntegratorZarrOMP_f32',        # float32 variant
    'DetectorMapper',
    'MapDatasets',
    'ForwardSimulationCompressed',
    'findSingleSolutionPFRefactored',
    'findMultipleSolutionsPF',
    'FindSaturatedPixels',
    'CalcRadius',

    # ── NF-HEDM executables ──────────────────────────────────────────────────
    'GetHKLListNF',
    'MakeHexGrid',
    'MakeDiffrSpots',
    'MedianImageLibTiff',
    'ProcessImagesCombined',        # replaces ImageProcessingLibTiffOMP (v10)
    'MMapImageInfo',
    'FitOrientationOMP',
    'FitOrientationGPU',            # GPU NF reconstruction (v10)
    'FitOrientationParameters',
    'FitOrientationParametersMultiPoint',
    'GenSeedOrientationsFF2NFHEDM',
    'SimulateDiffractionSpots',
    'filterGridfromTomo',
    'ParseMic',
    'ParseDeconvOutput',
    'Mic2GrainsList',
    'NFGrainCentroids',
    'compareNF',
    'simulateNF',

    # ── TOMO executables ─────────────────────────────────────────────────────
    'GenMedianDark',

    # ── Python workflow drivers ──────────────────────────────────────────────
    'ff_MIDAS.py',
    'nf_MIDAS.py',
    'nf_MIDAS_Multiple_Resolutions.py',
    'pf_MIDAS.py',
    'integrator.py',
    'integrator_server.py',
    'integrator_batch_process.py',
    'AutoCalibrateZarr.py',
    'ffGenerateZipRefactor.py',
    'ffGenerateZip.py',
    'runDTrecon.py',

    # ── Python utilities (v10) ───────────────────────────────────────────────
    'match_grains.py',
    'phase_id.py',
    'validate_calibration.py',
    'generate_mask.py',
    'undistort_image.py',
    'updateZarrDset.py',
    'extract_lineouts.py',
    'fit_caked_peaks.py',
    'BatchCake.py',
    'runScanning.py',
    'evalScanning.py',
    'calcMiso.py',
    'simulatePeaks.py',
    'blobPeaksearch.py',
    'nf_paraview_gen.py',
    'nf_mic_to_grains.py',
    'NFGrainCentroids.py',
    'DL2FF.py',
    'GE2Tiff.py',
    'hdf_gen_nf.py',
    'PlotFFNF.py',
}

# Case-insensitive lookup set. `_base_cmd` lowercases the executable token, but
# ALLOWED_COMMANDS above stores canonical mixed case (AutoCalibrateZarr.py,
# ff_MIDAS.py, IndexerOMP, ProcessGrains, …). Comparing a lowercased token
# against the mixed-case set NEVER matches, so every mixed-case MIDAS binary was
# wrongly refused when invoked by name (only all-lowercase entries like python3
# passed). Match against this lowercased copy instead. ALLOWED_COMMANDS stays
# the source of truth and is still what `available_commands` displays.
_ALLOWED_COMMANDS_LOWER = {c.lower() for c in ALLOWED_COMMANDS}

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def format_result(result: dict) -> str:
    """Format results as JSON string"""
    return json.dumps(result, indent=2, default=str)

def format_file_info(path: Path) -> dict:
    """Get detailed file information"""
    try:
        stat_info = path.stat()
        return {
            "name": path.name,
            "path": str(path.absolute()),
            "size": stat_info.st_size,
            "modified": time.ctime(stat_info.st_mtime),
            "created": time.ctime(stat_info.st_ctime),
            "is_file": path.is_file(),
            "is_directory": path.is_dir(),
            "permissions": stat.filemode(stat_info.st_mode),
            "owner_readable": bool(stat_info.st_mode & stat.S_IRUSR),
            "owner_writable": bool(stat_info.st_mode & stat.S_IWUSR),
            "owner_executable": bool(stat_info.st_mode & stat.S_IXUSR)
        }
    except Exception as e:
        return {"error": str(e)}

def _base_cmd(token: str) -> str:
    """Return the bare command name from a full path or bare name."""
    return Path(token).name.lower()


# Shell interpreters whose -c argument is validated recursively.
_SHELL_INTERPRETERS = {'bash', 'sh', 'zsh', 'dash', 'ksh'}

# Shell builtins and control-flow keywords that are always allowed inside
# bash -c scripts.  These are not external executables — they are part of
# the shell itself and cannot be blocked by an allowlist anyway.
_SHELL_BUILTINS = {
    'for', 'while', 'until', 'do', 'done', 'if', 'then', 'else', 'elif',
    'fi', 'case', 'esac', 'in', 'function', 'return', 'break', 'continue',
    'exit', 'cd', 'export', 'source', 'local', 'true', 'false', 'test',
    '[', '[[', ']]', 'read', 'declare', 'typeset', 'let', 'set', 'unset',
    'shift', 'eval', 'printf', 'time', 'exec', 'wait', 'jobs', 'kill',
}


def _split_on_unquoted_ops(command: str) -> list:
    """Split a command into pipeline/list segments on shell operators (| || && ; &
    and newlines) that appear OUTSIDE single/double quotes. Content inside quotes
    (e.g. an awk/sed program) is preserved intact, so its operators and $-fields
    are never mistaken for command separators or command names."""
    segments, buf = [], []
    quote = None            # None, "'", or '"'
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote:
            buf.append(c)
            if c == quote:
                quote = None
            i += 1
            continue
        if c in ("'", '"'):
            quote = c; buf.append(c); i += 1; continue
        # Two-char operators
        if c in '|&' and i + 1 < n and command[i + 1] == c:   # || or &&
            segments.append(''.join(buf)); buf = []; i += 2; continue
        if c in '|;&\n':                                        # | ; & newline
            segments.append(''.join(buf)); buf = []; i += 1; continue
        buf.append(c); i += 1
    segments.append(''.join(buf))
    return segments


def _validate_segments(command: str) -> tuple:
    """Split a shell command on operators and validate each executable segment.

    Returns (allowed: bool, blocked: list[str]).
    Handles redirections (>, >>, <, 2>) by stripping them before validation.
    Does NOT handle shell-quoted strings specially — call this only on content
    that has already been extracted from quoted arguments (e.g. the -c arg).
    """
    import re as _re
    blocked = []
    # Strip heredoc bodies (<<MARKER … MARKER) BEFORE splitting. Embedded report
    # text / Python / markdown tables contain |, &, ;, and barewords (e.g. a
    # table row "| 1. Peak | … |") that must NOT be parsed as shell pipeline
    # segments — that was the "Command not allowed: 1" false block.
    def _strip_heredocs(s: str) -> str:
        lines = s.split('\n')
        out, i = [], 0
        while i < len(lines):
            m = _re.search(r'<<-?\s*["\']?([A-Za-z_]\w*)["\']?', lines[i])
            if m:
                out.append(lines[i][:m.start()])      # keep text before <<
                marker = m.group(1)
                i += 1
                while i < len(lines) and lines[i].strip() != marker:
                    i += 1                              # skip heredoc body
                i += 1                                  # skip closing marker
                continue
            out.append(lines[i])
            i += 1
        return '\n'.join(out)

    command = _strip_heredocs(command)
    # Split on shell operators AND newlines so each real command line is checked
    # (catches e.g. a destructive command on its own line, not just the first),
    # but ONLY on operators that are OUTSIDE quotes. A naive regex split breaks
    # quoted program text — e.g. awk '{print $5}' or sed 's/;/,/g' — into bogus
    # "segments" whose first token ($5, else, s/…) is then blocked as a command.
    segments = _split_on_unquoted_ops(command)
    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        # Strip redirections so "grep foo file > out.txt" validates as "grep"
        seg_clean = _re.sub(r'2?>+\s*\S*', '', seg).strip()
        seg_clean = _re.sub(r'<\s*\S*', '', seg_clean).strip()
        if not seg_clean:
            continue
        try:
            parts = shlex.split(seg_clean)
        except ValueError:
            # Malformed quoting inside the segment — be permissive; it's
            # probably a bash -c subscript that the shell will handle.
            parts = seg_clean.split()
        if not parts:
            continue
        first_word = parts[0]
        base = _base_cmd(first_word)
        # Redirect artifacts: the operator split on '&' turns '2>&1' into a
        # segment '1', and '&>file'/'>&2' into '>file'/'>2'. These are shell
        # redirections, not executables — skip them (fixes the "Command not
        # allowed: 1" false block that stops any command using '2>&1').
        if base.isdigit() or first_word[0] in '<>':
            continue
        # Variable / field reference ($5, $HOME, ${x}) or brace fragment — not an
        # executable (leftover from an awk/sed program or a $VAR at segment start).
        if first_word[0] in '$}{':
            continue
        # Variable assignment (NAME=value or NAME=$(...)): always allowed
        if _re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', first_word):
            continue
        # Shell builtins: always allowed (part of the shell itself)
        if base in _SHELL_BUILTINS:
            continue
        if base not in _ALLOWED_COMMANDS_LOWER:
            blocked.append(base)
    return len(blocked) == 0, blocked


def _legacy_command_allowed(command: str) -> bool:
    """Check that every executable in a pipeline is in ALLOWED_COMMANDS.

    For shell interpreters (bash, sh, zsh) called with -c, validates the
    -c argument content recursively so that bash -c "cmd1 | cmd2 && cmd3"
    works correctly without the outer re.split misinterpreting operators
    inside shell-quoted strings.

    Returns False if any pipeline segment uses a disallowed command.
    """
    if not command or not command.strip():
        return False

    # Parse the outer command to get proper token list (respects quoting)
    try:
        outer_parts = shlex.split(command)
    except ValueError:
        return False
    if not outer_parts:
        return False

    base = _base_cmd(outer_parts[0])

    # Shell interpreter with -c: validate the -c content recursively.
    # This avoids splitting on operators inside the quoted -c argument.
    if base in _SHELL_INTERPRETERS and '-c' in outer_parts:
        c_idx = outer_parts.index('-c')
        if c_idx + 1 < len(outer_parts):
            script_content = outer_parts[c_idx + 1]
            allowed, _ = _validate_segments(script_content)
            return allowed
        # bash -c with no following argument: just validate the interpreter
        return base in _ALLOWED_COMMANDS_LOWER

    # Normal command or pipeline: split on operators and validate each segment.
    # re.split is safe here because we're not inside a bash -c quoted string.
    allowed, _ = _validate_segments(command)
    return allowed


# Default command execution is a small argv-only inspection surface. It never
# invokes a shell, an interpreter, a user-selected executable or a remote host.
_READ_ONLY_COMMANDS = frozenset({
    "pwd", "echo", "ls", "cat", "head", "tail", "wc", "du", "df", "hostname", "uname",
    "whoami", "nproc", "lscpu", "uptime", "readlink", "realpath", "md5sum", "sha256sum",
})
_RAW_HARDWARE_WRITE = re.compile(r"(?<![A-Za-z0-9_])(?:caput|pvput)(?![A-Za-z0-9_])", re.IGNORECASE)


def _exploratory_enabled() -> bool:
    return os.environ.get("APEXA_ALLOW_UNSANDBOXED_COMMANDS", "") == "1"


def _read_only_argv(command: str):
    if any(c in command for c in "|&;<>\n\r`$"):
        return None
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if not parts or _base_cmd(parts[0]) not in _READ_ONLY_COMMANDS:
        return None
    name = _base_cmd(parts[0])
    # Do not run ./ls or a malicious executable named ls from a writable PATH.
    candidates = [Path(directory) / name for directory in ("/usr/bin", "/bin", "/usr/sbin", "/sbin")]
    executable = next((p for p in candidates if p.is_file() and os.access(p, os.X_OK)), None)
    if executable is None:
        return None
    if "/" in parts[0] and Path(parts[0]).resolve() not in {p.resolve() for p in candidates if p.exists()}:
        return None
    return [str(executable), *parts[1:]]


def is_command_allowed(command: str) -> bool:
    """Apply default inspection policy or explicit exploratory analysis opt-in.

    Even in exploratory mode, raw caput/pvput is refused. Arbitrary Python or
    shell can still bypass lexical checks: use a separate OS identity with no
    hardware-write rights. This function is not a sandbox.
    """
    if not command or _RAW_HARDWARE_WRITE.search(command):
        return False
    if _read_only_argv(command) is not None:
        return True
    return _exploratory_enabled() and _legacy_command_allowed(command)


def _command_error(command: str, *, remote=False):
    if _RAW_HARDWARE_WRITE.search(command):
        detail = "Raw EPICS writes are not available through analysis commands; use the commissioned motor broker."
    elif not _exploratory_enabled():
        detail = ("Only simple local read-only commands are enabled (so mkdir/find/cp/mv "
                  "and SSH are blocked). An operator may enable them by setting "
                  "APEXA_ALLOW_UNSANDBOXED_COMMANDS=1 in APEXA's .env (a shell export does "
                  "NOT reach this server) and restarting — for shell/interpreter/SSH analysis "
                  "only, under an OS identity isolated from EPICS writes and restricted to "
                  "approved data/output roots.")
    else:
        detail = "Command is outside the configured exploratory executable list."
    return format_result({"success": False, "status": "error", "error_code": "command_policy_denied",
                          "error": "Remote command disabled" if remote else "Command not allowed", "detail": detail})


def _command_timeout(timeout):
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and greater than zero")


def _get_blocked_commands(command: str) -> list:
    """Return list of disallowed command names — used for error messages."""
    try:
        outer_parts = shlex.split(command)
    except ValueError:
        return [command.split()[0]] if command.split() else []
    if not outer_parts:
        return []
    base = _base_cmd(outer_parts[0])
    if base in _SHELL_INTERPRETERS and '-c' in outer_parts:
        c_idx = outer_parts.index('-c')
        if c_idx + 1 < len(outer_parts):
            _, blocked = _validate_segments(outer_parts[c_idx + 1])
            return blocked
    _, blocked = _validate_segments(command)
    return blocked

# =============================================================================
# SECTION 1: FILESYSTEM OPERATIONS
# =============================================================================

@mcp.tool()
def open_science_view(path: str, kind: str = "auto", dataset: str = "", pattern: str = "*") -> str:
    """Open a local CIF, diffraction sequence, or HTML report in the Web UI canvas.

    Use this when asked to show, visualize, or display a CIF, detector image,
    image sequence, or existing report. Returns a native canvas artifact after validating the
    file contents; no HTML generation or desktop/browser launch is needed.
    path: absolute path on the APEXA host (or ~); a file or detector directory.
    kind: auto, structure (CIF), sequence (detector data), or report (HTML).
    dataset: explicit HDF5 dataset path if the detector selection is ambiguous.
    pattern: sample-only glob for a detector directory (default *).
    Local data only; remote detector paths must use the configured SSH viewer.
    CLI callers receive the artifact description without launching a window.
    """
    try:
        from apexa_canvas import science_view
        return json.dumps(science_view(path, kind, dataset, pattern))
    except Exception as exc:
        return json.dumps({"tool": "open_science_view", "status": "error", "error": str(exc)})

@mcp.tool()
async def list_directory(path: str = ".", show_hidden: bool = False, details: bool = False) -> str:
    """List contents of a directory.

    Args:
        path: Directory path to list (default: current directory)
        show_hidden: Include hidden files/directories starting with '.' (default: False)
        details: Show detailed file information (default: False)

    Returns:
        JSON with directory contents
    """
    try:
        dir_path = Path(path).expanduser().resolve()

        if not dir_path.exists():
            return format_result({"error": f"Directory does not exist: {dir_path}"})

        if not dir_path.is_dir():
            return format_result({"error": f"Path is not a directory: {path}"})

        def human_size(n):
            for unit in ('B', 'K', 'M', 'G'):
                if n < 1024:
                    return f"{n:.0f}{unit}" if unit == 'B' else f"{n:.1f}{unit}"
                n /= 1024
            return f"{n:.1f}T"

        # ANSI color codes for terminal-style output
        BOLD = "\033[1m"
        BLUE = "\033[1;34m"
        CYAN = "\033[1;36m"
        GREEN = "\033[1;32m"
        YELLOW = "\033[33m"
        MAGENTA = "\033[35m"
        DIM = "\033[2m"
        RESET = "\033[0m"

        ext_colors = {
            '.py': GREEN, '.sh': GREEN, '.js': GREEN, '.ts': GREEN, '.tsx': GREEN,
            '.csv': YELLOW, '.dat': YELLOW, '.xy': YELLOW, '.txt': YELLOW,
            '.tif': MAGENTA, '.tiff': MAGENTA, '.ge': MAGENTA, '.ge2': MAGENTA,
            '.ge3': MAGENTA, '.ge4': MAGENTA, '.ge5': MAGENTA, '.h5': MAGENTA,
            '.hdf': MAGENTA, '.zarr': MAGENTA,
            '.md': DIM, '.log': DIM, '.lock': DIM,
            '.json': CYAN, '.toml': CYAN, '.yaml': CYAN, '.yml': CYAN,
            '.pdf': "\033[31m",
        }

        dir_names = []
        file_entries = []   # (name, colored_name) for column layout
        symlink_lines = []
        hidden_count = 0
        try:
            terminal_width = os.get_terminal_size().columns
        except OSError:
            terminal_width = 120

        for item in sorted(dir_path.iterdir(), key=lambda p: p.name.lower()):
            if item.name.startswith('.'):
                if not show_hidden:
                    hidden_count += 1
                    continue
            if item.is_symlink():
                try:
                    target = os.readlink(item)
                    resolved = item.resolve()
                    if resolved.is_dir():
                        symlink_lines.append(f"{CYAN}{item.name}/{RESET} {DIM}-> {target}{RESET}")
                    else:
                        symlink_lines.append(f"{item.name} {DIM}-> {target}{RESET}")
                except OSError:
                    symlink_lines.append(f"{item.name} {DIM}[broken]{RESET}")
            elif item.is_dir():
                dir_names.append(item.name + "/")
            else:
                ext = item.suffix.lower()
                color = ext_colors.get(ext, "")
                reset = RESET if color else ""
                file_entries.append((item.name, f"{color}{item.name}{reset}"))

        def _render_columns(items, colored_items, indent=2):
            """Render items in multi-column layout like ls."""
            if not items:
                return ""
            max_len = max(len(name) for name in items) + 2
            cols = max(1, (terminal_width - indent) // max_len)
            rows = []
            for i in range(0, len(items), cols):
                row_items = []
                for j in range(i, min(i + cols, len(items))):
                    plain_name = items[j]
                    colored = colored_items[j]
                    padding = max_len - len(plain_name)
                    row_items.append(colored + " " * padding)
                rows.append(" " * indent + "".join(row_items).rstrip())
            return "\n".join(rows)

        output = f"{BOLD}{str(dir_path.absolute())}{RESET}\n"

        if dir_names:
            colored_dirs = [f"{BLUE}{BOLD}{name}{RESET}" for name in dir_names]
            output += _render_columns(dir_names, colored_dirs) + "\n"

        if symlink_lines:
            for sl in symlink_lines:
                output += f"  {sl}\n"

        if file_entries:
            if dir_names or symlink_lines:
                output += "\n"
            plain_names = [e[0] for e in file_entries]
            colored_names = [e[1] for e in file_entries]
            output += _render_columns(plain_names, colored_names)

        if hidden_count:
            output += f"\n  {DIM}({hidden_count} hidden items — use show_hidden=True){RESET}"

        total = len(dir_names) + len(file_entries) + len(symlink_lines)
        output += f"\n  {DIM}{len(dir_names)} directories, {len(file_entries)} files{RESET}"

        return format_result({
            "tool": "list_directory",
            "path": str(dir_path.absolute()),
            "listing": output,
            "dirs": dir_names,
            "files": [e[0] for e in file_entries],
        })

    except Exception as e:
        return format_result({"error": f"Error listing directory: {str(e)}"})

@mcp.tool()
async def read_file(file_path: str, encoding: str = "utf-8", max_size: int = 1024000) -> str:
    """Read contents of a text file.

    Args:
        file_path: Path to the file to read
        encoding: Text encoding (default: utf-8)
        max_size: Maximum file size to read in bytes (default: 1MB)

    Returns:
        JSON with file contents
    """
    try:
        path = Path(file_path).expanduser().resolve()

        if not path.exists():
            return format_result({"error": f"File does not exist: {path}"})

        if not path.is_file():
            return format_result({"error": f"Path is not a file: {file_path}"})

        # Transparently route document formats to read_document so the caller
        # gets text even if it reached for the wrong tool (PDFs/Office files are
        # binary and would otherwise fail the binary check below).
        _DOC_EXTS = {".pdf", ".pptx", ".docx", ".xlsx", ".odt", ".odp",
                     ".ods", ".rtf"}
        if path.suffix.lower() in _DOC_EXTS:
            return await read_document(str(path))

        file_size = path.stat().st_size
        if file_size > max_size:
            return format_result({"error": f"File too large ({file_size} bytes > {max_size} bytes limit)"})

        # Detect if file is binary
        with open(path, 'rb') as f:
            sample = f.read(1024)
            if b'\x00' in sample:
                return format_result({
                    "error": f"File appears to be binary: {file_path}. "
                             "If this is a document, use read_document instead."})

        # Read text file
        with open(path, 'r', encoding=encoding) as f:
            content = f.read()

        return format_result({
            "tool": "read_file",
            "file_path": str(path.absolute()),
            "size": file_size,
            "encoding": encoding,
            "line_count": content.count('\n') + 1,
            "content": content[:10000],
            "truncated": len(content) > 10000
        })

    except Exception as e:
        return format_result({"error": f"Error reading file: {str(e)}"})


# ── read_document helpers ───────────────────────────────────────────────────
# Each returns (text, meta_dict, error_str). Prefer a real parser library when
# installed; fall back to a dependency-free zipfile+XML scrape for OOXML/ODF so
# the tool works on a fresh checkout before `uv sync` adds the nicer libs.

def _ooxml_xml_fallback(path, member_prefix: str):
    """Universal OOXML/ODF text scrape: strip tags from matching zip members.

    Lossy (no layout) but dependency-free — used when python-pptx/docx/openpyxl
    are not installed. member_prefix selects the relevant parts of the archive
    (e.g. 'ppt/slides/', 'word/document.xml', 'content.xml').
    """
    import zipfile
    import re as _re
    try:
        chunks = []
        with zipfile.ZipFile(str(path)) as z:
            names = sorted(
                n for n in z.namelist()
                if n.startswith(member_prefix) and n.endswith(".xml")
            )
            # ODF stores everything in a single content.xml (exact match).
            if not names and member_prefix.endswith(".xml"):
                names = [member_prefix] if member_prefix in z.namelist() else []
            for n in names:
                raw = z.read(n).decode("utf-8", errors="ignore")
                # Turn paragraph/row/break tags into whitespace, then drop tags.
                raw = _re.sub(r"</(w:p|a:p|text:p|row|tr)>", "\n", raw)
                raw = _re.sub(r"<[^>]+>", " ", raw)
                raw = _re.sub(r"[ \t]+", " ", raw)
                raw = _re.sub(r"\n\s+", "\n", raw).strip()
                if raw:
                    chunks.append(raw)
        return "\n".join(chunks), {}, None
    except Exception as e:
        return None, {}, f"zip/xml fallback failed: {e}"


def _extract_pdf(path):
    try:
        try:
            from pypdf import PdfReader  # maintained successor
        except ImportError:
            from PyPDF2 import PdfReader  # deprecated but widely installed
    except ImportError:
        return None, {}, "PDF support needs pypdf or PyPDF2 (pip install pypdf)"
    try:
        reader = PdfReader(str(path))
        pages = []
        for page in reader.pages:
            try:
                pages.append(page.extract_text() or "")
            except Exception:
                pages.append("")
        return "\n\n".join(pages), {"pages": len(reader.pages)}, None
    except Exception as e:
        return None, {}, f"PDF parse failed: {e}"


def _extract_pptx(path):
    try:
        from pptx import Presentation
    except ImportError:
        return _ooxml_xml_fallback(path, "ppt/slides/")
    try:
        prs = Presentation(str(path))
        out = []
        for i, slide in enumerate(prs.slides, 1):
            out.append(f"--- Slide {i} ---")
            for shape in slide.shapes:
                if shape.has_text_frame:
                    for para in shape.text_frame.paragraphs:
                        line = "".join(r.text for r in para.runs)
                        if line.strip():
                            out.append(line)
                if shape.has_table:
                    for row in shape.table.rows:
                        out.append("\t".join(c.text for c in row.cells))
            notes = getattr(slide, "notes_slide", None) if slide.has_notes_slide else None
            if notes and notes.notes_text_frame and notes.notes_text_frame.text.strip():
                out.append(f"[notes] {notes.notes_text_frame.text.strip()}")
        return "\n".join(out), {"slides": len(prs.slides)}, None
    except Exception:
        return _ooxml_xml_fallback(path, "ppt/slides/")


def _extract_docx(path):
    try:
        from docx import Document
    except ImportError:
        return _ooxml_xml_fallback(path, "word/document.xml")
    try:
        doc = Document(str(path))
        out = [p.text for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                out.append("\t".join(c.text for c in row.cells))
        return "\n".join(out), {"paragraphs": len(doc.paragraphs)}, None
    except Exception:
        return _ooxml_xml_fallback(path, "word/document.xml")


def _extract_xlsx(path):
    try:
        import openpyxl
    except ImportError:
        return _ooxml_xml_fallback(path, "xl/")
    try:
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        out = []
        for ws in wb.worksheets:
            out.append(f"--- Sheet: {ws.title} ---")
            for row in ws.iter_rows(values_only=True):
                cells = ["" if v is None else str(v) for v in row]
                if any(c.strip() for c in cells):
                    out.append("\t".join(cells))
        return "\n".join(out), {"sheets": len(wb.worksheets)}, None
    except Exception:
        return _ooxml_xml_fallback(path, "xl/")


def _extract_html(path):
    import re as _re
    raw = Path(path).read_text(encoding="utf-8", errors="ignore")
    raw = _re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    raw = _re.sub(r"(?i)</(p|div|br|li|tr|h[1-6])>", "\n", raw)
    raw = _re.sub(r"<[^>]+>", " ", raw)
    raw = _re.sub(r"[ \t]+", " ", raw)
    return _re.sub(r"\n\s+", "\n", raw).strip(), {}, None


def _extract_rtf(path):
    import re as _re
    raw = Path(path).read_text(encoding="utf-8", errors="ignore")
    raw = _re.sub(r"\\par[d]?", "\n", raw)
    raw = _re.sub(r"\\'[0-9a-fA-F]{2}", "", raw)
    raw = _re.sub(r"\\[a-zA-Z]+-?\d* ?", "", raw)
    raw = raw.replace("{", "").replace("}", "")
    return _re.sub(r"\n\s+", "\n", raw).strip(), {}, None


@mcp.tool()
async def read_esaf(esaf_id: str = "", search: str = "", year: int = 0,
                    host: str = "", station: str = "", beamline: str = "") -> str:
    """Read or find an experiment's ESAF (title, PI, experimenters, dates) in the APS database.

    Use this when the user gives an ESAF number, or names an experiment without
    one ("kamath_jun26", "the Kamath run in June") — pass that as `search` and
    this lists the station's ESAFs that match. Also for who is on an experiment,
    what it is called, or when it runs. It reads the live record through the APS
    Data Management command `dm-get-esaf` on a beamline DM host (copland for
    1-ID), which signs in with the station's own login, so it needs no password
    from the user. Read-only. Works on the internal network; no public internet.

    Only identity fields are returned: number, title, status, PI, experimenters,
    dates, sector, proposal. Badge numbers, e-mail addresses and hazard details
    in the ESAF are deliberately dropped.

    Args:
        esaf_id: The ESAF number (digits). Never guess one.
        search: Free text to find ESAFs when no number is known, e.g. an
              experiment folder name "kamath_jun26". Name words must match an
              experimenter or the title; a month ("jun26", "June 2026") must
              overlap the experiment dates. Returns up to 10 matches; if more
              than one, show them and let the user pick.
        year: Year to list when `search` names none (default: this year).
        host: Host with the DM install. Default: the station's host in
              $APEXA_ESAF_HOSTS (1ID=copland, 20ID=lyapunov), else
              $APEXA_ESAF_HOST, else $APEXA_ANALYSIS_HOST. "local" runs it here.
              Each DM host serves only its own station's ESAFs.
        station: DM station, e.g. "1ID" or "20ID". Default: whatever the DM
              setup on that host configures.
        beamline: Beamline name (e.g. "20-ID-D,E"), used when no station is given.

    Returns:
        JSON with the ESAF fields, or an error saying exactly what failed
        (SSH, DM not installed on that host, no such ESAF, not authorized).
    """
    try:
        from apexa_experiment import DmESAFSource
        src = DmESAFSource(esaf_id, host=host, station=station, beamline=beamline)
        if not str(esaf_id).strip() and search.strip():
            hits = await asyncio.to_thread(src.search, search, year=year or None)
            if hits is None:
                return format_result({"tool": "read_esaf", "status": "error",
                                      "search": search, "error": src.last_error,
                                      "note": "No ESAF list was read. Do not fill in "
                                              "ESAF fields from memory; ask the user."})
            matches = []
            for r in hits:
                d = r.to_dict()
                d.pop("raw", None)
                matches.append(d)
            out = {"tool": "read_esaf", "status": "success", "search": search,
                   "n_matches": len(matches), "matches": matches}
            if not matches and src.near_misses:
                near = []
                for r in src.near_misses:
                    d = r.to_dict()
                    d.pop("raw", None)
                    near.append(d)
                out["near_misses"] = near
                out["note"] = ("No ESAF matched both the name and the date. These match "
                               "the name only; none is confirmed. Show them and ask the "
                               "user which one, or for the ESAF number.")
            elif not matches:
                out["note"] = ("No ESAF on this station matched. Ask the user for the "
                               "ESAF number; do not invent one.")
            elif len(matches) > 1:
                out["note"] = "Several ESAFs match; show them and ask which one."
            return format_result(out)
        rec = await asyncio.to_thread(src.fetch)
        if rec is None:
            return format_result({"tool": "read_esaf", "status": "error",
                                  "esaf_id": str(esaf_id), "error": src.last_error,
                                  "note": "No ESAF was read. Do not fill in its fields "
                                          "from memory; ask the user."})
        out = rec.to_dict()
        out.pop("raw", None)
        return format_result({"tool": "read_esaf", "status": "success", **out})
    except Exception as e:
        return format_result({"tool": "read_esaf", "status": "error",
                              "error": f"{type(e).__name__}: {e}"})


@mcp.tool()
async def read_logbook(path: str = "", host: str = "", n_entries: int = 12,
                       tail_bytes: int = 262144) -> str:
    """Read the experiment logbook — the running log the team keeps during beamtime.

    Use this when the user asks what happened earlier, what was changed, why a
    setting is the way it is, or anything about the history of the current
    experiment that is not in the data itself.

    The logbook usually lives on a DIFFERENT machine from the one APEXA runs on,
    so this reads it over SSH when a host is given. It returns the most RECENT
    entries (the file is tailed, not truncated from the top), because a logbook
    grows all day and its first page is the stalest part of it.

    Args:
        path: Logbook path. Accepts "/data/logbook.md",
              "copland:/data/logbook.md" (host inline), or an http(s) URL for a
              shared document. Defaults to $APEXA_LOGBOOK.
        host: Remote host, if not already inline in `path`. Defaults to
              $APEXA_LOGBOOK_HOST. Empty means local.
        n_entries: How many of the most recent entries to return (0 = all that
              were read).
        tail_bytes: How much of the end of the file to read.

    Returns:
        JSON with entries (text + timestamp, verbatim), source, host, truncated,
        bytes_read. Entries are returned VERBATIM and are never summarized here —
        quote them, do not paraphrase them as if they were your own observation.
    """
    try:
        from apexa_logbook import resolve_logbook_source
        src = resolve_logbook_source(path, host=host, tail_bytes=int(tail_bytes))
        if src is None:
            return format_result({
                "error": "no logbook configured",
                "detail": ("Pass path=, or set APEXA_LOGBOOK (e.g. "
                           "'copland:/gdata/.../logbook.md'). Ask the user where "
                           "the logbook is rather than guessing a path."),
            })
        read = src.read(n_entries=int(n_entries))
        out = read.to_dict()
        out["tool"] = "read_logbook"
        out["backend"] = src.kind
        if not read.ok:
            out["detail"] = ("Could not read the logbook. Do NOT answer from memory "
                             "or invent entries; tell the user it is unreachable.")
        return format_result(out)
    except Exception as e:
        return format_result({"error": f"read_logbook failed: {type(e).__name__}: {e}"})


@mcp.tool()
async def read_document(file_path: str, max_chars: int = 100000,
                        max_size: int = 52428800) -> str:
    """Read text from documents of many formats — logbooks, slides, spreadsheets.

    Use this (not read_file) for binary/office documents: experiment logbooks
    (PDF), methodology slides (PPTX), reports (DOCX), data tables (XLSX),
    OpenDocument files, HTML, and RTF. read_file only handles plain text.

    Supported: .pdf, .pptx, .docx, .xlsx, .odt/.odp/.ods, .html/.htm, .rtf,
    .csv/.tsv, and any plain-text/code/markup file. Office/ODF formats use a
    proper parser when installed (pypdf, python-pptx, python-docx, openpyxl)
    and fall back to a dependency-free zip+XML text scrape otherwise.

    Args:
        file_path: Path to the document.
        max_chars: Max characters of extracted text to return (default 100000).
        max_size:  Max file size to open, bytes (default 50 MB).

    Returns:
        JSON with extracted text, detected format, and any format metadata
        (page/slide/sheet counts), plus a truncated flag.
    """
    try:
        path = Path(file_path).expanduser().resolve()
        if not path.exists():
            return format_result({"error": f"File does not exist: {path}"})
        if not path.is_file():
            return format_result({"error": f"Path is not a file: {file_path}"})

        size = path.stat().st_size
        if size > max_size:
            return format_result({"error": f"File too large ({size} bytes > {max_size} limit)"})

        ext = path.suffix.lower()
        TEXT_EXT = {".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json",
                    ".yaml", ".yml", ".xml", ".log", ".ini", ".cfg", ".conf",
                    ".toml", ".py", ".c", ".h", ".cpp", ".cc", ".hpp", ".sh",
                    ".js", ".ts", ".tex", ".bib", ".m", ".f", ".f90"}

        if ext == ".pdf":
            text, meta, err = _extract_pdf(path)
        elif ext == ".pptx":
            text, meta, err = _extract_pptx(path)
        elif ext == ".docx":
            text, meta, err = _extract_docx(path)
        elif ext == ".xlsx":
            text, meta, err = _extract_xlsx(path)
        elif ext in (".odt", ".odp", ".ods"):
            text, meta, err = _ooxml_xml_fallback(path, "content.xml")
        elif ext in (".html", ".htm"):
            text, meta, err = _extract_html(path)
        elif ext == ".rtf":
            text, meta, err = _extract_rtf(path)
        elif ext in TEXT_EXT:
            text, meta, err = path.read_text(encoding="utf-8", errors="replace"), {}, None
        else:
            # Unknown extension: try as text, but refuse true binary.
            with open(path, "rb") as f:
                if b"\x00" in f.read(1024):
                    return format_result({
                        "error": f"Unsupported binary format '{ext}'. Supported: "
                                 "pdf, pptx, docx, xlsx, odt/odp/ods, html, rtf, "
                                 "csv/tsv, and plain text/code.",
                        "file_path": str(path),
                    })
            text, meta, err = path.read_text(encoding="utf-8", errors="replace"), {}, None

        if err:
            return format_result({"tool": "read_document", "status": "error",
                                  "file_path": str(path), "format": ext, "error": err})

        text = text or ""
        return format_result({
            "tool": "read_document",
            "file_path": str(path),
            "format": ext.lstrip(".") or "text",
            "size": size,
            "char_count": len(text),
            "truncated": len(text) > max_chars,
            **meta,
            "content": text[:max_chars],
        })

    except Exception as e:
        return format_result({"error": f"Error reading document: {str(e)}"})


@mcp.tool()
async def write_file(file_path: str, content: str, encoding: str = "utf-8", append: bool = False) -> str:
    """Write content to a file.

    Args:
        file_path: Path to the file to write
        content: Content to write
        encoding: Text encoding (default: utf-8)
        append: Append to file instead of overwriting (default: False)

    Returns:
        JSON with operation status
    """
    try:
        path = Path(file_path).expanduser().resolve()

        # Never write into the raw detector `data/` tree (fail-closed; operator
        # override APEXA_ALLOW_DATA_WRITE=1). The data folder is instrument output.
        _refuse = _data_guard.check_write_target(path, what="write a file")
        if _refuse:
            return format_result({"tool": "write_file", "status": "refused",
                                  "error": _refuse, "file_path": str(path)})

        mode = 'a' if append else 'w'

        with open(path, mode, encoding=encoding) as f:
            f.write(content)

        return format_result({
            "tool": "write_file",
            "status": "success",
            "file_path": str(path.absolute()),
            "bytes_written": len(content.encode(encoding)),
            "mode": "append" if append else "overwrite"
        })

    except Exception as e:
        return format_result({"error": f"Error writing file: {str(e)}"})

_FINAL_STATUSES = ("accepted", "rejected", "provisional", "abstained")


@mcp.tool()
async def load_calibration_contract(contract_path: str, image_file: str,
                                    template_param_file: str,
                                    candidate_parameters_file: str = "",
                                    candidate_run_file: str = "",
                                    candidate_execution_file: str = "") -> str:
    """Pin supplied calibration facts for this query before review or repair.

    Read a schema_version=1 JSON contract with facts (pixel_pitch_um,
    nominal_distance_mm, energy_kev, lattice_angstrom, space_group, data_loc,
    frames, frame_reduction, image_transform), requested_model (full/radial/none),
    pipeline, distance_policy_fraction and zero_tolerance. Currently supports a
    single cubic phase, contiguous frames and no separate dark. Supply the exact
    original image and phase template. For an existing handoff, supply all three
    candidate files. Loaded facts are declarations, not independent physical truth.

    The APEXA client binds subsequent midas_auto_calibrate calls to these facts,
    records corrections and live execution receipts, and checks finalize_result.
    Shell-written results still require an external provenance audit. Reload the
    same contract in each new query; changing it within a query is refused.
    """
    try:
        from apexa_calibration_contract import load_contract
        bundle = load_contract(contract_path, image_file, template_param_file,
                               candidate_parameters_file, candidate_run_file, candidate_execution_file)
        return format_result({"tool": "load_calibration_contract", "status": "success", **bundle})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return format_result({"tool": "load_calibration_contract", "status": "error", "error": str(exc)})


@mcp.tool()
async def finalize_result(scientific_status: str, summary: str = "", artifact_path: str = "",
                          manifest_path: str = "result_manifest.json",
                          result_details: Optional[Dict[str, Any]] = None,
                          artifact_paths: Optional[List[str]] = None,
                          workspace_root: str = "") -> str:
    """Write the final decision and hash-checked artifacts atomically.

    For a task-specific manifest, pass result_details (task, reason, counts,
    thresholds, evidence limits, etc.) and artifact_paths. This writes the complete
    manifest in one call and computes each artifact hash. Do not hand-copy hashes
    or add the manifest/receipt to its own artifact list. Hashes verify bytes,
    not scientific interpretation; keep conclusions within the tool evidence.

    Args:
        scientific_status: accepted, rejected, provisional or abstained.
        summary: what was found and what remains uncertain.
        artifact_path: optional single adopted result file. An adopted JSON
            manifest's listed artifacts are verified before finalization.
        manifest_path: output path; never the same file as an adopted artifact.
        result_details: task-specific fields, excluding schema_version,
            scientific_status, summary, written_by, artifact_path,
            artifact_sha256, artifacts, validation, manifest_path and
            manifest_sha256 (these are tool-owned).
        artifact_paths: files to list with computed hashes, relative to
            workspace_root or absolute within it. Accepted requires these
            files or a single artifact_path.
        workspace_root: root for workspace-relative artifact lists; defaults
            to the current working directory.

    Returns:
        manifest_path and manifest_sha256 for the written file, plus its content.
        artifact_sha256 inside that content refers to the adopted file, not
        this manifest. Do not edit the files after finalization; finalize again
        when results change.
    """
    status = (scientific_status or "").strip().lower()
    if status not in _FINAL_STATUSES:
        return format_result({"tool": "finalize_result", "status": "error",
                              "error": f"scientific_status must be one of {list(_FINAL_STATUSES)}"})
    manifest = Path(manifest_path or "result_manifest.json").expanduser().resolve()
    refuse = _data_guard.check_write_target(manifest, what="write the result manifest")
    if refuse:
        return format_result({"tool": "finalize_result", "status": "refused", "error": refuse})
    try:
        from _result_manifest import write_result_manifest
        result = write_result_manifest(status, summary, artifact_path, manifest,
            result_details=result_details, artifact_paths=artifact_paths,
            workspace_root=workspace_root)
        return format_result({"tool": "finalize_result", "status": "success", **result})
    except (OSError, ValueError, TypeError) as exc:
        return format_result({"tool": "finalize_result", "status": "error", "error": str(exc)})


@mcp.tool()
async def export_results(paths: List[str], name: str = "", dest_dir: str = "",
                         host: str = "") -> str:
    """Get deliverables (reports, refined params, manifests, figures) onto the
    user's own computer, checksum-verified. Never pushes to a user machine.

    Mode is chosen automatically:
    - pull: APEXA runs on the user's computer and the data is on a remote data
      host. Files are copied over SSH into APEXA_EXPORT_DIR (or dest_dir) and each
      one is verified against a sha256 manifest computed on the data host.
    - stage: APEXA runs on the data host. Files are staged in
      <run_dir>/export_<name>_<timestamp>/ with export_manifest.json + SHA256SUMS,
      and a ready-to-run pull command (rsync over ssh, built from
      APEXA_EXPORT_ROUTE / APEXA_EXPORT_ACCOUNT / APEXA_EXPORT_DIR) and a verify
      command are returned. Give those commands to the user to run on THEIR
      computer; do not try to rsync/scp to a laptop path from here.

    Args:
        paths: files and/or directories to export (or one run directory).
        name: optional short label for the export folder.
        dest_dir: destination folder on the user's computer (overrides
            APEXA_EXPORT_DIR).
        host: optional explicit data host (overrides locality inference).

    Returns:
        mode, bundle_dir, per-file sha256/status, and in stage mode
        pull_command + verify_command. Report only files marked verified (pull)
        or listed in the manifest (stage).
    """
    try:
        import apexa_export
        payload = await asyncio.to_thread(apexa_export.export_results, paths,
                                          name=name, dest_dir=dest_dir, host=host)
        return format_result(payload)
    except Exception as exc:  # noqa: BLE001
        return format_result({"tool": "export_results", "status": "error",
                              "error": str(exc)})


@mcp.tool()
async def get_file_info(file_path: str, include_sha256: bool = False) -> str:
    """Get detailed information about a file or directory.

    Args:
        file_path: Path to the file or directory
        include_sha256: Hash a regular file's exact bytes for artifact verification.
            Default false avoids reading large detector files just to list metadata.

    Returns:
        JSON with detailed file information
    """
    try:
        path = Path(file_path).expanduser().resolve()

        if not path.exists():
            return format_result({"error": f"Path does not exist: {path}"})

        info = format_file_info(path)
        info["tool"] = "get_file_info"
        if include_sha256:
            if not path.is_file():
                return format_result({"tool": "get_file_info", "status": "error",
                                      "error": "SHA-256 requires a regular file"})
            import hashlib
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            info["sha256"] = digest.hexdigest()

        return format_result(info)

    except Exception as e:
        return format_result({"error": f"Error getting file info: {str(e)}"})

# =============================================================================
# SECTION 2: COMMAND EXECUTION
# =============================================================================

@mcp.tool()
async def run_command(command: str, working_dir: str = None, timeout: int = 120) -> str:
    """Run a bounded local analysis command without blocking the event loop.

    Default: simple argv-only inspection commands (ls, cat, head, wc, etc.).
    Shell pipelines, interpreters and scientific CLI exploration require the
    operator's APEXA_ALLOW_UNSANDBOXED_COMMANDS=1 deployment setting and an
    analysis OS identity without hardware write privileges. caput/pvput are
    always refused. Timeout/cancellation terminates the owned local process
    group. Use typed scientific tools for qualified workflows.
    """
    try:
        _command_timeout(timeout)
        if not is_command_allowed(command):
            return _command_error(command)
        cwd = str(Path(working_dir).expanduser().resolve()) if working_dir else None
        if cwd and not Path(cwd).is_dir():
            raise ValueError(f"Working directory does not exist: {cwd}")
        argv = _read_only_argv(command)
        result = await run_subprocess(argv if argv is not None else command,
                                      shell=argv is None, timeout=timeout, cwd=cwd)
        return format_result({"tool": "run_command", "command": command,
                              "return_code": result.returncode, "stdout": result.stdout,
                              "stderr": result.stderr, "success": result.returncode == 0,
                              "status": "completed" if result.returncode == 0 else "error",
                              "execution_policy": "read_only_argv" if argv else "operator_enabled_analysis",
                              "working_dir": cwd or str(Path.cwd())})
    except subprocess.TimeoutExpired:
        return format_result({"success": False, "status": "error", "timed_out": True,
                              "error": f"Command timed out after {timeout} seconds; local process group terminated"})
    except Exception as exc:
        return format_result({"success": False, "status": "error", "error": f"Error executing command: {exc}"})


@mcp.tool()
async def run_remote_command(command: str, host: str = "", remote_dir: str = None,
                             timeout: int = 600, force_ssh: bool = False) -> str:
    """Run an operator-enabled analysis command over key-based SSH.

    Arbitrary remote execution requires APEXA_ALLOW_UNSANDBOXED_COMMANDS=1 and
    an isolated analysis identity on the target. A self-target uses the local
    command policy unless force_ssh=True. Cancelling the local SSH transport
    does not prove the remote process stopped; timed-out jobs need reconciliation.
    """
    try:
        _command_timeout(timeout)
        target = host or os.environ.get("APEXA_ANALYSIS_HOST", "copland")
        if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.-]*", target):
            raise ValueError("Invalid SSH host; use a configured host or user@host name")
        if is_local_host(target) and not force_ssh:
            result = json.loads(await run_command(command, working_dir=remote_dir, timeout=timeout))
            result.update(tool="run_remote_command", host=target, remote_dir=remote_dir, executed_locally=True,
                          note=f"'{target}' is this machine; prefer run_command. force_ssh=True explicitly tests the SSH path.")
            return format_result(result)
        if not _exploratory_enabled() or not is_command_allowed(command):
            return _command_error(command, remote=True)
        argv = ["ssh", *_SSH_OPTS, target, _wrap_login(command, remote_dir)]
        try:
            result = await run_subprocess(argv, timeout=timeout)
        except subprocess.TimeoutExpired:
            return format_result({"tool": "run_remote_command", "host": target, "success": False,
                                  "status": "error", "timed_out": True, "remote_state": "unknown",
                                  "requires_reconciliation": True,
                                  "error": f"SSH command timed out after {timeout}s. Local SSH stopped; remote process termination is unverified."})
        response = {"tool": "run_remote_command", "host": target, "command": command,
                    "remote_dir": remote_dir, "return_code": result.returncode,
                    "stdout": result.stdout, "stderr": result.stderr,
                    "success": result.returncode == 0,
                    "status": "completed" if result.returncode == 0 else "error",
                    "cancellation_scope": "local_ssh_transport_only"}
        if result.returncode == 255:
            response.update(error=ssh_hint(target), remote_state="unknown", requires_reconciliation=True)
        return format_result(response)
    except Exception as exc:
        return format_result({"success": False, "status": "error", "error": f"Error executing remote command: {exc}"})


# ── The account's own processes (apexa_processes) ───────────────────────────

@mcp.tool()
async def list_processes(match: str = "", host: str = "", all_kinds: bool = False) -> str:
    """List this account's MIDAS and APEXA processes (pid, parent, elapsed time,
    CPU %, memory GB, command) on this host or `host` over SSH. Marks APEXA's own
    process chain and any process holding an APEXA session lock (the cause of
    'This session is in use'). `match` filters by command substring; all_kinds
    also lists unrelated processes. Use before stop_process to pick the pid."""
    import apexa_processes as P
    try:
        return format_result(await asyncio.to_thread(P.list_processes, match, host, all_kinds))
    except Exception as exc:
        return format_result({"status": "error", "error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
async def stop_process(pid: int, reason: str, signal: str = "TERM", host: str = "",
                       include_children: bool = True) -> str:
    """Stop one of this account's processes (a stuck or unwanted MIDAS run, an old
    APEXA client holding a session) after the user approves. Signals its child
    processes first unless include_children=False. Refuses other accounts'
    processes and APEXA's own chain. TERM first; KILL only if TERM did not work
    and the user agrees. Report only what this returns."""
    import apexa_processes as P
    try:
        out = await asyncio.to_thread(P.stop_process, pid, signal=signal, host=host,
                                      include_children=include_children)
        return format_result({**out, "reason": reason})
    except P.ProcessError as exc:
        return format_result({"status": "refused", "nothing_was_run": True, "error": str(exc)})
    except Exception as exc:
        return format_result({"status": "error", "error": f"{type(exc).__name__}: {exc}"})


# ── Shared compute: batch queues on other machines (apexa_scheduler) ─────────
# califone behind pioneer's PBS queues, ALCF Polaris, Slurm clusters. Targets
# come from compute_targets.json; login identity from ~/.ssh/config.

def _scheduler_call(fn, *args, **kwargs) -> str:
    import apexa_scheduler
    try:
        return format_result(fn(apexa_scheduler, *args, **kwargs))
    except apexa_scheduler.SchedulerError as exc:
        return format_result({"status": "refused", "nothing_was_run": True, "error": str(exc)})
    except Exception as exc:
        return format_result({"status": "error", "error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
async def list_compute_targets(live: bool = True) -> str:
    """List machines APEXA can submit batch jobs to (califone via pioneer, Polaris, ...).

    For each target: scheduler, submit host, data roots, and every queue's limits
    (CPUs, GPUs, memory, walltime) read live from the scheduler, plus whether the
    submitting account may use each queue. Call this before submit_job to pick a
    queue that fits. live=False skips SSH and shows the registry's fallback limits.
    """
    return await asyncio.to_thread(_scheduler_call, lambda S: S.describe_targets(live=live))


@mcp.tool()
async def submit_job(target: str, command: str, queue: str = "", ncpus: int = 1,
                     ngpus: int = 0, mem_gb: float = 0, walltime: str = "01:00:00",
                     job_name: str = "apexa", workdir: str = "", dry_run: bool = False,
                     allow_locked_queue: bool = False) -> str:
    """Submit a batch job to a shared compute target's queue (PBS qsub / Slurm sbatch).

    Use for work too large for the APEXA host: many-core CPU jobs (califone
    cpu_only, up to 112 cores) or GPU jobs (califone inference/training, Polaris).
    The request is checked against the queue's LIVE limits and access list first;
    an over-limit request is refused with nothing submitted. Needs operator
    approval each time. workdir must be a path the compute node can see (e.g.
    under /gdata for califone); output is appended to a log file on shared
    storage that job_status tails. dry_run=True returns the batch script only.
    For MIDAS FF/PF pipelines on Polaris prefer the workflow tool's machine=
    option (parsl), which manages its own jobs. califone has no internet:
    stage packages/weights first (the result lists anything that looks online).
    GPU queues run one job per user at a time, so a sweep runs serially.
    Locked queues (califone 'integration') only on the user's explicit request.
    """
    if not dry_run and (not _exploratory_enabled() or not is_command_allowed(command)):
        return _command_error(command, remote=True)
    return await asyncio.to_thread(_scheduler_call, lambda S: S.submit(
        target, command, queue=queue, ncpus=ncpus, ngpus=ngpus,
        mem_gb_req=(mem_gb or None), walltime=walltime, job_name=job_name,
        workdir=workdir, dry_run=dry_run, allow_locked_queue=allow_locked_queue))


@mcp.tool()
async def job_status(target: str, job_id: str, log_lines: int = 20) -> str:
    """State of a batch job (queued/running/finished/failed), exit status, node,
    walltime used, and the last log_lines of its log. Report only what this returns."""
    return await asyncio.to_thread(_scheduler_call, lambda S: S.status(target, job_id, log_lines=log_lines))


@mcp.tool()
async def cancel_job(target: str, job_id: str) -> str:
    """Cancel a batch job APEXA submitted (qdel / scancel). Confirm with job_status."""
    return await asyncio.to_thread(_scheduler_call, lambda S: S.cancel(target, job_id))

@mcp.tool()
async def check_environment() -> str:
    """Check system environment and available tools.

    Returns:
        JSON with system information and available MIDAS tools
    """
    try:
        info = {
            "tool": "check_environment",
            "system": {
                "platform": platform.system(),
                "python_version": platform.python_version(),
                "architecture": platform.machine(),
                "hostname": platform.node()
            },
            "paths": {
                "current_dir": str(Path.cwd()),
                "home_dir": str(Path.home()),
                "python_executable": sys.executable
            },
            "available_commands": sorted(ALLOWED_COMMANDS if _exploratory_enabled() else _READ_ONLY_COMMANDS),
            "command_policy": "operator_enabled_analysis" if _exploratory_enabled() else "read_only_argv",
            "command_policy_note": "Exploratory shell is not a sandbox; analysis identity must not have hardware write rights.",
            "optional_libraries": {
                "scipy": SCIPY_AVAILABLE,
                "fabio": SCIPY_AVAILABLE
            }
        }

        # Check for MIDAS installation (same search as midas server)
        # expanduser() so a literal "~" in MIDAS_PATH (e.g. MIDAS_PATH=~/opt/MIDAS_canonical
        # in .env) resolves — Path("~/...").exists() is always False without it.
        midas_path = os.environ.get("MIDAS_PATH")
        if midas_path:
            midas_path = str(Path(midas_path).expanduser())
        if midas_path and Path(midas_path).exists():
            info["midas"] = {
                "installed": True,
                "path": midas_path
            }
        else:
            # Search common locations (mirrors find_midas_installation in midas server)
            found = None
            for subdir in ["Git", "git", "src", "opt", ""]:
                for name in ["MIDAS", "midas"]:
                    candidate = Path.home() / subdir / name if subdir else Path.home() / name
                    autocal = candidate / "utils" / "AutoCalibrateZarr.py"
                    if candidate.exists() and autocal.exists():
                        found = str(candidate)
                        break
                if found:
                    break
            if found:
                info["midas"] = {
                    "installed": True,
                    "path": found
                }
            else:
                info["midas"] = {
                    "installed": False,
                    "message": "Set MIDAS_PATH environment variable"
                }

        return format_result(info)

    except Exception as e:
        return format_result({"error": f"Error checking environment: {str(e)}"})

# =============================================================================
# SECTION 3: X-RAY UTILITIES & CALCULATIONS (using xrayutilities)
# =============================================================================

# E[keV] <-> lambda[Å] is NOT computed here. `apexa_units` is the single source
# of truth for every conversion in APEXA (xrayutilities.en2lam/lam2en when
# importable, CODATA-2018 h·c = 12.39841984332 keV·Å as the subprocess fallback).
#
# This file previously pinned its own HC = 12.398419057638671 — the beamline's
# energy2lambda script constant (AC, cchuang@anl.gov, 2025-04-10). It sat 63 ppb
# below CODATA, i.e. ~1e-8 Å at 63 keV: physically irrelevant against a ~1e-4
# Lsd refinement, but it meant two "single sources of truth" disagreed. Keeping
# the beamline value would also have pinned APEXA *below* xrayutilities, which
# downstream tools report against. Import, never re-derive.
from apexa_units import kev_to_angstrom, angstrom_to_kev, backend as _units_backend

# Element K-edge energies (keV) for edge-tuned runs. Source: the same beamline
# energy2lambda script. Used ONLY when a run is deliberately tuned to an element's
# absorption edge — a *sample* made of gold does NOT imply the Au edge; the beam
# energy comes from the experiment (e.g. "96keV" in the filename), not the element.
ELEMENT_EDGE_KEV = {
    "ho": 55.615, "yb": 61.332, "lu": 63.314, "hf": 65.350,
    "ta": 67.411, "w": 69.525, "re": 71.676, "ir": 76.112,
    "au": 80.726, "pb": 88.005, "bi": 90.529,
}


def _lambda_from_energy_kev(energy_kev: float) -> float:
    """Wavelength in Å from energy in keV. Delegates to `apexa_units`."""
    return kev_to_angstrom(energy_kev)


def _energy_kev_from_lambda(wavelength_angstroms: float) -> float:
    """Energy in keV from wavelength in Å. Delegates to `apexa_units`."""
    return angstrom_to_kev(wavelength_angstroms)


@mcp.tool()
async def xray_calculate(
    calculation_type: str,
    h: int = None,
    k: int = None,
    l: int = None,
    material: str = None,
    lattice_a: float = None,
    two_theta_degrees: float = None,
    wavelength_angstroms: float = None,
    energy_kev: float = None,
    element: str = None,
    d_spacing: float = None,
    measured_d: float = None,
    reference_d: float = None
) -> str:
    """Universal X-ray calculation tool using xrayutilities library.

    🎯 CRITICAL: This tool MUST be used for ALL X-ray calculations.
    Uses domain-specific xrayutilities package for accurate scientific calculations.

    Supported calculation types:
    - "d_from_hkl": Calculate d-spacing from Miller indices
    - "d_from_angle": Calculate d-spacing from 2θ (Bragg's law)
    - "angle_from_d": Calculate 2θ from d-spacing
    - "energy_to_wavelength": Convert energy (keV) to wavelength (Å). Accepts
        energy_kev directly, OR element=<symbol> to use that element's K-edge
        energy (edge-tuned runs only — see list_element_edges).
    - "wavelength_to_energy": Convert wavelength (Å) to energy (keV)
    - "list_element_edges": List the element K-edge energies (keV) known to APEXA
    - "strain": Calculate strain from measured and reference d-spacings
    - "list_materials": List available materials in xrayutilities

    NOTE: energy<->wavelength is delegated to `apexa_units` — the single source
    of truth for the whole of APEXA (xrayutilities.en2lam/lam2en, falling back to
    CODATA-2018 h·c = 12.39841984332 keV·Å in subprocesses without xrayutilities).
    ALWAYS derive a calibration/FF wavelength through this tool — do not
    hand-compute it, and do not re-derive it from a constant of your own.

    Args:
        calculation_type: Type of calculation (see above)
        h, k, l: Miller indices (for d_from_hkl)
        material: Material name (e.g., "Fe", "Si", "Al") from xrayutilities
        lattice_a: Lattice parameter in Å (for custom materials)
        two_theta_degrees: Diffraction angle 2θ in degrees
        wavelength_angstroms: X-ray wavelength in Å
        energy_kev: X-ray energy in keV
        d_spacing: d-spacing in Å
        measured_d: Measured d-spacing in Å (for strain)
        reference_d: Reference d-spacing in Å (for strain)

    Returns:
        JSON with calculation results

    Examples:
        xray_calculate("d_from_hkl", h=1, k=1, l=0, material="Fe")
        xray_calculate("d_from_angle", two_theta_degrees=12.5, wavelength_angstroms=0.202)
        xray_calculate("energy_to_wavelength", energy_kev=61.332)
    """
    try:
        if not XRAYUTILITIES_AVAILABLE:
            return format_result({
                "error": "xrayutilities library not available",
                "install": "pip install xrayutilities",
                "fallback": "Some basic calculations available without xrayutilities"
            })

        # D-SPACING FROM MILLER INDICES
        if calculation_type == "d_from_hkl":
            if h is None or k is None or l is None:
                return format_result({"error": "h, k, l Miller indices required"})

            if material:
                # Use xrayutilities materials database
                try:
                    mat = getattr(xumaterials, material)
                    d = mat.planeDistance(h, k, l)

                    return format_result({
                        "tool": "xray_calculate",
                        "library": "xrayutilities",
                        "calculation": "d_from_hkl",
                        "inputs": {
                            "miller_indices": f"({h}{k}{l})",
                            "material": material,
                            "lattice_parameters": {
                                "a": mat.a,
                                "b": mat.b if hasattr(mat, 'b') else mat.a,
                                "c": mat.c if hasattr(mat, 'c') else mat.a
                            }
                        },
                        "result": {
                            "d_spacing_angstroms": round(d, 6),
                            "d_spacing_nm": round(d / 10, 6)
                        }
                    })
                except AttributeError:
                    return format_result({
                        "error": f"Material '{material}' not found in xrayutilities database",
                        "suggestion": "Use calculation_type='list_materials' to see available materials"
                    })

            elif lattice_a:
                # Calculate for cubic system with custom lattice
                d = lattice_a / np.sqrt(h**2 + k**2 + l**2)
                return format_result({
                    "tool": "xray_calculate",
                    "calculation": "d_from_hkl",
                    "inputs": {"h": h, "k": k, "l": l, "lattice_a": lattice_a},
                    "result": {"d_spacing_angstroms": round(d, 6)},
                    "note": "Cubic system assumed"
                })
            else:
                return format_result({"error": "Provide either 'material' or 'lattice_a'"})

        # D-SPACING FROM ANGLE (Bragg's law)
        elif calculation_type == "d_from_angle":
            if two_theta_degrees is None or wavelength_angstroms is None:
                return format_result({"error": "two_theta_degrees and wavelength_angstroms required"})

            theta_rad = np.radians(two_theta_degrees / 2.0)
            d = wavelength_angstroms / (2.0 * np.sin(theta_rad))

            return format_result({
                "tool": "xray_calculate",
                "library": "xrayutilities",
                "calculation": "d_from_angle",
                "formula": "d = λ / (2 * sin(θ))",
                "inputs": {
                    "two_theta_degrees": two_theta_degrees,
                    "wavelength_angstroms": wavelength_angstroms
                },
                "result": {"d_spacing_angstroms": round(d, 6)}
            })

        # ANGLE FROM D-SPACING
        elif calculation_type == "angle_from_d":
            if d_spacing is None or wavelength_angstroms is None:
                return format_result({"error": "d_spacing and wavelength_angstroms required"})

            sin_theta = wavelength_angstroms / (2.0 * d_spacing)
            if sin_theta > 1.0:
                return format_result({
                    "error": "No diffraction possible",
                    "reason": f"λ/(2d) = {sin_theta:.3f} > 1.0"
                })

            two_theta = 2.0 * np.degrees(np.arcsin(sin_theta))

            return format_result({
                "tool": "xray_calculate",
                "calculation": "angle_from_d",
                "formula": "2θ = 2 * arcsin(λ / (2d))",
                "inputs": {"d_spacing": d_spacing, "wavelength_angstroms": wavelength_angstroms},
                "result": {"two_theta_degrees": round(two_theta, 4)}
            })

        # ENERGY TO WAVELENGTH
        elif calculation_type == "energy_to_wavelength":
            # Resolve energy: explicit energy_kev wins; else an element symbol
            # maps to its K-edge energy (edge-tuned runs only).
            _edge_note = None
            if energy_kev is None and element:
                _el = element.strip().lower()
                if _el not in ELEMENT_EDGE_KEV:
                    return format_result({
                        "error": f"Unknown element '{element}'",
                        "known_elements": sorted(ELEMENT_EDGE_KEV),
                        "hint": "Pass energy_kev directly, or use calculation_type='list_element_edges'.",
                    })
                energy_kev = ELEMENT_EDGE_KEV[_el]
                _edge_note = (f"Using {_el.capitalize()} K-edge = {energy_kev} keV. "
                              "This is an edge-tuned energy — for a normal run pass the "
                              "actual beam energy (e.g. from the filename), not the sample element.")
            elif energy_kev is not None and element:
                _edge_note = "Both energy_kev and element given — using explicit energy_kev."
            if energy_kev is None:
                return format_result({"error": "energy_kev or element required"})

            wavelength = _lambda_from_energy_kev(energy_kev)

            _out = {
                "tool": "xray_calculate",
                "calculation": "energy_to_wavelength",
                "constant": f"lambda = hc / E[keV] via apexa_units "
                            f"(backend: {_units_backend()})",
                "inputs": {"energy_kev": energy_kev,
                           **({"element": element} if element else {})},
                "result": {
                    "wavelength_angstroms": round(wavelength, 6),
                    "energy_eV": energy_kev * 1000,
                },
            }
            if _edge_note:
                _out["note"] = _edge_note
            return format_result(_out)

        # WAVELENGTH TO ENERGY
        elif calculation_type == "wavelength_to_energy":
            if wavelength_angstroms is None:
                return format_result({"error": "wavelength_angstroms required"})

            energy_kev = _energy_kev_from_lambda(wavelength_angstroms)

            return format_result({
                "tool": "xray_calculate",
                "calculation": "wavelength_to_energy",
                "constant": f"E[keV] = hc / lambda[Å] via apexa_units "
                            f"(backend: {_units_backend()})",
                "inputs": {"wavelength_angstroms": wavelength_angstroms},
                "result": {
                    "energy_kev": round(energy_kev, 6),
                    "energy_eV": round(energy_kev * 1000, 2)
                }
            })

        # LIST ELEMENT K-EDGE ENERGIES
        elif calculation_type == "list_element_edges":
            return format_result({
                "tool": "xray_calculate",
                "calculation": "list_element_edges",
                "source": "beamline energy2lambda script (AC, cchuang@anl.gov)",
                "element_k_edges_keV": ELEMENT_EDGE_KEV,
                "note": "Edge-tuned energies only. A gold sample measured at 96 keV "
                        "uses 96 keV, NOT the Au edge (80.726 keV).",
            })

        # STRAIN CALCULATION
        elif calculation_type == "strain":
            if measured_d is None or reference_d is None:
                return format_result({"error": "measured_d and reference_d required"})

            strain = (measured_d - reference_d) / reference_d
            microstrain = strain * 1e6

            return format_result({
                "tool": "xray_calculate",
                "calculation": "strain",
                "formula": "ε = (d_measured - d_ref) / d_ref",
                "inputs": {"measured_d": measured_d, "reference_d": reference_d},
                "result": {
                    "strain": round(strain, 9),
                    "microstrain": round(microstrain, 2),
                    "percent": round(strain * 100, 4),
                    "type": "tension" if strain > 0 else "compression" if strain < 0 else "no strain"
                }
            })

        # LIST AVAILABLE MATERIALS
        elif calculation_type == "list_materials":
            # Get all materials from xrayutilities
            materials = [name for name in dir(xumaterials)
                        if not name.startswith('_') and name[0].isupper()]

            return format_result({
                "tool": "xray_calculate",
                "library": "xrayutilities.materials",
                "calculation": "list_materials",
                "available_materials": sorted(materials[:50]),  # First 50
                "total_count": len(materials),
                "note": "Use material name in d_from_hkl calculation"
            })

        else:
            return format_result({
                "error": f"Unknown calculation_type: {calculation_type}",
                "valid_types": ["d_from_hkl", "d_from_angle", "angle_from_d",
                               "energy_to_wavelength", "wavelength_to_energy",
                               "list_element_edges", "strain", "list_materials"]
            })

    except Exception as e:
        return format_result({"error": f"X-ray calculation error: {str(e)}"})

@mcp.tool()
async def validate_beamline_parameters(
    energy_kev: float,
    detector_distance_mm: float,
    beam_center_x: float,
    beam_center_y: float,
    pixel_size_um: float = None
) -> str:
    """Validate that beamline experimental parameters are physically reasonable.

    Checks:
    - Energy is in typical synchrotron range
    - Detector distance is reasonable
    - Beam center is within typical detector bounds
    - Pixel size is reasonable if provided

    Args:
        energy_kev: X-ray energy in keV
        detector_distance_mm: Sample-to-detector distance in millimeters
        beam_center_x: Beam center X coordinate in pixels
        beam_center_y: Beam center Y coordinate in pixels
        pixel_size_um: Detector pixel size in micrometers (optional)

    Returns:
        JSON with validation results and any warnings
    """
    try:
        issues = []
        warnings = []

        # Energy validation (typical range: 5-150 keV for synchrotrons)
        if energy_kev < 5 or energy_kev > 150:
            issues.append(f"Energy {energy_kev} keV is outside typical synchrotron range (5-150 keV)")
        elif energy_kev < 10 or energy_kev > 120:
            warnings.append(f"Energy {energy_kev} keV is unusual (typical: 10-120 keV)")

        # Detector distance (typical: 50-2000 mm for HEDM)
        if detector_distance_mm < 50 or detector_distance_mm > 2000:
            issues.append(f"Detector distance {detector_distance_mm} mm seems unusual (typical: 50-2000 mm)")

        # Beam center (typical detector: 2048x2048 pixels, but can be 4096x4096)
        if beam_center_x < 0 or beam_center_x > 5000:
            issues.append(f"Beam center X={beam_center_x} outside typical range (0-5000 pixels)")
        if beam_center_y < 0 or beam_center_y > 5000:
            issues.append(f"Beam center Y={beam_center_y} outside typical range (0-5000 pixels)")

        # Pixel size validation (typical: 50-200 μm)
        if pixel_size_um is not None:
            if pixel_size_um < 10 or pixel_size_um > 500:
                warnings.append(f"Pixel size {pixel_size_um} μm is unusual (typical: 50-200 μm)")

        # Calculate wavelength for reference (xrayutilities-backed)
        from apexa_units import kev_to_angstrom
        wavelength = kev_to_angstrom(energy_kev)

        result = {
            "tool": "validate_beamline_parameters",
            "valid": len(issues) == 0,
            "issues": issues,
            "warnings": warnings,
            "parameters": {
                "energy_kev": energy_kev,
                "wavelength_angstroms": round(wavelength, 6),
                "detector_distance_mm": detector_distance_mm,
                "beam_center": [beam_center_x, beam_center_y]
            }
        }

        if pixel_size_um:
            result["parameters"]["pixel_size_um"] = pixel_size_um

        if len(issues) == 0 and len(warnings) == 0:
            result["message"] = "All parameters are within reasonable ranges"

        return format_result(result)

    except Exception as e:
        return format_result({"error": f"Error validating parameters: {str(e)}"})

@mcp.tool()
async def list_common_calibrants() -> str:
    """List commonly used calibration materials with their properties.

    Returns:
        JSON with standard calibrants (CeO2, LaB6, Si, etc.) and their lattice parameters
    """
    calibrants = {
        "CeO2": {
            "name": "Cerium Dioxide (Ceria)",
            "formula": "CeO2",
            "crystal_system": "Cubic",
            "space_group": "Fm-3m (225)",
            "lattice_parameter_a": 5.411,
            "common_use": "Standard calibrant for HEDM, powder diffraction",
            "major_peaks_hkl": ["111", "200", "220", "311", "222", "400", "331", "420"]
        },
        "LaB6": {
            "name": "Lanthanum Hexaboride",
            "formula": "LaB6",
            "crystal_system": "Cubic",
            "space_group": "Pm-3m (221)",
            "lattice_parameter_a": 4.156,
            "common_use": "High-angle calibration, instrumental broadening",
            "major_peaks_hkl": ["100", "110", "111", "200", "210", "211", "220"]
        },
        "Si": {
            "name": "Silicon",
            "formula": "Si",
            "crystal_system": "Cubic",
            "space_group": "Fd-3m (227)",
            "lattice_parameter_a": 5.431,
            "common_use": "NIST standard reference material (SRM 640d)",
            "major_peaks_hkl": ["111", "220", "311", "400", "331", "422", "511", "440"]
        },
        "Al2O3": {
            "name": "Corundum (Alumina)",
            "formula": "Al2O3",
            "crystal_system": "Hexagonal",
            "space_group": "R-3c (167)",
            "lattice_parameter_a": 4.759,
            "lattice_parameter_c": 12.991,
            "common_use": "High-temperature studies",
            "major_peaks_hkl": ["012", "104", "110", "113", "024", "116", "214"]
        },
        "CaF2": {
            "name": "Calcium Fluoride (Fluorite)",
            "formula": "CaF2",
            "crystal_system": "Cubic",
            "space_group": "Fm-3m (225)",
            "lattice_parameter_a": 5.463,
            "common_use": "Calibration standard",
            "major_peaks_hkl": ["111", "220", "311", "400", "331", "422", "511", "440"]
        }
    }

    return format_result({
        "tool": "list_common_calibrants",
        "count": len(calibrants),
        "calibrants": calibrants,
        "note": "Lattice parameters are at room temperature (298K)"
    })

# =============================================================================
# SERVER ENTRY POINT
# =============================================================================

if __name__ == "__main__":
    if not XRAYUTILITIES_AVAILABLE:
        print("⚠ xrayutilities not available — X-ray calculations limited", file=sys.stderr)
    if not SCIPY_AVAILABLE:
        print("⚠ scipy/fabio not available — image analysis limited", file=sys.stderr)
    mcp.run()
