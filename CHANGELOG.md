# Changelog

All notable changes to APEXA (Advanced Photon EXperiment Assistant) are
documented in this file. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) with semantic
versioning. Until v1.0.0, breaking changes may land in minor versions.

## [Unreleased]

### Integration: negative pixels no longer wrap, MaskFile honoured, stored darks found (21 Dec 2026)

Found by APEXA on the mpe_dec26 grid (samples 1-4), fixed in the tools:
- **Negative pixels wrapped to ~4.29e9.** The C++ integrator's converter casts the image to
  uint32; a float TIFF dark-subtracted outside MIDAS has a few slightly negative pixels
  (581-1722 per frame, down to -5786), each wrapping to 2^32 and putting ~1e8 into its bin.
  `midas_integrate_2d_to_1d` and `midas_integrate_series` now integrate such a TIFF from a
  copy clipped at 0 and say so (`clipped`).
- **The mask was silently ignored** on that path: its converter reads only `MaskFN`, while
  APEXA's calibration and `build_detector_mask` write `MaskFile`. A `MaskFile` line (or the
  2d tool's `mask_file`) is now passed as a `MaskFN` override.
- **`midas_integrate_2d_to_1d` found no dark stored inside the image** (`exchange/data_dark`):
  without `-darkLoc` the converter read `exchange/dark`, and the lineout kept the ~631k
  pedestal. It now uses the classifier's dark lookup (explicit file's non-blank dataset, a
  non-blank dark in the image, else the mean of the nearest before/after dark files) and
  reports it (`dark`).

### Texture at a chosen 2θ band; I1/I2 from the 1° bins without smoothing (21 Dec 2026)

- `estimate_phase_fractions(texture_two_theta="5.71, 8.08", texture_half_width_deg=0.05)`:
  I vs azimuth in a band the user picks (2θ ± half-width), not moved to a fitted peak, so
  every peak inside it is counted (J. Almer). Background from just outside the band, with
  measured peaks there left out. Writes `texture_selected.{png,pdf,svg,csv}` and
  `texture_selected_1deg_bins.csv`; shown first in the report.
- I1/I2 are now the min/max of the integrated intensity in the **1° bins themselves**
  (`TI_AVERAGE_DEG = 1`); the 10° running average smoothed away what was asked for. A
  minimum at noise level still gives TI as a lower limit.
- Sample 2 (mpe_dec26): Fe 110/200/211 TI = 72/146/12 at ±0.05°, within ~10% for bands
  ±0.02° to ±0.2°; Cr23C6 and TiC only lower limits (some 1° directions hold no grain).

### Darks, lattice offset in classification, per-degree texture numbers, stale-code warning (21 Dec 2026)

- **Blank darks are no longer used silently.** At 1-ID the Varex writes an all-zero
  `exchange/data_dark` into every image file; the real dark is in separate
  `<prefix>_dark_before_<n>` / `<prefix>_dark_after_<n>` files, inside *their*
  `exchange/data_dark` (their `exchange/data` is zero). `dark_location="auto"` now skips
  an all-zero dark, finds the nearest before/after dark files in the same folder (generic
  prefix + scan-number match), and subtracts their mean (cached in `out_dir/_darks`). An
  explicit `dark_file` whose `exchange/data` is blank is read from its non-blank dataset.
  The result's `dark` says which was used. Both `classify_diffraction_pattern` and
  `estimate_phase_fractions`.
- **Classifier ring matching has a per-phase lattice offset.** Each phase's rings are
  scanned over +-1% in d; the offset is kept only when >= 3 rings line up, 2 more than at
  the CIF value, and that many hits is unlikely by chance (binomial, corrected for the
  offsets tried, p <= 0.01). A ring matched to a peak another phase already claimed is
  marked shared. mpe_dec26 grid: sample 4 Fe sits +0.26% off the CIF, so Fe 211 had been
  given to Ti_hcp 004 (a false Ti); now Fe lines up 9 rings and no Ti is reported.
- **Texture: the integrated intensity of every 1-degree bin is saved**
  (`texture_1deg_bins.csv`, one column per peak), and `texture_rings.csv` also gives I1/I2
  from the single 1-degree bins next to the 10-degree-average values.
- **Stale-code warning.** Tool results carry `stale_code_warning` when the git commit on
  disk differs from the one at startup (a deploy while APEXA was running): the result came
  from the old code. `APEXA_STALE_CODE_WARNING=0` turns it off.

### Phase volume fractions from ring intensities: `estimate_phase_fractions` (21 Dec 2026)

- **Texture the way J. Almer measures it, from measured peaks** (`texture_rings.{pdf,png,svg,csv}`).
  1. Every peak of the full-360 pattern is re-centred and its FWHM measured (`peak_window`).
  2. Each peak is assigned to a phase with a predicted ring within 0.4 FWHM, after fitting that
     phase's own lattice offset (±1.2 %) to the measured peaks. Peaks claimed by two phases are
     marked shared, and peaks claimed by none are kept as unidentified.
  3. Intensity is integrated over peak ± FWHM in 1° azimuthal bins.
  4. I1/I2 are the min/max of the 10° running average, and TI = I2/I1. When I1 is at the noise
     level, a lower limit is given instead.
  - The figure: the full pattern with windows shaded, then one row per phase with its own peaks.
    It does not depend on the fraction fit.
  - On mpe_dec26 sample 2 it shows Fe, Cr23C6 (a −0.4 % from the CIF) and TiC (+0.35 %), plus an
    unidentified textured peak at 2θ 7.13°.
  - TI everywhere (tables, heatmap) now uses this definition. It was max/min of a harmonic fit.
- **Report decluttered.** Each sample shows its texture figure and table first. The fraction fit,
  the ring comparison, the findings and the inputs are folded away. The all-samples fractions
  table and heatmap are folded at the end.

- **Phase identification fixed on real data (mpe_dec26 RAFM samples 1–4).** The first real run
  gave samples 1 and 3 as ~100 % niobium phases, with no iron. Three causes, each fixed generically:
  1. **Free per-phase ring scale (±2.5 %).** Dense NbN/NbC/Cr23C6 patterns slid onto the iron
     rings (scales 0.976–1.009 against Fe 0.998). Now one common scale is fitted on the phase that
     aligns best. Every other phase may move only `lattice_tolerance` (default 0.5 %) from it.
     A free fit outside that window is reported as `free_fit_rejected`.
  2. **Entry by z (amplitude/σ).** A coarse matrix grain makes iron's sector scatter huge. In
     sample 1 a single 1.9×10⁷-count Fe 110 spot kept iron out, while phases holding a consistent
     sliver of the misfit had z ≈ 10. Now a candidate needs a robust z ≥ 3 (sector median / MAD)
     and must cut χ² by ≥ 25 % on the bins of its own rings (≥ 1 % overall if it has none).
     The candidate lowering χ² most joins first, and a phase that stops qualifying leaves.
  3. **χ² as the quality number.** At 10⁵–10⁶ counts per pixel, reduced χ² is 10⁵–10⁸ even for a
     good fit. Now `fit_rwp` is reported, with a finding that says why χ² is large.
  - Result: Fe 99.7–99.8 % in samples 1–3 (TiC 0.2–0.3 %, tentative), Fe 96 % + Cr23C6 4 % in
    sample 4, Rwp 12–23 %. A phase under 3σ in amount is labelled TENTATIVE. The zoom panel
    scales to the minor phases.

- **A copied parameter file can no longer silently lose the image transform.** At mpe_dec26 the
  agent copied the calibration to add a `MaskFile` line. The copy had no `APEXA_calibration.json`
  beside it, so ImTransOpt 2 was dropped and the frames were read unflipped: fit χ² went from
  ~10² to ~10⁶. Changes:
  - New `mask_file` argument on `classify_diffraction_pattern` and `estimate_phase_fractions`,
    so no copy is needed. A `MaskFile` line in the parameter file is now honoured too; before,
    it was ignored.
  - When no transform is found in the file or the manifest, every result says so first, and
    `estimate_phase_fractions` returns `status: warning` with the fix.
  - Each file's result records `transform_source` and the `mask` used.

- **Detector-position guard.** `classify_diffraction_pattern` and `estimate_phase_fractions`
  compare each image's detector stage position (HDF5 `DetX`/`DetY`/`DetZ`, `det_x`,
  `detector_distance`, …) with the position in the calibration image. That image is named in the
  `APEXA_calibration.json` beside the parameter file. A file taken with the detector moved
  (another distance, or shifted sideways for PDF) is refused with `nothing_was_run`, because the
  calibration does not hold there. `ignore_detector_position=True` overrides, and the result then
  carries a finding. When neither file records a position, or the calibration image is unknown,
  the result is `not_checked`, never a refusal. Tolerance: `APEXA_DETECTOR_POSITION_TOL_MM`
  (0.5 mm).
- **Summary heatmap.** `summary_heatmap.{pdf,png,svg,csv}`: files × phases. Colour is the
  volume fraction on a log scale, so a 0.5 % precipitate shows beside a 95 % matrix. Each cell
  gives ± σ and TI. Grey cells are phases not detected, shown with their 3σ upper limit.
  Refused files say so. The heatmap sits at the top of `phase_fractions_report.html`.

- **Nearby rings (J. Almer's way).** Rings above 3σ within 0.3° 2θ of each other form one
  neighbourhood. The strongest ring in each is plotted as I vs azimuth in **1° bins**
  (was 5°), with I1 (min) and I2 (max) of the smooth curve marked and TI = I2/I1. The other
  rings are given as numbers: % of the strongest, TI, texture class and phase shares.
  Output: `ring_clusters.{pdf,png,svg,csv}` per file, a table in the HTML report, and
  `ring_clusters` in the tool output. The sector sums are vectorised so the 1° bins cost
  nothing extra.
- New MIDAS tool for each sample's frames in one call (file, list or glob). Every ring of every
  candidate phase is integrated at its predicted radius (background interpolated per sector
  between flanking annuli), so faint precipitate rings count even when the peak search misses
  them. The direct comparison method then gives volume fractions:
  P = K·v·Σ|F|²/V²·(1+cos²2θ)/(2 sin θ), with structure factors from gemmi (CIF, or atoms written
  out). Overlapping rings of different phases are fitted jointly (non-negative least squares).
- Each ring's error bar is its scatter over 16 sectors, so graininess and texture widen it. Each
  ring also gives its own estimate, and a phase whose rings disagree is flagged. A phase that
  isn't detected gets a 3σ upper limit. Weight fractions come from the densities.
- `apexa_pattern_classify.load_frame` now loads a calibrated frame for both tools.
- Texture per ring and per phase: each ring's 5° azimuthal profile is split into a smooth part
  (the lowest harmonics) and the rest. Texture shows as broad maxima that are equal at η and
  η+180°; graininess shows as random narrow spots with no partner. Each phase gets a texture class,
  its modulation and the η of its maxima. A textured phase is warned that a still frame sees only
  one section of the pole figure. Rings of different phases with the same pattern are flagged as a
  possible wrong assignment.
- I1/I2 for each phase: the measured ratio of its strongest ring to each other ring that doesn't
  overlap another phase, against the random-powder ratio from the structure (1 = random). Each file
  also gets `azimuthal_profiles.csv` plus a figure of I vs azimuth per ring, one panel per phase
  (PDF, PNG and editable SVG).
- Calibration report: the plates subtract the same dark as the fit, including a dark stored inside
  the image file (before, a fit on dark-subtracted data was drawn on the raw frame). When the run
  left no integrator output, the 2θ–η cake is re-binned from the frame with the refined MIDAS
  geometry, so the rings can be seen to be straight.
- ImTransOpt travels from calibration to integration. The refined parameter file now records the
  transform the fit applied. Integration takes it from the calibration manifest when an older file
  lacks it, instead of sending -1, which made the C integrator exit with "TransformationOptions can
  only be 0, 1, 2" while returning 0. A fatal line in the integrator's own log is now reported as
  the error, not guessed at.
- `estimate_phase_fractions` takes the dark stored inside each image file (`dark_location`, default
  `auto` = exchange/data_dark or exchange/dark when present) and reports which dark it used. Frame
  loading takes ImTransOpt from the calibration manifest when the parameter file lacks it.
- Fractions now come from a whole-pattern fit of the full 360° radial profile: one amplitude per
  phase, ring powers fixed by the structure, a common peak width fitted, and an error bar from 16
  azimuthal sectors. Rings that overlap are separated by shape and by each phase's other rings, not
  by grouping. Before, a dense structure (Cr23C6) chained every ring into shared groups, and the
  main Fe phase came out 98 ± 67%, "not detected".
- Phase ID (J. Almer): phases enter the model one at a time, the most significant first, and only
  while a candidate reaches 5σ. The order is the phase ID; a candidate that never enters gets a 3σ
  upper limit. Candidates can be a folder of CIFs. A phase too faint to fit its own ring-radius
  scale uses the strongest phase's scale (a common distance offset).
- Texture index per phase = max/min of the smoothed intensity around its strongest ring.
- One HTML report per batch (`phase_fractions_report.html`, offline): a table of phase IDs, fractions,
  texture index, class and I1/I2, plus for each file the whole-pattern fit figure
  (`radial_fit.*` + CSV) and the I-vs-azimuth figure, now readable.
- Main / medium / faint ring per phase: the fraction each ring gives on its own (other phases held
  at their whole-pattern amounts, other phases' share of a shared ring removed), with the ring's
  I vs azimuth (`ring_comparison.*` + CSV, and a table in the report). A phase whose fraction
  depends on the ring used is flagged.

### BCDI: multi-start runs without GA are summarized and compared (20 Dec 2026)
- cohere writes each start of a no-GA multi-start run to `results_phasing/<n>/`. `run_bcdi`
  reported no fresh output, `summarize_bcdi_run` found no results and the report had no
  figures. Now every start is read, `starts` gives each start's chi and its overlap with the
  lowest-chi start (amplitude-mask Dice after centre-of-mass alignment, the twin counted as
  the same object), and a run where fewer than half agree is flagged: equal chi with
  different objects means the data do not fix one solution. The report draws the best start
  plus an agreement plate. On Mauricio's scan 356, APEXA's 4-start GA run matched his chi
  (0.080 vs 0.077) with a different object (Dice 0.79 as the twin).

### BCDI: multi-peak inputs from APEXA's geometry (20 Dec 2026)
- New bcdi tool `prepare_bcdi_multipeak`: per reflection of a grain, writes cohere's
  `mp_<scan>_<hkl>/geometry` and `phasing_data/data.tif` (peak-centred, dark and hot-pixel
  corrected amplitude, stored (frame, row, col)). The `rmatrix` — Q per voxel along
  cohere's phasing axes (col, row, frame), 1/nm, in cohere's crystal frame — comes from the
  reflection map's tested geometry (detector zero, tower, ω, FF orientation, real
  distance). cohere's own `get_geometry` cannot run 20-ID multi-peak on this build and
  passes DetZ both as distance and as a tz translation: the team's example geometry
  (rs_voxel_size 4.03e-4 nm⁻¹ at 14.5 m, where the pixel gives 8.07e-4) carries that factor
  of two, and its rocking columns sit ~80° from g instead of 90°.

### BCDI: reciprocal-space reflection map of a grain (20 Dec 2026)
- New bcdi tool `map_bcdi_reflections` (`apexa_bcdi_rsm.py`): each rocking scan of a grain
  is gridded onto Q voxel by voxel (|Q| = 1/d), rotated into the crystal frame with the FF
  orientation and the detector zero, indexed (hkl = round(B⁻¹Q)) and drawn at its lattice
  vector — the "star" the 20-ID team builds in ParaView. One crystal gives the same blob
  at every reflection, so blob covariances are compared pairwise (`shape_agreement`);
  a reflection off its lattice point, with extra clusters, or with an odd shape is
  flagged before anyone phases it. Writes `reflection_map.{json,vtp,html,png,svg,pdf}`.
  Tests invert the MIDAS forward geometry exactly and map a synthetic three-scan grain.

### BCDI setup: detector zero picks the target peak and sets DetX/DetY (20 Dec 2026)
- dec26 scan 519 holds three rocking peaks. Setup, APEXA's trial and a re-run all phased
  the brightest, which sits ~40 mm from where spot 138702 lands; the target is a weaker
  peak. `setup_bcdi_experiment(detector_zero=...)` takes the beamline's detector zero
  (tower reading + direct-beam pixel + measured axes + pitch), predicts the target's
  pixel from the tower (and `target_mm`, an FF spot at the detector plane, if given),
  phases the nearest candidate, and refuses with the candidates when none is within
  150 px or two are close. DetX/DetY become the lab position of the roi centre instead
  of tower + a single logged offset, which is right only for the pixel it was logged for.
  Helpers `apexa_bcdi.detector_zero_check / predicted_pixel / lab_position /
  pick_predicted`; the measured 20-ID Lambda record is in the capsule RUNBOOK.
- The roi now keeps out neighbours judged against the chosen peak, not the brightest in
  the frame: on 519 a blob at ~15 % of the target, 20 px away, sat inside the 64-px roi
  and phased as a detached second object. A neighbour too close to crop out is a warning.
- Aliens: setup looks inside the roi crop for clusters with no centrosymmetric partner
  (`apexa_bcdi.find_aliens`) — on 519, an unpaired blob at ~1 % of the target's intensity
  — and reports them; `remove_aliens=True` zeroes them with cohere's `block_aliens`. The
  value is written as a string: cohere's `remove_blocks` literal_evals it and fails on the
  list its own config reader returns.

### BCDI fringe gate: minima at 2σ, not 3σ (18 Dec 2026)
- A fringe minimum now counts at ≥ 2σ (Poisson, Anscombe units) below both neighbouring
  maxima, the 20-ID BCDI practice (M. Angelone); 3σ rejected fringes the beamline
  accepts. `estimate_bcdi_fringes(min_sigma=...)` overrides it per run; the value used is
  in the result's `inputs` and in the report's fringe plate.

### BCDI setup builds the cohere config from the scan file (18 Dec 2026)
- The first dec26 trial (gr50158 scan 519) recovered from six failures by hand. Four
  came from the scan file layout, so `setup_bcdi_experiment` now reads the file itself
  (`apexa_bcdi.config_from_scan`, both root and `instrument/` layouts). It writes energy,
  detector (from the file name token), `scanmot`/`samRy`/`scanmot_del`, the nearest
  dark and a `center_point_dist` roi around the peak, and reports each value's source.
  Values you pass win. cohere's own reader finds none of these in the Dec 2026 layout
  and skips them silently, then postprocess raises `KeyError scanmot_del`, then `samRy`.
- DetX/DetY: the file records the D4 tower, not the detector position. Setup computes
  tower + `detector_offset_mm` (logged when the beam is centred on the detector) or takes
  the FF-predicted position, and refuses the raw tower values as DetX/DetY.
- Peak finding: a 5-pixel median on the rocking signal (Σ frames − n·min) ignores
  bit-flip, stuck and flickering Lambda pixels. When a scan holds more than one
  reflection, setup and `estimate_bcdi_fringes` list the peaks and take `peak_near_yx`.
  Mauricio's scan 356 has two, and he phased the weaker one. The fringe gate's re-centring
  could jump to the brighter peak; it now stays within 5 px.
- A bare integer `device` is written as a list; a 3-value `center_point_dist` roi is a
  lint error.

### BCDI report — recipe and 3D surface (18 Dec 2026)
- Phase retrieval is sensitive to its parameters and can stop in a local minimum
  (M. Angelone), so the report now carries the recipe verbatim in a collapsible
  **Recipe** section: every `conf/` file, each `mp_*/geometry`, GA `ranks.txt`,
  `metrics.txt`, and **`apexa_bcdi_log.json`** — a new log that `setup_bcdi_experiment`
  and `run_bcdi` append to (build versions, host, python, env such as `CUDA_PATH`,
  each command with rc and elapsed time, and every value APEXA changed or derived).
  A run made outside APEXA has no log, and the report says so instead of guessing.
- New plate **Crystal surface, 3D**: isosurface at 30 % of the maximum amplitude after a
  1-voxel Gaussian, coloured by phase (or u1–u3 for multi-peak), two views plus one cut
  at the centre — the ParaView Contour + colour-by view, computed with numpy/scipy so it
  renders offline.
- `ReportSpec.appendix` is generic (`{section, title, text, note}`), rendered in both the
  HTML report and the web UI (`ReportView.tsx`).

### BCDI — first end-to-end run on copland (18 Dec 2026)
- Tested as s20hedm on copland against Mauricio Angelone's STO example
  `AGG_STO_gr9386_s2105_e5` (scan 356): raw `.lmd.h5` → beamline preprocess → standard
  preprocess → GPU phasing (≈1 min on an A6000) → VTK. chi 0.079 vs 0.077 in his run
  (this build reseeds from the clock); from his prepared data, 0.077.
- Four failures fixed, each generic and feature-detected in the build:
  `converter_ver` now written (fresh configs crashed cohere's converter); `CUDA_PATH` set to a
  toolkit matching cupy's NVRTC (CUDA 13.3 headers broke every kernel compile;
  `APEXA_COHERE_CUDA_PATH` overrides); an HDF5 dark is converted to the TIFF cohere's 20-ID
  detectors require and cropped to the roi where the build does not; prepared data without
  raw scans runs `standard_preprocess` only and skips postprocess with a note.
- `run_bcdi` steps may be split: `beamline_preprocess`, `standard_preprocess`.
- `summarize_bcdi_run` states why its verdict is always "look".
- Multi-peak tested on Mauricio's `mp_4_ranked` (4 peaks, prepared geometry): ≈50 s on GPU;
  error tail median 0.040 vs 0.039 in his run. His reported chi (0.173) is a last-iteration
  spike from a peak switch, so summaries now report `error_tail_median` and flag the spike.
  Prepared multi-peak runs no longer warn about the dark or DetX/DetY/DetZ.
- BCDI reports: the header names the experiment (beamline, detector, energy, scans, peaks by
  hkl, algorithm, seeds, ROI, from its `conf/`); new plates for the measured data (per peak
  for multi-peak), GA seeds per generation, and the crystal cropped to its support with
  labelled planes (amplitude and phase, or density and u1–u3); peak weights labelled by hkl.
  A report provider can now set the title, subtitle and header when no ESAF does.
- Tool search: BCDI tools are found from "coherent diffraction", "phase retrieval" or
  "cohere" (domain hints), and a name word shared by few tools ("bcdi") now outweighs one
  shared by many ("reconstruction"), which had put the FF report tool ahead of `run_bcdi`.


### Summary of September–December 2026

**Documentation**
- The documentation is now five files: [README](README.md), [docs/INSTALL.md](docs/INSTALL.md),
  [docs/USER_GUIDE.md](docs/USER_GUIDE.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and
  [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md). About 60 older guides, audits and decks
  were merged or removed (they remain in git history). New architecture figure,
  `docs/assets/architecture.py`, drawn from counts read out of the repository.

**LLM transport**
- Argo's native OpenAI-compatible `/v1` endpoint is the default, with structured tool calls on
  every turn. The argo-proxy sidecar is gone; old settings migrate with a notice.
- Startup preflight, and a strict mode that refuses to fall back silently to the text protocol.
- Claude 5.5 and GPT-6 families added; retired models removed. No Chinese-origin models,
  enforced in `apexa_model_policy.py`.

**Science**
- **BCDI (cohere) server** (`bcdi_server.py`, 5 tools): pick BCDI reflections from an FF
  grain (`pick_bcdi_targets`, signed hkl validated on real spots), write and lint a cohere
  experiment for 1-ID-E / 20-ID-E (`setup_bcdi_experiment`), run preprocess → phasing →
  postprocess on the freest GPU with honest status (`run_bcdi`), and summarise the result
  (`summarize_bcdi_run`). cohere runs in its own env (`APEXA_COHERE_PYTHON`, optional
  `APEXA_COHERE_HOST`); `check_bcdi_environment` reports which known cohere defects the
  installed build carries, detected from its source. New `bcdi` capsule and skill, the
  cohere manuals vendored into the knowledge base, a `bcdi` workflow recipe, and BCDI plates
  in run reports.
- `estimate_bcdi_fringes`: crystal size and pixels per fringe from a measured BCDI scan before
  phasing — hot pixels masked by isolation (not brightness), frames inside the rocking FWHM
  summed, band profiles, minima ≥ 3σ of Poisson noise; distance and pixel size never assumed.
  Replaces hand-rolled FFTs of a crop, whose peaks follow the crop size.
- Reports: a run no plate provider recognises now embeds the PNG figures it saved (labelled as
  not redrawn), instead of a report with no figures.
- BCDI lint warns when a 20-ID `config_instr` has no DetX/DetY/DetZ: cohere's 20ide reader
  looks for them at the file root, and current Lambda files keep motors under `instrument/`.
- Calibration runs the handbook's four-stage recipe, feature-detects the MIDAS build, checks
  energy and dark, and blocks on its strain gate. It no longer assumes energy or binning.
  A station resolver proposes `ImTransOpt` and pixel size for confirmation.
- Single-frame integration follows the MIDAS manual (`midas-integrate-v2` with a mask). Without
  a usable GPU it goes to the C++ integrator. A driver/library mismatch no longer disables a GPU
  that works.
- `classify_diffraction_pattern`: powder, grain-resolved, textured or amorphous from one
  calibrated image. Grain size only from resolved spots, corrected for overlap, with no guessed
  angular acceptance.
- `plan_diffraction_measurement`: per-ring crowding and limits, and a recommendation
  (grain-resolved, smaller beam or powder).
- `validate_spot_counts`: checks a classification against a grain map with MIDAS's forward model.
  The acceptance is now bracketed between grains touching and centred in the beam (the
  centred-only fit inflated it as the beam shrank: 0.17° → 1.38° on LSHR from 125 to 25 µm);
  rings agree only when one value fits every bracket (was: within 2×); counts below the
  zero-acceptance model flag hidden overlap; reports plot acceptance against beam size.
  Predicted spots are now counted with the classifier's own rule (each marks the eta bins its
  width covers; runs of marked bins), with the predicted covered fraction reported beside the
  measured one; predictions scale by the measured arc, and average over beam heights when the height is
  unknown (was: assumed at the map origin). The classifier calls a ring overlapped when spots
  cover more than half of it.
  That check found the rotation spot-count term was π/2 too large, now fixed.
- New servers: TomoPy tomography (`tomo`), beamline alignment (`alignment`), in-situ synthesis
  (`synthesis`), and GSAS-II powder refinement (`gsas2`, below).
- Run reports draw figures from a run's own files for calibration, integration series, FF, NF,
  PF, tomography and PDF, and lead with a verdict.

**Running safely on real systems**
- Nothing writes into the beamline detector data store.
- Approval prompts for deletion, stopping processes and submitting batch jobs.
- Batch jobs on shared compute (`list_compute_targets`, `submit_job`, `job_status`, `cancel_job`)
  check live queue limits before submitting.
- `list_processes` / `stop_process`. A busy session names the process holding it.
- `export_results`: pull-only, checksum-verified delivery of results.
- Diagnosis mode, and a diagnosis benchmark of 8 incident scenarios.
- Sessions shared between CLI and web; session rename; terminal recording on by default.

### Added — `gsas2` server: autonomous Rietveld refinement
- New MCP server `gsas2_server.py` filling the slot `servers.config` had
  reserved. Five tools: `refine_pattern`, `propose_structures`,
  `refine_series_submit`, `refinement_status`, `assess_refinement`.
- Complements rather than replaces `midas:run_gsas_refinement`, which refines
  MIDAS caked `.zarr.zip` with a fixed recipe. The new server takes any powder
  pattern, chooses its own parameter order from chi-squared derivatives, can
  retrieve a starting structure from the Crystallography Open Database when
  none is supplied, and returns a trust verdict per result.
- Long refinements submit and poll rather than block: a joint multi-instrument
  fit can run for hours and must not stall an agent driving an instrument.
- Runs in a subprocess on the GSAS-II interpreter, so a GSAS-II abort cannot
  take the agent down, and pins BLAS threads to 1 per job — an unpinned
  refinement opens a thread pool per worker and will swamp a beamline host.
- New skill `.agents/skills/gsas2-agentic/SKILL.md`, and the tool description
  for `refine_series_submit` states its own limitation: it does not yet produce
  a lattice-parameter trend through a series.

### Changed — track the current MIDAS package stack (suite 0.7.3)
- Bumped the MIDAS pin `midas-suite[...]>=0.4.0` → `>=0.7.3` and added the `nf`
  extra (APEXA has NF tools). The stale `>=0.4.0` floor let a locked/offline
  install resolve *below* the suite's own correctness floors — most critically
  `midas-process-grains>=0.7.0`, where the grain-selection keys
  (`Completeness`/`ConfidenceTol`) were silently parsed then **discarded**
  (23710 vs 6132 grains) and `GrainRadius` came out 5.5× low. Also floors
  `midas-fit-grain>=0.7.0`, `midas-pipeline>=0.8.2`, `midas-nf-pipeline>=0.6.1`.
  No APEXA CLI/flag changes were needed: `midas-pipeline run --scan-mode ff|pf`
  and the NF `run`/`refine-params` subcommands are unchanged. Package count
  ~34 → 36. See CLAUDE.md "Package release" for the new sub-packages
  (`midas-joint-ff-calibrate`, `midas-invert`, `midas-uq`, …) that are candidates
  for future dedicated MCP tools.

### Added — FF-HEDM workflow graph + idempotency guard
- **Idempotency guard** (`_idempotency.py`) on the four heavy MIDAS tools
  (`midas_auto_calibrate`, `run_ff_hedm_full_workflow`,
  `run_nf_hedm_reconstruction`, `midas_integrate_series`): a content hash of
  (tool, resolved input paths, salient params) is recorded in
  `<output_dir>/.apexa_done.json` with the prior result and the concrete output
  files that run produced. An identical later call replays the prior result
  (`cached: true`) IFF those outputs still exist on disk — fixing the
  "3× duplicate calibration" failure mode by construction. Bypass with
  `force=True`, a non-empty `resume_from`, or `APEXA_IDEMPOTENCY=0`.
- **FF-HEDM workflow graph** (`apexa_ffhedm_graph.py`, `APEXA_WORKFLOW_MODE=graph`):
  a checkpointed LangGraph state machine that runs calibrate → in-plane tx →
  reconstruct as deterministic control flow with human-in-the-loop gates at the
  handbook's decision points (which-calibrant, propose-folders, ω-sign, verify,
  mandatory ring overlay, verify-grains). Gates surface as normal assistant
  questions and resume on the next turn — no UI changes. Coexists with the
  single-loop/legacy modes; nodes call the existing `execute_tool_call`
  dispatch, and no LangChain model packages are pulled (nodes use `ArgoProvider`
  directly). Design: `docs/LANGGRAPH_FF_HEDM_SPEC.md`; eval:
  `tests/test_ffhedm_graph.py` (replays the failing transcript against a fake
  tool executor and asserts one-calibrate-per-input + gate ordering).
- **Durable checkpointing + session threading (Phase 2).** The graph now
  checkpoints to `AsyncSqliteSaver` at `~/.apexa/ffhedm_graph.sqlite` (override with
  `APEXA_FFHEDM_DB`; disable → in-memory with `APEXA_FFHEDM_DURABLE=0`), so a
  workflow paused on a gate **survives a full CLI restart** — the next input resumes
  it mid-procedure. `thread_id == active_session`, so `session switch` swaps
  workflows too. The sync `is_active`/`pending_gate` accessors are backed by a small
  persisted sidecar (`ffhedm_graph.state.json`) so paused-state is correct across
  restart without querying the event-loop-bound sqlite connection. Test:
  `test_durable_resume_across_restart` builds a second workflow instance against the
  same on-disk store and resumes it to completion.
- **Web/desktop HITL over WebSocket (Phase 2).** Gates already surface as ordinary
  `chat_response` questions (the reply is just the next chat message, which resumes
  the checkpointed graph — works in the shipped React bundle with no rebuild). The
  `chat_response` payload now also carries additive `awaiting_input` + `gate` fields
  (via `OrchestratorAgent.ffhedm_pending_gate()`) so the UI can badge a turn as
  awaiting a decision; older clients that read only `.message` ignore them.
- New deps: `langgraph`, `langgraph-checkpoint-sqlite` (+ `aiosqlite`, transitive).

### Added — acquisition-driven triggering (plan schema + watcher)
- **Acquisition watcher** (`apexa_acquisition_watcher.py`): turns a live scan
  directory into analysis. Groups frames by sample **stem** (strips frame-index /
  spin / segment suffixes, excludes darks), judges a set **complete** by an
  explicit `--expected-count` or a `--quiet-seconds` idle period on the newest
  frame, then writes a reviewable plan and fires the analysis **once per stem**.
  Standalone (stdlib + PyYAML) so it runs on a beamline data mover without the
  agent stack; lazy-imports the MCP server only when actually executing. This is
  the piece that closes APEXA's "post-hoc only" gap (the reflectometry-inspired
  data-acquisition friendliness point).
- **Plan schema** (`apexa_plan.py`, `docs/PLAN_SCHEMA.md`): the watcher's
  reviewable YAML artifact/data-model — inputs, geometry, dark handling, grid,
  compute target, and `assumptions` (every inferred default + why), with a
  `perform_execution` gate. Round-trips through YAML; `to_integrate_series_kwargs()`
  projects it onto the existing tool.
- **Coherent with the graph + idempotency, by construction:** the watcher
  auto-fires only the integration family (`waxs`/`saxs`/`integration`), where
  execution is a single `midas_integrate_series` call already covered by the
  `@idempotent` guard (a stem fired twice replays rather than re-integrates, and
  cache hits are reported). For FF/NF/PF-HEDM it writes the plan for the record
  but **refuses to auto-execute** and hands off to the gated FF-HEDM graph
  (`APEXA_WORKFLOW_MODE=graph`), which alone can answer the handbook decision
  gates — so there is exactly one planning paradigm per technique class, not two.
  Test: `tests/test_plan_and_watcher.py`.
- *Considered and dropped:* a `write_analysis_plan` MCP tool. Once the FF-HEDM
  graph landed it would have been a redundant second agent-facing planning
  surface; the plan artifact stays owned by the watcher instead.

### Added — MIDAS Mar-2026 package release integration
- Bumped the MIDAS pin to `midas-suite[ff,pdf,defect,dfxm,xaf,ultrafast,grain-odf,pf-odf,pink]>=0.4.0`
  (unified `midas-pipeline` 0.6.1, `midas-calibrate-v2` 0.5.2, and the full v2/aux stack).
- **8 new MCP tools** wiring MIDAS's brand-new v0.1.0 capability packages
  (MIDAS server 42→50 tools):
  - `compute_pair_distribution` — midas-pdf, **real**: integrated I(Q)→G(r) Faber-Ziman PDF.
  - `analyze_grain_defects` — midas-defect, **real**: dislocation rods / asterism /
    polytype / defect inventory from FF-HEDM diffuse scattering.
  - `fit_grain_odf` — midas-grain-odf, **real**: per-grain orientation distribution fit.
  - `simulate_2d_diffraction` — midas-2d, synthetic coherent/ultrafast forward model.
  - `design_xaf_experiment` — midas-xaf, synthetic anvil-cell (cross-axis) design.
  - `simulate_dfxm_image` — midas-dfxm, synthetic DFXM forward image.
  - `invert_pf_grain_odf` — midas-pf-odf, capability present (real I/O deferred upstream).
  - `invert_pink_beam` — midas-pink, capability present (real I/O deferred upstream).
- New `_capability_runner.py` sidecar runs all 8 under the `.venv` interpreter with a
  clean env (the pip torch stack breaks under C++ DYLD/LD injection); synthetic/deferred
  tools carry `"mode"` + `"real_data_supported"` flags and never fabricate real results.
- `recommend_workflow` now maps exposed data → the correct FF/NF/PF workflow, cites the
  relevant Agent Skill, distinguishes powder vs single-crystal calibrants (Au → NF
  beam-position, not FF powder geometry), and surfaces the in-plane `tx` post-reconstruction
  calibration step. Modality is now decided **by reading the parameter file's keys**
  (`nDistances`/`MicFile*`/`MinConfidence` → NF; `RingThresh`/`OverAllRingToIndex` → FF;
  `nScans > 1` → PF) — the authoritative, name-independent signal, ranked above the
  path/directory-name heuristics. A `.txt` is recognized as a param file by its contents
  too, so an oddly-named file (e.g. `ps_au.txt`) is no longer missed.
- `midas_auto_calibrate` (v2 engine) now returns an honest error for unsupported
  calibrants instead of silently substituting CeO2.

### Experimental
- Native MIDAS dispatch (`apexa_midas_native.py`) behind
  `APEXA_USE_NATIVE_MIDAS=1`; the subprocess path remains the default.

## [0.1.0] — 2026-05-18

First public release. APEXA has been deployed at the Advanced Photon Source
and exercised on real beamline tasks at Sectors 1-ID and 20-ID. This release
captures the state of the framework as evaluated in the accompanying
manuscripts in preparation.

### Agent layer

- Hierarchical multi-agent architecture: an `OrchestratorAgent` routes
  natural-language queries to one of five specialist agents based on a
  keyword-scoring function over 143 domain terms.
- Specialist agents with task-tuned temperature: `MotorAgent` (T=0.2),
  `CalibrationAgent` (T=0.3), `VisualizationAgent` (T=0.3),
  `AnalysisAgent` (T=0.5), `KnowledgeAgent` (T=0.6).
- Text-based tool-calling protocol (`TOOL_CALL:` / `ARGUMENTS:` regex
  parser) that works through institutional gateways which strip
  vendor-native tool-call structures. Co-exists with native API
  `tool_calls` when available.
- DSPy in-context router (`apexa_dspy_router.py`) as an alternative to
  keyword routing; rescues smaller models that collapse under keyword
  routing on multi-step tasks.
- AutoGen multi-agent baseline (`apexa_autogen_baseline.py`) for
  cross-orchestrator comparison.
- Conversation-history selection: anchor (first message) + last N=8 turns,
  bounding token cost without losing the original user query.

### MCP servers and tools (57 total)

- **Core server** (`beamline_core_server.py`, 9 tools): filesystem ops,
  shell commands, X-ray energy↔wavelength calculations, beamline-parameter
  validation, calibrant catalog.
- **MIDAS server** (`midas_comprehensive_server.py`, 35 tools): full FF/NF/
  PF-HEDM workflows wrapping MIDAS v11, AutoCalibrateZarr-based calibration,
  2D→1D azimuthal integration, Materials Project CIF fetcher (150 000+
  structures), MIDAS viewer integration, knowledge-base queries, grain
  stress analysis, slip-system analysis.
- **EPICS motor server** (`epics_motor_server.py`, 13 tools): real-time
  motor control via channel access — read position, absolute/relative
  moves, jog, tweak, home, stop, limits.
- Tool registry built once at connection time (O(1) name→server lookup),
  replacing the O(n × servers) live-RPC waterfall of naive multi-server
  setups.

### Safety (tool-layer, not prompt-layer)

- Five-stage safety pipeline enforced inside the motor server before any
  `caput` is issued:
  1. hardware limit-switch verification (HLS/LLS),
  2. soft-limit validation (HLM/LLM),
  3. large-move confirmation guard (>50% of travel range requires
     `confirm_large_move=True`),
  4. velocity bound check against VMAX,
  5. jog-duration cap (30 s) to prevent runaway motion.
- `stop_motor` is the sole exception — bypasses all checks so motion can
  always be halted.
- Auto-discovery of motor count from the IOC; overridable via
  `EPICS_MOTOR_COUNT` env var.

### Knowledge base / RAG

- Retrieval-augmented generation over curated HEDM literature,
  crystallography textbooks, and beamline documentation.
- Nomic embeddings with cosine similarity; embedder configurable via
  `APEXA_EMBED_MODEL`.
- Citation-aware chunking with `.bib` sidecars; `query_hedm_knowledge`
  returns excerpts with citations, `get_bibtex` returns the entry.
- Zotero sync tool for keeping the index fresh against an external
  reference library.
- Pre-warmed at server startup, not on first query.

### Agent Skills

- `.agents/skills/` directory: version-locked procedural-knowledge documents
  shipping with the framework. Covers `midas-calibrate`,
  `midas-integrate`, `midas-hedm`, `midas-ffpipeline`, `midas-visualize`,
  `midas-gsasii`, and `motor-control`. Skills track the installed software
  (MIDAS v11, EPICS), not the LLM's training corpus.

### Interfaces

- CLI (`argo_mcp_client.py`) with tab completion, themed markdown rendering,
  citation highlighting, and `prompt_toolkit` input.
- Web server (`web_server.py`) with React frontend and WebSocket streaming
  to a real-time visualization panel.
- Both interfaces share a single `run_query()` entry point and a single
  orchestrator instance.

### Model and gateway support

- Argo Gateway integration with retry logic for 502/503/429 responses and
  user-friendly error surfaces.
- Verified across four frontier models: GPT-5-mini, GPT-5.4,
  Claude Opus 4.7, Gemini 2.5 Pro.
- Model-specific parameter handling (o-series and GPT-5 use
  `max_completion_tokens` and reject `temperature`; Haiku/Sonnet variants
  reject `top_p`).

### Visualization

- Unified MIDAS visualization API exposed as a single MCP tool
  (`run_midas_viewer`).
- Lineout plots, integrator peak overlays, calibrant residuals, caked
  patterns, live viewer.

### MIDAS v11 adaptation

- Integrator flag passthrough so callers can drive newer `integrator.py`
  options without server changes.
- `ImTransOpt` resolver for MIDAS image-transform conventions.
- Support for v11 GPU executables (`IndexerGPU`, `FitPosOrStrainsGPU`) and
  the new HDF5 output layout.
- Engine selection (GSAS-II / MAUD) through a single tool surface.

### Data and infrastructure

- Centralized X-ray unit conversions (`apexa_units.py`): xrayutilities
  backend with a CODATA-2018 fallback for subprocess environments. Replaces
  scattered `12.398 / E` literals.
- Interaction logger (`interaction_logger.py`): structured JSONL capturing
  agent, tool chain, per-call timings, and success flags. Foundation for
  continual-learning evaluation.
- Two distinct MIDAS environments (`get_midas_env` for C++ binaries vs
  `get_midas_python_env` for Python helpers) to avoid h5py/libhdf5 symbol
  mismatch.

### Hardening

- Shell-injection fixes in `run_command` (`shell=True` → `shlex` + list
  args).
- Symlink resolution across file-path handling tools.
- Anti-hallucination guards: never reference non-existent flags
  (e.g. pyFAI/`.poni` paths), block obviously wrong `run_command` patterns
  for GSAS-II refinement, soften model output when it strays from
  ground-truth file layouts.
- Path-confusion guard when the user points at a non-CWD directory.

### Documentation

- `README.md`, `USER_MANUAL.md`, `QUICK_REFERENCE.md`, `WEB_UI_GUIDE.md`,
  `CLAUDE.md` (codebase context for AI assistants),
  `tutorials-demo/APEXA_Command_Reference.md`.

### Dependencies and environment

- Python 3.13+, managed via `uv`.
- Optional extras (`uv sync --extra extra`): pyfai, vtk, seaborn,
  xrayutilities.
- `.env` configuration: `ANL_USERNAME`, `ARGO_MODEL`, `MIDAS_PATH`,
  `EPICS_MOTOR_COUNT`, `APEXA_EMBED_MODEL`, `APEXA_SHOW_TIMING`,
  `APEXA_USE_NATIVE_MIDAS`.
