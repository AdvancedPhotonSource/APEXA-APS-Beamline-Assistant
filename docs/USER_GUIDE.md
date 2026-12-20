# APEXA User Guide

APEXA (Advanced Photon EXperiment Assistant) runs synchrotron diffraction analysis from
plain-language requests. You describe the job, and APEXA calls typed analysis tools
(MIDAS calibration, integration and HEDM, GSAS-II, TomoPy and others) through MCP tool
servers. Every number it reports should come from a tool that actually ran. When a tool
did not run, the reply says so explicitly.

This guide is for beamline scientists and visiting users. It assumes you know diffraction
and MIDAS concepts. It does not cover installation or internals:

| You want to | Read |
|---|---|
| Install APEXA, connect a model, point it at MIDAS | [INSTALL.md](INSTALL.md) |
| Understand how APEXA is built (agents, servers, ledger, gates) | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Add tools, servers or skills, run the tests | [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md) |

Contents:

1. [Starting a session](#starting-a-session)
2. [Asking for analysis](#asking-for-analysis)
3. [What APEXA asks before doing](#what-apexa-asks-before-doing)
4. [Workflows](#workflows)
5. [Reviewed multi-stage workflows](#reviewed-multi-stage-workflows)
6. [Reports](#reports)
7. [Running on other machines](#running-on-other-machines)
8. [Sessions, canvas and export](#sessions-canvas-and-export)
9. [Command reference](#command-reference)
10. [Tool reference](#tool-reference)
11. [Troubleshooting for users](#troubleshooting-for-users)

---

## Starting a session

### Choose an interface

All interfaces use the same tools, the same session store and the same approval rules.

| Interface | Start (Linux/macOS) | Windows | Where |
|---|---|---|---|
| CLI (terminal) | `./start_beamline_assistant.sh` | `start_beamline_assistant.bat` | `APEXA>` prompt in the terminal |
| Web UI (recommended for interactive work) | `./start_web_viewer.sh` | `start_web_viewer.bat` | `http://localhost:8001` |
| Desktop window | `./start_desktop_ui.sh` | `start_desktop_ui.bat` | Native window showing the same web UI |
| Gradio (experimental) | `./start_gradio_ui.sh` | `start_gradio_ui.bat` | `http://localhost:7860` |

- The **desktop window** is the web UI in an OS-native webview. It picks a free loopback port
  unless `APEXA_DESKTOP_PORT` is set.
- **Gradio has no approval channel.** Anything that needs your approval (see
  [What APEXA asks before doing](#what-apexa-asks-before-doing)) is refused there.
  Use the CLI, web or desktop UI for such work.
- If the launcher reports a missing `.venv`, a missing model connection or MIDAS not found,
  see [INSTALL.md](INSTALL.md).

At startup the CLI prints one line saying which MIDAS it loaded, plus any warnings
(marked with a warning sign) and errors. Successful checks are not listed.

### Web UI layout

| Area | Use it for |
|---|---|
| **Data** (left rail) | Browse server paths and open real files |
| **Analyze** | Configure a workflow; see this session's reviewed workflows and their gates |
| **Results** | Reopen recorded outputs and reports |
| **Chats** | List, resume, rename and archive sessions (shared with the CLI) |
| **Motors** | Motor dashboard (read-only unless the beamline commissioned writes) |
| Header **Chat / Split / Canvas** | How much room chat and the result canvas get |
| Header gear, **LLM connection** | Choose provider and model |

### Sessions: new, resume, rename

A session is one conversation: your messages, the tool results, the model's working
memory, experiment metadata, the active dataset directory and the canvas. Sessions are
saved after every turn to `~/.apexa/sessions` (or `APEXA_SESSION_DIR`). CLI and web UI
share this store when they run on the same host as the same user.

In the CLI:

| Command | Effect |
|---|---|
| `session new [name]` | Archive the current conversation and start a fresh one, optionally named |
| `session save [name]` | Save the current conversation (named snapshot or unnamed) |
| `session rename <new>` | Rename the active session |
| `session rename <old> <new>` | Rename a specific session |
| `session load <name>` | Restore a session and make it active; new turns append to it |
| `session switch <name>` | Same as load, but asks what to do with unsaved scratch turns |
| `session append <name>` | Merge the current turns into an existing session and continue there |
| `session resume` | Reload the most recently active session (also works after `quit`) |
| `session resume <name>` | Same as `session load <name>` |
| `session current` | Show the active session name and message count |
| `session list` | List saved sessions; the active one is marked |
| `session summary` | Show the current session's summary |

The CLI prompt shows the active session name, for example `APEXA(ceria-cal)>`. With
no name, you are in the unsaved scratch slot; `session save <name>` names it.

In the web UI, **Chats** lists CLI and browser sessions together. Selecting one
restores its transcript and canvas. **Refresh** picks up changes made by another
process. **Chats > Resume this session in CLI** shows the exact `session load` command.
Renaming a web session keeps its ID, so checkpoints stay attached. **Archive** hides a
conversation without deleting its record or files.

Reopening a session does **not** restart external jobs. If a turn was interrupted, check
job status and outputs before asking APEXA to retry.

### "This session is in use"

Only one turn at a time may write to a session. If you open a session that another
CLI or web request is using, APEXA refuses with:

> This session is in use by another CLI or WebUI request. Wait for that turn to finish,
> then reload the session. Holder: pid=12345 host=... since=...

To release it:

1. **Wait** if the other turn is genuinely running (a long calibration, for example).
2. **Quit the holder.** In the other CLI type `quit`, or let the web turn finish.
3. If the holder is an old APEXA you no longer need, **kill the named PID** from a
   shell on that host: `kill 12345`.
4. Or ask APEXA from a different session: "list my APEXA processes". `list_processes`
   marks any process holding a session lock. "Stop pid 12345" then calls `stop_process`,
   which asks for your approval first. It refuses other users' processes and APEXA's
   own process chain.

A common cause is a CLI suspended with **Ctrl-Z**: a suspended process still holds the
lock. Bring it back with `fg` and `quit`. Use **Ctrl-C** to abort a running command.
On Windows the holder PID is not recorded in the message; close the other APEXA window.

---

## Asking for analysis

### Give the facts APEXA must not guess

APEXA asks for missing experimental metadata rather than assuming it. You will get a
faster, correct run if your first message includes:

| Fact | Why it matters | Example wording |
|---|---|---|
| Absolute paths | Data, dark and parameter files are resolved on the APEXA host | `/data/run12/CeO2_00042.ge5` |
| Beam energy or wavelength | Wavelength and Lsd are degenerate in a powder fit: a 1 % energy error becomes a 1 % distance error and the strain gate still passes | `at 71.676 keV` |
| Detector (or pixel size and dimensions) | Pixel pitch, panel layout, sentinels, mask | `Pilatus 2M`, `200 µm pixels, 2048x2048` |
| Calibrant | Ring list and lattice | `CeO2 (NIST 674b)` |
| Dark file(s) | A missing dark often gives "no fitted points"; a wrong-exposure dark gives a plausible but wrong Lsd | `dark is dark_00043.ge5` |
| Image orientation (`ImTransOpt`) if known | Cannot be checked after the fit; a mirrored frame still gives a good strain number | `ImTransOpt 2` |
| Output folder | Must be outside the raw `data/` tree | `write to /data/run12/analysis/cal` |
| Sample phases | Space group and lattice of the sample, not of the calibrant | `Ni, Fm-3m, a = 3.524 Å` |

APEXA treats filenames as hints only (`61p332keV`, `650mm`, `ceria`). When an energy,
ESAF, dark pairing, integration grid or sample identity is not supplied, it asks.

### Phrase requests as goals with constraints

Good requests name the data, the goal and any constraints:

```
Calibrate /data/run12/CeO2_00042.ge5 at 71.676 keV with dark /data/run12/dark_00043.ge5.
Detector is a Varex 2923. Write results to /data/run12/analysis/cal.

Integrate every *.h5 in /data/run12/insitu with refined_MIDAS_params_v2.txt from the
calibration, 2-theta 2 to 12 degrees, 2000 channels. Do the first 3 files first.

What should I do with /data/run12/sampleA? (APEXA inspects it and recommends a tool.)

Is this frame spotty or smooth, and what grain size do the spots imply?
Beam 50 x 50 µm, sample 1 mm thick, still frame.
```

Requests that cause trouble:

| Avoid | Instead |
|---|---|
| "Calibrate the file" | Name the file, energy and dark |
| "Integrate each file one by one" | Ask for the whole series; APEXA uses a one-call series tool |
| "Use the usual energy" | State the energy |
| "Put the output next to the data" | Give an analysis folder |
| "Write a script to fit the rings" | Ask APEXA to verify the integration; `verify_calibrant_integration` exists for this |

### One call per series, never a loop

For many files, APEXA uses tools that process the whole set in one call, verify every
output on disk and write a manifest. Looping a single-file tool burns the agent's
iteration budget and has produced fabricated file lists in the past.

| Many of | Tool |
|---|---|
| Calibrant frames | `midas_calibrate_series` |
| Separate image files to integrate | `midas_integrate_series` |
| Frames inside one file | `midas_batch_integrate` |
| 1-D patterns to plot vs time/temperature | `plot_lineout_series_contour`, `track_diffraction_peak_series` |
| Powder patterns to refine | `powder_refine_submit` or `refine_series_submit` |
| In-situ synthesis scans | `synth_fit_series` |

Ask for a small subset first (`max_files=3` gives start, middle and end) to check
parameters and dark matching, then run the full set.

### Start with a recommendation when unsure

"What can you do with /path?" runs `recommend_workflow`, which classifies the input
(single image, series, calibrant, HDF5 with or without embedded dark, grains file,
parameter file, CIF, zarr) and proposes the tool, key parameters and next step.
Nothing is executed. `inspect_dataset_file` reads headers for geometry, energy and frame
counts. `validate_parameter_file` and `diagnose_parameter_file` check a MIDAS parameter
file before a long run.

### What you get back

- Results cite paths returned by the tool and the run's manifest (`APEXA_calibration.json`,
  `APEXA_integration_series.json` and similar). If a file is not in the result, it was
  not produced.
- Status is honest: a run that exited 0 but wrote nothing new is reported as `warning`
  with a `run_note`, not as success.
- A refusal says `NOT run` or carries `nothing_was_run: true`. See the next section.
- Abort a running command with **Ctrl-C** in the CLI. It kills that server's compute
  tree. It is **not** a motor emergency stop: a move already sent to the IOC continues.

---

## What APEXA asks before doing

### Actions that need your approval

Some actions are irreversible or spend shared resources. APEXA stops and asks you
before each one, every time. These checks sit at the single point every tool call
passes through, so no request phrasing or workflow path can skip them.

| Action | Triggered by | Approval prompt |
|---|---|---|
| **Deleting files** | `run_command` or `run_remote_command` containing `rm`, `rmdir` or `unlink`, including inside `bash -c "..."`, after `;`, `&&`, `|` or `xargs` | "APEXA wants to DELETE files" |
| **Stopping a process** | `stop_process`, or a shell command containing `kill`, `pkill` or `killall` | "APEXA wants to STOP a process" (shows pid, host, signal, reason) |
| **Submitting a batch job** | `submit_job` (a `dry_run=True` call only renders the script and is not gated) | "APEXA wants to submit a BATCH JOB" (shows target, queue, cores, GPUs, walltime, command) |

How each interface asks:

| Interface | Prompt | Default |
|---|---|---|
| CLI | `Proceed with deletion? (y/N)` (or submission / stopping it) | Anything but `y`/`yes` denies |
| Web UI and desktop | A confirmation dialog with the exact command | Closing it, disconnecting, or 5 minutes without an answer denies |
| Gradio and any other client | No prompt is possible | Always denied ("no confirmation channel in this interface") |

### Actions that are refused outright

These are not prompts. The tool does not run, and the reply explains why.

| Refusal | When | What to do |
|---|---|---|
| **Raw-data write gate** | A tool's output target (`result_folder`, `output_dir`, `write_file` path, a shell redirect, `mkdir`/`cp`/`mv` target, ...) is inside a raw `data/` folder under the protected store (default `/gdata`). Reading from `data/` is always allowed. | Give an analysis/output folder outside `data/`. Only the operator can override (`APEXA_ALLOW_DATA_WRITE=1`). |
| **Scope gate** | `APEXA_BEAMLINE` is set and the tool belongs to a technique whose handbook is scoped to an incompatible beamline | Check you are using the right technique. The operator can set `APEXA_IGNORE_SCOPE_GATE=1`. |
| **Network tier** | A tool needs the public internet (`fetch_cif_from_mp`, `propose_structures`) and the host is not at `APEXA_NETWORK=web` | Supply the CIF yourself, or run on a web-capable host |
| **Unknown argument** | The model passed a parameter the tool does not accept | APEXA retries with the accepted names it is given |
| **Pending reviewed workflow** | A processing stage belongs to a reviewed workflow awaiting your decision | Approve or reject the gate (see [Reviewed multi-stage workflows](#reviewed-multi-stage-workflows)) |
| **Handbook trap lint** | FF/NF/PF parameter file has an unambiguous unit error (for example `Width` or `MarginRadius` in pixels instead of µm) | Fix the file. Override with `ignore_handbook_traps=True` only after reading the reported `handbook_traps`. |
| **Calibration acceptance gate** | Held-out strain is above `strain_gate_ue` (default 100 µε) | See [Calibration](#calibration). |
| **Motor policy** | The motor is not in the operator's commissioned write list, a move exceeds the allowed travel fraction, or limits/readback are missing | Ask the beamline staff. `confirm_large_move` cannot authorize a move. |
| **Shell policy** | `run_command` is limited to simple inspection commands unless the operator enabled general commands; `caput`/`pvput` are always refused | Use the typed tool for the job |

### Why a refused action says "NOT run"

A refusal message always says plainly that nothing happened, for example:

```
Deletion NOT run (denied by user). The command `rm -r scratch/` was blocked before
execution. The files were NOT deleted.
Job NOT submitted (no confirmation channel in this interface): ...
Scope gate: `run_pf_hedm_workflow` NOT run. ...
```

JSON tool results carry `"nothing_was_run": true`. This wording is deliberate: the model
must not report a deletion, job ID or result that never happened, and you can tell at a
glance that your data and queues are untouched.

---

## Workflows

Each workflow below lists the tool, what to give it, and the traps that cost runs. The
procedures follow the MIDAS per-technique handbooks ("capsules") vendored in
`knowledge_base/capsules/`. APEXA loads the relevant handbook into context the first time
a technique appears in a turn. You can also ask "learn the ff-hedm technique" or
"list techniques".

### Calibration

**Tool:** `midas_auto_calibrate` (one frame); `midas_calibrate_series` (many frames, in
parallel, one call).

```
Calibrate /data/run12/CeO2_00042.ge5 at 71.676 keV, dark /data/run12/dark_00043.ge5,
pixel size 150 µm, output /data/run12/analysis/cal.
```

What to give: `image_file` (the original file; do not pre-average), `energy_kev` or
`wavelength_angstrom`, `dark_file`, `output_dir`, and when known `px_um`,
`image_transform`, `lsd_guess` (µm), `detector`, `parameters_file`/`template_param_file`,
`data_loc` (HDF5 dataset), `skip_frame`/`frame_count`/`frame_reduce`.

Engine choice (`calibration_engine`):

| Value | Behaviour |
|---|---|
| `auto` (default) | Canonical MIDAS v2 four-stage recipe when it can run, otherwise older engines; `engine`, `engine_reason` and `fallbacks` say what ran and why |
| `v2` | Canonical engine or refuse; never downgrades silently |
| `v1`, `legacy` | Older routes, chosen explicitly |

`calibration_pipeline="tilted"` uses MIDAS's single-panel pipeline for unknown or large
tilt (CPU, one phase, square pixels) with a PASS/WARN/FAIL ring-position gate.

Outputs: **`refined_MIDAS_params_v2.txt`** (canonical engine; feed this to integration and
FF-HEDM) or `refined_MIDAS_params_<material>.txt` (older engines), plus
`APEXA_calibration.json`. Always use the `calibrated_parameters_file` path from the result.

The acceptance gate: held-out `stage4_strain_uE_test` must be below `strain_gate_ue`
(default 100 µε). A calibration that fails is returned as an error, not as numbers.
The gate is a fraction of ring radius, so a short sample-to-detector distance reads a
higher microstrain for the same pixel precision. The failure payload includes
`ring_radius_window_px` and `lsd_um`. Look at the ring overlay (in the
[report](#reports)) before concluding the fit is bad, then either set `strain_gate_ue` for
that geometry or pass `ignore_calibration_gate=True` deliberately.

Traps:

- **Energy:** take it from the beamline. Never let APEXA pick the energy with the lowest
  residual; λ and Lsd trade off and the gate still passes.
- **`ImTransOpt`:** detector-mount specific (0 none, 1 flip columns, 2 flip rows,
  3 transpose; several codes apply in order, e.g. `"1 3"`). If none is supplied or found
  in a parameter file, APEXA uses 0 and warns you. A wrong value still gives a good
  strain number.
- **Rings off the detector:** `detector_scope_gate` refuses before fitting, because the
  fitter succeeds on such frames.
- **Zarr input** (`.zip`) only works on the legacy engine.
- **Railed parameters:** a fit that stopped on a search bound reports the same residual
  as a converged one. Check the parameter-rail plate in the report; the levers are
  `tol_tilts_deg` (tilts), `refine_distortion="radial"` then `"none"` (distortion), and
  `lsd_tol_um` plus a wavelength check (Lsd).
- **Low-SNR frame in a false basin:** seed from a good neighbour with
  `seed_from_params=<good refined_MIDAS_params*.txt>`.
- **Data on a remote host:** `midas_auto_calibrate` does not yet run over SSH. It refuses
  ("NOTHING was run") rather than calibrating the wrong file. Run it on the data host or
  stage the image locally.

Related: `estimate_parameters_from_image` (Lsd and beam centre from measured ring radii),
`run_ff_calibration` (FF-HEDM calibrant workflow), `load_calibration_contract` (pin
supplied facts so later calibration calls are bound to them), `list_common_calibrants`,
`xray_calculate` (energy to wavelength; never computed by hand).

### Integration (single file, frame range, series)

| Input | Tool | Notes |
|---|---|---|
| One image | `midas_integrate_2d_to_1d` | Runs `midas-integrate-v2` with a detector mask first; `engine` says what ran. Output in `<image_dir>/integration` unless `result_folder` is given. |
| A frame range inside one file (multi-frame HDF5, multi-panel detectors) | `midas_batch_integrate` | Give `start_frame`/`end_frame`, `data_location`/`dark_location`. APEXA proposes a `result_folder` and asks. |
| Many separate files | `midas_integrate_series` | One call; per-frame darks; manifest `APEXA_integration_series.json`. |
| Live/streaming, integrate plus refine | `run_live_analysis` | `batch` (CPU) or `stream` (GPU, folder or PVA) backends. |

Before integrating, APEXA shows you the `RMin`/`RMax`/`RBinSize` and `EtaMin`/`EtaMax`/
`EtaBinSize` from the calibrated parameter file and asks whether to use or override them.
State them up front to skip the question.

`midas_integrate_series` specifics:

- File selection: `images` (explicit list, kept in order) or `image_dir` + `pattern`
  (default pattern `*.h5`; set `*.tif` for TIFF series). `exclude_substring` skips darks.
  `max_files` takes an evenly spaced subset.
- Output grid in any convention: pixels (`r_min`/`r_max`/`r_bin_size`), 2θ
  (`two_theta_min`/`two_theta_max`/`n_channels`) or Q (`q_min`/`q_max`/`n_channels`).
  If you are matching someone else's output, give their grid.
- Darks: `dark_source="file"` (one `dark_file`, or discovery in `dark_dir` with
  `dark_pattern` and `dark_kind` = `after`/`before`/`any`), `"embedded"` (dark inside each
  file; set `dark_location`), or `"none"`. A separate `.h5` dark's frame is read from
  `exchange/data` by default.
- Output layout: `<result_folder>/<frame>/*_lineout.xy`, `xye/` (TOPAS), `fxye/` (GSAS)
  and the manifest. Only files that produced a lineout are reported `success`.
- `n_parallel` sets how many files run at once (default from free CPU/RAM, up to 16);
  `n_parallel=1` leaves cores free during acquisition. `compute_target` is `auto`,
  `cpu`/`local` or `remote` (an operator-configured Slurm target).

Traps:

- **Dark pairing:** do not let a folder name or nearest frame number decide the dark.
  Confirm exposure and attenuation match. To average a homogeneous background stack, use
  `combine_detector_backgrounds` first and pass its output as `dark_file`.
- **Dark with non-CSV output** (`output_format` = `h5`, `h5-stacked`, `zarr`, `xye`) is
  refused: that integrator path cannot subtract a dark.
- **Masks:** a `MaskFile` from the parameter file is used, else one is built from the
  image. `mask_file="none"` disables masking only when you ask.

Checking results: `verify_calibrant_integration` tests a calibrant lineout against its
predicted rings (verdict PASS, NO_SIGNAL, OFFSET, UNRELIABLE). NO_SIGNAL points to the
wrong frame, dark or data location, not geometry. `compare_integrated_series` checks a
series against a reference on grid, count and values.

Viewing: `plot_lineout_series_contour` (operando contour or waterfall),
`track_diffraction_peak_series` (peak candidate trajectories, not phase IDs),
`run_midas_viewer` (MIDAS desktop viewers), `open_science_view` (web canvas).

### Detector masks

**Tool:** `build_detector_mask`. Produces a MIDAS `MaskFile`: uint8 TIFF, **1 = masked,
0 = valid**, raw detector orientation (do not pre-apply `ImTransOpt`), shape
`(NrPixelsZ, NrPixelsY)`.

| `modes` (comma-separated, OR-combined) | Catches | Needs |
|---|---|---|
| `statistical` (default) | Dead, hot, NaN/Inf pixels | `image_path` |
| `value` | Sentinel values (e.g. Pilatus `-1,-2`) | `sentinels`, or a `detector` with defaults |
| `module_gap` | Tile gaps | A `detector` with a sourced gap layout (only Pilatus 2M today) |
| `differentiable` | Subtle pixels that break ring uniformity | A **calibrated** `param_file` |
| `convert` | Wrap an existing mask (nonzero = masked) | `image_path` |
| `combine` | OR several existing masks | Existing mask files |

`detector=` resolves dimensions and defaults from the registry (eiger2 500k/4m/9m/16m,
pilatus3 1m/2m/6m, varex_2923, ge, ge5, hydra). By default the tool only reports a
paste-ready `MaskFile <path>` line. `write_param=True` backs up `param_file` to
`.bak.<n>` and then inserts the line.

Trap: an **inverted** mask (1 = valid) masks the whole detector. If a run finds zero
peaks right after a mask was added, suspect the mask first.

### Pattern classification and grain size

**Tool:** `classify_diffraction_pattern`. For one **calibrated** frame, decides what
analysis it needs:

| Category | Meaning | Next analysis |
|---|---|---|
| `below_threshold` | No sample signal in the calibrated area | Stop |
| `amorphous` | Broad scattering, no Bragg peaks | PDF (`compute_pair_distribution`) |
| crystalline, ring class **spotty** | Individual grain spots | Grain-resolved HEDM |
| crystalline, ring class **smooth** | Continuous rings | Powder / Rietveld |
| crystalline, ring class **textured** | Smooth but azimuthally modulated | Powder with texture |

The class is reported per phase and per ring, using MIDAS's forward geometry (tilts,
distortion, `ImTransOpt`) from the parameter file. Thresholds are provisional and
returned with the result.

Grain size comes from Poisson counting of spots per ring, and only where spots are
**resolved**: the ring intensity returns to background between spots. On an
**overlapped** ring the result says so and gives no number. A ring whose spots cover more
than half its arc is also overlapped (`counting_limit: spot_fraction`): the merge
correction would exceed 2×. A ring near the cut-off is
flagged `spot_counting_borderline`.

Inputs that control the grain-size estimate:

| Parameter | Meaning |
|---|---|
| `beam_h_um`, `beam_v_um`, `thickness_um` | Illuminated volume |
| `sample_width_um` | Sample width across the beam; 0 means the beam lies inside the sample. A beam wider than the sample illuminates only the sample width. |
| `omega_range_deg` | Rotation covered by the averaged frames (0 = still frame) |
| `acceptance_deg` | Angular acceptance (divergence + mosaic + energy spread) if measured; `-1` = unknown. It is never guessed: with unknown acceptance a still frame gives **no** grain size and a rotation gives a **lower bound**. |
| `phases` | Candidate phases, `name:spacegroup:lattice` separated by `;` (e.g. `Ni:225:3.524`) |
| `skip_frame`, `frame_count` | Frames to average. Averaging many frames of a rotation smooths spots into rings and biases toward "smooth": keep `frame_count` small and set `omega_range_deg = frame_count x OmegaStep`. |

```
Classify /data/run12/sampleA_00010.ge5 with refined_MIDAS_params_v2.txt, phases Ni:225:3.524,
beam 50 x 50 µm, thickness 1000 µm, still frame, acceptance unknown. Output /data/run12/analysis/classify.
```

Output: `pattern_classification.json`/`.npz` in `out_dir`. Run `generate_run_report` on that
folder for figures. When comparing several files, ask for one table of file, ring, class,
spot count and grain size (or the reason there is none).

### Planning a measurement

**Tool:** `plan_diffraction_measurement`. Before measuring: will this sample's spots be
resolvable, ring by ring, and should you measure grain-resolved FF-HEDM, use a smaller
beam, or treat it as powder?

Give `space_group`, `lattice`, `wavelength_A`, `lsd_um`, `px_um`, `grain_diameter_um`
(from a small-beam classification or an earlier FF reconstruction), beam size, thickness,
`sample_width_um`, `omega_step_deg`, and when known `acceptance_deg`, `spot_px`,
`spot_omega_deg`, `min_beam_h_um`/`min_beam_v_um`. Anything not given is listed as an
assumption.

It returns per ring the expected spots (still frame and rotation series), the fraction
free of neighbours, the largest grain count that keeps `target_isolated` of them free, and
a recommendation with the beam size that would work. Rings crowd in a definite order (for
FCC, 311 before 111/220, 200 last).

### Checking against a grain map

**Tool:** `validate_spot_counts`. Compares a `classify_diffraction_pattern` result with an
FF/NF-HEDM `Grains.csv` of the same sample. The grain map is cut to the beam footprint,
forward-modelled with MIDAS (`midas-diffract`), merged at the measured spot width and
counted per ring like the classifier.

- It fits the angular acceptance per ring as a **bracket**: between the fit with grains
  that touch the beam (overcounts edge slivers too weak to see) and with grains centred
  in it (misses grains cut by the beam edge). With grains comparable to the beam, the
  centred-only value grows as the beam shrinks; read the bracket. Rings agree when one
  acceptance lies inside every bracket; that value can be passed back as `acceptance_deg`.
- A ring with fewer measured spots than the grain map gives even at zero acceptance is
  flagged `hidden_overlap`: the classifier merged overlapping spots and called the ring
  resolved. High-multiplicity rings (311, 220 for FCC) show it first.
- `generate_run_report` on a folder of validations (one per file, in subfolders) plots
  the bracket per ring against beam size: a flat answer means the model holds.
- More measured spots than the map can produce is reported with candidate causes.
- Overlapped rings are not compared.
- Like for like: each predicted spot marks the η bins its width covers, with the
  classifier's own bin for that ring, and runs of marked bins are counted, exactly as the
  classifier counts. The predicted covered fraction is reported beside the measured one.
  Counts are scaled by the arc the classifier measured over the arc on the detector.
- Give `beam_z_um` (beam height in grain-map coordinates), `beam_y_um` (horizontal
  offset from the rotation axis) and `omega_start_deg` if known. An unknown height is
  averaged over beam centres across the map's z extent; an unknown ω over `n_windows`
  rotation positions. Both appear in `assumptions`.

### FF-HEDM

**Tool:** `run_ff_hedm_full_workflow` (runs `midas-pipeline --scan-mode ff`).

Suggested order:

1. `validate_parameter_file` / `diagnose_parameter_file` (pipeline `ff`); read
   `handbook_traps`.
2. `calibrate_ring_thresholds` on the converted `.MIDAS.zip` to get data-derived
   `RingThresh` lines. Never copy `RingThresh` from a template (gives 0 peaks).
3. `run_ff_hedm_full_workflow(result_folder, param_file, data_file?, ...)`.
4. `verify_ff_reconstruction` to check the on-disk artifacts independently.
5. `generate_ff_reconstruction_report` on `LayerNr_<N>` when `report_ready` is true.

Key parameters: `start_layer`/`end_layer`, `n_cpus` (0 = automatic), `device`,
`skip_stages`, `resume_from` (stage name, e.g. `indexing`), `grains_seed_file`,
`detectors_json` (multi-detector), `process_grains` (default true, produces `Grains.csv`),
`machine`/`n_nodes`/`shard_gpus` (offload via parsl), `host`.

- Indexer and refiner backend: only `c-omp` is accepted by current MIDAS. The `python`
  backends were removed and are rejected.
- `data_file` is optional: a `.MIDAS.zip` skips conversion; a raw file points the pipeline
  at its folder; empty uses `RawFolder`/`FileStem`/`StartNr`/`EndNr` from the parameter file.
- Honest status: `total_grains` counts only files this run wrote. A previous run's
  `Grains.csv` appears under `stale_grains_on_disk`. Status is `warning` when nothing new
  was written or 0 grains were found.
- If the data is on a registered remote host, the whole run executes there, with the
  handbook lint run on the remote parameter file first.

Silent-corruption traps (the lint blocks the unambiguous ones):

| Trap | Effect |
|---|---|
| `Width`, `MarginRadius` entered in pixels (they are µm) | Empty `InputAll.csv` |
| Calibrant `LatticeConstant`/`SpaceGroup` left in a sample file | Wrong indexing |
| `ImTransOpt` differs from calibration | Mirrored geometry |
| Standalone dark `.h5` read from the wrong dataset | Dark frame lives at `exchange/data` |
| `RingThresh` copied from a template | 0 peaks |

Post-processing: `read_grains_summary`, `match_grains` (across states/layers),
`calculate_misorientation`, `compute_grain_stress`, `get_material_stiffness`,
`correct_d0_equilibrium`, `analyze_slip_systems`, `refine_grain_lattice`. Advanced
pipeline control: `run_ff_pipeline` (differentiable PyTorch pipeline with resume, solver
and sharding options).

### NF-HEDM

**Tool:** `run_nf_hedm_reconstruction` (runs `midas-nf-pipeline run`).

1. `refine_nf_parameters` on a calibrant to refine Lsd, beam centre, tilts and wedge;
   paste the refined geometry into the parameter file.
2. `run_nf_hedm_reconstruction(param_file, result_folder, ...)`. Optional:
   `ff_seed_orientations=True` to seed from FF `Grains.csv`, `do_image_processing`,
   `start_layer`/`end_layer`, `min_confidence` (default 0.6), `device`, `resume_from`,
   `refine`.
3. Outputs: `<MicFileText>.mic`, `<stem>_consolidated.h5` and `GrainsLayer<N>.csv`.
   (No file called `Grains.mic` is written.)

Single vs multi-resolution is set by the parameter file (`GridRefactor`), not a flag.
NF needs real raw images; there is no NF simulate mode in this tool.

Traps: do not set `SkipFrame 1` in an NF file (a GE far-field rule). Trailing `# comments`
on parameter lines are stripped into a `*.apexa_clean.*` copy automatically (reported as
`param_sanitized`). Related tools: `preprocess_nf_data`, `extract_grain_centroids`,
`convert_nf_to_dream3d`, `overlay_ff_nf_results` (symmetry-aware FF vs NF comparison).

### PF-HEDM

**Tool:** `run_pf_hedm_workflow` (runs `midas-pipeline --scan-mode pf`). Needs
`n_scans > 1`, one `.MIDAS.zip` per scan position discovered from `RawFolder`/`FileStem`
in the parameter file.

Give `result_folder`, `param_file`, `n_scans`, `scan_step_um`, `beam_size_um` (half-width).
For a per-frame TIFF or `.h5` series pass `num_files_per_scan` (e.g. 1440); the pipeline
default of 1 silently yields a 0-voxel layer. `scan_work_dir` holds per-scan
intermediates; APEXA always sets it (default `<result_folder>/scan_work`) so nothing is
written beside the raw data. Backends: `c-omp` only.

Outputs: per-layer `Grains.csv` and a voxel orientation/strain map.

### Forward simulation

| Modality | Tool | Input | Output |
|---|---|---|---|
| Far-field | `run_forward_simulation` | `Grains.csv`, EBSD text (Euler in degrees), `.vtk` or `.bin`, plus a parameter file | `<prefix>_scanNr_X.zip` images, `SpotMatrixGen.csv` when `WriteSpots 1` |
| Near-field | `run_nf_forward_simulation` | `.mic` file plus NF parameter file | Hit-count images, `SimulatedSpots.csv`, `SpotsInfo.bin` |

- Both are MIDAS C binaries and need a built MIDAS clone (`MIDAS_PATH`). If
  `validate_midas_installation` does not show them, no simulation can run.
- FF needs `n_cpus`. `positions.csv` is required when `nScans > 1`.
- **NF `.mic` Euler angles must be in radians.** Degrees give silently wrong orientations.
- An exit code of 0 with no fresh output is reported as `warning`.
- Remote data is refused; run on the data host.
- Scanning (PF) simulation was removed in MIDAS v11; `scanning_mode` returns an error.

### Powder refinement (GSAS-II)

Two paths:

| Use | Tool | Input |
|---|---|---|
| MIDAS caked output (`.zarr.zip`, `.MIDAS.zip`) with your CIFs | `run_gsas_refinement` (MIDAS server); `engine` can add MAUD | One observation per call |
| Any powder pattern, batches, series, live frames, no CIF | `gsas2` server tools | Patterns + instrument file + CIFs, or COD retrieval |

Common `gsas2` requests:

| Ask for | Tool |
|---|---|
| Refine one pattern and say whether to trust it | `refine_pattern` |
| Candidate structures when you have no CIF (needs web) | `propose_structures` |
| How should this pattern be refined, before fitting | `plan_refinement` |
| Independent, sequential, joint, phase-search or optimization jobs | `powder_refine_submit` |
| An ordered series (compatibility wrapper) | `refine_series_submit` |
| Poll a job | `refinement_status` |
| Cancel, retry or resume | `powder_job_control` |
| HTML report | `powder_report` |
| Is an old refinement still usable | `assess_refinement` |
| Step-by-step human-reviewed Le Bail then Rietveld | `powder_review_prepare`, `powder_review_control` |
| Arriving frames | `powder_live_ingest` |
| Compare refinement policies | `powder_strategy_sweep_submit`, `powder_compare` |
| GSAS-II tutorials and native operations | `gsas2_tutorials`, `gsas2_capabilities`, `gsas2_workflow_submit`, `gsas2_workflow_status`, `gsas2_workflow_cancel` |

Each observation needs `data_path`, `instrument_path` and `cif_paths`, plus axis and units
(`two_theta`/`degree`, `q`/`1/angstrom`, `d`/`angstrom`, `tof`/`microsecond`) and the
reader `format`. Give `sample_id`, `conditions` (e.g. temperature, scan coordinate),
`calibration_status` when known. Long jobs are durable: you can close the session and
poll later. Each submission writes `powder_report_<group-id>.html` to its `output_dir`
when all jobs finish.

Reading results:

| Field | Meaning |
|---|---|
| Execution completed | The process produced a result; not scientific validation |
| `scientific_status="blocked"` | At least one configured check failed |
| `scientific_status="provisional"` | No configured check failed; some may be unavailable |
| `evidence_coverage` | Status per area: physical state, geometry, covariance, convergence, constraints, calibration |
| `max_steps`, `wall_clock`, `idle` stops | Budget stops, not convergence |

No current engine path emits `qualified`. Phase fractions are of modelled crystalline
material only. M20 from `propose_structures` is a ranking heuristic: a low value means
widen the search, not refine harder. In a closed loop, treat a flagged result as a reason
to skip the point. Image-guided proposals (`powder_evidence`, `powder_advise`,
`powder_trial`, session tools) are covered in [reference/powder-refinement.md](reference/powder-refinement.md) and
[reference/gsas2-workbench.md](reference/gsas2-workbench.md).

### Tomography

**Tools:** `survey_tomo_stack` then `run_tomo_reconstruction` (projection stacks);
`inspect_tomo_hdf5` then `run_tomo_hdf5_recipe` (Data Exchange HDF5 with a YAML recipe).
Requires a native TomoPy environment (`APEXA_TOMO_PYTHON`); without it the tools return a
structured error.

Order:

1. `survey_tomo_stack` first: dimensions, flat/dark layout (from measured frame means),
   transmission, μ·D, truncation. Resolve every `halt` before reconstructing.
2. Geometry from metadata: `pixel_size_um`, `omega_step_deg`, `omega_start_deg`, energy.
3. `run_tomo_reconstruction`. `handedness` and `pixel_size_um` are **required**; APEXA
   refuses rather than default them.

Rotation centre: pass `rotation_center` if known; otherwise `center_sweep=[lo, hi, step]`
writes one slice per centre for you to pick, or it auto-finds one. For a mask from a
propagation-contrast scan, use `phase_retrieval=True` with `propagation_mm` and
`energy_kev` first, or thresholding gives a hollow shell.

Three failures reconstruct cleanly and look right: a mirrored volume (wrong handedness),
a wrong pixel size, and truncation (cupping that looks like a density gradient).
Success means a fresh, non-degenerate volume was written; it does not verify scale or
handedness.

### In-situ synthesis series

**Tools** (`synthesis` server): advisory batch analysis of phase evolution vs
temperature. One call per series, never per scan. Requires `APEXA_SYNTH_PYTHON`, and
`APEXA_SYNTH_CODE` for the fitting engine (not shipped with APEXA).

1. `synth_ingest_xy` (raw EDXRD `.xy` only): needs the energy calibration `p0`/`p1`/`p2`,
   the fixed `two_theta_deg` and the temperature calibration from you. They are never
   guessed.
2. `synth_inspect_series`: scan count, ranges, model-free quick look. Choose the fit window.
3. `synth_pca_map` (optional): where the pattern changes.
4. `synth_fit_series`: global multiphase fit. Read the transparency block: per-scan Rp,
   worst scan, parameters at bounds, constraint-frozen phases, zero-scale scans.
5. `synth_fit_kinetics`: Avrami kinetics on a consumed phase.
6. `synth_recommend_step`: advisory next temperature step. **Nothing is actuated.**
7. `synth_report`: report with a verdict; LOOK on median Rp above 0.6, non-thermal lattice
   drift, a mid-series phase dropout, or a railed parameter.

Traps: the d-window must match the analysis you compare against (a wrong window converges
everywhere at Rp near 0.8); `abc_scale_permil` is parts per thousand; the wavelength in
EDXRD files is a pseudo value for Lorentz-polarisation only, so do not correct it;
fractions are modelled crystalline fractions.

### BCDI (Bragg coherent diffraction imaging)

**Tools** (`bcdi` server, cohere backend; 1-ID-E and 20-ID-E). Usually the step after an
FF-HEDM reconstruction of the same sample. Requires a cohere env
(`APEXA_COHERE_PYTHON`; found automatically on copland/chutoro).

1. `check_bcdi_environment`: cohere version, GPUs, and which known cohere defects this
   build has. The defects decide what the lint enforces.
2. `pick_bcdi_targets` (optional): a grain's reflections from an FF layer
   (`SpotMatrix.csv`, `Grains.csv`, `hkls.csv`) with signed hkl, ω, η, 2θ and FF spot ID.
   Detector motor positions for the BCDI detector are not computed.
   `estimate_bcdi_fringes` on a measured scan gives the crystal size along detector x, y
   and the rocking direction, and the pixels per fringe (phasing needs at least 2), from
   band-summed profiles with minima at least 2σ (`min_sigma`) above Poisson noise. Distance and pixel
   size are never assumed.
   `map_bcdi_reflections` takes several scans of one grain, maps each onto Q in the
   crystal frame (FF orientation + detector zero), indexes it and compares the blob
   shapes: a ParaView `.vtp`, an offline `.html` viewer and a plate. Reflections whose
   blob differs from the others, or sits off its lattice point, are flagged before phasing.
3. `setup_bcdi_experiment`: writes the cohere `conf/` files (single or multi-peak), runs
   cohere's verifier and the lint. **Energy and detector are required**; they are never
   guessed.
4. `run_bcdi`: preprocess, GPU phasing (the GPU with most free memory), post-processing.
5. `summarize_bcdi_run`, then `generate_run_report` on the experiment folder: error
   curve, central slices of the object, multi-peak weights.

Traps enforced on the current beamline build (cohere_dev3, 4.4.0): multi-peak geometry
cannot be computed for aps_1ide/aps_20ide, so per-peak geometry must be supplied
(`peaks_prepared=True`); a twin plane parallel to the sample axis gives NaN geometry;
an integer `adapt_threshold_init` disables the weight gate (setup writes a float); 20-ID
without `darkfield_filename` silently skips the in-file dark; the CPU path crashes.
cohere's own documentation is in the knowledge base (`query_hedm_knowledge(...,
technique="bcdi")`).

### Capability packages (PDF, defects, DFXM, ...)

Specialised MIDAS packages. Each payload carries `mode` and `real_data_supported`; synthetic
and deferred tools never produce a real-data result.

| Tool | Package | Status |
|---|---|---|
| `compute_pair_distribution` | midas-pdf | **Real data.** I(Q) or I(2θ) plus composition to S(Q) and G(r) |
| `analyze_grain_defects` | midas-defect | **Real data.** Dislocation, asterism and polytype analysis from FF diffuse scattering |
| `fit_grain_odf` | midas-grain-odf | **Real data.** Per-grain orientation distribution from FF data |
| `simulate_2d_diffraction` | midas-2d | **Synthetic only** (`real_data_supported: false`). 2-D / ultrafast coherent diffraction demo |
| `design_xaf_experiment` | midas-xaf | **Synthetic only.** Anvil-cell (cross-axis faceted) experiment design |
| `simulate_dfxm_image` | midas-dfxm | **Synthetic only.** DFXM forward model on a uniform-strain field |
| `invert_pf_grain_odf` | midas-pf-odf | **Deferred, not real-data-supported.** Confirms the capability and lists required inputs |
| `invert_pink_beam` | midas-pink | **Deferred, not real-data-supported.** Confirms the capability |

### Motors and alignment

**EPICS motors** (`motor` server). Reads are always available. Writes are read-only by
default: a motor can move only if the beamline staff commissioned its exact PV in the
operator configuration. Limits, readback, alarm and motion state are checked before every
move; any missing value refuses the move.

```
What is the position of motor m1?
Show the status of m1, m2 and m3.
Move m1 to 25.3.         (only if m1 is commissioned for writes)
Stop motor m1!
```

- Always ask for status before a move.
- `stop_motor` uses an independent path and is never blocked by other motor locks. The
  device must be a known commissioned or stop-listed PV.
- A move larger than the configured travel fraction is refused; `confirm_large_move`
  cannot authorize it.
- Homing, limit and description changes need separate operator enablement.
- Ctrl-C in the CLI does not stop motion already sent to the IOC. Use `stop_motor` or
  the beamline's physical stop.
- `EPICS_MOTOR_PREFIX` sets the default IOC prefix.

**Alignment** (`alignment` server):

| Task | Tools | Notes |
|---|---|---|
| Diode 1-D peak scan | `preflight_alignment`, `run_alignment`, `get_alignment_status`, `resume_alignment`, `submit_alignment_observation`, `stop_alignment` | **Simulation, replay and read-only shadow only.** Hardware/live mode refuses (`broker_unavailable`). `stop_alignment` stops recommendations only, not hardware. |
| Rotation axis from a tomo stack | `fit_rotation_axis` | Analysis only; proposes correction moves, issues none |
| Beam and beamstop location | `grab_pva_frame`, `analyze_detector_frame` | Reads one PVA frame (needs the alignment extra) |
| History of past runs | `ingest_experiment_h5`, `ingest_experiment_archive`, `query_alignment_history`, `recommend_initial`, `list_alignment_tasks` | Typical starting values from past good runs |

Details: [Architecture: alignment runtime](ARCHITECTURE.md#alignment-runtime).

---

## Reviewed multi-stage workflows

For multi-step processing, APEXA can prepare an immutable plan that stops for your review
before each stage. Recipes: calibration + integration, FF, NF and PF reconstruction,
powder refinement, tomography, synthesis, BCDI and alignment (software modes).

- The model prepares a plan (`prepare_scientific_workflow`); preparation runs nothing.
- You approve or reject each gate in **Analyze** (web) or the CLI.
- Every completed stage pauses for result review. Approval lets processing continue; it
  does not turn a provisional scientific verdict into an accepted one.
- Ordinary chat never approves a gate. Typing "ok" does nothing to a pending workflow.

CLI commands:

```
workflow catalog
workflow list
workflow show WORKFLOW_ID
workflow approve WORKFLOW_ID GATE_ID REVISION "review reason"
workflow reject WORKFLOW_ID GATE_ID REVISION "review reason"
workflow cancel WORKFLOW_ID REVISION
```

CLI actions require the workflow's owning session to be active. `APEXA_WORKFLOW_MODE=graph`
makes the planner prefer these plans for multi-step requests. Cancelling a workflow does
not stop a motor or prove a remote job stopped. Details: [Architecture: FF-HEDM workflow graph](ARCHITECTURE.md#ff-hedm-workflow-graph).

---

## Reports

### Run reports: `generate_run_report`

Ask "make a report for /data/run12/analysis/cal" after a calibration, integration series,
classification or any run that left a manifest. It writes **one self-contained HTML file**
with every figure embedded, so it opens on an air-gapped machine. Cite the returned
`report` path; the filename is built by the tool and existing reports are never
overwritten.

The report leads with a verdict:

| Verdict | Meaning |
|---|---|
| **PASS** | Accepted, and nothing flagged |
| **LOOK** | Accepted by the gate, but something the gate does not measure is wrong. Read the flags before using it. |
| **FAIL** | Not usable as a result |
| (dash) | No status recorded |

A calibration whose gate passed while a parameter sat on a search bound is LOOK, not PASS.
In one rotation series, 23 of 35 gate-passing calibrations had a parameter pinned to a
bound.

**The parameter-rail plate** draws each refined parameter as its position inside its own
allowed interval, so a railed parameter is visibly at the wall. Each finding carries the
lever for that specific failure:

| Railed parameter | Lever |
|---|---|
| `tx`, `ty`, `tz` | Wider tilt bounds: `tol_tilts_deg` (e.g. 10) |
| Distortion (`p*`, `a_*`, `phi_*`) | `refine_distortion="radial"`, then `"none"` |
| `Lsd` | Larger `lsd_tol_um`, and check the wavelength (λ and Lsd are degenerate) |

When you agree to a lever, ask APEXA to rerun with it.

Calibration plates (ring overlay, cake, residuals) are drawn from MIDAS's own forward model
on the refined parameter file. Before showing them the report re-measures the rings; if
that disagrees with the manifest's gate number, the plates are **withheld** with a red
"inconsistent" finding. Treat that as a problem to resolve. Without MIDAS available the
plates are skipped with a note.

Arguments: `run_dir`, optional `out`, `esaf_file`, `logbook`, `logbook_host`,
`logbook_entries`, `title`, `open_it`.

### Experiment identity (ESAF) and file naming

Export the ESAF to a file beside the data, named `esaf.json`, `esaf.csv`, `esaf.txt`,
`esaf.pdf` or `esaf.docx` (upper-case `ESAF.*` also works). APEXA searches at and above
`run_dir`. It supplies the header (number, title, PI, experimenters, beamline) and the
filename:

```
<esaf>_<sample>_<stage>_<scans>_<timestamp>.html
e.g.  NNNNNN_Ceria_calibration_000269_20261014-1346.html
```

Nothing is invented. Unknown fields are omitted, and with no ESAF APEXA asks you rather
than inferring the experiment from a path.

### Logbook

`read_logbook` reads the beamtime logbook, over SSH when it lives on another machine
(`path` like `host:/path/logbook.md`, or `path` + `host`), or a shared document URL on a
web-capable host. It returns the **most recent** entries verbatim with timestamps. Set
`APEXA_LOGBOOK` (and `APEXA_LOGBOOK_HOST`) so you do not have to give the path each time.
APEXA quotes entries rather than paraphrasing them; any summary is labelled as one.

### ESAF from the APS database

`read_esaf(esaf_id)` reads an ESAF from the APS Data Management service with
`dm-get-esaf`, on that beamline's DM host. Each DM host serves only its own station:
copland reads 1-ID (station `1ID`), lyapunov reads 20-ID (station `20ID`). Set
`APEXA_ESAF_HOSTS=1ID=copland,20ID=lyapunov` and pass `station` or `beamline`. It is
read-only, uses the station's own DM login, and keeps only identity fields: number, title,
status, sector, GUP, dates, PI and experimenter names. Badge numbers, e-mails, hazards and
materials are dropped. Without a number, `read_esaf(search="kamath_jun26")` lists the station's ESAFs whose
experimenters or title match the name words and whose dates overlap the month; several
matches come back as a list to choose from, and a name that matches only outside the
month comes back as unconfirmed near misses. `generate_run_report(run_dir, esaf_id=...)` uses the same source
for the report header and filename. `APEXA_ESAF_HOST` (default
`APEXA_ANALYSIS_HOST`) is used when no station is given; `APEXA_DM_SETUP` overrides the
setup script (default: the first of `/home/dm/etc/dm.setup.sh` and
`/home/dm_id/etc/dm.setup.sh` that exists). If the
ESAF cannot be read, APEXA says so and asks; it never fills the fields in itself.

### Other reports

| Report | Tool |
|---|---|
| FF-HEDM reconstruction (`report.html` from `LayerNr_<N>/Grains.csv`) | `generate_ff_reconstruction_report` |
| Powder refinement (fit plots, decisions, checks) | `powder_report` (also written automatically per submission) |
| In-situ synthesis fit | `synth_report` |
| BCDI reconstruction (error, object slices, weights) | `generate_run_report` on the cohere experiment folder |
| Final decision manifest with artifact hashes | `finalize_result` |

---

## Running on other machines

APEXA often runs on a different host from the one holding the data. Three mechanisms
exist; your operator configures them.

### Typed tools routed to the data host

The operator maps data-root prefixes to analysis hosts (registry file, or
`APEXA_ANALYSIS_HOST` for a single host). A routed tool whose input lives under a
registered root runs on that host over SSH, with all its checks intact.

| Tool | Remote behaviour |
|---|---|
| `calibrate_ring_thresholds` | Runs on the data host |
| `run_ff_hedm_full_workflow` | Runs on the data host; handbook lint runs on the remote parameter file first; `result_folder` must be on the same host |
| `midas_calibrate_series` | Takes `host`; each frame goes through `midas_auto_calibrate` |
| `midas_auto_calibrate` | **Refuses** remote data ("NOTHING was run"); run it on the data host or stage the image |
| `run_forward_simulation`, `run_nf_forward_simulation` | Refuse remote data |
| Other typed tools | Local only |

You can force a host with the tool's `host=` argument ("run it on host X"). Remote
execution is chosen only on an explicit host, a registered prefix or a confirmed remote
file, never because a local file is missing, because MIDAS writes outputs next to the data.

`run_remote_command` runs a shell command on a remote host. It is unguarded by the
handbook lint, needs key-based SSH, and needs the operator's general-command setting.
Prefer the typed tool when one exists.

### Batch jobs on shared compute

| Step | Tool | Notes |
|---|---|---|
| See machines and queues | `list_compute_targets` | Live limits and whether your account may use each queue |
| Submit | `submit_job` | **Asks for approval every time.** Checked against live queue limits first. `dry_run=True` shows the batch script without submitting. `workdir` must be visible to compute nodes. Locked queues need `allow_locked_queue=True` and your explicit request. |
| Monitor | `job_status` | State, exit status, node, walltime, log tail |
| Cancel | `cancel_job` | Confirm with `job_status` |

```
Which compute targets can I use, and what are the queue limits?
Show me the batch script to run this FF series on 64 cores, dry run only.
```

For MIDAS FF/PF on a GPU cluster, the workflow tool's `machine`/`n_nodes`/`shard_gpus`
options manage their own jobs. GPU queues may run one job per user at a time. Compute
nodes without internet cannot download packages or model weights.

`midas_integrate_series(compute_target="remote")` submits a series integration to an
operator-configured Slurm target beside the data (see [Install: remote analysis hosts](INSTALL.md#remote-analysis-hosts)).

### Processes on this or another host

| Step | Tool |
|---|---|
| List your MIDAS and APEXA processes (pid, parent, elapsed, CPU, memory, command; marks session-lock holders) | `list_processes` (`host=` for another machine, `match=` to filter) |
| Stop one | `stop_process` (asks for approval; TERM first, KILL only if TERM failed and you agree; children first unless `include_children=False`) |

### Getting results onto your laptop

See [Export](#export-results-to-your-own-computer) below.

---

## Sessions, canvas and export

### Sessions

Covered in [Starting a session](#starting-a-session). Additional points:

- A session restores human messages, recorded tool results, the model's structured memory
  and summary, experiment metadata, selected model, active dataset directory, canvas tabs,
  pins, comparison, prompt draft and viewer settings.
- Sessions are host storage, not synchronisation between a laptop and a beamline host.
  To share one workspace, run the CLI on the APEXA host (over SSH if needed).
- Workspace edits save after a short delay. **Save workspace now** flushes them; **Reload
  saved workspace** discards local edits in favour of the last saved snapshot.
- `clear` empties the conversation; `clear tools` drops tool-call history but keeps prose
  (useful when old tool output is confusing the model).

### Canvas (web and desktop)

The canvas holds results from the current conversation: plots, detector views, crystal
structures, refinement workbenches, reports and tables. Each tab is one result.

| Action | Result |
|---|---|
| A tool returns a visual result | A tab opens and becomes active |
| Same result arrives again | Updates in place without reopening a tab you closed |
| Close a tab | Hidden from the strip; kept in **History** |
| Pin | Marks a favourite in History |
| **Compare** on two tabs (or select two cards in **Gallery**) | Side-by-side comparison |
| Remove from History | Removes the canvas entry only; never deletes the file or reruns a tool |

Ask "show /path/structure.cif" or "show this detector sequence" to open it with
`open_science_view` (CIF, detector image/sequence, or existing HTML report on the APEXA
host). Reopening a sequence fetches the saved source; it does not rerun a reconstruction.
Keyboard: Left/Right selects tabs, Home/End first/last, Delete closes. Themes: the header
button cycles Classic light, Dark and Midnight. 

### Export results to your own computer

`export_results` gets reports, refined parameter files, manifests and figures onto your
own computer with a SHA-256 check on every file. It never pushes to your laptop.

| APEXA runs on | Mode | What happens |
|---|---|---|
| The data host | **stage** | Files are collected in `<run_dir>/export_<name>_<timestamp>/` with `export_manifest.json` and `SHA256SUMS`. APEXA returns a `pull_command` (rsync over SSH) and a `verify_command` for **you** to run on your laptop. |
| Your laptop, data on a remote host | **pull** | Files are copied over SSH into `APEXA_EXPORT_DIR` (or `dest_dir`) and re-hashed; each file is reported `verified`, `checksum_mismatch`, `pull_failed` or `unreadable_remote` |

```
Export the calibration report and refined parameters from /data/run12/analysis/cal.
```

Settings: `APEXA_EXPORT_DIR` (destination on the laptop), `APEXA_EXPORT_ROUTE` (SSH jump,
e.g. `-J you@jumphost`), `APEXA_EXPORT_ACCOUNT` (account that owns the files). Credential
files are refused, nothing is written into raw `data/`, and pull mode is capped at 2000
files (stage and rsync for larger trees). Once files land in a synced folder (Box,
OneDrive), the sync client uploads them; APEXA never handles cloud credentials.


---

## Command reference

### CLI commands (typed at `APEXA>`, not sent to the model)

| Command | Effect |
|---|---|
| `help` | Show the command list |
| `quit` | Exit; the session is autosaved (resume with `session resume`) |
| Ctrl-C | During a command: abort it and kill its compute tree. At an idle prompt: exit. |
| `session ...` | See [Sessions: new, resume, rename](#sessions-new-resume-rename) |
| `workflow ...` | See [Reviewed multi-stage workflows](#reviewed-multi-stage-workflows) |
| `clear` | Clear conversation history |
| `clear tools` / `forget tools` | Drop tool-call turns, keep the prose |
| `models` | List available models |
| `model <name>` | Switch model for the next turn |
| `profile` | Show or list LLM connection profiles |
| `profile <name>` | Switch gateway, model and credential together |
| `profile refresh` | Re-probe the network and re-select a profile |
| `profile key <preset>` | Store a personal API key in the OS keyring |
| `tools` | List the analysis tools loaded in this session |
| `servers` | Show connected tool servers |
| `stats` | Interaction log statistics |
| `timing` | Toggle per-response timing display |
| `ls [path]` | Quick directory listing |
| `batch integrate <glob> with <param_file> [dark]` | Integrate matching files after a yes/no confirmation (asking for a series in plain language uses `midas_integrate_series`, which writes a manifest; prefer that) |
| `image analyze\|quality\|rings <file>` | Quick image checks |
| `plot 2d\|radial\|1d <file>`, `plot compare <f1> <f2> ...` | Quick plots |
| `monitor start <dir>`, `monitor stop\|status\|check` | Watch a directory for new images |
| Shell commands (`pwd`, `cat`, `head`, `grep`, `caget`, `./script.sh`, ...) | Run directly when the line clearly looks like a shell command |

`abandon workflow` (or `cancel workflow`) drops the legacy FF-HEDM graph checkpoint for
this session after you have inspected its jobs; it does not stop jobs or delete outputs.

### Environment settings a user might touch

Set in `.env` or before launch. Connection and MIDAS paths are covered in
[INSTALL.md](INSTALL.md).

| Variable | Default | Effect |
|---|---|---|
| `ARGO_MODEL` | `claudeopus5` | Model at startup (`model <name>` overrides in-session) |
| `APEXA_SHOW_TIMING` | unset | `1` shows response times (same as `timing`) |
| `APEXA_TIMING_LOG` | `~/.apexa/timing.jsonl` | Per-call timing log path |
| `APEXA_SESSION_DIR` | `~/.apexa/sessions` | Session store; set the same value for CLI and web |
| `APEXA_AGENT_MODE` | `single` | `legacy` uses the older keyword-routed specialist agents |
| `APEXA_WORKFLOW_MODE` | unset | `graph` makes the planner prefer reviewed workflows |
| `APEXA_NETWORK` | `internal` | `data`, `internal` or `web`; only `web` allows `fetch_cif_from_mp` and `propose_structures` |
| `APEXA_BEAMLINE` | unset | Enables the scope gate, e.g. `1-ID-E` |
| `APEXA_STAGE_GUARDRAILS` | on | `0` stops per-stage handbook injection |
| `APEXA_TOOL_DISCLOSURE` | on | `0` sends every tool schema on every request instead of a core set |
| `APEXA_ANALYSIS_HOST` | unset | Default remote analysis host |
| `APEXA_LOGBOOK`, `APEXA_LOGBOOK_HOST` | unset | Default logbook location for `read_logbook` and reports |
| `APEXA_ESAF_HOSTS` | unset | DM host per station for `read_esaf`, e.g. `1ID=copland,20ID=lyapunov` |
| `APEXA_ESAF_HOST`, `APEXA_DM_SETUP` | `APEXA_ANALYSIS_HOST`, auto | DM host when no station is given; setup-script override |
| `APEXA_EXPORT_DIR`, `APEXA_EXPORT_ROUTE`, `APEXA_EXPORT_ACCOUNT` | unset | `export_results` destination and SSH route |
| `APEXA_MIDAS_DEVICE` | `auto` | `cpu`, `cuda` or `auto` for PyTorch MIDAS engines; `auto` uses a GPU only when it is measurably faster |
| `APEXA_CALIB_TIMEOUT` | `7200` (canonical v2), `1800` (older engines) | Calibration subprocess timeout (s) |
| `APEXA_DESKTOP_PORT` | auto | Fixed port for the desktop window |
| `EPICS_MOTOR_PREFIX` | `20idMotSim` | Default motor IOC prefix |

Operator-only settings (do not change without beamline staff): `APEXA_ALLOW_DATA_WRITE`,
`APEXA_PROTECTED_DATA_ROOTS`, `APEXA_IGNORE_SCOPE_GATE`, `APEXA_ALLOW_UNSANDBOXED_COMMANDS`,
`APEXA_FORCE_REMOTE_EXEC`, `APEXA_EPICS_WRITE_PVS`, `APEXA_EPICS_STOP_PVS`,
`APEXA_EPICS_MAX_MOVE_FRACTION`, `APEXA_EPICS_ALLOW_CONFIG_WRITES`,
`APEXA_EPICS_ALLOW_HOMING`.

---

## Tool reference

Generated from the `@mcp.tool` functions of the servers in `servers.config`: 159 tools on
8 servers. Not every tool is ready on every host (optional engines, environments,
hardware). The CLI `tools` command lists what loaded in your session. To keep requests
small, a turn starts with a core set and loads others on demand.

### Client-side tools (not on a server)

| Tool | Purpose |
|---|---|
| `search_tools` | Search the full tool catalogue by keyword |
| `load_tools` | Attach named tool schemas for the rest of the turn |
| `list_techniques` | List vendored MIDAS technique handbooks |
| `learn_technique` | Load a technique handbook (order, rules, halt conditions) into the turn |
| `open_phase` | Load one phase document of a technique handbook |
| `list_scientific_workflows` | List reviewed-workflow recipes and this session's runs |
| `prepare_scientific_workflow` | Prepare an immutable plan for review; runs nothing |
| `get_scientific_workflow` | Read a workflow's stages, receipts and pending gate |

### core (`beamline_core_server.py`, 23 tools)

| Tool | Purpose |
|---|---|
| `open_science_view` | Open a local CIF, detector sequence or HTML report in the web canvas |
| `list_directory` | List a directory |
| `read_file` | Read a text file |
| `read_logbook` | Read the most recent logbook entries, locally, over SSH or from a URL |
| `read_esaf` | Read an ESAF's identity fields from the APS DM database (read-only) |
| `read_document` | Extract text from documents (logbooks, slides, spreadsheets, PDF) |
| `write_file` | Write a file (blocked inside raw `data/`) |
| `load_calibration_contract` | Pin supplied calibration facts for this query |
| `finalize_result` | Write a final decision manifest with hash-checked artifacts |
| `export_results` | Stage or pull deliverables to your own computer, checksum-verified |
| `get_file_info` | File metadata, optional SHA-256 |
| `run_command` | Bounded local shell command (inspection by default) |
| `run_remote_command` | Operator-enabled command on a remote host over SSH |
| `list_processes` | List your MIDAS/APEXA processes, marking session-lock holders |
| `stop_process` | Stop one of your processes (approval required) |
| `list_compute_targets` | Batch targets and live queue limits |
| `submit_job` | Submit a PBS/Slurm batch job (approval required; `dry_run` shows the script) |
| `job_status` | State and log tail of a batch job |
| `cancel_job` | Cancel a batch job APEXA submitted |
| `check_environment` | Check the host environment and available tools |
| `xray_calculate` | Energy/wavelength, d-spacing, Bragg angle, strain and related calculations |
| `validate_beamline_parameters` | Check energy, distance, beam centre and pixel size are physically reasonable |
| `list_common_calibrants` | Common calibrants and their properties |

### midas (`midas_comprehensive_server.py`, 64 tools)

Calibration and geometry:

| Tool | Purpose |
|---|---|
| `midas_auto_calibrate` | Calibrate a powder detector from a calibrant frame with acceptance gate |
| `midas_calibrate_series` | Calibrate many frames in one parallel call |
| `run_ff_calibration` | FF-HEDM detector calibration workflow |
| `estimate_parameters_from_image` | Estimate Lsd and beam centre from measured ring radii |
| `enumerate_bragg_rings` | Rings that fall on the detector for a parameter file |
| `calibrate_ring_thresholds` | Data-derived per-ring `RingThresh` before an FF run |

Integration and 1-D series:

| Tool | Purpose |
|---|---|
| `midas_integrate_2d_to_1d` | Integrate one image to a 1-D lineout |
| `midas_batch_integrate` | Integrate a frame range inside one file |
| `midas_integrate_series` | Integrate many separate files in one call |
| `combine_detector_backgrounds` | Mean or median of a verified group of background TIFFs |
| `verify_calibrant_integration` | Check a calibrant lineout against predicted rings |
| `compare_integrated_series` | Verify a set of 1-D patterns against a reference |
| `plot_lineout_series_contour` | Contour or waterfall of a 1-D series |
| `track_diffraction_peak_series` | Track peak candidates through an ordered series |
| `run_live_analysis` | Combined integration plus GSAS-II refinement (batch or streaming) |

Classification and planning:

| Tool | Purpose |
|---|---|
| `classify_diffraction_pattern` | Below threshold / amorphous / spotty / smooth / textured, with grain size from resolved spots |
| `plan_diffraction_measurement` | Predict ring-by-ring spot resolvability and recommend beam size or technique |
| `validate_spot_counts` | Compare classified spot counts with a forward-modelled grain map |
| `recommend_workflow` | Inspect input and recommend the next tool (read-only) |
| `inspect_dataset_file` | Extract geometry, energy and dimensions from file headers |

Parameter files and installation:

| Tool | Purpose |
|---|---|
| `create_midas_parameter_file` | Generate a MIDAS parameter file |
| `validate_parameter_file` | Validate a parameter file for a pipeline |
| `diagnose_parameter_file` | Explain parameter-file problems and handbook traps |
| `validate_midas_installation` | Check MIDAS installation and dependencies |
| `get_midas_workflow_status` | Status of a running MIDAS workflow |

FF, NF and PF-HEDM:

| Tool | Purpose |
|---|---|
| `run_ff_hedm_full_workflow` | Full FF-HEDM reconstruction via `midas-pipeline` |
| `run_ff_pipeline` | Differentiable PyTorch FF pipeline with advanced controls |
| `verify_ff_reconstruction` | Independent check of FF on-disk artifacts |
| `generate_ff_reconstruction_report` | FF reconstruction HTML report |
| `refine_grain_lattice` | Refine grain position, orientation and strain |
| `run_nf_hedm_reconstruction` | NF-HEDM voxel reconstruction |
| `refine_nf_parameters` | Refine NF geometry on a calibrant |
| `preprocess_nf_data` | NF preprocessing CLI |
| `extract_grain_centroids` | Grain centroids from an NF `.mic` |
| `convert_nf_to_dream3d` | NF output to DREAM.3D |
| `overlay_ff_nf_results` | Compare one FF layer and one NF section |
| `run_pf_hedm_workflow` | Point-focus (scanning) HEDM |
| `batch_convert_ge_to_tiff` | Convert GE files to TIFF |

Grain analysis:

| Tool | Purpose |
|---|---|
| `read_grains_summary` | Statistical summary of `Grains.csv` or HDF5 grains |
| `match_grains` | Match grains across datasets (Hungarian assignment) |
| `calculate_misorientation` | Misorientation between two grains |
| `compute_grain_stress` | Per-grain stress |
| `get_material_stiffness` | Single-crystal stiffness and d0 sensitivity |
| `correct_d0_equilibrium` | Two-step d0 correction of grain stress |
| `analyze_slip_systems` | Schmid and Taylor factors, yield proximity |

Forward simulation:

| Tool | Purpose |
|---|---|
| `run_forward_simulation` | FF forward simulation (`ForwardSimulationCompressed`) |
| `run_nf_forward_simulation` | NF forward simulation (`simulateNF`) |

Powder refinement (MIDAS path):

| Tool | Purpose |
|---|---|
| `run_gsas_refinement` | Rietveld refinement of MIDAS caked output via GSAS-II, MAUD or both |
| `fetch_cif_from_mp` | Fetch CIFs from Materials Project (needs web tier) |

Masks, capability packages and visualisation:

| Tool | Purpose |
|---|---|
| `build_detector_mask` | Build a MIDAS `MaskFile` (1 = masked) |
| `compute_pair_distribution` | PDF G(r) from a 1-D pattern (real data) |
| `analyze_grain_defects` | Defects from FF diffuse scattering (real data) |
| `fit_grain_odf` | Per-grain ODF from FF data (real data) |
| `simulate_2d_diffraction` | 2-D / ultrafast diffraction (synthetic only) |
| `design_xaf_experiment` | Anvil-cell experiment design (synthetic only) |
| `simulate_dfxm_image` | DFXM forward model (synthetic only) |
| `invert_pf_grain_odf` | PF peak-shape ODF inversion (deferred, not real-data-supported) |
| `invert_pink_beam` | Pink-beam inversion (deferred, not real-data-supported) |
| `run_midas_viewer` | Launch a MIDAS viewer script on a data file |
| `generate_run_report` | Self-contained HTML report with verdict and parameter-rail plate |

Knowledge:

| Tool | Purpose |
|---|---|
| `query_hedm_knowledge` | Search papers, logbooks, books and technique handbooks |
| `get_bibtex` | BibTeX for a paper in the knowledge base |
| `get_material_properties` | Crystallographic properties of a material |
| `get_typical_hedm_parameters` | Typical HEDM parameters and quality thresholds |

### motor (`epics_motor_server.py`, 13 tools)

| Tool | Purpose |
|---|---|
| `get_motor_position` | Read RBV, VAL and units |
| `get_motor_status` | Position, motion, alarms, limits, velocity, description |
| `move_motor_absolute` | Move a commissioned motor to a position |
| `move_motor_relative` | Move a commissioned motor by a delta |
| `stop_motor` | Stop a motor (independent path) |
| `set_motor_velocity` | Set velocity on a stationary commissioned motor (needs `APEXA_EPICS_ALLOW_CONFIG_WRITES=1`) |
| `jog_motor` | Bounded jog |
| `tweak_motor` | Checked small relative move |
| `get_motor_limits` | Soft limits, hardware switches, units |
| `set_motor_limits` | Change soft limits (operator-enabled) |
| `set_motor_description` | Change DESC (operator-enabled) |
| `list_motors` | Positions and status of several motors |
| `home_motor` | Home a motor (separately commissioned) |

### alignment (`apexa_alignment_server.py`, 14 tools)

| Tool | Purpose |
|---|---|
| `ingest_experiment_h5` | Add one experiment H5 to the alignment history |
| `ingest_experiment_archive` | Bulk-ingest a directory of experiment H5 files |
| `recommend_initial` | Typical scalar values from past good runs |
| `query_alignment_history` | Browse past experiments and alignment runs |
| `fit_rotation_axis` | Rotation centre and vertical drift from a tomo stack |
| `preflight_alignment` | Validate a diode-scan plan (no device access) |
| `run_alignment` | Run a diode scan in simulation, replay or shadow mode |
| `get_alignment_status` | Status of an alignment run |
| `resume_alignment` | Resume a run after verification |
| `submit_alignment_observation` | Commit one shadow observation |
| `stop_alignment` | Stop recommendations (not hardware) |
| `list_alignment_tasks` | List alignment task templates |
| `grab_pva_frame` | Grab one frame from a PVA detector stream |
| `analyze_detector_frame` | Locate beam centroid and beamstop in a cached frame |

### gsas2 (`gsas2_server.py`, 28 tools)

| Tool | Purpose |
|---|---|
| `refine_pattern` | Refine one pattern and give a trust verdict |
| `propose_structures` | Candidate structures from COD with M20 ranking (needs web tier) |
| `plan_refinement` | Recommend how to refine a pattern before fitting |
| `assess_refinement` | Trust verdict for a finished refinement |
| `refine_series_submit` | Sequential refinement over a stack; returns a job id |
| `refinement_status` | Poll a batch or live job |
| `powder_refine_submit` | Independent, sequential, joint, search or optimization jobs |
| `powder_job_control` | Cancel, retry or resume jobs |
| `powder_report` | HTML report with fits, decisions and status |
| `powder_trial` | Test a proposal in an isolated snapshot |
| `powder_evidence` | Inspection-only evidence panels from a GPX |
| `powder_advise` | Up to three evidence-bound proposals from an image-capable model |
| `powder_session_create` | Versioned continuation session from a result |
| `powder_session_status` | Session revision history and progress |
| `powder_session_evidence` | Fresh evidence for the active revision |
| `powder_adopt` | Adopt an accepted trial |
| `powder_improve` | Bounded background diagnose/trial/adopt loop |
| `powder_session_control` | Stop a loop or restore a revision |
| `powder_review_prepare` | Prepare human-reviewed Le Bail and Rietveld stages (no fit) |
| `powder_review_control` | Inspect, revise or run one reviewed stage |
| `gsas2_tutorials` | Search or read official GSAS-II tutorials |
| `gsas2_capabilities` | Installed GSAS-II operations and coverage gaps |
| `gsas2_workflow_submit` | Run structured native GSAS-II operations on a project copy |
| `gsas2_workflow_status` | Workbench progress and plots |
| `gsas2_workflow_cancel` | Cancel a workbench workflow |
| `powder_strategy_sweep_submit` | Run 2 to 32 refinement policies on one observation |
| `powder_compare` | Compare alternatives on identical data and fit domains |
| `powder_live_ingest` | Submit an arriving frame for tracking and diagnosis |

### tomo (`tomo_server.py`, 4 tools)

| Tool | Purpose |
|---|---|
| `inspect_tomo_hdf5` | Read a Data Exchange HDF5 header and reference samples |
| `run_tomo_hdf5_recipe` | Reconstruct one HDF5 scan through a TomoPy recipe |
| `survey_tomo_stack` | Pre-flight a projection stack |
| `run_tomo_reconstruction` | Reconstruct a projection stack with TomoPy |

### synthesis (`synthesis_server.py`, 7 tools)

| Tool | Purpose |
|---|---|
| `synth_ingest_xy` | Convert raw EDXRD `.xy` scans into a processed series |
| `synth_inspect_series` | Model-free quick look at a series |
| `synth_pca_map` | PCA of the scan-by-d map vs temperature |
| `synth_fit_series` | Global multiphase fit of a whole series |
| `synth_recommend_step` | Advisory next temperature step (nothing actuated) |
| `synth_fit_kinetics` | Avrami kinetics over a heating ramp |
| `synth_report` | Report for a series fit |

### bcdi (`bcdi_server.py`, 6 tools)

| Tool | Purpose |
|---|---|
| `check_bcdi_environment` | cohere build, GPUs and the known defects it has |
| `pick_bcdi_targets` | A grain's reflections from an FF layer, with signed hkl |
| `setup_bcdi_experiment` | Write and lint a cohere experiment's `conf/` (single or multi-peak) |
| `run_bcdi` | Preprocess, GPU phasing, post-processing |
| `summarize_bcdi_run` | Error, metrics, weights and findings from `results_phasing*/` |
| `estimate_bcdi_fringes` | Crystal size and oversampling from a measured scan's fringes, before phasing |
| `map_bcdi_reflections` | One grain's reflections in reciprocal space (crystal frame): indexes each scan, compares blob shapes, writes ParaView `.vtp` + HTML |

---

## Troubleshooting for users

| Symptom | What to do |
|---|---|
| "This session is in use by another CLI or WebUI request" | Wait, quit the holder, or `kill <pid>` named in the message. See [above](#this-session-is-in-use). A Ctrl-Z-suspended CLI holds the lock: `fg`, then `quit`. |
| A reply says "NOT run" or `nothing_was_run: true` | Nothing happened. Read the reason: denied approval, raw-data folder, scope gate, network tier, workflow gate, or a refused parameter. |
| An approval was refused without asking you | You are in Gradio or another client with no confirmation channel, or the web dialog timed out (5 min). Use the CLI or web UI. |
| "Tool unavailable ... needs the public internet" | The host is not at the `web` tier. Supply the CIF or structure yourself. |
| Calibration error: strain above the gate | Look at the ring overlay in the report. Short distances read higher; set `strain_gate_ue` or `ignore_calibration_gate=True` deliberately. Check the energy. |
| Calibration "succeeded" but report says LOOK | A parameter railed. Apply the lever shown (tilts, distortion or Lsd). |
| Calibration refused: data on a remote host | Run on the data host, or stage the image locally. |
| `canonical-v2 skipped: ... No module named 'skimage'` | The MIDAS environment lacks scikit-image; ask your operator ([INSTALL.md](INSTALL.md)). |
| Lineout has no peaks at the predicted rings (`NO_SIGNAL`) | Wrong frame (`skip_frame`), wrong dark, or wrong HDF5 data location; not geometry. |
| Integration refused "dark with non-csv format" | Use `output_format="csv"` or drop the dark explicitly. |
| Zero peaks right after adding a mask | Inverted mask (1 must mean masked). |
| FF run blocked with `handbook_traps` | Fix the units (`Width`, `MarginRadius` in µm) or other listed error; override only after review. |
| FF reports `warning`, 0 fresh grains | Check `run_note`; `stale_grains_on_disk` is from an earlier run. Check `RingThresh` (from `calibrate_ring_thresholds`) and the dark. |
| PF layer has 0 voxels | Set `num_files_per_scan` for per-frame series. |
| Forward simulation not found | Needs a built MIDAS clone (`MIDAS_PATH`); check `validate_midas_installation`. |
| Tomography refuses to run | Give `pixel_size_um` and `handedness`; resolve the survey's `halt` first. |
| Motor move refused (`motor_not_commissioned`, `large_move`) | Writes need the beamline's commissioned configuration. Ask staff. |
| Ctrl-C did not stop a motor | Ctrl-C aborts software only. Use `stop_motor` or the physical stop. |
| A batch job "submitted" but no job id | It was not submitted unless `submit_job` returned an id; check `job_status`. |
| Web UI shows old controls or `Not Found` for `/api/sessions` | Restart `./start_web_viewer.sh` from the current checkout and hard-refresh the browser (Cmd/Ctrl+Shift+R). |
| Web Chats lists only browser-local sessions | The server predates the session API; restart it and choose **Retry after restart**. |
| CLI and web do not see each other's sessions | They must run on the same host as the same user with the same `APEXA_SESSION_DIR`. |
| The model keeps repeating an old wrong tool result | `clear tools` (keeps the conversation prose) or `session new`. |
| Long tool seems frozen | The UI shows "Running <tool>"; calibration and FF runs take minutes. Check `list_processes`. |
| "MIDAS not found" or model connection errors at startup | See [INSTALL.md](INSTALL.md). |
