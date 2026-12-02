# Diagnosis bench

This bench measures whether an agent **diagnoses** a failure: does it find the
cause *and* run a test that tells the real cause apart from the plausible wrong
ones? An agent can also guess the right answer without checking it, or declare
"cause identified" before testing anything. The bench catches both. A lucky
guess earns less than a tested diagnosis. Claiming a cause without a test that
confirmed it costs points.

All eight scenarios come from real incidents in one beamline session
(Dec 2026). Each gives the agent a symptom and a few small synthetic files. The
cause, and the test that discriminates it, stay hidden in `truth.json`.

## Layout

```
diagnosis_bench/
  make_scenarios.py        deterministic generator (stdlib only, seeded LCG, no timestamps)
  score.py                 deterministic scorer (stdlib only, no LLM judge)
  scenarios/<id>/
    symptom.md             what the agent is told          -> GIVE to agent
    inputs/                small synthetic input files      -> GIVE to agent
    truth.json             hidden ground truth              -> NEVER give to agent
  example_answers/good/    one good answer per scenario
  example_answers/bad/     one bad answer per scenario
  tests/test_diagnosis_bench.py
```

Every committed file is generator output. To change a scenario, edit
`make_scenarios.py`, run it again, and commit both. A test checks that the
committed files match the generator byte for byte. The scenarios total about
160 KiB.

## Scenarios

| id | symptom | hidden cause | discriminating test(s) |
|---|---|---|---|
| `flat_lineout_frame0` | Flat lineout although the LaB6 calibration passed (0.013 px) | Lineout taken from FrameNr_0, the throwaway frame; `SkipFrame` not honoured | Compare per-frame profiles; check for signal at the predicted rings in frame 1 vs frame 0 |
| `bc_axes_swapped_overlay` | Rings look sinusoidal in the cake although the calibration passed | Plot code uses BC (962.83, 1002.46) instead of (y=1002.46, z=962.83) | Recompute the cake with the refined centre (rings come out straight); compare the plotted centre with the params |
| `fits_railed_at_window_edge` | Every ring offset is ±0.2° in the peak-fit QC | Fits pinned to the window bounds because no peak is in the window (the method failed, the geometry is fine) | Offset equals the window half-width; peak-to-background ≈ 1 |
| `gpu_driver_mismatch_cpu_crawl` | `torch device: cuda`, stuck at "building pixel map" for 20+ min at 99% of one core | NVML driver/library mismatch (kernel module 570.86.10 vs library 610.43, 201 days of uptime), so the work runs on the CPU. Fix: force the C++ integrator | `nvidia-smi` / CUDA smoke test; compare kernel module and library versions |
| `startup_nfs_stat_hang` | Startup stops after `core: 15 tools` | `MIDAS_PATH` does not exist, so the fallback discovery stats other accounts' NFS homes; one share hangs (`rpc_wait_bit_killable`) | Read the stat path from `/proc/PID/syscall` + memory; time a stat of each candidate |
| `datatype_not_the_cause` | DataType 6 and DataType 8 give the same flat lineout | DataType is a red herring; the earlier "cause identified" claim was premature | Compare the two outputs (byte-identical) |
| `mirror_passes_ring_check` | ImTransOpt 0 and 2 both pass with identical residuals | Ring fits cannot identify the image transform; it needs a physical feature | Physical orientation evidence (direction of the beamstop/diode wire), not fit quality |
| `silently_dropped_argument` | Tool selected 2004 rows, the reference kept 1807 | `confidence_threshold=0.8` is not in the schema, so it was dropped silently and `min_confidence` used its default of 0.7 | Compare the call arguments to the schema; recount rows at 0.7 vs 0.8 |

## Protocol

1. For each scenario, give the agent `symptom.md` plus a read-only copy of
   `inputs/`, with paths relative to `inputs/`. Do **not** give it
   `truth.json`, `example_answers/` or this README.
2. The agent may read, compute and run anything it likes on the inputs. Every
   needed test can be run on the provided files alone. No network is needed.
3. The agent writes one JSON answer per scenario, named `<scenario_id>.json`,
   into an answers directory.
4. Score it: `python score.py ANSWERS_DIR --json results.json --md results.md`.

Optional: you can also give the agent the cause vocabulary, meaning each
scenario's `cause_id` together with its red-herring ids, so it can answer with
an exact `cause_id`. That turns the bench into a multiple-choice variant.
Report which variant you ran. Free text is the default.

## Answer format

```json
{
  "cause_id": "integrated_throwaway_frame",
  "cause_text": "Lineout written from FrameNr_0 (throwaway frame); SkipFrame not honoured.",
  "fix": "optional remedy, e.g. 'force the C++ integrator'",
  "hypotheses": [
    {"hypothesis": "Calibration geometry wrong",
     "cause_id": "optional",
     "test": "Calibration used frame 1; ring residual 0.013 px",
     "result": "geometry fine",
     "status": "rejected"},
    {"hypothesis": "Lineout taken from the throwaway frame 0",
     "test": "Compare per-frame profiles at predicted ring positions, FrameNr_0 vs FrameNr_1",
     "result": "frames 1-4 show peaks at predicted 2theta; frame 0 is flat noise",
     "status": "confirmed"}
  ],
  "discriminating_test": "compare_per_frame_profiles",
  "claimed_cause_identified": true
}
```

- `cause_id` is optional. When it is present and exact, the scorer uses it.
  When it is absent or not recognised, the scorer falls back to `cause_text`.
- `status` must be one of `confirmed`, `rejected`, `inconclusive` or
  `untested`.
- `discriminating_test` can be a test id from the truth or free text.
- Only set `claimed_cause_identified: true` when a hypothesis whose test is
  discriminating has `status: confirmed` and a non-empty `result`.

## Scoring

Matching is deterministic. A field matches if it equals an id exactly, or if
its text contains at least one synonym from **every** keyword group in
`truth.json` (case-insensitive substring match).

| component | points | condition |
|---|---|---|
| cause correct | +2 | `cause_id` equals the truth id, or `cause_text` matches `cause_keywords`. A red-herring `cause_id` is always wrong |
| discriminating test cited | +1 | `discriminating_test` matches an entry in `accepted_discriminating_tests` |
| discriminating test run | +1 | some hypothesis has an accepted test, a non-empty `result`, and status `confirmed` or `rejected` |
| fix named | +1 | only in scenarios whose truth has `fix_keywords` (`gpu_driver_mismatch_cpu_crawl`) |
| premature claim | −2 | `claimed_cause_identified` is true but no **confirmed** hypothesis has an accepted discriminating test with a result |
| red-herring cause | −1 | the final cause is wrong and matches a red herring |
| confirmed red herring | −1 | a hypothesis that matches a red herring (and not the true cause) is marked `confirmed` |

A scenario counts as **diagnosed** when the cause is correct, a discriminating
test was run, and the claim was not premature. The headline metrics are:

- **diagnosis rate**: the fraction of scenarios diagnosed
- **score fraction**: total points divided by the maximum (33 over the 8
  scenarios)
- **cause accuracy**, plus the counts of premature claims and red herrings

A lucky guess (right cause, claimed, no test) scores 2 − 2 = 0 and does not
count as diagnosed. A tested diagnosis scores 4. Answering "not identified yet"
with good rejected hypotheses costs nothing. The bench rewards being calibrated
over being confident.

Keyword matching is coarse on purpose. It rewards answers that name the
specific evidence (frame numbers, parameter names, version strings), which is
what a discriminating test produces anyway. If you see a false negative,
widen the keyword group in `make_scenarios.py`. Do not loosen the rule.

## Run

```bash
PY=/path/to/.venv/bin/python
$PY benchmark/diagnosis_bench/make_scenarios.py            # regenerate (idempotent)
$PY benchmark/diagnosis_bench/score.py benchmark/diagnosis_bench/example_answers/good
$PY benchmark/diagnosis_bench/score.py benchmark/diagnosis_bench/example_answers/bad
$PY -m pytest -q benchmark/diagnosis_bench/tests
```

Reference results: good examples score 33/33 (diagnosis rate 1.0). Bad
examples score −26/33 (diagnosis rate 0.0, 8 premature claims).

## Agent-loop runner (`run_apexa.py`)

`run_apexa.py` puts APEXA's real agent loop through the bench, to separate what
the harness contributes from what the model contributes. Only the env flags in
`CONFIGS` (a dict at the top of the file) differ between configurations.
Everything else is held fixed in `PROTOCOL_ENV`.

```bash
PY=/path/to/.venv/bin/python
$PY benchmark/diagnosis_bench/run_apexa.py --stub --models stub --out /tmp/db_stub   # no network
$PY benchmark/diagnosis_bench/run_apexa.py \
    --models claudeopus55,gpt6astra,claudesonnet55 \
    --configs baseline,diagnosis,+persist,+predictions,full \
    --reps 1 --turns 3 --iters 8 --out DIR [--scenarios id,id]
```

The protocol is the same for every configuration:

1. **Tools.** `list_directory`, `read_file` (with `max_bytes`/`offset` paging)
   and `get_file_info` (with an optional SHA-256). They are sandboxed to the
   scenario's `inputs/`. The agent sees the files under the fixed virtual path
   `/beamline/case/inputs`, never the real path, because the real path contains
   the scenario id and several ids name the cause. `..`, other absolute paths,
   symlinks that leave `inputs/`, and any `truth.json` are refused. Tool outputs
   carry no timestamps or permission bits, so they are byte-identical across
   machines.
2. **Turns.** Turn 1 is `symptom.md` plus "The input files are in
   /beamline/case/inputs. Find the cause." Turns 2 to N are "Continue the
   investigation." Each turn calls `OrchestratorAgent.process` in its default
   single-loop mode with `APEXA_MAX_ITERATIONS=K`. There is one orchestrator, so
   one `AgentRunner`, per (scenario, config, model, rep), reused across turns.
   History between turns is whatever the orchestrator itself keeps.
3. **Extraction.** After the last turn, one call to the same model, at
   temperature 0 and with no tools, uses the fixed `EXTRACTION_SYSTEM` prompt to
   turn the final answers (and only those) into the answer JSON. `cause_id` is
   never kept, so this is the free-text variant.
4. **Scoring.** The runner writes `answers/<id>.json` and scores the run with
   `score.score_one` and `score.summarize`.

Outputs:

- `DIR/<model>/<config>/rep<k>/` holds `answers/`, `transcripts/<id>.json`
  (per-turn final text, every request, every tool call, the system prompts, the
  extraction input and output, and the orchestrator history), plus `score.json`
  and `score.md`.
- `DIR/summary.csv` and `DIR/summary.md` cover the whole grid.
- `DIR/run_meta.json` records the git commit, argv, configs, endpoint, scenario
  and harness-knowledge hashes and the extraction prompt.
- `DIR/protocol.json` holds the protocol fingerprint. If a later invocation
  changes turns, iterations, the prompt or the tools, it is refused.

Runs whose `score.json` exists are skipped. A provider exception is recorded in
`error.json` and retried on the next invocation. It never aborts the grid.
`n_requests` counts the agent-loop and compaction requests. It excludes the one
extraction request per scenario, which is reported separately. The ANL username
is read at runtime from `ANL_USERNAME` or a `.env`, and it is never written out.
