"""NF-HEDM reconstruction report built to MIDAS's own definition of one.

Source of truth: knowledge_base/capsules/nf-hedm/phase-5-read-report.md (§9, §12)
and the nf-hedm SKILL.md. At 1-ID (Dec 2026) the agent improvised NF reports from
the consolidated H5: it found "no confidence map", never drew the orientation map,
and grouped voxels by /voxels/orientation_id and counted /grains -- both of which
§9c documents as mislabelled. This module reads the files §9b says hold the maps:

    <MicFileText>.map         4-double header [xSize, ySize, minX, minY], then 7
                              planes of xSize*ySize: Confidence, Eul1, Eul2, Eul3
                              (Bunge ZXZ, radians), OrientationRowNr, PhaseNr,
                              distance; unassigned = -15 (parse_mic.py:286-326);
                              pixel index = y * xSize + x (parse_mic.py:229)
    .map.kam / .map.grainId   4-double header + 1 plane (radians / 1-based label)

and adds the test the skill says separates a real orientation field from a
plateau: misorientation between spatial neighbours versus random pairs.
Used by apexa_report.build_report as a plate provider (generate_run_report);
figures are inline base64 PNG, so reports stay self-contained and offline.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

UNASSIGNED = -15.0


# ── readers ────────────────────────────────────────────────────────────────

def read_map(path: Path) -> Dict[str, Any]:
    raw = np.fromfile(str(path), dtype="<f8")
    if raw.size < 4:
        raise ValueError(f"{path} is too short to be a .map file")
    nx, ny = int(raw[0]), int(raw[1])
    n = nx * ny
    planes = raw[4:4 + 7 * n]
    if planes.size != 7 * n:
        raise ValueError(f"{path}: expected 7 planes of {nx}x{ny}, got {planes.size} values")
    p = planes.reshape(7, ny, nx)
    conf = p[0]
    valid = conf != UNASSIGNED
    return {"nx": nx, "ny": ny, "min_x": float(raw[2]), "min_y": float(raw[3]),
            "confidence": np.where(valid, conf, np.nan),
            "euler": np.stack([np.where(valid, p[i], np.nan) for i in (1, 2, 3)]),
            "valid": valid}


def read_single_plane(path: Path, nx: int, ny: int) -> Optional[np.ndarray]:
    try:
        raw = np.fromfile(str(path), dtype="<f8")
    except OSError:
        return None
    if raw.size != 4 + nx * ny:
        return None
    return raw[4:].reshape(ny, nx)


def read_params(path: Optional[Path]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    if not path:
        return out
    try:
        for line in Path(path).read_text(errors="replace").splitlines():
            tok = line.split("#", 1)[0].replace(";", " ").split()
            if tok:
                out.setdefault(tok[0], []).append(" ".join(tok[1:]))
    except OSError:
        pass
    return out


# ── orientation maths ──────────────────────────────────────────────────────

def euler_to_quat(e: np.ndarray) -> np.ndarray:
    """Bunge ZXZ (phi1, Phi, phi2) radians, shape (N,3) -> unit quaternions (N,4) w,x,y,z."""
    p1, P, p2 = e[:, 0], e[:, 1], e[:, 2]
    c, s = np.cos(P / 2), np.sin(P / 2)
    w = c * np.cos((p1 + p2) / 2)
    x = s * np.cos((p1 - p2) / 2)
    y = s * np.sin((p1 - p2) / 2)
    z = c * np.sin((p1 + p2) / 2)
    q = np.stack([w, x, y, z], axis=1)
    return q / np.linalg.norm(q, axis=1, keepdims=True)


def _qmul(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    aw, ax, ay, az = np.moveaxis(a, -1, 0)
    bw, bx, by, bz = np.moveaxis(b, -1, 0)
    return np.stack([aw * bw - ax * bx - ay * by - az * bz,
                     aw * bx + ax * bw + ay * bz - az * by,
                     aw * by - ax * bz + ay * bw + az * bx,
                     aw * bz + ax * by - ay * bx + az * bw], axis=-1)


def _axis_angle_q(axis, ang) -> List[float]:
    a = np.asarray(axis, float)
    a = a / np.linalg.norm(a)
    return [math.cos(ang / 2), *(math.sin(ang / 2) * a)]


def symmetry_quats(space_group: int) -> Tuple[Optional[np.ndarray], str]:
    """Proper rotations of the Laue class: cubic (24) for SG 195-230, hexagonal (12)
    for SG 168-194. Others are not handled here (returned as None)."""
    if 195 <= space_group <= 230:
        ops = [[1, 0, 0, 0]]
        for ax in ([1, 0, 0], [0, 1, 0], [0, 0, 1]):
            for k in (1, 2, 3):
                ops.append(_axis_angle_q(ax, k * math.pi / 2))
        for ax in ([1, 1, 1], [-1, 1, 1], [1, -1, 1], [1, 1, -1]):
            for k in (1, 2):
                ops.append(_axis_angle_q(ax, k * 2 * math.pi / 3))
        for ax in ([1, 1, 0], [1, -1, 0], [1, 0, 1], [1, 0, -1], [0, 1, 1], [0, 1, -1]):
            ops.append(_axis_angle_q(ax, math.pi))
        return np.array(ops), "cubic (m-3m), 24 operators"
    if 168 <= space_group <= 194:
        ops = [_axis_angle_q([0, 0, 1], k * math.pi / 3) for k in range(6)]
        for k in range(6):
            ang = k * math.pi / 6
            ops.append(_axis_angle_q([math.cos(ang), math.sin(ang), 0], math.pi))
        return np.array(ops), "hexagonal (6/mmm), 12 operators"
    return None, f"space group {space_group}: symmetry not handled by this report"


def misorientation_deg(q1: np.ndarray, q2: np.ndarray, sym: np.ndarray) -> np.ndarray:
    """Smallest rotation angle between orientation pairs, crystal symmetry applied."""
    dq = _qmul(q1 * np.array([1, -1, -1, -1]), q2)            # q1^-1 q2
    w = np.abs(_qmul(dq[:, None, :], sym[None, :, :])[..., 0])
    return np.degrees(2 * np.arccos(np.clip(w.max(axis=1), 0, 1)))


def neighbour_vs_random(euler: np.ndarray, valid: np.ndarray, sym: np.ndarray,
                        n: int = 4000, seed: int = 0) -> Dict[str, float]:
    """The skill's plateau test: a real field has small neighbour misorientations and
    large random ones; a plateau looks similar for both."""
    rng = np.random.default_rng(seed)
    ny, nx = valid.shape
    q = np.full((ny, nx, 4), np.nan)
    flat = euler.reshape(3, -1).T
    ok = valid.reshape(-1)
    q.reshape(-1, 4)[ok] = euler_to_quat(flat[ok])
    right = valid[:, :-1] & valid[:, 1:]
    down = valid[:-1, :] & valid[1:, :]
    pairs = [(q[:, :-1][right], q[:, 1:][right]), (q[:-1, :][down], q[1:, :][down])]
    a = np.concatenate([p[0] for p in pairs])
    b = np.concatenate([p[1] for p in pairs])
    if len(a) == 0:
        return {}
    pick = rng.choice(len(a), size=min(n, len(a)), replace=False)
    nb = misorientation_deg(a[pick], b[pick], sym)
    allq = q.reshape(-1, 4)[ok]
    i, j = rng.integers(0, len(allq), size=(2, min(n, len(allq) * 4)))
    keep = i != j
    rd = misorientation_deg(allq[i[keep]], allq[j[keep]], sym)
    return {"neighbour_median_deg": float(np.median(nb)),
            "neighbour_frac_below_5deg": float((nb < 5).mean()),
            "random_median_deg": float(np.median(rd)),
            "random_frac_below_5deg": float((rd < 5).mean()),
            "n_neighbour_pairs": int(len(nb)), "n_random_pairs": int(len(rd)),
            "_nb": nb, "_rd": rd}


def orientation_rgb(euler: np.ndarray, valid: np.ndarray, space_group: int) -> Tuple[np.ndarray, str]:
    """IPF-Z colours via midas_plotting when it is installed; otherwise Euler-angle
    RGB, labelled as such (it is not an IPF and depends on the symmetry choice)."""
    ny, nx = valid.shape
    rgb = np.ones((ny, nx, 3))
    flat = euler.reshape(3, -1).T
    ok = valid.reshape(-1)
    try:
        from midas_plotting.ipf import ipf_rgb_from_matrix  # type: ignore
        q = euler_to_quat(flat[ok])
        w, x, y, z = q.T
        om = np.stack([1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y),
                       2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x),
                       2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
                      axis=1).reshape(-1, 3, 3)
        cols = np.asarray(ipf_rgb_from_matrix(om, space_group), float).reshape(-1, 3)
        rgb.reshape(-1, 3)[ok] = np.clip(cols, 0, 1)
        return rgb, "IPF-Z colouring (midas_plotting)"
    except Exception:
        e = flat[ok]
        rgb.reshape(-1, 3)[ok] = np.clip(np.stack([e[:, 0] / (2 * math.pi), e[:, 1] / math.pi,
                                                   e[:, 2] / (2 * math.pi)], 1) % 1.0, 0, 1)
        return rgb, ("Euler-angle RGB (phi1, Phi, phi2), NOT an IPF: midas_plotting is not "
                     "installed in this interpreter. Similar colours mean similar Euler "
                     "angles, not necessarily similar orientations.")


# ── plate provider for apexa_report.build_report ───────────────────────────

def find_map(path: Path) -> Optional[Path]:
    """The NF text-mic map in a layer folder or a run folder's LayerNr_* subfolders."""
    path = Path(path)
    for d in [path, *sorted(path.glob("LayerNr_*"))]:
        maps = sorted(p for p in d.glob("*.mic.map") if p.is_file())
        if maps:
            return maps[0]
    return None


def _pick_params(layer_dir: Path) -> Optional[Path]:
    for pat in ("params_refined.txt", "Parameters*.txt", "*.txt"):
        for d in (layer_dir, layer_dir.parent):
            for c in sorted(d.glob(pat)):
                if c.is_file() and "Grains" not in c.name and c.stat().st_size < 200_000:
                    try:
                        if "Lsd" in c.read_text(errors="replace"):
                            return c
                    except OSError:
                        pass
    return None


def _first(params, key, cast=float, default=None):
    try:
        return cast(params[key][0].split()[0])
    except (KeyError, IndexError, ValueError):
        return default


def _raw_snapshots(params, _png, plt, Plate) -> List[Any]:
    """One raw frame per distance, log-scaled, beam centre marked. Snapshot only:
    the handbook inspects frames on the temporal-median + LoG path (hard rule 4)."""
    out = []
    ddir = (params.get("DataDirectory") or [""])[0].strip()
    stem = (params.get("OrigFileName") or [""])[0].strip()
    ext = (params.get("extOrig") or ["tif"])[0].strip().lstrip(".")
    start = _first(params, "RawStartNr", int, _first(params, "StartNr", int))
    per = _first(params, "NrFilesPerDistance", int)
    nd = _first(params, "nDistances", int, 1) or 1
    npx = _first(params, "NrPixels", int, 2048) or 2048
    bcs = [b.split() for b in params.get("BC", [])]
    if not (ddir and stem and start is not None):
        return out
    try:
        import tifffile
    except Exception:
        return out
    for d in range(nd):
        nr = start + d * (per or 0)
        f = Path(ddir) / f"{stem}_{nr:06d}.{ext}"
        if not f.is_file():
            continue
        try:
            img = np.asarray(tifffile.imread(str(f)), dtype=float)
        except Exception:
            continue
        fig, ax = plt.subplots(figsize=(5.2, 4.6))
        ax.imshow(np.log10(np.clip(img, 1, None)), cmap="gray", origin="upper",
                  vmax=np.log10(max(2.0, np.percentile(img, 99.9))))
        note = ""
        if d < len(bcs) and len(bcs[d]) >= 2:
            try:
                ybc, zbc = float(bcs[d][0]), float(bcs[d][1])
                ax.plot([npx - 1 - ybc], [npx - 1 - zbc], "r+", ms=14, mew=2)
                note = f" Red cross: BC ({ybc:g}, {zbc:g}) mapped with col = {npx-1} − ybc, row = {npx-1} − zbc."
            except ValueError:
                pass
        ax.set_title(f.name, fontsize=8)
        out.append(Plate(key=f"nf_raw_d{d}", title=f"Raw frame, distance {d}",
                         subtitle=(f"Single frame {nr} on a log scale.{note} A snapshot only: "
                                   "the handbook inspects frames as temporal-median + LoG, "
                                   "never as a max projection (hard rule 4)."),
                         png_b64=_png(fig)))
    return out


def nf_plates(run_dir: str, min_confidence: float = 0.5):
    """Plates, findings and tiles for an NF reconstruction folder, or None when the
    folder holds no .mic.map. Built to MIDAS nf-hedm phase-5 §9/§12."""
    from apexa_report import Plate, Finding, Tile, _png, _mpl
    mp = find_map(Path(run_dir))
    if mp is None:
        return None
    plt = _mpl()
    ld = mp.parent
    m = read_map(mp)
    pfile = _pick_params(ld)
    params = read_params(pfile)
    sg = _first(params, "SpaceGroup", int, 0) or 0
    conf, valid = m["confidence"], m["valid"]
    extent = [m["min_x"], m["min_x"] + m["nx"], m["min_y"], m["min_y"] + m["ny"]]
    kam = read_single_plane(Path(str(mp) + ".kam"), m["nx"], m["ny"])
    gid = read_single_plane(Path(str(mp) + ".grainId"), m["nx"], m["ny"])
    plates: List[Any] = list(_raw_snapshots(params, _png, plt, Plate))
    findings: List[Any] = []

    def _map_plate(key, title, data, sub, **kw):
        fig, ax = plt.subplots(figsize=(5.2, 4.6))
        im = ax.imshow(data, origin="lower", extent=extent, **kw)
        ax.set_xlabel("X (µm)"); ax.set_ylabel("Y (µm)")
        if data.ndim == 2 and "cmap" in kw and kw.get("cmap") != "tab20":
            fig.colorbar(im, ax=ax)
        plates.append(Plate(key=key, title=title, subtitle=sub, png_b64=_png(fig)))

    cv = conf[valid]
    _map_plate("nf_confidence", "Confidence map", conf,
               "Plane 0 of the .map file (FracOverlap per pixel).", cmap="cividis", vmin=0, vmax=1)
    good = valid & (np.nan_to_num(conf) >= min_confidence)
    rgb, rgb_note = orientation_rgb(m["euler"], valid, sg)
    shown = rgb.copy()
    shown[~good] = 0.85 * shown[~good] + 0.15
    shown[~valid] = 1.0
    _map_plate("nf_orientation", "Orientation map", shown,
               f"{rgb_note} Pixels below confidence {min_confidence:g} are faded.")
    n_lab = 0
    if gid is not None:
        g = np.where(gid > 0, gid, np.nan)
        n_lab = int(np.nanmax(g)) if np.isfinite(g).any() else 0
        _map_plate("nf_grains", "Grain map", g,
                   f".map.grainId, the only real grain segmentation in the output set (§9b): "
                   f"{n_lab} labels including fragments.", cmap="tab20", interpolation="nearest")
    if kam is not None:
        k = np.where(valid, np.degrees(kam), np.nan)
        _map_plate("nf_kam", "Kernel average misorientation (deg)", k, ".map.kam, radians converted.",
                   cmap="viridis", vmax=np.nanpercentile(k, 98) if np.isfinite(k).any() else 1)
    fig, ax = plt.subplots(figsize=(5.2, 3.2))
    ax.hist(cv[np.isfinite(cv)], bins=40, range=(0, 1), color="#3b6e8f")
    ax.set_xlabel("Confidence"); ax.set_ylabel("Pixels")
    plates.append(Plate(key="nf_conf_hist", title="Confidence distribution",
                        subtitle="All assigned pixels.", png_b64=_png(fig)))

    sym, sym_note = symmetry_quats(sg)
    nbr: Dict[str, Any] = {}
    if sym is not None and good.sum() > 10:
        nbr = neighbour_vs_random(m["euler"], good, sym)
    if nbr:
        fig, ax = plt.subplots(figsize=(5.2, 3.2))
        bins = np.linspace(0, 65, 66)
        ax.hist(nbr.pop("_rd"), bins=bins, alpha=0.6, label="random pairs", color="#b0703a")
        ax.hist(nbr.pop("_nb"), bins=bins, alpha=0.75, label="spatial neighbours", color="#2f6f6f")
        ax.set_xlabel("Misorientation (deg)"); ax.set_ylabel("Pairs"); ax.legend()
        plates.append(Plate(key="nf_plateau", title="Neighbour vs random misorientation",
                            subtitle=f"Plateau test from the MIDAS nf-hedm skill ({sym_note}; "
                                     f"pixels with confidence ≥ {min_confidence:g}).",
                            png_b64=_png(fig)))
        gap = nbr["neighbour_frac_below_5deg"] - nbr["random_frac_below_5deg"]
        real = nbr["neighbour_median_deg"] < 5 and gap >= 0.3
        # Count grains, not fragments: labels holding at least 1% of the assigned pixels.
        n_major = 0
        if gid is not None and valid.sum():
            labs, cnt = np.unique(gid[(gid > 0) & valid], return_counts=True)
            n_major = int((cnt >= 0.01 * valid.sum()).sum())
        few = 0 < n_major < 5
        findings.append(Finding(
            title="Orientation field " + ("looks real" if real else "may be a plateau"),
            body=(f"Neighbour pairs: median {nbr['neighbour_median_deg']:.2f}°, "
                  f"{100*nbr['neighbour_frac_below_5deg']:.0f}% under 5°. Random pairs: median "
                  f"{nbr['random_median_deg']:.2f}°, {100*nbr['random_frac_below_5deg']:.0f}% under 5°."
                  + (f" Only {n_major} grain(s) hold ≥1% of the map: random pairs often fall inside one grain, "
                     "so this test separates little on a few-grain sample such as a calibrant "
                     "crystal." if few else "")),
            severity="solid" if real else "warn", tag="nf"))
    else:
        findings.append(Finding(title="Plateau test not run", body=sym_note, severity="warn", tag="nf"))

    thr = ("BlanketSigma " + params["BlanketSigma"][0]) if "BlanketSigma" in params else (
        ("BlanketSubtraction " + params["BlanketSubtraction"][0] + " (ADU, not σ)")
        if "BlanketSubtraction" in params else "not found")
    findings.append(Finding(
        title="What this report did and did not check (MIDAS §12c)",
        body=("Measured here: the maps and the neighbour-vs-random test. Read from the "
              f"parameter file ({pfile.name if pfile else 'none found'}): threshold {thr}. "
              "Not checked by this report, so confirm and record them: the §1 install gate, the "
              "ω sign, the per-scan scan definition (§3d), the five §6g geometry gates, accepting "
              "the calibration on something other than confidence (hard rule 14), and bucketing "
              "every number per §12b. Maps come from the .map files: §9c documents "
              "voxels/orientation_id, up_down, orientation_row_nr, tri_edge_size and /grains in "
              "the consolidated H5 as mislabelled."),
        severity="roadmap", tag="nf"))
    tiles = [Tile("Pixels assigned", f"{int(valid.sum()):,}"),
             Tile("Max confidence", f"{np.nanmax(cv):.3f}" if cv.size else "—"),
             Tile("Pixels ≥ 0.7", f"{int((cv >= 0.7).sum()):,}"),
             Tile("Grain labels", str(n_lab) if gid is not None else "—")]
    meta = {"verdict_note": ("reconstruction maps drawn; the checks listed under "
                             "'did and did not check' are still open"),
            "map_file": str(mp), "param_file": str(pfile) if pfile else "",
            "neighbour_vs_random": nbr, "space_group": sg}
    return plates, findings, tiles, meta
