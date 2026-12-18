#!/usr/bin/env python
"""Spots per ring predicted from a grain map, with MIDAS's forward model.

Runs under the MIDAS interpreter (midas-diffract + midas-stress + midas-hkls; same
clean-subprocess pattern as _report_geometry_runner.py). Standalone on purpose: no
APEXA imports.

    python _forward_count_runner.py job.json   ->  JSON on stdout

The grain map (MIDAS Grains.csv: orientation matrix, X Y Z, GrainRadius) is cut to
the beam footprint at each exposure window, forward-modelled with
midas_diffract.HEDMForwardModel, and the spots falling in the rotation window
[omega_start, omega_start + range] are counted per ring for each angular
acceptance a (a band of width a around the Bragg condition: a spot at azimuth eta
is accepted within a / (2 |sin eta|) of the window in omega). Spots closer than the spot width in azimuth are merged into
runs, the same way the classifier counts them, so predicted and measured counts
are like for like.

Illumination is bracketed, not assumed: "centre" counts grains whose centre is in
the beam, "touching" grains that overlap it at all.

When the window position on the sample is unknown (omega_start null) the
prediction is the spread over n_windows evenly spaced positions.
"""
from __future__ import annotations

import json
import math
import sys


def _out(obj, code=0):
    print(json.dumps(obj))
    sys.exit(code)


def read_grains(path):
    header, rows = None, []
    with open(path, errors="replace") as fh:
        for line in fh:
            if line.startswith("%"):
                tok = line[1:].split()
                if tok and tok[0] in ("ID", "GrainID") and len(tok) > 10:
                    header = tok
            elif line.strip() and header:
                rows.append(line.split())
    if header is None:
        raise ValueError(f"{path}: no %GrainID header")
    width = min(len(header), min((len(r) for r in rows), default=0))
    cols = {h: i for i, h in enumerate(header[:width])}
    need = ["O11", "O12", "O13", "O21", "O22", "O23", "O31", "O32", "O33", "X", "Y", "Z"]
    miss = [k for k in need if k not in cols]
    if miss:
        raise ValueError(f"{path}: missing columns {miss}")
    return rows, cols


def runs_on_circle(eta_deg, width_deg):
    """Separate runs after merging spots closer than width_deg (on a circle)."""
    if len(eta_deg) == 0:
        return 0
    e = sorted(x % 360.0 for x in eta_deg)
    gaps = [b - a for a, b in zip(e, e[1:])] + [e[0] + 360.0 - e[-1]]
    n = sum(1 for g in gaps if g > width_deg)
    return max(n, 1)


def bin_runs(eta_deg, bin_deg, spot_deg):
    """Count spots the way the classifier does: each spot marks the eta bins its
    width covers; a run is a maximal block of marked bins on the circle.
    Returns (runs, covered fraction)."""
    import numpy as np
    nb = max(1, int(round(360.0 / bin_deg)))
    if len(eta_deg) == 0:
        return 0, 0.0
    e = np.asarray(eta_deg, float)
    lo = np.floor(((e - spot_deg / 2) + 180.0) / bin_deg).astype(int)
    hi = np.floor(((e + spot_deg / 2) + 180.0) / bin_deg).astype(int)
    marked = np.zeros(nb, bool)
    for a, b in zip(lo, hi):
        idx = np.arange(a, b + 1) % nb
        marked[idx] = True
    if marked.all():
        return 1, 1.0
    runs = int(np.sum(marked & ~np.roll(marked, 1)))
    return runs, float(marked.mean())


def main():
    try:
        import numpy as np
        import torch
        import midas_diffract as md
        from midas_hkls import Lattice, SpaceGroup
        from midas_stress.orientation import orient_mat_to_euler
    except Exception as e:  # noqa: BLE001
        _out({"status": "unavailable", "midas_unavailable": True,
              "error": f"MIDAS forward model not importable: {type(e).__name__}: {e}"})

    job = json.load(open(sys.argv[1]))
    rows, cols = read_grains(job["grains_csv"])
    if not rows:
        _out({"status": "error", "error": "grain map has no grains"})
    a = np.array([[float(r[cols[k]]) for k in
                   ("O11", "O12", "O13", "O21", "O22", "O23", "O31", "O32", "O33")] for r in rows])
    pos = np.array([[float(r[cols[k]]) for k in ("X", "Y", "Z")] for r in rows])
    rad = (np.array([float(r[cols["GrainRadius"]]) for r in rows]) if "GrainRadius" in cols
           else np.zeros(len(rows)))
    om = torch.as_tensor(a.reshape(-1, 3, 3), dtype=torch.float64)
    euler = orient_mat_to_euler(om)
    if not isinstance(euler, torch.Tensor):
        euler = torch.as_tensor(np.asarray(euler), dtype=torch.float64)

    lat = list(job["lattice"])
    if len(lat) == 1:
        lat = [lat[0]] * 3 + [90.0, 90.0, 90.0]
    sg = SpaceGroup.from_number(int(job["space_group"]))
    lattice = Lattice(*lat)
    wl = float(job["wavelength_A"])
    lsd, px = float(job["lsd_um"]), float(job["px_um"])
    ny, nz = job.get("n_pixels", [2048, 2048])
    ybc, zbc = job["bc_px"]
    r_max = max(ybc, ny - ybc, zbc, nz - zbc) * math.sqrt(2)
    tth_max = float(job.get("two_theta_max_deg") or math.degrees(math.atan(r_max * px / lsd)))
    hkls_cart, thetas, hkls_int = md.hkls_for_forward_model(
        sg, lattice, wavelength_A=wl, two_theta_max_deg=tth_max)
    min_eta = float(job.get("min_eta_deg", 1.0))
    geom = md.HEDMGeometry(Lsd=lsd, y_BC=ybc, z_BC=zbc, px=px, omega_start=-180.0,
                           omega_step=0.1, n_frames=3600, n_pixels_y=ny, n_pixels_z=nz,
                           min_eta=min_eta, wavelength=wl)
    model = md.HEDMForwardModel(hkls=hkls_cart, thetas=thetas, geometry=geom,
                                hkls_int=hkls_int)

    # Rings: group reflections by Bragg angle.
    th = thetas.detach().cpu().numpy()
    order = np.argsort(th)
    ring_of = np.empty(len(th), int)
    ring_th, ring_hkl = [], []
    for i in order:
        if ring_th and abs(th[i] - ring_th[-1]) < 1e-6:
            ring_of[i] = len(ring_th) - 1
        else:
            ring_th.append(th[i])
            h = sorted((abs(int(round(v))) for v in hkls_int[i].tolist()), reverse=True)
            ring_hkl.append(h)
            ring_of[i] = len(ring_th) - 1

    with torch.no_grad():
        spots = model(euler, torch.as_tensor(pos, dtype=torch.float64))
    w = spots.omega.detach().cpu().numpy()            # (2N, M) radians
    eta = spots.eta.detach().cpu().numpy()
    valid = spots.valid.detach().cpu().numpy() > 0.5
    n = len(rows)
    grain_of = np.concatenate([np.arange(n), np.arange(n)]) if w.shape[0] == 2 * n else \
        np.arange(w.shape[0]) % n
    w_deg = np.degrees(w)

    beam = job["beam"]
    H, V = float(beam["h_um"]), float(beam["v_um"])
    positions = beam.get("positions")              # [[y, z], ...] given explicitly
    yb0 = float(beam.get("y_um") or 0.0)
    if not positions and beam.get("z_um") is None:
        # Height on the sample unknown: average over beam centres that keep the
        # footprint inside the grain map's z extent (the map is the measured layer).
        zlo, zhi = float(pos[:, 2].min()), float(pos[:, 2].max())
        nz_pos = int(beam.get("n_z_positions", 5))
        if zhi - zlo > V:
            zs = np.linspace(zlo + V / 2, zhi - V / 2, nz_pos)
        else:
            zs = np.array([(zlo + zhi) / 2])
        positions = [[yb0, float(z)] for z in zs]
    if not positions:
        positions = [[yb0, float(beam.get("z_um") or 0.0)]]
    accs = [float(x) for x in job.get("acceptance_deg", [0.0])]
    rng = float(job["window"]["range_deg"])
    start = job["window"].get("omega_start_deg")
    starts = ([float(start)] if start is not None else
              list(np.linspace(-180.0, 180.0, int(job.get("n_windows", 36)), endpoint=False)))
    spot_px = float(job.get("spot_px", 3.0))
    ring_r = [lsd * math.tan(2 * t) / px for t in ring_th]
    # Count per ring the way the classifier counts: its own eta bin for that ring and
    # the spot's angular width (measured radial FWHM of that ring, else spot_px).
    ring_bins = job.get("ring_bins") or {}
    binning = []
    for k in range(len(ring_th)):
        rb = ring_bins.get("".join(map(str, ring_hkl[k])))
        if rb and rb.get("bin_deg"):
            sp = float(rb.get("spot_px") or spot_px)
            binning.append((float(rb["bin_deg"]), math.degrees(sp / max(ring_r[k], 1.0))))
        else:
            binning.append(None)
    widths = [math.degrees(spot_px / max(ring_r[k], 1.0)) for k in range(len(ring_th))]

    # Arc of each ring that falls on the detector (beam centre + radius; the classifier
    # measures its coverage on the same detector, so the ratio is convention-free).
    def det_arc(r):
        t = np.linspace(0, 2 * np.pi, 720, endpoint=False)
        y, z = ybc + r * np.cos(t), zbc + r * np.sin(t)
        return float(np.mean((y >= 0) & (y < ny) & (z >= 0) & (z < nz)))
    arc = [det_arc(r) for r in ring_r]

    def in_window(wd, lo, hi, tol):
        # signed difference on the circle; window [lo, hi] widened per spot by tol
        c = (lo + hi) / 2
        half = (hi - lo) / 2
        d = (wd - c + 180.0) % 360.0 - 180.0
        return np.abs(d) <= half + tol

    # Angular acceptance a is a band of half-width a/2 around the Bragg condition.
    # A spot at azimuth eta crosses it at rate |sin eta| per unit omega (beam along
    # x, rotation about z), so its omega tolerance is a / (2 |sin eta|).
    sin_eta = np.maximum(np.abs(np.sin(eta)), math.sin(math.radians(max(min_eta, 0.5))))
    # rows of the spot arrays belonging to each grain (only beam grains are tested)
    rows_of = [np.where(grain_of == g)[0] for g in range(n)]

    per_start = []
    for w0 in starts:
        wc = math.radians(w0 + rng / 2)
        ylab = pos[:, 0] * math.sin(wc) + pos[:, 1] * math.cos(wc)
        z = pos[:, 2]
        for yb, zb in positions:
            dy, dz = np.abs(ylab - yb), np.abs(z - zb)
            sel = {"centre": (dy <= H / 2) & (dz <= V / 2),
                   "touching": (dy <= H / 2 + rad) & (dz <= V / 2 + rad)}
            rec = {"omega_start_deg": w0, "beam_yz_um": [yb, zb],
                   "grains": {k: int(v.sum()) for k, v in sel.items()}, "rings": []}
            sub = {k: (np.concatenate([rows_of[g] for g in np.where(v)[0]])
                       if v.any() else np.zeros(0, int)) for k, v in sel.items()}
            for k in range(len(ring_th)):
                col = ring_of == k
                row = {"hkl": ring_hkl[k], "r_px": ring_r[k], "counts": {}}
                lo, hi = w0, w0 + rng
                for ill, ridx in sub.items():
                    wv, ev, vv, sv = (w_deg[ridx][:, col], eta[ridx][:, col],
                                      valid[ridx][:, col], sin_eta[ridx][:, col])
                    for acc in accs:
                        m = vv & in_window(wv, lo, hi, acc / (2 * sv))
                        e = np.degrees(ev[m])
                        if binning[k]:
                            nr, fr_ = bin_runs(e, *binning[k])
                        else:
                            nr, fr_ = (runs_on_circle(e.tolist(), widths[k]) if m.any() else 0), None
                        row["counts"][f"{ill}@{acc:g}"] = {"spots": int(m.sum()), "runs": nr,
                                                           "frac": fr_}
                rec["rings"].append(row)
            per_start.append(rec)

    # Summarise across window positions.
    summary = []
    for k in range(len(ring_th)):
        row = {"hkl": ring_hkl[k], "r_px": ring_r[k], "counts": {},
               "counting": ({"eta_bin_deg": binning[k][0], "spot_deg": binning[k][1]}
                            if binning[k] else {"merge_deg": widths[k]}),
               "detector_arc_fraction": arc[k]}
        for key in per_start[0]["rings"][k]["counts"]:
            for q in ("spots", "runs", "frac"):
                vals = [p["rings"][k]["counts"][key][q] for p in per_start]
                if any(x is None for x in vals):
                    continue
                v = np.array(vals, float)
                row["counts"].setdefault(key, {})[q] = {
                    "mean": float(v.mean()), "sd": float(v.std(ddof=1)) if len(v) > 1 else 0.0,
                    "min": float(v.min()), "max": float(v.max())}
        summary.append(row)
    g = {k: np.array([p["grains"][k] for p in per_start], float) for k in ("centre", "touching")}
    _out({"status": "success", "n_grains_map": n, "n_windows": len(starts),
          "n_positions": len(positions),
          "omega_start_known": start is not None,
          "grains_in_beam": {k: {"mean": float(v.mean()), "min": float(v.min()),
                                 "max": float(v.max())} for k, v in g.items()},
          "eta_excluded_deg": 4 * min_eta, "spot_px": spot_px,
          "acceptance_deg": accs, "rings": summary,
          "midas_diffract_version": getattr(md, "__version__", "")})


if __name__ == "__main__":
    main()
