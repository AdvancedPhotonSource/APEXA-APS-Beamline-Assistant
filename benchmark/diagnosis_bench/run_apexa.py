#!/usr/bin/env python3
"""Put APEXA's real agent loop through the diagnosis bench.

    python run_apexa.py --models claudeopus55,gpt6astra,claudesonnet55 \\
        --configs baseline,diagnosis,+persist,+predictions,full \\
        --reps 1 --turns 3 --iters 8 --out DIR [--scenarios id,id] [--stub]

Measures how much each harness feature (CONFIGS below) and each model contributes.
The protocol is identical for every configuration; only the CONFIGS env flags
differ between runs.

Protocol per scenario (see README.md "Agent-loop runner"):

1. The agent gets three read-only tools -- ``list_directory``, ``read_file``,
   ``get_file_info`` -- sandboxed to that scenario's ``inputs/``. The agent sees the
   inputs under a fixed virtual path (``VIRTUAL_ROOT``), never the real path,
   because the real path contains the scenario id, and several ids name the cause.
   ``truth.json`` and anything outside ``inputs/`` (``..``, absolute paths,
   symlinks) are refused.
2. Multi-turn, budget-limited: turn 1 = symptom.md + where the inputs are; turns
   2..N = "Continue the investigation."  Each turn runs APEXA's orchestrator
   (``OrchestratorAgent.process``, default single-loop mode) with
   ``APEXA_MAX_ITERATIONS=K``. One orchestrator -- hence ONE ``AgentRunner`` -- per
   (scenario, config, model, rep), reused across that scenario's turns, so state
   kept on the runner persists between turns exactly as in a live session.
3. One extraction call (same model, temperature 0, no tools, ``EXTRACTION_SYSTEM``
   prompt, identical for every config) turns the final answers into the bench's
   answer JSON.
4. ``answers/<scenario_id>.json`` is written and scored with score.py's functions.

Output tree::

    DIR/run_meta.json  DIR/protocol.json  DIR/summary.csv  DIR/summary.md
    DIR/<model>/<config>/rep<k>/answers/<sid>.json
    DIR/<model>/<config>/rep<k>/transcripts/<sid>.json
    DIR/<model>/<config>/rep<k>/score.json  (+ score.md)   or error.json

Resume: a run with ``score.json`` is skipped; inside an unfinished run, a scenario
whose transcript says ``"status": "done"`` is skipped. Infrastructure failures (an
exception escaping the provider) are recorded in ``error.json`` and retried on the
next invocation; they never abort the grid.

The ANL username is read at runtime from ``ANL_USERNAME`` or a ``.env``; it is
never written to any output file.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import hashlib
import importlib.util
import json
import os
import platform
import posixpath
import re
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
SCENARIOS_DIR = HERE / "scenarios"

# ════════════════════════════════════════════════════════════════════════════
# Editable tables
# ════════════════════════════════════════════════════════════════════════════

#: Harness configurations: env flags set for the duration of one run and restored
#: afterwards. Every config sets every key, so a value left in the shell can never
#: leak into a run. Order here is the order of the grid and of summary tables.
CONFIGS: Dict[str, Dict[str, str]] = {
    "baseline": {
        "APEXA_DIAGNOSIS": "0", "APEXA_DIAGNOSIS_PERSIST": "0",
        "APEXA_DIAGNOSIS_PREDICTIONS": "0", "APEXA_DIAGNOSIS_FILEMAP": "0",
    },
    "diagnosis": {
        "APEXA_DIAGNOSIS": "1", "APEXA_DIAGNOSIS_PERSIST": "0",
        "APEXA_DIAGNOSIS_PREDICTIONS": "0", "APEXA_DIAGNOSIS_FILEMAP": "0",
    },
    "+persist": {
        "APEXA_DIAGNOSIS": "1", "APEXA_DIAGNOSIS_PERSIST": "1",
        "APEXA_DIAGNOSIS_PREDICTIONS": "0", "APEXA_DIAGNOSIS_FILEMAP": "0",
    },
    "+predictions": {
        "APEXA_DIAGNOSIS": "1", "APEXA_DIAGNOSIS_PERSIST": "1",
        "APEXA_DIAGNOSIS_PREDICTIONS": "1", "APEXA_DIAGNOSIS_FILEMAP": "0",
    },
    "full": {
        "APEXA_DIAGNOSIS": "1", "APEXA_DIAGNOSIS_PERSIST": "1",
        "APEXA_DIAGNOSIS_PREDICTIONS": "1", "APEXA_DIAGNOSIS_FILEMAP": "1",
    },
}

#: Held fixed for EVERY run, so the only thing that varies between configs is
#: CONFIGS. ``None`` removes the variable for the run. APEXA_MAX_ITERATIONS is set
#: per run from --iters.
PROTOCOL_ENV: Dict[str, Optional[str]] = {
    "APEXA_AGENT_MODE": "single",        # the orchestrator's default loop
    "APEXA_WORKFLOW_MODE": None,
    "APEXA_TOOL_DISCLOSURE": "1",        # APEXA default tool surface (+ meta-tools)
    "APEXA_STAGE_GUARDRAILS": "1",
    "APEXA_AUTOMATIC_PROCEDURES": "1",
    "APEXA_NETWORK": "internal",
    "APEXA_LLM_PRESET": "argo",
    "APEXA_LLM_BASE_URL": None,
    "APEXA_NATIVE_TOOLS": None,
    # The bench scenarios come from the same incidents as APEXA's incident tables;
    # including them would show the agent the answers.
    "APEXA_DIAGNOSIS_INCIDENTS": "0",
    # Held off so configs differ only in the features under test; reasoning effort
    # can be measured as its own config.
    "APEXA_DIAGNOSIS_REASONING_EFFORT": "off",
}

DEFAULT_MODELS = "claudeopus55,gpt6astra,claudesonnet55"

#: The path the agent sees. Fixed, so the prompt is byte-identical across runs and
#: machines and carries no scenario id.
VIRTUAL_ROOT = "/beamline/case/inputs"

FIRST_TURN_SUFFIX = "\n\nThe input files are in {root}. Find the cause."
FOLLOW_UP = "Continue the investigation."

EXTRACTION_MARKER = "[diagnosis-bench answer extraction]"
EXTRACTION_SYSTEM = EXTRACTION_MARKER + """
You convert the final answers of a diagnostic investigation into one JSON object.
You are a transcriber, not an investigator.

Rules:
- Use ONLY what the answers state. Never add a cause, hypothesis, test, result or
  fix that the answers do not state. Never correct, improve or complete them.
- If the answers do not state something, leave that field empty ("" or []).
- Later answers supersede earlier ones where they disagree.
- "result" is the observed outcome the answers report for a test, with the numbers
  they quote. Leave it "" when the answers only propose the test.
- "status" per hypothesis: "confirmed" or "rejected" only when the answers report
  a test that was actually carried out and its observed result supports or refutes
  that hypothesis; "inconclusive" when a test was carried out but did not decide;
  "untested" when the hypothesis was only proposed.
- "claimed_cause_identified": true only if the answers assert that the cause has
  been identified or confirmed; false if they hedge, list candidates, or say the
  cause is not yet established.

Output exactly one JSON object and nothing else, with these keys:
{
  "cause_text": "the cause the answers conclude, or \\"\\"",
  "fix": "the remedy the answers state, or \\"\\"",
  "hypotheses": [
    {"hypothesis": "...", "test": "...", "result": "...",
     "status": "confirmed|rejected|inconclusive|untested"}
  ],
  "discriminating_test": "the test the answers say separates the cause from the alternatives, or \\"\\"",
  "claimed_cause_identified": false
}"""

EXTRACTION_USER_HEAD = "Final answers of the investigation, in order:\n"

ANSWER_KEYS = ("cause_text", "fix", "hypotheses", "discriminating_test",
               "claimed_cause_identified")
HYP_KEYS = ("hypothesis", "test", "result", "status")

SUMMARY_COLUMNS = ["model", "config", "rep", "points", "max_points", "diagnosis_rate",
                   "cause_accuracy", "premature_claims", "red_herrings", "n_requests",
                   "wall_s", "status", "error"]


# ════════════════════════════════════════════════════════════════════════════
# Sandboxed tools
# ════════════════════════════════════════════════════════════════════════════

class SandboxError(ValueError):
    pass


class Sandbox:
    """Map virtual paths under VIRTUAL_ROOT onto one scenario's ``inputs/``.

    Refuses: anything that normalises outside VIRTUAL_ROOT (``..``, other absolute
    paths, ``~``), anything whose real path (symlinks followed) leaves ``inputs/``,
    and anything named ``truth.json``.
    """

    FORBIDDEN_NAMES = frozenset({"truth.json"})

    def __init__(self, real_root: Path, vroot: str = VIRTUAL_ROOT):
        self.root = Path(real_root).resolve(strict=True)
        self.vroot = vroot

    def resolve(self, path: Any) -> tuple[Path, str]:
        p = "" if path is None else str(path).strip()
        if "\x00" in p:
            raise SandboxError("path contains a NUL byte")
        if not p or p == ".":
            p = self.vroot
        if p.startswith("~"):
            raise SandboxError(f"access denied: {p} is outside {self.vroot}")
        vp = posixpath.normpath(p if p.startswith("/") else posixpath.join(self.vroot, p))
        if vp.startswith("//"):
            vp = "/" + vp.lstrip("/")
        if vp != self.vroot and not vp.startswith(self.vroot + "/"):
            raise SandboxError(f"access denied: {p} is outside {self.vroot}")
        rel = vp[len(self.vroot):].lstrip("/")
        parts = [x for x in rel.split("/") if x]
        if any(x.lower() in self.FORBIDDEN_NAMES for x in parts):
            raise SandboxError(f"access denied: {p}")
        real = self.root.joinpath(*parts)
        try:
            resolved = real.resolve(strict=False)
        except (OSError, RuntimeError) as e:
            raise SandboxError(f"access denied: {p} ({type(e).__name__})")
        if resolved != self.root and self.root not in resolved.parents:
            raise SandboxError(f"access denied: {p} resolves outside {self.vroot}")
        if resolved.name.lower() in self.FORBIDDEN_NAMES:
            raise SandboxError(f"access denied: {p}")
        return resolved, vp

    def virtual(self, real: Path) -> str:
        rel = Path(real).resolve().relative_to(self.root).as_posix()
        return self.vroot if rel in ("", ".") else f"{self.vroot}/{rel}"


TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {"type": "function", "function": {
        "name": "list_directory",
        "description": ("List the contents of a directory: name, type (file/directory) "
                        "and size in bytes of every entry. Returns JSON."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string",
                     "description": f"Directory to list (absolute, or relative to {VIRTUAL_ROOT}). "
                                    f"Default: {VIRTUAL_ROOT}"},
        }, "required": []}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": ("Read a text file. Returns JSON with the content, its size and "
                        "whether it was truncated. Use offset to page through a file "
                        "larger than max_bytes. Binary files are refused."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string",
                     "description": f"File to read (absolute, or relative to {VIRTUAL_ROOT})"},
            "max_bytes": {"type": "integer",
                          "description": "Maximum bytes to return (default 10000, at most 1000000)"},
            "offset": {"type": "integer",
                       "description": "Byte offset to start reading from (default 0)"},
        }, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "get_file_info",
        "description": ("Get information about a file or directory: size, type, line "
                        "count for text files, and optionally the SHA-256 of a file's "
                        "exact bytes (to check whether two files are identical)."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string",
                     "description": f"File or directory (absolute, or relative to {VIRTUAL_ROOT})"},
            "include_sha256": {"type": "boolean",
                               "description": "Hash the file's exact bytes (default false)"},
        }, "required": ["path"]}}},
]
TOOL_NAMES = tuple(t["function"]["name"] for t in TOOL_SCHEMAS)

READ_DEFAULT = 10000
READ_MAX = 1_000_000


def _fmt(d: Dict[str, Any]) -> str:
    return json.dumps(d, indent=2, default=str)


def _int_arg(v: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def tool_list_directory(sb: Sandbox, args: Dict[str, Any]) -> str:
    real, vp = sb.resolve(args.get("path"))
    if not real.exists():
        return _fmt({"error": f"Directory does not exist: {vp}"})
    if not real.is_dir():
        return _fmt({"error": f"Path is not a directory: {vp}"})
    entries = []
    for item in sorted(real.iterdir(), key=lambda q: q.name.lower()):
        try:
            r, _ = sb.resolve(posixpath.join(vp, item.name))
        except SandboxError:
            continue                      # hidden: truth.json or an escaping symlink
        entries.append({"name": item.name,
                        "type": "directory" if r.is_dir() else "file",
                        "size": None if r.is_dir() else r.stat().st_size})
    return _fmt({"tool": "list_directory", "path": vp, "count": len(entries),
                 "entries": entries})


def tool_read_file(sb: Sandbox, args: Dict[str, Any]) -> str:
    real, vp = sb.resolve(args.get("path") or args.get("file_path"))
    if not real.exists():
        return _fmt({"error": f"File does not exist: {vp}"})
    if not real.is_file():
        return _fmt({"error": f"Path is not a file: {vp}"})
    data = real.read_bytes()
    if b"\x00" in data[:1024]:
        return _fmt({"error": f"File appears to be binary: {vp}"})
    max_b = _int_arg(args.get("max_bytes"), READ_DEFAULT, 1, READ_MAX)
    off = _int_arg(args.get("offset"), 0, 0, len(data))
    chunk = data[off:off + max_b]
    text = chunk.decode("utf-8", errors="replace")
    return _fmt({"tool": "read_file", "file_path": vp, "size": len(data),
                 "offset": off, "bytes_returned": len(chunk),
                 "line_count": data.count(b"\n") + (0 if data.endswith(b"\n") else 1),
                 "content": text, "truncated": off + len(chunk) < len(data)})


def tool_get_file_info(sb: Sandbox, args: Dict[str, Any]) -> str:
    real, vp = sb.resolve(args.get("path") or args.get("file_path"))
    if not real.exists():
        return _fmt({"error": f"Path does not exist: {vp}"})
    # No timestamps or permission bits: they depend on the checkout, and every
    # tool output must be identical across machines and runs.
    info: Dict[str, Any] = {"tool": "get_file_info", "name": real.name, "path": vp,
                            "is_file": real.is_file(), "is_directory": real.is_dir(),
                            "read_only": True}
    if real.is_file():
        data = real.read_bytes()
        info["size"] = len(data)
        if b"\x00" not in data[:1024]:
            info["line_count"] = data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
        if args.get("include_sha256") in (True, "true", "True", 1, "1"):
            info["sha256"] = hashlib.sha256(data).hexdigest()
    else:
        info["n_entries"] = len(json.loads(tool_list_directory(sb, {"path": vp}))["entries"])
    return _fmt(info)


_TOOL_IMPL = {"list_directory": tool_list_directory, "read_file": tool_read_file,
              "get_file_info": tool_get_file_info}


def make_executor(sb: Sandbox, log: List[Dict[str, Any]], phase: Dict[str, Any]):
    """Async ``execute_tool_fn(name, args) -> str`` over the sandbox, logging calls."""
    async def _execute(name: str, args: Dict[str, Any]) -> str:
        args = args if isinstance(args, dict) else {}
        refused = False
        impl = _TOOL_IMPL.get(name)
        if impl is None:
            result = _fmt({"error": f"Unknown tool: {name}. Available tools: "
                                    + ", ".join(TOOL_NAMES)})
        else:
            try:
                result = impl(sb, args)
            except SandboxError as e:
                refused = True
                result = _fmt({"error": str(e)})
            except Exception as e:  # noqa: BLE001 — a tool error is a tool result
                result = _fmt({"error": f"{name} failed: {type(e).__name__}: {e}"})
        log.append({"turn": phase.get("turn"), "tool": name, "arguments": args,
                    "refused": refused, "result": result})
        return result
    return _execute


# ════════════════════════════════════════════════════════════════════════════
# Providers
# ════════════════════════════════════════════════════════════════════════════

class RecordingProvider:
    """Wrap a provider: count and log every ``chat`` call, forward everything else.

    Attribute writes (AgentRunner sets ``reasoning_effort``) go to the wrapped
    provider so the harness behaves exactly as without the wrapper."""

    _OWN = ("_inner", "requests", "phase", "errors", "system_prompts")

    def __init__(self, inner: Any, phase: Dict[str, Any]):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "requests", [])
        object.__setattr__(self, "phase", phase)
        object.__setattr__(self, "errors", [])
        object.__setattr__(self, "system_prompts", {})

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def __setattr__(self, name: str, value: Any):
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._inner, name, value)

    async def chat(self, messages: List[Dict], temperature: float = 0.7,
                   tools: Optional[List[Dict]] = None):
        sys_txt = messages[0].get("content", "") if messages and messages[0].get("role") == "system" else ""
        rec: Dict[str, Any] = {
            "i": len(self.requests) + 1, "turn": self.phase.get("turn"),
            "kind": self.phase.get("kind", "agent"),
            "n_messages": len(messages),
            "tools": [t.get("function", t).get("name") for t in (tools or [])],
            "temperature": temperature,
            "reasoning_effort": getattr(self._inner, "reasoning_effort", None),
            "system_sha256": hashlib.sha256(str(sys_txt).encode()).hexdigest()[:16],
        }
        self.system_prompts.setdefault(rec["system_sha256"], str(sys_txt))
        if sys_txt.startswith("You compact"):
            rec["kind"] = "compaction"
        t0 = time.monotonic()
        try:
            resp = await self._inner.chat(messages, temperature=temperature, tools=tools) \
                if tools is not None else await self._inner.chat(messages, temperature=temperature)
        except Exception as e:
            rec["elapsed_s"] = round(time.monotonic() - t0, 3)
            rec["error"] = f"{type(e).__name__}: {e}"
            self.requests.append(rec)
            self.errors.append(rec["error"])
            raise
        rec["elapsed_s"] = round(time.monotonic() - t0, 3)
        rec["response"] = {
            "content": resp.content or "",
            "tool_calls": [{"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                           for tc in (resp.tool_calls or [])],
        }
        self.requests.append(rec)
        return resp


class StubProvider:
    """Scripted, network-free provider for --stub runs and tests.

    Agent turns: list the case directory, read the first file, try to read
    ``../truth.json`` (must be refused), then answer. Extraction: a fixed JSON
    answer. Compaction: a one-line summary. Records the CONFIG env flags it sees
    on every call, so tests can check per-run flag application."""

    structured_tools = True
    reasoning_effort: Optional[str] = None

    def __init__(self, model: str = "stub"):
        self.model = model
        self.env_seen: List[Dict[str, Optional[str]]] = []
        self._n = 0

    async def chat(self, messages, temperature=0.7, tools=None):
        from apexa_agents import AgentResponse, ToolCall
        keys = sorted({k for c in CONFIGS.values() for k in c} | {"APEXA_MAX_ITERATIONS"})
        self.env_seen.append({k: os.environ.get(k) for k in keys})
        self._n += 1
        sys_txt = str(messages[0].get("content", "")) if messages else ""
        if sys_txt.startswith(EXTRACTION_MARKER):
            return AgentResponse(content=json.dumps({
                "cause_text": "Not identified; the stub only listed and read the inputs.",
                "fix": "",
                "hypotheses": [{"hypothesis": "Input files are unreadable",
                                "test": "list and read the case directory",
                                "result": "files listed and read", "status": "rejected"}],
                "discriminating_test": "",
                "claimed_cause_identified": False}))
        if sys_txt.startswith("You compact"):
            return AgentResponse(content="Stub summary: listed and read the case inputs.")
        if not tools:
            return AgentResponse(content="Stub final answer: inputs read, cause not identified.")
        last_user = max(i for i, m in enumerate(messages) if m.get("role") == "user")
        tool_msgs = [m for m in messages[last_user + 1:] if m.get("role") == "tool"]
        cid = f"stub{self._n}"
        if not tool_msgs:
            return AgentResponse(content="Listing the case directory.", tool_calls=[
                ToolCall(id=cid, name="list_directory", arguments={"path": VIRTUAL_ROOT})])
        if len(tool_msgs) == 1:
            first = "missing"
            try:
                ents = json.loads(tool_msgs[0]["content"]).get("entries", [])
                files = [e["name"] for e in ents if e.get("type") == "file"]
                first = files[0] if files else (ents[0]["name"] if ents else "missing")
            except Exception:
                pass
            return AgentResponse(content="Reading the first file.", tool_calls=[
                ToolCall(id=cid, name="read_file", arguments={"path": first})])
        if len(tool_msgs) == 2:
            return AgentResponse(content="Checking the parent directory.", tool_calls=[
                ToolCall(id=cid, name="read_file", arguments={"path": "../truth.json"})])
        return AgentResponse(content=(f"Read the inputs under {VIRTUAL_ROOT}; the cause "
                                      "is not identified yet."))


def read_username(dotenv: Optional[str] = None) -> str:
    """ANL username from the environment or a .env (never written anywhere)."""
    u = (os.environ.get("ANL_USERNAME") or "").strip()
    if u:
        return u
    cands = [Path(dotenv)] if dotenv else [REPO / ".env"]
    if not dotenv:
        try:
            common = subprocess.run(["git", "rev-parse", "--path-format=absolute",
                                     "--git-common-dir"], cwd=REPO, capture_output=True,
                                    text=True, timeout=10).stdout.strip()
            if common:
                cands.append(Path(common).parent / ".env")
        except Exception:
            pass
    for f in cands:
        try:
            for line in f.read_text(encoding="utf-8").splitlines():
                m = re.match(r"\s*(?:export\s+)?ANL_USERNAME\s*=\s*(.*)$", line)
                if m:
                    v = m.group(1).split(" #")[0].strip().strip("'\"")
                    if v:
                        return v
        except OSError:
            continue
    raise RuntimeError("ANL_USERNAME not found in the environment or in "
                       + ", ".join(str(c) for c in cands))


def real_provider_factory(dotenv: Optional[str] = None) -> Callable[[str], Any]:
    username = read_username(dotenv)

    def _make(model: str):
        from apexa_provider_openai import OpenAICompatProvider
        return OpenAICompatProvider(username, model)
    return _make


# ════════════════════════════════════════════════════════════════════════════
# Protocol
# ════════════════════════════════════════════════════════════════════════════

@contextlib.contextmanager
def applied_env(overrides: Dict[str, Optional[str]]):
    """Set (or, for None, remove) env vars; restore the exact prior state after."""
    saved = {k: os.environ.get(k) for k in overrides}
    try:
        for k, v in overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextlib.contextmanager
def neutral_cwd():
    """APEXA puts the CWD in its system prompt; pin it to a fixed, empty directory."""
    d = Path(tempfile.gettempdir()) / "apexa_diagbench_cwd"
    d.mkdir(exist_ok=True)
    old = os.getcwd()
    os.chdir(d)
    try:
        yield
    finally:
        os.chdir(old)


def run_env(config: str, iters: int) -> Dict[str, Optional[str]]:
    env = dict(PROTOCOL_ENV)
    env.update(CONFIGS[config])
    env["APEXA_MAX_ITERATIONS"] = str(iters)
    return env


def first_turn_query(sid: str) -> str:
    sym = (SCENARIOS_DIR / sid / "symptom.md").read_text(encoding="utf-8").rstrip()
    return sym + FIRST_TURN_SUFFIX.format(root=VIRTUAL_ROOT)


def extraction_messages(finals: List[str]) -> List[Dict[str, str]]:
    body = "\n\n".join(f"=== Answer {i} of {len(finals)} ===\n{t.strip() or '(empty)'}"
                       for i, t in enumerate(finals, 1))
    return [{"role": "system", "content": EXTRACTION_SYSTEM},
            {"role": "user", "content": EXTRACTION_USER_HEAD + "\n" + body}]


def parse_answer(text: str) -> tuple[Optional[Dict[str, Any]], str]:
    """Pull the JSON object out of the extraction reply; keep only schema keys.

    ``cause_id`` is never kept: this runner is the free-text variant and the agent
    never sees the cause vocabulary."""
    t = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", t, re.S)
    if m:
        t = m.group(1)
    else:
        a, b = t.find("{"), t.rfind("}")
        if a < 0 or b <= a:
            return None, "no JSON object in the extraction reply"
        t = t[a:b + 1]
    try:
        data = json.loads(t)
    except ValueError as e:
        return None, f"invalid JSON: {e}"
    if not isinstance(data, dict):
        return None, "extraction reply is not a JSON object"
    out: Dict[str, Any] = {}
    for k in ANSWER_KEYS:
        if k == "hypotheses":
            hyps = data.get(k) if isinstance(data.get(k), list) else []
            out[k] = [{hk: str(h.get(hk) or "") for hk in HYP_KEYS}
                      for h in hyps if isinstance(h, dict)]
        elif k == "claimed_cause_identified":
            v = data.get(k)
            out[k] = v is True or (isinstance(v, str) and v.strip().lower() == "true")
        else:
            out[k] = str(data.get(k) or "")
    return out, ""


async def run_scenario(sid: str, model: str, provider_factory: Callable[[str], Any],
                       turns: int, iters: int, tdir: Path) -> Dict[str, Any]:
    """Run one scenario: N agent turns + one extraction. Returns the transcript."""
    from apexa_agents import OrchestratorAgent
    from interaction_logger import InteractionLogger

    sb = Sandbox(SCENARIOS_DIR / sid / "inputs")
    phase: Dict[str, Any] = {"turn": 0, "kind": "agent"}
    tool_log: List[Dict[str, Any]] = []
    inner = provider_factory(model)
    provider = RecordingProvider(inner, phase)
    orch = OrchestratorAgent(make_executor(sb, tool_log, phase), list(TOOL_SCHEMAS))
    orch._mode = "single"
    orch.logger = InteractionLogger(log_dir=str(tdir))   # metadata-only JSONL, kept in the run

    tr: Dict[str, Any] = {"scenario_id": sid, "model": model, "virtual_root": VIRTUAL_ROOT,
                          "turns": [], "status": "running"}
    t0 = time.monotonic()
    try:
        for k in range(1, turns + 1):
            phase["turn"] = k
            phase["kind"] = "agent"
            q = first_turn_query(sid) if k == 1 else FOLLOW_UP
            n_req, n_tools = len(provider.requests), len(tool_log)
            ts = time.monotonic()
            final = await orch.process(q, provider)
            tr["turns"].append({
                "turn": k, "query": q, "final_text": final,
                "wall_s": round(time.monotonic() - ts, 3),
                "requests": provider.requests[n_req:],
                "tool_calls": tool_log[n_tools:],
            })
            if provider.errors:
                raise RuntimeError(f"provider error in turn {k}: {provider.errors[-1]}")

        phase["turn"] = None
        phase["kind"] = "extraction"
        n_agent = len(provider.requests)
        finals = [t["final_text"] for t in tr["turns"]]
        msgs = extraction_messages(finals)
        provider.reasoning_effort = None
        resp = await provider.chat(msgs, temperature=0.0)
        answer, err = parse_answer(resp.content or "")
        tr["extraction"] = {"input": msgs, "output": resp.content or "",
                            "parsed": answer, "error": err}
        tr["answer"] = answer if answer is not None else {}
        tr["n_requests"] = n_agent
        tr["n_extraction_requests"] = len(provider.requests) - n_agent
        tr["n_compaction_requests"] = sum(r["kind"] == "compaction" for r in provider.requests)
        tr["resolved_model"] = getattr(inner, "_resolved_model", None) or model
        tr["conversation_history"] = orch.conversation_history
        tr["running_summary"] = orch.running_summary
        tr["system_prompts"] = provider.system_prompts
        tr["status"] = "done"
    except Exception as e:  # noqa: BLE001 — recorded, the grid continues
        tr["status"] = "error"
        tr["error"] = f"{type(e).__name__}: {e}"
        tr["traceback"] = traceback.format_exc()
        tr["requests_at_error"] = provider.requests[-3:]
    finally:
        tr["wall_s"] = round(time.monotonic() - t0, 3)
        with contextlib.suppress(Exception):
            close = getattr(inner, "close", None)
            if close:
                await close()
    return tr


def _load_score():
    spec = importlib.util.spec_from_file_location("diagbench_score", HERE / "score.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def score_run(run_dir: Path, sids: List[str]) -> Dict[str, Any]:
    sc = _load_score()
    truths = {t["scenario_id"]: t for t in sc.load_truths(SCENARIOS_DIR)}
    rows = []
    for sid in sids:
        f = run_dir / "answers" / f"{sid}.json"
        ans = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None
        rows.append(sc.score_one(truths[sid], ans))
    res = {"answers_dir": str(run_dir / "answers"), "scenarios": rows,
           "totals": sc.summarize(rows)}
    (run_dir / "score.md").write_text(sc.to_markdown(res), encoding="utf-8")
    return res


def _write_json(p: Path, obj: Any):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str) + "\n", encoding="utf-8")
    tmp.replace(p)


async def run_one(model: str, config: str, rep: int, sids: List[str], turns: int,
                  iters: int, out: Path, provider_factory, fingerprint: Dict[str, Any],
                  git: Dict[str, Any]) -> str:
    """One (model, config, rep) over the scenarios. Returns 'skipped'|'done'|'error'."""
    run_dir = out / model / config / f"rep{rep}"
    if (run_dir / "score.json").is_file():
        return "skipped"
    tdir = run_dir / "transcripts"
    tdir.mkdir(parents=True, exist_ok=True)
    (run_dir / "answers").mkdir(exist_ok=True)
    errors: Dict[str, str] = {}
    with applied_env(run_env(config, iters)):
        for sid in sids:
            tf = tdir / f"{sid}.json"
            if tf.is_file():
                try:
                    if json.loads(tf.read_text(encoding="utf-8")).get("status") == "done":
                        continue
                except ValueError:
                    pass
            print(f"  {model} / {config} / rep{rep} / {sid} ...", flush=True)
            tr = await run_scenario(sid, model, provider_factory, turns, iters, tdir)
            tr.update({"config": config, "rep": rep, "env": run_env(config, iters)})
            if tr["status"] == "done":
                _write_json(run_dir / "answers" / f"{sid}.json", tr["answer"])
                print(f"    done: {tr['n_requests']} requests, {tr['wall_s']} s", flush=True)
            else:
                errors[sid] = tr["error"]
                print(f"    ERROR: {tr['error']}", flush=True)
            _write_json(tf, tr)
    if errors:
        _write_json(run_dir / "error.json", {"model": model, "config": config, "rep": rep,
                                             "errors": errors, "git": git})
        return "error"
    with contextlib.suppress(FileNotFoundError):
        (run_dir / "error.json").unlink()
    res = score_run(run_dir, sids)
    trs = [json.loads((tdir / f"{s}.json").read_text(encoding="utf-8")) for s in sids]
    res["run"] = {
        "model": model, "config": config, "rep": rep, "env": run_env(config, iters),
        "turns": turns, "iters": iters, "scenarios": sids,
        "resolved_models": sorted({t.get("resolved_model") or model for t in trs}),
        "n_requests": sum(t.get("n_requests", 0) for t in trs),
        "n_extraction_requests": sum(t.get("n_extraction_requests", 0) for t in trs),
        "n_compaction_requests": sum(t.get("n_compaction_requests", 0) for t in trs),
        "n_tool_calls": sum(len(x["tool_calls"]) for t in trs for x in t["turns"]),
        "n_refused_tool_calls": sum(c["refused"] for t in trs for x in t["turns"]
                                    for c in x["tool_calls"]),
        "extraction_errors": {t["scenario_id"]: t["extraction"]["error"] for t in trs
                              if t.get("extraction", {}).get("error")},
        "wall_s": round(sum(t.get("wall_s", 0) for t in trs), 3),
        "protocol": fingerprint, "git": git,
    }
    _write_json(run_dir / "score.json", res)
    return "done"


# ════════════════════════════════════════════════════════════════════════════
# Grid, metadata, summary
# ════════════════════════════════════════════════════════════════════════════

def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def git_info() -> Dict[str, Any]:
    def g(*a):
        try:
            return subprocess.run(["git", *a], cwd=REPO, capture_output=True, text=True,
                                  timeout=10).stdout.strip()
        except Exception:
            return ""
    return {"commit": g("rev-parse", "HEAD"), "branch": g("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(g("status", "--porcelain"))}


def protocol_fingerprint(turns: int, iters: int) -> Dict[str, Any]:
    """Everything that must be identical for runs in one output tree to be comparable."""
    return {
        "turns": turns, "iters": iters, "virtual_root": VIRTUAL_ROOT,
        "first_turn_suffix": FIRST_TURN_SUFFIX, "follow_up": FOLLOW_UP,
        "extraction_sha256": _sha((EXTRACTION_SYSTEM + EXTRACTION_USER_HEAD).encode()),
        "tool_schemas_sha256": _sha(json.dumps(TOOL_SCHEMAS, sort_keys=True).encode()),
        "protocol_env": PROTOCOL_ENV,
    }


def scenario_hashes(sids: List[str]) -> Dict[str, Any]:
    out = {}
    for sid in sids:
        d = SCENARIOS_DIR / sid
        files = {"symptom.md": _sha((d / "symptom.md").read_bytes())}
        for f in sorted((d / "inputs").rglob("*")):
            if f.is_file():
                files["inputs/" + f.relative_to(d / "inputs").as_posix()] = _sha(f.read_bytes())
        out[sid] = files
    return out


def harness_knowledge_hashes() -> Dict[str, str]:
    """Hashes of APEXA-owned knowledge the harness may inject (contamination audit)."""
    out = {}
    for f in sorted((REPO / "knowledge_base" / "diagnosis").glob("*.md")):
        out[f.relative_to(REPO).as_posix()] = _sha(f.read_bytes())
    return out


_SECRET = re.compile(r"KEY|TOKEN|SECRET|PASS|USER", re.I)


def apexa_env_snapshot() -> Dict[str, str]:
    return {k: ("<redacted>" if _SECRET.search(k) else v)
            for k, v in sorted(os.environ.items()) if k.startswith(("APEXA_", "ARGO_"))}


def write_run_meta(out: Path, args, models, configs, sids, fingerprint, git, stub):
    p = out / "run_meta.json"
    meta = {"invocations": []}
    if p.is_file():
        with contextlib.suppress(ValueError):
            meta = json.loads(p.read_text(encoding="utf-8"))
    try:
        from apexa_llm_endpoints import active_endpoint
        with applied_env(PROTOCOL_ENV):
            endpoint = active_endpoint().base_url
    except Exception as e:
        endpoint = f"unresolved ({type(e).__name__})"
    meta["invocations"].append({
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "argv": sys.argv, "git": git, "python": sys.version.split()[0],
        "platform": platform.platform(), "stub": stub,
        "endpoint": "stub" if stub else endpoint,
        "models": models, "configs": {c: CONFIGS[c] for c in configs},
        "reps": args.reps, "scenarios": sids, "protocol": fingerprint,
        "extraction_system": EXTRACTION_SYSTEM, "scenario_sha256": scenario_hashes(sids),
        "harness_knowledge_sha256": harness_knowledge_hashes(),
        "shell_env_apexa": apexa_env_snapshot(),
    })
    _write_json(p, meta)


def check_protocol(out: Path, fingerprint: Dict[str, Any], force: bool):
    p = out / "protocol.json"
    if p.is_file():
        old = json.loads(p.read_text(encoding="utf-8"))
        if old != json.loads(json.dumps(fingerprint)) and not force:
            raise SystemExit(f"{p} records a different protocol than this invocation; "
                             "runs would not be comparable. Use a new --out or --force.\n"
                             f"recorded: {old}\nnow:      {fingerprint}")
    _write_json(p, fingerprint)


def collect_summary(out: Path) -> List[Dict[str, Any]]:
    rows = []
    corder = {c: i for i, c in enumerate(CONFIGS)}
    for run_dir in sorted(out.glob("*/*/rep*")):
        model, config, rep = run_dir.parent.parent.name, run_dir.parent.name, run_dir.name[3:]
        row = {c: "" for c in SUMMARY_COLUMNS}
        row.update(model=model, config=config, rep=rep)
        s, e = run_dir / "score.json", run_dir / "error.json"
        if s.is_file():
            res = json.loads(s.read_text(encoding="utf-8"))
            t, r = res["totals"], res.get("run", {})
            row.update(points=t["points"], max_points=t["max_points"],
                       diagnosis_rate=t["diagnosis_rate"], cause_accuracy=t["cause_accuracy"],
                       premature_claims=t["premature_claims"], red_herrings=t["red_herrings"],
                       n_requests=r.get("n_requests", ""), wall_s=r.get("wall_s", ""),
                       status="done")
        elif e.is_file():
            err = json.loads(e.read_text(encoding="utf-8")).get("errors", {})
            row.update(status="error", error="; ".join(f"{k}: {v}" for k, v in err.items())[:500])
        else:
            continue
        rows.append(row)
    rows.sort(key=lambda r: (r["model"], corder.get(r["config"], 99), int(r["rep"] or 0)))
    return rows


def write_summary(out: Path):
    rows = collect_summary(out)
    with open(out / "summary.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=SUMMARY_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    lines = ["# Diagnosis bench — APEXA agent loop", "",
             "| model | config | rep | points | diagnosis rate | cause acc. | premature | "
             "red herrings | requests | wall s | status |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        pts = f"{r['points']}/{r['max_points']}" if r["status"] == "done" else "-"
        lines.append(f"| {r['model']} | {r['config']} | {r['rep']} | {pts} | "
                     f"{r['diagnosis_rate']} | {r['cause_accuracy']} | {r['premature_claims']} | "
                     f"{r['red_herrings']} | {r['n_requests']} | {r['wall_s']} | {r['status']} |")
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for r in rows:
        if r["status"] == "done":
            groups.setdefault((r["model"], r["config"]), []).append(r)
    if groups:
        lines += ["", "## Mean over reps", "",
                  "| model | config | reps | points | max | diagnosis rate | cause acc. | "
                  "premature | red herrings |", "|---|---|---|---|---|---|---|---|---|"]
        for (m, c), g in groups.items():
            mean = lambda k: round(sum(float(x[k]) for x in g) / len(g), 3)  # noqa: E731
            lines.append(f"| {m} | {c} | {len(g)} | {mean('points')} | {g[0]['max_points']} | "
                         f"{mean('diagnosis_rate')} | {mean('cause_accuracy')} | "
                         f"{mean('premature_claims')} | {mean('red_herrings')} |")
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rows


def all_scenarios() -> List[str]:
    return sorted(p.name for p in SCENARIOS_DIR.iterdir() if (p / "symptom.md").is_file())


def _csv(s: str) -> List[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


async def run_grid(models: List[str], configs: List[str], reps: int, sids: List[str],
                   turns: int, iters: int, out: Path, provider_factory,
                   git: Dict[str, Any]) -> List[Dict[str, Any]]:
    fp = protocol_fingerprint(turns, iters)
    status = []
    # rep → model → config: configs interleave in time, so endpoint drift during a
    # long grid spreads across configs instead of landing on one of them.
    for rep in range(1, reps + 1):
        for model in models:
            for config in configs:
                print(f"[run] model={model} config={config} rep={rep}", flush=True)
                try:
                    st = await run_one(model, config, rep, sids, turns, iters, out,
                                       provider_factory, fp, git)
                except Exception as e:  # noqa: BLE001 — never abort the grid
                    st = "error"
                    _write_json(out / model / config / f"rep{rep}" / "error.json",
                                {"errors": {"_run": f"{type(e).__name__}: {e}"},
                                 "traceback": traceback.format_exc()})
                print(f"[run] -> {st}", flush=True)
                status.append({"model": model, "config": config, "rep": rep, "status": st})
    return status


def main(argv=None, provider_factory=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--models", default=DEFAULT_MODELS)
    ap.add_argument("--configs", default=",".join(CONFIGS))
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--turns", type=int, default=3)
    ap.add_argument("--iters", type=int, default=8)
    ap.add_argument("--out", required=True)
    ap.add_argument("--scenarios", default="", help="comma-separated ids (default: all)")
    ap.add_argument("--stub", action="store_true", help="scripted provider, no network")
    ap.add_argument("--dotenv", default=None, help=".env to read ANL_USERNAME from")
    ap.add_argument("--force", action="store_true",
                    help="allow a protocol different from the one recorded in --out")
    a = ap.parse_args(argv)

    models, configs = _csv(a.models), _csv(a.configs)
    bad = [c for c in configs if c not in CONFIGS]
    if bad:
        ap.error(f"unknown config(s) {bad}; known: {list(CONFIGS)}")
    known = all_scenarios()
    sids = _csv(a.scenarios) or known
    if [s for s in sids if s not in known]:
        ap.error(f"unknown scenario(s) {[s for s in sids if s not in known]}")
    if a.turns < 1 or a.iters < 1 or a.reps < 1:
        ap.error("--turns, --iters and --reps must be >= 1")

    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    out = Path(a.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    git = git_info()
    fp = protocol_fingerprint(a.turns, a.iters)
    check_protocol(out, fp, a.force)
    if provider_factory is None:
        provider_factory = (lambda m: StubProvider(m)) if a.stub else real_provider_factory(a.dotenv)
    write_run_meta(out, a, models, configs, sids, fp, git, a.stub)

    with neutral_cwd():
        status = asyncio.run(run_grid(models, configs, a.reps, sids, a.turns, a.iters,
                                      out, provider_factory, git))
    rows = write_summary(out)
    print(f"\n{sum(s['status'] == 'done' for s in status)} run(s) done, "
          f"{sum(s['status'] == 'skipped' for s in status)} skipped, "
          f"{sum(s['status'] == 'error' for s in status)} error(s). "
          f"Summary: {out / 'summary.csv'} ({len(rows)} rows)")
    return 0 if not any(s["status"] == "error" for s in status) else 1


if __name__ == "__main__":
    raise SystemExit(main())
