#!/usr/bin/env python3
"""Runs inside the cohere interpreter (APEXA_COHERE_PYTHON); prints one JSON line.

  env                      versions, entry points, beamline modules, GPUs, and
                           which known defects THIS build has
  verify <experiment_dir>  cohere's own config verifier on conf/*
  template <beamline>      the beamline module's shipped config templates

Defects are feature-detected in the installed source, never inferred from a
version number: the beamline machines run checkouts (cohere_dev*) whose version
string does not move when the code does.
"""
from __future__ import annotations

import importlib
import importlib.metadata as md
import inspect
import io
import json
import os
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path


def _out(d):
    print(json.dumps(d, default=str))


def _src(modname: str) -> str:
    try:
        m = importlib.import_module(modname)
        return Path(inspect.getsourcefile(m)).read_text(errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def _beamlines():
    try:
        import cohere_beamlines
        d = Path(cohere_beamlines.__file__).parent
        return sorted(p.name for p in d.iterdir()
                      if p.is_dir() and (p / "instrument.py").is_file())
    except Exception:  # noqa: BLE001
        return []


def _gpus():
    try:
        import cupy
        out = []
        for i in range(cupy.cuda.runtime.getDeviceCount()):
            with cupy.cuda.Device(i):
                free, total = cupy.cuda.runtime.memGetInfo()
            name = cupy.cuda.runtime.getDeviceProperties(i)["name"]
            out.append({"index": i, "name": name.decode() if isinstance(name, bytes) else name,
                        "free_gb": round(free / 2**30, 1), "total_gb": round(total / 2**30, 1)})
        return out
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


def _ver_tuple(text):
    m = re.search(r"(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _toolkit_version(path):
    """(major, minor) of a CUDA toolkit dir, from version.json or the dir name."""
    p = Path(path)
    try:
        v = json.loads((p / "version.json").read_text())["cuda"]["version"]
        return _ver_tuple(v)
    except Exception:  # noqa: BLE001
        return _ver_tuple(p.resolve().name)


def cuda_headers():
    """cupy compiles its kernels with NVRTC, which reads the headers of the toolkit at
    CUDA_PATH (default /usr/local/cuda). NVRTC 12 cannot parse CUDA 13 headers (errors in
    cuda_fp8.hpp), so every reconstruction in a generation fails and cohere's GA dies with
    'IndexError: list index out of range'. Report the mismatch and a toolkit that fits."""
    out = {"nvrtc": None, "cuda_path": None, "cuda_path_version": None,
           "mismatch": False, "matching_cuda_path": None}
    try:
        import cupy
        try:
            from cupy_backends.cuda.libs import nvrtc
        except Exception:  # noqa: BLE001
            from cupy.cuda import nvrtc
        nv = tuple(nvrtc.getVersion())[:2]
        out["nvrtc"] = f"{nv[0]}.{nv[1]}"
        cp = os.environ.get("CUDA_PATH") or cupy.cuda.get_cuda_path()
        out["cuda_path"] = cp
        tv = _toolkit_version(cp) if cp else None
        out["cuda_path_version"] = f"{tv[0]}.{tv[1]}" if tv else None
        if tv and tv[0] != nv[0]:
            out["mismatch"] = True
            # Same-major toolkits; one with headers first. A dir without include/ also
            # works: cupy then compiles against the headers it bundles (verified on
            # copland: /usr/local/cuda-12.8 holds only bin/, and phasing ran).
            cands = []
            for d in Path("/usr/local").glob(f"cuda-{nv[0]}.*"):
                v = _toolkit_version(d)
                if v and v[0] == nv[0]:
                    has = (d / "include" / "cuda.h").is_file()
                    cands.append((not has, v != nv, [-x for x in v], str(d), has))
            if cands:
                best = sorted(cands)[0]
                out["matching_cuda_path"] = best[3]
                out["matching_has_headers"] = best[4]
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def defects():
    nplib = _src("cohere_core.lib.nplib")
    phasing = _src("cohere_core.controller.phasing")
    d = {
        # numpy has no xlogy: the CPU library crashes the first time it is called.
        "cpu_xlogy": "np.xlogy(" in nplib,
        # cupy-only .get() on arrays the CPU path hands over as numpy.
        "cpu_get": len(re.findall(r"\.get\(\)", phasing)),
        # threshold array allocated from adapt_threshold_init without a float cast.
        "threshold_int_cast": bool(re.search(
            r"devlib\.array\(\[\s*self\.params\[[\"']adapt_threshold_init[\"']\]", phasing)),
        "deterministic": "COHERE_DETERMINISTIC" in nplib,
        "mp_geometry_unsupported": [],
        "dark_fallback_ignored": [],
        # detector classes whose darkfield_filename is read with read_tif only
        "dark_tif_only": {},
        "dark_not_roi_cropped": [],
        # cohere converts a config whose converter_ver is missing or older, and the
        # converter expects keys a fresh config never has (KeyError 'pc_interval').
        "converter_ver": None,
        "cuda_headers": cuda_headers(),
    }
    try:
        from cohere_ui.api import convertconfig
        d["converter_ver"] = convertconfig.get_version()
    except Exception:  # noqa: BLE001
        pass
    for b in _beamlines():
        try:
            m = importlib.import_module(f"cohere_beamlines.{b}.instrument")
            fns = [obj.get_geometry for _, obj in inspect.getmembers(m, inspect.isclass)
                   if obj.__module__ == m.__name__ and hasattr(obj, "get_geometry")]
            if fns:
                ps = inspect.signature(fns[0]).parameters.values()
                if not any(p.name == "xtal" or p.kind == p.VAR_KEYWORD for p in ps):
                    d["mp_geometry_unsupported"].append(b)
        except Exception:  # noqa: BLE001
            pass
        try:
            dm = importlib.import_module(f"cohere_beamlines.{b}.detectors")
            for name, cls in inspect.getmembers(dm, inspect.isclass):
                if cls.__module__ != dm.__name__ or "__init__" not in cls.__dict__:
                    continue
                init = inspect.getsource(cls.__init__)
                if re.search(r"read_tif\(\s*params\.get\(\s*['\"]darkfield_filename", init) \
                        and "h5py" not in init:
                    d["dark_tif_only"].setdefault(b, []).append(name)
        except Exception:  # noqa: BLE001
            pass
        dsrc = _src(f"cohere_beamlines.{b}.detectors")
        # frames are cropped to the roi before correct(), and the dark never is: a
        # configured darkfield then fails to broadcast (80,80,n) * (W,H,1)
        if re.search(r"arr = self\.get_roi_slice\(arr\)[\s\S]*?arr = self\.correct\(arr\)", dsrc) \
                and not re.search(r"get_roi_slice\(\s*self\.darkfield", dsrc):
            d["dark_not_roi_cropped"].append(b)
        if re.search(r"exchange/data_dark'\]\[:\]\.T\s*\n(?:.*\n){0,4}?\s*self\.darkfield = np\.where\(self\.darkfield",
                     dsrc):
            d["dark_fallback_ignored"].append(b)
    return d


def cmd_env():
    vers = {}
    for p in ("cohere_core", "cohere_ui", "cohere_beamlines", "cupy-cuda13x", "cupy-cuda12x",
              "cupy-cuda11x", "torch", "mpi4py", "numpy"):
        try:
            vers[p] = md.version(p)
        except md.PackageNotFoundError:
            pass
    bindir = Path(sys.executable).parent
    scripts = {s: (bindir / s).is_file() for s in (
        "beamline_preprocess", "standard_preprocess", "cohere_reconstruction",
        "run_reconstruction", "beamline_postprocess", "beamline_visualization", "cohere_full")}
    src = None
    try:   # cohere_core can be a namespace package (editable checkout): no __file__
        import importlib.util
        spec = importlib.util.find_spec("cohere_core")
        locs = list(spec.submodule_search_locations or []) if spec else []
        src = locs[0] if locs else (spec.origin if spec else None)
    except Exception:  # noqa: BLE001
        pass
    _out({"status": "success", "python": sys.executable, "python_version": sys.version.split()[0],
          "versions": vers, "source": src, "bin": str(bindir), "scripts": scripts,
          "beamlines": _beamlines(), "gpus": _gpus(), "defects": defects()})


def cmd_verify(exp_dir: str):
    import cohere_core.utilities as ut
    from cohere_core.utilities import config_verifier as ver
    conf = Path(exp_dir) / "conf"
    res = {}
    for name in ("config", "config_prep", "config_data", "config_rec", "config_disp"):
        p = conf / name
        if not p.is_file():
            continue
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                m = ut.read_config(str(p))
                r = ver.verify(name, m)
            ok = r in (0, None, "")
            res[name] = {"ok": ok, "message": "" if ok else (str(r) + " " + buf.getvalue()).strip()}
        except Exception as e:  # noqa: BLE001
            res[name] = {"ok": False, "message": f"{type(e).__name__}: {e} {buf.getvalue()}".strip()}
    _out({"status": "success" if all(v["ok"] for v in res.values()) else "error",
          "verified": res})


def cmd_template(beamline: str):
    import cohere_beamlines
    d = Path(cohere_beamlines.__file__).parent / beamline / "configuration"
    if not d.is_dir():
        _out({"status": "error", "error": f"no configuration templates for {beamline}"})
        return
    _out({"status": "success", "beamline": beamline,
          "templates": {p.name: p.read_text(errors="replace") for p in sorted(d.iterdir()) if p.is_file()}})


def cmd_dark_tif(h5_path: str, out_tif: str, beamline: str = "", detector: str = "",
                 crop_json: str = ""):
    """Median of the dark frames in an HDF5 file, written as the 2-D TIFF cohere's
    tif-only detectors expect. cohere reads frames as h5['exchange/data'][:].T and the
    dark as read_tif(f).T == imread(f), so the TIFF holds median(frames, axis=0).T.
    With crop_json ({"roi": [...], "roi_format": ...}) the dark is cropped by the
    detector's own get_roi_slice, for builds that crop frames but not the dark."""
    import h5py
    import numpy as np
    import tifffile
    with h5py.File(h5_path, "r") as f:
        key = next((k for k in ("exchange/data", "exchange/data_dark") if k in f), None)
        if key is None:
            _out({"status": "error", "error": f"{h5_path} has no exchange/data or exchange/data_dark"})
            return
        frames = f[key][:]
    if frames.ndim == 2:
        frames = frames[None]
    med = np.median(frames, axis=0).T.astype(np.float32)
    full = list(med.shape)
    crop = json.loads(crop_json) if crop_json else None
    if crop and crop.get("roi") is not None:
        dm = importlib.import_module(f"cohere_beamlines.{beamline}.detectors")
        det = dm.create_detector(detector, {"roi": crop["roi"], "roi_format": crop.get("roi_format"),
                                            "data_dir": crop.get("data_dir", "")})
        med = det.get_roi_slice(med[:, :, None])[:, :, 0]
    Path(out_tif).parent.mkdir(parents=True, exist_ok=True)
    tifffile.imwrite(out_tif, med)
    _out({"status": "success", "tif": out_tif, "source": h5_path, "dataset": key,
          "frames": int(frames.shape[0]), "full_shape": full, "shape": list(med.shape),
          "cropped_to_roi": bool(crop and crop.get("roi") is not None),
          "masked_pixels": int((med > 0).sum())})


def main(argv):
    if not argv:
        _out({"status": "error", "error": "usage: env | verify <dir> | template <beamline>"})
        return
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "env":
            cmd_env()
        elif cmd == "verify":
            cmd_verify(rest[0])
        elif cmd == "template":
            cmd_template(rest[0])
        elif cmd == "dark_tif":
            cmd_dark_tif(*rest)
        else:
            _out({"status": "error", "error": f"unknown command {cmd}"})
    except Exception as e:  # noqa: BLE001
        _out({"status": "error", "error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    main(sys.argv[1:])
