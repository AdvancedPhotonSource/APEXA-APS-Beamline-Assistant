---
name: midas-ffpipeline
description: Run FF-HEDM through run_ff_pipeline — the retired midas-ff-pipeline shim that delegates to midas-pipeline (checkpoint/resume, multi-GPU sharding, grains-file / NF-seeded runs), plus the refine_grain_lattice PyTorch refiner with swappable solvers. Use when the user asks for these lower-level controls, to resume an interrupted run, re-refine a block with a different solver, or shard across GPUs.
compatibility: Requires MIDAS v11 + the midas_ff_pipeline shim and midas-pipeline it delegates to. Pipeline indexing/refinement are c-omp (CPU); PyTorch (CUDA/CPU/MPS) matters for refine_grain_lattice.
metadata:
  author: pawan-tripathi
  version: "1.2"
  midas-version: "11.0"
  package: "midas_ff_pipeline"
  status: "deprecated (0.4.0; removed in 1.0.0) — use midas-ff-hedm"
---

> ## ⚠ DEPRECATED as of 0.4.0 — removed in 1.0.0: `midas-ff-pipeline` → `midas-pipeline`
> The standalone `midas-ff-pipeline` CLI now prints a `DeprecationWarning` on every
> invocation: *"deprecated as of 0.4.0 and will be removed in 1.0.0. Use
> `midas-pipeline run --scan-mode ff` (CLI) or `midas_pipeline.Pipeline(...)` (API)
> instead — the FF path is the same code under the hood."* All FF-HEDM orchestration
> has moved to **`midas-pipeline run --scan-mode ff`**. Because it is literally the same
> code, its stage names, backends, and outputs are identical to [[midas-ff-hedm]] —
> refer there for the canonical stage list and performance numbers.
>
> **Default to [[midas-ff-hedm]] (`run_ff_hedm_full_workflow`)** — it wraps
> `midas-pipeline` and is the consolidated path. `midas-ff-pipeline` is now a
> **retired argv shim**: it rewrites its argv and delegates to `midas-pipeline run
> --scan-mode ff`, **dropping `--solver`, `--loss` and `--mode`** with a warning (the
> c-omp refiner has none of them). Use **this** skill's `run_ff_pipeline` only for
> the flags not surfaced on `run_ff_hedm_full_workflow` (`--group-size`, `--batch`,
> `--grains-file`, `--nf-result-dir`, `--raw-dir`, `--generate-h5`, `--only`).
>
> **`pg_mode` defaults to `"c_parity"`** (`legacy`/`paper_claim` also accepted). The
> removed `"spot_aware"` is refused before anything runs (ff-hedm capsule
> `phase-3-run.md` §7). `solver`/`loss`/`mode` have no effect and are reported back
> under `ignored_arguments`.

## When to use this vs. `run_ff_hedm_full_workflow`

| Use **`run_ff_pipeline`** (this skill) when... | Use **`run_ff_hedm_full_workflow`** ([[midas-ff-hedm]]) when... |
|---|---|
| `--group-size` / `--batch` / `--generate-h5` / `--only` | Standard FF reconstruction (the default) |
| Seeding from a known grain list (`--grains-file`) | Standard c-omp refinement (the only refiner) |
| Mixing FF-HEDM with NF cross-checks (`--nf-result-dir`) | FF-only, no NF companion data |
| Single-block re-refinement via `refine_grain_lattice` (alternative solvers/losses live here) | Whole-pipeline run |
| — | Multi-GPU (`shard_gpus`) — `run_ff_hedm_full_workflow` has it too |

> **The MCP tool is `run_ff_pipeline`.** It invokes `midas_ff_pipeline.cli` (the
> retired shim → `midas-pipeline`). Both tools support `--resume auto/from`; resume
> alone is not a reason to pick one over the other.

---

## Quick start

```python
run_ff_pipeline(
    params       = "Parameters.txt",
    result       = "/data/runs/sample_001",
    layers       = "1-1",
    n_cpus       = 16,
    device       = "auto",       # cuda only if a real CUDA GPU is present, else cpu
    pg_mode      = "c_parity",   # the default; spot_aware is refused
    generate_h5  = True,
)
```

Outputs land under `result/LayerNr_<N>/` with consolidated `.h5` when `generate_h5=True`.

---

## Resume a previous run

```python
run_ff_pipeline(
    params       = "Parameters.txt",
    result       = "/data/runs/sample_001",   # same dir as before
    resume       = "auto",                    # or "from"
    resume_from  = "indexing",                # required when resume="from"
)
```

Stages (in order, used by `--from`, `--only`, `--skip`) — these are the **real**
`midas-pipeline` stage names (the deprecated CLI runs the same code, so it accepts
the same names, not the older `prepare/convert/...` labels):
`zip_convert → hkl → peakfit → transforms → cross_det_merge → global_powder → binning → indexing → refinement → process_grains → consolidation`
(full valid enum incl. multi-scan/V-map stages: `merge_overlaps, calc_radius,
merge_scans, seeding, find_grains, voxel_cleanup, sinogen, reconstruct, fuse, potts,
em_refine, grain_geometry, calc_radius_v, refine_vmap`). See [[midas-ff-hedm]].

Run a single stage:
```python
run_ff_pipeline(params=..., result=..., pg_mode="c_parity", only=["refinement"])
```

Skip a stage:
```python
run_ff_pipeline(params=..., result=..., pg_mode="c_parity", skip=["process_grains"])
```

---

## Multi-GPU sharding

```python
run_ff_pipeline(
    ...,
    device       = "cuda",
    shard_gpus   = "auto",          # or "0,1,2,3"
    group_size   = "auto",          # per-grain batch size
    pg_mode      = "c_parity",      # process-grains mode (default; spot_aware is refused)
    batch        = True,
)
```

`shard_gpus="auto"` partitions grain seeds across all visible CUDA devices.

---

## Solver / loss matrix

**In `run_ff_pipeline` these have no effect** — the shim drops `--solver`/`--loss`/`--mode`
because pipeline refinement is c-omp only (vendored Nelder-Mead). They apply to
`refine_grain_lattice` (the PyTorch `midas_fit_grain` CLI) below:

| `solver` | `loss` | When |
|---|---|---|
| `lbfgs` | `full3d` | C-binary parity; default |
| `lm_batched` | `full3d` | Fastest GPU path for many small grains |
| `lm` | `full3d` | Single-grain LM (debug / few seeds) |
| `nelder_mead` | `angular` | Derivative-free; useful when grains are noisy |
| `adam` | `internal_angle` | Curriculum-style refinement experiments |

`loss="pixel"` was renamed `full3d` in midas-fit-grain 0.5.x. `mode` is usually left
empty (auto from params); `"iterative"`, `"all_at_once"` or `"c_recipe"` to override.

---

## NF cross-check

If a companion NF reconstruction has been completed:
```python
run_ff_pipeline(
    ...,
    nf_result_dir = "/data/runs/sample_001_nf",
    grains_file   = "/data/runs/sample_001_nf/Grains.csv",
)
```
This skips FF indexing and refines against NF-seeded grain orientations.

---

## CLI flags reference (forwarded by the wrapper)

| `run_ff_pipeline` kwarg | CLI flag | Notes |
|---|---|---|
| `params` | `--params` | **required** Parameters.txt |
| `result` | `--result` | **required** output dir |
| `zarr` | `--zarr` | Override zarr.zip path |
| `detectors` | `--detectors` | e.g. `"1"` or `"1,2,3,4"` |
| `layers` | `--layers` | e.g. `"1-1"` or `"1-3"` |
| `n_cpus` | `--n-cpus` | non-GPU stage threads |
| `device` | `--device` | `cuda` / `cpu` / `mps` |
| `dtype` | `--dtype` | `auto` / `float32` / `float64` |
| `resume` | `--resume` | `none` / `auto` / `from` |
| `resume_from` | `--from` | required when `resume="from"` |
| `only` | `--only` | repeatable allow-list |
| `skip` | `--skip` | repeatable skip-list |
| `solver` | `--solver` | dropped by the shim (no effect) |
| `loss` | `--loss` | dropped by the shim (no effect) |
| `mode` | `--mode` | dropped by the shim (no effect) |
| `group_size` | `--group-size` | per-grain batch size |
| `shard_gpus` | `--shard-gpus` | `auto` or comma list |
| `pg_mode` | `--pg-mode` | `legacy` / `paper_claim` / `c_parity` (default); `spot_aware` is refused |
| `raw_dir` | `--raw-dir` | when not in params |
| `grains_file` | `--grains-file` | skip indexing |
| `nf_result_dir` | `--nf-result-dir` | NF cross-check companion |
| `batch` | `--batch` | enable batched execution |
| `generate_h5` | `--generate-h5` | consolidated HDF5 |
| `extra_args` | (forwarded) | escape hatch for any other flag |

---

## Companion subcommands (call via `run_command`)

Call these on `midas-pipeline` (the shim forwards to it anyway) — not wrapped as MCP tools:

```
midas-pipeline status    <result_dir> [--json]      # which stages have completed
midas-pipeline resume    <result_dir> --from <stage> [--params P]
midas-pipeline reprocess <result_dir>               # rerun consolidation (device/dtype/n-cpus)
midas-pipeline inspect   <layer_dir> [--json]       # per-stage timings + grain count
midas-pipeline simulate  --out ... --params ... --n-grains N   # synthetic data
```

For routine status checks, prefer `run_command(command="midas-pipeline status <dir> --json")`.

---

## Companion grain-fit refiner

Single-grain or block-wise refinement (mirrors the C `FitPosOrStrainsOMP` argv):
```python
refine_grain_lattice(
    param_file = "paramstest.txt",
    block_nr   = 0,
    num_blocks = 1,
    solver     = "lbfgs",
    loss       = "full3d",       # C parity (was "pixel" before fit-grain 0.5.x)
    csv        = True,           # also write FitBest.csv
)
```
Use this *after* `run_ff_pipeline` when iterating on solver / loss / device for a single block — it's the same refiner under the hood without re-running indexing.

---

## NF preprocessing companion

For NF-HEDM data prep before reconstruction:
```python
preprocess_nf_data(subcommand="hex-grid",
                   args=["--paramFN", "params.txt", "--output", "grid.bin"])
```
Subcommands: `hex-grid`, `tomo-filter`, `diffr-spots`, `process-images`, `seed-orientations`.
Each has its own flag set — call with `args=["--help"]` to discover them.
