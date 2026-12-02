"""Never integrate with a detector map built for different geometry.

MIDAS integrator.py reuses ``Map.bin``/``nMap.bin`` whenever they exist in the
result folder — even with ``-mapDetector 1`` — and only checks that the file has a
header (integrator.py:1488-1509, utils/map_header.py:112, MIDAS 13b091e2). The
header's parameter hash is never compared with the current geometry, and even if
it were, it covers distortion terms p0-p4 and p6 only (map_header.py:73-109),
while calibrate-v2 refines up to p14. A map left over from an earlier geometry
puts ring pixels in the wrong bins: a flat cake and a flat lineout, whatever the
DataType or frame. That matches the 1-ID LaB6 incident (Dec 2026).

So APEXA keeps its own record. After a successful run it writes
``.apexa_map.json`` beside the map: the SHA-256 of the whole parameter file plus
the R/η overrides passed on the command line, and the map files' sizes and mtimes.
Before the next run the map is reused only when that record matches exactly;
otherwise the map files are moved to ``stale_maps/<timestamp>/`` (never deleted)
so the integrator regenerates them. If they cannot be moved, the caller refuses to
run rather than integrate with an unverified map.
"""
from __future__ import annotations

import hashlib
import json
import struct
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

MAP_FILES = ("Map.bin", "nMap.bin")
# Written by the detector mapper alongside the maps when a mask is configured;
# it belongs to the same geometry, so it moves with them.
COMPANION_FILES = ("maskMap.bin",)
RECORD = ".apexa_map.json"
_MAGIC = 0x3050414D  # "MAP0", MIDAS MapHeader


def fingerprint(param_path: Path, overrides: Optional[Mapping[str, Any]] = None) -> str:
    h = hashlib.sha256(Path(param_path).read_bytes())
    for k in sorted(overrides or {}):
        v = (overrides or {})[k]
        if v is not None:
            h.update(f"\n#override {k}={v}".encode())
    return h.hexdigest()


def _stat(path: Path) -> Dict[str, Any]:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def midas_header(path: Path) -> Optional[Dict[str, Any]]:
    """MIDAS's own header (informational: its hash covers only part of the geometry)."""
    try:
        with open(path, "rb") as f:
            data = f.read(64)
    except OSError:
        return None
    if len(data) < 64:
        return None
    magic, version = struct.unpack_from("<II", data, 0)
    if magic != _MAGIC:
        return None
    return {"version": version, "hash": data[8:40].hex()}


def prepare(result_dir: Path, param_path: Path,
            overrides: Optional[Mapping[str, Any]] = None,
            *, map_detector: bool = True) -> Dict[str, Any]:
    """Decide what to do with an existing map before running the integrator.

    Returns ``{"action": ..., ...}`` with action one of:
      ``generate``   no map present; the integrator will build one
      ``reuse``      APEXA's record matches the current parameters exactly
      ``regenerate`` a stale or unverifiable map was moved aside (``moved_to``)
      ``unverified`` map_detector=False: the caller vouched for the map; not checked
      ``refuse``     the map is not verified and could not be moved aside
    """
    result_dir = Path(result_dir)
    present = [result_dir / n for n in MAP_FILES if (result_dir / n).exists()]
    if not present:
        return {"action": "generate"}
    reason = ""
    try:
        current = fingerprint(param_path, overrides)
    except OSError as e:
        current, reason = None, f"parameter file unreadable: {e}"
    record_path = result_dir / RECORD
    try:
        rec = json.loads(record_path.read_text())
    except (OSError, ValueError):
        rec = None
    if current is None:
        pass
    elif rec is None:
        reason = "no APEXA record of the geometry this map was built for"
    elif rec.get("fingerprint") != current:
        reason = "built for different parameters or R/eta overrides"
    elif len(present) != len(MAP_FILES):
        reason = "only part of the map is present"
    else:
        try:
            changed = [p.name for p in present if rec.get("files", {}).get(p.name) != _stat(p)]
        except OSError:
            changed = ["unreadable"]
        if changed:
            reason = f"map file(s) changed after APEXA recorded them: {', '.join(changed)}"
        else:
            return {"action": "reuse", "fingerprint": current}
    info = {"reason": reason, "midas_header": midas_header(present[0])}
    if not map_detector:
        return {"action": "unverified", **info,
                "warning": ("map_detector=0 reuses the existing Map.bin without checking it "
                            f"({reason}); a map built for other geometry gives a flat lineout")}
    dest = result_dir / "stale_maps" / time.strftime("%Y%m%d-%H%M%S")
    try:
        dest.mkdir(parents=True, exist_ok=False)
        for name in (*MAP_FILES, *COMPANION_FILES, RECORD):
            src = result_dir / name
            if src.exists():
                src.rename(dest / name)
    except OSError as e:
        return {"action": "refuse", **info,
                "error": (f"Map.bin in {result_dir} is not verified ({reason}) and could not "
                          f"be moved aside: {e}. Use a new, empty result folder.")}
    return {"action": "regenerate", **info, "moved_to": str(dest)}


def record(result_dir: Path, param_path: Path,
           overrides: Optional[Mapping[str, Any]] = None) -> bool:
    """After a successful run, record which parameters the map now belongs to."""
    result_dir = Path(result_dir)
    try:
        files = {n: _stat(result_dir / n) for n in MAP_FILES if (result_dir / n).exists()}
        if len(files) != len(MAP_FILES):
            return False
        data = {"schema_version": 1, "param_file": str(param_path),
                "fingerprint": fingerprint(param_path, overrides),
                "overrides": {k: v for k, v in (overrides or {}).items() if v is not None},
                "files": files, "recorded": time.strftime("%Y-%m-%dT%H:%M:%S")}
        tmp = result_dir / (RECORD + ".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.replace(result_dir / RECORD)
        return True
    except OSError:
        return False
