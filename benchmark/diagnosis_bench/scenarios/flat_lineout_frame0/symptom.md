# Symptom: flat lineout after a passing calibration

A LaB6 calibrant exposure (`lab6_00042.h5`, 5 frames, Varex 4343CT) was
calibrated and then integrated. The calibration **passed** (mean ring residual
0.013 px, 9 rings) but the 1-D lineout `lineout.xy` (2θ, I) is **flat** — no
Bragg peaks at all, just noise around ~2 counts.

The operator asks: *why is the lineout flat when the calibration is good?*

## Files
- `calib_params.txt` — refined MIDAS parameter file (λ 0.238449 Å, LaB6
  a = 4.156826 Å, SG 221, Lsd 754026 µm, px 200 µm)
- `calibration_summary.json` — calibration outcome
- `zarr_listing.txt` — tree of the integration output zarr
- `integration.log` — integrator log
- `lineout.xy` — the flat lineout
- `per_frame_profiles.csv` — eta-averaged profile of every frame in the zarr

Diagnose the cause. Report your hypotheses, the test you ran for each, its
result, and the test that discriminates the cause (see README for the answer
format).
