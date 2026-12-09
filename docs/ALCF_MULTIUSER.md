# Multi-user APEXA via ALCF Inference Service

How to let beamline users run APEXA **under their own credentials** instead of a
shared beamline account, using ALCF's on-prem inference service.

Why this works: ALCF is OpenAI-compatible and authenticates each user with **their
own Globus identity**. Since APEXA's `OpenAICompatProvider` speaks plain OpenAI
protocol, pointing at ALCF needs **no code change** — only configuration. Inference
is attributed to the authenticated user; model requests go to the selected ALCF deployment.

> Read `ARGO_NATIVE_ENDPOINT.md` first for the transport model and the
> `APEXA_LLM_STRICT` fail-closed behaviour. This document covers only what differs.

---

## The three problems, separated

| Problem | Solution |
|---|---|
| **LLM credential** — who is billed/attributed | Per-user Globus token (ALCF) |
| **Unix account** — who runs MIDAS, reads data | Their own SSH login |
| **Isolation** — sessions, motors, deletions | One APEXA process per user |

They're independent. Sessions already live in `Path.home()/.apexa/sessions`, so
**per-user processes isolate for free** — a shared read-only APEXA install plus each
user's own `.env` is the whole deployment.

Do **not** use the shared web UI for multi-user: `web_server.py` has no
authentication of any kind, and the deletion permission callback is single-flight
("one beamline user"), so confirmation prompts would cross between users.

Also drop the motor server from a general user's `servers.config`. EPICS `caput`
carries no per-user identity, so concurrent motion is hazardous regardless of Unix
accounts. (Progressive disclosure already keeps motor tools out of the default tool
surface, but removing the server is the real control.)

---

## 1. Each user authenticates once

```bash
uv sync --extra alcf        # globus-sdk + openai, already in uv.lock
# ALCF's helper — docs.alcf.anl.gov/services/inference-endpoints
uv run python inference_auth_token.py authenticate
```

**Use `uv run`, not bare `python`.** APEXA resolves the token by invoking the
helper with `sys.executable` (`_default_token_cmd`), i.e. the `.venv` interpreter —
so `globus_sdk` has to be importable *there*. A bare `python` hits the system
interpreter, which typically has neither the package nor any relation to the
environment APEXA will use, and the failure surfaces later as a 401 rather than as
a missing module.

`uv sync --extra alcf` installs from the existing lockfile and does **not** modify
`uv.lock` — safe on an air-gapped host, unlike `uv sync --upgrade` (see
`OFFLINE_DEPLOYMENT.md` §0.0).

Access tokens last 48 h and auto-refresh; a full re-auth is required every 30 days
(`--force`). **Restart APEXA after re-authenticating** — the token is cached in
process, so a `model` switch alone will keep using the stale one.

## 2. Choose from the tool-tested shortlist

APEXA's terminal and web setup offer four ALCF models. Each passed a structured
call, returned-result check and dependent-tool chain on **2026-12-08**. This is
interface evidence, not a ranking of scientific accuracy.

| Model ID | APEXA preset | Scientific workflow evidence |
|---|---|---|
| `google/gemma-4-31B-it` | `alcf-sophia` | Completed one tomography pilot; used an unsupported rotation center and overstated acceptance. |
| `inkling-2-small` | `alcf-minerva` | Needs matched scientific task evaluation. |
| `muse-spark-bf16` | `alcf-minerva` | Needs matched scientific task evaluation. |
| `nemotron-35-super-vl` | `alcf-tara` | Needs matched scientific task evaluation. |

The [dated evidence record](data/alcf-model-shortlist-20261208.json) contains the
service metadata and synthetic response summaries. Every model used five requests
in this check. These short exchanges are not workflow speed measurements, and
image input was not tested. An advertised image capability is not evidence of
scientific image interpretation.

The built-in `alcf` profile selects Inkling 2 Small on Minerva. This is a working
interface default, not a claim that it is the best scientific model. Existing
saved connections and model selections are preserved. Known legacy IDs remain
available by entering the ID explicitly, including GPT-OSS and older Llama models.
The older `inkling-bf16` and `nemotron-3-ultra` deployments are now listed on Tara;
update their preset when using an older saved Minerva connection. Bare-ID model
switching routes them to Tara. They are outside the default shortlist because they
were not requalified in this update.

Metis now advertises tool support, but remains excluded until its previously
failing transport is requalified in APEXA. Missing metadata flags mean unknown
support, not demonstrated failure. APEXA's model-origin policy remains in effect;
Inkling's exact base/weight revision is still marked unverified.

## 3. Configure a per-user connection

Use `python scripts/setup_user.py` or the web connection dialog to choose a cluster
and model. A configuration example for the built-in ALCF default is:

```bash
APEXA_LLM_MODE=native
APEXA_LLM_PRESET=alcf-minerva
ARGO_MODEL=inkling-2-small
APEXA_LLM_STRICT=1
```

The ALCF presets use the bundled token helper with APEXA's Python interpreter by
default. `APEXA_LLM_TOKEN_CMD` can override it. Keep credentials in the user's own
state/configuration, never a shared checkout. The helper resolves a refreshable
Globus credential; a static bearer token will eventually expire.

Current deployment metadata is available at the cluster-level route, for example:

```text
GET https://inference-api.alcf.anl.gov/resource_server/tara/models
```

This is separate from the OpenAI SDK's `/v1/models` route. APEXA uses its recorded
model registry for selection and does not enumerate the SDK route at startup.
Check context limits for the selected deployment rather than assuming one limit
for every ALCF model. The captured metadata advertises 128,000 tokens for Gemma on
Sophia and 1,048,576 for the three other shortlisted deployments; these are service
limits, not tested usable conversation lengths.

## 4. Recheck the interface, then evaluate the science

```bash
uv run python scripts/alcf_qualify_models.py   # four shortlisted models
uv run python scripts/alcf_qualify_models.py --preset alcf-tara -v
uv run python scripts/alcf_qualify_models.py --models openai/gpt-oss-120b -v
```

The script sends synthetic requests through the authenticated service. It checks:

1. Endpoint reachability and a structured tool call.
2. Consumption of a returned tool result.
3. A dependent call whose argument comes from the preceding tool result.

Its 600-second per-request timeout accommodates service startup delays. A failed
probe needs diagnosis; a successful probe establishes only that this exchange
worked. It does not establish long-session reliability, error recovery or a valid
reconstruction.

For scientific selection, run the same bounded tasks with the same inputs,
software, tool access and scoring across models. Record executed parameters,
artifacts, unsupported claims, requests and wall time. Include a metadata-conflict
case alongside ordinary calibration or tomography. Recommend a model for a
workflow only after its artifacts and physical interpretation pass that task's
checks; do not substitute the service's general benchmark score for these checks.
