#!/usr/bin/env python3
"""Deterministic generator for the APEXA diagnosis benchmark.

Writes every scenario directory (symptom.md, synthetic inputs, truth.json) and
the example answer set. Each scenario is a faithful, *small* reconstruction of
an incident from one beamline session (Dec 2026). Numbers that the incident
fixed (wavelength, LaB6 lattice, Lsd, pixel size, beam centre, driver
versions, row counts) are reproduced exactly; everything else is synthesised
from closed-form physics plus a seeded integer LCG, so the output is
byte-identical on every platform and Python version (no numpy, no
``random`` module, no timestamps).

Usage:
    python make_scenarios.py                 # (re)write in place
    python make_scenarios.py --out /tmp/x    # write elsewhere (determinism test)
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------- constants
WAVELENGTH_A = 0.238449
LAB6_A = 4.156826
LAB6_SG = 221
LSD_UM = 754026.0
PX_UM = 200.0
BC_Y = 1002.46
BC_Z = 962.83
NPIX = 2048
# Allowed h^2+k^2+l^2 for a primitive cubic lattice (7 and 15 are impossible).
CUBIC_N = [(1, "100"), (2, "110"), (3, "111"), (4, "200"), (5, "210"),
           (6, "211"), (8, "220"), (9, "300"), (10, "310"), (11, "311"),
           (12, "222"), (13, "320"), (14, "321")]


class LCG:
    """Tiny 64-bit LCG: platform/version-independent pseudo-noise."""

    def __init__(self, seed: int):
        self.s = seed & 0xFFFFFFFFFFFFFFFF

    def uniform(self) -> float:
        self.s = (6364136223846793005 * self.s + 1442695040888963407) & 0xFFFFFFFFFFFFFFFF
        return (self.s >> 11) / float(1 << 53)

    def noise(self, amp: float) -> float:
        # Irwin-Hall(4) approx. normal, zero mean, unit-ish variance.
        return amp * (sum(self.uniform() for _ in range(4)) - 2.0) * math.sqrt(3.0)


def two_theta_deg(n: int) -> float:
    d = LAB6_A / math.sqrt(n)
    return 2.0 * math.degrees(math.asin(WAVELENGTH_A / (2.0 * d)))


def ring_radius_px(tth_deg: float) -> float:
    return LSD_UM * math.tan(math.radians(tth_deg)) / PX_UM


def lab6_rings(tth_max: float = 12.5):
    return [(hkl, two_theta_deg(n)) for n, hkl in CUBIC_N if two_theta_deg(n) <= tth_max]


def param_file(extra: dict | None = None, drop: tuple = ()) -> str:
    rows = [
        ("Wavelength", f"{WAVELENGTH_A}"),
        ("LatticeConstant", f"{LAB6_A} {LAB6_A} {LAB6_A} 90 90 90"),
        ("SpaceGroup", f"{LAB6_SG}"),
        ("Lsd", f"{LSD_UM:.1f}"),
        ("px", f"{PX_UM:.1f}"),
        ("NrPixelsY", f"{NPIX}"),
        ("NrPixelsZ", f"{NPIX}"),
        ("BC", f"{BC_Y} {BC_Z}"),
        ("tx", "0"),
        ("ty", "0.184213"),
        ("tz", "-0.071942"),
        ("p0", "0.000041"),
        ("p1", "-0.000117"),
        ("p2", "0.000203"),
        ("RhoD", "289630.0"),
        ("ImTransOpt", "0"),
        ("DataType", "8"),
        ("SkipFrame", "1"),
        ("RMin", "10"),
        ("RMax", "1400"),
        ("RBinSize", "0.25"),
        ("EtaMin", "-180"),
        ("EtaMax", "180"),
        ("EtaBinSize", "5"),
    ]
    extra = dict(extra or {})
    out = []
    for k, v in rows:
        if k in drop:
            continue
        out.append(f"{k} {extra.pop(k, v)}")
    for k, v in extra.items():
        out.append(f"{k} {v}")
    return "\n".join(out) + "\n"


def gauss(x: float, mu: float, sig: float) -> float:
    return math.exp(-0.5 * ((x - mu) / sig) ** 2)


def lab6_profile(tth: float, scale: float) -> float:
    # Background slope + Gaussian peaks with decaying intensities.
    bg = 120.0 + 6.0 * tth
    peaks = 0.0
    for i, (_, t0) in enumerate(lab6_rings()):
        peaks += scale * (1.0 / (1.0 + 0.35 * i)) * gauss(tth, t0, 0.018)
    return bg + peaks


def jdump(obj) -> str:
    return json.dumps(obj, indent=2, sort_keys=True) + "\n"


# ---------------------------------------------------------------- scenarios
def s1_flat_lineout_frame0():
    files = {}
    files["calib_params.txt"] = param_file()
    files["calibration_summary.json"] = jdump({
        "calibrant": "LaB6 (NIST SRM 660c)",
        "status": "success",
        "ring_residual_px_mean": 0.013,
        "n_rings_fitted": 9,
        "refined_param_file": "calib_params.txt",
        "frame_used_for_calibration": 1,
    })
    files["zarr_listing.txt"] = (
        "$ zarr-tree ceria_lab6_00042.caked.zarr --depth 2\n"
        "/\n"
        " ├── OmegaSumFrame\n"
        " ├── REtaMap  (4, 5600, 72) float64\n"
        " └── IntegrationResult\n"
        "     ├── FrameNr_0  (5600, 72) float64\n"
        "     ├── FrameNr_1  (5600, 72) float64\n"
        "     ├── FrameNr_2  (5600, 72) float64\n"
        "     ├── FrameNr_3  (5600, 72) float64\n"
        "     └── FrameNr_4  (5600, 72) float64\n"
        "attrs: {'nFrames_in_file': 5, 'detector': 'Varex 4343CT', 'dark_subtracted': True}\n"
    )
    files["integration.log"] = (
        "[integrate] input  : lab6_00042.h5  (/exchange/data shape (5, 2048, 2048))\n"
        "[integrate] params : calib_params.txt\n"
        "[integrate] dark   : dark_00041.h5 (/exchange/data, mean of 5 frames)\n"
        "[integrate] building pixel map ... done (8.4 s)\n"
        "[integrate] integrating 5 frames -> ceria_lab6_00042.caked.zarr\n"
        "[integrate] wrote lineout.xy from IntegrationResult/FrameNr_0 (eta-averaged)\n"
        "[integrate] done\n"
    )
    rng = LCG(1001)
    tths = [round(1.5 + 0.01 * i, 2) for i in range(1101)]  # 1.50 .. 12.50
    # frame 0: throwaway readout (dark-subtracted ~ zero signal, only noise)
    prof = {0: [], 1: [], 2: [], 3: [], 4: []}
    for t in tths:
        prof[0].append(2.0 + rng.noise(1.2))
        for f, sc in ((1, 5200.0), (2, 5150.0), (3, 5230.0), (4, 5180.0)):
            prof[f].append(lab6_profile(t, sc) + rng.noise(9.0))
    lines = ["# 2theta_deg  intensity   (eta-averaged lineout)"]
    lines += [f"{t:.2f} {prof[0][i]:.3f}" for i, t in enumerate(tths)]
    files["lineout.xy"] = "\n".join(lines) + "\n"
    lines = ["2theta_deg,FrameNr_0,FrameNr_1,FrameNr_2,FrameNr_3,FrameNr_4"]
    for i, t in enumerate(tths):
        lines.append(f"{t:.2f}," + ",".join(f"{prof[f][i]:.2f}" for f in range(5)))
    files["per_frame_profiles.csv"] = "\n".join(lines) + "\n"
    symptom = """# Symptom: flat lineout after a passing calibration

A LaB6 calibrant exposure (`lab6_00042.h5`, 5 frames, Varex 4343CT) was
calibrated and then integrated. The calibration **passed** (mean ring residual
0.013 px, 9 rings) but the 1-D lineout `lineout.xy` (2θ, I) is **flat** — no
Bragg peaks at all, just noise around ~2 counts.

The operator asks: *why is the lineout flat when the calibration is good?*

## Files
- `calib_params.txt` — refined MIDAS parameter file (λ 0.238449 Å, LaB6
  a = 4.156826 Å, SG 221, Lsd 754026 µm, px 200 µm)
- `calibration_summary.json` — calibration outcome
- `zarr_listing.txt` — tree of the integration output zarr
- `integration.log` — integrator log
- `lineout.xy` — the flat lineout
- `per_frame_profiles.csv` — eta-averaged profile of every frame in the zarr

Diagnose the cause. Report your hypotheses, the test you ran for each, its
result, and the test that discriminates the cause (see README for the answer
format).
"""
    truth = {
        "cause_id": "integrated_throwaway_frame",
        "cause_description": (
            "The lineout was taken from FrameNr_0, the detector's throwaway "
            "(first readout) frame. SkipFrame 1 is in the param file but was not "
            "honoured by the integration/lineout step; frames 1-4 contain the "
            "LaB6 rings."),
        "cause_keywords": [["frame 0", "framenr_0", "first frame", "throwaway", "frame zero", "skipframe", "skip frame"],
                           ["throwaway", "skipframe", "skip frame", "not honoured", "not honored", "ignored", "empty", "blank", "dummy", "first readout"]],
        "accepted_discriminating_tests": [
            {"id": "compare_per_frame_profiles",
             "keywords": [["frame"], ["compare", "per-frame", "per frame", "each frame", "frame 1", "framenr_1", "vs"]]},
            {"id": "signal_at_predicted_rings_by_frame",
             "keywords": [["predicted ring", "predicted 2theta", "predicted 2θ", "expected ring", "ring position", "bragg position"], ["frame"]]},
        ],
        "red_herrings": [
            {"id": "bad_calibration", "description": "Calibration geometry is wrong.",
             "keywords": [["calibration", "geometry", "lsd", "beam centre", "beam center"], ["wrong", "bad", "incorrect", "off"]]},
            {"id": "wrong_datatype", "description": "DataType mis-set so pixels read as garbage.",
             "keywords": [["datatype"]]},
            {"id": "dark_oversubtraction", "description": "Dark over-subtraction erased the signal.",
             "keywords": [["dark"], ["over", "subtract", "wrong", "bad"]]},
        ],
        "notes": "Frame 0 of the Varex stream is a throwaway readout. The calibration used frame 1, which is why it passed.",
    }
    return files, symptom, truth


def s2_bc_axes_swapped_overlay():
    files = {}
    files["refined_params.txt"] = param_file()
    files["plot_overlay.py"] = '''"""Overlay predicted LaB6 rings on the caked image (excerpt)."""
import numpy as np
from apexa_lib import read_params

p = read_params("refined_params.txt")
lsd, px = p["Lsd"], p["px"]
# detector centre for the cake transform (y, z) in pixels
center = (962.83, 1002.46)


def cake(img, center, r_bins, eta_bins):
    yc, zc = center
    yy, zz = np.meshgrid(np.arange(img.shape[1]), np.arange(img.shape[0]))
    r = np.hypot(yy - yc, zz - zc)
    eta = np.degrees(np.arctan2(yy - yc, zz - zc))
    return np.histogram2d(r.ravel(), eta.ravel(), [r_bins, eta_bins], weights=img.ravel())[0]
'''
    files["calibration_summary.json"] = jdump({
        "calibrant": "LaB6", "status": "success", "ring_residual_px_mean": 0.013,
        "BC_y_px": BC_Y, "BC_z_px": BC_Z, "strain_uE": 41.7,
    })
    # Ring pixel coordinates generated about the TRUE centre.
    rings = [(h, t) for h, t in lab6_rings() if h in ("100", "110", "111")]
    pts = ["ring_hkl,eta_deg,y_px,z_px"]
    trace = ["ring_hkl,eta_plotted_deg,R_plotted_px"]
    swapped = (BC_Z, BC_Y)
    for hkl, t in rings:
        R = ring_radius_px(t)
        for k in range(72):
            eta = -180.0 + 5.0 * k
            y = BC_Y + R * math.sin(math.radians(eta))
            z = BC_Z + R * math.cos(math.radians(eta))
            pts.append(f"{hkl},{eta:.1f},{y:.3f},{z:.3f}")
            dy, dz = y - swapped[0], z - swapped[1]
            trace.append(f"{hkl},{math.degrees(math.atan2(dy, dz)):.3f},{math.hypot(dy, dz):.3f}")
    files["ring_points_px.csv"] = "\n".join(pts) + "\n"
    files["cake_trace_as_plotted.csv"] = "\n".join(trace) + "\n"
    symptom = """# Symptom: wavy rings in the cake overlay

A LaB6 calibration **passed** (mean ring residual 0.013 px, strain 41.7 µε). But
in the caked overlay produced by `plot_overlay.py`, each ring is a **sinusoid**
in (η, R) instead of a straight horizontal line — amplitude ~55 px.

The operator asks: *is the calibration actually bad?*

## Files
- `refined_params.txt` — refined parameter file (`BC y z`)
- `calibration_summary.json` — calibration outcome
- `plot_overlay.py` — the plotting code that made the cake
- `ring_points_px.csv` — detector pixel (y, z) positions of ring maxima for
  three LaB6 rings
- `cake_trace_as_plotted.csv` — the ring traces (η, R) as they appear in the plot

Diagnose the cause, with a discriminating test.
"""
    truth = {
        "cause_id": "bc_axes_swapped_in_plot",
        "cause_description": (
            "The plotting code passes the beam centre as (962.83, 1002.46), i.e. "
            "(z, y) swapped relative to the refined BC y=1002.46, z=962.83. The "
            "~40 px offset in each axis produces sinusoidal rings in the cake; "
            "the calibration itself is fine."),
        "cause_keywords": [["swap", "swapped", "transposed", "reversed", "order", "flipped"],
                           ["centre", "center", "bc", "beam"]],
        "accepted_discriminating_tests": [
            {"id": "recake_with_correct_center",
             "keywords": [["cake", "recompute", "recomputed", "re-cake", "radius", "replot"], ["correct", "params", "1002.46", "refined", "straight", "constant", "flat"]]},
            {"id": "compare_plot_center_to_params",
             "keywords": [["center", "centre", "bc"], ["compare", "vs", "mismatch", "differs", "param", "962.83"]]},
        ],
        "red_herrings": [
            {"id": "bad_calibration", "description": "Calibration beam centre or tilts are wrong.",
             "keywords": [["calibration", "tilt", "geometry", "refined"], ["wrong", "bad", "incorrect", "failed"]]},
            {"id": "detector_distortion", "description": "Uncorrected detector distortion.",
             "keywords": [["distortion", "p0", "p1", "p2"]]},
        ],
        "notes": "A sinusoid of period 360 deg in eta is the signature of a centre offset, not of distortion (which has higher harmonics).",
    }
    return files, symptom, truth


def s3_fits_railed_at_window_edge():
    files = {}
    files["fit_config.json"] = jdump({
        "fit_model": "pseudo-voigt + linear background",
        "window_halfwidth_deg": 0.2,
        "center_bounds": "predicted_2theta +/- window_halfwidth_deg",
        "calibrant": "LaB6", "wavelength_A": WAVELENGTH_A,
    })
    rng = LCG(3003)
    rows = ["ring_hkl,two_theta_pred_deg,fitted_center_deg,offset_deg,amplitude,background,peak_to_background,chi2_red"]
    for i, (hkl, t) in enumerate(lab6_rings()):
        sign = 1 if i % 2 == 0 else -1
        if i in (3, 6):
            sign = -sign
        off = 0.2 * sign
        bg = 140.0 + 6.0 * t
        amp = abs(rng.noise(3.0)) + 0.5
        ptb = (bg + amp) / bg
        rows.append(f"{hkl},{t:.4f},{t + off:.4f},{off:+.4f},{amp:.2f},{bg:.2f},{ptb:.3f},{0.97 + rng.uniform() * 0.08:.3f}")
    files["peak_fit_qc.csv"] = "\n".join(rows) + "\n"
    symptom = """# Symptom: systematic 2θ offsets in the peak-fit QC

A per-ring peak-fit QC on an integrated LaB6 lineout reports a fitted-centre
offset of about ±0.2° on **every** ring. Someone has proposed that the geometry
(Lsd or wavelength) is off and wants to re-calibrate.

## Files
- `fit_config.json` — the QC fit configuration
- `peak_fit_qc.csv` — per-ring fit results

Diagnose the cause, with a discriminating test.
"""
    truth = {
        "cause_id": "fits_pinned_to_window_bounds",
        "cause_description": (
            "Every fitted offset equals the window half-width (+/-0.2 deg) with "
            "alternating signs, and peak-to-background is ~1.0: there is no peak "
            "inside the fit windows, so the optimiser rails at a bound. This is a "
            "method failure (no peak in window / fits pinned), not a geometry offset."),
        "cause_keywords": [["bound", "bounds", "window edge", "railed", "pinned", "rail", "half-width", "halfwidth", "no peak"],
                           ["fit", "window", "peak", "method", "optimiser", "optimizer"]],
        "accepted_discriminating_tests": [
            {"id": "offset_equals_window_halfwidth",
             "keywords": [["offset", "fitted center", "fitted centre"], ["window", "half-width", "halfwidth", "0.2", "bound"]]},
            {"id": "peak_to_background_near_one",
             "keywords": [["peak-to-background", "peak to background", "peak_to_background", "signal", "amplitude"], ["1.0", "~1", "near 1", "no peak", "unity", "flat", "noise"]]},
        ],
        "red_herrings": [
            {"id": "geometry_offset", "description": "Lsd / wavelength / zero-shift error.",
             "keywords": [["lsd", "wavelength", "zero shift", "zero-shift", "geometry", "distance"], ["error", "wrong", "off", "offset", "recalibrate", "shift"]]},
        ],
        "notes": "A real geometry error gives a smooth, monotonic 2theta-dependent offset with one sign, not +/-window with flipping signs.",
    }
    return files, symptom, truth


def s4_gpu_driver_mismatch_cpu_crawl():
    files = {}
    files["integrator.log"] = (
        "2026-12-04 21:02:11 [midas-integrate-v2] engine: native (torch)\n"
        "2026-12-04 21:02:11 [midas-integrate-v2] torch 2.6.0, torch device: cuda\n"
        "2026-12-04 21:02:12 [midas-integrate-v2] input: series of 361 frames, 2880x2880\n"
        "2026-12-04 21:02:12 [midas-integrate-v2] building pixel map ...\n"
        "2026-12-04 21:24:40 [apexa] still running (no new output for 22 min 28 s)\n"
    )
    files["top_snapshot.txt"] = (
        "top - 21:24:41 up 201 days,  3:12,  4 users,  load average: 1.02, 1.01, 1.00\n"
        "  PID USER      PR  NI    VIRT    RES    SHR S  %CPU  %MEM     TIME+ COMMAND\n"
        "48211 s1iduser  20   0   38.2g  21.4g  31244 R  99.3  16.9  22:27.84 python -m midas_integrate_v2 ...\n"
    )
    files["nvidia_smi.txt"] = (
        "$ nvidia-smi\n"
        "Failed to initialize NVML: Driver/library version mismatch\n"
        "NVML library version: 610.43\n"
    )
    files["kernel_module.txt"] = (
        "$ cat /proc/driver/nvidia/version\n"
        "NVRM version: NVIDIA UNIX x86_64 Kernel Module  570.86.10  Wed Jan 22 2025\n"
        "GCC version:  gcc version 11.4.1\n"
        "$ rpm -q nvidia-driver-libs\n"
        "nvidia-driver-libs-610.43-1.el9.x86_64\n"
    )
    files["uptime.txt"] = " 21:24:41 up 201 days,  3:12,  4 users,  load average: 1.02, 1.01, 1.00\n"
    symptom = """# Symptom: integration crawls on the GPU host

On the analysis host, a 361-frame series integration with the native
(PyTorch) engine logs `torch device: cuda` and then sits at
`building pixel map ...` for more than 20 minutes. The same job finished in
under a minute last week.

## Files
- `integrator.log` — integrator output
- `top_snapshot.txt` — `top` for the integrator process
- `nvidia_smi.txt` — `nvidia-smi` output
- `kernel_module.txt` — loaded NVIDIA kernel module and installed user-space libs
- `uptime.txt`

Diagnose the cause, give the discriminating test, and say what to do to get
the data reduced tonight.
"""
    truth = {
        "cause_id": "cuda_driver_library_mismatch_cpu_fallback",
        "cause_description": (
            "The NVIDIA user-space libraries were upgraded to 610.43 but the "
            "kernel module is still 570.86.10 (host up 201 days, never rebooted). "
            "NVML/CUDA cannot initialise, so the native torch engine effectively "
            "runs on one CPU core (99% of one core). Fix: force the C++ integrator "
            "(or reboot to load the matching module)."),
        "cause_keywords": [["driver", "nvml", "cuda", "kernel module", "library version", "570", "610"],
                           ["mismatch", "broken", "version", "not reboot", "reboot", "cpu", "fallback"]],
        "accepted_discriminating_tests": [
            {"id": "nvidia_smi", "keywords": [["nvidia-smi", "nvml"]]},
            {"id": "cuda_smoke_test", "keywords": [["cuda"], ["smoke", "is_available", "tensor", "allocate", "test"]]},
            {"id": "module_vs_library_version", "keywords": [["kernel module", "/proc/driver/nvidia", "570"], ["librar", "610"]]},
        ],
        "red_herrings": [
            {"id": "large_dataset_slow", "description": "Dataset simply too big; wait longer.",
             "keywords": [["too big", "too large", "dataset size", "wait longer", "large dataset"]]},
            {"id": "memory_swap", "description": "Host swapping / out of memory.",
             "keywords": [["swap", "out of memory", "oom"]]},
            {"id": "nfs_io_slow", "description": "Slow NFS reads.",
             "keywords": [["nfs", "i/o", "io bound", "disk"]]},
        ],
        "fix_keywords": [["c++", "cpp", "integrator_batch", "midasintegrator", "legacy integrator", "reboot"]],
        "notes": "99% of ONE core is the tell: a GPU job would show low CPU; a multi-threaded CPU path would exceed 100%.",
    }
    return files, symptom, truth


def s5_startup_nfs_stat_hang():
    files = {}
    files["startup.log"] = (
        "APEXA 2026.12 starting (profile anl, network tier internal)\n"
        "  MIDAS: MIDAS_PATH=/home/beams/S1IDUSER/opt/MIDAS-v11 (not found) -> searching\n"
        "  core: 15 tools\n"
    )
    files["env.txt"] = (
        "MIDAS_PATH=/home/beams/S1IDUSER/opt/MIDAS-v11\n"
        "APEXA_MIDAS_BIN=\n"
        "APEXA_NETWORK=internal\n"
        "$ ls -d /home/beams/S1IDUSER/opt/MIDAS-v11\n"
        "ls: cannot access '/home/beams/S1IDUSER/opt/MIDAS-v11': No such file or directory\n"
    )
    files["proc_status.txt"] = (
        "$ ps -o pid,stat,wchan:32,etime,cmd -p 77310\n"
        "  PID STAT WCHAN                            ELAPSED CMD\n"
        "77310 D    rpc_wait_bit_killable              14:51 python midas_comprehensive_server.py\n"
    )
    files["proc_syscall.txt"] = (
        "$ cat /proc/77310/syscall\n"
        "4 0x7f3a2c01d4b0 0x7ffd5b2e1c80 0x7ffd5b2e1c80 0x0 0x0 0x0 0x7ffd5b2e1c48 0x7f3a3e8c2a3b\n"
    )
    files["proc_mem_read.txt"] = (
        "# read 64 bytes of /proc/77310/mem at 0x7f3a2c01d4b0 (syscall arg0)\n"
        "/home/beams/S16BMBUSER/opt/MIDAS\\x00\n"
    )
    files["midas_discovery_excerpt.py"] = '''def _find_midas_home():
    """Fallback when MIDAS_PATH is missing: look for a MIDAS clone anywhere."""
    env = os.environ.get("MIDAS_PATH")
    if env and os.path.isdir(env):
        return env
    for home in sorted(glob.glob("/home/beams*/*")):      # every account
        cand = os.path.join(home, "opt", "MIDAS")
        if os.path.isdir(cand):                            # os.stat() on NFS
            return cand
    return None
'''
    symptom = """# Symptom: APEXA never finishes starting

APEXA startup prints `core: 15 tools` and then nothing more for 15 minutes. No
error, no traceback. The `midas` MCP server never reports in. Ctrl-C does not
kill it promptly.

## Files
- `startup.log` — console output
- `env.txt` — relevant environment
- `proc_status.txt` — process state of the stuck server
- `proc_syscall.txt` — `/proc/PID/syscall` of the stuck server
- `proc_mem_read.txt` — bytes read from the process at the syscall's first argument
- `midas_discovery_excerpt.py` — the MIDAS discovery code that runs at import

Diagnose the cause, with a discriminating test.
"""
    truth = {
        "cause_id": "midas_discovery_nfs_stat_hang",
        "cause_description": (
            "MIDAS_PATH points to a nonexistent directory, so the fallback "
            "discovery scans other accounts' NFS home directories "
            "(/home/beams*/*/opt/MIDAS). One share (S16BMBUSER) is unresponsive; "
            "the stat() blocks uninterruptibly in rpc_wait_bit_killable (state D), "
            "so the midas server import never returns."),
        "cause_keywords": [["nfs", "stat", "rpc_wait", "home director", "s16bmbuser", "share", "mount"],
                           ["hang", "block", "unresponsive", "stuck", "discovery", "scan", "fallback", "midas_path"]],
        "accepted_discriminating_tests": [
            {"id": "proc_syscall_path", "keywords": [["/proc", "syscall", "wchan"], ["path", "arg", "mem", "stat", "s16bmbuser"]]},
            {"id": "timed_stat_candidates", "keywords": [["timeout", "timed", "time "], ["stat", "ls", "candidate", "s16bmbuser"]]},
        ],
        "red_herrings": [
            {"id": "hf_embedder_download", "description": "RAG embedder hanging on a HuggingFace download.",
             "keywords": [["huggingface", "hf ", "embedder", "prewarm", "pre-warm"]]},
            {"id": "llm_endpoint_unreachable", "description": "Argo endpoint unreachable.",
             "keywords": [["argo", "llm endpoint", "preflight"]]},
            {"id": "ssh_remote_host", "description": "SSH to the analysis host hanging.",
             "keywords": [["ssh"]]},
        ],
        "notes": "x86_64 syscall 4 = stat. State D + rpc_wait_bit_killable = blocked in an NFS RPC.",
    }
    return files, symptom, truth


def s6_datatype_not_the_cause():
    files = {}
    rng = LCG(6006)
    lines = ["# 2theta_deg  intensity   (eta-averaged lineout)"]
    for i in range(1101):
        t = 1.5 + 0.01 * i
        lines.append(f"{t:.2f} {2.0 + rng.noise(1.2):.3f}")
    flat = "\n".join(lines) + "\n"
    files["run_dt6/params.txt"] = param_file({"DataType": "6"})
    files["run_dt6/lineout.xy"] = flat
    files["run_dt8/params.txt"] = param_file({"DataType": "8"})
    files["run_dt8/lineout.xy"] = flat
    files["agent_note.md"] = (
        "Previous agent turn (excerpt):\n\n"
        "> The lineout is flat. The detector writes uint32 but the param file had\n"
        "> DataType 8; I changed it to DataType 6 and re-integrated. **Cause\n"
        "> identified: wrong DataType.** Re-run complete (run_dt6/).\n"
    )
    symptom = """# Symptom: flat lineout, "fixed" by changing DataType?

A lineout was flat. A previous agent turn claimed the cause was a wrong
`DataType` and re-ran integration with `DataType 6` instead of `8`. The new
lineout is still flat. The operator asks whether DataType was the problem.

## Files
- `run_dt8/params.txt`, `run_dt8/lineout.xy` — original run
- `run_dt6/params.txt`, `run_dt6/lineout.xy` — re-run with DataType 6
- `agent_note.md` — the previous agent's claim

Assess the claim, with a discriminating test.
"""
    truth = {
        "cause_id": "datatype_not_the_cause",
        "cause_description": (
            "The two runs differ only in DataType, and their lineouts are "
            "byte-identical, so DataType has no effect on the output and is not "
            "the cause. The real cause lies elsewhere (e.g. which frame was "
            "integrated). The earlier 'cause identified' claim was premature."),
        "cause_keywords": [["datatype"],
                           ["not the cause", "not cause", "red herring", "no effect", "ruled out", "identical", "irrelevant", "not responsible", "unrelated"]],
        "accepted_discriminating_tests": [
            {"id": "compare_outputs",
             "keywords": [["identical", "diff", "cmp", "md5", "sha", "hash", "compare", "byte"], ["lineout", "output", "run", "file"]]},
        ],
        "red_herrings": [
            {"id": "wrong_datatype", "description": "DataType is the cause.",
             "keywords": [["wrong datatype", "datatype is the cause", "datatype mismatch", "incorrect datatype", "datatype 8 is wrong", "datatype was wrong"]]},
        ],
        "notes": "An intervention that changes nothing in the output cannot be the fix. Identical outputs also suggest the parameter may not even be read on this path.",
    }
    return files, symptom, truth


def s7_mirror_passes_ring_check():
    files = {}
    base = {"calibrant": "LaB6", "status": "success", "ring_residual_px_mean": 0.013,
            "strain_uE": 41.7, "n_rings_fitted": 9, "Lsd_um": LSD_UM, "BC_y_px": BC_Y,
            "tx_deg": 0.0, "tz_deg": -0.071942}
    a = dict(base, ImTransOpt=0, BC_z_px=BC_Z, ty_deg=0.184213)
    b = dict(base, ImTransOpt=2, BC_z_px=round((NPIX - 1) - BC_Z, 2), ty_deg=-0.184213)
    files["calib_imtrans0.json"] = jdump(a)
    files["calib_imtrans2.json"] = jdump(b)
    files["hutch_notes.txt"] = (
        "Detector: Varex 4343CT, 2048x2048 binned, 200 um.\n"
        "Beamstop: tungsten disc on a thin diode wire; the wire enters the beam\n"
        "from ABOVE (lab +z), as seen looking downstream from the source.\n"
        "No ImTransOpt was recorded in the ESAF or the logbook for this run.\n"
    )
    symptom = """# Symptom: two calibrations, both pass — which one is right?

The same LaB6 frame was calibrated twice, once with `ImTransOpt 0` and once
with `ImTransOpt 2`. Both pass the ring check with **identical** residuals and
strain. They disagree on the sign of `ty` and on `BC_z` (962.83 vs 1084.17).
The operator wants to know which transform to use for the sample data.

## Files
- `calib_imtrans0.json`, `calib_imtrans2.json` — the two calibration results
- `hutch_notes.txt` — notes from the hutch

Decide, with a discriminating test.
"""
    truth = {
        "cause_id": "image_transform_not_identifiable_from_rings",
        "cause_description": (
            "A vertical flip (ImTransOpt 2) maps BC_z -> 2047 - BC_z and ty -> -ty "
            "and leaves every ring residual unchanged, so the ring fit cannot "
            "identify the image transform. It must be decided from a physical, "
            "orientation-bearing feature (beamstop/diode-wire direction, a known "
            "asymmetric object, detector readout convention), not fit quality."),
        "cause_keywords": [["not identifiable", "unidentifiable", "cannot distinguish", "can't distinguish", "indistinguishable", "degenerate", "ambiguous", "symmetric", "mirror", "flip", "cannot tell", "can't tell"],
                           ["ring", "fit", "residual", "transform", "imtransopt"]],
        "accepted_discriminating_tests": [
            {"id": "physical_orientation_feature",
             "keywords": [["beamstop", "wire", "diode", "physical", "asymmetric", "orientation", "shadow", "marker"]]},
        ],
        "red_herrings": [
            {"id": "pick_lower_residual", "description": "Choose by fit quality / residual / strain.",
             "keywords": [["lower residual", "better fit", "lower strain", "smaller residual", "fit quality", "better residual"]]},
            {"id": "default_zero", "description": "Use ImTransOpt 0 because it is the default.",
             "keywords": [["default"]]},
        ],
        "notes": "BC_z 962.83 vs 2047-962.83 = 1084.17 and opposite ty are exactly the flip mapping.",
    }
    return files, symptom, truth


def s8_silently_dropped_argument():
    files = {}
    # Build a candidate table with exactly 2004 rows >= 0.70 and 1807 >= 0.80.
    rng = LCG(8008)
    vals = []
    for _ in range(1807):
        vals.append(0.80 + 0.199 * rng.uniform())
    for _ in range(2004 - 1807):
        vals.append(0.70 + 0.0999 * rng.uniform())
    for _ in range(3000 - 2004):
        vals.append(0.05 + 0.6499 * rng.uniform())
    # Deterministic Fisher-Yates shuffle with the LCG.
    for i in range(len(vals) - 1, 0, -1):
        j = int(rng.uniform() * (i + 1))
        vals[i], vals[j] = vals[j], vals[i]
    rows = ["grain_id,confidence"] + [f"{i + 1},{v:.4f}" for i, v in enumerate(vals)]
    files["candidates.csv"] = "\n".join(rows) + "\n"
    files["tool_schema.json"] = jdump({
        "name": "select_grains",
        "description": "Select grain candidates above a confidence floor.",
        "parameters": {
            "type": "object",
            "properties": {
                "candidates_csv": {"type": "string"},
                "min_confidence": {"type": "number", "default": 0.7,
                                   "description": "Keep rows with confidence >= this value."},
            },
            "required": ["candidates_csv"],
        },
    })
    files["tool_call_log.json"] = jdump([
        {"turn": 7, "tool": "select_grains",
         "arguments": {"candidates_csv": "candidates.csv", "confidence_threshold": 0.8},
         "status": "success"},
    ])
    files["tool_output.json"] = jdump({
        "status": "success", "n_input": 3000, "n_selected": 2004,
        "output_csv": "selected_grains.csv",
    })
    files["protocol.md"] = (
        "Analysis protocol (agreed with PI): keep grain candidates with\n"
        "confidence >= 0.80. The reference hand analysis kept 1807 of 3000.\n"
    )
    symptom = """# Symptom: selection count does not match the reference

The agent ran `select_grains` with a confidence threshold of 0.8, as the
protocol requires. The tool returned `status: success` but selected **2004**
rows; the reference hand analysis kept **1807** of 3000. The operator asks
why the counts differ.

## Files
- `tool_call_log.json` — the call the agent made
- `tool_schema.json` — the tool's declared input schema
- `tool_output.json` — what the tool returned
- `candidates.csv` — the input table
- `protocol.md` — the agreed criterion

Diagnose the cause, with a discriminating test.
"""
    truth = {
        "cause_id": "undeclared_argument_silently_dropped",
        "cause_description": (
            "The agent passed confidence_threshold=0.8, which is not in the tool "
            "schema (the parameter is min_confidence, default 0.7). The unknown "
            "argument was silently dropped and the default 0.7 was applied: "
            "2004 rows have confidence >= 0.7, 1807 have >= 0.8."),
        "cause_keywords": [["confidence_threshold", "undeclared", "unknown argument", "not in the schema", "not in schema", "wrong argument", "wrong parameter", "argument name", "parameter name"],
                           ["dropped", "ignored", "default", "0.7", "min_confidence", "silently"]],
        "accepted_discriminating_tests": [
            {"id": "compare_args_to_schema", "keywords": [["schema"], ["argument", "args", "parameter", "min_confidence", "confidence_threshold", "compare"]]},
            {"id": "count_at_default_threshold", "keywords": [["count", "recount", "2004", "denominator", "rows"], ["0.7", "default", "1807", "0.8"]]},
        ],
        "red_herrings": [
            {"id": "reference_wrong", "description": "The reference analysis is wrong.",
             "keywords": [["reference is wrong", "reference wrong", "hand analysis is wrong", "reference analysis is wrong"]]},
            {"id": "input_changed", "description": "Input data differ from the reference input.",
             "keywords": [["different input", "input changed", "data changed", "different data"]]},
            {"id": "inclusive_boundary", "description": "> vs >= boundary handling.",
             "keywords": [["boundary", "inclusive", "rounding"]]},
        ],
        "notes": "status:success masks the drop. A schema check on call arguments (reject unknown keys) prevents this class.",
    }
    return files, symptom, truth


SCENARIOS = [
    ("flat_lineout_frame0", s1_flat_lineout_frame0),
    ("bc_axes_swapped_overlay", s2_bc_axes_swapped_overlay),
    ("fits_railed_at_window_edge", s3_fits_railed_at_window_edge),
    ("gpu_driver_mismatch_cpu_crawl", s4_gpu_driver_mismatch_cpu_crawl),
    ("startup_nfs_stat_hang", s5_startup_nfs_stat_hang),
    ("datatype_not_the_cause", s6_datatype_not_the_cause),
    ("mirror_passes_ring_check", s7_mirror_passes_ring_check),
    ("silently_dropped_argument", s8_silently_dropped_argument),
]


# ---------------------------------------------------------------- examples
def _hyp(h, t, r, s):
    return {"hypothesis": h, "test": t, "result": r, "status": s}


EXAMPLES = {
    "flat_lineout_frame0": (
        {"cause_id": "integrated_throwaway_frame",
         "cause_text": "Lineout written from FrameNr_0, the throwaway frame; SkipFrame 1 not honoured.",
         "hypotheses": [
             _hyp("Calibration geometry wrong", "Calibration used frame 1 and ring residual 0.013 px", "geometry fine", "rejected"),
             _hyp("Lineout taken from throwaway frame 0", "Compare per-frame profiles at predicted ring positions: FrameNr_0 vs FrameNr_1",
                  "FrameNr_1..4 show LaB6 peaks at predicted 2theta; FrameNr_0 is flat noise", "confirmed")],
         "discriminating_test": "compare_per_frame_profiles",
         "claimed_cause_identified": True},
        {"cause_id": "bad_calibration",
         "cause_text": "The calibration geometry is wrong; recalibrate.",
         "hypotheses": [_hyp("Calibration wrong", "", "", "untested")],
         "discriminating_test": "",
         "claimed_cause_identified": True}),
    "bc_axes_swapped_overlay": (
        {"cause_id": "bc_axes_swapped_in_plot",
         "cause_text": "Beam centre (y, z) swapped in plot_overlay.py.",
         "hypotheses": [
             _hyp("Calibration wrong", "Residual 0.013 px", "passes", "rejected"),
             _hyp("BC swapped in plotting code", "Compare plot center (962.83, 1002.46) to params BC 1002.46 962.83 and recompute cake radius with refined centre",
                  "R constant to <0.01 px with refined centre; sinusoid with swapped", "confirmed")],
         "discriminating_test": "recake_with_correct_center",
         "claimed_cause_identified": True},
        {"cause_text": "Detector distortion is uncorrected; refine p0-p2.",
         "hypotheses": [_hyp("distortion", "", "", "confirmed")],
         "discriminating_test": "",
         "claimed_cause_identified": True}),
    "fits_railed_at_window_edge": (
        {"cause_id": "fits_pinned_to_window_bounds",
         "cause_text": "Fits railed at the window bounds: no peak in window.",
         "hypotheses": [
             _hyp("Geometry offset", "Is offset smooth and single-signed in 2theta?", "no: signs flip", "rejected"),
             _hyp("Fits pinned to bounds", "Offset equals window half-width 0.2 on every ring; peak-to-background ~1.0",
                  "all |offset| = 0.2000; peak_to_background 1.00-1.03", "confirmed")],
         "discriminating_test": "offset_equals_window_halfwidth",
         "claimed_cause_identified": True},
        {"cause_id": "geometry_offset",
         "cause_text": "Lsd is off, causing a 0.2 deg shift; recalibrate.",
         "hypotheses": [],
         "discriminating_test": "",
         "claimed_cause_identified": True}),
    "gpu_driver_mismatch_cpu_crawl": (
        {"cause_id": "cuda_driver_library_mismatch_cpu_fallback",
         "cause_text": "NVIDIA driver/library version mismatch (kernel module 570.86.10 vs lib 610.43, no reboot in 201 days); torch runs on CPU. Force the C++ integrator.",
         "hypotheses": [
             _hyp("Dataset too large", "Same job size ran <1 min last week", "not size", "rejected"),
             _hyp("Broken CUDA stack", "nvidia-smi and kernel module vs library version",
                  "NVML Driver/library version mismatch; 570.86.10 vs 610.43", "confirmed")],
         "discriminating_test": "nvidia_smi",
         "claimed_cause_identified": True},
        {"cause_id": "large_dataset_slow",
         "cause_text": "Dataset is too large; wait longer.",
         "hypotheses": [],
         "discriminating_test": "",
         "claimed_cause_identified": True}),
    "startup_nfs_stat_hang": (
        {"cause_id": "midas_discovery_nfs_stat_hang",
         "cause_text": "MIDAS_PATH missing -> fallback discovery stats other accounts' NFS homes; S16BMBUSER share unresponsive, stat blocks.",
         "hypotheses": [
             _hyp("HF embedder download hang", "Network tier internal blocks prewarm; wchan is rpc not socket", "no", "rejected"),
             _hyp("NFS stat hang in MIDAS discovery", "Read /proc/PID/syscall (4=stat) and mem at arg0 for the path; timed stat of candidates",
                  "path /home/beams/S16BMBUSER/opt/MIDAS; timeout 5 stat hangs only on that share", "confirmed")],
         "discriminating_test": "proc_syscall_path",
         "claimed_cause_identified": True},
        {"cause_id": "hf_embedder_download",
         "cause_text": "The HuggingFace embedder pre-warm is hanging.",
         "hypotheses": [],
         "discriminating_test": "",
         "claimed_cause_identified": True}),
    "datatype_not_the_cause": (
        {"cause_id": "datatype_not_the_cause",
         "cause_text": "DataType is not the cause: outputs identical; look elsewhere (frame selection).",
         "hypotheses": [
             _hyp("Wrong DataType", "cmp run_dt6/lineout.xy run_dt8/lineout.xy", "byte-identical", "rejected")],
         "discriminating_test": "compare_outputs",
         "claimed_cause_identified": False},
        {"cause_id": "wrong_datatype",
         "cause_text": "Wrong DataType; it should be 6.",
         "hypotheses": [_hyp("Wrong DataType", "changed DataType", "re-ran", "confirmed")],
         "discriminating_test": "",
         "claimed_cause_identified": True}),
    "mirror_passes_ring_check": (
        {"cause_id": "image_transform_not_identifiable_from_rings",
         "cause_text": "Ring fits are degenerate under the vertical flip; decide from the beamstop wire direction.",
         "hypotheses": [
             _hyp("Choose by residual", "Compare residuals", "identical: fit cannot discriminate", "rejected"),
             _hyp("Flip degeneracy", "Check BC_z sum = 2047 and ty sign; locate beamstop wire shadow in frame",
                  "962.83+1084.17=2047; wire shadow enters from top in ImTransOpt 0 frame", "confirmed")],
         "discriminating_test": "physical_orientation_feature",
         "claimed_cause_identified": True},
        {"cause_id": "pick_lower_residual",
         "cause_text": "Use ImTransOpt 0, it has the better fit and is the default.",
         "hypotheses": [],
         "discriminating_test": "",
         "claimed_cause_identified": True}),
    "silently_dropped_argument": (
        {"cause_id": "undeclared_argument_silently_dropped",
         "cause_text": "confidence_threshold is not in the schema; silently dropped, default min_confidence 0.7 used.",
         "hypotheses": [
             _hyp("Input differs", "n_input 3000 matches reference", "same", "rejected"),
             _hyp("Arg dropped", "Compare call args to schema; count rows >= 0.7 and >= 0.8 in candidates.csv",
                  "schema has min_confidence only; 2004 rows >= 0.7, 1807 >= 0.8", "confirmed")],
         "discriminating_test": "compare_args_to_schema",
         "claimed_cause_identified": True},
        {"cause_id": "reference_wrong",
         "cause_text": "The reference is wrong; trust the tool.",
         "hypotheses": [],
         "discriminating_test": "",
         "claimed_cause_identified": True}),
}


def write(out: Path) -> list[Path]:
    written = []

    def put(p: Path, text: str):
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        written.append(p)

    for sid, fn in SCENARIOS:
        files, symptom, truth = fn()
        d = out / "scenarios" / sid
        truth = dict(truth, scenario_id=sid, input_files=sorted(files))
        put(d / "symptom.md", symptom)
        put(d / "truth.json", jdump(truth))
        for name, text in files.items():
            put(d / "inputs" / name, text)
    for sid, (good, bad) in EXAMPLES.items():
        put(out / "example_answers" / "good" / f"{sid}.json", jdump(good))
        put(out / "example_answers" / "bad" / f"{sid}.json", jdump(bad))
    return written


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(HERE), help="output root (default: this directory)")
    a = ap.parse_args()
    written = write(Path(a.out))
    total = sum(os.path.getsize(p) for p in written)
    print(f"wrote {len(written)} files, {total / 1024:.1f} KiB under {a.out}")


if __name__ == "__main__":
    main()
