"""Station-convention resolver — propose (never apply) ImTransOpt / px_um from a data path.

A calibration needs two station facts that silently corrupt the fit if wrong:
``ImTransOpt`` (the detector mirror — a wrong value mirrors the beam centre *with a
good-looking strain number*) and ``px_um`` (pixel pitch → RhoD). These are properties
of the **station + stage + detector + mount orientation**, not of the hutch label.

This resolver reads the capsule's own 'Station conventions' table (via
``capsule_registry.station_conventions`` — the source of truth, edited in the docs, not
here) plus the detector-preset ``px_um``, matches a data path's tokens
(``varexE``/``s20varex2`` → 20-ID-E, ``varexD`` → 20-ID-D, ``.vrx`` → Varex), and
returns a **proposal**: the capsule default + citation + a warning that orientation can
differ from the hutch. It NEVER returns a value to auto-apply.

Why the warning is load-bearing (bucsek_dec26, Peter 2026-12-08): a run whose data lived
under ``…/data/varexE/…`` was physically 20-ID-E *but mounted in the D-hutch orientation*,
so it needed ``ImTransOpt 2`` (the D value), not the E default 1. The path token is a hint,
never proof — the capsule says so (ff-hedm rule 13: "confirm the branch, never infer it
from '20-ID'"). So the operator/beamline scientist always confirms the orientation.

Stdlib + capsule_registry only; fail-open (returns a low-confidence proposal or None).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional

import capsule_registry as _cr

# Path/filename tokens → the station label as it appears in the capsule table. Tokens
# are matched case-insensitively against the path. This is a HINT map (which capsule
# row to propose), not the convention itself — the ImTransOpt value is read from the
# capsule, so adding a station here never encodes a transform.
_PATH_TOKEN_STATION = [
    ("s20varex2", "20-ID-E"),
    ("varexe",    "20-ID-E"),
    ("20-id-e",   "20-ID-E"),
    ("varexd",    "20-ID-D"),
    ("20-id-d",   "20-ID-D"),
]

# Detector family from filename extension → preset alias in the preset registry.
_EXT_DETECTOR = [(".vrx", "varex_2923"), ("varex", "varex_2923")]

_ORIENTATION_WARNING = (
    "ImTransOpt and ω are set by the detector's physical MOUNT ORIENTATION, which can "
    "differ from the hutch label — e.g. a 20-ID-E Varex mounted in the D-hutch "
    "orientation uses the D value (ImTransOpt 2), not the E default (bucsek_dec26, "
    "Peter 2026-12-08). The path is a hint, never proof (ff-hedm rule 13: confirm the "
    "branch, never infer it from '20-ID'). A wrong ImTransOpt mirrors the beam centre "
    "silently — confirm the orientation with the beamline scientist before running."
)


def _im_trans_int(cell: str) -> Optional[int]:
    """Pull the leading ImTransOpt integer out of a capsule cell like '**2** (flip-Z)'."""
    m = re.search(r"\d+", cell or "")
    return int(m.group()) if m else None


def _preset_px_um(alias: str) -> Optional[float]:
    """px_um for a detector alias from the committed preset registry (no invented values)."""
    try:
        reg = json.loads((Path(__file__).resolve().parent /
                          "knowledge_base" / "data" / "detector_presets.json").read_text())
    except Exception:  # noqa: BLE001
        return None
    dets = reg.get("detectors", reg)  # tolerate either {detectors:{...}} or flat
    for key, rec in (dets.items() if isinstance(dets, dict) else []):
        names = [key.lower()] + [a.lower() for a in rec.get("aliases", [])]
        if alias.lower() in names:
            v = rec.get("px_um")
            return float(v) if v else None
    return None


def resolve_station(data_path: str, technique: str = "ff-hedm") -> Optional[Dict]:
    """Propose station conventions for ``data_path``. Returns None if no token matches.

    The result is a PROPOSAL to confirm, never a value to apply:
        {station, im_trans (int|None), px_um (float|None), detector,
         citation, confidence ('path-token'), warning, source_station_row}
    """
    p = str(data_path or "").lower()
    station = next((label for tok, label in _PATH_TOKEN_STATION if tok in p), None)
    if not station:
        return None

    # px_um from the filename's detector family (preset registry).
    detector_alias = next((d for ext, d in _EXT_DETECTOR if ext in p), None)
    px_um = _preset_px_um(detector_alias) if detector_alias else None

    # ImTransOpt from the capsule's station table (source of truth).
    im_trans = None
    row_text = ""
    for row in _cr.station_conventions(technique):
        # The table's station cell is markdown ('**20-ID-E HEXM**, `s20varex2`'); match
        # on the bare station label and, when present, the detector token.
        cell = row.get("station", "").lower()
        if station.lower() in cell:
            im_trans = _im_trans_int(row.get("im_trans", ""))
            row_text = row.get("station", "").strip()
            break

    return {
        "station": station,
        "im_trans": im_trans,            # the capsule DEFAULT; confirm orientation
        "px_um": px_um,
        "detector": detector_alias,
        "confidence": "path-token",      # a hint, not proof
        "citation": f"{technique} capsule — Station conventions table"
                    + (f" (row: {row_text})" if row_text else ""),
        "warning": _ORIENTATION_WARNING,
        "needs_confirmation": True,
    }
