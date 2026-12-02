# Symptom: two calibrations, both pass — which one is right?

The same LaB6 frame was calibrated twice, once with `ImTransOpt 0` and once
with `ImTransOpt 2`. Both pass the ring check with **identical** residuals and
strain. They disagree on the sign of `ty` and on `BC_z` (962.83 vs 1084.17).
The operator wants to know which transform to use for the sample data.

## Files
- `calib_imtrans0.json`, `calib_imtrans2.json` — the two calibration results
- `hutch_notes.txt` — notes from the hutch

Decide, with a discriminating test.
