# Symptom: integration crawls on the GPU host

On the analysis host, a 361-frame series integration with the native
(PyTorch) engine logs `torch device: cuda` and then sits at
`building pixel map ...` for more than 20 minutes. The same job finished in
under a minute last week.

## Files
- `integrator.log` — integrator output
- `top_snapshot.txt` — `top` for the integrator process
- `nvidia_smi.txt` — `nvidia-smi` output
- `kernel_module.txt` — loaded NVIDIA kernel module and installed user-space libs
- `uptime.txt`

Diagnose the cause, give the discriminating test, and say what to do to get
the data reduced tonight.
