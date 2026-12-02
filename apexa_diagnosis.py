"""Diagnosis mode: turn a failed check into a recorded, testable investigation.

Why this exists (1-ID Rollett beamtime, Dec 2026). A LaB6 calibration passed its
ring-position gate at 0.013 px, then every integrated lineout came back flat and
APEXA's peak QC "fitted" noise with offsets equal to the window half-width. The
agent reported numbers, proposed causes, and changed parameters, but never wrote
down an expectation, never checked that the signal existed, and never ran the
cheapest test that would separate two explanations. A human debugger does those
things in order; the loop had no place to keep them.

This module supplies three pieces, each driven by recorded facts rather than by
patterns in the model's prose:

* **Triggers** — a tool result that carries a failing verdict
  (``postcondition.verdict``/``verdict`` in a fail set, ``pass_qc: false``, or a
  verifier ``status: fail``) switches the turn into diagnosis mode.
* **Contradictions** — numeric facts are registered per parameter file. If the
  calibration gate reported a ring residual of 0.013 px and a later lineout check
  of the same parameter file reports 3 px, or no signal at all, the two cannot
  both be right, and that is itself a trigger.
* **Hypothesis table** — the ``record_hypothesis`` meta-tool keeps rows of
  ``{hypothesis, test, result, status}``, with status one of confirmed /
  rejected / inconclusive / untested (the schema the diagnosis bench scores).
  The final answer gets the table appended, and a claimed cause with no confirmed,
  tested row is flagged as unverified.

Everything fails open: a malformed result or a missing capsule yields no message,
never an exception in the agent loop.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

STATUSES = ("confirmed", "rejected", "inconclusive", "untested")
_STATUS_ALIASES = {
    "ruled_out": "rejected", "ruled out": "rejected", "refuted": "rejected",
    "excluded": "rejected", "open": "untested", "pending": "untested",
    "supported": "confirmed", "unclear": "inconclusive",
}

# Verdicts that mean "the output is not what the operation promised".
FAIL_VERDICTS = frozenset({
    "FAIL", "FAILED", "LOOK", "NO_SIGNAL", "OFFSET", "UNRELIABLE", "REJECT", "REJECTED",
})
# Residual contradiction: a later per-ring offset is incompatible with the gate's
# residual when it exceeds both an absolute floor and a large ratio.
_CONTRADICTION_FLOOR_PX = 0.25
_CONTRADICTION_RATIO = 10.0
_MAX_DOC_CHARS = 6000
_MAX_WALK_DEPTH = 4

RECORD_HYPOTHESIS_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "record_hypothesis",
        "description": (
            "Record or update one row of this turn's diagnosis table: a candidate cause, "
            "the test that discriminates it, the test's observed result and its status. "
            "Use it whenever a result contradicts an expectation. Record a hypothesis "
            "BEFORE testing it (status 'untested'), then update the same row with the "
            "result. Only a row whose test was actually run, with the observed result "
            "quoted, may be 'confirmed' or 'rejected'. The table is appended to your "
            "final answer."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "hypothesis": {"type": "string",
                               "description": "The candidate cause, stated so a test can refute it."},
                "test": {"type": "string",
                         "description": "The cheapest observation that would separate this "
                                        "cause from the others (file, frame, parameter, command)."},
                "result": {"type": "string",
                           "description": "What the test actually showed, with the numbers. "
                                          "Empty until the test has been run."},
                "status": {"type": "string", "enum": list(STATUSES)},
                "expected": {"type": "string",
                             "description": "Optional: what a correct pipeline would have produced."},
            },
            "required": ["hypothesis", "status"],
        },
    },
}


def _flag(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no", "off")


def enabled() -> bool:
    """Diagnosis mode on/off. Default ON; ``APEXA_DIAGNOSIS=0`` disables it."""
    return _flag("APEXA_DIAGNOSIS")


def persist_enabled() -> bool:
    """Keep the investigation (triggers, facts, hypothesis table) across turns of a
    session, and write it to disk. ``APEXA_DIAGNOSIS_PERSIST=0`` gives per-turn tables."""
    return _flag("APEXA_DIAGNOSIS_PERSIST")


def predictions_enabled() -> bool:
    """Require each hypothesis to predict the test outcome if true and if false;
    a verdict only counts when the two predictions differ.
    ``APEXA_DIAGNOSIS_PREDICTIONS=0`` disables the requirement."""
    return _flag("APEXA_DIAGNOSIS_PREDICTIONS")


def filemap_enabled() -> bool:
    """Include the MIDAS file map (knowledge_base/diagnosis/midas_files.md) with the
    diagnosis protocol. ``APEXA_DIAGNOSIS_FILEMAP=0`` leaves it out."""
    return _flag("APEXA_DIAGNOSIS_FILEMAP")


def incidents_enabled() -> bool:
    """Include APEXA's own field-incident tables (knowledge_base/diagnosis/<technique>.md).
    The diagnosis bench is built from the same incidents, so benchmark runs set
    ``APEXA_DIAGNOSIS_INCIDENTS=0`` to keep the answers out of the agent's context."""
    return _flag("APEXA_DIAGNOSIS_INCIDENTS")


# Always-on, short form of the protocol: most debugging starts from the user
# reporting a problem, not from a failed check, so the method must be in context
# before any trigger fires. The full protocol arrives with a trigger or the first
# record_hypothesis call.
BRIEF = (
    "When a result contradicts what the operation should have produced — or the user "
    "reports one — diagnose before changing anything: state the expected result in "
    "numbers, check the signal exists at each stage upstream-first, list candidate causes "
    "cheapest-to-test first, run the test that separates them, and record each with "
    "record_hypothesis. Name a cause only when a test you ran confirmed it."
)


def brief_message() -> Dict[str, str]:
    text = BRIEF
    if predictions_enabled():
        text += (" Before each test, state what it shows if the hypothesis is true and if "
                 "it is false; a test whose two outcomes are the same discriminates nothing.")
    return {"role": "system", "content": text}


def record_hypothesis_schema() -> Dict[str, Any]:
    """The record_hypothesis schema for the current settings (prediction fields are
    offered only when predictions are required, so ablations differ in one thing)."""
    if not predictions_enabled():
        return RECORD_HYPOTHESIS_SCHEMA
    schema = json.loads(json.dumps(RECORD_HYPOTHESIS_SCHEMA))
    fn = schema["function"]
    fn["description"] += (
        " Before testing, state what the test will show if the hypothesis is true "
        "(predicted_if_true) and if it is false (predicted_if_false). A test whose two "
        "predictions are the same cannot confirm or reject anything.")
    props = fn["parameters"]["properties"]
    props["predicted_if_true"] = {
        "type": "string",
        "description": "What the test will show if this hypothesis is the cause."}
    props["predicted_if_false"] = {
        "type": "string",
        "description": "What the test will show if it is not (the competing explanation)."}
    return schema


def reasoning_effort() -> Optional[str]:
    """Reasoning effort to request while diagnosing (``APEXA_DIAGNOSIS_REASONING_EFFORT``).

    Default ``high``. ``off``/``none``/empty leaves the provider untouched. A model
    that rejects the parameter has it dropped by the provider's adaptive retry."""
    raw = os.environ.get("APEXA_DIAGNOSIS_REASONING_EFFORT", "high").strip().lower()
    if raw in ("", "0", "off", "none", "false", "no"):
        return None
    return raw


def _parse(result: Any) -> Optional[Dict[str, Any]]:
    if isinstance(result, dict):
        return result
    if not isinstance(result, str):
        return None
    text = result.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _walk(obj: Any, depth: int = 0, path: str = "") -> Iterable[Tuple[str, Dict[str, Any]]]:
    """Yield (path, dict) for every nested dict, bounded in depth and list length."""
    if depth > _MAX_WALK_DEPTH:
        return
    if isinstance(obj, dict):
        yield path, obj
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                yield from _walk(v, depth + 1, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:50]):
            if isinstance(v, (dict, list)):
                yield from _walk(v, depth + 1, f"{path}[{i}]")


def _finite(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _norm_path(p: Any) -> str:
    if not isinstance(p, str) or not p.strip():
        return ""
    try:
        return str(Path(p).expanduser().resolve(strict=False))
    except (OSError, RuntimeError):
        return p.strip()


def _technique_for(tool_name: str) -> str:
    try:
        import capsule_registry as cr
    except Exception:
        return ""
    try:
        tech = cr.technique_for_tool(tool_name) or ""
    except Exception:
        tech = ""
    if not tech and re.search(r"calibrat|integrat|lineout|ring", tool_name or ""):
        tech = "calibrate-integrate"
    return tech


# APEXA-owned incident tables, one file per technique. Kept outside the vendored
# capsules, which are synced from MIDAS and checked for drift.
_SUPPLEMENT_DIR = Path(__file__).resolve().parent / "knowledge_base" / "diagnosis"


def _diagnosis_doc(technique: str) -> str:
    if not technique:
        return ""
    doc = ""
    try:
        sup = _SUPPLEMENT_DIR / f"{technique}.md"
        if incidents_enabled() and sup.is_file():
            doc = sup.read_text(encoding="utf-8").strip()
    except OSError:
        doc = ""
    try:
        import capsule_registry as cr
        cap = (cr.diagnosis_doc(technique) or "").strip()
    except Exception:
        cap = ""
    doc = "\n\n".join(d for d in (doc, cap) if d)
    if len(doc) > _MAX_DOC_CHARS:
        doc = doc[:_MAX_DOC_CHARS].rsplit("\n", 1)[0] + "\n… (truncated; open the capsule's DIAGNOSIS.md for the rest)"
    return doc


_PROTOCOL_BASE = (
    "DIAGNOSIS MODE — a recorded check says the output is not what the operation "
    "promised. Before changing any parameter or re-running anything, work like a "
    "debugger:\n"
    "1. State the expectation: what a correct pipeline would have produced here, in numbers.\n"
    "2. Check the signal exists at each stage, upstream first: raw frame → converted/"
    "intermediate file → integrated output. A downstream fit on missing signal is noise.\n"
    "3. List candidate causes and order them cheapest-to-test first. Record each with "
    "record_hypothesis(hypothesis, test, result, status) with status 'untested' before "
    "testing it.\n"
    "4. Pick the test that separates the remaining candidates — one observation whose "
    "outcome differs between them — and run it.\n"
    "5. Update the row with the observed result and status confirmed/rejected/inconclusive.\n"
    "6. Do not say the cause is identified unless a row is 'confirmed' by a test you ran. "
    "If the budget runs out, report the table and the next discriminating test instead."
)
_PROTOCOL_PREDICTIONS = (
    "\nBefore each test, write down what it will show if the hypothesis is true and what "
    "it will show if it is false (predicted_if_true / predicted_if_false). If both "
    "predictions are the same — e.g. 'warnings appear in the log' happens whether or not "
    "they caused the symptom — the test does not discriminate: choose another. A "
    "verdict is accepted only when the observed result matches one prediction and the "
    "predictions differ."
)
PROTOCOL = _PROTOCOL_BASE   # back-compat name


def protocol_text() -> str:
    return _PROTOCOL_BASE + (_PROTOCOL_PREDICTIONS if predictions_enabled() else "")


_MAX_FILEMAP_CHARS = 12000
_CARRY_TURNS = 3


def _file_map() -> str:
    try:
        text = (_SUPPLEMENT_DIR / "midas_files.md").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if len(text) > _MAX_FILEMAP_CHARS:
        text = text[:_MAX_FILEMAP_CHARS].rsplit("\n", 1)[0] + "\n… (truncated)"
    return text


def _norm_text(s: str) -> str:
    text = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", (s or "").lower())   # keep 0.25, drop "log."
    return " ".join(re.sub(r"[^a-z0-9.]+", " ", text).split())


def _investigation_dir() -> Path:
    raw = os.environ.get("APEXA_INVESTIGATION_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".apexa" / "investigations"


class DiagnosisState:
    """Per-turn diagnosis bookkeeping. One instance per AgentRunner.run() call."""

    def __init__(self) -> None:
        self.active = False
        self.reasons: List[str] = []
        self._announced: set = set()
        self._docs_sent: set = set()
        self.hypotheses: List[Dict[str, str]] = []
        # param file -> list of (tool, quantity, value, verdict)
        self.facts: Dict[str, List[Dict[str, Any]]] = {}
        self.turns = 0
        self._last_active_turn = 0     # last turn with a trigger or a recorded row
        self._carried = False          # this turn started from an earlier turn's state
        self._path: Optional[Path] = None

    # ── persistence across turns ────────────────────────────────────────────
    def begin_turn(self) -> None:
        """Start a new user turn on the same investigation. Coaching injected in an
        earlier turn is not in the next turn's context, so it may be sent again."""
        self.turns += 1
        self._docs_sent = set()
        # Carry the table forward while the investigation is recent; an old one stays
        # on disk but stops riding along with unrelated questions.
        self._carried = bool(self.active and (self.hypotheses or self.reasons)
                             and self.turns - self._last_active_turn <= _CARRY_TURNS)

    def carryover_message(self) -> Optional[Dict[str, str]]:
        """System message restating the investigation at the start of a later turn."""
        if not self._carried:
            return None
        parts = ["INVESTIGATION SO FAR (earlier turns of this session — recorded facts, "
                 "not a summary):"]
        if self.reasons:
            parts.append("Triggers:\n" + "\n".join(f"  • {r}" for r in self.reasons[-8:]))
        table = self.table_markdown()
        if table:
            parts.append("Hypothesis table:\n" + table)
        parts.append(
            "Continue from here. Do not repeat a recorded test unless its inputs changed; "
            "a 'rejected' cause stays rejected. Work on the untested/inconclusive rows or "
            "the next discriminating test, and update rows with record_hypothesis.")
        return {"role": "system", "content": "\n\n".join(parts)}

    def save(self) -> Optional[str]:
        """Write the investigation to disk (APEXA_INVESTIGATION_DIR, default
        ~/.apexa/investigations/). Fail-open; returns the path or None."""
        if not (self.active and persist_enabled()):
            return None
        try:
            if self._path is None:
                d = _investigation_dir()
                d.mkdir(parents=True, exist_ok=True)
                self._path = d / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{id(self) % 100000}.json"
            data = {"schema_version": 1, "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "turns": self.turns, "triggers": self.reasons,
                    "hypotheses": self.hypotheses, "facts": self.facts}
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self._path)
            return str(self._path)
        except OSError:
            return None

    # ── triggers ────────────────────────────────────────────────────────────
    def observe(self, tool_name: str, arguments: Optional[Dict[str, Any]],
                result: Any) -> List[str]:
        """Inspect one tool result; return NEW trigger reasons (possibly empty)."""
        data = _parse(result)
        if data is None:
            return []
        found: List[str] = []
        top_status = str(data.get("status", "")).lower()
        if top_status == "fail":
            summary = data.get("summary") or data.get("message") or ""
            found.append(f"{tool_name} returned status 'fail'"
                         + (f": {str(summary)[:200]}" if summary else ""))
        for path, d in _walk(data):
            verdict = d.get("verdict")
            if isinstance(verdict, str) and verdict.strip().upper() in FAIL_VERDICTS:
                where = path or "result"
                msg = d.get("message") or d.get("reason") or ""
                found.append(f"{tool_name} {where}.verdict = {verdict.strip().upper()}"
                             + (f": {str(msg)[:200]}" if msg else ""))
            if d.get("pass_qc") is False:
                found.append(f"{tool_name} {path or 'result'}.pass_qc = false")
        found.extend(self._register_facts(tool_name, arguments or {}, data))
        new = [r for r in found if r not in self._announced]
        for r in new:
            self._announced.add(r)
            self.reasons.append(r)
        if new:
            self.active = True
            self._last_active_turn = self.turns
            self.save()
        return new

    def _register_facts(self, tool_name: str, arguments: Dict[str, Any],
                        data: Dict[str, Any]) -> List[str]:
        """Record residual-type facts per parameter file; return contradictions."""
        new_facts: List[Dict[str, Any]] = []
        gate = data.get("gate")
        if isinstance(gate, dict):
            pf = _norm_path(data.get("artifact_path") or data.get("refined_param_file")
                            or data.get("calibrated_parameters_file") or "")
            med = _finite(gate.get("median_px"))
            if pf and med is not None:
                new_facts.append({"param_file": pf, "tool": tool_name, "kind": "gate",
                                  "median_px": med,
                                  "verdict": str(gate.get("verdict", "")).upper()})
        for _path, d in _walk(data):
            if "median_abs_offset_px" not in d and not (
                    isinstance(d.get("verdict"), str) and "param_file" in d):
                continue
            pf = _norm_path(d.get("param_file") or arguments.get("param_file")
                            or arguments.get("parameter_file") or "")
            if not pf:
                continue
            new_facts.append({"param_file": pf, "tool": tool_name, "kind": "lineout",
                              "median_px": _finite(d.get("median_abs_offset_px")),
                              "verdict": str(d.get("verdict", "")).upper()})
        contradictions: List[str] = []
        for fact in new_facts:
            prior = self.facts.setdefault(fact["param_file"], [])
            for old in prior:
                c = self._contradiction(old, fact)
                if c:
                    contradictions.append(c)
            prior.append(fact)
        return contradictions

    @staticmethod
    def _contradiction(a: Dict[str, Any], b: Dict[str, Any]) -> str:
        if {a["kind"], b["kind"]} != {"gate", "lineout"}:
            return ""
        gate, line = (a, b) if a["kind"] == "gate" else (b, a)
        if gate["verdict"] not in ("", "PASS", "PASSED", "ACCEPT", "ACCEPTED"):
            return ""
        name = Path(gate["param_file"]).name
        g = gate["median_px"]
        if line["verdict"] in ("NO_SIGNAL", "UNRELIABLE"):
            return (f"CONTRADICTION for {name}: {gate['tool']} passed the ring-position gate "
                    f"(median residual {g:.3g} px), but {line['tool']} found "
                    f"{line['verdict']} in the integrated lineout of the same parameter file. "
                    "Both cannot be right — the geometry was fitted on signal that the "
                    "integration did not see.")
        lv = line["median_px"]
        if lv is not None and lv > max(_CONTRADICTION_FLOOR_PX, _CONTRADICTION_RATIO * g):
            return (f"CONTRADICTION for {name}: ring residual {g:.3g} px at calibration "
                    f"({gate['tool']}) vs median ring offset {lv:.3g} px after integration "
                    f"({line['tool']}).")
        return ""

    # ── messages ────────────────────────────────────────────────────────────
    def coaching_message(self, tool_name: str, new_reasons: List[str]) -> Optional[Dict[str, str]]:
        """System message for newly-raised reasons; protocol + capsule doc once each."""
        if not new_reasons:
            return None
        parts: List[str] = []
        first = "protocol" not in self._docs_sent
        if first:
            self._docs_sent.add("protocol")
            parts.append(protocol_text())
        parts.append("Triggered by:\n" + "\n".join(f"  • {r}" for r in new_reasons))
        tech = _technique_for(tool_name)
        if tech and tech not in self._docs_sent:
            doc = _diagnosis_doc(tech)
            if doc:
                self._docs_sent.add(tech)
                parts.append(f"=== {tech} · DIAGNOSIS (MIDAS handbook) ===\n{doc}")
        if filemap_enabled() and "filemap" not in self._docs_sent:
            fm = _file_map()
            if fm:
                self._docs_sent.add("filemap")
                parts.append("=== MIDAS files: what each one contains ===\n" + fm)
        if not first:
            parts.append("Add or update rows with record_hypothesis.")
        return {"role": "system", "content": "\n\n".join(parts)}

    # ── hypothesis table ────────────────────────────────────────────────────
    def protocol_on_first_record(self) -> Optional[Dict[str, str]]:
        """The model started a diagnosis on its own (no trigger fired this turn):
        give it the full protocol once."""
        if "protocol" in self._docs_sent:
            return None
        return self.coaching_message("record_hypothesis",
                                     ["diagnosis started by the agent (record_hypothesis)"])

    def record(self, arguments: Optional[Dict[str, Any]]) -> str:
        args = arguments or {}
        hyp = str(args.get("hypothesis", "")).strip()
        if not hyp:
            return json.dumps({"status": "error", "error": "hypothesis is required"})
        raw = str(args.get("status", "untested")).strip().lower()
        status = _STATUS_ALIASES.get(raw, raw)
        if status not in STATUSES:
            return json.dumps({"status": "error",
                               "error": f"status must be one of {', '.join(STATUSES)}"})
        test = str(args.get("test", "") or "").strip()
        result = str(args.get("result", "") or "").strip()
        expected = str(args.get("expected", "") or "").strip()
        pred_t = str(args.get("predicted_if_true", "") or "").strip()
        pred_f = str(args.get("predicted_if_false", "") or "").strip()
        row = None
        key = hyp.lower()
        for existing in self.hypotheses:
            if existing["hypothesis"].lower() == key:
                row = existing
                break
        note = ""
        has_test = bool(test or (row and row["test"]))
        has_result = bool(result or (row and row["result"]))
        if status in ("confirmed", "rejected") and not (has_test and has_result):
            # A verdict without an observed test result is a guess; keep the row
            # honest instead of refusing it.
            note = (f"Recorded as 'inconclusive': '{status}' needs both the test and its "
                    "observed result.")
            status = "inconclusive"
        if predictions_enabled() and status in ("confirmed", "rejected"):
            pt = pred_t or (row or {}).get("predicted_if_true", "")
            pf = pred_f or (row or {}).get("predicted_if_false", "")
            if not (pt and pf):
                note = (f"Recorded as 'inconclusive': '{status}' needs predicted_if_true and "
                        "predicted_if_false, stated before the test.")
                status = "inconclusive"
            elif _norm_text(pt) == _norm_text(pf):
                note = (f"Recorded as 'inconclusive': the test predicts the same outcome "
                        "whether or not the hypothesis is true, so it cannot discriminate. "
                        "Choose a test whose outcomes differ.")
                status = "inconclusive"
        if row is None:
            row = {"hypothesis": hyp, "test": "", "result": "", "status": "untested",
                   "expected": ""}
            self.hypotheses.append(row)
        if pred_t:
            row["predicted_if_true"] = pred_t
        if pred_f:
            row["predicted_if_false"] = pred_f
        row["status"] = status
        if test:
            row["test"] = test
        if result:
            row["result"] = result
        if expected:
            row["expected"] = expected
        self.active = True
        self._last_active_turn = self.turns
        out = {"status": "recorded", "row": self.hypotheses.index(row) + 1,
               "table": self.hypotheses}
        if note:
            out["note"] = note
        self.save()
        return json.dumps(out)

    def confirmed_rows(self) -> List[Dict[str, str]]:
        return [h for h in self.hypotheses
                if h["status"] == "confirmed" and h["test"] and h["result"]]

    def table_markdown(self) -> str:
        if not self.hypotheses:
            return ""
        def cell(s: str) -> str:
            return (s or "—").replace("|", "\\|").replace("\n", " ")
        preds = any(h.get("predicted_if_true") or h.get("predicted_if_false")
                    for h in self.hypotheses)
        if preds:
            lines = ["| # | Hypothesis | Test | If true | If false | Result | Status |",
                     "|---|---|---|---|---|---|---|"]
        else:
            lines = ["| # | Hypothesis | Test | Result | Status |",
                     "|---|---|---|---|---|"]
        for i, h in enumerate(self.hypotheses, 1):
            mid = (f" {cell(h.get('predicted_if_true', ''))} | "
                   f"{cell(h.get('predicted_if_false', ''))} |") if preds else ""
            lines.append(f"| {i} | {cell(h['hypothesis'])} | {cell(h['test'])} |{mid} "
                         f"{cell(h['result'])} | {h['status']} |")
        return "\n".join(lines)

    _CLAIM_RE = re.compile(
        r"\b(root[- ]cause|the cause (is|was)|caused by|is due to|was due to|"
        r"identified the (cause|problem)|the (problem|issue) (is|was))\b", re.I)

    def annotate_final(self, text: str) -> str:
        """Append the diagnosis record to a final answer when diagnosis was active."""
        if not self.active or self._last_active_turn != self.turns:
            return text   # no diagnosis work this turn
        parts = [text.rstrip()]
        table = self.table_markdown()
        if self.reasons:
            parts.append("**Diagnosis triggers (recorded checks):**\n"
                         + "\n".join(f"- {r}" for r in self.reasons[:8]))
        if table:
            parts.append("**Hypotheses tested this turn:**\n" + table)
        else:
            parts.append("⚠ No hypothesis was recorded or tested for the failed check above.")
        if self._CLAIM_RE.search(text or "") and not self.confirmed_rows():
            parts.append("⚠ Unverified: the answer names a cause, but no hypothesis was "
                         "confirmed by a test that was run this turn.")
        return "\n\n".join(parts)
