# BCDI runbook — VOLATILE: re-check with check_bcdi_environment

State as measured 2026-12-17 (read-only probes).

| host | GPUs | cohere env | notes |
|---|---|---|---|
| copland | 2× RTX A6000 (47 GB) | `/home/beams/S20IDUSER/opt/miniconda3/envs/cohere_dev3` | Python 3.14.3, cohere 4.4.0 checkout `/home/beams45/S20IDUSER/cohere_dev3/cohere` |
| chutoro | 2× RTX A6000 | same path (shared /home/beams) | sees /gdata; idle more often than copland |

Other envs on the same account: `cohere`, `cohere_dev`, `cohere_dev2` (4.4.0, no
`cohere_full`/`cohere_reconstruction`/`beamline_postprocess`).

Defects detected in `cohere_dev3`: cpu_xlogy, cpu_get (8 sites), threshold_int_cast,
no determinism switch, multi-peak geometry unsupported for aps_1ide, aps_20ide,
esrf_id01, simple; 20-ID dark fallback ignored.

The STO team (Box `HEBCDI_STO_final_Cohere`) ran cohere 4.5.4 + a consolidated local
patch (`STO_pipeline_handoff_2026-12-16.zip`, `_work/cohere_patches/`), with per-peak
geometry written by their own staging code.

APEXA settings: `APEXA_COHERE_PYTHON` (default: the cohere_dev3 python above),
`APEXA_COHERE_HOST` (run over SSH on that host by default).

## Detector zeros (measured; re-check when the detector is moved or re-mounted)

| beamtime | detector | `detector_zero` | how it was measured |
|---|---|---|---|
| 20-ID-E, Dec 2026 (STO) | Lambda 750k at 13922 mm, "270° rotation" | `{"tower_mm": [-353.98, -230.00], "pixel_yx": [654.8, 277.2], "axes": {"row": "+y", "col": "+x"}, "pixel_mm": 0.055}` | tower + direct-beam pixel from the logbook motor screenshot; the calculator offset fitted from 44 FF spots agrees to 0.05 mm; axes from five scans repeated with the tower +4 mm in both axes (+72 px row and col) and the refined spot table's offset→move columns (D4Y→row, D4X→col); 16 survey peaks reproduce the FF positions to a median (0.13, 0.32) mm |
