"""Reciprocal-space map of one grain's BCDI reflections, in the crystal frame.

Each rocking scan is gridded onto Q (|Q| = 1/d, the MIDAS convention) voxel by voxel,
rotated into the grain's crystal frame with the FF orientation, and placed at its
reciprocal-lattice vector: the "star" view the 20-ID team draws in ParaView.

Why it matters before phasing: the intensity around every Bragg peak of a single,
strain-free crystal is the same blob — the Fourier transform of the crystal's shape —
in the same orientation in the crystal frame. A reflection whose blob is doubled
or differently shaped is a second domain, another crystallite in the beam, or
strain, and should not be phased as if it were the crystal alone. The offset of a
blob's centroid from its ideal lattice vector checks the geometry end to end
(detector zero, ω, orientation, lattice) independently of any reconstruction.

Conventions are those of apexa_bcdi.g_crystal (MIDAS lab frame: x along the beam,
z up; g_sample = Rz(ω)ᵀ g_lab; g_crystal = Oᵀ g_sample, O row-major from Grains.csv)
and the MIDAS B matrix (a* along x). Pixels map to the lab with a detector zero
(apexa_bcdi.detector_zero_check), the detector face normal to the beam at
`distance_mm`.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

import apexa_bcdi as B

_TOL_HKL = 0.15          # |B⁻¹Q − hkl| above this is not an indexed reflection
_MIN_CLUSTER_VOX = 27    # a second cluster smaller than 3×3×3 voxels is a noise speck …
_MIN_CLUSTER_REL = 0.005  # … or than 0.5 % of the main blob
_ROCK_EDGE_REL = 0.05    # rocking intensity at the kept window's edge, relative to the peak


def b_matrix(a: float, b: float, c: float, al: float, be: float, ga: float) -> np.ndarray:
    """MIDAS/Busing–Levy B (g_crystal = B·hkl, |g| = 1/d), a* along x."""
    al, be, ga = (math.radians(x) for x in (al, be, ga))
    V = a * b * c * math.sqrt(1 - math.cos(al) ** 2 - math.cos(be) ** 2 - math.cos(ga) ** 2
                              + 2 * math.cos(al) * math.cos(be) * math.cos(ga))
    ast, bst, cst = b * c * math.sin(al) / V, a * c * math.sin(be) / V, a * b * math.sin(ga) / V
    cbs = (math.cos(al) * math.cos(ga) - math.cos(be)) / (math.sin(al) * math.sin(ga))
    cgs = (math.cos(al) * math.cos(be) - math.cos(ga)) / (math.sin(al) * math.sin(be))
    sbs, sgs = math.sqrt(1 - cbs ** 2), math.sqrt(1 - cgs ** 2)
    return np.array([[ast, bst * cgs, cst * cbs],
                     [0.0, bst * sgs, -cst * sbs * math.cos(al)],
                     [0.0, 0.0, 1.0 / c]])


def grain_from_csv(grains_csv, grain_id: int) -> Dict[str, Any]:
    """Orientation O and refined lattice of one grain from a MIDAS Grains.csv."""
    from apexa_workflow_plates import read_grains_csv
    g, _ = read_grains_csv(Path(grains_csv))
    key = "GrainID" if "GrainID" in g else "ID"
    hit = np.nonzero(g[key].astype(int) == int(grain_id))[0]
    if not hit.size:
        raise ValueError(f"grain {grain_id} not in {grains_csv}")
    i = int(hit[0])
    O = np.array([g[f"O{r}{c}"][i] for r in (1, 2, 3) for c in (1, 2, 3)]).reshape(3, 3)
    lat = [float(g[k][i]) for k in ("a", "b", "c", "alpha", "beta", "gamma")]
    return {"grain_id": int(grain_id), "O": O, "lattice": lat, "B": b_matrix(*lat),
            "source": str(grains_csv)}


def _pixels_to_lab(zero: Dict[str, Any], tower: Dict[str, float], rows, cols):
    """Vectorised apexa_bcdi.lab_position: (Y, Z) mm of file pixels at the detector."""
    pos = [np.full(np.shape(rows), tower["x"] - zero["tower_mm"][0], float),
           np.full(np.shape(rows), tower["y"] - zero["tower_mm"][1], float)]
    pix = (np.asarray(rows, float), np.asarray(cols, float))
    for i, s, j in B._zero_terms(zero):
        pos[j] = pos[j] - s * (pix[i] - zero["pixel_yx"][i]) * zero["pixel_mm"]
    return pos[0], pos[1]


def q_crystal(zero, tower, rows, cols, omega_deg, distance_mm, wavelength_A, O) -> np.ndarray:
    """Q (1/Å, |Q| = 1/d) of detector voxels in the crystal frame, shape (n, 3)."""
    y, z = _pixels_to_lab(zero, tower, rows, cols)
    P = np.stack([np.full(y.shape, float(distance_mm)), y, z], axis=-1)
    k = P / np.linalg.norm(P, axis=-1, keepdims=True)
    q_lab = (k - np.array([1.0, 0.0, 0.0])) / wavelength_A
    w = np.radians(np.asarray(omega_deg, float))
    c, s = np.cos(w), np.sin(w)
    # Rz(ω)ᵀ·q, per voxel
    qs = np.stack([c * q_lab[..., 0] + s * q_lab[..., 1],
                   -s * q_lab[..., 0] + c * q_lab[..., 1], q_lab[..., 2]], axis=-1)
    return qs @ O                                       # (Oᵀ q)ᵀ = qᵀ O


def _scan_meta(scan_file):
    import h5py
    with h5py.File(scan_file, "r") as h:
        fp = B._first(h, B._H5_FRAMES)
        frames = np.asarray(h[fp][()], np.float32)
        wp = B._first(h, B._H5_SCANMOT["samRy"]) or B._first(h, B._H5_OMEGA)
        om = np.ravel(np.asarray(h[wp][()], float)) if wp else None
        ep = B._first(h, B._H5_ENERGY)
        e = float(np.ravel(h[ep][()])[0]) if ep else None
        tower = {}
        for ax, paths in B._H5_TOWER.items():
            tp = B._first(h, paths)
            if tp:
                tower[ax] = float(np.ravel(h[tp][()])[0])
    return frames, om, e, tower, {"frames": fp, "omega": wp, "energy": ep}


def map_reflection(scan_file, grain: Dict[str, Any], zero: Dict[str, Any], distance_mm: float, *,
                   peak_near_yx=None, offset_mm=(0.0, 0.0), half_px: int = 24, frac: float = 0.02,
                   max_points: int = 4000, label: str = "", keep_frames: bool = False) -> Dict[str, Any]:
    """One rocking scan → its reciprocal-space blob in the crystal frame.

    The target peak is `peak_near_yx` (file row, col), else the one nearest the pixel a
    calculator-set tower (+ `offset_mm`) predicts — refused when ambiguous. The crop is
    ±`half_px` around it over all frames, static background (per-pixel minimum over the
    frames) and the dark removed; voxels of the connected blob above `frac` of the
    smoothed amplitude maximum are kept."""
    from scipy import ndimage
    rec: Dict[str, Any] = {"scan_file": str(scan_file), "label": label or Path(scan_file).parent.name}
    frames, om, energy, tower, src = _scan_meta(scan_file)
    rec["sources"] = src
    if om is None or om.size != frames.shape[0]:
        return {**rec, "status": "error", "error": "no rotation angle per frame (samRy / exchange/theta)"}
    if not energy:
        return {**rec, "status": "error", "error": "no energy in the scan file"}
    if not {"x", "y"} <= set(tower):
        return {**rec, "status": "error", "error": "no detector tower position (DMS/D4_1) in the scan file"}
    lam = 12.398419843320026 / energy
    dk = B.nearest_darks(scan_file)
    dark = None
    if dk:
        import h5py
        with h5py.File(dk[0], "r") as h:
            d = np.asarray(h[B._first(h, B._H5_FRAMES)][()], np.float32)
        dark = d.mean(0) if d.ndim == 3 else d
        frames = frames - dark
        rec["dark"] = dk[0]
    sig = frames.sum(0) - frames.shape[0] * frames.min(0)
    _, cands = B.peak_candidates(sig)
    cand_yx = [q["px"] for q in cands]
    if peak_near_yx is not None:
        pk, why = B.choose_peak(cands, list(peak_near_yx))
        pick = pk["px"]
    else:
        S = [tower["x"] - zero["tower_mm"][0] - offset_mm[0], tower["y"] - zero["tower_mm"][1] - offset_mm[1]]
        pred = B.predicted_pixel(zero, tower, S)
        pick, why = B.pick_predicted(cand_yx, pred)
        rec["predicted_yx"] = [round(v, 1) for v in pred]
    rec.update(candidates_yx=cand_yx, peak_yx=pick, chosen=why, tower_mm=tower)
    if pick is None:
        return {**rec, "status": "refused", "error": why}
    r0, c0 = max(0, pick[0] - half_px), max(0, pick[1] - half_px)
    cube = np.asarray(frames[:, r0:pick[0] + half_px, c0:pick[1] + half_px], np.float64)
    cube = np.clip(cube - cube.min(axis=0, keepdims=True), 0, None)
    amp = ndimage.gaussian_filter(np.sqrt(cube), 1.0)
    lab, _ = ndimage.label(amp > frac * amp.max())
    main = lab[np.unravel_index(int(np.argmax(amp)), amp.shape)]
    sel = lab == main
    al = B.find_aliens(cube)
    big = max(_MIN_CLUSTER_VOX, _MIN_CLUSTER_REL * max(al["main_voxels"], 1))
    kz, ky, kx = np.nonzero(sel)
    wts = cube[kz, ky, kx]
    q = q_crystal(zero, tower, ky + r0, kx + c0, om[kz], distance_mm, lam, grain["O"])
    W = wts.sum()
    cen = (q * wts[:, None]).sum(0) / W
    hkl_f = np.linalg.solve(grain["B"], cen)
    hkl = np.rint(hkl_f).astype(int)
    g = grain["B"] @ hkl
    dq = q - cen
    cov = (dq * wts[:, None]).T @ dq / W
    ev, evec = np.linalg.eigh(cov)
    keep = np.argsort(wts)[::-1][:max_points]
    rec.update({
        "status": "success", "hkl": hkl.tolist(), "hkl_fractional": np.round(hkl_f, 3).tolist(),
        "indexed": bool(np.abs(hkl_f - hkl).max() < _TOL_HKL and hkl.any()),
        "q_centroid": cen.tolist(), "g_ideal": g.tolist(),
        "offset_from_lattice_rel": float(np.linalg.norm(cen - g) / np.linalg.norm(g)),
        "angle_to_lattice_deg": float(math.degrees(math.acos(min(1.0, abs(cen @ g) / (np.linalg.norm(cen) * np.linalg.norm(g)))))),
        "dspacing_strain": float(np.linalg.norm(g) / np.linalg.norm(cen) - 1.0),
        "cov": cov.tolist(), "extent_sigma": np.sqrt(np.clip(ev, 0, None)).tolist(),
        "axes": evec.T.tolist(), "voxels": int(sel.sum()), "counts": float(W),
        "peak_counts": float(cube.max()), "frames": int(frames.shape[0]),
        "omega_range_deg": [float(om[0]), float(om[-1])], "two_theta_deg":
            float(2 * math.degrees(math.asin(min(1.0, np.linalg.norm(cen) * lam / 2)))),
        # an unpaired cluster big enough to phase as a second object; a cluster with a
        # centrosymmetric partner is the crystal's own fringe, a few voxels are noise
        "extra_clusters": sum(c["voxels"] >= big for c in al["aliens"]),
        "noise_specks": sum(c["voxels"] < big for c in al["aliens"]),
        "paired_clusters": len(al["kept"]),
        "aliens": al["aliens"], "other_clusters": al["kept"],
        "points": dq[keep].astype(np.float32).tolist(), "point_w": (wts[keep] / wts.max()).astype(np.float32).tolist(),
    })
    if keep_frames:      # for prepare_peaks: the corrected stack, not for JSON
        rec.update(_frames=frames, _omega=om, _lam=lam, _dark=dark, _tower=tower)
    return rec


def shape_similarity(c1, c2) -> float:
    """1 − ‖C₁ − C₂‖/(‖C₁‖ + ‖C₂‖) for two blob covariances in the crystal frame: 1 for
    identical size, shape and orientation, 0 for nothing in common."""
    c1, c2 = np.asarray(c1), np.asarray(c2)
    n = np.linalg.norm(c1) + np.linalg.norm(c2)
    return float(1 - np.linalg.norm(c1 - c2) / n) if n else 0.0


def reflection_map(scans: Sequence[Dict[str, Any]], grains_csv, grain_id: int, detector_zero,
                   distance_mm: float, *, half_px: int = 24, frac: float = 0.02,
                   detector: str = "Lambda") -> Dict[str, Any]:
    zero, err = B.detector_zero_check(detector_zero, detector)
    if err:
        return {"status": "error", "error": err}
    grain = grain_from_csv(grains_csv, grain_id)
    out: List[Dict[str, Any]] = []
    for s in scans:
        s = {"scan_file": s} if isinstance(s, str) else dict(s)
        off = s.get("offset_mm")
        if off is None:
            m = re.search(r"_D4X_(-?[\d.]+)_D4Y_(-?[\d.]+)", str(s["scan_file"]))
            off = (float(m.group(1)), float(m.group(2))) if m else (0.0, 0.0)
        try:
            out.append(map_reflection(s["scan_file"], grain, zero, distance_mm,
                                      peak_near_yx=s.get("peak_near_yx"), offset_mm=tuple(off),
                                      half_px=half_px, frac=frac, label=s.get("label", "")))
        except Exception as e:  # noqa: BLE001
            out.append({"scan_file": str(s["scan_file"]), "status": "error",
                        "error": f"{type(e).__name__}: {e}"})
    ok = [r for r in out if r.get("status") == "success"]
    n = len(ok)
    S = np.ones((n, n))
    for i in range(n):
        for j in range(i + 1, n):
            S[i, j] = S[j, i] = shape_similarity(ok[i]["cov"], ok[j]["cov"])
    for i, r in enumerate(ok):
        r["shape_agreement"] = float(np.median(np.delete(S[i], i))) if n > 1 else None
    med = float(np.median([r["shape_agreement"] for r in ok])) if n > 2 else None
    for r in ok:
        flags = []
        if not r["indexed"]:
            flags.append(f"not on a lattice point (hkl {r['hkl_fractional']})")
        if r["extra_clusters"]:
            flags.append(f"{r['extra_clusters']} unpaired cluster(s) in the crop (another crystallite?)")
        if med is not None and r["shape_agreement"] is not None and r["shape_agreement"] < med - 0.15:
            flags.append(f"blob shape differs from the others (agreement {r['shape_agreement']:.2f}, median {med:.2f})")
        r["flags"] = flags
    return {"status": "success" if ok else "error", "grain": {k: (v.tolist() if isinstance(v, np.ndarray) else v)
                                                              for k, v in grain.items()},
            "distance_mm": distance_mm, "detector_zero": zero, "reflections": out,
            "similarity": S.tolist(), "similarity_labels": [r["label"] for r in ok],
            "median_shape_agreement": med,
            "n_mapped": n, "n_refused": sum(r.get("status") == "refused" for r in out),
            "n_error": sum(r.get("status") == "error" for r in out)}


# ── outputs ─────────────────────────────────────────────────────────────────

def star_positions(m: Dict[str, Any], scale: Optional[float] = None):
    """Each blob drawn at its centroid with its offsets scaled up `scale`× (auto: the
    median blob spans ~8 % of the median |g|). Returns (scale, [(label, xyz, w)])."""
    ok = [r for r in m["reflections"] if r.get("status") == "success"]
    if not ok:
        return 1.0, []
    if scale is None:
        g = np.median([np.linalg.norm(r["q_centroid"]) for r in ok])
        e = np.median([3 * max(r["extent_sigma"]) for r in ok]) or 1e-6
        scale = float(0.08 * g / e)
    return scale, [(r, np.asarray(r["q_centroid"]) + scale * np.asarray(r["points"]),
                    np.asarray(r["point_w"])) for r in ok]


def write_vtp(m: Dict[str, Any], path, scale: Optional[float] = None) -> str:
    """ParaView PolyData: points at the star positions, with intensity, reflection
    index, and the true offset dq (1/Å) and Q as vectors."""
    scale, parts = star_positions(m, scale)
    pts, w, idx, dq, q = [], [], [], [], []
    for k, (r, xyz, ww) in enumerate(parts):
        pts.append(xyz)
        w.append(ww)
        idx.append(np.full(len(ww), k))
        d = np.asarray(r["points"])
        dq.append(d)
        q.append(d + np.asarray(r["q_centroid"]))
    if not pts:
        raise ValueError("nothing mapped")
    P, Wt, I, DQ, Q = (np.concatenate(a) for a in (pts, w, idx, dq, q))
    n = len(Wt)

    def arr(a, name, typ="Float32", nc=1):
        body = " ".join(f"{v:.7g}" for v in np.ravel(a))
        return f'<DataArray type="{typ}" Name="{name}" NumberOfComponents="{nc}" format="ascii">{body}</DataArray>'
    labels = ";".join(f"{k}:{r['label']} {tuple(r['hkl'])}" for k, (r, _, _) in enumerate(parts))
    xml = ('<?xml version="1.0"?>\n<VTKFile type="PolyData" version="0.1" byte_order="LittleEndian">'
           f'<PolyData><FieldData><DataArray type="Float32" Name="star_scale" NumberOfTuples="1" format="ascii">{scale:.6g}</DataArray></FieldData>'
           f'<Piece NumberOfPoints="{n}" NumberOfVerts="{n}"><Points>{arr(P, "Points", nc=3)}</Points>'
           f'<PointData Scalars="intensity">{arr(Wt, "intensity")}{arr(I, "reflection", "Int32")}'
           f'{arr(DQ, "dq", nc=3)}{arr(Q, "q", nc=3)}</PointData>'
           f'<Verts>{arr(np.arange(n), "connectivity", "Int32")}{arr(np.arange(1, n + 1), "offsets", "Int32")}</Verts>'
           f'</Piece></PolyData></VTKFile>\n<!-- reflections: {labels} -->\n')
    Path(path).write_text(xml)
    return str(path)


def plate_png(m: Dict[str, Any], path, scale: Optional[float] = None) -> str:
    """Three crystal-axis projections of the star, plus the shape-agreement matrix.
    Written as .png (300 dpi) with .svg (text kept as text) and .pdf beside it."""
    import matplotlib
    matplotlib.use("Agg")
    matplotlib.rcParams["svg.fonttype"] = "none"
    matplotlib.rcParams["pdf.fonttype"] = 42
    import matplotlib.pyplot as plt
    scale, parts = star_positions(m, scale)
    cmap = plt.get_cmap("tab10")
    fig, ax = plt.subplots(1, 4, figsize=(17, 4.6), gridspec_kw={"width_ratios": [1, 1, 1, 1.1]})
    for a, (i, j, name) in zip(ax[:3], ((1, 2, "[100]"), (0, 2, "[010]"), (0, 1, "[001]"))):
        for k, (r, xyz, w) in enumerate(parts):
            col = cmap(k % 10)
            a.plot([0, r["q_centroid"][i]], [0, r["q_centroid"][j]], color=col, lw=0.7, alpha=0.6)
            a.scatter(xyz[:, i], xyz[:, j], s=2, color=col, alpha=np.clip(0.15 + 0.85 * w, 0, 1), lw=0)
            a.annotate("".join(str(v) for v in r["hkl"]).replace("-", "−"), (xyz[:, i].mean(), xyz[:, j].mean()),
                       fontsize=7, color=col, xytext=(4, 4), textcoords="offset points")
        a.set_aspect("equal")
        a.set_title(f"view along {name}", fontsize=9)
        a.tick_params(labelsize=7)
    ok = [r for r, _, _ in parts]
    S = np.asarray(m["similarity"])
    im = ax[3].imshow(S, vmin=0, vmax=1, cmap="viridis")
    lab = ["".join(str(v) for v in r["hkl"]) for r in ok]
    ax[3].set_xticks(range(len(lab)), lab, rotation=90, fontsize=7)
    ax[3].set_yticks(range(len(lab)), lab, fontsize=7)
    ax[3].set_title("blob shape agreement", fontsize=9)
    fig.colorbar(im, ax=ax[3], fraction=0.046)
    fig.suptitle(f"grain {m['grain']['grain_id']}: reflections in the crystal frame (blobs ×{scale:.0f})", fontsize=10)
    fig.tight_layout()
    path = Path(path)
    fig.savefig(path.with_suffix(".png"), dpi=300)
    fig.savefig(path.with_suffix(".svg"), format="svg")
    fig.savefig(path.with_suffix(".pdf"))
    plt.close(fig)
    return str(path.with_suffix(".png"))


_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Reflection map</title><style>
:root{--bg:#f7f6f2;--fg:#1d2329;--mut:#5b6670;--line:#d9d6cc;--panel:#ffffff}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#15191d;--fg:#e6e8ea;--mut:#9aa4ad;--line:#2c343b;--panel:#1c2227}}
:root[data-theme="dark"]{--bg:#15191d;--fg:#e6e8ea;--mut:#9aa4ad;--line:#2c343b;--panel:#1c2227}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1100px;margin:0 auto;padding:16px}h1{font-size:18px;margin:0 0 4px}p{color:var(--mut);margin:0 0 12px;max-width:70ch}
.bar{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}button{font:inherit;font-size:12px;padding:3px 8px;border:1px solid var(--line);background:var(--panel);color:var(--fg);border-radius:4px;cursor:pointer}
button:focus-visible{outline:2px solid #3b82c4}canvas{width:100%;height:auto;aspect-ratio:4/3;background:var(--panel);border:1px solid var(--line);border-radius:6px;touch-action:none}
.wrap{overflow-x:auto}table{border-collapse:collapse;font-size:12px;font-variant-numeric:tabular-nums;margin-top:12px}td,th{padding:3px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px}label{font-size:12px;color:var(--mut)}
</style></head><body><main><h1>Grain __GRAIN__: reflections in the crystal frame</h1>
<p>Each blob is the measured intensity around one Bragg peak, gridded onto Q and rotated into the crystal frame with the FF orientation, drawn at its reciprocal-lattice vector with its size scaled up. In one clean crystal every blob has the same shape and orientation. Drag to rotate.</p>
<div class="bar" id="views"></div><div class="bar"><label>blob scale <input id="sc" type="range" min="0.2" max="3" step="0.1" value="1"></label></div>
<canvas id="c" width="1000" height="750"></canvas><div class="wrap"><table id="t"></table></div></main><script>
const D=__DATA__;const C=["#1f77b4","#d62728","#2ca02c","#ff7f0e","#9467bd","#8c564b","#e377c2","#17becf","#bcbd22","#7f7f7f"];
const cv=document.getElementById("c"),x=cv.getContext("2d");let az=0.7,el=0.5,mul=1;
function R(){const ca=Math.cos(az),sa=Math.sin(az),ce=Math.cos(el),se=Math.sin(el);return p=>{const X=ca*p[0]+sa*p[1],Y=-sa*p[0]+ca*p[1];return[X,ce*p[2]-se*Y,se*p[2]+ce*Y]}}
function draw(){const st=getComputedStyle(document.documentElement),fg=st.getPropertyValue("--fg"),mu=st.getPropertyValue("--mut");
x.clearRect(0,0,cv.width,cv.height);const r=R(),s=cv.height*0.42/D.gmax,cx=cv.width/2,cy=cv.height/2,P=p=>{const q=r(p);return[cx+s*q[0],cy-s*q[1],q[2]]};
[["a*",[1,0,0],"#c0392b"],["b*",[0,1,0],"#27ae60"],["c*",[0,0,1],"#2e64b5"]].forEach(([n,v,c])=>{const e=P(v.map(t=>t*D.gmax*0.35));x.strokeStyle=c;x.lineWidth=2;x.beginPath();x.moveTo(cx,cy);x.lineTo(e[0],e[1]);x.stroke();x.fillStyle=c;x.fillText(n,e[0]+4,e[1])});
D.refl.forEach((f,k)=>{const c=C[k%10],e=P(f.c);x.strokeStyle=c;x.globalAlpha=.5;x.lineWidth=1;x.beginPath();x.moveTo(cx,cy);x.lineTo(e[0],e[1]);x.stroke();x.globalAlpha=1;
f.p.forEach((d,i)=>{const q=P([f.c[0]+mul*D.scale*d[0],f.c[1]+mul*D.scale*d[1],f.c[2]+mul*D.scale*d[2]]);x.globalAlpha=.12+.88*f.w[i];x.fillStyle=c;x.fillRect(q[0],q[1],2,2)});
x.globalAlpha=1;x.fillStyle=c;x.font="12px system-ui";x.fillText(f.n,e[0]+10,e[1]-10)})}
let drag=null;cv.addEventListener("pointerdown",e=>{drag=[e.clientX,e.clientY];cv.setPointerCapture(e.pointerId)});
cv.addEventListener("pointermove",e=>{if(!drag)return;az+=(e.clientX-drag[0])*.01;el+=(e.clientY-drag[1])*.01;drag=[e.clientX,e.clientY];draw()});
cv.addEventListener("pointerup",()=>drag=null);document.getElementById("sc").oninput=e=>{mul=+e.target.value;draw()};
const V={"[100]":[1,0,0],"[010]":[0,1,0],"[001]":[0,0,1],"[110]":[1,1,0],"[111]":[1,1,1]};
Object.entries(V).forEach(([n,v])=>{const b=document.createElement("button");b.textContent="view along "+n;b.onclick=()=>{const L=Math.hypot(...v);az=Math.atan2(-v[0],v[1]);el=Math.asin(v[2]/L);draw()};document.getElementById("views").append(b)});
document.getElementById("t").innerHTML="<tr><th>reflection</th><th>scan</th><th>2θ (°)</th><th>off lattice</th><th>shape agreement</th><th>flags</th></tr>"+D.refl.map((f,k)=>`<tr><td><span class="sw" style="background:${C[k%10]}"></span>${f.n}</td><td>${f.l}</td><td>${f.tt}</td><td>${f.off}</td><td>${f.sa}</td><td>${f.fl}</td></tr>`).join("");
matchMedia("(prefers-color-scheme: dark)").addEventListener("change",draw);draw();
</script></body></html>"""


def write_html(m: Dict[str, Any], path, scale: Optional[float] = None) -> str:
    """Self-contained viewer (no external scripts: works offline on a beamline host)."""
    scale, parts = star_positions(m, scale)
    refl = []
    for r, _, _ in parts:
        refl.append({"n": "(" + " ".join(str(v) for v in r["hkl"]) + ")", "l": r["label"], "c": r["q_centroid"],
                     "p": np.round(np.asarray(r["points"])[:2000], 7).tolist(),
                     "w": np.round(np.asarray(r["point_w"])[:2000], 3).tolist(),
                     "tt": f"{r['two_theta_deg']:.3f}", "off": f"{100 * r['offset_from_lattice_rel']:.3f} %",
                     "sa": "—" if r.get("shape_agreement") is None else f"{r['shape_agreement']:.2f}",
                     "fl": "; ".join(r.get("flags") or []) or "—"})
    gmax = max(np.linalg.norm(r["q_centroid"]) for r, _, _ in parts)
    data = json.dumps({"refl": refl, "scale": scale, "gmax": gmax})
    Path(path).write_text(_HTML.replace("__DATA__", data).replace("__GRAIN__", str(m["grain"]["grain_id"])))
    return str(path)


def summary(m: Dict[str, Any]) -> Dict[str, Any]:
    """The map without point clouds — what a tool returns and a report shows."""
    keep = ("label", "scan_file", "status", "error", "hkl", "hkl_fractional", "indexed", "peak_yx", "chosen",
            "two_theta_deg", "offset_from_lattice_rel", "angle_to_lattice_deg", "dspacing_strain",
            "extent_sigma", "voxels", "peak_counts", "extra_clusters", "noise_specks", "paired_clusters", "shape_agreement", "flags")
    return {**{k: v for k, v in m.items() if k not in ("reflections", "similarity", "grain")},
            "grain": {k: m["grain"][k] for k in ("grain_id", "lattice", "source")},
            "reflections": [{k: r[k] for k in keep if k in r} for r in m["reflections"]]}


# ── multi-peak: per-peak geometry + phasing data for cohere ────────────────

def cohere_b(lattice_nm_deg) -> np.ndarray:
    """cohere's reciprocal basis (phasing.py Peak): columns b1, b2, b3 in 1/nm with
    the 2π, from direct vectors a1 ∥ x, a2 in the xy-plane. g_vec = B·hkl."""
    a, b, c, al, be, ga = lattice_nm_deg
    al, be, ga = (math.radians(x) for x in (al, be, ga))
    ca, cb, cg, sg = math.cos(al), math.cos(be), math.cos(ga), math.sin(ga)
    a1 = a * np.array([1.0, 0, 0])
    a2 = b * np.array([cg, sg, 0])
    a3 = c * np.array([cb, (ca - cb * cg) / sg, math.sqrt(2 * ca * cb * cg + sg ** 2 - ca ** 2 - cb ** 2) / sg])
    V = a1 @ np.cross(a2, a3)
    return 2 * math.pi * np.stack([np.cross(a2, a3), np.cross(a3, a1), np.cross(a1, a2)], axis=1) / V


def _to_cohere(grain) -> np.ndarray:
    """Matrix taking a MIDAS crystal-frame Q (1/Å, no 2π; a* ∥ x) to cohere's crystal
    frame (1/nm, with 2π; a ∥ x). Identity·20π for an orthogonal cell."""
    a, b, c, al, be, ga = grain["lattice"]
    Bc = cohere_b([a / 10, b / 10, c / 10, al, be, ga])
    return Bc @ np.linalg.inv(np.asarray(grain["B"]))


def peak_rmatrix(zero, tower, row, col, omega_deg, d_omega_deg, distance_mm, lam, grain) -> np.ndarray:
    """cohere's per-peak `rmatrix`: columns are the Q step (1/nm, 2π, cohere crystal
    frame) of one voxel along the phasing array's axes, which are (col, row, frame)
    for a data.tif stored (frame, row, col) — phasing.py moves the tif axes 0→2 then 0→1."""
    def q(r, c, w):
        return R_ @ q_crystal(zero, tower, [r], [c], [w], distance_mm, lam, grain["O"])[0]
    R_ = _to_cohere(grain)
    cols = [q(row, col + 0.5, omega_deg) - q(row, col - 0.5, omega_deg),
            q(row + 0.5, col, omega_deg) - q(row - 0.5, col, omega_deg),
            q(row, col, omega_deg + d_omega_deg / 2) - q(row, col, omega_deg - d_omega_deg / 2)]
    return np.stack(cols, axis=1)


def prepare_peaks(scans: Sequence[Any], grains_csv, grain_id: int, detector_zero, distance_mm: float,
                  experiment_dir, *, crop_px: int = 80, final_size: int = 100,
                  intensity_threshold: float = 1.0, detector: str = "Lambda",
                  half_px: int = 24) -> Dict[str, Any]:
    """Write cohere's prepared multi-peak inputs: mp_<scan>_<hkl>/geometry and
    mp_<scan>_<hkl>/phasing_data/data.tif (amplitude, stored (frame, row, col)), one per
    scan that indexes on this grain. The geometry is APEXA's (the reflection map's
    conventions, the real detector distance), not cohere's get_geometry."""
    import tifffile
    from scipy import ndimage
    zero, err = B.detector_zero_check(detector_zero, detector)
    if err:
        return {"status": "error", "error": err}
    grain = grain_from_csv(grains_csv, grain_id)
    exp = Path(experiment_dir)
    peaks: List[Dict[str, Any]] = []
    for s in scans:
        s = {"scan_file": s} if isinstance(s, str) else dict(s)
        f = str(s["scan_file"])
        off = s.get("offset_mm")
        if off is None:
            m = re.search(r"_D4X_(-?[\d.]+)_D4Y_(-?[\d.]+)", f)
            off = (float(m.group(1)), float(m.group(2))) if m else (0.0, 0.0)
        try:
            r = map_reflection(f, grain, zero, distance_mm, peak_near_yx=s.get("peak_near_yx"),
                               offset_mm=tuple(off), half_px=half_px, keep_frames=True,
                               label=s.get("label", ""))
        except Exception as e:  # noqa: BLE001
            peaks.append({"scan_file": f, "status": "error", "error": f"{type(e).__name__}: {e}"})
            continue
        rec = {k: r.get(k) for k in ("scan_file", "label", "status", "error", "hkl", "indexed",
                                      "peak_yx", "offset_from_lattice_rel", "flags")}
        if r.get("status") != "success":
            peaks.append(rec)
            continue
        fr, om, lam, tower = r["_frames"], r["_omega"], r["_lam"], r["_tower"]
        F, H, W = fr.shape
        pr, pc = r["peak_yx"]
        # centre on the smoothed 3-D maximum near the picked peak
        r0, c0 = max(0, pr - half_px), max(0, pc - half_px)
        sub = np.clip(fr[:, r0:pr + half_px, c0:pc + half_px], 0, None)
        kz, ky, kx = np.unravel_index(int(np.argmax(ndimage.gaussian_filter(sub, 1.0))), sub.shape)
        fz, rr, cc = int(kz), int(ky + r0), int(kx + c0)
        h = crop_px // 2
        hf = min(fz, F - 1 - fz)
        notes = []
        # the rocking curve must fall to background at both ends of the kept window
        prof = np.clip(fr[:, max(0, rr - h // 2):rr + h // 2, max(0, cc - h // 2):cc + h // 2], 0, None).sum(axis=(1, 2))
        prof = prof - prof.min()
        top = float(prof[fz]) or 1.0
        ends = (float(prof[fz - hf]) / top, float(prof[fz + hf]) / top)
        rec["rocking_edge_rel"] = [round(e, 4) for e in ends]
        if max(ends) > _ROCK_EDGE_REL:
            rec.update(status="refused", centre_frame_row_col=[fz, rr, cc],
                       error=(f"rocking curve cut off: maximum at frame {fz} of {F}, and the intensity at "
                              f"the window edge is {100 * max(ends):.0f}% of the peak (needs < "
                              f"{100 * _ROCK_EDGE_REL:.0f}%) — the scan missed part of the reflection"))
            peaks.append(rec)
            del r
            continue
        if rr - h < 0 or cc - h < 0 or rr + h > H or cc + h > W:
            notes.append("crop reaches the detector edge; padded with zeros")
        if not r["indexed"] or r["extra_clusters"]:
            rec.update(status="refused", error=(f"not on a lattice point (hkl {r['hkl_fractional']})"
                       if not r["indexed"] else f"{r['extra_clusters']} unpaired cluster(s) next to the peak"))
            peaks.append(rec)
            del r
            continue
        cube = np.zeros((2 * hf + 1, 2 * h, 2 * h), np.float32)
        rs_, re_, cs_, ce_ = max(0, rr - h), min(H, rr + h), max(0, cc - h), min(W, cc + h)
        cube[:, rs_ - (rr - h):re_ - (rr - h), cs_ - (cc - h):ce_ - (cc - h)] = fr[fz - hf:fz + hf + 1, rs_:re_, cs_:ce_]
        bad, _ = B.mask_hot_pixels(cube, None if r["_dark"] is None else
                                   np.pad(r["_dark"], h)[rr:rr + 2 * h, cc:cc + 2 * h])
        cube[:, bad] = 0
        cube = np.where(cube >= intensity_threshold, cube, 0)
        d_om = float(np.median(np.diff(om)))
        R = peak_rmatrix(zero, tower, rr, cc, float(om[fz]), d_om, distance_mm, lam, grain)
        g = cohere_b([x / 10 for x in grain["lattice"][:3]] + list(grain["lattice"][3:])) @ np.asarray(r["hkl"])
        rock = R[:, 2]
        rec.update(status="success", centre_frame_row_col=[fz, rr, cc], frames=int(cube.shape[0]),
                   crop_px=2 * h, rmatrix=R.tolist(), g_vec=g.tolist(),
                   rocking_to_g_deg=float(math.degrees(math.acos(abs(rock @ g) / (np.linalg.norm(rock) * np.linalg.norm(g))))),
                   voxel_steps_inv_nm=[float(np.linalg.norm(R[:, i])) for i in range(3)],
                   max_counts=float(cube.max()), hot_pixels=int(bad.sum()), notes=notes,
                   _cube=cube, _det=B.lab_position(zero, tower, [rr, cc]))
        peaks.append(rec)
        del r
    ok = [p for p in peaks if p["status"] == "success"]
    if len(ok) < 2:
        return {"status": "error", "error": f"{len(ok)} peak(s) usable; multi-peak needs at least 2",
                "peaks": [{k: v for k, v in p.items() if not k.startswith("_")} for p in peaks]}
    rs = max(max(p["voxel_steps_inv_nm"]) for p in ok)
    ds = 2 * math.pi / (rs * final_size)
    lat = grain["lattice"]
    lat_nm = [lat[0] / 10, lat[1] / 10, lat[2] / 10, lat[3], lat[4], lat[5]]
    scans_out, orient = [], []
    for p in ok:
        num = B._scan_number(Path(p["scan_file"]).name)
        hkl = "".join(str(v) for v in p["hkl"])
        d = exp / f"mp_{num}_{hkl}"
        (d / "phasing_data").mkdir(parents=True, exist_ok=True)
        tifffile.imwrite(d / "phasing_data" / "data.tif", np.sqrt(p.pop("_cube")).astype(np.float32))
        det = p.pop("_det")
        geo = {"peak_hkl": p["hkl"], "rmatrix": p["rmatrix"], "lattice": lat_nm,
               "rs_voxel_size": rs, "ds_voxel_size": ds, "final_size": final_size, "weight": 1.0,
               "DetX": round(float(det["x"]), 3), "DetY": round(float(det["y"]), 3), "DetZ": float(distance_mm),
               "scan": int(num)}
        (d / "geometry").write_text(B.format_cohere_config(geo))
        p.update(peak_dir=str(d), scan=num)
        scans_out.append(str(num))
        orient.append(list(p["hkl"]))
    for p in peaks:
        p.pop("_cube", None)
        p.pop("_det", None)
    gs = np.array([p["g_vec"] for p in ok])
    rank = int(np.linalg.matrix_rank(gs / np.linalg.norm(gs, axis=1, keepdims=True), tol=0.1))
    return {"status": "success", "experiment_dir": str(exp), "grain_id": int(grain_id),
            "n_peaks": len(ok), "rs_voxel_size": rs, "ds_voxel_size_nm": ds, "final_size": final_size,
            "g_rank": rank, "config_mp": {"scan": ", ".join(scans_out), "orientations": orient,
                                          "final_size": final_size, "lattice_size": lat_nm[0],
                                          "rs_voxel_size": rs, "ds_voxel_size": ds, "calc_strain": True},
            "peaks": peaks}
