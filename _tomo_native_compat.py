"""Run the maintained beamline script with explicit legacy TomoPy normalization.

TomoPy 1.10 lacks normalize(averaging=...). Reduce reference frames explicitly
when that API is absent. The upstream script and installed environment stay intact.
"""
from __future__ import annotations
import inspect
import functools
import os
from pathlib import Path
import runpy
import sys


def cap_native_workers(engine, limit):
    """Older TomoPy uses host CPU count even under a narrower CPU affinity."""
    names = ("normalize", "minus_log", "recon", "remove_stripe_ti", "remove_stripe_fw",
             "remove_stripe_sf", "remove_stripe_based_sorting", "remove_stripe_based_filtering",
             "remove_stripe_based_fitting", "remove_stripe_based_interpolation",
             "remove_all_stripe", "circ_mask")
    def bounded(function):
        @functools.wraps(function)
        def call(*args, **kwargs):
            requested = kwargs.get("ncore")
            kwargs["ncore"] = limit if requested is None else min(limit, max(1, int(requested)))
            return function(*args, **kwargs)
        return call
    for name in names:
        function = getattr(engine, name, None)
        if function is not None and "ncore" in inspect.signature(function).parameters:
            wrapper = bounded(function)
            setattr(engine, name, wrapper)
            # Beamline code also calls tomopy.misc.corr.circ_mask directly.
            module = sys.modules.get(function.__module__)
            if module is not None and getattr(module, name, None) is function:
                setattr(module, name, wrapper)


def install_normalization_compatibility(engine):
    if "averaging" in inspect.signature(engine.normalize).parameters:
        return False
    original = engine.normalize

    def normalize(data, flat, dark, *args, averaging="mean", **kwargs):
        import numpy as np
        if averaging not in ("mean", "median"):
            raise ValueError("Unsupported normalization averaging: " + str(averaging))
        reduce = np.mean if averaging == "mean" else np.median
        references = []
        for ref in (flat, dark):
            array = np.asarray(ref, dtype=np.float32)
            if array.ndim != 3 or array.shape[0] < 1:
                raise ValueError("Expected measured reference frame stacks")
            references.append(reduce(array, axis=0, keepdims=True))
        return original(data, *references, *args, **kwargs)

    engine.normalize = normalize
    return True


if __name__ == "__main__":
    import tomopy
    cap_native_workers(tomopy, min(16, max(1, int(os.environ.get("APEXA_TOMO_N_CPUS", "4")))))
    applied = install_normalization_compatibility(tomopy)
    print("APEXA normalization compatibility: " + (
        "reference averaging explicitly applied before legacy TomoPy normalize"
        if applied else "native averaging API"), flush=True)
    script = Path(sys.argv[1]).resolve(strict=True)
    sys.argv = sys.argv[1:]
    sys.path.insert(0, str(script.parent))
    runpy.run_path(str(script), run_name="__main__")
