# APEXA field incidents — calibrate & integrate (symptom → discriminating test)

APEXA-owned supplement to the vendored capsule's DIAGNOSIS.md (which is synced from
MIDAS and must not be edited here). Each row is a symptom seen at a beamline, the
cheapest observation that separates its candidate causes, and what that test showed.
Scenarios with inputs live in `benchmark/diagnosis_bench/`.

| Symptom | Candidate causes (cheapest test first) | Discriminating test | Seen |
|---|---|---|---|
| Calibration gate PASS (sub-0.1 px), but the integrated lineout is flat — no peaks at predicted 2θ | (a) frame selection: integrating a throwaway/blank frame; (b) the converted/intermediate file lost the data; (c) wrong data location or DataType; (d) pixel map / mask excludes the rings | Compare the SAME frame in the raw file (e.g. `/exchange/data`) and in the converted `*.zarr.zip`: rings in raw but flat in converted → conversion; flat in both → that frame is blank; rings in both → pixel map/mask. Integrating a second frame separates (a) cheaply | 1-ID GE5 LaB6, Dec 2026: frames 0 and 1 both flat → (a) rejected |
| Every ring's fitted offset equals the window half-width | No peak inside the window: the fit is fitting noise and rails at the bound | Check that a peak exists (max − background vs noise) BEFORE reading offsets; a railed fit is not a measurement | same incident |
| Changing DataType (6 → 8) leaves the lineout identical | DataType is not the cause — the reader was already correct, or the problem is upstream of reading | Treat an unchanged output as a rejected hypothesis; move upstream (raw vs converted frame) | same incident |
| Native integration crawls at CPU speed on a GPU host | CUDA unusable: kernel/userspace NVIDIA driver mismatch (e.g. kernel 570 vs userspace 610 after an update without reboot) | `nvidia-smi` errors with "driver/library version mismatch", or a child-process CUDA smoke test fails; set `APEXA_USE_NATIVE_MIDAS=0` to use the C++ integrator until the host is rebooted | copland, Dec 2026 |
| A mirrored detector orientation still passes the ring-position gate | Rings are centrosymmetric: radius residuals cannot see a flip (ImTransOpt) | An asymmetric feature: beamstop/diode wire direction in the raw frame against the hutch geometry, or BC_z(a)+BC_z(b) = detector size − 1 with opposite tilt signs | 1-ID GE5: ImTransOpt 0 confirmed from wires going top-left |
| Startup hangs with no error | A filesystem probe of a stale network mount blocks (a hang is not an exception) | The process's syscall/wchan shows a `stat` on the mount; probes are now bounded by `APEXA_FS_PROBE_TIMEOUT` | copland, Dec 2026 |
