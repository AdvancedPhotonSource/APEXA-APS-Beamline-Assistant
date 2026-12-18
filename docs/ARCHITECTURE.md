# APEXA architecture

![APEXA architecture](assets/architecture.png)

This document explains how APEXA is built and why: the components, the
boundaries enforced in code, and the failures that led to each design decision.
For setup see [Install](INSTALL.md), for day-to-day use the
[User guide](USER_GUIDE.md), and for adding tools, servers or techniques the
[Developer guide](DEVELOPER_GUIDE.md).

Conventions: module, function and environment-variable names are given exactly
as they appear in the source. **Planned** marks behaviour that is designed but not
implemented. **Partial** marks behaviour that is implemented with stated gaps.

---

## Overview

APEXA puts a stochastic component, a large language model, on top of a
deterministic tool layer. The model reads the request, chooses tools and words
the answer. The tools do the science: they read detector files, run MIDAS,
GSAS-II and TomoPy, and move motors. They are registered on MCP servers and
return machine-readable results. The integrity property the system is built
around is: **never surface a result not backed by an executed tool call.**
APEXA does not rely on prompting for this. Every tool call passes through one
client-side chokepoint (`APEXAClient.execute_tool_call`). A per-turn execution
ledger records what ran there and checks the final answer against that record.
Irreversible or shared-resource actions need a human decision taken at the same
chokepoint, and they are denied when no decision can be obtained. Scientific
procedure comes from versioned documents (skills, technique capsules,
parameter references) that are loaded into context and also linted in code.
The model therefore works inside procedural constraints it cannot override.

---

## Components

APEXA has four layers: interfaces, the client and agent loop, MCP tool servers,
and the resources those servers drive.

| Layer | What lives there | Key files |
|---|---|---|
| Interfaces | CLI, React web UI (FastAPI), desktop window (the web UI in a pywebview shell), experimental Gradio UI | `argo_mcp_client.py`, `web_server.py`, `apexa_desktop.py`, `gradio_ui.py`, `frontend/` |
| Client and agent loop | MCP sessions, tool registry, gates, sessions, LLM providers, agent loop, ledger, tool surface | `argo_mcp_client.py`, `apexa_agents.py`, `apexa_provider_openai.py`, `apexa_ledger.py`, `apexa_toolsurface.py`, `apexa_sessions.py` |
| MCP servers | One process per server, started from `servers.config` | `*_server.py` (table below) |
| Resources | MIDAS (native environment), GSAS-II, TomoPy, EPICS IOCs, remote analysis hosts over SSH, PBS/Slurm queues, the knowledge base | `apexa_remote_exec.py`, `apexa_scheduler.py`, `knowledge_base/` |

**Single entry point.** All interfaces call `APEXAClient.run_query()`. It opens a
session turn, sets the per-query permission callback, selects the LLM provider and
calls `OrchestratorAgent.process()`. The default `APEXA_AGENT_MODE=single` runs one
persistent reasoning loop over the configured tools. `APEXA_AGENT_MODE=legacy`
restores the older keyword-routed specialists (calibration, analysis, knowledge,
visualization, motor). Typed workflow actions (approve/reject a reviewed workflow
gate) go through a separate API/CLI path and never start a chat turn.

**Desktop UI.** `apexa_desktop.py` serves the same FastAPI app (`web_server:app`) on
a loopback port in a background thread and opens a pywebview window on it. The OS
webview is used and no Chromium is bundled. The React frontend uses relative URLs,
so it is reused unchanged.

**Tool registry.** `connect_to_multiple_servers()` connects to every configured
server once at startup. It builds `_tool_registry` (bare tool name to server name,
O(1) lookup) and `_available_tools` (OpenAI-format schemas). Tool names are bare,
exactly as each server registers them; there is no server prefix. Three client-side
workflow tools (`list_scientific_workflows`, `prepare_scientific_workflow`,
`get_scientific_workflow`, from `apexa_workflow_client.WORKFLOW_TOOLS`) are added to
the registry. A Ctrl-C abort kills only the busy server's process tree and
reconnects that one session (`_abort_active_query`, `_reconnect_server`).

### Servers

Counts are `grep -c '^@mcp.tool'` per file at the time of writing. `servers.config`
and the startup banner are the live source.

| Server | File | Tools | Owns |
|---|---|---:|---|
| `core` | `beamline_core_server.py` | 23 | File read/write, local and SSH shell commands, process listing/stop, batch-job submission/status/cancel, logbook and ESAF reading, calibration-contract loading, result finalization/export, X-ray calculations, environment checks |
| `midas` | `midas_comprehensive_server.py` | 64 | FF/NF/PF-HEDM workflows, detector calibration (single and series), integration (single, batch, series), forward simulation, masking, parameter lint/diagnosis, pattern classification and measurement planning, run reports, RAG (`query_hedm_knowledge`), stress/slip, the MIDAS capability packages |
| `motor` | `epics_motor_server.py` | 13 | EPICS motor read, move, jog, tweak, stop, limits, homing through `caget`/`caput`, behind an exact-PV write registry |
| `alignment` | `apexa_alignment_server.py` | 14 | Alignment history ingest, rotation-axis fit, single-frame PVA analysis, and the bounded alignment runtime (simulation, replay, read-only shadow) |
| `gsas2` | `gsas2_server.py` | 28 | Agentic-GSAS-II powder refinement: jobs, sessions, isolated trials, advice, review stages, evidence, reports |
| `tomo` | `tomo_server.py` | 4 | TomoPy stack survey and reconstruction, HDF5 recipes, in a native tomography environment (`APEXA_TOMO_PYTHON`) |
| `bcdi` | `bcdi_server.py` | 6 | BCDI with cohere: FF reflections to targets, fringe sizing of a measured scan, experiment setup and lint against the installed build's detected defects, GPU phasing, result summary (`APEXA_COHERE_PYTHON`) |
| `synthesis` | `synthesis_server.py` | 7 | In-situ synthesis XRD: series ingest, PCA, per-phase fits, kinetics, advisory temperature-step recommendation, report (`APEXA_SYNTH_PYTHON`) |

Total: 159 server tools, plus 3 client-side workflow tools and 6 client-side meta-tools
(see [Tool surface and knowledge](#tool-surface-and-knowledge)).

**Interpreter isolation.** Engines that need their own Python stack run as clean
subprocesses under their own interpreter. They do not import into the server
process. This applies to MIDAS pip packages (`_capability_runner.py`,
`_calibrate_runner.py`, `_forward_count_runner.py`, `_report_geometry_runner.py`),
GSAS-II (`APEXA_GSASII_PYTHON`), TomoPy, cohere (`_bcdi_runner.py`) and the synthesis stack. Two reasons: the
PyTorch MIDAS stack breaks under the C++ `DYLD`/`LD` injection that `get_midas_env()`
applies for C binaries, and each engine can be version-pinned separately from
APEXA's own `.venv`.

### Powder refinement subsystem

![Powder refinement architecture](assets/powder-architecture.svg)

`apexa_powder.py` is APEXA's interface to the separately installed Agentic-GSAS-II
engine, which runs in the GSAS-II interpreter. Responsibilities divide as follows:

| APEXA (platform) | Agentic-GSAS-II (engine) |
|---|---|
| Model access, placement, user requests, acquisition readiness | Observation identity, numerical state, GPX snapshots |
| Durable jobs, batch/sequential/joint/bounded phase search, input hashes, ordered publication | Action selection (derivative ranking or fixed recipe), refine, residual and physical checks |
| Report generation (`apexa_powder_report.py` into the shared report spec), artifact export (`apexa_powder_exports.py`) | Evidence: profile/structure, phase fractions, convergence/covariance, provisional/blocked verdicts |
| Detached bounded diagnosis loops (`apexa_powder_sessions.py`), review-stage bridge (`apexa_powder_review.py`) | Isolated trials: an advisor (image or text model) proposes a typed action with cited evidence. The trial refines a copy of the current snapshot on the same fitted domain. An acceptance gate (physical checks, convergence, global and regional loss) retains or rejects it |

`apexa_powder_contract.py` keeps scheduler state, execution failure and
scientific checks separate, and only completed results enter numerical summaries.
Adopting a trial requires a fresh snapshot check, and accepted trials remain
provisional. Time-of-flight input is implemented. The joint CW/TOF benchmark did
not complete. `gsas2_server._trust()` grades each refinement summary, so a fit
that converged but means nothing is not reported as good. See
[reference/powder-refinement.md](reference/powder-refinement.md).

---

## LLM transport

| `APEXA_LLM_MODE` | Provider | Endpoint | Tool calling |
|---|---|---|---|
| `native` (default; `proxy` is a back-compat alias) | `OpenAICompatProvider` (`apexa_provider_openai.py`) | Argo's OpenAI-compatible `/v1` (preset `argo`, `DEFAULT_PRESET` in `apexa_llm_endpoints.py`), or another configured preset | Structured `tool_calls` and structured tool results on every turn |
| `argo` (explicit opt-in only) | `ArgoProvider` (`apexa_agents.py`) | Legacy Argo `/api/v1/resource/chat/` | Native `tools` on the first call when `_native_tools_enabled(model)`, then the text `TOOL_CALL:`/`ARGUMENTS:` protocol |

Provider selection is `select_provider()` in `apexa_agents.py`. An endpoint with
`wire="anthropic"` goes to `StreamingAnthropicProvider`. Native mode goes to
`OpenAICompatProvider`. `APEXA_PROVIDER=streaming` with a `claude*` model selects
the Anthropic streaming provider (used for TTFT/TPOT measurement). Anything else
falls back to `ArgoProvider`.

**Why the structured path is the default.** `ArgoProvider._build_payload` flattens
every message to `{role, content: <string>}`, so a structured tool result cannot be
sent back. After the first call, turns continued on a text protocol that frontier
models drift away from. They narrated tool use instead of calling tools. A set of
regex anti-fabrication guards grew around that loop, and the guards caused their
own failures: one cut off a legitimate FF-HEDM debugging session at "thrash floor:
5x run_command". The native `/v1` path sends real tool results, so tool intent can
only arrive as a structured call. On this path `_STRUCTURED_PREAMBLE` replaces the
long `_TOOL_PREAMBLE`. The legacy regex guards are bypassed on the structured path
and still protect an explicit `APEXA_LLM_MODE=argo`. A tool call written as text on
the structured transport is never executed. The loop asks for a real call (at most
twice), and otherwise the answer is shipped with a notice that nothing ran.

**Preflight and fail-closed.** `connect_to_multiple_servers()` runs
`apexa_provider_openai.preflight()` once at startup. It resolves the model and, when
the endpoint has no model listing, spends one 1-token completion to prove
reachability and credential. `strict_mode()` (`APEXA_LLM_STRICT`, default on whenever
native mode is active) then makes a failed preflight abort startup. A failed
`OpenAICompatProvider` construction in `select_provider()` is refused in the same way
rather than downgraded to the text protocol. `APEXA_LLM_STRICT=0` allows the downgrade
on a development machine. A leftover `APEXA_LLM_BASE_URL` pointing at the retired
local sidecar port is refused with the fix in the message. Legacy names keep working
with a notice: `APEXA_LLM_PRESET=argo-proxy` maps to `argo`, and profile
`anl-service` maps to `anl`.

**Streaming fallback.** The Anthropic SDK behind Argo refuses a non-streaming call
whose `max_tokens` implies more than ten minutes of generation. The provider sends
`DEFAULT_MAX_TOKENS = 16000`. If a call is still refused with "Streaming is
required", the provider switches that session to streaming on the first refusal
and reassembles the stream into the non-streamed response shape, including split
and parallel tool-call fragments (`_needs_streaming`, `_reassemble`). The switch is
detected from the response. There is no per-model table.

**Parameter handling.** `OpenAICompatProvider` keeps no per-model parameter table.
When a 400 names `temperature`, `top_p` or `max_completion_tokens`, it drops that
parameter, retries, and remembers the drop. Model ids resolve by normalized name
(`_norm`), so `claudeopus55` matches a display name such as "Claude Opus 5.5". The
default model is `ARGO_MODEL`, falling back to `claudeopus5`. On the legacy path,
`drops_sampling_params()` encodes which Claude models reject sampling parameters.

**Model policy.** `apexa_model_policy.assert_allowed()` is called at the top of
`select_provider()`, so every LLM call passes it. The `model <id>` CLI command and
the knowledge-base embedder are also checked. Models of Chinese origin are refused
by family/organisation pattern (`BLOCKED_FAMILIES`), and ids of unstated lineage are
listed in `UNVERIFIED` for review. A renamed fine-tune whose id omits its base
model cannot be detected by id. Any future re-ranker must pass the same policy.

Setup: [Install: LLM endpoint](INSTALL.md#llm-endpoint-argo); connectivity smoke
test: `scripts/gate0_llm_smoke.py`.

---

## Execution integrity

### The ledger

`apexa_ledger.ToolLedger` is created per turn in the agent loop. Each tool call
that reaches the chokepoint is recorded (`dispatch`, `complete`), with a digest
and up to 200,000 characters of the result kept for grounding. The user's query
is added as grounding text. Before a final answer is shown,
`check_final_answer()` runs three checks. Each has an exact precondition taken
from recorded execution state, never from prose alone:

| Check | Fires only when |
|---|---|
| `unexecuted_tool_calls` | the model emitted calls (`note_emitted`) that never reached the chokepoint |
| `zero_execution_claim` | the ledger for this turn is **empty** and the answer cites concrete paths |
| `ungrounded_paths` | a path in the answer appears in no tool output and no user message. When the path is new but sits under a directory a tool has shown, the message says to create it with a tool first |

A violation sends a correction back to the model. The budget is
`_MAX_LEDGER_RETRIES = 2`. When it is spent, the answer ships with an explicit
"Unverified:" list instead of passing silently. Because every precondition is a
fact, a turn that really ran tools is never interrupted for sounding like a
summary. That was the regression the regex guards caused. `is_unexecuted_inspection()`
covers one narrow case: an empty turn that answers an explicit inspection request
with a promise to look. The ledger also feeds session transcripts and benchmark
traces.

### The chokepoint and its gates

Every path that runs a tool calls `APEXAClient.execute_tool_call(tool_name, arguments)`:
native tool calls, text-protocol calls, reviewed workflow stages and the legacy
FF-HEDM graph. The gates therefore run once, in one place, in this order:

| # | Gate | Behaviour |
|---|---|---|
| 1 | Workflow ownership | Workflow tools go to `apexa_workflow_client.handle_tool`. `pending_workflow_denial()` refuses a direct call to a processing stage owned by a pending reviewed workflow in the same session, so a model cannot bypass a review gate. If ownership cannot be verified, the call is denied |
| 2 | Network tier | `apexa_network.tool_unavailable_reason()` refuses web-only tools below the `web` tier with an explicit "unavailable, do not invent its output" message |
| 3 | Unknown arguments | `unknown_tool_arguments()` refuses arguments a closed schema does not declare and names the accepted ones. MCP wrappers drop undeclared arguments silently: a run once used a default of 0.7 while the model reported 0.8 |
| 4 | Calibration contract | When a contract is active for the query, `midas_auto_calibrate` inputs are bound to it and `finalize_result` is checked against it (see [reference/CALIBRATION_CONTRACTS.md](reference/CALIBRATION_CONTRACTS.md)) |
| 5 | Deletion | `rm`/`rmdir`/`unlink` in command position (`_is_delete_command`, including `bash -c "rm ..."` and after `xargs`, but not `rm` as an argument) in `run_command`/`run_remote_command` needs live human approval |
| 6 | Process stop | `stop_process`, and `kill`/`pkill`/`killall` in command position (`_is_kill_command`), need the same approval |
| 7 | Batch submission | `submit_job` needs approval. `dry_run=True` only renders the script and is not gated |
| 8 | Raw-data write | An output argument (`result_folder`, `output_dir`, ..., or `write_file`'s `file_path`), or a write-position shell token (redirect target, `-o`/`--output`-style flag, `mkdir`/`cp`/`mv`/`tee`/`touch` operand), that resolves inside a protected `data/` tree is refused (`apexa_data_guard`). Reading from `data/` is allowed. Operator override: `APEXA_ALLOW_DATA_WRITE=1` |
| 9 | Technique scope | When `APEXA_BEAMLINE` is set, a tool whose capsule is scoped to an incompatible beamline is refused (`capsule_registry.scope_conflict`, segment-prefix rule: `1-ID-E` is compatible with `1-ID`). Override: `APEXA_IGNORE_SCOPE_GATE=1` |

Path-like arguments are normalized to absolute paths, relative to
`workspace_root` when the call declares one, before gates 4 to 9 inspect them.

**Fail-safe deny.** Gates 5 to 7 use `self.permission_callback`. `run_query` sets
it for the duration of the query and restores it afterwards. If there is no
callback, the callback raises, or the answer is anything but yes, the call is
denied. The model then gets an explicit string ("Deletion NOT run ... do not
retry or claim success") so it cannot claim success. The CLI asks y/N on stdin
(`_cli_permission`). The web and desktop UIs use a `confirm_required` /
`confirm_response` WebSocket round trip, and chat runs as a background task so the
socket can still read the reply. Gradio and other interfaces pass no callback and
therefore always deny. The data-write and scope gates fail open on an internal
guard error, so a broken guard never wedges a legitimate run. The per-tool guards
in the servers are the first line of defence for data writes.

**Limits.** These are client-side workflow boundaries. They are not an OS sandbox.
By default `run_command` accepts only a small set of inspection commands, run as
argument arrays without a shell. `APEXA_ALLOW_UNSANDBOXED_COMMANDS=1` opts into
unrestricted analysis code execution, which should only be used under a dedicated
OS identity. Raw `caput`/`pvput` is refused even then. Motor writes need exact base
PVs in `APEXA_EPICS_WRITE_PVS`, fresh readbacks within a five-second window, and a
move no larger than a fixed fraction of the soft-limit range. Stop-only motors are
registered in `APEXA_EPICS_STOP_PVS`. See [reference/EXECUTION_POLICY.md](reference/EXECUTION_POLICY.md).
Web access is loopback-only unless a token and data roots are configured
(`APEXA_WEB_TOKEN`, `APEXA_DATA_ROOTS`); see [reference/WEB_RUNTIME_POLICY.md](reference/WEB_RUNTIME_POLICY.md).

**Outcome contract.** `apexa_outcomes.ToolOutcome` separates execution state
(`pending`, `running`, `completed`, `failed`, `denied`, `cancelled`, `unknown`)
from scientific verdict (`accepted`, `rejected`, `provisional`, `unassessed`).
A completed call is not a scientifically accepted one. Tools that verify outputs
on disk report `nothing_was_run` on refusal, and downgrade an exit-0 run without
fresh outputs to `warning`.

---

## Tool surface and knowledge

### Progressive disclosure

Before progressive disclosure, every request carried all tool schemas and an
11K-character preamble. With `apexa_toolsurface.py`, a structured-path turn for the
unified agent starts with `CORE_TOOLS`: file and shell primitives,
`finalize_result`, `export_results`, `load_calibration_contract`,
`open_science_view`, `recommend_workflow`, `query_hedm_knowledge`,
`inspect_dataset_file` and the three workflow tools. `workflow_tools(query)` adds
the executor for a workflow the request names explicitly. `initial_surface()` adds
the client-side `META_TOOLS`:

- `search_tools(query)`: lexical ranked search over the full catalogue. It is
  deterministic and works offline.
- `load_tools(names)`: attaches schemas for the rest of the turn. Loaded schemas
  are appended, so the request prefix stays stable and prompt caching keeps working.
- `list_techniques`, `learn_technique(name)`, `open_phase(technique, phase)`:
  capsule reads (below).
- `record_hypothesis`: the diagnosis table (`apexa_diagnosis`).

Tools that are disabled by network tier are never shown. Motor tools are
deliberately not core: EPICS motion needs an explicit `load_tools`. Set
`APEXA_TOOL_DISCLOSURE=0` to disable disclosure. Agents with an explicit
`tool_names` list are unaffected.

### Skills: pre-load and stage injection

`skill_registry.py` is the single source of the tool-to-skill map (`SKILL_FOR_TOOL`)
and reads `.agents/skills/<name>/SKILL.md` (15 skills). Skills enter context in two
ways:

- **Pre-load.** `skill_context_for_tools()` puts a specialist's skills, or the
  skills of tools matched from the query in single mode, into the system prompt
  before the first model call. When the query resolves to a single technique, that
  capsule spine is front-loaded too.
- **Stage injection.** `AgentRunner._maybe_stage_skill_msg` injects a tool's skill
  the first time that tool fires within a turn. A turn that walks
  calibrate, integrate, refine therefore picks up each stage's procedure as it
  enters the stage. The message is transient and is not persisted.

`APEXA_AUTOMATIC_PROCEDURES=0` turns off automatic delivery of skills and capsules.
`APEXA_STAGE_GUARDRAILS=0` turns off the stage bundle (stage injection, capsule
injection and the post-stage verifier). Both default on and fail open.

### Technique capsules

Each MIDAS technique is vendored as a document set under
`knowledge_base/capsules/<technique>/`. Every set has a `README.md` spine (scope
gate, load table, halt conditions, hard rules, traps, THE ORDER) and an
`ENVELOPE.md` (Fixed/Configured/Intrinsic/Derived limits). Depending on the
technique it adds `RUNBOOK.md` (volatile host state), `phase-N-*.md`,
`PARAMETERS.md`, `DIAGNOSIS.md`, `LAB_NOTEBOOK.md` and others.
`scripts/sync_midas_capsules.py` syncs them from MIDAS and writes `_pin.json`, which
records the MIDAS commit and per-file hashes; `--check` reports drift. `_pin.json`,
not any prose, is the authority for the pinned commit.
`capsule_registry.available_techniques()` currently finds 17 capsules. 14 are
pinned from MIDAS and three (`bcdi`, `beamline-alignment`, `powder-refinement`) are
maintained in APEXA. A capsule may carry an upstream software manual in `manual/`
(`bcdi/manual/` holds cohere's docs); it is indexed with the capsule's technique tag. A new technique needs no Python: a directory with
`README.md` and `ENVELOPE.md` is discovered automatically. The registry is stdlib
only, cached and fail-open. It parses the four ORDER formats the capsules use
(pipe table, fenced phase list, arrow prose, numbered list).

Capsules are wired into the runtime at five points:

| Wiring point | Where | Behaviour |
|---|---|---|
| Meta-tools | `apexa_toolsurface._handle_capsule_meta` | `learn_technique` loads spine, halt checklist and phase index, and marks the technique as injected |
| Spine injection | `AgentRunner._maybe_capsule_msg` | Injects a technique's spine and halt block once per turn. The technique is resolved in this order: (1) `capsule_technique` in a tool result, emitted by `recommend_workflow`/`inspect_dataset_file` after they classify the raw data; (2) the tool name (`technique_for_tool`); (3) a hand-driven MIDAS command (`technique_for_command`). Methodology therefore arrives with the first action on the data, even when the agent bypasses the typed workflow tool |
| Scope gate | `execute_tool_call` | Gate 9 above. This is the only fail-closed wiring point |
| Parameter facts | `handbook_guardrails.load_param_facts(pipeline)` | Merges the live FF parameter reference (FF only), the capsule `PARAMETERS` document (any technique), and an embedded fallback (`_FALLBACK_FACTS`) |
| RAG | `knowledge_base/index_knowledge.index_capsule` | Capsule chunks are indexed with `type="capsule"` and `technique=<id>`. `RUNBOOK.md` is excluded as volatile |

Generating new capsules from a manual, gated by a linter and delivered for human
review, is **planned**. APEXA would only
produce declarative documents, never executable tools that run unreviewed.

### Handbook guardrail engine and post-stage verifier

`handbook_guardrails.py` is the single rule source, written in pure Python. New
guardrails come from data (a handbook fact or one cited row), not from a Python
`if` per failure.

- **Facts.** `load_param_facts()` parses every GFM table in the parameter reference
  into units, default, arity and aliases, with the defaults summary overlaid. The
  enforcement code contains no numeric literals. For example, the old hardcoded
  `MarginRadius=500` is gone: the magnitude used for the µm floor comes from the
  example parameter file through `load_recommended_values()`.
- **Primitives.** `um_unit_floor` (a µm length entered as pixels), `positive_span`,
  `degenerate_bound_pair`, `box_coverage`.
- **Curated relations.** `_UM_FLOOR_KEYS`, `_BOUND_PAIRS` and `_curated_relational`
  cover SkipFrame, dark dataset path, MinPeakSNR, Rsample/Hbeam as a search bound,
  calibrant lattice on a sample, template RingThresh, and the omega-sign and Lsd
  reminders. Each carries a handbook section citation.
- **Entry point.** `evaluate_param_guardrails(param_path, pipeline, source_h5)`.
  The MIDAS server's `_lint_handbook_traps` is a thin wrapper around it.
  `run_ff_hedm_full_workflow` hard-blocks on any `error` trap before dispatch unless
  `ignore_handbook_traps=True`. `diagnose_parameter_file` and
  `create_midas_parameter_file` surface the traps. Stale stage outputs are flagged
  by `check_stale_stage_outputs`.

`verify_ff_outputs(result_folder, layers)` checks the on-disk FF artifacts under
`LayerNr_<N>/` against documented silent-failure chains: `InputAll.csv` present and
not all zero, `SpotsToIndex.csv` seeds, non-empty `Data.bin`/`nData.bin`,
`IndexBest*.bin` holding a solved seed (column 14 > 0), and `Grains.csv` rows. A
present but degenerate artifact is `fail`; a missing one is `n/a`. It is exposed as
the tool `verify_ff_reconstruction`. After an FF reconstruction,
`AgentRunner._maybe_verifier_msg` also runs it automatically and returns failed
checks to the model as a user message, so the model reacts to the files rather than
to the tool's own summary. An NF verifier is **planned**.

### RAG and hybrid retrieval

`query_hedm_knowledge` searches papers, logbooks, books and capsules. The service
lives in `apexa_knowledge_service.py` behind a thin MCP wrapper, and loading and
search run outside the async MCP loop. Two optional parameters are additive:

- `technique` scopes results to one capsule. It composes with `source_type`, and
  `source_type="capsule"` is valid.
- `retrieval_mode` is `dense` (default) or `hybrid`.
  `knowledge_base/hybrid_retrieval.py` fuses dense results with sparse BM25 results
  by reciprocal-rank fusion (`RRF_K = 60`). `BM25Okapi` is vendored in that file
  (numpy only) rather than taken as a dependency. Sparse-only hits carry
  `similarity=null`, never a fabricated 0.0.

The embedder defaults to `nomic-ai/nomic-embed-text-v1.5` (`APEXA_EMBED_MODEL`).
Loading requires an immutable model commit (`APEXA_EMBED_REVISION`) or an
already-staged snapshot, and remote model code needs explicit pins. The indexer
builds a new immutable collection and atomically publishes
`knowledge_base/data/hedm_knowledge-active.json`; on failure the previous generation
stays active. Each chunk carries source and content SHA-256 hashes and a knowledge
role. Retrieved text, including procedures, remains untrusted evidence.
`scripts/check_knowledge.py` runs real queries and writes a health receipt without
calling an LLM. See [Developer guide: techniques, skills and the knowledge base](DEVELOPER_GUIDE.md#techniques-skills-and-the-knowledge-base).

---

## Network tiers

The beamline host APEXA failed to launch on has data and ANL-internal network but
no public internet. Startup blocked on a HuggingFace HEAD request for the RAG
embedder. The pre-warm already sat inside `try/except`, but a network hang is not
an exception, so the server never reached `mcp.run()`. `apexa_network.py` defines
three tiers through `APEXA_NETWORK`:

| Tier | Reaches | Use |
|---|---|---|
| `data` | filesystem only | validation and tests, no LLM except a loopback server |
| `internal` | + ANL internal network (Argo, ALCF, SSH, schedulers) | **default** (`DEFAULT_TIER`) |
| `web` | + public internet | HuggingFace downloads, Materials Project, COD |

`internal` is the default deliberately. A web-optimistic default is what caused the
hang: a host without internet only finds out by blocking. `APEXA_OFFLINE=1` is a
legacy alias that caps the tier at `internal`. Enforcement is layered:

- `prewarm_allowed()` blocks the embedder pre-warm below `web`
  (`APEXA_KB_PREWARM=1` opts in once the cache is staged).
- `apply_offline_env()` sets `HF_HUB_OFFLINE`/`TRANSFORMERS_OFFLINE` before any
  model construction, and ChromaDB telemetry is disabled before import.
- `WEB_ONLY_TOOLS` (`fetch_cif_from_mp`, `propose_structures`) are refused at the
  chokepoint, hidden from the tool surface, and gated server-side as well.
- `apexa_logbook.WebLogbookSource` fails closed below `web`.

Every workflow that reduces data works at `internal`: MIDAS, calibration,
integration, masking, motors and remote commands. RAG is degraded rather than
disabled; it needs the web only for the first embedder download. `get_bibtex`
reads local `.bib` sidecars and is not web-only. Reachability probing
(`apexa_network.probe()`, bounded 3 s TCP connects) is used only by profile
auto-detection in `apexa_profiles.py`. The result is cached in
`~/.apexa/netcache.json`, so a normal startup does not probe. The base `uv sync`
install pulls no dependency that needs the internet at runtime. The
`mp` and `midas` extras are opt-in. See [Install: network tiers and offline hosts](INSTALL.md#network-tiers-and-offline-hosts).

---

## Remote execution and compute

### Per-tool SSH routing and fail-closed locality

APEXA often runs on a different host from the one that holds the data and MIDAS.
Typed MIDAS tools ran `subprocess.run` locally and could not see the remote data
root. That pushed the agent to drive MIDAS by hand over `run_remote_command`, which
skipped the handbook lint gate. `apexa_remote_exec.py` (stdlib only, no repo
imports) fixes this. It provides the SSH transport: `remote_run` through a
`bash -lc` login shell with BatchMode, `ConnectTimeout=10` and
`StrictHostKeyChecking=accept-new`, where rc 255 means `ssh_failed` with an
`ssh_hint`. It also provides `remote_exists`, `remote_read_text`,
`remote_put`/`remote_get`, a multi-host registry and the locality decision.

**Registry.** `remote_hosts.json` (`APEXA_REMOTE_HOSTS_FILE`; template
`remote_hosts.example.json`) maps data-root prefixes to host records (`host`,
`data_roots`, `activate`, `midas_path`). The longest segment-aware prefix wins.
Without the file, a single host is built from `APEXA_ANALYSIS_HOST`,
`APEXA_REMOTE_DATA_ROOTS`, `APEXA_REMOTE_MIDAS_ACTIVATE` and
`APEXA_REMOTE_MIDAS_PATH`.

**`decide_exec_host(*data_paths, host="")`**, in order of precedence:

1. An explicit `host=` wins.
2. `APEXA_FORCE_REMOTE_EXEC=1` (remote) or `=0` (local).
3. A registry prefix match sends the run to the owning host without a probe. Paths
   owned by two different hosts are an error, so a run is never split.
4. All paths exist locally: run locally.
5. A path fails the local stat and exists on the default host: run remotely. SSH
   failure here returns `unreachable`; it does not fall back to local.
6. Otherwise run locally, and the tool reports its normal "file not found".

MIDAS writes outputs next to the data, so a run on the wrong host writes to the
wrong place. Remote execution is therefore triggered only by explicit or positive
evidence, never by a local miss alone. The MIDAS server's dispatcher is
`_run_midas_maybe_remote`, and `validate_file_on` is its locality-aware file check.

| Tool | Remote status |
|---|---|
| `calibrate_ring_thresholds` | Routed |
| `run_ff_hedm_full_workflow` | Routed. The lint gate runs on the remote parameter file before dispatch, with a same-host guard on `result_folder` and a shell-level remote output verifier. **Partial:** the numpy `IndexBest.bin` column-14 count and the full `verify_ff_outputs` checks are not ported to the remote path, and the gap is flagged in `run_note` |
| `midas_auto_calibrate` | Fail-closed refusal on remote data ("nothing was run"). Full remote routing is **planned** |
| `run_forward_simulation`, `run_nf_forward_simulation` | Fail-closed refusal on remote data (`_fwdsim_remote_guard`) |
| Other typed MIDAS tools | Local only |

### Compute tiering and admission

`apexa_compute.plan()` sizes a batch from the task profile (`TaskProfile`, measured
profiles in `~/.apexa/task_profiles.json`), the host inventory (CPU affinity and
load, RAM, visible GPUs) and existing reservations. `APEXA_COMPUTE_RESERVE`
(default 0.25) keeps headroom. Internally parallel profiles such as FF/NF
reconstruction get one worker with a bounded thread budget. A GPU is chosen
automatically only when the profile's measured speedup reaches
`APEXA_GPU_MIN_SPEEDUP` (default 1.25) and VRAM fits. Unmeasured tasks default to
1.0, and MPS admission is refused. A CUDA smoke test in a child process guards
against `torch.cuda.is_available()` returning true when kernels cannot run.
`_pick_compute_target()` explains placement and keeps automatic placement near
locally accessible data. A remote target is an explicit recommendation, not an
assumption that the endpoint can see the inputs. FF/PF tools pass `machine`,
`n_nodes` and `shard_gpus` to `midas-pipeline`. Series integration with
`compute_target="remote"` goes through the Slurm supervisor (`apexa_slurm.py`,
`APEXA_SLURM_CONFIG`) and refuses without one. See
[Install: remote analysis hosts](INSTALL.md#remote-analysis-hosts) and [Install: shared compute](INSTALL.md#shared-compute-pbs-slurm-alcf).

### Resource reservations

`apexa_resource_leases.ResourceRegistry` is a SQLite registry shared by cooperating
APEXA processes on one host (`APEXA_RESOURCE_DB`, default
`~/.apexa/runtime/resources.sqlite3`). It must sit on a local filesystem.
`reserve_worker(plan)` admits CPU threads, RAM and GPU VRAM in one
`BEGIN IMMEDIATE` transaction, so two callers that planned against the same free
capacity cannot both spend it. GPUs are keyed by physical UUID, because `cuda:0`
can name different devices in different processes. The shared subprocess runner
attaches each owned child and process group (`attach_current_child`).

A reservation whose owner died becomes `uncertain` and keeps consuming capacity.
`reconcile()` identifies lost owners but never frees them;
`release_verified(id, evidence=...)` records an operator's assertion that the work
stopped. This trades availability for never admitting the same resources twice
after a crash. Remote plans are coordinated only on the controller
(`controller_host_only`), and the registry is admission accounting, not a cgroup
limit.

### Batch schedulers

`apexa_scheduler.py` reaches PBS Pro and Slurm queues over SSH, reusing the
`apexa_remote_exec` transport. Targets live in `compute_targets.json`
(`APEXA_COMPUTE_TARGETS_FILE`; template `compute_targets.example.json`). Login user
and ProxyJump belong in `~/.ssh/config`, not the registry. Queue limits and ACLs are
read live (`live_queues`, e.g. `qstat -Qf -F json`) and checked before submission
(`check_request`, `may_submit`), because written guides drift from the server's
real limits. Tools: `list_compute_targets`, `submit_job` (gate 7), `job_status`,
`cancel_job`. Locked queues need `allow_locked_queue=True`. Targets without internet
warn on package or model downloads (`offline_risks`). Submissions are logged to a
local job ledger (`APEXA_JOB_LEDGER`).

### Process control

`apexa_processes.py` provides `list_processes` and `stop_process`, locally or over
SSH. A stale client once kept an NF reconstruction running and held a session lock,
and the operator had to find PIDs by hand. Listing marks MIDAS and APEXA processes,
APEXA's own process chain, and session-lock holders. Stopping refuses another
account's process, PID ≤ 1, unknown signals and APEXA's own chain. It signals
children deepest first and needs approval at the chokepoint (gate 6).

### MIDAS runtime

APEXA routes to a native MIDAS installation and does not bundle one.
`APEXA_MIDAS_BIN` points at the operator's verified environment. `get_midas_env()`
builds the subprocess environment for both C binaries and Python scripts, and
deliberately does not set `DYLD_LIBRARY_PATH`. `midas_search_path()` keeps
`shutil.which()` consistent with it, and `midas_c_binary_dirs()` lists C-binary
locations. The `midas` extra (`uv sync --extra midas`) is a fallback for hosts
without a native installation. A cloned `MIDAS_PATH` is needed only for forward
simulation and the legacy C++ paths. See [Install: MIDAS runtime](INSTALL.md#midas-runtime).

---

## Calibration

`midas_auto_calibrate` runs the handbook's four-stage recipe. Its executable form is
`_calibrate_runner.py`, a real file rather than an inline `python -c` string, so it
can be linted, unit-tested, diffed against
`knowledge_base/capsules/calibrate-integrate/phase-4-calibrate.md` and shipped to
another host. It runs as a clean subprocess under an interpreter chosen by
`_calibration_interpreter()`. That function prefers `APEXA_MIDAS_BIN`'s python and
probes for `scikit-image`, which `make_seed` needs but older `midas-calibrate-v2`
builds did not declare. The runner prints one JSON object on stdout.

**Engine selection is one decision.** `_choose_calibration_engine()` returns one
engine with a reason. The payload echoes `engine`, `engine_reason` and `fallbacks`.

| `calibration_engine` | Behaviour |
|---|---|
| `auto` (default) | Canonical v2 when runnable. Otherwise the v1 cascade, recording why v2 was skipped (zarr input, no wavelength, missing capability) |
| `v2` | Canonical v2, or refuse. No silent downgrade |
| `v1` | The v1 cascade (native, pip console, legacy) |
| `legacy` | `AutoCalibrateZarr.py` |

Previously the first of four branches ignored `calibration_engine`, so `"v2"`
could silently run the v1 engine. That branch also returned before output-directory
handling and the outcome manifest. A 43-frame calibration at 20-ID then produced a
void result (620 mm, 939.7 µε) from four stacked causes: the legacy engine needed a
MIDAS clone and `diplib` absent from the verified environment, APEXA's `.venv` held
a different `midas-calibrate-v2` version from the operator's verified one,
`ImTransOpt` was dropped, and the v2 branch was a bare one-shot fit with no template,
pipeline or gate.

**Load-bearing details.** Each of these is a measured silent-failure mode:

- Capability is feature-detected, never version-pinned. `return_mask`, the
  four-stage `mask=` argument, `add_panel_no_expansion_constraint` and
  `phases_from_calibrants` are probed with `inspect.signature`. A missing capability
  that would change the answer is refused with `nothing_was_run`. Only the sentinel
  mask degrades, and the payload says so in `notes`.
- `ImTransOpt` is applied exactly once, at read time. The runner clears the copy
  that `spec_from_v1_params` lifts onto `spec.im_trans`. Otherwise seeding and
  fitting see different orientations, and the fit lands on a mirrored beam centre
  with a good strain number.
- `RhoD` is written in µm (`MaxRingRad_px × px_um`). Some upstream versions leave it
  in pixels, which rescales every distortion coefficient without raising an error.
- `use_diplib=False`, because diplib segfaulted on one platform and hung on another
  at import.
- Zarr input never reaches v2, which has no zarr reader. `auto` routes it to legacy.

**Output.** `write_v1_paramstest` drops data-location keys, including `MaskFile`,
and omits ring and bin keys. `_merge_refined_params()` therefore merges the refined
geometry back onto the full template and writes `refined_MIDAS_params_v2.txt`, the
name that downstream integration and the FF graph look for. Payload keys use the v1
names (`calibrated_parameters`, `convergence_metrics`, `refined_param_file`, ...).

**Acceptance gate.** `stage4_strain_uE_test` must be below `strain_gate_ue`
(default 100 µε); the tilted mode has its own ring-position gate. The cap is a
fraction (`|1 − R_obs/R_pred|`), so a short detector distance structurally reads
higher. A failure payload therefore carries `ring_radius_window_px` and the Lsd, so
an operator can tell a bad fit from a short-throw geometry.
`ignore_calibration_gate=True` is the explicit escape hatch. Before a fit is
attempted, `detector_scope_gate` and a finite, shape-matched dark are checked; each
refuses with `nothing_was_run`. `detector_scope_gate` is the only check a converged
fit cannot fool. The seed threshold rung is always reported.

**Honest status.** The output file must be newer than the run start. Otherwise a
`success` is downgraded to `status: "warning"` with `scientific_status:
"provisional"` and a `run_note`. Before this check, a stale
`refined_MIDAS_params*.txt` from an earlier run was reported as the current result.

`midas_calibrate_series` plans independent calibrations through the compute
planner. Calibration contracts (`load_calibration_contract`, `finalize_result`) bind
a query to declared facts and recorded native execution
([reference/CALIBRATION_CONTRACTS.md](reference/CALIBRATION_CONTRACTS.md)).

---

## Reports and provenance

`generate_run_report(run_dir)` (`apexa_report.py`) writes one self-contained HTML
file from whatever manifest a run left behind. It was built because a run's most
decision-relevant fact was recorded and never shown. `_calibrate_runner` writes
`at_bounds`: every refined parameter that ended on a search bound, with its
interval. In a 20-ID rotation series, 23 of 35 calibrations that passed the gate
(66%) had a parameter pinned to a bound, and nobody noticed. A railed fit and a
converged fit can produce the same residual.

**Verdict.** The report leads with PASS, LOOK or FAIL. A run whose gate passed while
a parameter railed (`_railed`: within 1% of either end of its interval; full-turn
angles excluded) renders **LOOK**, not PASS. The parameter-rail plate draws each
parameter's position inside its own bounds. Each finding carries the lever for that
specific failure: a railed tilt points to `tol_tilts_deg`, distortion to
`refine_distortion`, and Lsd to `lsd_tol_um` plus a wavelength check. At 20-ID a
railed tilt was read as a distortion problem, and the distortion ladder was tried
three times when widening the tilt tolerance was what freed it.

**One spec, two renderers.** `build_report()` produces a `ReportSpec` (findings,
plates, tiles, actions, provenance), shaped like the `beamreport` contract MIDAS is
converging on. `render_html()` writes the file. A file opened off disk has nothing
to call back to, so its actions are copy-to-clipboard. The tool also returns
`report_spec`, which the web UI renders with live action buttons
(`frontend/src/components/viz/ReportView.tsx`). No endpoint that executes an action
from a web page exists, deliberately. The report is offline-clean: plates are
matplotlib PNGs inlined as base64, because a CDN reference renders blank at the
`internal` tier. House style comes from
`knowledge_base/logbooks/Reconstruction_Reports.md` §7.

**Workflow plates.** `_plate_providers()` collects providers that read a run
folder's own output files. A provider returns plates, findings, tiles and metadata,
or `None` when the folder is not its kind of run.

| Provider | Keys on |
|---|---|
| `apexa_workflow_plates.ff_plates` | `[LayerNr_N/]Grains.csv`, columns resolved by name from the header (the file has widened several times) |
| `pf_plates` | `[LayerNr_N/]Output/voxel_grid.csv` |
| `tomo_plates` | `recon.tif`, `native/**/recon*.tif`, `center_sweep/*.tif` |
| `pdf_plates` | two-column `r(A) G(r)` tables |
| `series_plates` | `<frame>/*_lineout.xy` or a multi-frame `profiles.h5` |
| `apexa_nf_report.nf_plates`, `apexa_integration_plates.integration_plates`, `apexa_pattern_classify.classification_plates` | NF, single integration and classification runs |

**ESAF identity.** `apexa_experiment.py` reads an ESAF exported beside the data
(`esaf.json`/`.csv`/`.txt`/`.pdf`/`.docx`, searched at and above the run directory
by `find_esaf_file`) behind an `ESAFSource` interface. A web-service backend is
**planned**. The ESAF supplies the report header and the filename
(`report_filename`: ESAF id, sample, stage, scans and a timestamp, only the parts
that are known). `unique_path` never
overwrites an existing report. Unknown fields are omitted. With no ESAF, APEXA asks
rather than inventing values.

**Logbook.** `read_logbook` (`apexa_logbook.py`) tails the running beamtime log,
locally or over SSH, and drops a partial first entry so a fragment never inherits
the wrong timestamp. It does not reuse `remote_read_text`, which reads with
`head -c` and so returns the stalest part of a growing log. A web backend exists for
a shared document and fails closed below the `web` tier. Entries reach the report
verbatim, and any summary is labelled as generated. Skill:
`.agents/skills/apexa-report/SKILL.md`.

**ESAF from the database.** `DmESAFSource` (`apexa_experiment.py`) runs the APS Data
Management CLI `dm-get-esaf --display-format json` on the beamline's DM host, after
sourcing its setup script (`/home/dm/etc` on copland, station `1ID`; `/home/dm_id/etc`
on lyapunov, station `20ID`). A DM login is bound to one station and refuses other
beamlines, so `APEXA_ESAF_HOSTS` maps station to host. `DmESAFSource.search` finds an
ESAF from an experiment name with `dm-list-esafs` (name words against experimenters and
title, month against the experiment dates). It authenticates with the station's existing DM
login file, so APEXA holds no credential. `esaf_from_dm` keeps identity fields only (id,
title, status, sector, GUP, dates, PI and experimenter names); badges, e-mails, hazards
and materials never enter the record. It backs the `read_esaf` core tool and
`generate_run_report(esaf_id=...)`. The website `esaf.aps.anl.gov` is not used: it does
not resolve from the beamline hosts.

---

## Pattern classification and measurement planning

### Classifier

`classify_diffraction_pattern` (`apexa_pattern_classify.py`, numpy only) classifies
one calibrated 2-D frame. Rings are located from per-pixel R and η produced by
MIDAS's own forward geometry, so tilts, distortion and `ImTransOpt` are respected.
Every threshold is a named, provisional value in `THRESHOLDS`, returned with the
result. They are to be calibrated against a 2018 FF-HEDM answer-key study.

Decision tree:

1. **Below threshold.** No sharp peak and no broad feature exceeds
   `signal_sigma` × pixel noise: stop, no analysis.
2. **Amorphous.** Broad features only (FWHM ≥ `broad_fwhm_deg`): PDF or SAXS.
   Features below Q = `amorphous_q_min` (small-angle, beamstop, air), features on a
   falling slope rather than at a profile maximum, and all broad features when the
   median background shows an over-subtracted dark, are excluded and reported as
   warnings.
3. **Crystalline.** Sharp peaks are matched to the predicted rings of each declared
   phase (`ring_list`). Neighbouring rings are kept out of a ring's background, and
   the rings of absent phases are listed. For each measurable ring
   (`ring_metrics`):
   - **smooth**: noise-corrected azimuthal CV < `smooth_cv`. Powder/Rietveld.
   - **textured**: low-frequency variance share ≥ `texture_lowfreq` and
     median/mean ≥ `texture_median_mean`. Powder with texture.
   - **spotty**: otherwise. Grain-resolved HEDM.

**Resolved versus overlapped.** Spots can only be counted where the ring returns to
background between them. The same detection level decides both questions: if the
ring floor (median over azimuth) divided by the noise exceeds `spot_sigma`, the
"spots" are fluctuations on continuous diffraction. The ring is then marked
`overlapped` and no grain count is made from it. The floor's standard error comes
from the spread of 16 sector medians. Within two standard errors of the cut-off the
call is flagged `spot_counting_borderline`.

**Poisson coverage correction.** Randomly placed spots merge. With a fraction f of
the ring above threshold, the observed number of separate runs is n(1 − f), so
`n_spots_corrected = runs / (1 − f)`. It is computed only for resolved rings.

**Grain size, with explicit acceptance.** `grain_size_estimate` uses a diffracting
fraction p = m cos θ (a + 2ω/π)/2 for random texture, then N = n_spots /
(p · coverage) and d = (6V / πN)^(1/3). The angular acceptance a (divergence, mosaic
spread, energy spread) is never guessed. On a still frame with unknown acceptance
the estimate is unavailable. With rotation and unknown acceptance, the rotation
alone is used and the diameter is reported as a lower bound, with the correction
factor stated. Only resolved, overlap-corrected rings contribute.

### Ring-crowding planner

`plan_diffraction_measurement` uses `apexa_diffraction_limits.py` to decide before
measuring whether spots will be resolvable ring by ring. For N randomly oriented
illuminated grains, a ring of multiplicity m receives

    n = N · m · cos(θ) / 2 · (a + (2/π) · rotation)

spots, with a and the rotation in radians. The 2/π is the mean |sin η|, since a
rotation sweeps plane normals near the axis slowly. This rotation factor was checked
against MIDAS's forward model `midas-diffract` and agreed within one standard
deviation for pure rotation, for a still frame with acceptance, and for both.
Crowding scales with m cos θ / r, so the ring with the largest m/r saturates first.

| Mode | Isolation probability for a spot of width w on a ring of radius r |
|---|---|
| Summed or still image | exp(−2 n w / 2πr) |
| Rotation series (FF) | exp(−ρ · 2w_ω · 2w / 2πr), with spot density ρ = N m cos θ / π per radian |

`ring_crowding()` reports per-ring counts, isolated fractions and the largest grain
count that keeps `target_isolated` (default 0.9) of the spots free. `advise()`
recommends grain-resolved, grain-resolved with a smaller beam (the scaled beam is
checked against the station minimum when given), or powder. Every input not
supplied, such as spot width, spot ω extent or acceptance, is listed under
`assumptions` and never silently filled.

### Checking counts against a grain map

`validate_spot_counts` (`apexa_forward_validation.py`, `_forward_count_runner.py`)
tests a classification against an FF/NF grain map of the same sample.
`forward_interpreter()` picks the first interpreter that imports `midas_diffract`,
`midas_hkls`, `midas_stress` and `torch`: `APEXA_MIDAS_BIN` first, then APEXA's own.
The runner works as follows:

- The grain map is cut to the beam footprint. Illumination is bracketed as
  "centre" (grain centre in the beam) and "touching" (grain overlaps the beam).
- Grains are forward-modelled with `HEDMForwardModel`. Spots in the exposure window
  are merged at the measured spot width, as the classifier does.
- Spots are counted per ring over an acceptance grid (`DEFAULT_ACCEPTANCE`). An
  unknown window position is handled by spreading over `n_windows` positions.

`compare()` then fits the acceptance per ring. Agreement between rings
(`rings_agree`: at least two fits within a factor of two) tests the model, and the
fitted value can be passed back to the classifier. Overlapped rings are not
compared. More measured spots than the grain map can produce at any acceptance is
reported with testable candidate causes (beam tails, small grains missing from the
map, a split spot, wrong beam position) rather than explained away.

---

## Instrumentation and timing

`apexa_timing.py` writes JSONL rows to `~/.apexa/timing.jsonl` (`APEXA_TIMING_LOG`)
when `APEXA_SHOW_TIMING=1`. When the variable is unset the cost is one environment
read. When set, telemetry writes are best-effort and never raise.

| `endpoint` | Written by | Fields |
|---|---|---|
| active preset name (e.g. `argo`), or `custom` | `OpenAICompatProvider` | `query_id`, `model`, `attempt`, `http_status`, `elapsed_s`, `prompt_tok`, `response_tok`, `gen_tps`, `n_messages`, `n_tool_calls`, `temperature`, `empty`, `error` |
| `argo-chat` | `ArgoProvider` (legacy) | same schema |
| `<endpoint>-messages` | `StreamingAnthropicProvider` | adds real `ttft_s`, `tpot_ms` and usage-based token counts |
| `query` | `run_query` via `query_scope` | `agent`, `n_llm_calls`, `sum_llm_elapsed_s`, `n_tools`, `tool_elapsed_s`, `wall_clock_s`, cumulative tokens |

LLM rows record the endpoint actually used. An older version labelled every
OpenAI-compatible row with a fixed sidecar name, so benchmark traces could not
separate transports. Rows tagged `retry_*` or `drop_*` (a dropped parameter) are
excluded from per-query aggregation. Rows carry numbers, the model name and the
agent name only: no prompts, arguments, paths or usernames.
`scripts/analyze_timing.py` summarizes the log.

Separately, operational traces are always on (`apexa_observability.py`, SQLite at
`APEXA_TRACE_DB`, default `~/.apexa/runtime/traces.sqlite3`). They correlate query,
model call, tool call and subprocess through trace ids carried in MCP metadata, keep
the latest 20,000 events through a bounded background queue, and exclude content.
`/api/health/ready` returns 503 unless the servers in `APEXA_REQUIRED_SERVERS`
(default `core,midas`) are connected.

---

## FF-HEDM workflow graph

**Problem.** In one beamline transcript the open-ended agent loop ran a
deterministic laboratory procedure from free text. `midas_auto_calibrate` fired
three times on the same file. Specialist prompts that forbade questions meant the
loop never asked which calibrant to use. Steps ran out of order with no ring-overlay
or strain gate. The fix was to move sequencing out of the model and into code.

**Legacy FF graph (`apexa_ffhedm_graph.py`).** A LangGraph `StateGraph` over
`FFHEDMState`, dependency-injected with `execute_tool_call`, so every stage passes
through the chokepoint gates:

```
discover → select_calibrant → propose_folders → resolve_geometry → calibrate
  → verify_calibration ─(redo)→ resolve_geometry
  → inplane_tx → ring_overlay ─(redo)→ resolve_geometry
  → reconstruct → verify_grains → END
```

Human gates call `interrupt()`: working directory, calibrant choice, folder
proposal, missing geometry, uncertain calibration (error, missing residual, or
residual > 1 px, showing the refined Lsd/BC/energy), and a mandatory ring overlay
before reconstruction. The `calibrate` and `reconstruct` nodes skip work already
recorded as `ok` in state. That check is graph-level idempotency, separate from the
server's. `verify_grains` writes `APEXA_ffhedm_workflow.json`. Checkpoints are
durable by default (`AsyncSqliteSaver` at `~/.apexa/ffhedm_graph.sqlite`, plus a
state sidecar). `APEXA_FFHEDM_DURABLE=0` uses `MemorySaver`, and `APEXA_FFHEDM_DB`
relocates the store. An interrupted step is never rerun automatically.

**Current status.** Ordinary chat no longer routes to or resumes this graph: a
planning request or an unrelated "ok" can no longer approve a gate. Existing
checkpoints remain readable for inspected migration only. The graph has been
replaced by the shared reviewed-workflow runtime (`apexa_workflow_graph.py`,
`apexa_workflow_recipes.py`) with eight recipes: `calibration_integration`,
`ff_reconstruction`, `nf_reconstruction`, `pf_reconstruction`,
`powder_refinement`, `tomography`, `synthesis` and `alignment`. Preparation
validates exact stage arguments against the live MCP schemas and builds an
immutable plan, then stops at a review gate without running anything. Every
completed stage pauses for typed operator review (workflow id, revision, gate id,
approve/reject, request id). Chat text and model tool calls never count as approval.
LangGraph SQLite checkpoints own progression, and the `apexa_jobs.JobStore` owns
external effects: each stage's job key binds workflow id, plan hash and step id, so
a lost checkpoint never authorizes repeating a job that may have run. Unavailable
checkpoint storage refuses execution unless `APEXA_ALLOW_VOLATILE_WORKFLOWS=1`. The
store is `~/.apexa/workflows` (`APEXA_WORKFLOW_DIR`). `APEXA_WORKFLOW_MODE=graph`
makes the planner prefer these preparation tools. See
[User guide: reviewed multi-stage workflows](USER_GUIDE.md#reviewed-multi-stage-workflows).
The original LangGraph design spec is in git history (`docs/LANGGRAPH_FF_HEDM_SPEC.md`).

---

## Acquisition runtime

**In code today.** `apexa_acquisition_watcher.py` turns a live scan directory into
plans (`apexa_plan.APEXAPlan`, written as YAML with an `assumptions` provenance list
and a `perform_execution` gate) and, with `--execute`, into runs.

- **Completion.** Automatic execution needs a completion manifest appended by the
  trusted producer to a JSONL event log (`--events`, `--producer`). A quiet period
  alone produces review plans, never an execution. Each revision is a full
  snapshot: closed, exact `expected_frames`, per-file byte size, SHA-256, frame ids
  and HDF5 data location, plus every required correction (calibration, dark).
  Changed bytes need a new revision, reused ids with different content are refused,
  and only the highest delivered revision can start.
- **Durable store.** `apexa_acquisition.AcquisitionStore` and `apexa_jobs.JobStore`
  (SQLite under `APEXA_RUN_DIR`, default `~/.apexa/runs`) provide atomic admission,
  stable `run-<sha256>` ids, claim leases, persisted events and cancellation
  requests. The `running` state is persisted before an engine is invoked.
  Ambiguous outcomes become `uncertain` and are never retried automatically;
  `resolve()` records externally verified evidence. Input bytes are re-hashed at
  readiness, before execution and after the adapter returns.
- **Supported execution.** WAXS/SAXS/integration (whole files, one HDF5 data
  location, one explicit shared dark) through the idempotency-guarded
  `midas_integrate_series`, and powder submission. Powder runs stay `submitted`
  until the engine's own status is verified.

**Not implemented.** HEDM and calibration from the watcher (HEDM needs the reviewed
workflow), arbitrary frame subsets, per-frame dark maps, mixed container layouts,
automatic reconciliation of powder results into the wrapper run, and any
exactly-once guarantee for external engines. The plan file format is in
[reference/PLAN_SCHEMA.md](reference/PLAN_SCHEMA.md).

---

## Alignment runtime

**In code today.** `apexa_alignment_runtime.py` implements one recipe,
`diode_max_1d_scan`: a bounded 1-D grid, a Gaussian-plus-offset fit and a
quality-gated peak recommendation. It runs in three modes: deterministic
**simulation**, frozen-observation **replay** and read-only **shadow**. Shadow mode
persists one advisory request at a time and waits for an externally measured
observation. The `alignment` server's tools are `preflight_alignment`,
`run_alignment`, `get_alignment_status`, `resume_alignment`,
`submit_alignment_observation`, `stop_alignment` and `list_alignment_tasks`.

- State lives in `$APEXA_HOME/alignment/runtime.db` behind a renewable 30-second
  worker lease. Each proposal is committed before its observation, and each
  observation and its event are committed atomically.
- Runs bind the runtime source hash and the task YAML hash. A change fails resume
  with `recipe_changed`.
- A scan is `completed` only when the fit passes every check: finite parameters and
  covariance, R², interior peak, centre uncertainty, and FWHM as a fraction of the
  scan span. Results keep `hardware_alignment_verified=false` and
  `motion_executed=false`, and the application outcome stays `provisional`.
- `stop_alignment` stops this software's recommendations only. It cannot stop
  hardware.

**Not implemented.** Any hardware or live mode, which refuses. A commissioned motion
broker (authorization bound to a plan revision, fresh interlock state, physical
limits, an independent stop) is **planned** and is not exposed by any flag.
Bayesian optimization (Xopt) and the other task YAMLs are specifications only.

---

## Sessions and idempotency

**Sessions (`apexa_sessions.py`).** One `SessionStore` serves the CLI and web UI, at
`~/.apexa/sessions` (`APEXA_SESSION_DIR`; `SCHEMA_VERSION = 3`). `run_query` runs
each turn under `store.turn(name)`, a per-session process lock (`file_lock`).
`begin` records the query, `tool` records each tool result as it arrives, and
`finish` commits the model history, compacted summary, metadata, model and active
directory. An interrupted or failed turn is still finished, with an error note and
its recorded tool results kept. Model memory (structured messages and summary) is
stored separately from the display transcript, so restoring a transcript never
discards tool calls. Snapshots are written atomically. Workspace revisions reject
conflicting writes from another window. Legacy CLI JSON/JSONL and `web_threads`
records are imported without deletion.

**Idempotency (`_idempotency.py`).** The `@idempotent(tool, anchor, salient,
engine_identity=...)` decorator replays a verified earlier success:

- The key fingerprints input bytes (SHA-256, memoized by file identity), salient
  arguments and the engine identity.
- The manifest `.apexa_done.json` records nested outputs, which are re-verified
  before replay.
- Calls that share an output directory are serialized by an OS file lock across
  processes.
- `force`, `resume_from` and `APEXA_IDEMPOTENCY=0` bypass reuse.

When `engine_identity` returns `None`, reuse is disabled but write serialization is
kept. The four MIDAS decorators (`run_ff_hedm_full_workflow`,
`run_nf_hedm_reconstruction`, `midas_integrate_series`, `midas_auto_calibrate`)
deliberately return `None` for now, because their native, pip and legacy builds are
not yet represented by an immutable engine manifest. Repeated calls therefore rerun
rather than replay results that cannot be verified. Exactly-once decisions inside a
workflow come from the workflow checkpoints and the `JobStore`, not from this
decorator.

---

## Design decisions

| Decision | Failure that motivated it |
|---|---|
| Native `/v1` structured tool calls by default; preflight and fail-closed `APEXA_LLM_STRICT` | On the flattened `/chat/` text protocol, models narrated tool use instead of calling tools, and the regex guards built against that interrupted legitimate work. A silent fallback to the weaker transport could have gone unnoticed for weeks |
| Integrity checked by an execution ledger with exact preconditions | Prose-pattern guards fired regardless of what had executed ("thrash floor" cut off a real debugging session) |
| One chokepoint, human-approved deletion, process stop and batch submission, fail-safe deny | Irreversible actions on beamline scratch and on shared allocations. A per-path guard can be bypassed by another call path; one chokepoint cannot |
| Unknown-argument gate | An undeclared argument was silently dropped; the tool ran with its default while the model reported the requested value |
| Raw-data write gate | Following a manual's example, a PF run scattered intermediates into the detector data tree |
| `internal` network tier by default; web-only tools refused | The beamline host hung at startup on a HuggingFace request. A hang is not an exception, so `try/except` never fired |
| Route to native MIDAS (`APEXA_MIDAS_BIN`); `midas` extra opt-in | APEXA's `.venv` held a different `midas-calibrate-v2` version from the operator's verified environment, one of four causes of a void calibration |
| Single calibration-engine decision, feature-detected capability, freshness check | `"v2"` silently ran the v1 engine; missing capabilities and stale parameter files produced plausible-looking wrong results |
| Report verdict LOOK on a railed parameter | 66% of gate-passed calibrations in one series railed a parameter unnoticed; `status: success` cannot separate railed from converged |
| Fail-closed locality for remote execution | MIDAS writes beside its data, so a wrong-host run writes to the wrong place. Remote execution needs explicit or positive evidence |
| Per-tool SSH routing with the lint gate on the remote parameter file | Typed tools could not see remote data, so the agent hand-drove MIDAS and bypassed the handbook lint gate |
| Capsule injection triggered by results and raw commands, not only tool names | After a typed tool was blocked, the agent drove MIDAS by hand with no methodology loaded and walked into documented parameter traps |
| Guardrails from handbook data, not per-failure code | Hardcoded values (e.g. `MarginRadius=500`) drifted from the source of truth |
| Sequencing in a graph with typed review gates; chat never approves | The open loop re-ran calibration three times, never asked which calibrant, and skipped gates; a stray "ok" could resume a legacy gate |
| Reservations stay `uncertain` after owner death | Freeing capacity on a crash risks admitting the same CPUs, RAM or GPU twice while orphaned work still runs |
| Live scheduler limits over written guides | Facility guides disagreed with the server's real queue limits |
| Idempotent replay disabled without an engine identity | Old manifests must not replay results from an engine build that may have changed |
| Classifier and planner report assumptions and never guess acceptance | A still frame cannot fix the diffracting window; a guessed acceptance would make the grain size pure assumption |
| No Chinese-origin models, enforced in `select_provider()` | A policy that only guards the model picker is bypassed by one environment variable |

---

## Related documents

- [Install](INSTALL.md) · [User guide](USER_GUIDE.md) · [Developer guide](DEVELOPER_GUIDE.md)
- Reference specs: [execution policy](reference/EXECUTION_POLICY.md) ·
  [web runtime policy](reference/WEB_RUNTIME_POLICY.md) ·
  [calibration contracts](reference/CALIBRATION_CONTRACTS.md) ·
  [plan schema](reference/PLAN_SCHEMA.md) ·
  [powder refinement](reference/powder-refinement.md) ·
  [GSAS-II workbench](reference/gsas2-workbench.md)
