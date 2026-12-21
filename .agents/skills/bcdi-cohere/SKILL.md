---
name: bcdi-cohere
description: Bragg coherent diffraction imaging (BCDI) with cohere at APS 1-ID-E / 20-ID-E — pick a grain's reflections from an FF-HEDM layer, set up a single- or multi-peak cohere experiment, phase on a GPU, post-process and judge the reconstruction. Use when the user asks for BCDI, CDI phasing, cohere, multi-peak strain of a grain, or "the step after the FF reconstruction" on a coherent-beam scan.
compatibility: Routes to a native cohere env via APEXA_COHERE_PYTHON (cohere_core/ui/beamlines, Python 3.14, cupy). NOT the APEXA .venv. Default is S20IDUSER's cohere_dev3 on copland/chutoro. Source of truth: knowledge_base/capsules/bcdi/ (README + manual/ = cohere's own docs).
metadata:
  author: pawan-tripathi
  version: "1.0"
  tools: check_bcdi_environment, pick_bcdi_targets, setup_bcdi_experiment, run_bcdi, summarize_bcdi_run, estimate_bcdi_fringes, map_bcdi_reflections, prepare_bcdi_multipeak
  backend: cohere
---

## BCDI with cohere — from an FF grain to a phased, checked object

### THE ORDER
1. `check_bcdi_environment(host=...)` — which build, which GPUs, **which defects**. Do this
   on every new host; the defects decide the traps below.
2. `pick_bcdi_targets(layer_dir, grain_ids=[...])` — the grain's reflections with signed
   hkl, ω, η, 2θ and FF spot ID (scan names like `gr9386_s2105` come from these). An hkl
   with `hkl_confident: false` is not to be used for strain.
3. `estimate_bcdi_fringes(scan_file, pixel_um=..., detector_xyz_mm=[DetX, DetY, DetZ] or
   detector_distance_m=..., output_dir=...)` — crystal size and pixels per fringe from the
   measured scan, BEFORE phasing. **Use it for any "how big is the crystal" question; never
   an FFT of a crop in run_command** (its peaks follow the crop size). λL/p is the pixel
   limit, not a size. Distance and pixel size come from config_instr, the logbook or the
   user — the 20-ID Lambda files carry no Det* motors.
3a. `map_bcdi_reflections(scans, grains_csv, grain_id, detector_zero, distance_mm, output_dir)`
   — for a grain measured at several reflections: each scan gridded onto Q, rotated into
   the crystal frame with the FF orientation, indexed and drawn at its lattice vector (the
   team's ParaView "star"; `reflection_map.vtp` opens in ParaView, `.html` offline). Same
   crystal ⇒ same blob shape at every hkl. Phase together only reflections with high
   `shape_agreement` and no `flags`; a doubled or odd blob is another crystallite or
   domain. `offset_from_lattice_rel` checks detector zero, ω and orientation end to end.
3b. `setup_bcdi_experiment(...)` — writes `conf/` and lints. For a single-peak 20-ID scan it
   **builds the config from the scan file** (`read_scan_metadata=True`): energy, detector,
   `scanmot`/`samRy`/`scanmot_del`, nearest dark, roi around the peak — check
   `derived_from_scan` for each value's source. Do not hand-write these.
   **DetX/DetY and the target peak**: the file holds the D4 tower position, not the
   detector position. Pass `detector_zero={tower_mm, pixel_yx, axes[, pixel_mm]}` — the
   tower reading with the direct beam on a known pixel, from the logbook (measured records
   in the capsule RUNBOOK). Setup then phases the peak nearest the predicted pixel (add
   `target_mm` = FF spot YLab, ZLab × L/Lsd when the tower was not set by the calculator)
   and writes DetX/DetY for the roi centre. It refuses an ambiguous pick — look at the
   candidates and pass `peak_near_yx`. Never the brightest by default when a zero exists;
   never the raw tower values (refused). `detector_offset_mm` is the coarse fallback.
   **DetZ** (mm) comes from the logbook.
   **Aliens**: setup reports clusters inside the roi with no centrosymmetric partner
   (another crystallite). Look at them; `remove_aliens=True` zeroes them (cohere block_aliens).
   Multi-peak (20-ID): first `prepare_bcdi_multipeak(scans, grains_csv, grain_id,
   detector_zero, distance_mm, experiment_dir)` with the reflections the map passed. It
   writes `mp_<scan>_<hkl>/geometry` + `phasing_data/data.tif` with APEXA's geometry
   (real DetZ, cohere's crystal frame) and returns `config_mp`. Check `rocking_to_g_deg`
   ≈ 90 and `g_rank` 3. Then `setup_bcdi_experiment(multipeak={**config_mp, weight/adapt
   keys from the recipe}, peaks_prepared=True)` and `run_bcdi(steps="reconstruct,postprocess")`.
4. `run_bcdi(experiment_dir, steps="preprocess,reconstruct,postprocess")` — GPU picked
   by free memory. Re-lints first.
5. `summarize_bcdi_run` then `generate_run_report(run_dir=experiment_dir)`.
   The report carries the recipe verbatim (conf/, `mp_*/geometry`, `ranks.txt`,
   `metrics.txt`, and `apexa_bcdi_log.json`, which setup and run append to) and a 3D
   surface plate. A run outside APEXA's tools has no log, and the report says so.

### Config keys (cohere manual: `knowledge_base/capsules/bcdi/manual/config_*.rst`)
| file | keys that matter first |
|---|---|
| `config` | working_dir, experiment_id, scan, beamline (aps_20ide / aps_1ide), multipeak |
| `config_instr` | diffractometer (20ide / 1ide), detector (Lambda / ASI / BSE), energy, data_dir, DetX/DetY/DetZ (20-ID) or specfile + vff_* (1-ID), whitefield_filename, darkfield_filename |
| `config_prep` | roi (+ roi_format "center_point_dist"), max_crop, remove_outliers |
| `config_data` | intensity_threshold |
| `config_rec` | algorithm_sequence (e.g. "3*(20*ER+180*HIO)+20*ER"), reconstructions, device, shrink_wrap_*, ga_generations |
| `config_mp` | orientations, adapt_threshold_init (**float**), weight_*, final_size, lattice_size |
| `config_disp` | results_dir, unwrap, complex_mode, compute_strain, Bragg_displacement |

### Traps (enforced by the lint — the build's defects are detected, not assumed)
- Multi-peak geometry: builds whose `instrument.get_geometry` takes no `xtal` (cohere_dev3:
  aps_1ide, aps_20ide) cannot compute it → error unless per-peak geometry is supplied.
- `twin_plane` parallel to `sample_axis` after cohere's rotation → NaN geometry → error.
- Integer `adapt_threshold_init` with fractional `adapt_threshold_vals` → the weight gate is dead.
- 20-ID with no `darkfield_filename` → the in-file dark fallback fails silently.
- `processing="np"` → CPU path crashes (np.xlogy, cupy `.get()`); phase on a GPU.
- No determinism switch → seeds differ run to run; compare by metrics.

### Reading a result
- **Error curve**: the final error should sit near its minimum; a jump at the end means the
  last algorithm steps left the solution.
- **Support**: must not touch the array edge (wrap-around).
- **Multi-peak weights**: a peak far below the others is inconsistent with the rest —
  check its data and geometry before reading its strain.
- The twin (conjugate, inverted object) has the same error: compare the shape with the
  FF grain or a second reflection before calling it.
