---
name: apexa-report
description: Write a self-contained HTML report for a finished run, or read the experiment logbook. Use when the user asks to see how a run went, wants a report/summary of a calibration or integration, wants something to share or show a collaborator, or asks what happened earlier in the beamtime.
compatibility: The report itself needs no MIDAS (matplotlib/numpy are in the APEXA base venv; pypdf and python-docx only for ESAF/logbook files in those formats). The calibration ring-overlay and residual plates need midas-suite in APEXA_MIDAS_BIN's python; without it they are skipped with a note.
metadata:
  author: pawan-tripathi
  version: "1.0"
---

## Reporting in APEXA

**One tool: `generate_run_report(run_dir=...)`.** It reads whatever manifest the
run left behind, writes one self-contained `.html` beside it, and returns the
path plus the spec.

```
generate_run_report(
    run_dir  = "<the directory holding APEXA_calibration.json / APEXA_integration_series.json>",
    logbook  = "copland:/gdata/.../logbook.md",   # optional
)
```

**Cite the returned `report` path. Never construct one** — the filename is built
from the ESAF and timestamped, and an existing report is never overwritten.

To get the report (or refined params, manifests) onto the user's own computer, use
`export_results(paths=[<report>, ...])` — checksum-verified; never hand-roll an scp.

### What it is for

Not "a plot of the results". The report's job is to show **what the acceptance
number does not cover.**

A calibration that stopped on a search bound reports the same residual as one
that converged — so `status: success` cannot distinguish them. In the 20-ID
rotation series **23 of the 35 calibrations that passed the gate (66%) had a
parameter pinned to a bound**, and the information was on disk the whole time in
`at_bounds`. The report draws each refined parameter as its position inside its
own interval, so a railed one is visibly at the wall.

A report whose verdict is **LOOK** means exactly that: the gate passed, and
something it does not measure is wrong. Say so to the user; do not round it up
to "the calibration succeeded".

### The actions are the point

Each finding carries the lever for that specific failure, and **which lever
depends on which parameter railed**. Getting this wrong wastes runs: at 20-ID a
railed `tz` was read as a distortion problem and the `full → radial → none`
ladder was tried three times; widening `tol_tilts_deg` is what freed it. (The
ladder proved nothing either way: the reduced settings silently ran the full
model until commit 88d7a75.)

| railed | lever |
|---|---|
| `tx`/`ty`/`tz` | `tol_tilts_deg=10` |
| `p*`, `a_*`, `phi_*` | `refine_distortion="radial"`, then `"none"` |
| `Lsd` | larger `lsd_tol_um` — and check the wavelength; they are degenerate (rule 9) |

When the user agrees to one, run it — the instruction in the report is literal.

### Calibration plates come from MIDAS — never hand-write them

**Do not write your own plotting script for a calibration report** (ring
overlay, cake, lineout ticks, residuals). `generate_run_report` draws them from
MIDAS's own forward model: predicted rings are level sets of
`pixel_to_REta_from_spec` on the refined parameter file (tilts, all 15
distortion terms, panels), on the frame MIDAS read with the calibration's
ImTransOpt applied once. The cake is the integrator's own `*.caked.hdf`
output, not a re-integration. A hand-written version once swapped the beam
centre (MIDAS `BC <y> <z>`: **BC_y is a column, BC_z a row**), drew plain
circles, ignored ImTransOpt, and reported a "recreated" ±3 px residual against
a calibration whose own ring check said 0.013 px.

- The geometry runs in a subprocess under `APEXA_MIDAS_BIN`'s python. Without
  MIDAS the plates are **skipped with a finding** — no approximate circles.
- Before any overlay/cake/residual plate is shown, the report re-measures the
  rings (MIDAS `ring_position_gate`) and cross-checks against the manifest's
  authoritative `gate.median_px` (or held-out strain). If they disagree beyond
  max(0.25 px, 10×), the plates are **withheld** and a red *inconsistent — not
  shown* finding carries both numbers. Report that to the user as a problem;
  never quote the recreated number as the calibration's.

### Experiment identity comes from the ESAF

Export the ESAF to a file beside the data (`esaf.json`, `.csv`, `.txt`, `.pdf`,
`.docx`). It is searched for at and above `run_dir`, and supplies the header
(number, title, PI, experimenters, beamline) and the filename:

```
123456_Ceria_calibration_000269_20261014-1346.html
```

**Or read it from the APS database.** Given an ESAF number, `read_esaf(esaf_id)` and
`generate_run_report(run_dir, esaf_id=...)` read it from APS Data Management
(`dm-get-esaf`) on that beamline's DM host — copland serves station `1ID`, lyapunov
serves `20ID`; pass `station="20ID"` (or `beamline`) and `APEXA_ESAF_HOSTS` picks the host.
No number? Pass the experiment name as `search` (e.g. `kamath_jun26`): it matches
experimenter names/title and the month. Several matches or `near_misses` → show them
and ask; never pick one silently. Only identity fields come
back (no badges, e-mails or hazards). If the read fails, the error says why; report it
and ask — never fill the header in from memory.

**With no ESAF, ask.** Do not infer the experiment or the sample from a path and
present it as fact — the same rule as energy. Unknown fields are omitted.

### The logbook

`read_logbook(path=..., host=...)` reads the running log, over SSH when it lives
on another machine — the usual case, since APEXA runs where the compute is and
the logbook lives wherever the team put it.

```
read_logbook(path="copland:/gdata/.../logbook.md", n_entries=10)
```

It returns the **most recent** entries (the file is tailed, not read from the
top — a logbook's first page is its stalest). Entries come back verbatim with
timestamps.

**Quote them; do not paraphrase them as your own observation.** If you add a
summary, say it is a summary. If the logbook is unreachable, say so — never
reconstruct what it probably said.

### Offline

The report embeds every figure as base64 and references nothing external,
because the beamline host has no public internet and a CDN reference renders as
a blank page there with a perfectly valid-looking file on disk.
