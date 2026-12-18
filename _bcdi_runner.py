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
    }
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
        dsrc = _src(f"cohere_beamlines.{b}.detectors")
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
        else:
            _out({"status": "error", "error": f"unknown command {cmd}"})
    except Exception as e:  # noqa: BLE001
        _out({"status": "error", "error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    main(sys.argv[1:])
