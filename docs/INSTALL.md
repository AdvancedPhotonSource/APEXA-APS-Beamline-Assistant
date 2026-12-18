# Installing, configuring and deploying APEXA

This guide is for the person who sets APEXA up: a beamline operator or IT staff
member installing it on a beamline host (often one with no public internet,
such as `copland`), a laptop, a Windows machine, or a shared multi-user host.
It assumes you are comfortable on Linux or macOS. It does not assume you know
how APEXA works inside.

Other guides:

| For | Read |
|---|---|
| Using APEXA in an experiment (commands, workflows, sessions) | [USER_GUIDE.md](USER_GUIDE.md) |
| How it works and why (agents, ledger, guardrails, tool surface) | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Adding tools, servers or techniques; running the tests | [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md) |

When this guide and the code disagree, the code is right. The authoritative list
of settings is `.env.template` in the repository root.

---

## Quick start

On a Linux or macOS host that can reach the Argo gateway (ANL network or VPN):

```bash
git clone https://github.com/AdvancedPhotonSource/APEXA-APS-Beamline-Assistant.git
cd APEXA-APS-Beamline-Assistant
uv sync --locked          # install the pinned dependency set from uv.lock
./setup_user.sh           # pick the LLM, network tier and MIDAS location; writes .env
./start_web_viewer.sh     # web UI at http://localhost:8001
```

Or start the terminal interface with `./start_beamline_assistant.sh`.

`./setup_user.sh` (Windows: `.\docs\setup_user.ps1`) is an interactive wizard
(`scripts/setup_user.py`). It:

1. asks for the access type. ANL Argo is the default; you then enter your ANL
   username and pick a model;
2. asks for the network tier (`APEXA_NETWORK`), the native MIDAS `bin/`
   directory (`APEXA_MIDAS_BIN`), an optional MIDAS clone (`MIDAS_PATH`), and
   whether the agent may run analysis shell commands
   (`APEXA_ALLOW_UNSANDBOXED_COMMANDS`, default `0`);
3. shows a summary and writes nothing until you confirm. Enter, `y` or `yes`
   saves; `n` or `no` cancels.

Other forms of the command:

| Command | Effect |
|---|---|
| `./setup_user.sh --connection-only` | Change only the LLM connection; keep runtime settings |
| `./setup_user.sh --options` | List the connection mechanisms; changes nothing |
| `./setup_user.sh --mcp-config codex` / `claude` | Print an MCP config so an official Codex or Claude Code client can call APEXA's analysis tools (see [Multi-user and shared deployments](#multi-user-and-shared-deployments)) |

The wizard makes no network calls, installs nothing and imports no scientific
engine. It does not probe the network: it offers a default tier (`internal` for
Argo and ALCF, `web` for personal API keys, `data` for Ollama), and you must
correct it if it is wrong for the host. A new `.env` starts as a copy of
`.env.template`. In an existing `.env`, the wizard keeps every setting it does
not ask about. Enter `-` at a prompt to clear an optional setting.

Verify the install before the first real session:

```bash
uv run --no-sync python scripts/platform_smoke.py   # storage, child processes, HTTP assets (offline)
uv run python scripts/gate0_llm_smoke.py            # Argo: multi-turn structured tool calling
uv run python scripts/runtime_readiness.py          # inventory of configured servers and packages
```

Then, inside APEXA, ask it to run `validate_midas_installation`. That tool
reports each MIDAS route separately (see [MIDAS runtime](#midas-runtime)).
These checks confirm that the software is installed and can be reached. They do
not show that a reconstruction is scientifically correct. Do that by running a
known small reference dataset on the host.

---

## Requirements

| Item | Requirement | Notes |
|---|---|---|
| OS | Linux or macOS; native Windows for the coordinator only | MIDAS reconstruction does not run on native Windows (see [Windows](#windows)) |
| Python | 3.13 or newer (`requires-python` in `pyproject.toml`; `.python-version` pins `3.13`) | `uv` installs a matching Python if none is present. Stage it on an offline host |
| Package manager | [`uv`](https://docs.astral.sh/uv/) | Use `uv sync --locked`. `uv run` uses `.venv` automatically, so you never activate it yourself |
| LLM access | One endpoint that supports structured tool calling | At ANL this is Argo: ANL account plus ANL network or VPN |
| MIDAS | A native `midas-suite` pip environment, or the `[midas]` extra | See [MIDAS runtime](#midas-runtime) |
| Node.js / npm | Only to rebuild the web frontend | The built bundle `frontend/dist` is committed |
| SSH client | Only for remote analysis hosts or batch queues | Key-based login required |
| EPICS `caget`/`caput` | Only for the motor server | Must be on `PATH`, with reachable IOCs |
| Disk | The knowledge-base embedder is about 0.5 GB | Stage it on offline hosts (see [Network tiers and offline hosts](#network-tiers-and-offline-hosts)) |

### Optional dependency sets (`pyproject.toml`)

| Extra / group | Install with | Use it when |
|---|---|---|
| `midas` | `uv sync --locked --extra midas` | The host has **no** native MIDAS to point at (dev laptop). Excluded on Windows |
| `mp` | `uv sync --locked --extra mp` | Web-capable host that wants Materials Project CIF fetch (`fetch_cif_from_mp`) |
| `alcf` | `uv sync --locked --extra alcf` | ALCF Inference Service presets (`globus-sdk`) |
| `alignment` | `uv sync --locked --extra alignment` | Bayesian beamline alignment (`xopt`, `pvapy`); see `docs/ALIGNMENT_RUNTIME.md` |
| `extra` | `uv sync --locked --extra extra` | Optional scientific packages (pyFAI, plotly, vtk, ...) |
| `dev` group | picked up by `uv run` on a dev machine | Test runner; never needed on a beamline host |

`uv sync` is exact: it removes any extra you do not name. To combine extras,
give them all in one command, for example
`uv sync --locked --extra alcf --extra mp`. There is deliberately no `tomo`
extra (see [Optional runtimes](#optional-runtimes)).

### The lockfile is the deployment contract

`uv.lock` is what makes an install reproducible on a host without public
internet.

- Run `uv sync --upgrade` only as a deliberate change, committed on its own.
  The upgraded lockfile reaches every host that later pulls it. One such upgrade
  once left `copland` unable to start because it could not fetch a new wheel.
- Before you land a dependency change, check that every new or bumped wheel can
  be fetched by the offline host, not just by your laptop.
- On beamline hosts, check out a validated release commit. Do not run unpinned
  `git pull` or installers at service start or during acquisition.

---

## Configuration (.env)

APEXA reads its settings from four places:

| Source | Holds | Precedence |
|---|---|---|
| Process environment (shell `export`, systemd `Environment=`) | anything | Highest. `load_dotenv()` never overrides a variable that is already set |
| `.env` in the repository root | runtime settings; `ANL_USERNAME` and `ARGO_MODEL` written by the wizard | Read by the CLI, the web server and every MCP server at startup |
| `~/.apexa/connection.json` (`APEXA_HOME` moves it) | the saved LLM connection, written by the wizard or the web UI's **gear > LLM connection** dialog | Ignored when `APEXA_PROFILE`, `APEXA_LLM_PRESET`, `APEXA_LLM_BASE_URL` or `APEXA_LLM_MODE` is set explicitly |
| OS keyring (Keychain, Credential Manager, Secret Service) | personal API keys | Never stored in `.env` or in the JSON file |

Rules:

- Start from `cp .env.template .env`, or let the wizard create `.env`. Each
  setting in the template has a one-line description and a working default.
  Change a setting only when you have the problem its description mentions.
- Keep the three `APEXA_EMBED_*` lines from the template: `APEXA_EMBED_REVISION`,
  `APEXA_EMBED_TRUST_REMOTE_CODE` and `APEXA_EMBED_CODE_REVISION`. Without them
  the knowledge base refuses to load (`query_hedm_knowledge` reports
  "Knowledge base not available").
- `.env` is git-ignored. Never commit it. Never put an API key in a `.env` on
  shared storage. Use the keyring (`profile key <preset>` in the CLI), or
  `APEXA_LLM_API_KEY` in a protected service environment.
- The CLI passes its own environment to the MCP servers it starts, and each
  server also loads `.env`. Put persistent settings in `.env` rather than in a
  shell profile. Then the CLI, the web UI, systemd units and the exported
  Codex/Claude Code configs all see the same values.
- Restart APEXA after any change. A running process keeps the configuration it
  started with.

The settings most installs touch:

| Setting | Default | Purpose |
|---|---|---|
| `ANL_USERNAME` | from setup | Argo identity, also used as the Argo API key |
| `ARGO_MODEL` | `claudeopus5` | Model id. In the CLI, `models` lists models and `model <id>` switches |
| `APEXA_NETWORK` | `internal` | Network tier: `data`, `internal` or `web` |
| `APEXA_MIDAS_BIN` | unset | `bin/` of the native MIDAS pip environment |
| `MIDAS_PATH` / `MIDAS_HOME` | auto-searched | MIDAS C build. Only needed for forward simulation and legacy tools |
| `APEXA_ANALYSIS_HOST` | `copland` | Default SSH host for remote analysis |
| `APEXA_BEAMLINE` | unset | Enables the beamline scope gate (e.g. `1-ID-E`) |
| `APEXA_PROTECTED_DATA_ROOTS` | `/gdata` | Raw-data stores APEXA must never write into |
| `APEXA_ALLOW_UNSANDBOXED_COMMANDS` | `0` | `1` lets the agent run more than the read-only command list. Enable only under an OS account with no EPICS or hardware write rights |
| `APEXA_HOME` | `~/.apexa` | APEXA's state: sessions, runs, jobs, logs, knowledge-base copy |

The template's "RECOMMENDED SETTINGS" block has three ready-made blocks: a
beamline analysis host, APEXA on one host with the data on another, and a
laptop.

---

## LLM endpoint (Argo)

### Transports

| `APEXA_LLM_MODE` | Provider | Endpoint | Tool calling |
|---|---|---|---|
| `native` (**default**; `proxy` is accepted as an old alias) | `OpenAICompatProvider` | Argo native `https://apps.inside.anl.gov/argoapi/v1` (preset `argo`) | Structured on every turn |
| `argo` | `ArgoProvider` | legacy `https://apps.inside.anl.gov/argoapi/api/v1/resource/chat/` | Structured on the first turn only, then a text protocol. Kept only for an explicit opt-in |

With nothing set, APEXA uses preset `argo` (`DEFAULT_PRESET` in
`apexa_llm_endpoints.py`). On an ANL host the built-in `anl` profile is
selected automatically and sets `APEXA_LLM_MODE=native`. Nothing needs to be
installed or run locally. The API key is your ANL username, and you need the
ANL internal network or VPN. If you set `APEXA_LLM_MODE=argo` explicitly, it is
kept: the `anl` profile never switches an existing install's transport.

Leave `APEXA_LLM_BASE_URL` unset for Argo. Set it only for a custom gateway.

### The argo-proxy sidecar is gone

Argo now serves `/v1/chat/completions` itself, and the local argo-proxy sidecar
was removed. Old configurations still start:

| Old setting | What happens now |
|---|---|
| `APEXA_LLM_PRESET=argo-proxy` | Mapped to `argo`, with a notice |
| `APEXA_PROFILE=anl-service` | Mapped to `anl`, with a notice |
| `APEXA_LLM_MODE=proxy` | Treated as `native` |
| `APEXA_LLM_BASE_URL=http://127.0.0.1:44497/v1` (any loopback `:44497`) | **Refused at startup**, with the fix in the error message. Delete the line from `.env` |

The URL is refused because it would override the native endpoint and then fail
to connect, which looks like "Argo is down". Stop any sidecar process still
running.

### Startup preflight and `APEXA_LLM_STRICT`

At startup the client runs `apexa_provider_openai.preflight()` once. It resolves
the model and, where the endpoint has no model list, sends a one-token request.
This way a wrong URL, credential or model fails before any analysis starts.

| `APEXA_LLM_STRICT` | Effect when preflight fails |
|---|---|
| unset, native mode | Same as `1` (strict is on by default in native mode) |
| `1` | Startup aborts with `LLM transport unavailable` and the reason |
| `0` | Startup continues on the legacy text protocol, with a warning. Use only on a dev laptop |

Related settings:

- `APEXA_LLM_TIMEOUT_SECONDS` (default 120). This is per model reply, not a job
  timeout. Raise it (e.g. `300`) for very long reports.
- `APEXA_MAX_ITERATIONS` (default 80): the maximum number of tool steps per
  request.

### Claude on the native endpoint

The Anthropic SDK behind Argo refuses non-streaming calls whose `max_tokens`
implies more than 10 minutes of output (the cut-off is 21,333 tokens). APEXA
sends `DEFAULT_MAX_TOKENS = 16000`. If a call is refused anyway ("Streaming is
required"), the provider switches that session to streaming after the first
refusal and reassembles the response. It detects this from the response, so no
model table needs updating. You need no setting for this. GPT and Gemini models
are unaffected.

### Choosing a model

- Model ids are Argo's compact ids (`claudeopus5`, `claudesonnet55`,
  `gpt56sol`, `gemini35flash`, ...). `/v1/models` lists display names such as
  "Claude Opus 5.5", and APEXA matches them to the compact ids without a
  mapping table.
- In the CLI, `models` lists what the gateway serves. The comments in
  `.env.template` list the supported families and the retired ids that no
  longer resolve. A model appearing in the list does not mean it is supported:
  follow Argo's documentation.
- Before relying on a model, check it with
  `uv run python scripts/gate0_llm_smoke.py --models <id> [<id> ...]`.
  The exit code is 0 only if every model listed completes a multi-turn
  structured tool exchange.
- **Model provenance policy.** APEXA does not use Chinese-origin models: LLMs,
  embedders or re-rankers. `apexa_model_policy.py` enforces this where every
  LLM provider is built (`select_provider`), in the CLI `model` command, and in
  the knowledge-base indexer. A blocked id fails with an explicit "refused"
  error. There is no silent fallback. The policy matches organisation and
  model-family names in the id. A renamed fine-tune cannot be detected that
  way, so check the base model of any new id at its source.
  `UNVERIFIED` in that file lists ids whose lineage is not yet confirmed.

### Other endpoints and profiles

A profile bundles a preset, a model, a credential and a network requirement.
Manage them in the CLI with `profile`, `profile <name>`, `profile refresh` and
`profile key <preset>`. With nothing pinned, APEXA picks the first built-in
profile that is reachable and has a credential. Reachability results are
cached in `~/.apexa/netcache.json`, so startup never waits on a probe.

| Profile | Preset | Credential | Leaves ANL |
|---|---|---|---|
| `anl` | `argo` | ANL username | no |
| `alcf` | `alcf-minerva` (also `alcf-sophia`, `alcf-tara`) | Globus token via ALCF helper | no |
| `mag` | `mag` | `AMSC_TOKEN` | yes |
| `institutional` | `custom` | gateway key + `base_url` | yes |
| `anthropic-personal` / `openai-personal` / `gemini-personal` | `anthropic` / `openai` / `gemini` | personal API key (keyring) | yes |
| `local` | `ollama` | none | no |

- Pin a profile with `APEXA_PROFILE`. Setting `APEXA_LLM_PRESET` by hand turns
  off automatic selection.
- Add your own profiles in `~/.apexa/profiles.toml`.
- Before trusting a profile at the beamline, run
  `uv run python scripts/profile_smoke.py --profiles <name>`.
- A chat subscription (Claude Pro, ChatGPT Plus) is not API access.
- An environment-managed university gateway needs `APEXA_LLM_PRESET=custom`,
  `APEXA_LLM_BASE_URL=https://.../v1`, `ARGO_MODEL=<deployment id>` and
  `APEXA_LLM_STRICT=1`, with the credential supplied separately.

---

## MIDAS runtime

**APEXA routes to a native MIDAS install. It does not bundle one.**

```
Is there a native MIDAS on this host (shared beamline env, or one you installed)?
  YES -> set APEXA_MIDAS_BIN=<that env>/bin      (setup offers candidates it finds)
         run plain `uv sync --locked` (no midas extra)
  NO  -> uv sync --locked --extra midas          (pip stack into APEXA's .venv)
         leave APEXA_MIDAS_BIN unset

Need forward simulation (ForwardSimulationCompressed, simulateNF)
or the legacy C++ / AutoCalibrateZarr calibration?
  -> also build a MIDAS clone and set MIDAS_PATH (or MIDAS_HOME)
```

Why `midas-suite` is an opt-in extra and not a base dependency: a second copy
inside APEXA's own `.venv` drifts from the operator's gate-checked environment.
This happened once: APEXA's `.venv` ran an older `midas-calibrate-v2` than the
one the operator had validated, and the calibration came out void. The `[midas]`
extra declares a minimum `midas-suite` version in `pyproject.toml`. Read the
actual installed versions from the environment itself, not from documentation.

### How APEXA picks the MIDAS it runs

- `get_midas_env()` (in `midas_comprehensive_server.py`) builds the environment
  for every MIDAS subprocess. It puts `APEXA_MIDAS_BIN` first on `PATH`, then the
  C build's `bin/`, then the system `PATH`. When `APEXA_MIDAS_BIN` is set, it
  also does the equivalent of `conda deactivate` for the child: it drops conda
  `bin` directories and clears `CONDA_PREFIX`, `PYTHONHOME` and related
  variables, because an active `midas_env` would otherwise shadow the pip
  environment. It does **not** set `DYLD_LIBRARY_PATH`, which would break
  `h5py`.
- `midas_search_path()` applies the same `PATH` order to tool lookup, so the
  engine APEXA selects is the one it runs.
- Calibration prefers `APEXA_MIDAS_BIN`'s `python`, and it checks with a real
  import that the packages it needs (including `scikit-image`) are present,
  rather than trusting a version number.
- Calibration fits started by APEXA use this environment. Your own interactive
  shell does not. To run `midas-*` commands by hand, run `conda deactivate`
  first, then put the same `bin/` first on `PATH`.

### Settings

| Setting | Default | Purpose |
|---|---|---|
| `APEXA_MIDAS_BIN` | unset | Native pip environment's `bin/`. The main setting |
| `MIDAS_PATH` | searched: `~/.MIDAS`, `~/MIDAS`, `~/opt/MIDAS`, `/opt/MIDAS`, `./MIDAS` | MIDAS clone (C build) |
| `MIDAS_HOME` | unset | Extra C build location (`$MIDAS_HOME/{build/bin,FF_HEDM/bin,NF_HEDM/bin,bin}`) |
| `MIDAS_PYTHON` / `APEXA_MIDAS_PYTHON` | auto | Force the interpreter for MIDAS scripts |
| `APEXA_CAPABILITY_PYTHON` | APEXA's own | Pre-staged interpreter for the PDF, defect, ODF, DFXM and related capability tools |
| `APEXA_USE_MIDAS_V2` | on | `0` skips `midas-integrate-v2` and uses the older integrators |
| `APEXA_USE_NATIVE_MIDAS` | on | `0` never uses the PyTorch integrator. Try this if integration hangs at "building pixel map" |
| `APEXA_FORCE_LEGACY_MIDAS` | off | `1` calibrates with the legacy C++ engine only |
| `APEXA_MIDAS_DEVICE` | `auto` | `auto`, `cpu` or `cuda` for calibration fits |
| `APEXA_MIDAS_THREADS` | auto | Maximum torch CPU threads per calibration |
| `APEXA_INTEGRATE_TIMEOUT` / `APEXA_CALIB_TIMEOUT` | 1800 / 7200 s | Give up on one job after this long |
| `APEXA_FS_PROBE_TIMEOUT` | 3 s | Skip a path that does not answer during MIDAS discovery (stale mounts) |

### Checking the install

`validate_midas_installation` reports each route separately. A host with only
the pip environment reports `overall_status: "good"`, with a non-blocking note
that forward simulation is unavailable. It reports `"insufficient"` only when
no route is present. When `midas_auto_calibrate` runs, its result names the
engine it chose (`engine`, `engine_reason`, `fallbacks`). Read that before you
change the environment.

### GPU and CUDA

- `torch.cuda.is_available()` can return true when no CUDA kernel can run, for
  example after a driver update without a reboot. Before the native integrator
  trusts CUDA, it runs a small CUDA computation in a child process with a
  timeout (`APEXA_CUDA_SMOKE_TEST`, default on; `APEXA_CUDA_SMOKE_TIMEOUT`,
  default 10 s). That test decides whether the GPU is used.
- If `nvidia-smi` reports "Driver/library version mismatch" or "Failed to
  initialize NVML", APEXA prints a warning and still runs the smoke test. On
  `copland`, full NF fits once ran on CUDA while `nvidia-smi` showed this exact
  message. Treat the message as a reason to schedule a reboot, not as proof the
  GPU is unusable.
- If the smoke test fails, the server logs "CUDA reported available but failed
  a smoke test ...; using the C++ integrator". The result payload records the
  reason as `native_fallback_reason`. A large detector then runs on CPU.
  Keep `APEXA_CUDA_SMOKE_TEST=1` on beamline hosts. Setting it to `0` trusts
  `is_available()` and can hang on a broken driver.
- `device="auto"` resolves to `cuda` only when the smoke test passes, and to
  `cpu` otherwise.
- `APEXA_GPU_MIN_SPEEDUP` (default 1.25): APEXA picks a GPU automatically only
  when a measured task profile shows at least this speed-up.
  `APEXA_COMPUTE_RESERVE` (default 0.25) is the share of cores and memory left
  free for other users.

---

## Network tiers and offline hosts

`APEXA_NETWORK` tells APEXA what the host can reach:

| Tier | Reaches | Use |
|---|---|---|
| `data` | the filesystem, plus a model on loopback only | Validation, tests, a fully disconnected host with a local model |
| `internal` (**default**) | plus the ANL internal network: Argo, ALCF, SSH to analysis hosts | Beamline hosts. All data reduction works here |
| `web` | plus the public internet | Laptops and connected hosts: first embedder download, Materials Project, COD |

**Why `internal` is the default.** APEXA once hung at startup on `copland` while
trying to reach HuggingFace for the knowledge-base embedder. A network hang is
not a Python exception, so the surrounding `try/except` never fired and the MCP
server never came up. Assuming the smaller network is the safe choice. A host
with web access opts up.

What the tier enforces:

- **HuggingFace offline.** Below `web`, APEXA sets `HF_HUB_OFFLINE` and
  `TRANSFORMERS_OFFLINE` before any model is built. ChromaDB telemetry is
  always disabled.
- **No pre-warm.** Below `web`, the knowledge base is not loaded at startup, so
  a missing cache gives a slow first query instead of a server that never
  starts. Set `APEXA_KB_PREWARM=1` only after the model cache is really staged.
- **Web-only tools are hidden and refused.** The tools listed in
  `WEB_ONLY_TOOLS` (`apexa_network.py`) need the public internet. There are two:
  `fetch_cif_from_mp` (Materials Project) and `propose_structures`
  (Crystallography Open Database). Below `web` they are hidden, and if one is
  called anyway it returns "unavailable at this tier" instead of blocking. Local
  CIFs still work for structure views, ring simulation and refinement. Do not
  install `--extra mp` on an internal host.
- **Token counting.** The `tiktoken` vocabulary download is skipped below
  `web`, and token counts are estimated instead. They are used only for timing
  logs. Set `APEXA_TIKTOKEN_OK=1` if its cache (or `TIKTOKEN_CACHE_DIR`) is
  staged.
- `APEXA_OFFLINE=1` still works. It limits the tier to `internal` at most.

### Installing on a host without public internet

1. **Dependencies.** Plain `uv sync` may download packages or Python itself.
   Prepare a uv cache, or a complete environment, built for the target OS,
   architecture, Python and the same extras. Then, on the target, run:

   ```bash
   uv sync --locked --offline
   ```

   If this fails, the bundle is incomplete. A macOS environment cannot be
   copied to a Linux host. The base install pulls nothing from the public
   internet at run time.
2. **Frontend.** `frontend/dist` is committed, so no Node.js is needed.
3. **Knowledge-base embedder.** The repository ships the source documents and
   an index, but not the embedding model weights. Stage the exact Nomic model
   and code snapshots pinned by the `APEXA_EMBED_*` values in `.env.template`.
   Point HuggingFace at them, for example with `HF_HUB_CACHE` (read-only
   assets) and `HF_MODULES_CACHE` (writable). Build or verify the index with the
   same environment:

   ```bash
   APEXA_OFFLINE=1 uv run python knowledge_base/index_knowledge.py
   uv run python scripts/check_knowledge.py --output /path/to/health-receipt.json
   ```

   The exact snapshot layout, the `refs/main` alias files and the hash
   inventory are in [Developer guide: techniques, skills and the knowledge base](DEVELOPER_GUIDE.md#techniques-skills-and-the-knowledge-base).
   Queries run against a private copy of the index in `~/.apexa/kb/`
   (`APEXA_KB_RUNTIME_DIR`), so the tracked index stays clean. Re-index after a
   pull that changes `knowledge_base/capsules/`.
4. **Settings.** Set `APEXA_NETWORK=internal` and leave `APEXA_KB_PREWARM`
   unset until step 3 passes. Check that `env | grep -i proxy` is empty: a stale
   `HTTP(S)_PROXY` produces the same hang.
5. **Data.** Run tools where the data lives (see
   [Remote analysis hosts](#remote-analysis-hosts)), or mount or stage the data
   at a local path (NFS, `sshfs`, or `rsync` to `/scratch`).
6. **Smoke test.** Ask one MIDAS knowledge question, and list one directory on
   the data path.

### Deployment layouts

| Layout | APEXA and model | Data and compute | Public retrieval |
|---|---|---|---|
| Connected coordinator | Laptop or ANL host with model access | Beamline host over SSH | On the coordinator if its tier is `web` |
| ANL internal | APEXA on the beamline host, Argo or ALCF | Local, or SSH analysis hosts | Disabled; use staged CIFs |
| Fully disconnected | APEXA and a local model on one host | Local data and MIDAS | Disabled |

For the fully disconnected layout, set `APEXA_NETWORK=data`,
`APEXA_LLM_PRESET=ollama`, `APEXA_LLM_BASE_URL=http://127.0.0.1:11434/v1`,
`ARGO_MODEL=<installed model>` and `APEXA_LLM_STRICT=1`. Stage the model
weights before disconnecting, and check with
`scripts/profile_smoke.py --profiles local` that the model can complete a
chained tool call. Without a model, the deterministic tools and the standalone
viewer still work, but conversational use does not.

For the connected-coordinator layout, a lightweight detector viewer can run
beside the data, so raw frames never cross the network:

```bash
# on the beamline host
/path/to/APEXA/.venv/bin/python /path/to/APEXA/science_viewer_server.py --port 8020
# on the coordinator
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8020:127.0.0.1:8020 beamline-host
APEXA_SCIENCE_BASE_URL=http://127.0.0.1:8020 ./start_web_viewer.sh
```

The network tier is an application policy, not a firewall.

---

## Remote analysis hosts

APEXA often runs on a different host from the one that holds the data, for
example APEXA on `chiltepin` and the data plus MIDAS on `copland:/gdata`. MIDAS
writes its outputs next to the data, so APEXA must run the job on the host that
owns the data.

### 1. SSH

Remote execution is non-interactive (`BatchMode=yes`, `ConnectTimeout=10`,
`StrictHostKeyChecking=accept-new`), so you must set up key-based login:

```bash
ssh-copy-id copland
ssh copland true                                    # must return with no prompt
ssh copland 'bash -lc "which midas-pipeline"'       # MIDAS must resolve in a login shell
```

A password prompt fails immediately with return code 255. The tool then
returns `ssh_failed` and a hint with the `ssh-copy-id` command. Put the login
user and any jump host in `~/.ssh/config`, not in APEXA's files.

### 2. Host registry

For a single remote host, you need no file:

```bash
APEXA_ANALYSIS_HOST=copland          # default when unset
APEXA_REMOTE_DATA_ROOTS=/gdata       # ':'-separated; the code default is /gdata
APEXA_REMOTE_MIDAS_ACTIVATE=conda deactivate && export PATH=/path/to/midas-env/bin:$PATH
# APEXA_REMOTE_MIDAS_PATH=/path/to/MIDAS   # clone fallback if console scripts are absent
```

For several hosts, copy `remote_hosts.example.json` to `remote_hosts.json`. The
file is git-ignored and sits next to `servers.config`. To keep it elsewhere,
point `APEXA_REMOTE_HOSTS_FILE` at it. Each host entry maps data-root prefixes to
a host record:

```json
{
  "default_host": "copland",
  "hosts": {
    "copland": {
      "host": "copland",
      "data_roots": ["/gdata"],
      "activate": "conda deactivate && export PATH=/path/to/midas-env/bin:$PATH",
      "midas_path": "/path/to/MIDAS"
    }
  }
}
```

- The longest matching prefix wins. Matching is by path segment, so `/gdata2`
  is not under `/gdata`.
- `activate` is put in front of every remote `midas-*` command, which runs in
  `bash -lc`. The example file shows `conda activate midas_env`. For the pip
  environment, use the `conda deactivate && export PATH=...` form above
  instead, because an active conda environment shadows the pip `bin/`.
- A corrupt registry file falls back to the single-host settings.

**APEXA running on the data host itself.** If the registry names the host
differently from its `hostname`, local data looks remote. Add the registry's
name to `APEXA_LOCAL_HOSTNAMES`, or set `APEXA_FORCE_REMOTE_EXEC=0`. Without a
registry file, paths under `/gdata` resolve to `copland` by default, so set
this on any machine that mounts `/gdata` locally under a different name.
`uv run python scripts/diag_locality.py PARAM DATA RESULT_FOLDER` prints the
decision for given paths on the current host.

### 3. How a host is chosen (fail-closed)

`decide_exec_host()` in `apexa_remote_exec.py` applies these rules in order:

1. An explicit `host=` argument on the tool wins.
2. `APEXA_FORCE_REMOTE_EXEC=1` forces the default host; `0` forces local.
3. A registry prefix match selects that host. If two inputs belong to different
   hosts, the run fails with an error; a run is never split across hosts.
4. If all paths exist locally, the run is local.
5. If a path is missing locally but exists on the default host, the run is
   remote. If SSH fails during this check, the run is reported unreachable. It
   does not fall back to local.
6. Otherwise the run is local, and the tool reports the file as not found.

Remote execution never starts just because a file is missing locally.

### 4. Which tools run remotely

| Tool | Remote behaviour |
|---|---|
| `calibrate_ring_thresholds` | Runs on the data host |
| `run_ff_hedm_full_workflow` | Runs on the data host. The handbook lint runs on the remote parameter file first, and the output check runs remotely |
| `midas_auto_calibrate`, `midas_calibrate_series` | **Refuses** with `nothing_was_run` when the data is remote. Run APEXA on the data host, or stage the frames |
| `run_forward_simulation`, `run_nf_forward_simulation` | Refuses on remote input |
| `midas_integrate_series(..., compute_target="remote")` | Submits through the Slurm adapter (see [Shared compute](#shared-compute-pbs-slurm-alcf)) |
| `run_remote_command` | Generic SSH command with the same allowlist as `run_command`. It bypasses the handbook lint, so prefer a typed tool when one exists |
| all other typed tools | Local only |

To copy results back to your own computer, see `APEXA_EXPORT_*` in
`.env.template` and [User guide: sessions, canvas and export](USER_GUIDE.md#sessions-canvas-and-export).

---

## Shared compute (PBS, Slurm, ALCF)

### Batch queues: `compute_targets.json`

The core server's `list_compute_targets`, `submit_job`, `job_status` and
`cancel_job` tools reach PBS Pro and Slurm queues over SSH.

1. Copy `compute_targets.example.json` to `compute_targets.json` in the
   repository root (git-ignored), or point `APEXA_COMPUTE_TARGETS_FILE` at it.
   The example defines `califone` (PBS, submitted from `pioneer`) and
   `polaris` (ALCF PBS).
2. Put the account you log in as, and any `ProxyJump`, in `~/.ssh/config` for
   the `submit_host`. Never put them in the registry. One registry then works
   for every account:

   ```
   Host pioneer.xray.aps.anl.gov
       User <your account>
   ```

3. Fill in each target: `scheduler` (`pbs` or `slurm`), `submit_host`,
   `default_queue`, `scheduler_bin`, `job_dir`, `data_roots`, `scratch`,
   `activate`, and optionally `account`, `scheduler_options`, `locked_queues`,
   `internet`, `parsl_machine`, `queues`.

Behaviour:

- **Live limits.** Before `qsub` or `sbatch`, APEXA reads the queue limits and
  access lists from the scheduler (`qstat -Qf -F json` for PBS) and refuses a
  request that exceeds them, with `nothing_was_run`. The `queues` block in the
  file is used only when the scheduler cannot be reached. Written guides drift
  from the live server, and the live server wins. PBS admits a job if either
  your user or your group is on an enforced access list.
- **Human approval.** `submit_job` asks for live confirmation, like file
  deletion. `dry_run=True` renders the job script without asking.
- **Locked queues.** Queues listed in `locked_queues` (califone `integration`)
  are refused unless the call passes `allow_locked_queue=True`, which the agent
  does only when the user names that queue.
- **`internet: false`.** On such a target, commands that would need the
  internet (pip installs, HuggingFace or wandb downloads) produce warnings,
  because the compute nodes cannot fetch anything. Stage these first.
- Submitted jobs are recorded in `~/.apexa/jobs.jsonl` (`APEXA_JOB_LEDGER`).

### ALCF Polaris for MIDAS pipelines

FF and PF workflow tools take `machine`, `n_nodes` and `shard_gpus`. APEXA
passes these to `midas-pipeline --machine/--n-nodes/--shard-gpus`, which uses
the installed MIDAS parsl configurations (e.g. `--machine polaris`). Use this
path for MIDAS reconstructions instead of `submit_job`. Polaris login needs a
one-time password, so open an SSH ControlMaster session by hand first. Set the
project in the target's `account`.

### Slurm series integration

`midas_integrate_series(..., compute_target="remote")` submits through a Slurm
worker on the data host. Without `APEXA_SLURM_CONFIG`, it refuses before
running anything.

1. Copy `deploy/slurm-target.example.json` to private configuration on the
   coordinator, and set `APEXA_SLURM_CONFIG` to its absolute path. In it, set
   the SSH alias, the remote APEXA Python, `scripts/slurm_worker.py` and the
   remote policy file.
2. On the data host, fill in `deploy/slurm-policy.example.json`: account and
   partition, proposal roots, a run directory visible from both login and
   compute nodes, CPU, memory and time budgets, the APEXA and MIDAS paths, and
   the reviewed integration script's SHA-256.
3. Admission records live under `APEXA_HOME/remote_jobs`. The web UI lists them
   at `GET /api/remote-jobs` and polls them every 30 s.

### GPU placement settings

| Setting | Default | Purpose |
|---|---|---|
| `APEXA_GPU_MIN_SPEEDUP` | 1.25 | Measured speed-up a task needs before APEXA picks a GPU automatically |
| `APEXA_COMPUTE_RESERVE` | 0.25 | Share of host capacity kept free |
| `APEXA_RESOURCE_DB` | `~/.apexa/runtime/resources.sqlite3` | Shared reservation database. All APEXA processes on a host must use the same path, on local disk only |
| `APEXA_GPU_MACHINE`, `APEXA_GPU_ENDPOINT` | unset | Remote GPU system, recorded in placement decisions when remote placement is requested. Setting these does not submit anything |
| `APEXA_COST_LOCAL_CPU` | 40 | Job-size threshold (frames x megapixels) recorded with dispatch decisions |

Automatic placement keeps work near the data. A GPU is chosen only when a
measured task profile supports it (see `~/.apexa/task_profiles.json`). Choose an
execution host that already sees the inputs, geometry, dark, mask and output
locations. Facility systems such as Polaris may need explicit data staging.

---

## Interfaces

All interfaces share the same agent, the same MCP servers (from
`servers.config`) and the same `.env`.

| Interface | Linux / macOS | Windows | Address |
|---|---|---|---|
| CLI | `./start_beamline_assistant.sh` | `start_beamline_assistant.bat` / `.ps1`, or `uv run python launch.py` | terminal |
| Web UI | `./start_web_viewer.sh` | `start_web_viewer.bat` / `.ps1` | `http://localhost:8001` (`APEXA_WEB_PORT`, `APEXA_WEB_HOST`) |
| Desktop | `./start_desktop_ui.sh` | `start_desktop_ui.bat` | native window on an automatically chosen loopback port (`APEXA_DESKTOP_PORT`) |
| Gradio (experimental) | `./start_gradio_ui.sh` | `start_gradio_ui.bat` / `.ps1` | `http://localhost:7860` (fixed) |
| Trame | `./start_trame_ui.sh` | none | `http://localhost:8002` |

- **CLI.** The CLI records the terminal session to `~/.apexa/screenlogs`
  (`APEXA_SCREENLOG_DIR`) and keeps the last 50 recordings
  (`APEXA_SCREENLOG_KEEP`). Set `APEXA_NO_SCREENLOG=1` to turn this off.
- **Web UI.** `web_server.py` binds to `127.0.0.1` by default. Access from
  another machine is refused unless `APEXA_WEB_TOKEN` (a bearer token) and
  `APEXA_DATA_ROOTS` are set and the host name is in `APEXA_WEB_HOSTS`. Browser
  origins are limited by `APEXA_WEB_ORIGINS`. There is no login screen, so for
  remote use prefer an SSH tunnel:
  `ssh -N -L 8001:127.0.0.1:8001 <host>`, then open `http://127.0.0.1:8001`.
- **Desktop.** `apexa_desktop.py` serves the same FastAPI app on loopback and
  opens it in a pywebview window, which uses the OS webview (WebKit, WebView2 or
  GTK). On Linux this needs GTK + WebKit2GTK (`python3-gi`,
  `gir1.2-webkit2-4.1`) or Qt. Without one, the backend keeps running and
  prints the browser URL instead. If startup is slow, raise
  `APEXA_DESKTOP_STARTUP_TIMEOUT` (default 180 s). The window size is set by
  `APEXA_DESKTOP_WIDTH` and `APEXA_DESKTOP_HEIGHT`.
- **Sessions.** The CLI and web UI share sessions through `APEXA_SESSION_DIR`
  (default `~/.apexa/sessions`). See [User guide: sessions, canvas and export](USER_GUIDE.md#sessions-canvas-and-export).

### The committed frontend bundle and the staleness check

The React frontend is built into `frontend/dist`, which is committed, so the
web and desktop UIs run without Node.js. On every start, `start_web_viewer.sh`
compares modification times. If any file under `frontend/src` or
`frontend/public`, or any build config, is newer than `frontend/dist/index.html`,
it decides to rebuild:

| Condition | `start_web_viewer.sh` | `start_desktop_ui.sh` |
|---|---|---|
| Bundle newer than sources | serve it | serve it |
| Sources newer, `node_modules` present (web) / `npm` present (desktop) | `npm run build` | `npm install && npm run build` |
| Sources newer, no build tools | serve the committed bundle, with a notice | serve the committed bundle |
| No bundle, no build tools | exit with an error | exit with an error |

`git checkout` does not preserve modification times, so after a fresh clone or
pull the check often decides to rebuild even though the committed bundle is
current. To rebuild on purpose, run `cd frontend && npm ci && npm run build`
on a connected host. On an offline host that has `npm` installed, the desktop
launcher's `npm install` will try the network. Use `./start_web_viewer.sh`
there instead. After updating the checkout, always restart the Python server:
a running server can serve new frontend files while still lacking their API
routes. This shows up as an HTTP 404 on, for example, `/api/connection` or
`/api/sessions`.

### Running the web UI as a service

The recommended setup is a systemd **user** service. It needs no root, and with
linger enabled it survives logout and reboot:

```bash
mkdir -p ~/.config/systemd/user
sed "s#__APEXA_DIR__#$PWD#g" deploy/apexa-web.service > ~/.config/systemd/user/apexa-web.service
systemctl --user daemon-reload
systemctl --user enable --now apexa-web
loginctl enable-linger "$USER"
journalctl --user -u apexa-web -f
```

The unit reads `.env` through `EnvironmentFile=` and runs
`.venv/bin/python3 web_server.py`, bound to `127.0.0.1:8001`. To start it at
boot without any logged-in user, install it under `/etc/systemd/system/`,
uncomment `User=` and `Group=` (use a dedicated account, never root), and set
`WantedBy=multi-user.target`.

To update: check out the next validated release, run `uv sync --locked`, then
`systemctl --user restart apexa-web`. For monitoring, use
`curl -sS http://localhost:8001/api/health/ready`. It returns `ready` only when
every server in `APEXA_REQUIRED_SERVERS` is connected. It does not check the
model or MIDAS.

---

## Optional runtimes

Each optional engine runs in its own interpreter, which APEXA finds through an
environment variable. None of them is installed into APEXA's `.venv`. If an
engine is missing, its tools return a structured error naming the variable to
set. They never crash and never fabricate results. Set these variables in
`.env`, keep the server enabled in `servers.config`, and restart.

### GSAS-II

Server: `gsas2:gsas2_server.py` (agentic Rietveld refinement).

| Setting | Default | Purpose |
|---|---|---|
| `APEXA_GSASII_PYTHON` | `~/miniconda3/envs/GSASII/bin/python` | Interpreter that can import `GSASIIscriptable` |
| `APEXA_AGENTIC_GSAS2` | `~/Git/Agentic-GSAS-II` | Checkout of the Agentic-GSAS-II engine (must contain `agentic_gsas2/`) |
| `APEXA_GSAS2_JOBS` | `~/.apexa/gsas2_jobs` | Persistent job state and artifacts |
| `APEXA_POWDER_VISION_MODEL` | unset (off) | Optional image-capable model for diagnostic proposals |

1. Create a conda environment named `GSASII` with GSAS-II installed. Its
   compiled extensions must match that environment's own Python.
2. Clone the Agentic-GSAS-II engine and set `APEXA_AGENTIC_GSAS2`.
3. Restart APEXA so the server advertises its tools.

The MIDAS server's `run_gsas_refinement` (for caked `.zarr.zip` output) looks
for the conda environment named `GSASII` under your conda base, or uses
`GSASII_PATH`. The optional MAUD engine (`engine="maud"`) needs MAUD
(`MAUD_PATH`), a JDK (`JAVA_HOME` only if it is in a non-standard place) and
`uv pip install milk-rietveld`. If MAUD is absent, it reports
`engine_unavailable`.

### Tomography

Server: `tomo:tomo_server.py` (`survey_tomo_stack`, `run_tomo_reconstruction`,
`inspect_tomo_hdf5`, `run_tomo_hdf5_recipe`).

TomoPy, dxchange and ASTRA are distributed only through conda-forge, so there
is no pip extra:

```bash
conda create -n tomopy -c conda-forge tomopy dxchange tifffile
# optional GPU / iterative reconstructors:
conda install -n tomopy -c astra-toolbox -c conda-forge astra-toolbox
```

| Setting | Default | Purpose |
|---|---|---|
| `APEXA_TOMO_PYTHON` | `~/miniconda3/envs/tomopy/bin/python` | Interpreter that can `import tomopy, dxchange` |
| `APEXA_TOMO_N_CPUS` | 4 (max 16) | CPU cores for reconstruction |
| `APEXA_TOMO_HDF5_SCRIPT` | unset | The beamline's maintained `tomo_rec_h5.py`, required by `run_tomo_hdf5_recipe` |

### In-situ synthesis

Server: `synthesis:synthesis_server.py` (six `synth_*` tools). It needs a
Python 3.12 environment:

```bash
uv venv --python 3.12 ~/.apexa/envs/synth
uv pip install --python ~/.apexa/envs/synth/bin/python \
    gemmi lmfit "numpy>=2" scipy pandas tables h5py matplotlib deap
```

| Setting | Default | Purpose |
|---|---|---|
| `APEXA_SYNTH_PYTHON` | `~/.apexa/envs/synth/bin/python` | The environment above. Keep it on local disk, not on synced or evictable storage |
| `APEXA_SYNTH_CODE` | unset | Directory containing the collaborator's `XRD_gemmi.py`. It is unreleased and not shipped with APEXA. Only `synth_fit_series` needs it |

Inspect, PCA, recommend and kinetics work without `APEXA_SYNTH_CODE`.

### BCDI (cohere)

Server: `bcdi:bcdi_server.py` (five tools). It drives an existing cohere environment
(`cohere_core`, `cohere_ui`, `cohere_beamlines`; Python 3.14, cupy, mpi4py) and never
installs cohere into APEXA's `.venv`. On copland and chutoro the S20IDUSER env
`cohere_dev3` is found automatically. Elsewhere, follow cohere's own installation guide
(`knowledge_base/capsules/bcdi/manual/installation.rst`) and point APEXA at it.

| Setting | Default | Purpose |
|---|---|---|
| `APEXA_COHERE_PYTHON` | `/home/beams/S20IDUSER/opt/miniconda3/envs/cohere_dev3/bin/python` if present | The cohere env's python. Its `bin/` must hold `beamline_preprocess`, `cohere_reconstruction`, `beamline_postprocess` |
| `APEXA_COHERE_HOST` | unset (run here) | Run cohere on this host over SSH. The experiment folder must be visible from both hosts (e.g. `/gdata`) |

Run `check_bcdi_environment` once per host: it reports versions, GPUs and the known
cohere defects of that build, which the setup lint then enforces.

### Other servers

- **Motors** (`motor:epics_motor_server.py`): needs `caget` and `caput` on
  `PATH` and reachable IOCs. Writes are off until an operator lists the
  permitted PVs in `APEXA_EPICS_WRITE_PVS`. See also `APEXA_EPICS_STOP_PVS`,
  `APEXA_EPICS_MAX_MOVE_FRACTION`, `APEXA_EPICS_ALLOW_HOMING` and
  `APEXA_EPICS_ALLOW_CONFIG_WRITES`. Set these only after commissioning.
- **Alignment** (`alignment:apexa_alignment_server.py`): the base install works
  offline. `--extra alignment` adds optimisation and PV Access. Installing the
  extra does not commission hardware motion. See
  [Architecture: alignment runtime](ARCHITECTURE.md#alignment-runtime).
- `APEXA_REQUIRED_SERVERS` (default `core,midas`) lists the servers that must
  start for the web UI to report "ready".

---

## Multi-user and shared deployments

The web server has one shared MCP client per process. The deletion and job
approval prompts expect a single operator. **Do not share one APEXA process
between users.** Give each user their own process, Unix identity and state
directory.

### Shared beamline host (one process per user)

The simplest arrangement is a shared read-only checkout. Each user then has:

1. their own Unix login. This decides who reads data and runs MIDAS;
2. their own LLM credential, in their own `.env`, `APEXA_HOME` and keyring.
   Never use a shared `.env` that contains credentials;
3. their own APEXA process, CLI or web on a separate port. Sessions live in
   each user's `~/.apexa/sessions`, so they are already separate.

Remove the motor server from general users' `servers.config`. EPICS `caput`
carries no user identity, so motion from several users at once is unsafe
regardless of Unix accounts. Keep `APEXA_ALLOW_UNSANDBOXED_COMMANDS=0` and
`APEXA_EPICS_WRITE_PVS` empty on general analysis instances.

### Per-user LLM identity with ALCF

ALCF's Inference Service is OpenAI-compatible and authenticates each user with
their own Globus identity. Usage is therefore attributed to the user, not to a
beamline account. Each user does the following once:

```bash
uv sync --locked --extra alcf
# fetch ALCF's inference_auth_token.py helper (docs.alcf.anl.gov/services/inference-endpoints)
uv run python inference_auth_token.py authenticate
```

- APEXA runs the helper with its own interpreter. It looks for
  `inference_auth_token.py` in the repository directory, or at the path given in
  `ALCF_AUTH_HELPER`. `APEXA_LLM_TOKEN_CMD` replaces the whole command. Use
  `uv run`, not bare `python`, so that `globus_sdk` comes from `.venv`.
- Access tokens last 48 h and refresh automatically. A full re-login is needed
  every 30 days (`--force`). Restart APEXA after re-authenticating, because the
  token is cached in the process.
- Configuration (the built-in `alcf` profile does this):
  `APEXA_LLM_MODE=native`, `APEXA_LLM_PRESET=alcf-minerva` (or `alcf-sophia`,
  `alcf-tara`), `ARGO_MODEL=<shortlisted id>`, `APEXA_LLM_STRICT=1`.
  `alcf-metis` is refused, because its tool calling is not qualified.
- The setup wizard and web dialog offer only the models that passed APEXA's
  tool-calling check (`ALCF_CANDIDATES` with `shortlist=True` in
  `apexa_llm_endpoints.py`). Re-check them with
  `uv run python scripts/alcf_qualify_models.py`. Passing that check is
  interface evidence, not a measure of scientific accuracy.

### Facility deployment: authenticated instance per user

For browser access by many users, run **facility OIDC -> authenticated reverse
proxy -> one APEXA instance per Unix user and assigned proposal**. Templates are
in `deploy/`:

| File | Purpose |
|---|---|
| `apexa-operator@.service` | systemd template instance per user. Sets `PYTHON_DOTENV_DISABLED=1`, `APEXA_HOME=/var/lib/apexa-%i`, mode 0700 state, loopback bind |
| `operator.env.example` | Per-user `/etc/apexa/<user>.env`: unique `APEXA_WEB_PORT`, `APEXA_WEB_TOKEN`, `APEXA_WEB_HOSTS`, `APEXA_WEB_ORIGINS`, `APEXA_OPERATOR_ID`, `APEXA_PROPOSAL_ID`, `APEXA_DATA_ROOTS` |
| `oauth2-proxy.cfg.example`, `nginx-operator.conf.example` | Proxy that verifies the login and sets `X-APEXA-Principal` |

When `APEXA_OPERATOR_ID` is set, the instance refuses to run without a token, a
proposal id and data roots. It rejects any HTTP or WebSocket request whose
`X-APEXA-Principal` header does not match. `APEXA_WEB_MODE=single_operator` is
the only supported mode. Enforce actual data ownership with filesystem ACLs and
the scheduler identity: data-root checks restrict browsing and inspection
paths, but they do not sandbox every library. Keep SQLite state on local
storage, and back up the whole state directory.

Before production, test the deployment with two real SSO accounts. One user
must not be able to reach the other's routes or WebSocket. Direct access
without the backend token must fail. Logout and expiry must behave correctly,
and filesystem and scheduler access to another proposal must be denied.

### Before production use

1. Stage a release, the committed `frontend/dist`, a platform-matched dependency
   cache, the native MIDAS and GPU libraries, the embedder and index, and any
   approved CIFs. `uv sync --locked --offline` must succeed.
2. Record the actual MIDAS package versions, and run a known small reference job
   on the host. Compare its outputs against agreed tolerances.
3. Test what happens when the LLM endpoint goes down, and when SSH or the
   viewer forward drops.
4. Measure preview and reconstruction latency, memory use and restart
   behaviour with representative detector files.

---

## Windows

There are three ways to use APEXA from Windows:

| Option | What runs where |
|---|---|
| Browser to a Linux APEXA | Everything on the Linux host; open `http://localhost:8001` through an SSH tunnel |
| WSL2 | A full Linux install inside Windows (MIDAS included) |
| Native Windows coordinator | APEXA itself on Windows; MIDAS work goes over SSH to a Linux analysis host |

**WSL2.** In an administrator PowerShell, run `wsl --install -d Ubuntu`. Inside
Ubuntu, clone the repository under the Linux filesystem (not `/mnt/c`), install
uv, then follow the Linux steps:

```bash
uv sync --locked
uv run --no-sync python scripts/platform_smoke.py
./setup_user.sh
./start_web_viewer.sh            # open http://localhost:8001 in the Windows browser
```

Keep SQLite and lock files off `/mnt/c` and off synced folders. WSL GPU drivers
need their own qualification.

**Native Windows.**

```powershell
winget install --id=astral-sh.uv -e      # then reopen the terminal
uv sync --locked
uv run --no-sync python scripts/platform_smoke.py
.\docs\setup_user.ps1
.\start_web_viewer.ps1                   # or start_web_viewer.bat
```

- The `midas` extra (and `pvapy` in `alignment`) is excluded on Windows by a
  `sys_platform` marker, so `uv sync --extra midas` installs nothing there.
  MIDAS has no Windows wheels. On native Windows, the wizard asks for
  `APEXA_ANALYSIS_HOST` and `APEXA_REMOTE_DATA_ROOTS` instead of a MIDAS path.
- Node.js is needed only to rebuild the frontend (`npm ci && npm run build` in
  `frontend`). The `.bat` launchers rebuild only when `frontend\dist` is
  missing.
- `start_web_viewer.bat` falls back to the system `python` if `uv` is not on
  `PATH`.
- The default shell allowlist uses POSIX tools. Use the typed file tools for
  local inspection. Protect benchmark workspaces with Windows ACLs; POSIX
  `chmod` does not set a Windows access boundary.
- EPICS devices and physical alignment are not commissioned by installation.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Startup hangs before the `APEXA>` prompt (or the web UI never becomes ready) on an offline host | A dependency is trying a first-use download from the public internet. A network hang is not an exception, so nothing catches it | Set `APEXA_NETWORK=internal` and unset `APEXA_KB_PREWARM`. Check `env \| grep -i proxy` is empty. Find the blocking call: `pgrep -af argo_mcp_client`, then `cat /proc/<pid>/wchan` or `py-spy dump --pid <pid>`. Ctrl-C may not work; use Ctrl-Z, then kill |
| Startup prints `⚠ Skipped <path>: no filesystem response` | A stale network mount during MIDAS discovery | Fix the mount, or raise `APEXA_FS_PROBE_TIMEOUT` (default 3 s) |
| `✗ LLM transport unavailable` and startup aborts | Preflight failed with `APEXA_LLM_STRICT` on. The reason follows: "cannot reach" means network or VPN; "rejected the credential" means the username or key | Check ANL network or VPN, `ANL_USERNAME`, and `ARGO_MODEL` (`models` in the CLI). Remove stray `APEXA_LLM_BASE_URL` or `APEXA_LLM_PRESET`. Run `scripts/gate0_llm_smoke.py`. Use `APEXA_LLM_STRICT=0` only on a dev laptop |
| Error that `APEXA_LLM_BASE_URL=...:44497` points at the retired argo-proxy sidecar | Leftover sidecar setting | Delete that line from `.env`; the `argo` preset supplies the URL |
| `query_hedm_knowledge`: "Knowledge base not available ... trust_remote_code" | `APEXA_EMBED_*` pins missing from `.env`, or the embedder is not staged | Copy the three `APEXA_EMBED_*` lines from `.env.template`. Stage the model ([Developer guide: knowledge base](DEVELOPER_GUIDE.md#techniques-skills-and-the-knowledge-base)). Run `scripts/check_knowledge.py` |
| `SSH to '<host>' failed (auth or connectivity)`, `ssh_failed`, rc=255 | Remote commands run with `BatchMode=yes`, so a password prompt fails | `ssh-copy-id <host>`, then `ssh <host> true` must succeed with no prompt. Set the user and jump host in `~/.ssh/config` |
| Remote run fails with `midas-pipeline: command not found` | The remote login shell does not see MIDAS | Set the host's `activate` (or `APEXA_REMOTE_MIDAS_ACTIVATE`). Check with `ssh <host> 'bash -lc "which midas-pipeline"'` |
| Calibration refuses: data "resolves to remote host" while APEXA is on that host | The registry name or the `/gdata` default does not match `hostname` | Set `APEXA_LOCAL_HOSTNAMES=<registry name>` or `APEXA_FORCE_REMOTE_EXEC=0`. Check with `scripts/diag_locality.py`. Do not work around it with `run_remote_command` |
| `WARNING: MIDAS not found`, or `validate_midas_installation` reports `insufficient` | No route configured | Set `APEXA_MIDAS_BIN` to the native environment's `bin/`, or on a host with no MIDAS run `uv sync --locked --extra midas`. `MIDAS_PATH` is only for forward simulation and legacy tools |
| Calibration engine is older than expected, or a result differs from the operator's validated run | Version skew: APEXA's `.venv` has its own `midas-suite` (from `--extra midas`) while a native environment exists | Remove the extra (`uv sync --locked` with no extras) and set `APEXA_MIDAS_BIN`. Check the `engine` and `engine_reason` fields of the calibration result |
| HDF5 symbol errors (`Symbol not found: _H5T_...`) | `DYLD_LIBRARY_PATH` / `LD_LIBRARY_PATH` exported into the MIDAS environment | Unset them. APEXA does not set them (`get_midas_env`) |
| Integration hangs at "building pixel map" | Native PyTorch integrator problem on this host | `APEXA_USE_NATIVE_MIDAS=0` |
| `[native] CUDA reported available but failed a smoke test ...; using the C++ integrator` and a slow CPU run | The CUDA smoke test failed (broken driver, or kernel module and user-space library out of sync) | Check `nvidia-smi`; a reboot usually clears a driver/library mismatch. Keep `APEXA_CUDA_SMOKE_TEST=1`. The reason is in `native_fallback_reason` |
| `[native] warning: nvidia-smi: ... version mismatch ...; testing CUDA directly` | NVML reports a mismatch, but the GPU may still work | Only a warning: the smoke test decides. Schedule a reboot |
| "This session is in use by another CLI or WebUI request ... Holder: pid=... host=... since=..." | Another APEXA process holds the session lock | Wait for that turn to finish. If the named PID is an old APEXA you no longer need, quit it (or `kill <pid>`) and reload the session |
| Web UI changes do not appear, or connection settings or sessions return HTTP 404 | The old Python server is still running, or the frontend bundle is stale | Stop the server (Ctrl-C or `systemctl --user restart apexa-web`) and start it again from the current checkout. Rebuild with `cd frontend && npm ci && npm run build` if you changed frontend sources |
| Web UI returns 401 or 403 from another machine | Remote access needs `APEXA_WEB_TOKEN`, `APEXA_DATA_ROOTS` and a host in `APEXA_WEB_HOSTS` | Use an SSH tunnel, or configure all three (see [Interfaces](#interfaces)) |
| Desktop: "No native window backend (GTK/Qt)" | Headless Linux, or no webview toolkit installed | Use the printed browser URL, or install `python3-gi` and `gir1.2-webkit2-4.1` |
| A tool returns "set APEXA_TOMO_PYTHON" (or `APEXA_GSASII_PYTHON`, `APEXA_AGENTIC_GSAS2`) | The optional runtime is not configured | See [Optional runtimes](#optional-runtimes), then restart |
| `fetch_cif_from_mp` / `propose_structures`: "unavailable at this tier" | Host tier is below `web` | Expected on beamline hosts. Supply the CIF directly |
| Model selection refused as a Chinese-origin model | `apexa_model_policy.py` | Choose another model. The policy has no override |
| `uv sync --locked --offline` fails | The staged cache is incomplete or built for another platform | Rebuild the cache for the target OS, architecture, Python and extras |
