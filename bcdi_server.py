#!/usr/bin/env python3
"""
APEXA BCDI MCP Server — cohere backend (APS 1-ID-E and 20-ID-E)

Bragg coherent diffraction imaging with cohere (cohere_core / cohere_ui /
cohere_beamlines, Argonne): pick a grain's reflections from an FF-HEDM result,
set up a cohere experiment (single or multi-peak), preprocess, phase on a GPU,
post-process, and summarize what the reconstruction left on disk.

ROUTE-TO-NATIVE
---------------
cohere needs Python 3.14 + cupy + mpi4py, so — like TomoPy (APEXA_TOMO_PYTHON) and
GSAS-II — it stays in its own env. ``APEXA_COHERE_PYTHON`` points at that env's
python; its ``bin/`` holds cohere's commands. ``_bcdi_runner.py`` runs there for the
environment probe and cohere's own config verifier. The FF target table, config
writing, lint and summary are numpy-only and run here (``apexa_bcdi.py``).

THE BUILD DECIDES THE TRAPS
---------------------------
The beamline envs are checkouts whose version string stays at 4.4.0 while the code
moves, so every known defect is feature-detected in the installed source
(``_bcdi_runner.py env``) and the lint only raises the traps this build has. Errors
block a run (escape: ``ignore_bcdi_traps=True``); warnings ride along in the result.

Runs execute on this host, or on ``host=`` over SSH (the cohere envs live on the
shared /home/beams, so copland and chutoro both work). Either way the experiment
directory must be visible from here too, because configs and results are read
locally — /gdata and /home are shared across the APS analysis hosts.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import apexa_bcdi as B
import apexa_data_guard as _data_guard

from mcp.server.mcpserver import MCPServer

logging.getLogger("mcp").setLevel(logging.WARNING)
logger = logging.getLogger("bcdi_server")
mcp = MCPServer("APEXA BCDI (cohere)")

_DEFAULT_PYTHONS = (
    "/home/beams/S20IDUSER/opt/miniconda3/envs/cohere_dev3/bin/python",
    str(Path.home() / "miniconda3" / "envs" / "cohere" / "bin" / "python"),
)
_RUNNER = str(Path(__file__).resolve().parent / "_bcdi_runner.py")
_ENV_CACHE: Dict[str, Dict[str, Any]] = {}


def _cohere_python() -> str:
    explicit = os.environ.get("APEXA_COHERE_PYTHON", "").strip()
    if explicit:
        return explicit
    return next((p for p in _DEFAULT_PYTHONS if Path(p).exists()), _DEFAULT_PYTHONS[0])


def _host() -> str:
    return os.environ.get("APEXA_COHERE_HOST", "").strip()


def fmt(d: Dict[str, Any]) -> str:
    return json.dumps(d, indent=2, default=str)


def _shell(cmd: List[str], *, host: str = "", timeout: int = 600,
           cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Run argv here, or on ``host`` through a login shell over SSH; ``env`` adds
    variables for this command only."""
    env = env or {}
    if host:
        from apexa_remote_exec import remote_run, ssh_hint
        prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
        r = remote_run(host, (prefix + " " if prefix else "") + " ".join(shlex.quote(c) for c in cmd),
                       remote_dir=cwd, timeout=timeout)
        out = {"rc": r.get("return_code"), "stdout": r.get("stdout", ""),
               "stderr": r.get("stderr", ""), "host": host}
        if r.get("ssh_failed"):
            out["error"] = ssh_hint(host)
        if r.get("timed_out"):
            out["error"] = f"timed out after {timeout}s on {host}"
        return out
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
                           env={**os.environ, **env} if env else None)
        return {"rc": p.returncode, "stdout": p.stdout, "stderr": p.stderr, "host": "local"}
    except FileNotFoundError as e:
        return {"rc": None, "stdout": "", "stderr": str(e), "error": str(e), "host": "local"}
    except subprocess.TimeoutExpired:
        return {"rc": None, "stdout": "", "stderr": "", "host": "local",
                "error": f"timed out after {timeout}s"}


def _json_tail(text: str) -> Optional[Dict[str, Any]]:
    for line in reversed((text or "").splitlines()):
        if line.strip().startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def _runner(args: List[str], *, host: str = "", timeout: int = 300) -> Dict[str, Any]:
    py = _cohere_python()
    if not host and not Path(py).exists():
        return {"status": "error",
                "error": f"cohere python not found at {py}. Set APEXA_COHERE_PYTHON to the "
                         "python of an env with cohere_core, cohere_ui and cohere_beamlines "
                         "(docs/INSTALL.md#optional-runtimes)."}
    if host:
        # The runner ships over stdin, so nothing has to be installed on the host.
        from apexa_remote_exec import remote_run
        code = Path(_RUNNER).read_text()
        cmd = (f"{shlex.quote(py)} - {' '.join(shlex.quote(a) for a in args)} <<'COHERE_RUNNER_EOF'\n"
               f"{code}\nCOHERE_RUNNER_EOF")
        r = remote_run(host, cmd, timeout=timeout)
        out, err = r.get("stdout", ""), r.get("stderr", "")
    else:
        r = _shell([py, _RUNNER, *args], timeout=timeout)
        out, err = r.get("stdout", ""), r.get("stderr", "")
    j = _json_tail(out)
    return j or {"status": "error", "error": "the cohere runner returned no JSON",
                 "stderr_tail": (err or "")[-1200:]}


def _env(host: str = "") -> Dict[str, Any]:
    key = host or "local"
    if key not in _ENV_CACHE:
        _ENV_CACHE[key] = _runner(["env"], host=host)
    return _ENV_CACHE[key]


def _defects(host: str = "") -> Dict[str, Any]:
    e = _env(host)
    return e.get("defects") or {} if e.get("status") == "success" else {}


def _cuda_env(defects: Dict[str, Any], notes: List[str]) -> Dict[str, str]:
    """CUDA_PATH for cohere's commands: APEXA_COHERE_CUDA_PATH if set, else a toolkit
    whose major version matches cupy's NVRTC when the default one does not."""
    explicit = os.environ.get("APEXA_COHERE_CUDA_PATH", "").strip()
    if explicit:
        return {"CUDA_PATH": explicit}
    ch = defects.get("cuda_headers") or {}
    if ch.get("mismatch") and ch.get("matching_cuda_path"):
        notes.append(f"CUDA_PATH={ch['matching_cuda_path']} for cohere: the default toolkit "
                     f"{ch.get('cuda_path')} is CUDA {ch.get('cuda_path_version')}, which cupy's "
                     f"NVRTC {ch.get('nvrtc')} cannot compile against"
                     + ("" if ch.get("matching_has_headers") else
                        "; that directory has no headers, so cupy uses the ones it bundles"))
        return {"CUDA_PATH": ch["matching_cuda_path"]}
    return {}


RUN_LOG = "apexa_bcdi_log.json"


def _log_event(exp: Path, event: Dict[str, Any]) -> None:
    """Append what APEXA did to the experiment's own log, so the report can print the
    recipe that actually ran: build, host, GPU, CUDA_PATH, commands and every value APEXA
    changed. Fail-open: a log that cannot be written never stops a run."""
    try:
        p = exp / RUN_LOG
        hist = json.loads(p.read_text()) if p.is_file() else []
        if not isinstance(hist, list):
            hist = []
        hist.append({"time": time.strftime("%Y-%m-%d %H:%M:%S"), **event})
        p.write_text(json.dumps(hist, indent=1, default=str))
    except Exception:  # noqa: BLE001
        pass


def _build_summary(host: str) -> Dict[str, Any]:
    e = _env(host)
    if e.get("status") != "success":
        return {"error": e.get("error")}
    return {"python": e.get("python"), "source": e.get("source"),
            "versions": {k: v for k, v in (e.get("versions") or {}).items()
                         if k.startswith(("cohere", "cupy", "numpy"))},
            "gpus": e.get("gpus")}


def _peaks_prepared(exp: Path) -> List[str]:
    return sorted(p.name for p in exp.glob("mp_*")
                  if (p / "geometry").is_file() and (p / "phasing_data").is_dir())


def _blocking(traps: List[Dict[str, str]]) -> List[Dict[str, str]]:
    return [t for t in traps if t["severity"] == "error"]


# ── tools ───────────────────────────────────────────────────────────────────

@mcp.tool()
async def check_bcdi_environment(host: str = "") -> str:
    """Check the BCDI (Bragg coherent diffraction imaging) environment: the cohere
    build APEXA will drive: versions, commands, beamline
    modules, GPUs with free memory, and which known cohere defects this build has
    (feature-detected in its source). Run this first on a new host.

    Args:
        host: run the probe on this host over SSH (default: APEXA_COHERE_HOST, else here).
    """
    host = host or _host()
    _ENV_CACHE.pop(host or "local", None)
    e = await asyncio.to_thread(_env, host)
    if e.get("status") == "success":
        d = e.get("defects", {})
        e["defect_notes"] = [n for n, on in (
            ("CPU path crashes (np.xlogy / cupy .get()): phase on a GPU",
             d.get("cpu_xlogy") or d.get("cpu_get")),
            ("adapt_threshold_init must be written as a float, or the weight gate is dead",
             d.get("threshold_int_cast")),
            (f"multi-peak geometry not computable for {d.get('mp_geometry_unsupported')}: "
             "supply per-peak geometry", d.get("mp_geometry_unsupported")),
            (f"in-file dark ignored for {d.get('dark_fallback_ignored')}: pass darkfield_filename",
             d.get("dark_fallback_ignored")),
            ("runs are not reproducible (wall-clock seeding)", not d.get("deterministic")),
            (f"default CUDA toolkit {(d.get('cuda_headers') or {}).get('cuda_path')} does not match "
             f"cupy's NVRTC {(d.get('cuda_headers') or {}).get('nvrtc')}: run_bcdi sets CUDA_PATH="
             f"{(d.get('cuda_headers') or {}).get('matching_cuda_path') or '(none found; set APEXA_COHERE_CUDA_PATH)'}",
             (d.get("cuda_headers") or {}).get("mismatch")),
        ) if on]
    return fmt(e)


@mcp.tool()
async def pick_bcdi_targets(layer_dir: str, grain_ids: List[int],
                               max_per_grain: int = 0, output_csv: str = "") -> str:
    """List the reflections of FF-HEDM grains as BCDI targets, each with its signed
    hkl, ω, η, 2θ and FF spot ID. Reads the layer's SpotMatrix.csv, Grains.csv,
    hkls.csv and paramstest.txt (observed spots only). Ranked per grain: spots no
    other grain claims first, then lower rings. Writes bcdi_targets.csv beside the
    layer unless output_csv is given. Does NOT compute BCDI detector positions.

    Args:
        layer_dir: an FF result layer folder (…/LayerNr_1) with SpotMatrix.csv.
        grain_ids: GrainID values from Grains.csv.
        max_per_grain: keep at most this many per grain (0 = all).
        output_csv: where to write the table (default: <layer_dir>/bcdi_targets.csv).
    """
    r = await asyncio.to_thread(B.bcdi_targets, layer_dir, grain_ids,
                                max_per_grain=int(max_per_grain))
    if r.get("status") == "success":
        dest = output_csv or str(Path(layer_dir) / "bcdi_targets.csv")
        msg = _data_guard.check_write_target(dest, what="write BCDI targets to")
        if msg:
            r["write_refused"] = msg
        else:
            r["targets_csv"] = B.write_targets_csv(r["targets"], dest)
        unsure = [t["name"] for t in r["targets"] if not t["hkl_confident"]]
        if unsure:
            r["note"] = f"{len(unsure)} spot(s) have an uncertain hkl (cos < 0.999): {unsure[:10]}"
    return fmt(r)


_REC_DEFAULT = {   # cohere's 1-ID example sequence; GA and more seeds are opt-in
    "reconstructions": 1, "processing": "auto", "device": [0],
    "algorithm_sequence": "3*(20*ER+180*HIO)+20*ER", "hio_beta": 0.9,
    "initial_support_area": [0.5, 0.5, 0.5], "shrink_wrap_trigger": [1, 1],
    "shrink_wrap_type": "GAUSS", "shrink_wrap_threshold": 0.1,
    "shrink_wrap_gauss_sigma": 1.0, "twin_trigger": [2], "progress_trigger": [0, 20],
}
_DISP_DEFAULT = {"unwrap": True, "complex_mode": "AmpPhase"}


@mcp.tool()
async def setup_bcdi_experiment(
        experiment_dir: str, beamline: str, scans: str, data_dir: str,
        detector: str = "", energy_kev: float = 0.0,
        instrument: Optional[Dict[str, Any]] = None, prep: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None, rec: Optional[Dict[str, Any]] = None,
        disp: Optional[Dict[str, Any]] = None, multipeak: Optional[Dict[str, Any]] = None,
        peaks_prepared: bool = False, overwrite: bool = False,
        ignore_bcdi_traps: bool = False, host: str = "",
        read_scan_metadata: bool = True, detector_offset_mm: Optional[List[float]] = None,
        peak_near_yx: Optional[List[int]] = None,
        detector_zero: Optional[Dict[str, Any]] = None,
        target_mm: Optional[List[float]] = None, remove_aliens: bool = False) -> str:
    """Set up a BCDI (Bragg coherent diffraction imaging) reconstruction: write a
    cohere experiment's conf/ files and check them before anything runs.

    Writes conf/config, config_instr, config_prep, config_data, config_rec,
    config_disp (and config_mp for multi-peak), runs cohere's own verifier, and
    lints against this cohere build's known defects. Error traps refuse.

    Args:
        experiment_dir: the cohere experiment folder (created; results land inside).
        beamline: cohere beamline module, e.g. "aps_20ide" or "aps_1ide".
        scans: scan number(s) as cohere expects, e.g. "356", "2075-2108", "389, 374".
        data_dir: folder holding the scan files (20-ID: *_<scan>.h5; 1-ID: spec + images).
        detector: cohere detector name ("Lambda", "ASI", "BSE"). Default: the scan file
            name token (20-ID: xxx_<scan>.lmd.h5 → Lambda). Never guessed.
        energy_kev: beam energy in keV. Default: HEM/Energy in the scan file.
        instrument: extra config_instr keys (DetX/DetY/DetZ, specfile, whitefield_filename,
            darkfield_filename, roi, diffractometer, ...).
        prep: config_prep keys (roi, roi_format, max_crop, remove_outliers, ...).
        data: config_data keys (intensity_threshold, ...; default intensity_threshold 1.0).
        rec: config_rec keys merged over a plain ER/HIO default.
        disp: config_disp keys (results_dir defaults to the experiment folder).
        multipeak: config_mp keys; presence switches the experiment to multi-peak.
        peaks_prepared: the mp_<scan>_<hkl>/ folders (geometry + phasing_data) are
            already in experiment_dir, so cohere's multi-peak preprocess is skipped.
        overwrite: replace existing conf/ files.
        ignore_bcdi_traps: write and allow running despite error traps.
        host: probe the cohere build on this host (default APEXA_COHERE_HOST, else here).
        read_scan_metadata: build config_instr/config_prep from the scan file (single
            peak, data_dir visible here): energy, detector, rotation motor start and step
            (samRy, scanmot_del), Det* motors if recorded, the nearest dark, and a roi
            around the peak. Values you pass always win; each derived one is reported
            with the file path it came from.
        detector_zero: the detector zero logged when the direct beam was put on the
            detector — {"tower_mm": [x, y], "pixel_yx": [row, col], "axes": {"row": "+y",
            "col": "+x"}, "pixel_mm": 0.055}: the tower reading, the file pixel the beam
            hit, which tower axis (and sign) moves the image along rows and columns, and
            the pitch (default cohere's for the detector). With it, setup (1) predicts
            where the target spot lands and phases the peak nearest that pixel — refusing
            when none is close or two are — and (2) writes DetX/DetY as the lab position
            of the roi centre: tower − zero − pixel offset × pitch. Preferred over
            detector_offset_mm. The capsule RUNBOOK holds measured records.
        target_mm: [x, y] lab position of the target spot at the detector plane (an FF
            spot's YLab, ZLab scaled to the detector distance). Default: the tower was
            set by the detector calculator, which aims the spot at the zero pixel.
        detector_offset_mm: [dx, dy] added to the tower position (DetX = D4_1/x + dx,
            DetY = D4_1/y + dy). Coarser than detector_zero: right only for the pixel the
            offset was logged for. The raw tower position is never used as DetX/DetY.
        remove_aliens: zero the aliens setup finds inside the roi (clusters with no
            centrosymmetric partner — another crystallite's reflection) with cohere's
            block_aliens. Default: report them as a warning and leave the data alone.
        peak_near_yx: (row, col) of the reflection to phase when the scan holds more than
            one peak, as estimate_bcdi_fringes reports peak_pixel_yx. Overrides the
            detector_zero prediction. Default: the predicted peak, else the brightest.
    """
    host = host or _host()
    exp = Path(experiment_dir).expanduser()
    msg = _data_guard.check_write_target(str(exp), what="create a BCDI experiment in")
    if msg:
        return fmt({"status": "error", "nothing_was_run": True, "error": msg})
    instrument = dict(instrument or {})
    prep = dict(prep or {})
    derived: Dict[str, Dict[str, Any]] = {}
    scan_traps: List[Dict[str, str]] = []
    scan_meta: Dict[str, Any] = {}
    if read_scan_metadata and not multipeak:
        if Path(data_dir).is_dir():
            try:
                scan_meta = await asyncio.to_thread(B.config_from_scan, beamline, data_dir,
                                                    scans, peak_near_yx, detector_zero, target_mm)
            except Exception as e:  # noqa: BLE001
                scan_meta = {"status": "error", "reason": f"{type(e).__name__}: {e}"}
        else:
            scan_meta = {"status": "not_read", "reason": f"{data_dir} is not visible on this host"}
    given = set(instrument) | ({"energy"} if energy_kev else set()) | ({"detector"} if detector else set())
    if scan_meta.get("status") in ("ambiguous_peak", "error") and "file" in scan_meta:
        return fmt({"status": "error", "nothing_was_run": True,
                    "error": f"{scan_meta['file']}: {scan_meta.get('reason')}. Look at the "
                             "candidates and pass peak_near_yx for the target reflection "
                             "(or fix detector_zero / target_mm).",
                    "prediction": scan_meta.get("prediction"),
                    "tower_mm": scan_meta.get("tower_mm")})
    if scan_meta.get("status") == "success":
        srcs = scan_meta.get("sources", {})
        for k, v in scan_meta.get("instrument", {}).items():
            if k not in given:
                instrument[k] = v
                derived[k] = {"value": v, "source": f"{scan_meta['file']}: {srcs.get(k, '')}"}
        tower = scan_meta.get("tower_mm") or {}
        if {"x", "y"} <= set(tower) and "DetX" in given and "DetY" in given and \
                abs(float(instrument["DetX"]) - tower["x"]) < 1e-2 and \
                abs(float(instrument["DetY"]) - tower["y"]) < 1e-2:
            scan_traps.append(B._trap(
                "error", "DetX",
                f"DetX/DetY ({instrument['DetX']}, {instrument['DetY']}) are the raw D4 tower "
                "motor positions from the scan file. cohere needs the detector position: "
                "tower + the offset logged when the beam was put on the detector centre "
                "(pass detector_offset_mm and drop DetX/DetY), or the FF-predicted spot "
                "position.", "Traps: 20-ID metadata"))
        if "roi" not in prep and scan_meta.get("prep"):
            prep.update(scan_meta["prep"])
            rd = scan_meta.get("roi_detail", {})
            derived["roi"] = {"value": prep["roi"], "source": srcs.get("roi", ""),
                              "peaks_yx": rd.get("peaks_yx")}
            al = (rd.get("aliens") or {}).get("aliens") or []
            if al and not (data or {}).get("alien_alg"):
                if remove_aliens:
                    data = {**(data or {}), "alien_alg": "block_aliens",
                            "aliens": B.cohere_alien_blocks(al)}
                    derived["aliens"] = {"value": data["aliens"], "found": al,
                                         "source": "find_aliens on the roi crop: clusters with no "
                                                   "centrosymmetric partner, zeroed by block_aliens "
                                                   "([col, row, frame] start/end in the crop)"}
                else:
                    scan_traps.append(B._trap(
                        "warning", "aliens",
                        f"{len(al)} alien(s) inside the roi — clusters with no centrosymmetric "
                        f"partner (frame/row/col boxes in the crop: {[a['box_zyx'] for a in al]}, "
                        f"sizes {[a['rel_size'] for a in al]} of the main peak). They phase as "
                        "detached objects. Pass remove_aliens=True to zero them (cohere "
                        "block_aliens).", "Traps: two peaks in one scan"))
            if rd.get("neighbours_inside_yx"):
                scan_traps.append(B._trap(
                    "warning", "roi",
                    f"another peak lies inside the roi (row, col, fraction of the target: "
                    f"{rd['neighbours_inside_yx']}) — too close to crop out at the minimum roi. "
                    "It phases as a second object; consider a smaller roi in `prep` or a "
                    "different scan of this reflection.", "Traps: two peaks in one scan"))
            if scan_meta.get("prediction"):
                derived["roi"]["prediction"] = scan_meta["prediction"]
            elif len(rd.get("peaks") or []) > 1 and peak_near_yx is None:
                scan_traps.append(B._trap(
                    "warning", "roi",
                    f"the scan holds {len(rd['peaks'])} peaks (row/col {rd.get('peaks_yx')}); "
                    f"the roi is around the brightest. If that is not the target grain's "
                    "reflection, pass detector_zero (setup then picks the predicted one) or "
                    "peak_near_yx.", "Traps: 20-ID metadata"))
        zero = scan_meta.get("detector_zero")
        roi = prep.get("roi")
        if not ({"DetX", "DetY"} & set(instrument)) and zero and {"x", "y"} <= set(tower) \
                and roi and len(roi) == 4 and prep.get("roi_format") == "center_point_dist":
            # cohere's roi indexes exchange/data.T: [col, row, dx, dy] in the file frame
            pos = B.lab_position(zero, tower, [roi[1], roi[0]])
            for ax, t in (("DetX", "x"), ("DetY", "y")):
                instrument[ax] = round(pos[t], 4)
                derived[ax] = {"value": instrument[ax],
                               "source": f"{srcs.get('tower_' + t)} {tower[t]:.4f} − zero "
                                         f"{zero['tower_mm'][0 if t == 'x' else 1]:g} − offset of "
                                         f"roi centre (row {roi[1]}, col {roi[0]}) from zero pixel "
                                         f"{zero['pixel_yx']} × {zero['pixel_mm']:g} mm (axes {zero['axes']})"}
        if not ({"DetX", "DetY"} & set(instrument)) and tower:
            if detector_offset_mm and len(detector_offset_mm) == 2 and {"x", "y"} <= set(tower):
                for ax, t, o in (("DetX", "x", detector_offset_mm[0]), ("DetY", "y", detector_offset_mm[1])):
                    instrument[ax] = round(tower[t] + float(o), 4)
                    derived[ax] = {"value": instrument[ax],
                                   "source": f"{srcs.get('tower_' + t)} {tower[t]:.4f} + logged "
                                             f"offset {float(o):g} mm"}
            else:
                scan_traps.append(B._trap(
                    "error", "DetX",
                    f"the scan file records the detector tower D4_1 at x={tower.get('x')}, "
                    f"y={tower.get('y')} mm but no DetX/DetY. The tower position is not the "
                    "detector position: pass detector_zero (the tower reading and pixel of the "
                    "direct beam, logged at the start of the beamtime), detector_offset_mm, "
                    "or DetX/DetY in `instrument`.", "Traps: 20-ID metadata"))
    if energy_kev:
        instrument["energy"] = float(energy_kev)
    if detector:
        instrument["detector"] = detector
    missing = [k for k in ("energy", "detector") if k not in instrument]
    if missing:
        return fmt({"status": "error", "nothing_was_run": True,
                    "error": f"{' and '.join(missing)} not given. Read them from the scan "
                             "metadata or ask the user; APEXA does not assume them."})
    instrument.setdefault("diffractometer", {"aps_20ide": "20ide", "aps_1ide": "1ide"}.get(beamline, ""))
    instrument["data_dir"] = data_dir
    if not instrument["diffractometer"]:
        instrument.pop("diffractometer")

    confs: Dict[str, Dict[str, Any]] = {
        "config": {"working_dir": str(exp.parent), "experiment_id": exp.name,
                   "scan": str(scans), "beamline": beamline},
        "config_instr": instrument,
        "config_prep": prep,
        "config_data": {"intensity_threshold": 1.0, **(data or {})},
        "config_rec": {**_REC_DEFAULT, **(rec or {})},
        "config_disp": {"results_dir": str(exp), **_DISP_DEFAULT, **(disp or {})},
    }
    notes: List[str] = []
    dev = confs["config_rec"].get("device")
    if isinstance(dev, int) and not isinstance(dev, bool):
        confs["config_rec"]["device"] = [dev]
        notes.append(f"config_rec device written as [{dev}]: cohere accepts a list of GPU "
                     "indices, \"all\", or a cluster dict, not a bare integer")
    if multipeak:
        mp = dict(multipeak)
        mp.setdefault("scan", str(scans))
        for k in ("adapt_threshold_init",):
            if isinstance(mp.get(k), int) and not isinstance(mp.get(k), bool):
                mp[k] = float(mp[k])
                notes.append(f"{k} written as {mp[k]} (an integer disables the weight gate "
                             "on builds that allocate the threshold array from it)")
        confs["config"]["multipeak"] = True
        confs["config_mp"] = mp
        confs["config_disp"].setdefault("compute_strain", True)
        confs["config_disp"].setdefault("Bragg_displacement", "Q")

    if peaks_prepared and multipeak and not _peaks_prepared(exp):
        return fmt({"status": "error", "nothing_was_run": True,
                    "error": f"peaks_prepared=True but no mp_*/geometry + phasing_data/ in {exp}"})

    defects = await asyncio.to_thread(_defects, host)
    if defects.get("converter_ver") is not None:
        confs["config"].setdefault("converter_ver", defects["converter_ver"])
    traps = scan_traps + B.lint_experiment(confs, defects, peak_geometry=bool(peaks_prepared))
    if derived:
        notes.append("from the scan file: " + "; ".join(
            f"{k} = {d['value']} ({d['source']})" for k, d in derived.items()))
    if scan_meta.get("status") == "success" and not scan_meta.get("cohere_reads_file"):
        notes.append("this file keeps its metadata under instrument/, where cohere's 20ide "
                     "reader does not look (it reads the file root and skips silently), so "
                     "the values above are written explicitly; without scanmot_del cohere's "
                     "geometry step raises KeyError")
    if _blocking(traps) and not ignore_bcdi_traps:
        return fmt({"status": "error", "nothing_was_run": True, "nothing_was_written": True,
                    "bcdi_traps": traps, "build_probe": "ok" if defects else "unavailable",
                    "derived_from_scan": derived,
                    "hint": "Fix the error traps, or pass ignore_bcdi_traps=True to proceed."})

    conf_dir = exp / "conf"
    existing = [n for n in confs if (conf_dir / n).exists()]
    if existing and not overwrite:
        return fmt({"status": "error", "nothing_was_written": True,
                    "error": f"conf/ already has {existing}; pass overwrite=True to replace."})
    dark = str(instrument.get("darkfield_filename", ""))
    tif_only = (defects.get("dark_tif_only") or {}).get(beamline, [])
    if dark.lower().endswith((".h5", ".hdf5", ".hdf")) and instrument.get("detector") in tif_only:
        out_tif = str(exp / "darkfield" / (Path(dark).name.split(".")[0] + ".tif"))
        prep_c = confs.get("config_prep", {})
        crop = ""
        if beamline in (defects.get("dark_not_roi_cropped") or []) and prep_c.get("roi") is not None:
            crop = json.dumps({"roi": prep_c["roi"], "roi_format": prep_c.get("roi_format"),
                               "data_dir": data_dir})
        cv = await asyncio.to_thread(_runner, ["dark_tif", dark, out_tif, beamline,
                                               str(instrument.get("detector")), crop], host=host)
        if cv.get("status") != "success":
            return fmt({"status": "error", "nothing_was_run": True,
                        "error": f"darkfield_filename {dark} is HDF5 and {beamline} "
                                 f"{instrument.get('detector')} reads only a TIFF; converting it "
                                 f"failed: {cv.get('error')}"})
        instrument["darkfield_filename"] = out_tif
        notes.append(f"darkfield_filename: {beamline} {instrument.get('detector')} reads only a "
                     f"TIFF, so the median of {cv.get('frames')} dark frames ({cv.get('dataset')}) "
                     f"in {dark} was written to {out_tif}"
                     + (f", cropped from {cv.get('full_shape')} to the roi {cv.get('shape')} "
                        "(this build crops frames to the roi before applying the dark, and "
                        "never crops the dark)" if cv.get("cropped_to_roi") else "")
                     + f"; {cv.get('masked_pixels')} pixels above zero are masked")
    conf_dir.mkdir(parents=True, exist_ok=True)
    for name, d in confs.items():
        (conf_dir / name).write_text(B.format_cohere_config(d))

    ver = await asyncio.to_thread(_runner, ["verify", str(exp)], host=host)
    _log_event(exp, {"event": "setup_bcdi_experiment", "host": host or "local",
                     "build": await asyncio.to_thread(_build_summary, host),
                     "request": {"beamline": beamline, "scans": scans, "data_dir": data_dir,
                                 "detector": detector, "energy_kev": energy_kev,
                                 "multipeak": bool(multipeak), "peaks_prepared": bool(peaks_prepared),
                                 "detector_offset_mm": detector_offset_mm, "peak_near_yx": peak_near_yx,
                                 "detector_zero": detector_zero, "target_mm": target_mm,
                                 "remove_aliens": remove_aliens},
                     "written": sorted(confs), "apexa_changes": notes,
                     "traps": [f"{t['severity']}: {t['key']}" for t in traps],
                     "cohere_verify": ver.get("status")})
    return fmt({"status": "success" if ver.get("status") == "success" else "warning",
                "experiment_dir": str(exp), "written": sorted(confs),
                "multipeak": bool(multipeak), "peaks_prepared": bool(peaks_prepared),
                "cohere_verify": ver.get("verified") or ver.get("error"),
                "bcdi_traps": traps, "notes": notes, "derived_from_scan": derived,
                "scan_metadata": {k: scan_meta.get(k) for k in ("status", "file", "reason")
                                  if scan_meta.get(k)},
                "next": "run_bcdi(experiment_dir=...)"})


_STEP_CMDS = {
    "preprocess": ["beamline_preprocess", "standard_preprocess"],
    "beamline_preprocess": ["beamline_preprocess"],
    "standard_preprocess": ["standard_preprocess"],
    "reconstruct": ["cohere_reconstruction"],
    "postprocess": ["beamline_postprocess"],
}


def _pick_gpu(host: str) -> Optional[int]:
    g = _env(host).get("gpus")
    if isinstance(g, list) and g:
        return max(g, key=lambda x: x.get("free_gb", 0)).get("index")
    return None


def _newer(paths, t0: float) -> List[str]:
    out = []
    for p in paths:
        try:
            if p.is_file() and p.stat().st_mtime >= t0 - 2:
                out.append(str(p))
        except OSError:
            pass
    return out


@mcp.tool()
async def run_bcdi(experiment_dir: str, steps: str = "preprocess,reconstruct,postprocess",
                   device: str = "auto", rec_id: str = "", timeout_s: int = 14400,
                   ignore_bcdi_traps: bool = False, host: str = "") -> str:
    """BCDI (Bragg coherent diffraction imaging) phase retrieval: run the cohere
    reconstruction on an experiment set up by setup_bcdi_experiment (or by hand).

    Steps, in order: preprocess (beamline_preprocess + standard_preprocess),
    reconstruct (cohere_reconstruction, GPU), postprocess (beamline_postprocess:
    VTK + strain). Re-lints first; error traps refuse. Status is honest: a step
    whose outputs are not newer than the run's start is reported as a warning.

    Args:
        experiment_dir: the cohere experiment folder (with conf/).
        steps: comma-separated subset of preprocess, reconstruct, postprocess; preprocess
            may be split into beamline_preprocess and standard_preprocess. A single-peak
            experiment with preprocessed_data/prep_data.tif and no raw data on this host
            runs standard_preprocess only.
        device: "auto" (the GPU with the most free memory), a GPU index, or "keep"
            (leave config_rec's device as written).
        rec_id: use conf/config_rec_<rec_id>; results go to results_phasing_<rec_id>.
        timeout_s: per-command timeout.
        ignore_bcdi_traps: run despite error traps.
        host: run on this host over SSH (default APEXA_COHERE_HOST, else here).
    """
    host = host or _host()
    exp = Path(experiment_dir).expanduser()
    if not (exp / "conf" / "config").is_file():
        return fmt({"status": "error", "nothing_was_run": True,
                    "error": f"{exp}/conf/config not found (it must be visible from this host)."})
    # a comma string or a list: models send either
    want = [s.strip() for s in (steps.split(",") if isinstance(steps, str) else steps or [])
            if str(s).strip()]
    bad = [s for s in want if s not in _STEP_CMDS]
    if bad:
        return fmt({"status": "error", "nothing_was_run": True, "error": f"unknown steps {bad}"})
    confs = B.read_experiment_configs(exp)
    prepared = _peaks_prepared(exp)
    multipeak = bool(confs.get("config", {}).get("multipeak"))
    notes: List[str] = []
    if multipeak and prepared and "preprocess" in want:
        want.remove("preprocess")
        notes.append(f"preprocess skipped: per-peak data already prepared ({len(prepared)} peaks) "
                     "and cohere's multi-peak preprocess would overwrite it")
    if (not multipeak and "preprocess" in want and not host
            and (exp / "preprocessed_data" / "prep_data.tif").is_file()):
        raw = str(confs.get("config_instr", {}).get("data_dir", "")).strip()
        if not raw or not Path(raw).expanduser().exists():
            want[want.index("preprocess")] = "standard_preprocess"
            notes.append("beamline_preprocess skipped: preprocessed_data/prep_data.tif exists and the "
                         f"raw data_dir ({raw or 'unset'}) is not on this host; ran standard_preprocess "
                         "on the prepared data")

    skipped: List[str] = []
    raw_dir = str(confs.get("config_instr", {}).get("data_dir", "")).strip()
    # multi-peak postprocess (cohere multipeak.process_dir) reads results_phasing only
    if ("postprocess" in want and not multipeak and not host and raw_dir
            and not Path(raw_dir).expanduser().exists()):
        want.remove("postprocess")
        skipped.append("postprocess")
        notes.append(f"postprocess skipped: the beamline postprocess reads the scan files in "
                     f"data_dir ({raw_dir}) for the geometry, and that folder is not on this host. "
                     "Point data_dir at the raw scans and run steps='postprocess'.")

    defects = await asyncio.to_thread(_defects, host)
    traps = B.lint_experiment(confs, defects, peak_geometry=bool(prepared))
    if _blocking(traps) and not ignore_bcdi_traps:
        return fmt({"status": "error", "nothing_was_run": True, "bcdi_traps": traps})

    rec_name = f"config_rec_{rec_id}" if rec_id else "config_rec"
    if "reconstruct" in want and device != "keep":
        idx = int(device) if device.isdigit() else await asyncio.to_thread(_pick_gpu, host)
        recp = exp / "conf" / rec_name
        if idx is not None and recp.is_file():
            rc = B.read_cohere_config(recp)
            if rc.get("device") != [idx]:
                rc["device"] = [idx]
                recp.write_text(B.format_cohere_config(rc))
                notes.append(f"{rec_name}: device set to [{idx}]")

    bindir = str(Path(_cohere_python()).parent)
    cuda_env = _cuda_env(defects, notes)
    t0 = time.time()
    log: List[Dict[str, Any]] = []
    for step in want:
        for script in _STEP_CMDS[step]:
            cmd = [f"{bindir}/{script}", str(exp)]
            if rec_id and script in ("cohere_reconstruction", "beamline_postprocess"):
                cmd += ["--rec_id", rec_id]
            tc = time.time()
            r = await asyncio.to_thread(_shell, cmd, host=host, timeout=int(timeout_s),
                                        env=cuda_env)
            entry = {"step": step, "command": " ".join(cmd), "rc": r.get("rc"),
                     "elapsed_s": round(time.time() - tc, 1),
                     "stdout_tail": (r.get("stdout") or "")[-1500:],
                     "stderr_tail": (r.get("stderr") or "")[-1500:]}
            log.append(entry)
            if r.get("error") or r.get("rc") != 0:
                _log_event(exp, {"event": "run_bcdi", "status": "error", "host": host or "local",
                                 "failed_step": step, "env": cuda_env, "apexa_changes": notes,
                                 "commands": [{k: e[k] for k in ("command", "rc", "elapsed_s")} for e in log],
                                 "stderr_tail": (r.get("stderr") or "")[-600:]})
                return fmt({"status": "error", "experiment_dir": str(exp), "failed_step": step,
                            "error": r.get("error") or f"{script} exited {r.get('rc')}",
                            "log": log, "bcdi_traps": traps, "notes": notes})

    res_name = f"results_phasing_{rec_id}" if rec_id else "results_phasing"
    prep_fresh = _newer(list(exp.glob("preprocessed_data/*")) + list(exp.glob("phasing_data/*"))
                        + list(exp.glob("mp_*/phasing_data/*")), t0)
    fresh = {
        "preprocess": prep_fresh,
        "beamline_preprocess": _newer(list(exp.glob("preprocessed_data/*")), t0),
        "standard_preprocess": _newer(list(exp.glob("phasing_data/*"))
                                      + list(exp.glob("mp_*/phasing_data/*")), t0),
        "reconstruct": _newer(list(exp.glob(f"{res_name}/*")) + list(exp.glob(f"*/{res_name}/*"))
                              + list(exp.glob(f"{res_name}/*/*")), t0),
        "postprocess": _newer(list(exp.rglob("*.vts")) + list(exp.rglob("*.vti")), t0),
    }
    stale = [s for s in want if not fresh[s]]
    out = {"status": "warning" if stale or skipped else "success", "experiment_dir": str(exp),
           "steps_run": want, "steps_skipped": skipped, "host": host or "local", "elapsed_s": round(time.time() - t0, 1),
           "fresh_outputs": {s: fresh[s][:12] for s in want}, "log": log,
           "bcdi_traps": traps, "notes": notes}
    if stale:
        out["run_note"] = (f"no output newer than the run start for {stale}: the commands exited 0 "
                           "but did not write. Read log stdout before trusting this run.")
    if "reconstruct" in want and not stale:
        out["summary"] = B.summarize_results(exp)
    _log_event(exp, {"event": "run_bcdi", "status": out["status"], "host": host or "local",
                     "build": await asyncio.to_thread(_build_summary, host),
                     "steps_run": want, "steps_skipped": skipped, "env": cuda_env,
                     "rec_config": rec_name, "apexa_changes": notes,
                     "commands": [{k: e[k] for k in ("command", "rc", "elapsed_s")} for e in log],
                     "elapsed_s": out["elapsed_s"]})
    return fmt(out)


@mcp.tool()
async def estimate_bcdi_fringes(scan_file: str, dark_files: Optional[List[str]] = None,
                                energy_kev: float = 0.0, detector_distance_m: float = 0.0,
                                detector_xyz_mm: Optional[List[float]] = None,
                                two_theta_deg: float = 0.0, pixel_um: float = 0.0,
                                band_px: int = 2, output_dir: str = "",
                                peak_near_yx: Optional[List[int]] = None,
                                min_sigma: float = 2.0) -> str:
    """Crystal size from the fringes of one BCDI rocking scan, before phasing.

    Use this — not an FFT in run_command — to answer "how big is the crystal" or
    "are the fringes oversampled". It masks hot pixels from the dark and from pixels
    bright through the whole scan (never from a frame's own brightness, which masks
    the peak), sums the frames inside the rocking-curve FWHM, takes band-summed
    profiles through the peak along detector x and y, and keeps only minima ≥ 2σ (min_sigma) of
    Poisson noise. Size D = λL/(period_px·pixel) per direction; rocking direction
    D = λ/(2·sinθ·Δω). Also reports pixels per fringe (phasing needs ≥ 2) and the
    largest phaseable size λL/(2p) — a detector limit, not a crystal size.

    Every geometry input comes from an argument or from the file, and the result
    says which. Missing ones are NOT assumed: periods are then given in pixels only.

    Args:
        scan_file: HDF5 rocking scan (frames at exchange/data; ω at exchange/theta).
        dark_files: dark scans to average. Default: the nearest-numbered dark files
            before and after this scan in the same folder, else the file's
            exchange/data_dark.
        energy_kev: beam energy. Default: HEM/Energy in the file.
        detector_distance_m: sample–detector distance L.
        detector_xyz_mm: cohere 20ide (DetX, DetY, DetZ) in mm, beam along +z; gives
            both L = |r| and 2θ. Default: DMS/Det* in the file when present.
        two_theta_deg: Bragg 2θ of this reflection (for the rocking-direction size).
        pixel_um: detector pixel size in µm (Lambda 750K: 55). Never assumed.
        band_px: half-width of the profile band (profile = sum over 2·band+1 lines).
        peak_near_yx: (row, col) of the reflection to analyse when the frames hold
            more than one peak; default the brightest. The result lists
            peak_candidates_yx so a second grain's peak is visible.
        min_sigma: depth a fringe minimum needs below both neighbouring maxima, in
            Poisson σ (default 2, the 20-ID BCDI practice).
        output_dir: write bcdi_fringes_<scan>.json here (then generate_run_report on
            the folder draws the plates). Empty = return only.
    """
    sf = Path(scan_file).expanduser()
    if not sf.is_file():
        return fmt({"status": "error", "nothing_was_run": True,
                    "error": f"{sf} not found on this host. Run APEXA where the data is."})
    darks = list(dark_files or []) or B.nearest_darks(sf)
    try:
        m = await asyncio.to_thread(B.read_scan, str(sf), darks)
    except Exception as e:
        return fmt({"status": "error", "nothing_was_run": True, "error": f"{type(e).__name__}: {e}"})
    src = dict(m["sources"])
    e_kev = float(energy_kev) or m.get("energy_kev", 0.0)
    src["energy"] = "energy_kev argument" if energy_kev else src.get("energy", "not found")
    xyz = detector_xyz_mm
    if xyz is None and len(m.get("detector_mm", {})) == 3:
        d = m["detector_mm"]
        xyz = [d["DetX"], d["DetY"], d["DetZ"]]
    g = B.geometry_from(detector_distance_m=detector_distance_m, two_theta_deg=two_theta_deg,
                        detector_xyz_mm=xyz)
    src["L"] = g.get("source", "not given")
    if xyz is not None and detector_xyz_mm is None:
        src["L"] = "DMS/DetX,DetY,DetZ in the scan file"
    lam = 12.398419843320026 / e_kev if e_kev else 0.0
    r = await asyncio.to_thread(
        B.fringe_size, m["frames"], dark=m["dark"], omega_deg=m.get("omega_deg"),
        wavelength_A=lam, L_m=g.get("L_m", 0.0), two_theta_deg=g.get("two_theta_deg", 0.0),
        pixel_um=float(pixel_um), band_px=int(band_px),
        peak_near_yx=peak_near_yx, min_sigma=float(min_sigma))
    if r.get("status") != "success":
        return fmt(r)
    r["scan_file"] = str(sf)
    r["sources"] = src
    r["energy_kev"] = e_kev or None
    missing = [k for k, v in (("energy", e_kev), ("detector distance", g.get("L_m")),
                              ("pixel size", pixel_um)) if not v]
    if missing:
        r["no_size_because"] = (f"{', '.join(missing)} not given and not in the file; "
                                "periods are in pixels. Supply them from config_instr, the "
                                "logbook or the user — never from an earlier answer.")
    if not g.get("two_theta_deg"):
        r["no_rocking_size_because"] = "2θ not given (two_theta_deg or detector_xyz_mm)"
    cp = m.get("cohere_20ide_paths_present") or {}
    if cp and not all(cp.values()):
        r["cohere_metadata_note"] = (
            "cohere's aps_20ide reader looks for "
            + ", ".join(k for k, v in cp.items() if not v)
            + " at the file root and will not find them in this file (it fails silently). "
              "Put energy and DetX/DetY/DetZ in config_instr for setup_bcdi_experiment.")
    r["findings"] = B.fringe_findings(r)
    if output_dir:
        dest = Path(output_dir).expanduser() / f"bcdi_fringes_{sf.name.split('.')[0]}.json"
        msg = _data_guard.check_write_target(str(dest), what="write fringe results to")
        if msg:
            r["write_refused"] = msg
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(r, indent=1))
            r["written"] = str(dest)
            r["next"] = f"generate_run_report(run_dir='{dest.parent}') for the plates"
    slim = dict(r)
    for key in ("along_x", "along_y"):
        if isinstance(slim.get(key), dict):
            slim[key] = {k: v for k, v in slim[key].items() if k != "profile"}
    if isinstance(slim.get("rocking"), dict):
        slim["rocking"] = {k: v for k, v in slim["rocking"].items() if k not in ("axis", "counts")}
    return fmt(slim)


@mcp.tool()
async def map_bcdi_reflections(scans: List[Any], grains_csv: str, grain_id: int,
                               detector_zero: Dict[str, Any], distance_mm: float,
                               output_dir: str, half_px: int = 24, frac: float = 0.02,
                               detector: str = "Lambda") -> str:
    """Map one grain's BCDI reflections into reciprocal space, in the crystal frame,
    and compare their peak shapes BEFORE phasing (the 20-ID "star" view).

    Each rocking scan is gridded onto Q voxel by voxel (|Q| = 1/d), rotated into the
    crystal frame with the grain's FF orientation, indexed (hkl = round(B⁻¹Q)) and drawn
    at its reciprocal-lattice vector. In one clean crystal every reflection's blob has
    the same shape and orientation; a doubled or differently shaped blob is a second
    domain, another crystallite or strain — do not phase it as the crystal alone. The
    centroid's offset from the ideal lattice vector checks the whole geometry.

    Args:
        scans: scan files (*.h5), or dicts {scan_file, peak_near_yx?, offset_mm?, label?}.
            offset_mm is the tower offset from the calculator position (default: read
            from a _D4X_<dx>_D4Y_<dy> tag in the path, else 0); the target peak is the
            one nearest the predicted pixel unless peak_near_yx (file row, col) is given.
        grains_csv: the FF Grains.csv holding the grain (orientation + refined lattice).
        grain_id: the grain.
        detector_zero: as for setup_bcdi_experiment (tower reading, direct-beam pixel, axes).
        distance_mm: sample-to-detector distance (DetZ).
        output_dir: where reflection_map.{json,html,vtp,png} are written. The .vtp opens in
            ParaView (points at the star positions; arrays intensity, reflection, true dq and q).
        half_px: crop half-width around each peak (pixels). frac: blob threshold (fraction
            of the smoothed amplitude maximum).
    """
    import apexa_bcdi_rsm as RSM
    out = Path(output_dir).expanduser()
    msg = _data_guard.check_write_target(str(out / "reflection_map.json"), what="write the reflection map to")
    if msg:
        return fmt({"status": "error", "nothing_was_run": True, "error": msg})
    try:
        m = await asyncio.to_thread(RSM.reflection_map, scans, grains_csv, int(grain_id), detector_zero,
                                    float(distance_mm), half_px=int(half_px), frac=float(frac),
                                    detector=detector)
    except Exception as e:  # noqa: BLE001
        return fmt({"status": "error", "error": f"{type(e).__name__}: {e}"})
    if m.get("status") != "success":
        return fmt(RSM.summary(m) if "reflections" in m else m)
    out.mkdir(parents=True, exist_ok=True)
    files = {}
    (out / "reflection_map.json").write_text(json.dumps(m, default=float))
    files["json"] = str(out / "reflection_map.json")
    for kind, fn in (("html", RSM.write_html), ("vtp", RSM.write_vtp), ("png", RSM.plate_png)):
        try:
            files[kind] = await asyncio.to_thread(fn, m, out / f"reflection_map.{kind}")
        except Exception as e:  # noqa: BLE001
            files[kind] = f"not written: {type(e).__name__}: {e}"
    s = RSM.summary(m)
    s["files"] = files
    s["read_me"] = ("shape_agreement compares each blob's covariance with the others in the crystal "
                    "frame (1 = identical). Phase together only reflections that agree and carry no "
                    "flags; offset_from_lattice is the geometry check (a few 1e-4 is FF-level).")
    _log_event(out, {"event": "map_bcdi_reflections", "grain_id": grain_id,
                     "n_scans": len(scans), "n_mapped": m.get("n_mapped")})
    return fmt(s)


@mcp.tool()
async def prepare_bcdi_multipeak(scans: List[Any], grains_csv: str, grain_id: int,
                                 detector_zero: Dict[str, Any], distance_mm: float,
                                 experiment_dir: str, crop_px: int = 80, final_size: int = 100,
                                 intensity_threshold: float = 1.0, detector: str = "Lambda",
                                 overwrite: bool = False) -> str:
    """Prepare a multi-peak BCDI experiment for one grain: per reflection, the
    mp_<scan>_<hkl>/geometry file and phasing_data/data.tif that cohere's coupled
    phasing reads. Run map_bcdi_reflections first and pass only reflections that agree.

    Each scan's target peak is found as in map_bcdi_reflections, indexed on the grain
    (refused if it is not on a lattice point or has an unpaired cluster beside it),
    centred on its 3-D maximum, cropped crop_px × crop_px over the frames symmetric
    about the rocking maximum, dark- and hot-pixel-corrected, thresholded and stored
    as amplitude. The geometry (rmatrix: the Q step of one voxel along each phasing axis,
    in cohere's crystal frame, 1/nm) is computed by APEXA from the detector zero, the
    tower, ω and the FF orientation, with the real detector distance — not by cohere's
    get_geometry, which this build cannot run for 20-ID multi-peak and which counts DetZ
    twice. rs/ds voxel sizes are shared by all peaks (ds = 2π/(rs·final_size)).

    Then: setup_bcdi_experiment(..., multipeak=<config_mp returned here, plus the
    recipe's weight/adapt keys>, peaks_prepared=True) and run_bcdi(steps="reconstruct,postprocess").

    Args:
        scans: scan files or {scan_file, peak_near_yx?, offset_mm?} as for map_bcdi_reflections.
        grains_csv, grain_id: the FF grain (orientation + refined lattice).
        detector_zero, distance_mm: as for map_bcdi_reflections.
        experiment_dir: the cohere experiment folder; mp_* folders are written here.
        crop_px: detector crop per peak (pixels). final_size: cohere's phasing cube.
        intensity_threshold: counts below this are set to zero.
        overwrite: replace existing mp_* folders (otherwise refuse).
    """
    import apexa_bcdi_rsm as RSM
    exp = Path(experiment_dir).expanduser()
    msg = _data_guard.check_write_target(str(exp / "mp_x" / "geometry"), what="write multi-peak inputs to")
    if msg:
        return fmt({"status": "error", "nothing_was_run": True, "error": msg})
    old = sorted(p.name for p in exp.glob("mp*")) if exp.is_dir() else []
    if old and not overwrite:
        return fmt({"status": "error", "nothing_was_run": True,
                    "error": f"{exp} already holds {old}; cohere phases every mp* folder it finds. "
                             "Use a new experiment_dir or overwrite=True."})
    if old:
        import shutil
        for name in old:
            shutil.rmtree(exp / name)
    exp.mkdir(parents=True, exist_ok=True)
    try:
        r = await asyncio.to_thread(RSM.prepare_peaks, scans, grains_csv, int(grain_id), detector_zero,
                                    float(distance_mm), exp, crop_px=int(crop_px),
                                    final_size=int(final_size),
                                    intensity_threshold=float(intensity_threshold), detector=detector)
    except Exception as e:  # noqa: BLE001
        return fmt({"status": "error", "error": f"{type(e).__name__}: {e}"})
    findings = []
    for p in r.get("peaks", []):
        if p.get("status") == "success" and abs(p["rocking_to_g_deg"] - 90) > 2:
            findings.append(f"{p['label']}: rocking direction {p['rocking_to_g_deg']:.1f}° from g "
                            "(90° expected) — geometry inconsistent, do not phase")
        for n in p.get("notes") or []:
            findings.append(f"{p.get('label')}: {n}")
    if r.get("status") == "success" and r.get("g_rank", 0) < 3:
        findings.append(f"the g-vectors span {r['g_rank']} dimension(s): the full displacement "
                        "needs 3 non-coplanar reflections")
    r["findings"] = findings
    if r.get("status") == "success":
        _log_event(exp, {"event": "prepare_bcdi_multipeak", "grain_id": grain_id,
                         "peaks": [p.get("peak_dir") for p in r["peaks"] if p.get("peak_dir")],
                         "rs_voxel_size": r["rs_voxel_size"], "ds_voxel_size_nm": r["ds_voxel_size_nm"],
                         "crop_px": crop_px, "final_size": final_size,
                         "geometry": "APEXA (detector zero + FF orientation), not cohere get_geometry"})
    for p in r.get("peaks", []):
        p.pop("rmatrix", None)
    return fmt(r)


@mcp.tool()
async def summarize_bcdi_run(experiment_dir: str) -> str:
    """Summarize a finished BCDI (Bragg coherent diffraction imaging) phase
    retrieval, a cohere reconstruction, from its files: final and minimum
    error, metrics (chi, sharpness, area), GA seeds, multi-peak weights, and
    findings (error rising at the end, a down-weighted peak, support touching the
    array edge). For a full report with figures use generate_run_report."""
    r = await asyncio.to_thread(B.summarize_results, experiment_dir)
    confs = B.read_experiment_configs(experiment_dir)
    if confs:
        r["config"] = {k: confs[k] for k in ("config", "config_instr") if k in confs}
    return fmt(r)


if __name__ == "__main__":
    mcp.run()
