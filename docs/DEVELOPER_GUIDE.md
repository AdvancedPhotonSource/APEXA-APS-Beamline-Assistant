# APEXA developer guide

For contributors who add tools, servers, techniques or UI, and for maintainers.
It covers how to change the code. For why the code is shaped the way it is, see
[ARCHITECTURE.md](ARCHITECTURE.md). Installing and operating APEXA are covered in
[INSTALL.md](INSTALL.md) and [USER_GUIDE.md](USER_GUIDE.md).

When this guide and the code disagree, the code is right. Fix the guide in the
same change.

---

## Repository layout

The Python modules sit at the repository root because `servers.config`, the
launch scripts and the tests import them by those paths. Moving one means
migrating its imports and entry points as well.

| Path | What it is |
|---|---|
| `pyproject.toml`, `uv.lock`, `.python-version` | Dependencies, the locked set, and Python 3.13. CI installs with `uv sync --locked`. |
| `servers.config` | The MCP servers APEXA starts, one `name:path.py` per line. |
| `argo_mcp_client.py` | MCP client, tool registry, the CLI, and `execute_tool_call` (the single execution chokepoint). |
| `apexa_agents.py` | Agent loop (`AgentRunner`), providers, and the single-loop and legacy specialist agents. |
| `apexa_provider_openai.py`, `apexa_llm_endpoints.py`, `apexa_profiles.py` | LLM transport, endpoint presets and connection profiles. |
| `apexa_ledger.py` | `ToolLedger`: final-answer checks against what actually executed. |
| `apexa_toolsurface.py` | Progressive tool disclosure (`CORE_TOOLS`, `search_tools`, `load_tools`, capsule meta-tools). |
| `apexa_network.py` | Network tiers (`data` / `internal` / `web`) and `WEB_ONLY_TOOLS`. |
| `apexa_outcomes.py` | Maps a tool payload to an execution state and a scientific verdict. |
| `beamline_core_server.py` | `core` server: files, shell, SSH, X-ray calculations, logbook, batch jobs. |
| `midas_comprehensive_server.py` | `midas` server: calibration, integration, FF/NF/PF-HEDM, masking, reports and more. |
| `epics_motor_server.py`, `apexa_alignment_server.py` | `motor` and `alignment` servers. |
| `gsas2_server.py`, `tomo_server.py`, `synthesis_server.py` | `gsas2`, `tomo` and `synthesis` servers. Each routes to its own native interpreter. |
| `_*_runner.py` | Standalone scripts run in a subprocess under another interpreter (see [Running code in the MIDAS environment](#running-code-in-the-midas-environment)). |
| `_idempotency.py` | The `@idempotent` replay guard for heavy tools. |
| `apexa_data_guard.py` | Refuses writes into a raw-data `data/` tree. |
| `handbook_guardrails.py` | Handbook-sourced parameter lint and post-run output verification. |
| `skill_registry.py` | `SKILL_FOR_TOOL` map and `SKILL.md` loader. |
| `capsule_registry.py` | Reads the vendored technique capsules. |
| `apexa_lib.py` | Shared I/O helpers (images, MIDAS parameter files, manifests). Use it instead of writing new readers. |
| `web_server.py`, `apexa_desktop.py`, `gradio_ui.py`, `trame_ui.py` | Web server, desktop window, and two experimental UIs. |
| `launch.py`, `start_*.sh` / `.bat` / `.ps1` | Launchers. |
| `.agents/skills/<name>/SKILL.md` | Agent Skills: the procedure for each workflow. |
| `knowledge_base/` | RAG indexer (`index_knowledge.py`), hybrid retrieval, vendored capsules (`capsules/`), papers, logbooks, the Chroma index. |
| `frontend/` | React + TypeScript + Vite UI. `frontend/dist` is committed. |
| `tests/` | Python test suite and its versioned fixtures. Shared fixtures are in `conftest.py`. |
| `frontend/tests/` | Node tests, plus optional browser runners. |
| `scripts/` | Development and operations commands (capsule sync, knowledge health, smoke tests, setup). |
| `benchmark/` | APEXA-Bench task definitions and harnesses. See `benchmark/README.md`. |
| `docs/` | Documentation (see [Documentation](#documentation)). |
| `deploy/` | Service, proxy and scheduler configuration examples. |
| `parameter_templates/` | Starting MIDAS parameter files. |
| `servers/` | Legacy example servers. Not loaded unless listed in `servers.config`. |
| `.env.template` | Every `APEXA_*` setting with a one-line description. A test enforces this. |
| `remote_hosts.example.json`, `compute_targets.example.json` | Templates for the gitignored host and compute registries. |
| `.github/workflows/` | `quality.yml` (tests, types, lint, build) and `midas-capsule-sync.yml`. |

Local outputs do not belong in the checkout. Use `scratch/` (ignored) for
disposable work, `~/.apexa` (or `APEXA_HOME`) for application state, and an
explicit run directory for analysis output. Source data, credentials, generated
viewers and one-off validation bundles stay out of commits. The exceptions are
reviewed fixtures under `tests/` and `benchmark/`.

---

## Development setup

You need `uv`. CI pins uv 0.13.1. Node 24 is needed only for frontend work.

```bash
git clone https://github.com/AdvancedPhotonSource/APS-Beamline-Assistant.git
cd APS-Beamline-Assistant
uv sync                      # base install plus the dev group (pytest, pytest-asyncio)
cp .env.template .env        # then edit; see INSTALL.md
```

`uv run` uses `.venv` for you, so there is nothing to activate. The `dev`
dependency group is installed by default on a development machine. A beamline
install made with `uv sync --no-dev` leaves it out.

### Extras

The base install does not need the public internet. Add an extra only when you need it:

| Extra | Command | Use it when |
|---|---|---|
| `midas` | `uv sync --extra midas` | The host has **no** native MIDAS to route to, for example a dev laptop. Otherwise set `APEXA_MIDAS_BIN` instead. Not available on native Windows. |
| `mp` | `uv sync --extra mp` | You need `fetch_cif_from_mp` and the host has `APEXA_NETWORK=web`. |
| `alcf` | `uv sync --extra alcf` | You use ALCF inference presets. |
| `alignment` | `uv sync --extra alignment` | You work on Bayesian alignment or PV Access. |
| `extra` | `uv sync --extra extra` | You want optional scientific packages (pyFAI, plotly, VTK, ...). |

TomoPy, GSAS-II and the synthesis stack have no extra. They run in their own
interpreters: `APEXA_TOMO_PYTHON`, `APEXA_GSASII_PYTHON` and `APEXA_SYNTH_PYTHON`.

If you change a dependency, use `uv add <pkg>` (or edit `pyproject.toml` and run
`uv lock`) and commit `uv.lock` in the same change. CI fails when the two disagree.

### Running each interface from source

| Interface | Command | Notes |
|---|---|---|
| CLI | `./start_beamline_assistant.sh` | Reads `servers.config`, then runs `uv run argo_mcp_client.py <name:path> ...`. On Windows: `uv run python launch.py`. |
| Web UI | `./start_web_viewer.sh` | Serves `frontend/dist` from `web_server.py` on `APEXA_WEB_PORT` (default 8001). Rebuilds the bundle first if `frontend/node_modules` exists and sources are newer. |
| Desktop | `./start_desktop_ui.sh` | Runs `uv run python apexa_desktop.py`: the same FastAPI app in a pywebview window. |
| Gradio (experimental) | `./start_gradio_ui.sh` | Not a supported deployment target. |
| Trame (experimental) | `./start_trame_ui.sh` | Not a supported deployment target. |
| Frontend dev server | `cd frontend && npm run dev` | Vite on port 5173, proxying `/api`, `/local`, `/remote` and `/ws` to `localhost:8001`. Run `web_server.py` alongside it. |

A single server can be started on its own to check that it imports and
registers: `uv run python tomo_server.py`. It waits for MCP on stdio, so stop it
with Ctrl-C.

On a laptop without a reachable model gateway, set `APEXA_LLM_STRICT=0` so that
startup does not abort.

---

## Running tests

Run the same command CI runs:

```bash
APEXA_NETWORK=data APEXA_OFFLINE=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
MPLBACKEND=Agg PYTHON_DOTENV_DISABLED=1 \
uv run python -m pytest tests/ -q -ra
```

- `-ra` prints the reason for every skip. Read it, because a skipped test did not check anything.
- `PYTHON_DOTENV_DISABLED=1` keeps your personal `.env` out of the tests.
- Set `APEXA_HOME` and `APEXA_SESSION_DIR` to a temporary directory if you want test sessions kept out of `~/.apexa` (CI does this).
- There is no pytest configuration file. Async tests use `@pytest.mark.asyncio` from `pytest-asyncio`. The shared `tmpbase` fixture is in `tests/conftest.py`.
- A single file: `uv run python -m pytest tests/test_network_tiers.py -q`.

**How long it takes.** About 1,750 tests run in roughly 90 seconds on an
Apple M1 Max laptop. The slowest single tests take about 4 s. Nothing in the suite
needs a model, SSH, an IOC or the network. Model, engine and control calls are
stubbed, and the fixtures are synthetic. Do not add tests that need real
providers, SSH, acquisition or hardware to `tests/`.

### Tests that skip without optional software

| Skipped when absent | Tests | How to enable |
|---|---|---|
| MIDAS Python packages (`midas_stress`, `midas_diffract`, `midas_hkls`, `midas_calibrate_v2`, `midas_integrate_v2`) | `test_ff_nf_compare.py`, `test_forward_validation.py`, `test_calibration_engine.py`, `test_report_calibration_plates.py` | Use `uv sync --extra midas`, or put the package directories of a MIDAS checkout on `PYTHONPATH` (example below). |
| `torch` | parts of `test_report_calibration_plates.py` | Comes with the `midas` extra. |
| MIDAS manuals checkout | `test_handbook_skills.py` drift guards | Set `MIDAS_PATH` to a MIDAS checkout that has `manuals/`. `handbook_guardrails` also looks in `~/Git/MIDAS`, `~/MIDAS` and `/opt/MIDAS`. |
| Synthesis interpreter | `test_synthesis_runner.py` | Set `APEXA_SYNTH_PYTHON` to an env that has the synthesis stack. |
| macOS `sandbox-exec` | parts of `test_rotation_benchmark.py` | Runs only on macOS. |
| POSIX process semantics | process-group and signal tests | Skipped on Windows by design. |

To run the MIDAS-dependent pure-Python tests against a source checkout:

```bash
M=$MIDAS_PATH/packages
PYTHONPATH=$M/midas_stress:$M/midas_diffract:$M/midas_hkls \
APEXA_NETWORK=data PYTHON_DOTENV_DISABLED=1 MPLBACKEND=Agg \
uv run python -m pytest tests/test_ff_nf_compare.py tests/test_forward_validation.py -q -ra
```

Do not mock a crystallography or engine routine to turn a skip into a pass. If a
real dependency is missing, the test should skip. If a base dependency or a
portable fixture is missing, the test should fail.

### What CI checks

`.github/workflows/quality.yml` runs on pull requests, on pushes to `main`, and on
manual dispatch:

- **Offline Python tests** on Ubuntu, macOS and Windows: `uv sync --locked --group dev`,
  then `pytest tests/ -q -ra` with the offline settings above, then
  `scripts/platform_smoke.py`. The JUnit XML is kept for 14 days.
- **Frontend**: `npm ci`, `node --test tests/*.test.mjs`, `tsc -b --noEmit`,
  `eslint .`, and a `vite build` into a temporary directory. CI never rewrites
  `frontend/dist`.

These checks do not establish MIDAS, GSAS-II or TomoPy numerical accuracy, GPU
equivalence, or motor and interlock safety. A green run on another commit says
nothing about the commit you are deploying.

### The env-template test

`tests/test_env_template.py` scans every `.py` file outside `tests/`, `benchmark/`,
`frontend/`, `.venv/` and `manuscripts/` for quoted `"APEXA_..."` names. It fails
unless each one appears in the part of `.env.template` above the line
`RECOMMENDED SETTINGS`. If you add a setting, add a one-line description there in
the same change. The only exemptions are the internal names listed in `_INTERNAL`
in the test, and `APEXA_BENCH_*`.

---

## Adding a tool

A tool is an `async` function on an existing server, decorated with
`@mcp.tool()`. Servers use the MCP SDK 2.x class `MCPServer`. Write
`from mcp.server.mcpserver import MCPServer`, or for tracing, `from apexa_mcp import
TracedMCPServer as MCPServer`. The old `mcp.server.fastmcp.FastMCP` import fails on
`mcp>=2`.

### 1. Signature and docstring

```python
@mcp.tool()
async def estimate_widget(input_file: str, threshold: float = 0.5,
                          output_dir: str = "") -> str:
    """One line saying what this does and when to call it.

    Longer guidance for the model: preconditions, which tool to run first,
    what NOT to conclude from the result.

    Args:
        input_file: path to ... (units, expected format).
        threshold: ... (units; how to choose it).
        output_dir: where outputs go (default: beside the input, never in data/).
    """
```

- The **name, type hints and docstring are the model-facing contract.** The SDK
  builds the JSON schema from the signature and uses the docstring as the
  description. State units, preconditions, ordering and limits there.
- `execute_tool_call` refuses arguments the schema does not declare and returns
  `gate: "unknown_arguments"` with the accepted names. Renaming a parameter is
  therefore a breaking change for skills, prompts and benchmark tasks.
- Arguments named like paths (`file_path`, `param_file`, `data_file`, `result_folder`, ...)
  are turned into absolute paths at the chokepoint. Reuse those names where they fit.
- Return a JSON **string**: `return format_result({...})`. Each server defines
  `format_result`. Send logs to `stderr`, because stdout carries the MCP protocol.
- Long work must not block the event loop. Use `await asyncio.to_thread(...)`, or
  `apexa_subprocess.run(...)` for a child process that should be stopped and
  reaped when the call is cancelled or times out.

### 2. Report status honestly

Every payload carries `"tool"` and `"status"`. `apexa_outcomes.classify_result` reads
these fields, and the UI and the ledger depend on them:

| Situation | Payload |
|---|---|
| Refused before doing anything (bad input, gate, missing env) | `"status": "error"` or `"refused"`, `"nothing_was_run": True`, `"error"`, and a `"hint"` or `"fix"` |
| Needs a decision from the operator | `"status": "needs_input"`, `"nothing_was_run": True` |
| Ran, but the output cannot be trusted (stale file, a gate failed, railed parameter) | `"status": "warning"` and a `run_note`, or `gate_passed: False` / `scientific_verdict` |
| A dependency or host is missing | `"status": "resource_unavailable"` |
| Ran and failed after starting | `"status": "error"`, `"nothing_was_run": False` |

Two rules:

- Never relabel a failure that happened after work started as "not run". Never
  report success from an exit code alone. Check that the outputs exist and are
  **newer than the start of the run**.
- A result whose execution completed has `scientific_verdict: "unassessed"` until
  something checks it. A completed run is not a validated result.

### 3. Guard the output directory

In `midas_comprehensive_server.py`, call `_guard_output_dir` before the first
`mkdir`:

```python
refusal = _guard_output_dir("estimate_widget", output_dir)
if refusal:
    return refusal
```

Other servers call `apexa_data_guard.check_write_target(path, what=...)` directly,
as `synthesis_server._run_runner` does. The chokepoint applies the same check to
output-named arguments (`output_dir`, `result_folder`, `output_file`, ...), so use
those names for write targets. Operators can override the check with
`APEXA_ALLOW_DATA_WRITE=1`.

### 4. Heavy tools: `@idempotent`

For an expensive tool whose output directory identifies the run, add the replay
guard below `@mcp.tool()`:

```python
@mcp.tool()
@idempotent(
    tool="estimate_widget",
    anchor=lambda kw: kw.get("output_dir") or "",
    salient=lambda kw: {k: kw.get(k) for k in ("input_file", "threshold")},
    engine_identity=lambda kw: None,
)
async def estimate_widget(...): ...
```

The guard writes `<anchor>/.apexa_done.json`. An identical later call replays the
earlier result only if the recorded outputs still exist. `force=True`, a non-empty
`resume_from`, or `APEXA_IDEMPOTENCY=0` skips the replay. If `engine_identity`
returns `None`, reuse is disabled, so supply a real identity when you can establish
which engine build ran.

### 5. Network tier

If the tool needs the **public** internet, add it to `WEB_ONLY_TOOLS` in
`apexa_network.py` along with the service it calls. The chokepoint then refuses it
below the `web` tier, and the tool surface hides it. Also check
`apexa_network.tool_unavailable_reason(name)` inside the tool, so that a client that
skips APEXA's gating cannot hang on the network. ANL-internal access (Argo, ALCF,
SSH) does not count as web. Keep this list short.

### 6. Make it discoverable

The unified agent starts each turn with only `CORE_TOOLS` plus the meta-tools from
`apexa_toolsurface.py`. Every other tool is reached through
`search_tools` and `load_tools`:

- Search is lexical over name and description. Put the words a user would say in the docstring.
- If users ask for the tool with words that appear in neither, add a row to `_DOMAIN_HINTS`.
  Do not special-case a query in `search()`.
- Add a tool to `CORE_TOOLS` only if almost every turn needs it. Motor tools are
  deliberately left out.
- The legacy specialist agents (`APEXA_AGENT_MODE=legacy`) have explicit
  `tool_names` lists in `apexa_agents.py`. Add the tool there if a specialist should own it.

### 7. Map it to a skill

If a skill documents the procedure, add `"estimate_widget": "<skill-dir>"` to
`SKILL_FOR_TOOL` in `skill_registry.py`. That map is used for the per-specialist
preload, for the first-use stage injection (`APEXA_STAGE_GUARDRAILS`), and for
`recommend_workflow`. Write the skill if none exists (see
[Techniques, skills and the knowledge base](#techniques-skills-and-the-knowledge-base)).

### 8. Tests

Add `tests/test_<area>.py`. The pattern used across the suite:

```python
import asyncio, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import synthesis_server as S

def test_refuses_without_input(monkeypatch):
    monkeypatch.setattr(S, "_run_runner", lambda *a, **k: {"status": "success"})
    out = json.loads(asyncio.run(S.synth_ingest_xy([], 0, 0, 0, 2.3)))
    assert out["status"] == "error"
```

Cover at least: argument plumbing, the refusal paths (`nothing_was_run`), the
data-dir guard, and output freshness. Use synthetic fixtures. If a test needs an
engine, it should `pytest.importorskip` that engine and run it for real.

---

## Adding a server

Add a server when the tools need their own dependencies or interpreter, or have a
separate failure boundary. Otherwise add tools to an existing server.

### 1. Write the server

The minimal shape follows `synthesis_server.py`:

```python
#!/usr/bin/env python3
"""APEXA Widget MCP Server — one paragraph: scope, whose methods, what it never does."""
import asyncio, json, logging, os, subprocess
from pathlib import Path
from typing import Any, Dict, List

from mcp.server.mcpserver import MCPServer   # or: from apexa_mcp import TracedMCPServer as MCPServer

logging.getLogger("mcp").setLevel(logging.WARNING)
mcp = MCPServer("APEXA Widget")

# Load configuration from .env before reading any APEXA_* variable (see below).
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except Exception:
    pass

import apexa_data_guard as _data_guard

WIDGET_PYTHON = os.environ.get("APEXA_WIDGET_PYTHON", "")
_RUNNER = str(Path(__file__).resolve().parent / "_widget_runner.py")


def format_result(result: dict) -> str:
    return json.dumps(result, indent=2)


@mcp.tool()
async def widget_inspect(path: str) -> str:
    """..."""
    if not WIDGET_PYTHON or not Path(WIDGET_PYTHON).exists():
        return format_result({"tool": "widget_inspect", "status": "error",
                              "nothing_was_run": True,
                              "error": "Set APEXA_WIDGET_PYTHON to ... (see docs/...)."})
    ...


if __name__ == "__main__":
    mcp.run()
```

**Why `load_dotenv`.** If an MCP client launches a server with the SDK default
(`env=None`), the server receives only a small OS allowlist (HOME, PATH, USER, ...).
Operator settings exported in a shell never reach it. APEXA's own client passes
`env=dict(os.environ)` (`argo_mcp_client.py`, `_connect_one_server`), but servers
are also launched by exported MCP launchers, benchmark harnesses and other
clients. Each server therefore reads `.env` itself. `load_dotenv` never overrides
a variable that is already set. `core`, `midas`, `gsas2`, `tomo` and `synthesis`
all do this.

Other conventions:

- Missing software produces a structured error and never a crash at import time.
  Import heavy packages inside the tool, or run them in a runner subprocess.
- Do not do network I/O at import time. A blocked network call does not raise, so
  the server never comes up. This is the offline-hang class: gate any such call
  on `apexa_network`.
- Add every new `APEXA_*` variable to `.env.template` (enforced by the test).

### 2. Register it

Add a line to `servers.config` with a comment that says what the server needs:

```
# Widget analysis. Needs APEXA_WIDGET_PYTHON (see docs/...). Missing env -> structured error.
widget:widget_server.py
```

`start_beamline_assistant.sh` and `launch.py` skip comment lines and report a path
that does not exist. The web server and desktop app use the same file.

### 3. Check it

```bash
uv run python widget_server.py                 # imports and waits on stdio; Ctrl-C
./start_beamline_assistant.sh                  # the server connects; its tools are registered
```

Then add `tests/test_widget_server.py` (see `tests/test_synthesis_server.py`), and
document the setup in the appropriate guide (see [Documentation](#documentation)).
If the server's tools belong to a technique, make sure
`capsule_registry.technique_for_tool` maps them (it derives the technique from
tokens in the tool name), so that the scope gate and capsule injection apply.

---

## Running code in the MIDAS environment

APEXA's `.venv` is not the MIDAS environment. **APEXA routes to a native MIDAS
install and does not bundle one.** The operator points `APEXA_MIDAS_BIN` at the
`bin/` of a checked MIDAS pip environment. A second, different `midas-suite` in
APEXA's `.venv` is how a calibration once ran an older `midas-calibrate-v2` than
the one the operator had validated.

### The runner pattern ("regime 3")

Code that needs MIDAS (or torch, gemmi, TomoPy, GSAS-II) goes in a standalone
runner script that runs as a subprocess under the right interpreter:

| Runner | Interpreter | Called from |
|---|---|---|
| `_capability_runner.py` | `APEXA_CAPABILITY_PYTHON`, else APEXA's own | `midas_comprehensive_server._run_capability_runner` |
| `_forward_count_runner.py` | first that imports the MIDAS forward model: `APEXA_MIDAS_BIN/python`, then APEXA's own | `apexa_forward_validation.forward_interpreter` |
| `_calibrate_runner.py` | probed by `_calibration_interpreter()` (`APEXA_MIDAS_BIN` first) | `midas_auto_calibrate` |
| `_report_geometry_runner.py` | `apexa_calib_plates.geometry_interpreter()` | calibration report plates |
| `_tomo_runner.py`, `_synthesis_runner.py` | `APEXA_TOMO_PYTHON`, `APEXA_SYNTH_PYTHON` | `tomo_server`, `synthesis_server` |

A runner follows these rules:

1. **No APEXA imports.** It must run under a foreign interpreter that has none of APEXA's packages.
2. **Lazy imports per subcommand**, so one missing package breaks only its own path.
3. **One JSON object on stdout**, with diagnostics on stderr. On a missing engine,
   print a payload that says so (for example `midas_unavailable: true`) rather than a traceback.
4. It is a real file, not a `python -c` string, so it can be linted, tested,
   compared against the handbook, and shipped to a remote host.

The caller:

1. **Chooses the interpreter by probing for the capability, not by a version pin.**
   Run `[exe, "-c", PROBE]` and cache the result. If `APEXA_MIDAS_BIN` is unset, say so in the error.
2. **Runs with a clean environment:** `env=dict(os.environ)`. Add `-I` and
   `PYTHONNOUSERSITE=1` when the working directory may contain data files.
3. Parses stdout as JSON and turns every failure into a structured status.

### Why not `get_midas_env()`

`get_midas_env()` builds the environment for MIDAS **C binaries** and the legacy
MIDAS scripts. It puts `APEXA_MIDAS_BIN` and the C build's `bin/` first on `PATH`,
removes conda from `PATH` (the equivalent of `conda deactivate`), sets `MIDAS_PATH`,
and prepends `MIDAS/utils` and GSAS-II to `PYTHONPATH`. That injection breaks the
pip torch stack (an h5py/libhdf5 symbol mismatch). Pip-based runners therefore use
the clean environment.

Neither path sets `DYLD_LIBRARY_PATH` or `LD_LIBRARY_PATH`. The C binaries carry
`@rpath`. Overriding the library path breaks h5py.

`midas_search_path()` mirrors `get_midas_env()`'s `PATH`, so `shutil.which()` agrees
with what will execute. Forward simulation (`ForwardSimulationCompressed`,
`simulateNF`) and the legacy calibration need a built MIDAS clone (`MIDAS_PATH`).
Everything else runs from the pip environment.

### Remote data

If a tool's input lives on another host, run it there with
`_run_midas_maybe_remote` and `apexa_remote_exec.decide_exec_host`, which decide
locality fail-closed. A tool that is not routed yet must **refuse** remote input
with `nothing_was_run`. It must not run on the wrong host, because MIDAS writes its
outputs next to the data. See [ARCHITECTURE.md](ARCHITECTURE.md) and
`docs/REMOTE_EXECUTION.md`.

---

## Adding a gate or check

### Where it goes

Every tool call from every path goes through
`APEXAClient.execute_tool_call` in `argo_mcp_client.py`. That includes native
tool calls, the text protocol, the orchestrator fast path and the workflow
graph. A rule that must never be violated goes there, as a section of that method.
The current order:

1. workflow ownership (`pending_workflow_denial`)
2. network tier (`tool_unavailable_reason`)
3. unknown arguments (`unknown_tool_arguments`)
4. path normalisation and the calibration contract
5. deletion (`_is_delete_command`), process stop, batch submission (human approval)
6. raw-data write (`apexa_data_guard`)
7. technique scope (`capsule_registry.scope_conflict`, when `APEXA_BEAMLINE` is set)

Rules specific to one tool and one parameter file belong in the server instead.
Examples are the handbook lint that `run_ff_hedm_full_workflow` runs before
dispatch, and `_guard_output_dir`.

### How a gate behaves

- **Fail-safe deny for irreversible actions.** No approval callback, a callback
  that raises, a timeout, or anything other than yes all mean the action does not
  run. Approval comes from `self.permission_callback`, which `run_query` sets for
  each query: stdin y/N in the CLI, a `confirm_required` WebSocket round trip in the
  web UI. Interfaces without a channel (Gradio) deny.
- **The refusal is a tool result, not an exception.** Return a string or JSON that
  says the tool did not run and tells the model not to claim success
  (the existing gates return text such as `Deletion NOT run (...)`, or `nothing_was_run: True` with a `gate` name).
- **Base the gate on facts, not prose.** Fire on the tool name, the arguments or
  recorded state. Never fire on a regular expression over the model's text.
- **Fail-open only for advisory checks**, and say so in a comment. A broken
  registry must not wedge a legitimate run. A broken deletion check must deny.
- Add an operator override only when there is a real need, name it `APEXA_*`, and
  document it in `.env.template`.

Add the matching test next to `tests/test_tool_argument_gate.py`,
`tests/test_data_write_gate.py` or `tests/test_network_tiers.py`.

### Final-answer checks: the ledger

`apexa_ledger.ToolLedger` records every dispatch and result in a turn.
`check_final_answer` reports violations, each with an exact precondition:

| Code | Fires only when |
|---|---|
| `unexecuted_tool_calls` | the model emitted calls that never reached the chokepoint |
| `zero_execution_claim` | the ledger is empty *and* the answer cites concrete paths |
| `ungrounded_paths` | a path in the answer appears in no tool output and no user message |

`AgentRunner` makes a bounded number of correction attempts. After that, the
answer ships flagged. A new check must have the same property: a precondition
taken from recorded execution state, so that a turn that really ran its tools is
never interrupted. Tests are in `tests/test_ledger.py`.

### Handbook checks

Parameter lint lives in `handbook_guardrails.py` and is driven by data. A new
relational trap is one cited entry in `_curated_relational`. A µm-versus-pixel key
goes in `_UM_FLOOR_KEYS`. A (min, max) pair goes in `_BOUND_PAIRS`. Each entry
cites the handbook section it comes from. Do not add a per-failure `if` in a
server. Output checks after a run go in `verify_ff_outputs`.

---

## Techniques, skills and the knowledge base

Three layers, from always present to on demand:

| Layer | Location | Loaded |
|---|---|---|
| Technique capsule (spine, halt conditions, phases) | `knowledge_base/capsules/<technique>/` | injected the first time a technique is detected in a turn; `learn_technique` / `open_phase` |
| Skill (the exact procedure for one workflow) | `.agents/skills/<name>/SKILL.md` | preloaded for specialists; injected when its tool first fires |
| RAG (rationale and depth) | Chroma index built from `knowledge_base/` | `query_hedm_knowledge` |

### Capsules from MIDAS

MIDAS publishes one doc set per technique under `manuals/<technique>/`. APEXA keeps
a pinned copy:

```bash
uv run python scripts/sync_midas_capsules.py --check --midas /path/to/MIDAS   # report drift; exit 0 none, 1 drift, 2 error
uv run python scripts/sync_midas_capsules.py --midas /path/to/MIDAS           # vendor + rewrite _pin.json
```

- A directory is a capsule when it has `README.md` **and** `ENVELOPE.md`. A new MIDAS
  technique is picked up automatically. `.md`, `.txt` and `.py` files are copied
  (the `.py` files are capsule gates such as `calibrate-integrate/floorcheck.py`).
  So is the matching `.claude/skills/<name>/SKILL.md` from MIDAS.
- `knowledge_base/capsules/_pin.json` records the MIDAS commit and per-file hashes.
  Read it to find which commit is vendored. Do not trust a commit quoted in prose.
- Files that were removed upstream are pruned. Capsule directories that exist only
  in APEXA (for example `beamline-alignment`, `powder-refinement`) are not
  touched, because the script only walks upstream capsules.
- `.github/workflows/midas-capsule-sync.yml` runs `--check` every Monday. On drift
  it opens or updates a PR from `auto/midas-capsule-sync`. It never pushes to
  `main`. Review the manual diff before merging, because these files are analysis
  instructions.
- Do not edit vendored capsule files by hand. The next sync overwrites them. Fix
  them upstream in MIDAS.

### Adding a technique

1. Get a doc set that follows the capsule contract: `README.md` spine (scope gate,
   halt conditions, hard rules and traps table, ordered phases), `ENVELOPE.md`,
   and the `phase-*.md`, `DIAGNOSIS.md`, `PARAMETERS.md`, `LAB_NOTEBOOK.md` and
   `RUNBOOK.md` it needs.
2. If MIDAS owns the technique, land it in MIDAS `manuals/` and run the sync.
   Otherwise create `knowledge_base/capsules/<technique>/` in APEXA.
3. Check that `capsule_registry` parses it:
   ```bash
   uv run python -c "import capsule_registry as c; print(c.available_techniques()); print(c.order('<technique>'))"
   ```
   `order()` accepts the four ORDER formats already in use. If yours parses empty,
   make the doc match one of them rather than adding a parser branch.
4. A `PARAMETERS.md` table gives the technique the generic parameter lint through
   `handbook_guardrails.load_param_facts`.
5. If the tool names do not reveal the technique, extend `technique_for_tool` and
   `technique_for_command`. If the data can be recognised, extend
   `_TECHNIQUE_SIGNATURES` in `midas_comprehensive_server.py`.
6. Add a skill and the `SKILL_FOR_TOOL` rows. Re-index.

APEXA generates only declarative files (doc sets, `SKILL.md`). A technique that
needs a new executable is a tool for a human to write and review. Generated code is
never run unreviewed. The proposal for agent-authored capsules is in
`docs/TECHNIQUE_SELF_AUTHORING.md`.

### Skills

A skill is `.agents/skills/<name>/SKILL.md`: YAML front matter (`name`,
`description`, `compatibility`, `metadata`) followed by the procedure, with exact
flags, units, output names and traps. Copy an existing one, for example
`.agents/skills/midas-mask/SKILL.md`. `skill_registry.load_skill_text` removes the
front matter before injection, so put what the model needs in the body.

### Re-indexing RAG

`capsule_registry` reads the `.md` files directly, so capsule injection works as
soon as a change merges. Only `query_hedm_knowledge` needs a rebuilt index:

```bash
APEXA_OFFLINE=1 uv run python knowledge_base/index_knowledge.py
uv run python scripts/check_knowledge.py --output /path/to/health-receipt.json
```

- Rebuild when the source documents, capsules, embedding model, chunking or source
  location change.
- The indexer writes a new collection and publishes
  `knowledge_base/data/hedm_knowledge-active.json` atomically. If it fails, the
  previous generation stays active.
- `index_capsule` indexes `README.md`, `phase-*.md`, `ENVELOPE.md`, `DIAGNOSIS.md`,
  `PARAMETERS.md` and `LAB_NOTEBOOK.md`. It leaves out `RUNBOOK.md`, which holds
  host and version state that changes.
- The embedder identity (`APEXA_EMBED_MODEL`, `APEXA_EMBED_REVISION`, ...) must be the
  same at index time and query time. Pinning and staging are in
  `docs/RETRIEVAL_MAINTENANCE.md`.
- `check_knowledge.py` runs real retrieval queries and exits non-zero on failure.
  It makes no LLM calls.
- The CI capsule sync does **not** regenerate the index. Re-index on each host after
  merging.
- A dense or hybrid retrieval change must beat the current default in
  `scripts/retrieval_ablation.py` before the default changes. Never adopt a
  re-ranker or embedder that `apexa_model_policy.py` rejects.

---

## Frontend

React 19 + TypeScript + Vite + Tailwind 4, in `frontend/`.

```bash
cd frontend
npm ci                       # exact lockfile install
npm run dev                  # dev server :5173, proxies to web_server.py on :8001
node --test tests/*.test.mjs # state/transport/markup tests (Node 24)
./node_modules/.bin/tsc -b --noEmit
npm run lint
npm run build                # tsc -b && vite build -> frontend/dist
```

### The committed bundle

`frontend/dist` is **committed** (`.gitignore` re-includes it), so beamline hosts
can serve the UI without Node. When you change anything under `frontend/src` or
`frontend/public`, or the package or Vite config:

1. Run `npm run build`.
2. Stage the deleted old hashed files in `frontend/dist/assets/`, the new ones, and
   `frontend/dist/index.html`, in the same commit as the source change.

`start_web_viewer.sh` decides the bundle is stale when any file under `frontend/src`
or `frontend/public`, or any config file, is newer than `frontend/dist/index.html`.
It rebuilds only when `frontend/node_modules` exists. Otherwise it serves the
committed bundle and prints a note. A fresh clone does not preserve file times,
so that note is expected on a host without Node. Keeping `dist` current is your job.

### Theming

Colours, radii and motion are CSS custom properties named `--apexa-*` in
`frontend/src/index.css`. Shared tokens are on `:root`. The themes are
`[data-theme="dark"]`, `[data-theme="light"]` (also used when no attribute is set)
and `[data-theme="midnight"]`. `AppShell.tsx` sets `data-theme` on `<html>` from
`stores/themeStore.ts`, which stores the choice in `localStorage` under
`apexa-theme` and defaults to `light`.

- Use the `--apexa-*` tokens in components, not literal colours. A new colour is a
  new token defined in every theme block.
- Light mode also remaps some Tailwind `zinc` utilities with overrides. Check new
  components in all three themes.
- Report views (`ReportView.tsx`) also respect `prefers-color-scheme`. HTML reports
  that APEXA writes to disk must be offline-clean: inline assets, no CDN references.

### Performance limits

The UI caps what it mounts at once: 60 messages per page, 24,000 characters and
12 tool results per message before "show more", 60 results per gallery page, and
100 directory entries per request (the API maximum is 500). Workspace saves send
PATCHes that refer to unchanged artifacts by reference. Keep any new list or
large payload view bounded and paged in the same way. The optional Playwright
browser runners (`frontend/tests/browser-*.mjs`) and how to run them are in
`docs/FRONTEND_PERFORMANCE.md`. They are not part of CI.

---

## Documentation

### The doc set

| File | Contents |
|---|---|
| `README.md` | What APEXA is, a quick start, and links. |
| `docs/INSTALL.md` | Installing, configuring and deploying, including offline hosts. |
| `docs/USER_GUIDE.md` | Operating APEXA: interfaces, workflows, settings. |
| `docs/ARCHITECTURE.md` | How it works and why: transport, ledger, gates, tiers, capsules. |
| `docs/DEVELOPER_GUIDE.md` | This file. |
| `CHANGELOG.md` | User-visible changes. |
| `docs/reference/` | Six formal specs the guides link to for field-level detail: execution policy, web runtime policy, calibration contracts, plan schema, powder refinement, GSAS-II workbench. |

New documentation goes into one of these files. Do not add new top-level files or
new loose files in `docs/`. Add to `docs/reference/` only for a formal contract
(a schema or policy that code enforces field by field), and link it from the guide
section it belongs to. Dated audits, reviews and plans do not go in the repo; their
conclusions go into the guide and the history stays in git. A skill or capsule
procedure belongs in its `SKILL.md` or capsule, not in a guide.

The architecture figure is generated: `python docs/assets/architecture.py --refresh`
recounts servers, tools, capsules and skills into `docs/assets/architecture_counts.csv`
and redraws `architecture.{pdf,png,svg}`. Rerun it when a tool or server is added.

Write docs as short steps, code blocks and tables. Every command, file and
environment variable you mention must exist. Check with `grep` or `ls`. Do not
put personal names, accounts or host-specific personal paths in committed docs.

### MkDocs

`mkdocs.yml` defines the site (Material theme). MkDocs is not a project
dependency, so supply it for the run:

```bash
uv run --with mkdocs-material mkdocs serve    # live preview on :8000
uv run --with mkdocs-material mkdocs build    # static site in site/
```

`build_docs.sh` and `serve_docs.sh` call `uv run mkdocs` directly. They work only
if MkDocs is already installed in the environment. When you add or rename a page,
update `nav:` in `mkdocs.yml`.

### Figures

Every figure follows the house figure standard:

- Save **`.pdf` + `.png` (300 dpi) + `.svg`** from the same script.
- Keep text as text: `matplotlib.rcParams["svg.fonttype"] = "none"` and
  `matplotlib.rcParams["pdf.fonttype"] = 42`. Do not use `imshow` or
  `rasterized=True` for line art. Raster is acceptable only for real images and heatmaps.
- **Load the data from a committed file** next to the script (CSV, `.xy`, ...).
  Do not write numbers into the plotting script. Derive states such as rejected or
  outlier points from the data. Use one source per quantity within a panel.

```python
fig.savefig(base + ".pdf")
fig.savefig(base + ".png", dpi=300)
fig.savefig(base + ".svg", format="svg")
```

---

## Commits and releases

### Workflow

- `main` is the integration branch. Work on a short-lived branch and open a pull
  request into `main`. The `Quality` checks (offline Python tests on three operating
  systems, and the frontend job) must pass. Making them required is a
  branch-protection setting. Adding the workflow does not do it.
- Optional: GitHub CLI (`brew install gh` on macOS, or
  `winget install --id GitHub.cli -e` on Windows), then `gh auth login` and
  `gh pr create --base main --head <branch>`.
- Commit messages: imperative summary line, optionally prefixed with the area
  (`calibration: ...`, `classify: ...`). The body says why.
- Before committing, inspect `git status --short` and `git diff --cached --stat`.
  Stage files explicitly: source, tests, docs and the matching `frontend/dist`
  build. Do not use blanket `git add -A` or deletion commands. Ignored directories
  can hold beamtime work that cannot be replaced.
- Commit `uv.lock` with any dependency change, and `frontend/package-lock.json`
  with any npm change.

### No secrets in committed files

- `.env`, `*.env` (except `.env.template`), `remote_hosts.json` and
  `compute_targets.json` are gitignored. Keep them that way. Commit the
  `*.example.json` templates and placeholder values only.
- Personal LLM keys belong in the OS keyring (`apexa_profiles`), never in `.env` or code.
- Logs, session payloads, scheduler receipts and test receipts stay out of Git.
  Keep them in CI artifacts or in a directory outside the checkout.

### CHANGELOG

`CHANGELOG.md` loosely follows Keep a Changelog:

- Add entries under `## [Unreleased]` as `### Added — <subject>`,
  `### Changed — <subject>`, `### Fixed — <subject>`, `### Removed — <subject>`, or
  `### Experimental`. Below the heading, use bullets that name the tool, file or
  setting and say why the change matters to an operator.
- To cut a release, rename `[Unreleased]` to `## [x.y.z] — YYYY-MM-DD`, start a new
  empty `[Unreleased]`, and update `version` in `pyproject.toml` to match.
  Until 1.0.0, breaking changes may land in minor versions.
- A release involves no publication or beamline installation step from CI.
  Deploying to a host is a separate, explicit operator action (see
  [INSTALL.md](INSTALL.md)).

### Benchmarks

`benchmark/` holds APEXA-Bench: task definitions, safety scenarios and harnesses.
`uv run python benchmark/eval_harness.py --dry-run` and
`uv run python benchmark/eval_safety.py --mock` run without credentials. If you
rename a tool or parameter, update the task files that reference it. Large
generated results are ignored. See `benchmark/README.md`.
