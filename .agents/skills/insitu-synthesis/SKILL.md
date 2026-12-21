---
name: insitu-synthesis
description: Batch analysis of in-situ thermal-synthesis XRD series — phase fractions vs temperature, refinement transparency, Avrami/JMAK kinetics and an advisory next-temperature step. Use when the user has a heating/cooling series (processed_<sample>.h5) from APS EDXRD, BNL or a lab diffractometer and asks which phases form, how fractions evolve with T, the reaction kinetics, or what temperature step to take next.
compatibility: Routes to its own Python 3.12 env via APEXA_SYNTH_PYTHON (gemmi, lmfit, numpy>=2, h5py, pandas, tables, deap). synth_fit_series also needs APEXA_SYNTH_CODE pointing at the collaborator's XRD_gemmi.py (unreleased, not shipped). Missing env → structured error. Setup: docs/INSTALL.md#optional-runtimes.
metadata:
  author: pawan-tripathi
  version: "1.0"
  tools: synth_ingest_xy, synth_inspect_series, synth_track_reflection, synth_identify_phases, synth_pca_map, synth_fit_series, synth_recommend_step, synth_fit_kinetics, synth_report
  backend: gemmi + lmfit (I. A. Shkrob's XRD_gemmi engine)
---

## In-situ synthesis XRD — a whole temperature series, transparently

Methods are I. A. Shkrob's (ANL CSE), built for in-situ solid-state synthesis of Na-ion
cathodes (Na–Fe–P–O: NFPP, Na2FeP2O7, NaFePO4). Two principles from his practice:
**work on the batch** (one call per series, never a loop over patterns), and **never
trust a fit you cannot see into** — read the transparency block and the report, not just
the fractions.

### THE ORDER
0. **`synth_ingest_xy`** (raw 6-BM `.xy` → `processed_<name>.h5`; the importer every
   other synth_* tool reads — call it by this name, do not hand-convert) — needs the
   energy calibration p0/p1/p2, the fixed 2θ and the furnace→sample T calibration from
   the user. 6-BM April 2026: p0 0.1190806, p1 0.0264679, p2 −2.00334e-9, 2θ 2.338793°;
   Dec 2026: see "Position scans" below; T_cal [−2.5085, 0.97155, −7.7603e-5]. Never
   guess these. Point it at the combined `<run>.xy` (the `-NNN.xy` split files have no
   headers). **No temperature in the headers** (tiltx = 0, 6-BM since 18 Dec 2026): pass
   `temperature_log` = a CSV with `epoch_s` + a `*temp*` column (a CI94 log, or a
   schedule the user states — label it nominal). Scan numbering: the h5 index starts at
   0; file `<run>-001.xy` is index 0. Say which convention you use.
1. **`synth_inspect_series`** — scan count, T/d ranges, and the model-free quick look
   (Σ counts + peak count vs T). Counts falling with few peaks = amorphous/transforming;
   peak count rising = crystallisation. Choose the fit window (`begin`) here: fit only
   where the phases exist.
2. **`synth_pca_map`** (optional) — where the pattern changes; kinks in PC1/PC2.
3. **`synth_fit_series`** — global multiphase fit over the window. **Default recipe uses
   the constraints file beside the CIFs**: a calibration folder (`~/.apexa/synth_cal/<n>/`)
   holds the CIFs *and* `cooling.json`; pass both (`cif_dir=…`, `constraints=…/cooling.json`).
   Dropping it is a deliberate choice you must state — without it Na2FeP2O7/NaFePO4
   refine freely (6-BM sam01: NaFePO4 `b` drifted 11 % over 120 K). Read `notes` (names
   an unused constraints file) and `transparency`: per-scan Rp, worst scan,
   `params_at_bounds`, `constraint_frozen_phases`, `unused_constraints`,
   `phase_zero_scale_scans`.
4. **`synth_fit_kinetics`** on a consumed phase's `weightN` column (fix `avrami_n` if the
   mechanism is known — a single ramp cannot separate Ea from n).
5. **`synth_recommend_step`** — advisory next ΔT. **Nothing is actuated**; say so.
6. **`synth_report`** on the fit directory (pass the saved recommend / kinetics JSONs to
   include them). Present its verdict and findings, not your own summary of fractions.
   It also picks up the newest `synth_track_reflection` result of the same sample (a
   "Reflection intensities" plate with onset/plateau and, if `synth_fit_kinetics` ran on
   the track CSV, the JMAK curve). **No fit? Point `fit_dir` at the tracking folder** —
   it writes a tracking-only report (the usual case for an isothermal hold). Holds are
   plotted against time automatically; the obs-vs-calc plate is smoothed for display only.
   The first plate is the slide-style intensity map of the WHOLE series (log colour, d vs
   T — or elapsed time for a hold) beside the fitted fractions; tracked lines are marked.
   Hold kinetics from a trace: `synth_fit_kinetics(table_csv=<track CSV>,
   phase_column="I_<line>", direction="growth", model="time", basis="volume",
   time_column="t_min")` — report n and k; Ea is undetermined at constant T.

### Live 440 °C hold (Phase I plan, Experiment 1)
`synth_live_start(..., hold_temperature_C=440, allow_extrapolation=True)` logs, per scan,
the crystalline-only weight fractions, absolute amounts, Rp, `t_hold_s` (t = 0 at the first
scan within `hold_band_C` of 440 °C) and **J = w_NFPP − w_NaFePO₄ − w_Na₂FeP₂O₇**
(`objective_weights` to change λ), with `best_J`. J is REPORTED, never the trigger: on the
Sample16 ramp J peaked at 466 °C while the NFPP amount kept growing to ~580 °C. Refit the
calibration on the first ~25 min of 440 °C scans (`synth_fit_series`) and restart the
watcher: sam14 covers 463–701 °C on another sample. Unmodelled precursor lines keep early
scans above the Rp gate (no fractions, no J) — correct, not a bug.

### One line vs T or time: `synth_track_reflection` (model-free — use it first and live)
Integrated intensity of each requested line with its OWN local background, so it does not
depend on the global baseline that the fit's fractions are sensitive to (6-BM sam01: NFPP
came out 17 %, ~25 % or ~40 % depending only on how much background was removed; the
5.603 Å line onset did not move). One call, several lines: `d_A=[5.603, 5.34, 5.00]`,
`names=["NFPP_011","NFPP_534","Na2FeP2O7_500"]`. **Restrict `begin`/`end` to the
reaction range** — precursor peaks sit on 5.34/5.00 Å at low T and give a false onset at
scan 0. `x_axis="time"` for isothermal holds. Read `onset`, `plateau`, `max`, and
`ratio` (two lines of one phase: a drifting ratio = overlap; sam01 5.603/5.34 went
0.69 → 0.54 as Na2FeP2O7 grew under 5.34). sam01: both NFPP lines onset at scan 80,
Na2FeP2O7 5.00 Å at 86 — NFPP forms first.

### New peaks → which phase: `synth_identify_phases`
Ranks CIFs (files or folders, e.g. COD downloads) against a scan window, or — with
`reference_begin/end` — against only the signal that is NEW relative to it. Positions are
the evidence (heights are Cu Kα reference-card values). sam01 scans 107–110 vs 97–103:
maricite NaFePO4 first (cc 0.62, 5/7 strong lines, 74 % of new peak intensity). Confirm a
winner with one of its lines in `synth_track_reflection` before adding it to the fit.

### Position scans (z-profiles, crucible maps, alignment): `synth_position_map`
Not a temperature series, so do NOT ingest/fit them. One call per scan folder: intensity
vs the scanned motor vs d, a counts-vs-position profile (`signal_extent` = where the
sample is in the beam), optional CIF reference ticks (`phases` + `cif_dir`). Writes
PDF/PNG/SVG + `.npz`/`.csv` to `~/.apexa/synth_maps/<name>/`. Calibration is per
detector and per beamtime: 6-BM Dec 2026 (`edd_detinfo_16dec2026_2p4deg.mat`,
`Inst/detpar` col 1): p0 0.014023665819, p1 0.026443431263, p2 −3.3363166186e-9,
**2θ 2.40°** (verified on CeO₂ (111)/(200) at 94.74/109.30 keV). detpar row 1 (5.30) is
NOT 2θ; the 34.7/39.3/40.2 keV ceria peaks are Ce K fluorescence. Tick heights are
reference-card intensities (|F|²·m·LP, Cu Kα), not EDXRD intensities: match positions.

### The collaborator's reference recipe (Sample16 heating)
`phases=["NFPP","Na2FeP2O7","NaFePO4"]`, `abc_scale_permil=[5,10,-10]`, `begin=28`,
**`d_min=3.6, d_max=6.0`**, `constraints="cooling"`, `d_dependent_width=True`,
`sigma=0.01`. Recommender: `d_min=2.3`, box 5, change 2 %, steps 2–20 °C, over the
**whole series** — do NOT pass the fit's `begin`; his control simulation ran on every scan
(a window starting at 28 changes the PCs and the answer: 3.5 °C instead of 7.1 °C).

### Traps (each was hit on real data)
| trap | consequence | do instead |
|---|---|---|
| Wrong d-window | Converges to a wrong basin with median Rp ≈ 0.8 in **every** scan (so no scan looks like an outlier). His saved results used **3.6–6.0 Å**, not the `dmin=0,dmax=11` line live in his script | Match the window of the analysis you compare against; the report flags median Rp > 0.6 |
| Lattice moves faster than thermal expansion | NFPP `a` spans 2–3 % over 235 K (~1e-4 /K) in his fit AND ours: the cell is weakly determined, or the phase is changing composition — the fractions inherit the ambiguity | Constrain that phase (constraints JSON) or narrow `lattice_window`; if χ² barely changes, the data don't determine the cell |
| Unconstrained fit lands elsewhere | Same input/code reached χ² 1280 vs his 871 with `a1_0` railed — the global problem has multiple basins and the path depends on library versions | Prefer the constrained recipe; treat a railed `p0` as "not converged" |
| Edge scan outlier | The first scan of a window can be a poor fit (Sample16 scan 28) | The default `shkrob` kinetics normalises by the first point (his choice); pass `normalize_points=3` (median of the first 3 — the `time` model's default) or a later `start_temperature` to keep the edge scan out of the reference |
| `abc_scale` units | Parts per **thousand**, not percent | `[5,10,-10]` = +0.5 %, +1 %, −1 % |
| EDXRD axis | Data are on a d-spacing axis converted from energy; the λ in the file (1.54059) is a pseudo-CuKα used only for Lorentz-polarisation | Do not "correct" λ |
| Broad phase = leftover background | A phase with a width ≥2× the others and no sharp lines of its own takes up baseline: 6-BM sam01 NaFePO4 (width at its 0.1 bound) — with extra background removed, dropping it changed χ² 73.8 → 74.2 | Look at the smoothed obs-vs-fit plot; fit without that phase and compare χ²; quote line intensities (`synth_track_reflection`) for the amount trend |
| Smoothing to "see" peaks | Fit on smoothed data: fractions move ≤0.013 but Rp/χ² drop artificially and widths broaden | Fit the raw data; smooth only for display |
| Unmodelled reflection | Sample16 low-T scans show a peak near 4.62 Å that none of the three phases produce | Check the residual plate before trusting fractions; consider a fourth phase |

### LOOK finding → the first lever (try it before any other hypothesis)
| report finding | most likely cause | first lever |
|---|---|---|
| Refined lattice changes too much to be thermal expansion | that phase's lattice was refined freely — usually because the constraints file was not passed | re-fit with `constraints=` (the report's action names the file); only if a constrained fit still drifts, suspect composition change or scan/temperature alignment |
| Lattice constraints available but not used | constraints file beside the CIFs not passed | re-fit with it, or state why the lattices must refine |
| Parameter pinned to its bound (`sigmaN`) | a broad phase absorbing background (baseline under-subtracted), amorphous signal or an unmodelled phase | check the residual plate; test the phase list (drop it / add the missing phase) — the fraction of a railed-width phase is not quantitative |
| Poor fit in every scan (median Rp > 0.6) | wrong d-window or phase list | match the reference window (3.6–6.0 Å) |
| Phase drops to zero inside the window | correlation between overlapping phases | re-fit without that phase and compare per-scan Rp |
| Temperature axis is an estimate | no recorded temperature | re-ingest with the real log; fractions per scan do not change |

### Honesty contract
- Report fractions as **modelled crystalline** fractions; amorphous content is invisible.
- Kinetics default to **his** Igor method, recovered from crystals.pxp: molar amount
  weight·Z/V, normalised by the first point, α = exp(−[∫A·e^(−Ea/RT)dT]ⁿ) integrated over
  T. His own fits stopped unconverged ("40 iterations with no convergence"), so his quoted
  Ea are NOT the optimum of his model — refitted to convergence his own α give e.g.
  Na2FeP2O7 (Sample16, n=1.5) 61 kJ/mol, not 42. Use his window (`start_temperature`,
  one scan after the fit window) and his n. Over one ramp Ea and A are strongly
  correlated: read `chi2_profile_Ea` and quote Ea only where the profile has a clear
  minimum (Sample16 NFPP does not).
- The recommender reproduces his `SVD_control_table` exactly; it is still advisory.
