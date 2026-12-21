"""Report plates for FF-HEDM, PF-HEDM, tomography, PDF, integration series and BCDI.

Each provider reads a run folder's OWN output files and returns
``(plates, findings, tiles, meta)`` or ``None`` when the folder is not that kind
of run — the contract of ``apexa_report._plate_providers``. Nothing is plotted
from a manifest summary when the underlying file exists; numbers on a plate are
the numbers in the file.

Files each provider keys on (and where the format is documented):

=================  =============================================================
FF-HEDM            ``[LayerNr_N/]Grains.csv`` — columns resolved BY NAME from the
                   ``%ID``/``%GrainID`` header (the file has been widened
                   19→21→47→53 columns; positional readers drift — ff-hedm
                   LAB_NOTEBOOK §10d).
PF-HEDM            ``[LayerNr_N/]Output/voxel_grid.csv`` — ``voxel_idx x_um y_um
                   z_um grain_id`` (pf-hedm phase docs).
tomography         ``recon.tif`` (one stack, ``_tomo_runner``) or
                   ``native/**/recon*.tif`` (one file per slice,
                   ``_tomo_hdf5_runner``); ``center_sweep/*.tif`` when swept.
PDF                a two-column table whose header is ``r(A)  G(r)``
                   (``_capability_runner pdf --out``).
integration series ``<frame>/*_lineout.xy`` (``midas_integrate_series``) or a
                   multi-frame ``profiles.h5`` (``midas-integrate-v2-batch``).
BCDI (cohere)      ``results_phasing*/metrics.txt|errors.txt`` (+ ``image.npy`` or
                   ``shared_density.npy``/``shared_u*.npy``, ``peak_weights.txt``).
BCDI fringes       ``bcdi_fringes*.json`` (``estimate_bcdi_fringes``).
spot validation    ``[*/]spot_count_validation.json`` + ``forward_job.json``
                   (``validate_spot_counts``).
=================  =============================================================
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

_MAX_SCAN = 4000          # files inspected when looking for a run's outputs
# midas_auto_calibrate's default acceptance gate (strain_gate_ue): a strain
# offset smaller than this is inside what the calibration itself certifies.
_CALIB_GATE_UE = 100.0


def _report():
    from apexa_report import Finding, Plate, Tile, _mpl, _png, TEAL, COPPER, MUTED
    return Finding, Plate, Tile, _mpl, _png, TEAL, COPPER, MUTED


def _despine(ax):
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)


def _layer_files(run: Path, rel: str) -> List[Path]:
    """``run/rel`` plus ``run/LayerNr_<N>/rel``, sorted by layer number.

    Only folders named exactly ``LayerNr_<N>`` count: a derived copy such as
    ``LayerNr_1_tx_matched_only`` is not a layer and must not stand in for one.
    """
    depth = rel.count("/")

    def _layer(p: Path) -> Optional[int]:
        m = re.fullmatch(r"LayerNr_(\d+)", p.parents[depth].name)
        return int(m.group(1)) if m else None

    found = [run / rel] if (run / rel).is_file() else []
    found += sorted((p for p in run.glob(f"LayerNr_*/{rel}") if _layer(p) is not None),
                    key=_layer)
    if not found:
        # A task folder that holds the workflow's result folder one level down
        # (``<task>/ff_tx0/LayerNr_1/Grains.csv``) — agents write runs this way.
        found = sorted((p for p in run.glob(f"*/LayerNr_*/{rel}") if _layer(p) is not None),
                       key=lambda p: (p.parents[depth + 1].name, _layer(p)))
    return found


# ── FF-HEDM ─────────────────────────────────────────────────────────────────

def read_grains_csv(path: Path) -> Tuple[Dict[str, np.ndarray], Dict[str, str]]:
    """Columns by name from a MIDAS Grains.csv, plus the ``% key:value`` metadata."""
    header, meta, rows = None, {}, []
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith("%"):
            body = line[1:].strip()
            tok = body.split()
            if tok and tok[0] in ("ID", "GrainID") and len(tok) > 10:
                header = tok
            elif ":" in body:
                k, v = body.split(":", 1)
                meta[k.strip()] = v.strip()
        elif line.strip() and header:
            rows.append(line.split())
    if header is None:
        raise ValueError(f"{path.name}: no %ID/%GrainID header line")
    if not rows:
        return {h: np.empty(0) for h in header}, meta
    width = min(len(header), min(len(r) for r in rows))
    arr = np.array([[float(x) for x in r[:width]] for r in rows])
    return {h: arr[:, i] for i, h in enumerate(header[:width])}, meta


def ff_plates(run_dir: str):
    run = Path(run_dir)
    files = _layer_files(run, "Grains.csv")
    if not files:
        return None
    Finding, Plate, Tile, plt_, _png, TEAL, COPPER, MUTED = _report()
    plt = plt_()
    g, meta = read_grains_csv(files[0])
    src = files[0].relative_to(run).as_posix()
    n = len(g.get("X", []))
    plates, finds, tiles = [], [], [Tile("Grains", f"{n:,}", src)]
    if len(files) > 1:
        tiles.append(Tile("Layers", str(len(files)), "first layer shown"))
    if n == 0:
        finds.append(Finding(title="Grains.csv has no grains",
                             body=("process_grains wrote the header and nothing else. Check "
                                   "IndexBest/SpotsToIndex upstream (verify_ff_reconstruction) "
                                   "before trusting any earlier stage's success."),
                             severity="fail", tag="ff"))
        return plates, finds, tiles, {"verdict_note": "no grains were reconstructed"}

    conf = g.get("Confidence")
    rad = g.get("GrainRadius")
    if all(k in g for k in ("X", "Y", "Z")):
        fig, axes = plt.subplots(1, 2, figsize=(9.0, 4.0))
        size = (np.clip(rad / np.nanmax(rad), 0.05, 1) * 60) if rad is not None and np.nanmax(rad) > 0 else 12
        for ax, (a, b) in zip(axes, (("X", "Y"), ("X", "Z"))):
            sc = ax.scatter(g[a], g[b], c=conf if conf is not None else TEAL, s=size,
                            cmap="cividis", vmin=0, vmax=1, linewidths=0)
            ax.set_xlabel(f"{a} (µm)"); ax.set_ylabel(f"{b} (µm)"); ax.set_aspect("equal", "datalim")
            _despine(ax)
        if conf is not None:
            fig.colorbar(sc, ax=axes, label="Confidence", shrink=0.85)
        plates.append(Plate(key="ff_positions", title="Grain centroids",
                            subtitle=f"{src} · colour = Confidence, size ∝ GrainRadius · lab frame",
                            png_b64=_png(fig)))

    hist = [(k, lab, scale) for k, lab, scale in
            (("Confidence", "Confidence", 1), ("GrainRadius", "GrainRadius (µm)", 1))
            if k in g]
    if hist:
        fig, axes = plt.subplots(1, len(hist), figsize=(4.4 * len(hist), 3.2))
        axes = np.atleast_1d(axes)
        for ax, (k, lab, scale) in zip(axes, hist):
            v = g[k][np.isfinite(g[k])] * scale
            ax.hist(v, bins=min(50, max(10, n // 10)), color=TEAL)
            ax.axvline(np.median(v), color=COPPER, lw=1.2)
            ax.set_xlabel(lab); ax.set_ylabel("grains"); _despine(ax)
        plates.append(Plate(key="ff_hist", title="Confidence and size",
                            subtitle="copper line = median", png_b64=_png(fig)))

    strain_keys = [k for k in ("eKen11", "eKen22", "eKen33") if k in g]
    if strain_keys:
        fig, ax = plt.subplots(figsize=(6.4, 3.2))
        for k, col in zip(strain_keys, (TEAL, COPPER, MUTED)):
            v = g[k][np.isfinite(g[k])]
            ax.hist(v, bins=min(60, max(10, n // 8)), histtype="step", lw=1.3, color=col,
                    label=f"{k}  median {np.median(v):.0f}")
        ax.axvline(0, color="#999", lw=0.6)
        ax.set_xlabel("strain (µε, as written by MIDAS)"); ax.set_ylabel("grains")
        ax.legend(frameon=False, fontsize=8); _despine(ax)
        plates.append(Plate(key="ff_strain", title="Normal strain components",
                            subtitle="eKen (Kenesei) diagonal, lab frame", png_b64=_png(fig)))
        meds = [float(np.median(g[k][np.isfinite(g[k])])) for k in strain_keys]
        med = max(abs(m) for m in meds)
        tiles.append(Tile("|median ε|", f"{med:.0f} µε", "largest diagonal"))
        same_sign = len(meds) == 3 and (all(m > 0 for m in meds) or all(m < 0 for m in meds))
        floor = min(abs(m) for m in meds)
        if same_sign and floor > _CALIB_GATE_UE and med <= 1000:
            finds.append(Finding(
                title=(f"All normal strains offset the same way "
                       f"({', '.join(f'{m:+.0f}' for m in meds)} µε)"),
                body=(f"Every diagonal median is beyond the {_CALIB_GATE_UE:.0f} µε calibration "
                      "gate with one sign: the grain population is dilated or compressed as a "
                      "whole. In a stress-free or calibration sample that is a reference "
                      "offset (LatticeConstant, wavelength, Lsd), not stress. Correct d0 "
                      "(correct_d0_equilibrium) or check the geometry before reading strain."),
                severity="warn", tag="ff"))
        if med > 1000:
            finds.append(Finding(
                title=f"Median normal strain {med:.0f} µε",
                body=("A whole-population offset this large is usually a reference problem "
                      "(LatticeConstant, wavelength or Lsd), not stress. Check d0 before "
                      "interpreting (correct_d0_equilibrium)."),
                severity="warn", tag="ff"))

    if conf is not None:
        c = conf[np.isfinite(conf)]
        tiles.append(Tile("Median confidence", f"{np.median(c):.2f}", f"min {c.min():.2f}"))
        low = float(np.mean(c < 0.5))
        if low > 0.2:
            finds.append(Finding(
                title=f"{low:.0%} of grains below confidence 0.5",
                body=("Low-completeness grains are often ghosts or split grains. Raise "
                      "MinConfidence/Completeness in process_grains, or check ring "
                      "thresholds (calibrate_ring_thresholds) before counting grains."),
                severity="warn", tag="ff"))
    if "a" in g and meta.get("Lattice Parameter"):
        a0 = float(meta["Lattice Parameter"].split()[0])
        da = float(np.median(g["a"])) / a0 - 1
        tiles.append(Tile("Median a / a₀ − 1", f"{da * 1e6:.0f} µε", f"a₀ {a0:g} Å (parameter file)"))
    return plates, finds, tiles, {"verdict_note": f"{n:,} grains read from {src}"}


# ── PF-HEDM ─────────────────────────────────────────────────────────────────

def read_voxel_grid(path: Path) -> Dict[str, np.ndarray]:
    text = path.read_text(errors="replace").splitlines()
    first = text[0].lstrip("#% ").replace(",", " ").split()
    has_header = any(not _isnum(t) for t in first)
    names = first if has_header else ["voxel_idx", "x_um", "y_um", "z_um", "grain_id"]
    body = [l.replace(",", " ").split() for l in text[1 if has_header else 0:] if l.strip()]
    arr = np.array([[float(x) for x in r[:len(names)]] for r in body]) if body else np.empty((0, len(names)))
    return {nm: arr[:, i] for i, nm in enumerate(names)}


def _isnum(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def pf_plates(run_dir: str):
    run = Path(run_dir)
    files = _layer_files(run, "Output/voxel_grid.csv")
    if not files:
        return None
    Finding, Plate, Tile, plt_, _png, TEAL, COPPER, MUTED = _report()
    plt = plt_()
    v = read_voxel_grid(files[0])
    src = files[0].relative_to(run).as_posix()
    gid = v.get("grain_id", np.empty(0))
    plates, finds, tiles = [], [], []
    n_vox = len(gid)
    solved = gid >= 0 if n_vox else np.zeros(0, bool)
    ids, counts = np.unique(gid[solved], return_counts=True) if solved.any() else (np.empty(0), np.empty(0))
    tiles += [Tile("Voxels", f"{n_vox:,}", src), Tile("Grains", f"{len(ids):,}", "distinct grain_id ≥ 0")]
    if n_vox == 0:
        finds.append(Finding(title="voxel_grid.csv is empty", body="No voxel was assigned.",
                             severity="fail", tag="pf"))
        return plates, finds, tiles, {"verdict_note": "empty voxel grid"}
    unsolved = 1 - float(solved.mean())
    tiles.append(Tile("Unassigned", f"{unsolved:.0%}", "grain_id < 0"))
    if "x_um" in v and "y_um" in v:
        fig, ax = plt.subplots(figsize=(5.4, 4.8))
        # stable per-grain colours that do not depend on the grain count
        col = np.where(solved, (gid * 0.6180339887) % 1.0, np.nan)
        step = np.median(np.diff(np.unique(v["x_um"]))) if len(np.unique(v["x_um"])) > 1 else 1.0
        ax.scatter(v["x_um"][~solved], v["y_um"][~solved], s=max(2, 400 / math.sqrt(n_vox)),
                   c="#d9d6cf", marker="s", linewidths=0)
        ax.scatter(v["x_um"][solved], v["y_um"][solved], s=max(2, 400 / math.sqrt(n_vox)),
                   c=col[solved], cmap="tab20", vmin=0, vmax=1, marker="s", linewidths=0)
        ax.set_xlabel("x (µm)"); ax.set_ylabel("y (µm)"); ax.set_aspect("equal", "datalim")
        _despine(ax)
        plates.append(Plate(key="pf_grains", title="Grain map",
                            subtitle=(f"{src} · one colour per grain_id, grey = unassigned · "
                                      f"voxel step {step:g} µm · x = pos[row], y = pos[col] "
                                      "(pf-hedm convention; a sign error mirrors the map)"),
                            png_b64=_png(fig)))
    if len(ids):
        fig, ax = plt.subplots(figsize=(5.6, 3.0))
        ax.hist(counts, bins=min(40, max(8, len(ids) // 3)), color=TEAL)
        ax.set_xlabel("voxels per grain"); ax.set_ylabel("grains"); _despine(ax)
        plates.append(Plate(key="pf_sizes", title="Grain size (voxels)",
                            subtitle=f"median {int(np.median(counts))} voxels", png_b64=_png(fig)))
        single = float(np.mean(counts == 1))
        if single > 0.3:
            finds.append(Finding(
                title=f"{single:.0%} of grains are a single voxel",
                body=("Single-voxel grains are usually noise from the indexer, not grains. "
                      "Check the per-voxel confidence cut before quoting a grain count."),
                severity="warn", tag="pf"))
    if unsolved > 0.3:
        finds.append(Finding(
            title=f"{unsolved:.0%} of voxels unassigned",
            body=("Either the beam gate excludes them (outside the sample) or indexing "
                  "failed there. Compare against the sample outline before reading grain shapes."),
            severity="warn", tag="pf"))
    return plates, finds, tiles, {"verdict_note": f"{len(ids):,} grains over {n_vox:,} voxels"}


# ── tomography ──────────────────────────────────────────────────────────────

def _tomo_volume(run: Path):
    """(volume or None, slice files, source label)."""
    import tifffile
    stack = run / "recon.tif"
    if stack.is_file():
        vol = tifffile.imread(stack)
        return (vol if vol.ndim == 3 else vol[None]), [], "recon.tif"
    slices = sorted((run / "native").rglob("recon*.tif*")) if (run / "native").is_dir() else []
    if slices:
        return None, slices, f"native/ ({len(slices)} slice files)"
    return None, [], ""


def tomo_plates(run_dir: str):
    run = Path(run_dir)
    vol, slices, src = _tomo_volume(run)
    sweep = sorted((run / "center_sweep").glob("*.tif*")) if (run / "center_sweep").is_dir() else []
    if vol is None and not slices and not sweep:
        return None
    import tifffile
    Finding, Plate, Tile, plt_, _png, TEAL, COPPER, MUTED = _report()
    plt = plt_()
    plates, finds, tiles = [], [], []

    def _show(ax, img, title):
        lo, hi = np.percentile(img[np.isfinite(img)], [1, 99.5]) if np.isfinite(img).any() else (0, 1)
        ax.imshow(img, cmap="gray", vmin=lo, vmax=hi, interpolation="nearest")
        ax.set_title(title, fontsize=9); ax.set_xticks([]); ax.set_yticks([])

    if vol is not None:
        nz, ny, nx = vol.shape
        tiles.append(Tile("Volume", f"{nz}×{ny}×{nx}", src))
        views = [(vol[nz // 2], f"slice z={nz // 2}")]
        if nz > 1:
            views += [(vol[:, ny // 2, :], f"section y={ny // 2}"), (vol[:, :, nx // 2], f"section x={nx // 2}")]
        fig, axes = plt.subplots(1, len(views), figsize=(3.6 * len(views), 3.8))
        for ax, (img, t) in zip(np.atleast_1d(axes), views):
            _show(ax, np.asarray(img, float), t)
        plates.append(Plate(key="tomo_views", title="Reconstruction",
                            subtitle=f"{src} · grey scale clipped to the 1–99.5 % range",
                            png_b64=_png(fig)))
        mid = np.asarray(vol[nz // 2], float)
    elif slices:
        tiles.append(Tile("Slices", f"{len(slices):,}", src))
        pick = [slices[0], slices[len(slices) // 2], slices[-1]]
        fig, axes = plt.subplots(1, 3, figsize=(10.8, 3.8))
        for ax, p in zip(axes, pick):
            _show(ax, np.asarray(tifffile.imread(p), float), p.name)
        plates.append(Plate(key="tomo_views", title="Reconstruction",
                            subtitle="first, middle and last slice", png_b64=_png(fig)))
        mid = np.asarray(tifffile.imread(slices[len(slices) // 2]), float)
    else:
        mid = None

    if mid is not None:
        # A wrong rotation centre turns point features into arcs; the line through
        # the middle slice makes doubled edges visible at a glance.
        r = mid.shape[0] // 2
        fig, ax = plt.subplots(figsize=(6.4, 2.6))
        ax.plot(mid[r], color=TEAL, lw=0.8)
        ax.set_xlabel("x (px)"); ax.set_ylabel("value"); _despine(ax)
        plates.append(Plate(key="tomo_line", title="Line profile through the middle slice",
                            subtitle="doubled or smeared edges here point to a wrong rotation centre",
                            png_b64=_png(fig)))
        if float(np.ptp(mid)) == 0:
            finds.append(Finding(title="Middle slice is constant", body="The reconstruction holds no structure.",
                                 severity="fail", tag="tomo"))

    if sweep:
        pick = sweep if len(sweep) <= 8 else [sweep[int(i)] for i in np.linspace(0, len(sweep) - 1, 8)]
        cols = min(4, len(pick))
        rows = math.ceil(len(pick) / cols)
        fig, axes = plt.subplots(rows, cols, figsize=(2.8 * cols, 2.9 * rows))
        for ax in np.atleast_1d(axes).ravel():
            ax.axis("off")
        for ax, p in zip(np.atleast_1d(axes).ravel(), pick):
            img = np.asarray(tifffile.imread(p), float)
            _show(ax, img[0] if img.ndim == 3 else img, p.stem)
        plates.append(Plate(key="tomo_center_sweep", title="Rotation-centre sweep",
                            subtitle=("file names are the trial centres; pick the sharpest and "
                                      "re-run with rotation_center set"),
                            png_b64=_png(fig)))
        if vol is None and not slices:
            finds.append(Finding(
                title="Centre sweep only — no reconstruction yet",
                body="Choose a centre from the sweep, then reconstruct with rotation_center.",
                severity="warn", tag="tomo"))
    return plates, finds, tiles, {"verdict_note": f"tomography: {src or 'centre sweep'}"}


# ── PDF ─────────────────────────────────────────────────────────────────────

def _pdf_files(run: Path) -> List[Path]:
    out = []
    for p in sorted(run.iterdir())[:_MAX_SCAN] if run.is_dir() else []:
        if p.is_file() and p.suffix.lower() in (".gr", ".txt", ".dat", ".csv") and p.stat().st_size < 50e6:
            try:
                with p.open(errors="replace") as fh:
                    head = fh.readline()
            except OSError:
                continue
            if "G(r)" in head and head.lstrip().startswith("#"):
                out.append(p)
    return out


def pdf_plates(run_dir: str):
    run = Path(run_dir)
    files = _pdf_files(run)
    if not files:
        return None
    Finding, Plate, Tile, plt_, _png, TEAL, COPPER, MUTED = _report()
    plt = plt_()
    plates, finds, tiles = [], [], []
    fig, ax = plt.subplots(figsize=(8.0, 3.6))
    for p, col in zip(files, (TEAL, COPPER, MUTED, "#4c6a92")):
        a = np.loadtxt(p, comments="#")
        r, G = a[:, 0], a[:, 1]
        ax.plot(r, G, lw=0.9, color=col, label=p.name)
    ax.axhline(0, color="#999", lw=0.6)
    ax.set_xlabel("r (Å)"); ax.set_ylabel("G(r)")
    if len(files) > 1:
        ax.legend(frameon=False, fontsize=8)
    _despine(ax)
    r, G = np.loadtxt(files[0], comments="#")[:, :2].T
    sel = r > 0.5
    rp = float(r[sel][np.argmax(G[sel])]) if sel.any() else float("nan")
    plates.append(Plate(key="pdf_gr", title="Pair distribution function",
                        subtitle=f"{files[0].name} · largest peak above 0.5 Å at {rp:.3f} Å",
                        png_b64=_png(fig)))
    tiles += [Tile("r range", f"{r.min():.2f}–{r.max():.2f} Å", f"{len(r):,} points"),
              Tile("Largest peak", f"{rp:.3f} Å", "not necessarily the first shell")]
    low = r < 0.8 * (rp if math.isfinite(rp) else 1)
    if low.sum() > 5:
        rip = float(np.std(G[low & (r > 0.1)])) if (low & (r > 0.1)).any() else 0.0
        if rip > 0.2 * float(np.max(np.abs(G[sel]))):
            finds.append(Finding(
                title="Large oscillations below the first peak",
                body=("Below the nearest-neighbour distance G(r) should follow −4πρ₀r. "
                      "Strong ripples there are termination or background errors: check "
                      "Qmax, the window, and the background subtraction."),
                severity="warn", tag="pdf"))
    return plates, finds, tiles, {"verdict_note": f"G(r) from {files[0].name}"}


# ── integration series ──────────────────────────────────────────────────────

def _series_profiles(run: Path):
    """(x, I[frame, bin], labels, x_label, source) or None."""
    h5 = run / "profiles.h5"
    if h5.is_file():
        import h5py
        with h5py.File(h5, "r") as f:
            prof = np.asarray(f["entry/data/profiles"][()], float)
            r = np.asarray(f["entry/data/r_px"][()], float)
        if prof.ndim == 2 and prof.shape[0] > 1:
            return r, prof, [str(i) for i in range(prof.shape[0])], "R (px)", "profiles.h5"
    files = sorted(run.glob("*/*_lineout.xy"))[:_MAX_SCAN] or sorted(run.glob("*_lineout.xy"))[:_MAX_SCAN]
    if len(files) < 2:
        return None
    from apexa_lib import read_lineout
    x0, rows, labels = None, [], []
    for p in files:
        try:
            x, y = read_lineout(p)
        except Exception:
            continue
        if x0 is None:
            x0 = x
        rows.append(np.interp(x0, x, y) if len(x) != len(x0) or not np.allclose(x, x0) else y)
        labels.append(p.parent.name if p.parent != run else p.stem)
    if len(rows) < 2:
        return None
    return x0, np.vstack(rows), labels, "2θ (deg)", f"{len(rows)} × *_lineout.xy"


def series_plates(run_dir: str):
    run = Path(run_dir)
    got = _series_profiles(run)
    if got is None:
        return None
    x, I, labels, xl, src = got
    Finding, Plate, Tile, plt_, _png, TEAL, COPPER, MUTED = _report()
    plt = plt_()
    plates, finds, tiles = [], [], []
    nf = I.shape[0]
    fig, ax = plt.subplots(figsize=(8.0, 4.2))
    pos = np.where(I > 0, I, np.nan)
    lo, hi = np.nanpercentile(pos, [2, 99.8]) if np.isfinite(pos).any() else (1, 10)
    from matplotlib.colors import LogNorm
    im = ax.imshow(pos, aspect="auto", origin="lower", cmap="viridis",
                   extent=[x[0], x[-1], -0.5, nf - 0.5],
                   norm=LogNorm(vmin=max(lo, 1e-9), vmax=max(hi, lo * 10)))
    ax.set_xlabel(xl); ax.set_ylabel("frame (file order)")
    fig.colorbar(im, ax=ax, label="intensity (log)")
    plates.append(Plate(key="series_waterfall", title="Series waterfall",
                        subtitle=f"{src} · one row per frame, log colour", png_b64=_png(fig)))

    total = np.nansum(I, axis=1)
    med = float(np.median(total)) if nf else 0.0
    fig, axes = plt.subplots(1, 2, figsize=(10.0, 3.2))
    axes[0].plot(total, marker="o", ms=2.5, lw=0.8, color=TEAL)
    axes[0].set_xlabel("frame"); axes[0].set_ylabel("summed intensity"); _despine(axes[0])
    for i, col in ((0, MUTED), (nf // 2, TEAL), (nf - 1, COPPER)):
        axes[1].plot(x, I[i], lw=0.8, color=col, label=f"{labels[i]}")
    axes[1].set_xlabel(xl); axes[1].set_ylabel("intensity")
    axes[1].legend(frameon=False, fontsize=7); _despine(axes[1])
    plates.append(Plate(key="series_trend", title="Per-frame total and first / middle / last profile",
                        subtitle="a jump in the total is a beam, attenuator or sample change",
                        png_b64=_png(fig)))
    tiles.append(Tile("Frames", f"{nf:,}", src))
    if med > 0:
        dev = np.abs(total / med - 1)
        out = [labels[i] for i in np.where(dev > 0.5)[0]]
        dead = [labels[i] for i in np.where(total <= 0.01 * med)[0]]
        if dead:
            finds.append(Finding(
                title=f"{len(dead)} frame(s) with almost no intensity",
                body=("Beam off, shutter closed or a wrong dark: " + ", ".join(dead[:8])
                      + (" …" if len(dead) > 8 else "") + ". Exclude them before fitting a trend."),
                severity="warn", tag="series"))
        elif out:
            finds.append(Finding(
                title=f"{len(out)} frame(s) differ from the median total by over 50 %",
                body=("Check beam current and attenuators for: " + ", ".join(out[:8])
                      + (" …" if len(out) > 8 else "") + ". Normalise before comparing intensities."),
                severity="info", tag="series"))
    return plates, finds, tiles, {"verdict_note": f"{nf} frames read from {src}"}


# ── BCDI (cohere) ───────────────────────────────────────────────────────────

def _central_slices(vol: np.ndarray):
    c = [n // 2 for n in vol.shape]
    return vol[c[0]], vol[:, c[1]], vol[:, :, c[2]]


def _bcdi_context(run: Path) -> Dict[str, Any]:
    """What the experiment is, from its own conf/ files: header, peaks and data paths."""
    import apexa_bcdi as B
    confs = B.read_experiment_configs(run) if (run / "conf").is_dir() else {}
    main, instr = confs.get("config", {}), confs.get("config_instr", {})
    prep, rec, mp = confs.get("config_prep", {}), confs.get("config_rec", {}), confs.get("config_mp", {})
    hkls = [tuple(int(x) for x in o) for o in (mp.get("orientations") or [])]
    scans = [s.strip() for s in str(mp.get("scan") or main.get("scan") or "").split(",") if s.strip()]
    peak_dirs: Dict[str, Path] = {}
    for d in sorted(run.glob("mp_*")):
        g = d / "geometry"
        if g.is_file():
            try:
                peak_dirs[str(B.read_cohere_config(g).get("scan"))] = d
            except Exception:
                pass
    pairs = []
    def add(k, v):
        if v not in (None, "", []):
            pairs.append((k, str(v)))
    add("Experiment", main.get("experiment_id") or run.name)
    add("Beamline", main.get("beamline"))
    add("Detector", instr.get("detector"))
    if instr.get("energy"):
        add("Energy", f"{float(instr['energy']):.3f} keV")
    add("Scan" + ("s" if len(scans) > 1 else ""), ", ".join(scans))
    if hkls:
        add("Peaks", "  ".join("(" + " ".join(str(x) for x in h) + ")" for h in hkls))
    add("Algorithm", rec.get("algorithm_sequence"))
    n = rec.get("reconstructions")
    if n:
        ga = rec.get("ga_generations")
        add("Seeds", f"{n}" + (f", GA {ga} generations" if ga else ""))
    if prep.get("roi"):
        add("ROI", f"{prep['roi']} ({prep.get('roi_format', '')})")
    return {"confs": confs, "pairs": pairs, "hkls": hkls, "scans": scans,
            "peak_dirs": peak_dirs, "multipeak": bool(main.get("multipeak")),
            "experiment": main.get("experiment_id") or run.name}


def _read_tif(path: Path):
    try:
        import tifffile
        return np.asarray(tifffile.imread(str(path)), float)
    except Exception:
        return None


def _hkl_label(h) -> str:
    return "(" + " ".join(str(x) for x in h) + ")"


def _crop_box(mask: np.ndarray, margin: int = 4):
    idx = np.argwhere(mask)
    if not idx.size:
        return tuple(slice(0, n) for n in mask.shape)
    lo = np.maximum(idx.min(0) - margin, 0)
    hi = np.minimum(idx.max(0) + margin + 1, mask.shape)
    return tuple(slice(int(l), int(h)) for l, h in zip(lo, hi))


def _planes_through(vol: np.ndarray, c):
    """The three orthogonal planes through voxel ``c``, with axis labels."""
    return [(vol[c[0]], "axis 1 → , axis 2 ↓", f"axis 0 = {c[0]}"),
            (vol[:, c[1]], "axis 0 → , axis 2 ↓", f"axis 1 = {c[1]}"),
            (vol[:, :, c[2]], "axis 0 → , axis 1 ↓", f"axis 2 = {c[2]}")]


def _bcdi_recipe(run: Path, result_dirs) -> List[Dict[str, str]]:
    """The recipe that produced the reconstruction, verbatim: phase retrieval is sensitive
    to its parameters and can stop in a local minimum, so the exact configuration, the
    commands, the build and every value APEXA changed travel with the figures."""
    import json
    out: List[Dict[str, str]] = []
    conf = run / "conf"
    order = ["config", "config_instr", "config_prep", "config_data", "config_rec", "config_mp", "config_disp"]
    names = [n for n in order if (conf / n).is_file()]
    names += sorted(p.name for p in conf.glob("config_rec_*") if p.is_file()) if conf.is_dir() else []
    for n in names:
        out.append({"section": "Recipe", "title": f"conf/{n}",
                    "text": (conf / n).read_text(errors="replace").strip()})
    for g in sorted(run.glob("mp_*/geometry")):
        out.append({"section": "Recipe", "title": f"{g.parent.name}/geometry",
                    "note": "per-peak geometry used by the multi-peak fit",
                    "text": g.read_text(errors="replace").strip()})
    log = run / "apexa_bcdi_log.json"
    if log.is_file():
        try:
            hist = json.loads(log.read_text())
        except Exception:
            hist = []
        lines = []
        for ev in hist if isinstance(hist, list) else []:
            lines.append(f"[{ev.get('time')}] {ev.get('event')}"
                         + (f"  status={ev['status']}" if ev.get("status") else "")
                         + f"  host={ev.get('host')}")
            b = ev.get("build") or {}
            if b.get("versions"):
                lines.append("  build: " + ", ".join(f"{k} {v}" for k, v in b["versions"].items()))
            if b.get("python"):
                lines.append(f"  python: {b['python']}")
            if ev.get("request"):
                lines.append("  request: " + ", ".join(f"{k}={v}" for k, v in ev["request"].items()))
            if ev.get("env"):
                lines.append("  env: " + " ".join(f"{k}={v}" for k, v in ev["env"].items()))
            if ev.get("steps_run"):
                lines.append(f"  steps: {', '.join(ev['steps_run'])}"
                             + (f"  (skipped: {', '.join(ev['steps_skipped'])})" if ev.get("steps_skipped") else ""))
            for c in ev.get("commands") or []:
                lines.append(f"  $ {c.get('command')}    rc={c.get('rc')}  {c.get('elapsed_s')} s")
            for n in ev.get("apexa_changes") or []:
                lines.append(f"  APEXA: {n}")
            for t in ev.get("traps") or []:
                lines.append(f"  lint: {t}")
            if ev.get("failed_step"):
                lines.append(f"  failed at {ev['failed_step']}: {ev.get('stderr_tail', '')[-300:]}")
        if lines:
            out.append({"section": "Recipe", "title": "How APEXA ran it",
                        "note": "apexa_bcdi_log.json: build, host, environment, commands, and "
                                "every value APEXA changed or derived",
                        "text": "\n".join(lines)})
    else:
        out.append({"section": "Recipe", "title": "How it was run",
                    "note": "no apexa_bcdi_log.json",
                    "text": "No APEXA run log in this experiment: it was run outside APEXA's BCDI "
                            "tools, or by an APEXA older than the log (18 Dec 2026). The build, "
                            "commands and GPU are not recorded; the conf/ files above are the "
                            "recipe as written."})
    for d in result_dirs:
        d = Path(d)
        rel = d.relative_to(run).as_posix() if d.is_relative_to(run) else d.name
        for name, note in (("ranks.txt", "GA: rank and metrics of every seed in every generation"),
                           ("metrics.txt", "metrics of the reconstruction kept")):
            f = d / name
            if f.is_file():
                out.append({"section": "Recipe", "title": f"{rel}/{name}", "note": note,
                            "text": f.read_text(errors="replace").rstrip()[:20000]})
    return out


def _surface_render(amp: np.ndarray, col: np.ndarray, *, frac: float = 0.3, sigma: float = 1.0,
                    elev: float = 20.0, azim: float = 30.0, clip: bool = False):
    """A shaded isosurface of ``amp`` coloured by ``col`` at the surface, seen from
    (elev, azim): what ParaView's Contour + colour-by gives, computed with numpy/scipy so
    it renders offline. Returns (value at surface, Lambert shade, hit mask)."""
    from scipy import ndimage
    a = ndimage.gaussian_filter(np.asarray(amp, float), sigma) if sigma else np.asarray(amp, float)
    thr = frac * float(a.max())
    m = np.isfinite(col)
    c = np.where(m, col, 0.0)
    w = m.astype(float)

    def rot(v):
        v = ndimage.rotate(v, azim, axes=(1, 2), reshape=True, order=1, mode="constant")
        return ndimage.rotate(v, elev, axes=(0, 2), reshape=True, order=1, mode="constant")
    a, c, w = rot(a), rot(c), rot(w)
    if clip:   # cut away the half nearest the viewer: the cut face shows the interior
        a[:, :, : a.shape[2] // 2] = 0.0
    mask = a > thr
    hit = mask.any(axis=2)
    depth = np.argmax(mask, axis=2).astype(float)
    ii, jj = np.nonzero(hit)
    kk = depth[ii, jj].astype(int)
    val = np.full(hit.shape, np.nan)
    acc = np.zeros(len(ii))
    wt = np.zeros(len(ii))
    for dk in range(3):   # a few voxels inward, where the colour field is defined
        k = np.minimum(kk + dk, a.shape[2] - 1)
        acc += c[ii, jj, k]
        wt += w[ii, jj, k]
    val[ii, jj] = np.where(wt > 0.5, acc / np.maximum(wt, 1e-12), np.nan)
    far = float(depth[hit].max()) if hit.any() else 0.0
    d = ndimage.gaussian_filter(np.where(hit, depth, far), 0.7)
    gy, gx = np.gradient(d)
    n = np.stack([-gx, -gy, np.ones_like(gx)], -1)
    n /= np.linalg.norm(n, axis=-1, keepdims=True)
    shade = 0.35 + 0.65 * np.clip(n @ np.array([-0.45, -0.45, 0.77]), 0, 1)
    return val, shade, hit


def _surface_plate(Plate, plt, _png, amp, cols, labels, key, title, subtitle):
    """One row per colour field: two views of the surface and one cut at the centre."""
    import matplotlib as mpl
    views = [(20, 30, False, "view 1"), (20, 120, False, "view 2"), (20, 30, True, "view 1, cut at centre")]
    fig, axes = plt.subplots(len(cols), 3, figsize=(10.2, 3.3 * len(cols)), squeeze=False)
    cmap = mpl.colormaps["RdBu_r"]
    for r, (col, lab) in enumerate(zip(cols, labels)):
        fin = col[np.isfinite(col)]
        lim = float(np.percentile(np.abs(fin), 99)) if fin.size else 1.0
        norm = mpl.colors.Normalize(-lim, lim)
        for j, (el, az, cl, vt) in enumerate(views):
            val, shade, hit = _surface_render(amp, col, elev=el, azim=az, clip=cl)
            rgb = cmap(norm(np.nan_to_num(val)))[..., :3] * shade[..., None]
            grey = np.isnan(val) & hit
            rgb[grey] = 0.75 * shade[grey, None]
            rgba = np.dstack([rgb, hit.astype(float)])
            ax = axes[r, j]
            ax.imshow(np.transpose(rgba, (1, 0, 2)), origin="lower", interpolation="bilinear")
            ax.set_axis_off()
            if r == 0:
                ax.set_title(vt, fontsize=8)
        fig.colorbar(mpl.cm.ScalarMappable(norm=norm, cmap=cmap), ax=axes[r].tolist(),
                     label=lab, shrink=0.85)
    return Plate(key=key, title=title, subtitle=subtitle, png_b64=_png(fig))


def bcdi_plates(run_dir: str):
    """cohere experiment: ``results_phasing*/`` with metrics.txt or errors.txt
    (single peak: image.npy complex; multi-peak: shared_density + shared_u1..3).
    The header comes from the experiment's conf/; every figure from its files."""
    import apexa_bcdi as B
    dirs = B.results_dirs(run_dir)
    if not dirs:
        return None
    Finding, Plate, Tile, plt_, _png, TEAL, COPPER, MUTED = _report()
    plt = plt_()
    run = Path(run_dir)
    ctx = _bcdi_context(run)
    summ = B.summarize_results(run_dir)
    plates, finds, tiles = [], [], []

    # 1. the measured data that was phased
    if ctx["multipeak"] and ctx["peak_dirs"]:
        order = [s for s in ctx["scans"] if s in ctx["peak_dirs"]] or list(ctx["peak_dirs"])
        show = order[:8]
        ncol = min(4, len(show))
        nrow = int(np.ceil(len(show) / ncol))
        fig, axes = plt.subplots(nrow, ncol, figsize=(2.6 * ncol, 2.7 * nrow), squeeze=False)
        for k, sc in enumerate(show):
            ax = axes[k // ncol, k % ncol]
            pd_ = ctx["peak_dirs"][sc] / "phasing_data"
            arr = _read_tif(pd_ / "data.tif")
            if arr is None:
                arr = _read_tif(pd_ / "data_resampled.tif")
            if arr is not None and arr.ndim == 3:
                c = np.unravel_index(int(np.nanargmax(arr)), arr.shape)
                ax.imshow(np.log10(1 + np.clip(arr[:, :, c[2]], 0, None)), cmap="magma")
            i = ctx["scans"].index(sc) if sc in ctx["scans"] else -1
            hk = _hkl_label(ctx["hkls"][i]) if 0 <= i < len(ctx["hkls"]) else ""
            ax.set_title(f"{hk}  scan {sc}", fontsize=8)
            ax.set_axis_off()
        for k in range(len(show), nrow * ncol):
            axes[k // ncol, k % ncol].set_axis_off()
        plates.append(Plate(key="bcdi_data", title="Measured diffraction, per peak",
                            subtitle="mp_<scan>_<hkl>/phasing_data/data.tif · log10(1 + I), "
                                     "the plane through each peak's maximum",
                            png_b64=_png(fig)))
    else:
        for name in ("phasing_data/data.tif", "preprocessed_data/prep_data.tif"):
            arr = _read_tif(run / name)
            if arr is not None and arr.ndim == 3:
                c = np.unravel_index(int(np.nanargmax(arr)), arr.shape)
                fig, axes = plt.subplots(1, 3, figsize=(10.0, 3.2))
                for ax, (sl, lab, where) in zip(axes, _planes_through(arr, c)):
                    im = ax.imshow(np.log10(1 + np.clip(sl, 0, None)), cmap="magma", aspect="auto")
                    ax.set_title(where, fontsize=8); ax.set_xticks([]); ax.set_yticks([])
                fig.colorbar(im, ax=axes.tolist(), label="log10(1 + counts)", shrink=0.85)
                plates.append(Plate(key="bcdi_data", title="Measured diffraction",
                                    subtitle=f"{name} {list(arr.shape)} · planes through the maximum",
                                    png_b64=_png(fig)))
                break

    st = summ.get("starts")
    if st:
        # independent starts: one figure set for the best start, plus their agreement
        rows = st["starts"]
        fig, ax = plt.subplots(1, 2, figsize=(10.0, 3.0))
        x = np.arange(len(rows))
        ax[0].bar(x, [r_["chi"] for r_ in rows], color=TEAL)
        ax[0].set_xticks(x, [r_["start"] for r_ in rows], fontsize=7)
        ax[0].set_ylabel("chi"); ax[0].set_xlabel("start")
        dd = [r_.get("dice") if r_.get("dice") is not None else 1.0 for r_ in rows]
        ax[1].bar(x, dd, color=[COPPER if r_.get("twin") else TEAL for r_ in rows])
        ax[1].axhline(st["agree_threshold_dice"], color=MUTED, ls="--", lw=1)
        ax[1].set_ylim(0, 1); ax[1].set_xticks(x, [r_["start"] for r_ in rows], fontsize=7)
        ax[1].set_ylabel("overlap with best (Dice)"); ax[1].set_xlabel("start")
        plates.append(Plate(key="bcdi_starts", title="Independent starts",
                            subtitle=(f"{st['agree_with_best']} of {st['compared']} give the best start's "
                                      f"object (start {st['best_start']}); copper = matched as the twin"),
                            png_b64=_png(fig)))
        tiles.append(Tile("Starts agreeing", f"{st['agree_with_best']}/{st['compared']}",
                          f"Dice ≥ {st['agree_threshold_dice']}, twin allowed"))
        keep = {st["best_dir"]}
        summ = dict(summ, results=[r_ for r_ in summ.get("results", [])
                                   if not Path(r_["results_dir"]).name.isdigit() or r_["results_dir"] in keep])

    for r in summ.get("results", []):
        d = Path(r["results_dir"])
        rel = d.relative_to(run).as_posix() if d.is_relative_to(run) else d.name
        for f in r["findings"]:
            finds.append(Finding(title=f"{rel}: {f['title']}", body=f["body"],
                                 severity=f["severity"], tag="bcdi"))

        # 2. error curve
        err = B.read_floats(d / "errors.txt")
        err = err[np.isfinite(err) & (err > 0) & (err < 1e6)]
        if err.size:
            fig, ax = plt.subplots(figsize=(6.8, 3.0))
            ax.semilogy(err, lw=0.9, color=TEAL, label="error")
            ax.axhline(err.min(), color=COPPER, lw=0.8, label=f"minimum {err.min():.3g}")
            if r.get("error_tail_median"):
                ax.axhline(r["error_tail_median"], color=MUTED, lw=0.8, ls="--",
                           label=f"tail median {r['error_tail_median']:.3g}")
            ax.set_xlabel("iteration"); ax.set_ylabel("error")
            ax.legend(frameon=False, fontsize=7); _despine(ax)
            plates.append(Plate(key=f"bcdi_err_{rel}", title="Reconstruction error",
                                subtitle=f"{rel}/errors.txt" + (" · best GA seed" if r.get("ga_seeds") else ""),
                                png_b64=_png(fig)))

        # 3. GA seeds
        rk = d / "ranks.txt"
        if rk.is_file():
            try:
                seeds = B.read_ranks(rk)
            except Exception:
                seeds = []
            chis = [(s.get("seed") or s.get("name") or f"seed {i}", (s.get("metrics") or {}).get("chi") or [])
                    for i, s in enumerate(seeds)]
            chis = [(n, v) for n, v in chis if len(v) > 1]
            if chis:
                fig, ax = plt.subplots(figsize=(5.2, 2.8))
                for n, v in chis:
                    ax.plot(range(len(v)), v, "o-", lw=0.9, ms=3, label=str(n))
                ax.set_xlabel("GA generation"); ax.set_ylabel("chi")
                ax.set_xticks(range(max(len(v) for _, v in chis)))
                ax.legend(frameon=False, fontsize=7); _despine(ax)
                plates.append(Plate(key=f"bcdi_ga_{rel}", title="Genetic-algorithm seeds",
                                    subtitle=f"{rel}/ranks.txt · chi of each seed per generation",
                                    png_b64=_png(fig)))

        # 4. the object, cropped to the crystal
        rows = []
        try:
            if (d / "image.npy").is_file():
                img = np.asarray(np.load(d / "image.npy"))
                amp = np.abs(img)
                sup = amp > 0.1 * float(amp.max())
                ph = np.angle(img)
                ph = np.where(sup, ph - np.median(ph[sup]), np.nan)
                rows = [(amp, "amplitude", "cividis", False), (ph, "phase (rad)", "RdBu_r", True)]
                src = "image.npy"
            elif (d / "shared_density.npy").is_file():
                rho = np.asarray(np.load(d / "shared_density.npy"), float)
                sup = rho > 0.1 * float(rho.max())
                rows = [(rho, "density", "cividis", False)]
                for i in (1, 2, 3):
                    f = d / f"shared_u{i}.npy"
                    if f.is_file():
                        u = np.asarray(np.load(f), float)
                        rows.append((np.where(sup, u - np.median(u[sup]), np.nan), f"u{i}", "RdBu_r", True))
                src = "shared_density, shared_u1–3.npy"
        except Exception:
            rows = []
        if rows and rows[0][0].ndim == 3:
            box = _crop_box(sup)
            sub = sup[box]
            com = [int(round(x)) for x in np.argwhere(sub).mean(0)] if sub.any() else [n // 2 for n in sub.shape]
            fig, axes = plt.subplots(len(rows), 3, figsize=(9.6, 2.9 * len(rows)), squeeze=False)
            for ri, (vol, lab, cmap, sym) in enumerate(rows):
                v = vol[box]
                lim = float(np.nanpercentile(np.abs(v), 99)) if sym else None
                for j, (sl, axl, where) in enumerate(_planes_through(v, com)):
                    ax = axes[ri, j]
                    im = ax.imshow(sl.T, cmap=cmap, origin="lower",
                                   vmin=-lim if sym else 0, vmax=lim if sym else None)
                    ax.set_xticks([]); ax.set_yticks([]); ax.set_frame_on(False)
                    if ri == 0:
                        ax.set_title(where, fontsize=8)
                fig.colorbar(im, ax=axes[ri].tolist(), label=lab, shrink=0.85)
            plates.append(Plate(
                key=f"bcdi_obj_{rel}", title="Reconstructed crystal",
                subtitle=f"{rel}/{src} · cropped to the support (10 % of max) plus 4 voxels; "
                         f"planes through its centre of mass; voxels, array axes as written"
                         + ("; phase and u relative to their median inside the crystal" if len(rows) > 1 else ""),
                png_b64=_png(fig)))
            r.setdefault("crystal_box_voxels", [s.stop - s.start for s in box])
            try:
                amp_c = np.asarray(rows[0][0])[box]
                cols = [np.asarray(v)[box] for v, _, _, _ in rows[1:]]
                labs = [lab for _, lab, _, _ in rows[1:]]
                if cols:
                    plates.append(_surface_plate(
                        Plate, plt, _png, amp_c, cols, labs, f"bcdi_3d_{rel}",
                        "Crystal surface, 3D",
                        f"{rel} · isosurface at 30 % of the maximum {rows[0][1]} after a 1-voxel "
                        "Gaussian smooth, coloured by " + ", ".join(labs) + " at the surface; "
                        "right: the same view cut at the centre to show the interior "
                        "(ParaView's Contour + colour-by, drawn offline)"))
            except Exception as e:  # noqa: BLE001
                finds.append(Finding(title="3D surface not drawn", body=f"{type(e).__name__}: {e}",
                                     severity="warn", tag="bcdi"))

        # 5. multi-peak weights, labelled by hkl
        pw = d / "peak_weights.txt"
        if pw.is_file():
            w = np.atleast_2d(B.read_floats(pw))
            if w.ndim == 2 and w.shape[0] > 1:
                fig, ax = plt.subplots(figsize=(6.4, 3.0))
                for k in range(w.shape[1]):
                    lab = _hkl_label(ctx["hkls"][k]) if k < len(ctx["hkls"]) else f"peak {k}"
                    if k < len(ctx["scans"]):
                        lab += f"  scan {ctx['scans'][k]}"
                    ax.plot(w[:, k], lw=0.9, label=lab)
                ax.set_xlabel("weight update"); ax.set_ylabel("weight"); ax.set_ylim(0, 1.05)
                ax.legend(frameon=False, fontsize=7); _despine(ax)
                plates.append(Plate(key=f"bcdi_w_{rel}", title="Peak weights",
                                    subtitle=f"{rel}/peak_weights.txt · a falling weight is a "
                                             "reflection the coupled fit stopped trusting",
                                    png_b64=_png(fig)))

        m = r.get("metrics") or {}
        if "chi" in m:
            tiles.append(Tile("chi (final)", f"{m['chi']:.4f}", rel))
        if r.get("error_tail_median"):
            tiles.append(Tile("error, tail median", f"{r['error_tail_median']:.4f}",
                              f"last {max(10, int(r.get('iterations', 0)) // 5)} iterations"))
        if "area" in m:
            tiles.append(Tile("support area", f"{m['area']:,.0f}", "voxels"))
        if r.get("crystal_box_voxels"):
            tiles.append(Tile("crystal box", " × ".join(str(x) for x in r["crystal_box_voxels"]),
                              f"of {' × '.join(str(x) for x in r.get('array_shape', []))}"))
        if r.get("ga_seeds"):
            tiles.append(Tile("GA seeds", str(r["ga_seeds"]), "ranks.txt"))
        if r.get("peak_weights_final"):
            tiles.append(Tile("peaks", str(len(r["peak_weights_final"])),
                              f"min weight {min(r['peak_weights_final']):.2f}"))
    title = f"BCDI · {ctx['experiment']}"
    sub = " · ".join(v for k, v in ctx["pairs"] if k in ("Beamline", "Detector", "Energy"))
    return plates, finds, tiles, {
        "verdict_note": f"{len(dirs)} cohere reconstruction(s)"
                        + (f", {len(ctx['hkls'])} peaks" if ctx["multipeak"] else ""),
        "title": title, "subtitle": sub, "header_pairs": ctx["pairs"],
        "appendix": _bcdi_recipe(run, dirs)}


def bcdi_fringe_plates(run_dir: str):
    """``bcdi_fringes*.json`` from estimate_bcdi_fringes: the two detector
    profiles with their significant minima, and the rocking curve."""
    import json
    import apexa_bcdi as B
    run = Path(run_dir)
    files = sorted(run.glob("bcdi_fringes*.json")) if run.is_dir() else []
    if not files:
        return None
    Finding, Plate, Tile, plt_, _png, TEAL, COPPER, MUTED = _report()
    plt = plt_()
    plates, finds, tiles = [], [], []
    for fp in files:
        try:
            r = json.loads(fp.read_text())
        except Exception:
            continue
        tag = fp.stem
        for f in B.fringe_findings(r):
            finds.append(Finding(title=f"{tag}: {f['title']}", body=f["body"],
                                 severity=f["severity"], tag="bcdi"))
        fig, axes = plt.subplots(1, 3, figsize=(11.0, 3.2))
        for ax, key in zip(axes[:2], ("along_x", "along_y")):
            fm = r.get(key) or {}
            prof = np.array([np.nan if v is None else v for v in fm.get("profile", [])], float)
            if prof.size:
                x0 = fm.get("profile_start_px", 0)
                xs = np.arange(prof.size) + x0
                ax.semilogy(xs, np.clip(prof, 0.5, None), lw=0.9, color=TEAL)
                mins = [m for m in fm.get("minima_px", []) if 0 <= m < prof.size]
                ax.plot(np.array(mins) + x0, np.clip(prof[mins], 0.5, None), "v", color=COPPER, ms=4)
                per = fm.get("period_px")
                ax.set_title(f"{fm.get('direction', key)}: "
                             + (f"{per:.1f} px/fringe" if per else fm.get("status", "")), fontsize=8)
            ax.set_xlabel("pixel"); ax.set_ylabel("summed counts"); _despine(ax)
        rk = r.get("rocking") or {}
        if rk.get("counts"):
            ax = axes[2]
            ax.plot(rk["axis"], rk["counts"], ".-", lw=0.8, ms=3, color=TEAL)
            ax.set_xlabel("ω (deg)" if rk.get("axis_unit") == "deg" else "frame")
            ax.set_ylabel("peak ROI counts")
            if rk.get("fwhm"):
                ax.set_title(f"rocking FWHM {rk['fwhm']:.4g}", fontsize=8)
            _despine(ax)
        plates.append(Plate(key=f"bcdi_fringes_{tag}", title="Fringes before phasing",
                            subtitle=f"{fp.name} · band-summed profiles through the peak, "
                                     f"frames {r.get('frames_summed')}; copper = minima "
                                     f"≥ {(r.get('inputs') or {}).get('min_sigma', B._MIN_SIG):g}σ (Poisson)",
                            png_b64=_png(fig)))
        for key, lab in (("along_x", "D along x"), ("along_y", "D along y")):
            fm = r.get(key) or {}
            if "size_um" in fm:
                tiles.append(Tile(lab, f"{fm['size_um']:.2f} µm", f"{fm['period_px']:.1f} px/fringe"))
            elif fm.get("status"):
                tiles.append(Tile(lab, "—", fm["status"].replace("_", " ")))
        if "size_um" in rk:
            tiles.append(Tile("D rocking", f"{rk['size_um']:.2f} µm", "rocking fringes"))
        elif "size_from_fwhm_um_lower_bound" in rk:
            tiles.append(Tile("D rocking ≥", f"{rk['size_from_fwhm_um_lower_bound']:.2f} µm", "from FWHM"))
        if "max_phaseable_size_um" in r:
            tiles.append(Tile("max phaseable", f"{r['max_phaseable_size_um']:.2f} µm", "λL/2p"))
    if not plates:
        return None
    return plates, finds, tiles, {"verdict_note": "fringe sizing before phasing"}


def spot_validation_plates(run_dir: str):
    """``spot_count_validation.json`` (validate_spot_counts), in the folder or up to
    two levels down (``fileNNN/spot_validation/``): the fitted angular-acceptance bracket per ring against beam height.
    Acceptance is an instrument property — a fit that moves with beam size is a
    model problem, not a measurement."""
    import json
    run = Path(run_dir)
    if not run.is_dir():
        return None
    files = sorted(set(run.glob("spot_count_validation.json")) | set(run.glob("*/spot_count_validation.json"))
                   | set(run.glob("*/*/spot_count_validation.json")))
    if not files:
        return None
    Finding, Plate, Tile, plt_, _png, TEAL, COPPER, MUTED = _report()
    pts = []          # (label, beam_v, beam_h, hkl, lo, hi, centre_fit, measured, hidden)
    for fp in files:
        try:
            v = json.loads(fp.read_text())
            job = json.loads((fp.parent / "forward_job.json").read_text())
        except Exception:
            continue
        bh, bv = float(job["beam"]["h_um"]), float(job["beam"]["v_um"])
        rel = fp.parent.relative_to(run).parts
        label = rel[0] if rel else run.name
        for r in v.get("rings", []):
            br = r.get("acceptance_bracket_deg")
            meas = (r.get("measured") or {}).get("runs")
            pts.append((label, bv, bh, tuple(r["hkl"]), br[0] if br else None, br[1] if br else None,
                        r.get("acceptance_fit_deg"), meas, bool(r.get("hidden_overlap"))))
    if not pts:
        return None
    plt = plt_()
    rings = sorted({p[3] for p in pts}, key=lambda h: sum(x * x for x in h))
    colors = [TEAL, COPPER, "#6b5b95", "#88b04b", MUTED, "#d65076"]
    fig, ax = plt.subplots(figsize=(6.8, 3.6))
    for k, h in enumerate(rings):
        sel = sorted([p for p in pts if p[3] == h and p[4] is not None], key=lambda p: p[1])
        if not sel:
            continue
        x = np.array([p[1] for p in sel]) * (1 + 0.03 * (k - len(rings) / 2))
        lo = np.array([p[4] for p in sel]); hi = np.array([p[5] for p in sel])
        c = colors[k % len(colors)]
        ax.vlines(x, lo, hi, color=c, lw=2.2, alpha=0.6)
        cf = [(xx, p[6]) for xx, p in zip(x, sel) if p[6] is not None]
        if cf:
            ax.plot([a for a, _ in cf], [b for _, b in cf], "o-", color=c, ms=4, lw=0.8,
                    label="".join(map(str, h)))
    ax.set_xlabel("beam height (µm)"); ax.set_ylabel("fitted acceptance (deg)")
    ax.legend(frameon=False, fontsize=7, title="ring", title_fontsize=7); _despine(ax)
    plates = [Plate(key="spot_validation_acceptance", title="Angular acceptance against beam size",
                    subtitle="bar = bracket between grains touching the beam and grains centred in it; "
                             "dot = centred-only fit. A flat answer means the model holds.",
                    png_b64=_png(fig))]
    finds, tiles = [], []
    brs = [(p[4], p[5]) for p in pts if p[4] is not None]
    if brs:
        lo, hi = max(b[0] for b in brs), min(b[1] for b in brs)
        if lo <= hi:
            finds.append(Finding(title=f"One acceptance fits every ring and beam: {lo:.2f}–{hi:.2f}°",
                                 body="Every fitted bracket contains this interval, so the grain map, "
                                      "the forward model and the spot counts agree within illumination "
                                      "uncertainty. Pass a value in it as acceptance_deg to the classifier.",
                                 severity="solid", tag="validation"))
            tiles.append(Tile("acceptance", f"{lo:.2f}–{hi:.2f}°", "consistent with all rings"))
        else:
            finds.append(Finding(title="No single acceptance fits every ring and beam",
                                 body=f"The brackets do not overlap (tightest {hi:.2f}° < {lo:.2f}°). "
                                      "Check the beam position on the grain map and the beam size first.",
                                 severity="warn", tag="validation"))
    cfit = [(p[1], p[6]) for p in pts if p[6] is not None]
    hs = sorted({b for b, _ in cfit})
    if len(hs) >= 3:
        small = np.median([a for b, a in cfit if b == hs[0]])
        large = np.median([a for b, a in cfit if b == hs[-1]])
        if large > 0 and small / large > 2:
            finds.append(Finding(
                title="Centred-only fit grows as the beam shrinks",
                body=f"Median centred-only acceptance {large:.2f}° at {hs[-1]:g} µm vs {small:.2f}° at "
                     f"{hs[0]:g} µm. Acceptance does not depend on beam size: grains cut by the beam "
                     "edge diffract but are not counted. Read the bracket, not the dot.",
                severity="warn", tag="validation"))
    hid = sorted({(p[0], "".join(map(str, p[3]))) for p in pts if p[8]})
    if hid:
        finds.append(Finding(
            title=f"Hidden overlap on {len(hid)} file-ring(s)",
            body="Fewer measured spots than the grain map gives even at zero acceptance: the classifier "
                 "merged overlapping spots and still called the ring resolved. "
                 + ", ".join(f"{a} ring {b}" for a, b in hid[:12]),
            severity="warn", tag="validation"))
    tiles.append(Tile("validations", str(len(files)), "spot_count_validation.json"))
    return plates, finds, tiles, {"verdict_note": "classifier vs forward-modelled grain map"}


PROVIDERS = (ff_plates, pf_plates, tomo_plates, pdf_plates, series_plates, bcdi_plates,
             bcdi_fringe_plates, spot_validation_plates)
