# BCDI — Bragg coherent diffraction imaging with cohere

**Use this doc to start a BCDI session, standalone or as the step after an FF-HEDM
reconstruction of the same sample.** Give:

```
Experiment folder: <ABSOLUTE PATH>      # where conf/ and results will live
Beamline module:   aps_20ide | aps_1ide
Scans:             <scan number(s)>     # one per reflection
FF layer (opt.):   <…/LayerNr_N>        # to pick a grain's reflections
```

**Scope.** High-energy BCDI at APS 1-ID-E and 20-ID-E, phased with cohere
(cohere_core / cohere_ui / cohere_beamlines, Argonne): single-reflection and
multi-peak (several reflections of one grain phased together for the full strain
tensor). Measured on: the hruszkewycz STO grains (20-ID-E, Lambda, 42 keV, single
peak gr9386_s2105 and multi-peak mp_4…mp_9 of gr9836) and cohere's 1-ID example
(aps1ide_2075-2108, ASI). Any other cohere beamline module, ptychography or forward CDI: **stop and
ask** — the detector and geometry
conventions below were checked only for these two.

## The doc set — what to read when

| File | Holds | Read it |
|---|---|---|
| **`README.md`** (this) | scope, halts, hard rules, traps, the order | always |
| `ENVELOPE.md` | what a reconstruction can and cannot determine | before promising strain |
| `RUNBOOK.md` | hosts, envs, versions, GPUs (volatile — re-check) | on a new host or resume |
| `manual/*.rst` | cohere's own documentation, every config key | when setting a parameter |

## STOP — read this before touching anything

### When to stop and come back with a question

Three BCDI failures finish and look right: a reconstruction of the **twin** (complex
conjugate, inverted object) has the same error as the right one; a **wrong
geometry** gives a sharp object in the wrong frame, so its strain is wrong while its
shape looks fine; and a **truncated** rocking curve phases into a plausible object
missing its high-frequency detail. Halt on these named conditions:

| Condition | Why you cannot decide it yourself |
|---|---|
| Energy or detector is not in the scan metadata or the user's message | cohere needs both, and neither is recoverable from the diffraction pattern. |
| Multi-peak on a build that cannot compute that beamline's geometry, and no per-peak geometry files exist | the geometry would have to be invented; check_bcdi_environment says which modules are affected. |
| The rocking curve does not reach background on both sides | the reconstruction loses the information silently; only more data fixes it. |
| Strain is wanted but the reflection's hkl is not confirmed by an orientation | the displacement projects on the wrong g; pick_bcdi_targets gives hkl with a cosine check. |

When you halt, say which row fired, what you measured, and what you need.

### Hard rules

1. **Probe the build before configuring.** Run `check_bcdi_environment`. The beamline
   envs are checkouts whose version stays 4.4.0 while the code moves; the defects
   below are detected in the installed source, not inferred from a version.
2. **Never guess energy, detector, or detector distance.** Read them from the scan
   file (20-ID: HEM/Energy and DetX/DetY/DetZ in the h5) or ask.
3. **Phase on a GPU.** The CPU path crashes in the current builds (np.xlogy; cupy-only
   `.get()` in the coupled multi-peak code).
4. **Compare seeds by metrics, not voxels.** Builds without COHERE_DETERMINISTIC reseed
   from the clock; two runs of one config differ.
5. **Read strain only from a reconstruction whose support is inside the array and
   whose error ended near its minimum.** summarize_bcdi_run flags both.

### Traps that silently corrupt results

| Trap | Symptom if missed | Where |
|---|---|---|
| Traps: multi-peak geometry — the build's `instrument.get_geometry` takes no `xtal` argument | multi-peak preprocess raises; a hand-patched call gives a wrong frame | lint error; supply `mp_<scan>_<hkl>/geometry` |
| Traps: twin matrix — `twin_plane`, rotated into the hkl_in/hkl_out frame, parallel to `sample_axis` | NaN twin matrix, NaN geometry for every peak | lint error |
| Traps: adaptive threshold — integer `adapt_threshold_init` | the weight gate stays at 0: bad peaks never leave the shrink-wrap | lint warning; setup writes a float |
| Traps: 20-ID dark — no `darkfield_filename` | the in-file `exchange/data_dark` fallback fails silently; no bad-pixel mask | lint warning |
| Traps: 20-ID dark format and roi — `darkfield_filename` given as the beamline's `.lmd.h5`; frames cropped to the roi before the dark is applied, and the dark never cropped (4.4.0) | `TiffFileError: not a TIFF file`; then `operands could not be broadcast (80,80,n) (516,1554,1)` | setup writes the median dark as a TIFF under `darkfield/`, cropped with the detector's own `get_roi_slice` on builds that need it |
| Traps: config converter — `conf/config` without `converter_ver` (or an older one) | cohere converts the fresh config as an old format and raises `KeyError: 'pc_interval'` before preprocessing | lint error; setup writes the build's `converter_ver` |
| Traps: CUDA headers — cupy's NVRTC (12.4) compiling against the host's default toolkit of another major version (`/usr/local/cuda` = 13.3 on copland/chutoro) | errors in `cuda_fp8.hpp`; every seed of a generation fails and the GA stops with `IndexError: list index out of range` | `run_bcdi` sets `CUDA_PATH` to a matching `/usr/local/cuda-<major>.*` (a dir without headers makes cupy use its bundled ones); lint error if none exists; override `APEXA_COHERE_CUDA_PATH` |
| Traps: multi-peak chi — the reported chi is the last iteration's error, i.e. one peak's at the last switch | runs compared by a spike (Mauricio's mp_4_ranked: chi 0.173, tail median 0.039) | `summarize_bcdi_run` reports `error_tail_median` and flags the spike |
| Traps: prepared data without raw scans — a shared experiment with `preprocessed_data/prep_data.tif` but no `data_dir` on this host | `beamline_preprocess` fails on the missing folder; `beamline_postprocess` fails listing it for the geometry | `run_bcdi` runs `standard_preprocess` only and skips postprocess with a note |
| Traps: CPU path — `processing = "np"` | crash mid-run | lint |
| Traps: reproducibility — wall-clock seeding | "the same run" gives different voxels | lint info |
| Traps: 20-ID metadata — cohere's 20ide reader looks for `DMS/DetX`, `DMS/DetY`, `DMS/DetZ`, `HEM/Energy`, `SMS/E/HR/samRy` at the file root, with a bare `except: pass` | Dec 2026 Lambda files keep these under `instrument/`; cohere reads nothing, and postprocess raises KeyError `scanmot_del`, then `samRy` (hruszkewycz_dec26 scan 519) | `setup_bcdi_experiment` reads the file in either layout and writes energy, detector, `scanmot`/`samRy`/`scanmot_del`, the nearest dark and the roi explicitly |
| Traps: detector position — the file records the D4 tower (`DMS/D4_1/x,y`), not the detector position | the beamline logs a detector zero: the tower reading with the direct beam on a known pixel. The tower calculator (tower = FF spot × L/Lsd + zero) aims each spot at that pixel; cohere's DetX/DetY is the lab position of the roi centre = tower − zero − (pixel − zero pixel) × pitch, along the mounting's measured axes. Raw tower values are ~350 mm off; a tower + offset is right only for the pixel it was logged for | pass `detector_zero` (RUNBOOK holds measured records); setup refuses raw tower values; DetZ from the logbook |
| Traps: two peaks in one scan — another grain's reflection on the same frames | the brightest is not always the target: Mauricio's scan 356 (he phased the weaker one); dec26 scan 519, where the brightest blob sits ~40 mm from spot 138702's predicted pixel and the trial phased it | with `detector_zero` setup phases the peak nearest the predicted pixel and refuses when none is within 150 px or two are; else pass `peak_near_yx` |
| Traps: aliens — another crystallite's reflection inside the roi, too weak to count as a peak | phasing returns it as a detached second object (dec26 scan 519: ~1 % of the target, 20 px away, no centrosymmetric partner) | setup reports them; `remove_aliens=True` zeroes them via cohere `block_aliens` (a string value — cohere's `remove_blocks` literal_evals it) |
| Traps: fringe sizing — FFT of a crop, single-pixel lineouts, or hot-pixel masking by frame brightness | the "period" follows the crop size, shot noise, or holes punched in the peak; a size off by 3× or more | `estimate_bcdi_fringes` (≥ 2σ Poisson minima — the 20-ID practice; `min_sigma` to change on band-summed frames inside the rocking FWHM) |
| Traps: pixel limit taken as a size — λL/p | a "size" that only says how big a crystal the detector could sample | it is a ceiling; phasing needs ≥ 2 px per fringe, so λL/(2p) is the largest phaseable crystal |
| DetZ double-count in `get_q2` (cohere 4.5.x; absent from 4.4.0) | detector placed at 2× distance: wrong B_recip, wrong voxel size | the STO team writes per-peak geometry itself |

## 0. Verify the install

```
check_bcdi_environment(host="")   # versions, scripts, beamline modules, GPUs, defects
```

## 0a. THE ORDER

| # | Step | Where | Why it is here and not later |
|---|---|---|---|
| 0 | Probe the cohere build and GPUs | `check_bcdi_environment` | decides which traps apply |
| 1 | Pick reflections of a grain from the FF layer | `pick_bcdi_targets` | hkl and spot ID must come from the orientation, not a guess |
| 2 | Check fringes and oversampling of each measured scan | `estimate_bcdi_fringes` | a scan whose fringes are under 2 px, or that misses the rocking curve, cannot be phased; size the crystal from band-summed profiles, never an FFT of a crop |
| 2b | Map a grain's measured reflections in the crystal frame and compare their blobs | `map_bcdi_reflections` | one crystal gives the same blob at every hkl; a doubled or differently shaped blob is a second crystallite or domain, and must not be phased (or combined multi-peak) as the crystal |
| 2c | Multi-peak only: write each reflection's geometry and phasing data | `prepare_bcdi_multipeak` | this cohere build cannot compute 20-ID multi-peak geometry, and its get_geometry counts DetZ twice (distance and tz), halving the Q step and doubling the voxel size |
| 3 | Write the experiment's conf/ and lint it | `setup_bcdi_experiment` | errors refuse before any GPU time |
| 4 | Preprocess (beamline + standard) | `run_bcdi(steps="preprocess")` | ROI, corrections and binning set what phasing sees |
| 5 | Phase on a GPU | `run_bcdi(steps="reconstruct")` | the expensive step |
| 6 | Post-process: VTK, strain | `run_bcdi(steps="postprocess")` | needs the geometry to be right |
| 7 | Summarize and report | `summarize_bcdi_run`, `generate_run_report` | the error curve, support and weights decide whether to trust it; the report prints the full recipe (conf files, per-peak geometry, `apexa_bcdi_log.json`: build, host, env, commands, every value APEXA changed) because phasing is sensitive to its parameters and can stop in a local minimum, and draws a shaded 3D isosurface coloured by phase or u (ParaView's Contour + colour-by, offline) |

## Sibling doc sets

FF-HEDM (`ff-hedm/`) supplies the grains, orientations and spots that step 1 reads.
