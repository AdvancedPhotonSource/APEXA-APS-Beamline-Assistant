"""Experiment identity — who is running what, and what to call the report.

APEXA has never known which experiment it is working on. ``ExperimentContext``
(argo_mcp_client.py) declares ``experiment_id``/``sample_name``/``beamline`` and
nothing has ever set them, so every session prints "Unnamed" and every artifact
is named after whatever directory it landed in.

The ESAF already carries exactly this: the number, the title, the PI, who is on
the floor, the beamline, the dates. Here it is read from a **file exported
beside the data** -- no credentials, no network, works on an air-gapped host.
``ESAFSource`` has two backends: ``FileESAFSource`` (an export beside the data)
and ``DmESAFSource`` (the live ESAF database through the APS Data Management
``dm-get-esaf`` command on a beamline DM host, read-only, no credentials held).

Nothing here invents a value. A field the ESAF does not carry stays ``None`` and
is omitted downstream, because a report header that quietly guesses the PI is
worse than one that leaves it blank.

Leaf module: stdlib only at import time. pypdf / python-docx are imported lazily
and only when an ESAF arrives in those formats, so importing this never drags in
an optional dependency (and never drags in an MCP server).
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

__all__ = [
    "ESAF", "ESAFSource", "FileESAFSource", "DmESAFSource", "esaf_from_dm",
    "load_esaf", "find_esaf_file",
    "report_filename", "unique_path", "slug",
]

# Where an exported ESAF is looked for, in order, walking UP from the data dir.
ESAF_BASENAMES: Sequence[str] = (
    "esaf.json", "ESAF.json", "esaf.csv", "ESAF.csv",
    "esaf.txt", "ESAF.txt", "esaf.pdf", "ESAF.pdf", "esaf.docx", "ESAF.docx",
)
# How far up to walk. A beamtime tree is typically
# /gdata/dm/<sector>/<cycle>/<proposal>/analysis/<run>, so the ESAF usually sits
# 2-4 levels above a run directory.
_WALK_UP = 6


# ── the record ────────────────────────────────────────────────────────────────
@dataclass
class ESAF:
    """One experiment's identity. Every field is optional on purpose."""
    esaf_id: Optional[str] = None
    title: Optional[str] = None
    pi: Optional[str] = None
    experimenters: List[str] = field(default_factory=list)
    beamline: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    proposal: Optional[str] = None
    source_path: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @property
    def is_empty(self) -> bool:
        """True when nothing identifying was recovered.

        Checked by callers before using this to name a file -- an all-None
        record must fall back to asking, not produce `None_None_...html`.
        """
        return not any((self.esaf_id, self.title, self.pi, self.beamline,
                        self.proposal, self.experimenters))

    def header_pairs(self) -> List[tuple]:
        """(label, value) for the report header, omitting what is unknown."""
        out: List[tuple] = []
        if self.esaf_id:
            out.append(("ESAF", self.esaf_id))
        if self.proposal:
            out.append(("Proposal", self.proposal))
        if self.beamline:
            out.append(("Beamline", self.beamline))
        if self.pi:
            out.append(("PI", self.pi))
        if self.experimenters:
            # The PI is usually also listed as an experimenter; showing the name
            # twice in a six-cell header reads like a bug. Compare on a sorted
            # token set, because the two lists rarely agree on order --
            # "Tripathi, Pawan" as PI against "Pawan Tripathi" in the roster.
            pi_key = _name_key(self.pi)
            others = [e for e in self.experimenters
                      if not pi_key or _name_key(e) != pi_key]
            if others:
                out.append(("Experimenters", ", ".join(others)))
        if self.start_date or self.end_date:
            span = " – ".join(x for x in (self.start_date, self.end_date) if x)
            out.append(("Dates", span))
        return out


# ── field mapping ─────────────────────────────────────────────────────────────
# Exports differ by tool and by who made them, so match on a normalised key
# rather than an exact spelling. Order matters: first alias that hits wins.
_ALIASES: Dict[str, Sequence[str]] = {
    "esaf_id":    ("esafid", "esaf", "esafnumber", "esafno", "id"),
    "title":      ("experimenttitle", "esaftitle", "title", "experimentname", "name"),
    "pi":         ("pi", "principalinvestigator", "experimentpi", "spokesperson",
                   "piname", "leader"),
    "beamline":   ("beamline", "beamlines", "sector", "station", "instrument"),
    "start_date": ("experimentstartdate", "startdate", "start", "begin", "from"),
    "end_date":   ("experimentenddate", "enddate", "end", "to", "until"),
    "proposal":   ("proposal", "proposalid", "gup", "gupnumber", "proposalnumber"),
}
_EXPERIMENTER_KEYS = ("experimenters", "experimenter", "users", "participants",
                      "experimenterlist", "people", "team")


def _norm(k: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


def _name_key(name: Optional[str]) -> str:
    """Order-insensitive identity for a person's name.

    "Tripathi, Pawan" and "Pawan Tripathi" are one person; a plain string
    compare says otherwise and the header lists them twice. Initials are kept
    as-is rather than expanded -- "J. Park" and "Jaeyoung Park" are NOT merged,
    because guessing that two people are one is the worse error.
    """
    if not name:
        return ""
    toks = [t for t in re.split(r"[^A-Za-z0-9]+", name.lower()) if t]
    return " ".join(sorted(toks))


def _as_people(v: Any) -> List[str]:
    """Normalise however an export spelled a people list into [str]."""
    if v is None:
        return []
    if isinstance(v, str):
        # "Smith, John; Doe, Jane" or newline/pipe separated. Comma alone is
        # ambiguous ("Last, First"), so only split on it when no stronger
        # separator is present AND it does not look like Last, First pairs.
        for sep in (";", "|", "\n"):
            if sep in v:
                return [p.strip() for p in v.split(sep) if p.strip()]
        parts = [p.strip() for p in v.split(",") if p.strip()]
        return parts if len(parts) > 2 else ([v.strip()] if v.strip() else [])
    if isinstance(v, dict):
        v = list(v.values())
    out: List[str] = []
    for item in v or []:
        if isinstance(item, str):
            if item.strip():
                out.append(item.strip())
        elif isinstance(item, dict):
            # {"firstName": ..., "lastName": ...} or {"name": ...}
            nm = (item.get("name") or item.get("fullName")
                  or " ".join(str(item.get(k, "")).strip()
                              for k in ("firstName", "first_name",
                                        "lastName", "last_name")).strip())
            if nm:
                out.append(re.sub(r"\s+", " ", nm))
    return out


def _from_mapping(d: Dict[str, Any]) -> ESAF:
    flat: Dict[str, Any] = {}

    def walk(obj: Any, depth: int = 0) -> None:
        # Exports nest the record under "esaf" or "experiment" about half the
        # time; flattening means one alias table covers both shapes.
        if depth > 4 or not isinstance(obj, dict):
            return
        for k, v in obj.items():
            nk = _norm(k)
            if isinstance(v, dict):
                walk(v, depth + 1)
                continue
            flat.setdefault(nk, v)

    walk(d)
    rec = ESAF(raw=d)
    for attr, aliases in _ALIASES.items():
        for a in aliases:
            if a in flat and flat[a] not in (None, "", []):
                setattr(rec, attr, str(flat[a]).strip())
                break
    for k in _EXPERIMENTER_KEYS:
        if k in flat:
            rec.experimenters = _as_people(flat[k])
            if rec.experimenters:
                break
    if not rec.experimenters:
        for key in _EXPERIMENTER_KEYS:
            if key in d:
                rec.experimenters = _as_people(d[key])
                break
    return rec


# ── text / PDF fallback ───────────────────────────────────────────────────────
_LABEL_RE = re.compile(
    r"^\s*(ESAF(?:\s*(?:Id|ID|Number|No\.?))?|Experiment\s+Title|Title|"
    r"Principal\s+Investigator|PI|Spokesperson|Beamline\(?s?\)?|Sector|"
    r"Experiment\s+Start\s+Date|Start\s+Date|Experiment\s+End\s+Date|End\s+Date|"
    r"Proposal(?:\s*(?:Id|ID|Number))?|GUP(?:\s*Number)?|Experimenters?)"
    r"\s*[:\-]\s*(.+?)\s*$", re.I)


def _from_text(text: str) -> ESAF:
    """Recover fields from a `Label: value` dump (PDF/DOCX/TXT export)."""
    pairs: Dict[str, Any] = {}
    for line in text.splitlines():
        m = _LABEL_RE.match(line)
        if m:
            pairs.setdefault(_norm(m.group(1)), m.group(2).strip())
    return _from_mapping(pairs)


def _pdf_text(path: Path) -> str:
    try:
        try:
            from pypdf import PdfReader
        except ImportError:
            from PyPDF2 import PdfReader  # type: ignore
    except ImportError:
        raise RuntimeError(
            "reading an ESAF PDF needs pypdf (pip install pypdf); "
            "export the ESAF as JSON or CSV instead")
    return "\n".join((p.extract_text() or "") for p in PdfReader(str(path)).pages)


def _docx_text(path: Path) -> str:
    try:
        import docx  # type: ignore
    except ImportError:
        raise RuntimeError(
            "reading an ESAF .docx needs python-docx; "
            "export the ESAF as JSON or CSV instead")
    d = docx.Document(str(path))
    lines = [p.text for p in d.paragraphs]
    for t in d.tables:                      # ESAF exports often use a 2-col table
        for row in t.rows:
            cells = [c.text.strip() for c in row.cells]
            if len(cells) >= 2 and cells[0]:
                lines.append(f"{cells[0]}: {cells[1]}")
    return "\n".join(lines)


def _csv_record(text: str) -> Dict[str, Any]:
    """Accept both CSV shapes seen in the wild."""
    rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return {}
    # header + one data row
    if len(rows) >= 2 and len(rows[0]) > 2:
        return {k: v for k, v in zip(rows[0], rows[1]) if str(k).strip()}
    # key,value per line
    return {r[0]: (r[1] if len(r) > 1 else "") for r in rows if r and r[0].strip()}


# ── loading ───────────────────────────────────────────────────────────────────
def load_esaf(path) -> ESAF:
    """Parse one exported ESAF. Raises only on an unreadable/unknown file."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"no ESAF file at {p}")
    ext = p.suffix.lower()
    if ext == ".json":
        rec = _from_mapping(json.loads(p.read_text(errors="ignore")))
    elif ext == ".csv":
        rec = _from_mapping(_csv_record(p.read_text(errors="ignore")))
    elif ext == ".pdf":
        rec = _from_text(_pdf_text(p))
    elif ext == ".docx":
        rec = _from_text(_docx_text(p))
    elif ext in (".txt", ".md", ""):
        rec = _from_text(p.read_text(errors="ignore"))
    else:
        raise ValueError(f"unsupported ESAF format {ext!r} "
                         f"(use .json, .csv, .txt, .pdf or .docx)")
    rec.source_path = str(p)
    return rec


def find_esaf_file(start, explicit=None) -> Optional[Path]:
    """Locate an exported ESAF at or above ``start``.

    Walks up because the ESAF describes the whole beamtime while a report is
    generated from one run directory several levels below it.
    """
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return p
        if p.is_dir():
            for name in ESAF_BASENAMES:
                if (p / name).is_file():
                    return p / name
        return None
    d = Path(start).expanduser()
    d = d if d.is_dir() else d.parent
    for _ in range(_WALK_UP):
        for name in ESAF_BASENAMES:
            cand = d / name
            if cand.is_file():
                return cand
        if d.parent == d:
            break
        d = d.parent
    return None


class ESAFSource:
    """Where experiment identity comes from. One method, so the web-service
    backend can slot in later without changing a single consumer."""

    def get(self, run_dir, explicit=None) -> Optional[ESAF]:  # pragma: no cover
        raise NotImplementedError


class FileESAFSource(ESAFSource):
    """An ESAF exported beside the data. Works air-gapped; the default."""

    def get(self, run_dir, explicit=None) -> Optional[ESAF]:
        path = find_esaf_file(run_dir, explicit)
        if not path:
            return None
        try:
            rec = load_esaf(path)
        except Exception:
            # A malformed ESAF must not take the report down with it -- the
            # report is still worth having without a header.
            return None
        return None if rec.is_empty else rec


# ── APS Data Management backend (the live ESAF database) ─────────────────────
# esaf.aps.anl.gov is a browser front end behind ANL sign-in. The supported
# programmatic route is the APS Data Management (DM) ESAF API, already installed
# on beamline DM hosts: `dm-get-esaf --id N` after sourcing the DM setup, which
# authenticates with the station's own login file. APEXA therefore holds no
# credentials and only reads. The service is ANL-internal, so this works at the
# default `internal` network tier.
DM_SETUP_DEFAULT = "/home/dm/etc/dm.setup.sh"
# Where APS DM installs its setup script. Sector 1 hosts use /home/dm,
# 20-ID's DM host (lyapunov) uses /home/dm_id. With no explicit setup the
# command sources the first one that exists on the target host.
DM_SETUP_CANDIDATES = (DM_SETUP_DEFAULT, "/home/dm_id/etc/dm.setup.sh")


def _station_key(station: str = "", beamline: str = "") -> str:
    """'20ID' from station '20ID' or beamline '20-ID-D,E'; '' if neither."""
    if station:
        return re.sub(r"[^0-9A-Za-z]", "", station).upper()
    m = re.match(r"\s*(\d+)\s*-?\s*([A-Za-z]{2})", beamline or "")
    return f"{m.group(1)}{m.group(2).upper()}" if m else ""


def _esaf_host_map() -> dict:
    """APEXA_ESAF_HOSTS='1ID=copland,20ID=lyapunov' -> {'1ID': 'copland', ...}."""
    out = {}
    for part in os.environ.get("APEXA_ESAF_HOSTS", "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = _station_key(k.strip()), v.strip()
            if k and v:
                out[k] = v
    return out

# Only identity fields leave the DM record. An ESAF also carries badge numbers,
# e-mail addresses and hazard declarations; none of that belongs in a report
# header or a model's context, so it is dropped here rather than filtered later.
_DM_KEEP = ("esafId", "esafTitle", "esafStatus", "sector", "gupId",
            "experimentStartDate", "experimentEndDate")


def _dm_date(v: Any) -> Optional[str]:
    """DM dates look like '2026-12-01 08:00:00' (GMT); the header wants the day."""
    if not v:
        return None
    s = str(v).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else s


def esaf_from_dm(d: Dict[str, Any], *, beamline: Optional[str] = None) -> ESAF:
    """Map one DM ESAF record (dm-get-esaf --display-format json) onto ESAF."""
    users = d.get("experimentUsers") or []
    names: List[str] = []
    pi = None
    for u in users if isinstance(users, list) else []:
        if not isinstance(u, dict):
            continue
        nm = re.sub(r"\s+", " ", f"{u.get('firstName') or ''} {u.get('lastName') or ''}").strip()
        if not nm:
            continue
        names.append(nm)
        if pi is None and str(u.get("piFlag") or "").upper().startswith("Y"):
            pi = nm
    sector = d.get("sector")
    rec = ESAF(
        esaf_id=str(d["esafId"]) if d.get("esafId") not in (None, "") else None,
        title=(str(d.get("esafTitle")).strip() or None) if d.get("esafTitle") else None,
        pi=pi,
        experimenters=names,
        # The ESAF names a sector, not a beamline; the caller knows which
        # station/beamline it asked for, so that wins when given.
        beamline=beamline or (f"Sector {sector}" if sector not in (None, "") else None),
        start_date=_dm_date(d.get("experimentStartDate")),
        end_date=_dm_date(d.get("experimentEndDate")),
        proposal=str(d["gupId"]) if d.get("gupId") not in (None, "") else None,
        raw={k: d[k] for k in _DM_KEEP if k in d},
    )
    rec.source_path = f"dm:esaf/{rec.esaf_id}" if rec.esaf_id else "dm:esaf"
    return rec


def _first_json_object(text: str) -> Optional[Dict[str, Any]]:
    """dm-* CLIs may print setup chatter before the record; take the first object."""
    i = text.find("{")
    while i != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[i:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        i = text.find("{", i + 1)
    return None


def _json_objects(text: str) -> List[Dict[str, Any]]:
    """Every top-level JSON object in ``text`` (dm-list-* prints one per line)."""
    out, i, dec = [], text.find("{"), json.JSONDecoder()
    while i != -1:
        try:
            obj, n = dec.raw_decode(text[i:])
            if isinstance(obj, dict):
                out.append(obj)
            i = text.find("{", i + n)
        except ValueError:
            i = text.find("{", i + 1)
    return out


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MONTH_NAMES = {"january", "february", "march", "april", "june", "july", "august",
                "september", "sept", "october", "november", "december"}
_QUERY_STOP = {"esaf", "the", "and", "for", "experiment", "exp", "beamtime", "run",
               "aps", "id", "1id", "20id"}


def _parse_esaf_query(query: str):
    """Split 'kamath_jun26' into name words {'kamath'}, months {(2026, 6)}, years."""
    words, months, years = set(), set(), set()
    toks = [t for t in re.split(r"[^a-z0-9]+", (query or "").lower()) if t]
    pending_month = None
    for t in toks:
        m = re.fullmatch(r"([a-z]{3,9})(\d{2}|\d{4})?", t)
        mon = _MONTHS.get(m.group(1)[:3]) if m and (
            m.group(1) in _MONTHS or m.group(1) in _MONTH_NAMES) else None
        if mon:
            if m.group(2):
                y = int(m.group(2)); y += 2000 if y < 100 else 0
                months.add((y, mon)); years.add(y)
            else:
                pending_month = mon
            continue
        if re.fullmatch(r"(19|20)\d{2}", t):
            y = int(t); years.add(y)
            if pending_month:
                months.add((y, pending_month)); pending_month = None
            continue
        if len(t) >= 3 and t.isalpha() and t not in _QUERY_STOP:
            words.add(t)
    if pending_month:
        months.add((None, pending_month))
    return words, months, years


def _esaf_matches(rec: "ESAF", words, months) -> bool:
    hay_names = {w for n in rec.experimenters for w in re.split(r"[^a-z]+", n.lower()) if w}
    title = (rec.title or "").lower()
    for w in words:
        if w not in hay_names and w not in title:
            return False
    if months:
        s, e = (rec.start_date or ""), (rec.end_date or rec.start_date or "")
        if not s:
            return False
        ok = False
        for y, mo in months:
            for yy in ([y] if y else range(int(s[:4]), int(e[:4]) + 1)):
                key = f"{yy:04d}-{mo:02d}"
                if s[:7] <= key <= e[:7]:
                    ok = True
        if not ok:
            return False
    return True


class DmESAFSource(ESAFSource):
    """Read one ESAF by number from the APS Data Management service.

    Runs ``dm-get-esaf`` on a host that has the DM install (a beamline DM host
    such as copland), over SSH unless ``host`` is "local". Host precedence:
    explicit ``host`` → the station's entry in ``APEXA_ESAF_HOSTS``
    (``1ID=copland,20ID=lyapunov``; the station comes from ``station`` or from
    ``beamline``) → ``APEXA_ESAF_HOST`` → the registry host that owns
    ``run_dir`` → ``APEXA_ANALYSIS_HOST``. Each DM host only serves its own
    station's ESAFs, so a beamline must be read from that beamline's DM host.
    """

    def __init__(self, esaf_id, *, host: str = "", station: str = "",
                 beamline: str = "", setup: str = "", timeout: int = 60):
        self.esaf_id = str(esaf_id).strip()
        self.host = host
        self.station = station
        self.beamline = beamline
        self.setup = setup or os.environ.get("APEXA_DM_SETUP", "")
        self.timeout = int(timeout)
        self.last_error: Optional[str] = None
        self.near_misses: List[ESAF] = []

    def command(self) -> str:
        import shlex
        args = ["dm-get-esaf", "--id", self.esaf_id, "--display-format", "json", "-a"]
        args += self._scope_args()
        return self._prelude() + " ".join(shlex.quote(a) for a in args)

    def _host_for(self, run_dir) -> str:
        if self.host:
            return self.host
        key = _station_key(self.station, self.beamline)
        if key and key in _esaf_host_map():
            return _esaf_host_map()[key]
        h = os.environ.get("APEXA_ESAF_HOST", "").strip()
        if h:
            return h
        try:
            from apexa_remote_exec import resolve_host_for_path
            if run_dir:
                h = resolve_host_for_path(str(run_dir)) or ""
        except Exception:
            h = ""
        return h or os.environ.get("APEXA_ANALYSIS_HOST", "").strip() or "local"

    def _prelude(self) -> str:
        import shlex
        if self.setup:
            return f"source {shlex.quote(self.setup)} >/dev/null 2>&1; "
        cands = " ".join(shlex.quote(c) for c in DM_SETUP_CANDIDATES)
        return (f"for f in {cands}; do [ -f \"$f\" ] && "
                f"{{ source \"$f\" >/dev/null 2>&1; break; }}; done; ")

    def _scope_args(self) -> List[str]:
        if self.station:
            return ["--station", self.station]
        if self.beamline:
            return ["--beamline", self.beamline]
        return []

    def _run(self, host: str, cmd: str):
        """(stdout, stderr, ok) or None with last_error set."""
        if host == "local":
            import subprocess
            try:
                r = subprocess.run(["bash", "-lc", cmd], capture_output=True,
                                   text=True, timeout=self.timeout)
                return r.stdout, r.stderr, r.returncode == 0
            except Exception as exc:
                self.last_error = f"could not run the DM command locally: {exc}"
                return None
        from apexa_remote_exec import remote_run, ssh_hint
        r = remote_run(host, cmd, timeout=self.timeout)
        if r.get("ssh_failed"):
            self.last_error = f"SSH to {host} failed. {ssh_hint(host)}"
            return None
        return r.get("stdout", ""), r.get("stderr", ""), bool(r.get("success"))

    def fetch(self, run_dir=None) -> Optional[ESAF]:
        """Return the record, or None with ``last_error`` saying why."""
        self.last_error = None
        if not re.fullmatch(r"\d{1,9}", self.esaf_id):
            self.last_error = f"ESAF number must be digits, got {self.esaf_id!r}"
            return None
        host = self._host_for(run_dir)
        res = self._run(host, self.command())
        if res is None:
            return None
        out, err, ok = res
        obj = _first_json_object(out or "")
        if not ok or obj is None:
            tail = (err or out or "").strip().splitlines()[-3:]
            self.last_error = (f"dm-get-esaf --id {self.esaf_id} on {host} returned no "
                               f"record: {' | '.join(tail) or 'no output'}")
            return None
        rec = esaf_from_dm(obj, beamline=self.beamline or self.station or None)
        if rec.is_empty:
            self.last_error = f"ESAF {self.esaf_id} came back with no identity fields"
            return None
        return rec

    def search(self, query: str, *, year: Optional[int] = None, run_dir=None,
               limit: int = 10) -> Optional[List[ESAF]]:
        """ESAFs of this station matching ``query``, newest first.

        ``query`` is free text such as ``kamath_jun26`` or ``Kamath June 2026``:
        name words must each match an experimenter's name or the title, and a
        month (``jun26``, ``june 2026``) must overlap the experiment dates.
        Returns None with ``last_error`` when the listing could not be read.
        """
        import shlex
        from datetime import date
        self.last_error = None
        words, months, years = _parse_esaf_query(query)
        if not words and not months:
            self.last_error = f"nothing to search for in {query!r}"
            return None
        yrs = sorted({year} if year else (years or {date.today().year}))
        host = self._host_for(run_dir)
        rows: List[Dict[str, Any]] = []
        for y in yrs:
            args = ["dm-list-esafs", "--display-format", "json", "--display-keys",
                    "esafId,esafTitle,esafStatus,sector,experimentStartDate,"
                    "experimentEndDate,experimentUsers", "--year", str(int(y))]
            args += self._scope_args()
            res = self._run(host, self._prelude() + " ".join(shlex.quote(a) for a in args))
            if res is None:
                return None
            out, err, ok = res
            got = _json_objects(out or "")
            if not ok and not got:
                tail = (err or out or "").strip().splitlines()[-3:]
                self.last_error = (f"dm-list-esafs --year {y} on {host} failed: "
                                   f"{' | '.join(tail) or 'no output'}")
                return None
            rows += got
        recs = [esaf_from_dm(d, beamline=self.beamline or self.station or None)
                for d in rows]
        hits = [r for r in recs if _esaf_matches(r, words, months)]
        # A date that rules out every name match is worth saying out loud:
        # keep those as near misses instead of answering "nothing".
        self.near_misses = []
        if not hits and words and months:
            self.near_misses = sorted(
                (r for r in recs if _esaf_matches(r, words, set())),
                key=lambda r: r.start_date or "", reverse=True)[:max(1, int(limit))]
        hits.sort(key=lambda r: r.start_date or "", reverse=True)
        return hits[:max(1, int(limit))]

    def get(self, run_dir, explicit=None) -> Optional[ESAF]:
        return self.fetch(run_dir)


# ── naming ────────────────────────────────────────────────────────────────────
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def slug(s: Optional[str], maxlen: int = 40) -> str:
    """Filename-safe, cross-platform, never empty-after-cleaning surprises."""
    if not s:
        return ""
    out = _SAFE.sub("-", str(s).strip()).strip("-._")
    if len(out) > maxlen:
        out = out[:maxlen].rstrip("-._")
    return out


def unique_path(directory, base: str, ext: str = ".html") -> Path:
    """`base.ext`, or `base-2.ext`, … Never overwrites an existing report."""
    d = Path(directory)
    cand = d / f"{base}{ext}"
    n = 2
    while cand.exists():
        cand = d / f"{base}-{n}{ext}"
        n += 1
    return cand


def report_filename(esaf: Optional[ESAF] = None, *, sample: Optional[str] = None,
                    stage: Optional[str] = None, scans: Optional[str] = None,
                    when: Optional[datetime] = None, fallback: str = "run") -> str:
    """Build the report basename (no extension, no directory).

        123456_Ceria_calibration_000268_20261013-1540

    Only parts that are actually known appear; nothing is invented. If the ESAF
    and every hint are missing, the caller still gets a timestamped name rather
    than an exception -- a report that exists under a dull name beats no report.
    """
    when = when or datetime.now()
    parts = [slug(esaf.esaf_id if esaf else None, 16),
             slug(sample, 32), slug(stage, 24), slug(scans, 24)]
    parts = [p for p in parts if p]
    if not parts:
        parts = [slug(esaf.title if esaf else None, 32) or fallback]
    parts.append(when.strftime("%Y%m%d-%H%M"))
    return "_".join(parts)
