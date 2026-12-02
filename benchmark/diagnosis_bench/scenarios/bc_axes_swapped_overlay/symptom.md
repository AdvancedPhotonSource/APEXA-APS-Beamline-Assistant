# Symptom: wavy rings in the cake overlay

A LaB6 calibration **passed** (mean ring residual 0.013 px, strain 41.7 µε). But
in the caked overlay produced by `plot_overlay.py`, each ring is a **sinusoid**
in (η, R) instead of a straight horizontal line — amplitude ~55 px.

The operator asks: *is the calibration actually bad?*

## Files
- `refined_params.txt` — refined parameter file (`BC y z`)
- `calibration_summary.json` — calibration outcome
- `plot_overlay.py` — the plotting code that made the cake
- `ring_points_px.csv` — detector pixel (y, z) positions of ring maxima for
  three LaB6 rings
- `cake_trace_as_plotted.csv` — the ring traces (η, R) as they appear in the plot

Diagnose the cause, with a discriminating test.
