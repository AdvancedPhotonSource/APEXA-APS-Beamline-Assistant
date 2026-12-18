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


def bcdi_plates(run_dir: str):
    """cohere experiment: ``results_phasing*/`` with metrics.txt or errors.txt
    (single peak: image.npy complex; multi-peak: shared_density + shared_u1..3)."""
    import apexa_bcdi as B
    dirs = B.results_dirs(run_dir)
    if not dirs:
        return None
    Finding, Plate, Tile, plt_, _png, TEAL, COPPER, MUTED = _report()
    plt = plt_()
    summ = B.summarize_results(run_dir)
    plates, finds, tiles = [], [], []
    run = Path(run_dir)
    for r in summ.get("results", []):
        d = Path(r["results_dir"])
        rel = d.relative_to(run).as_posix() if d.is_relative_to(run) else d.name
        for f in r["findings"]:
            finds.append(Finding(title=f"{rel}: {f['title']}", body=f["body"],
                                 severity=f["severity"], tag="bcdi"))
        err = B.read_floats(d / "errors.txt")
        err = err[np.isfinite(err) & (err > 0) & (err < 1e6)]
        if err.size:
            fig, ax = plt.subplots(figsize=(6.4, 3.0))
            ax.semilogy(err, lw=0.9, color=TEAL)
            ax.axhline(err.min(), color=COPPER, lw=0.8)
            ax.set_xlabel("iteration"); ax.set_ylabel("error"); _despine(ax)
            plates.append(Plate(key=f"bcdi_err_{rel}", title="Reconstruction error",
                                subtitle=f"{rel}/errors.txt · copper = minimum", png_b64=_png(fig)))
        vol = None
        try:
            if (d / "image.npy").is_file():
                img = np.load(d / "image.npy", mmap_mode="r")
                vol = (np.abs(img), np.angle(img), "amplitude", "phase (rad)", "image.npy")
            elif (d / "shared_density.npy").is_file():
                rho = np.load(d / "shared_density.npy", mmap_mode="r")
                us = [np.load(d / f"shared_u{i}.npy", mmap_mode="r")
                      for i in (1, 2, 3) if (d / f"shared_u{i}.npy").is_file()]
                umag = np.sqrt(sum(np.asarray(u, float) ** 2 for u in us)) if us else None
                vol = (np.asarray(rho), umag, "density", "|u|", "shared_density / shared_u*.npy")
        except Exception:
            vol = None
        if vol is not None and getattr(vol[0], "ndim", 0) == 3:
            a, b, la, lb, src = vol
            sup = np.asarray(a) > 0.1 * float(np.max(a))
            fig, axes = plt.subplots(2 if b is not None else 1, 3, figsize=(9.6, 6.2 if b is not None else 3.2))
            axes = np.atleast_2d(axes)
            for j, sl in enumerate(_central_slices(np.asarray(a))):
                im = axes[0, j].imshow(sl, cmap="cividis"); axes[0, j].set_axis_off()
            fig.colorbar(im, ax=axes[0].tolist(), label=la, shrink=0.8)
            if b is not None:
                bb = np.where(sup, np.asarray(b), np.nan)
                for j, sl in enumerate(_central_slices(bb)):
                    im2 = axes[1, j].imshow(sl, cmap="RdBu_r" if "phase" in lb else "viridis")
                    axes[1, j].set_axis_off()
                fig.colorbar(im2, ax=axes[1].tolist(), label=lb + " (inside 10 % of max)", shrink=0.8)
            plates.append(Plate(key=f"bcdi_obj_{rel}", title="Reconstructed object, central slices",
                                subtitle=f"{rel}/{src} · three orthogonal mid-planes",
                                png_b64=_png(fig)))
        pw = d / "peak_weights.txt"
        if pw.is_file():
            w = np.atleast_2d(B.read_floats(pw))
            if w.ndim == 2 and w.shape[0] > 1:
                fig, ax = plt.subplots(figsize=(6.4, 3.0))
                for k in range(w.shape[1]):
                    ax.plot(w[:, k], lw=0.9, label=f"peak {k}")
                ax.set_xlabel("weight update"); ax.set_ylabel("weight")
                ax.legend(frameon=False, fontsize=7); _despine(ax)
                plates.append(Plate(key=f"bcdi_w_{rel}", title="Multi-peak weights",
                                    subtitle=f"{rel}/peak_weights.txt", png_b64=_png(fig)))
        m = r.get("metrics") or {}
        if "chi" in m:
            tiles.append(Tile("chi", f"{m['chi']:.4f}", rel))
        if "area" in m:
            tiles.append(Tile("support area", f"{m['area']:,.0f}", "voxels"))
        if r.get("ga_seeds"):
            tiles.append(Tile("GA seeds", str(r["ga_seeds"]), "ranks.txt"))
    return plates, finds, tiles, {"verdict_note": f"{len(dirs)} cohere reconstruction(s)"}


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
                                     f"≥ {B._MIN_SIG:g}σ (Poisson)",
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
