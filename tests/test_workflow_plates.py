"""Report plates for FF, PF, tomography, PDF and integration series, from each
workflow's own output files."""
from pathlib import Path

import numpy as np
import pytest

import apexa_workflow_plates as W
from apexa_report import build_report, render_html

HEADER = ("%ID\tO11\tO12\tO13\tO21\tO22\tO23\tO31\tO32\tO33\tX\tY\tZ\ta\tb\tc\talpha\tbeta\tgamma\t"
          "DiffPos\tDiffOme\tDiffAngle\tGrainRadius\tConfidence\t"
          + "\t".join(f"eFab{i}{j}" for i in "123" for j in "123") + "\t"
          + "\t".join(f"eKen{i}{j}" for i in "123" for j in "123")
          + "\tRMSErrorStrain\tPhaseNr\tEul0\tEul1\tEul2")


def _grains(path: Path, n=30, conf=0.9, strain=50.0):
    rng = np.random.default_rng(0)
    rows = []
    for i in range(n):
        row = [i + 1] + [1, 0, 0, 0, 1, 0, 0, 0, 1] + list(rng.uniform(-300, 300, 3)) \
            + [4.08 * 1.0001, 4.08, 4.08, 90, 90, 90, 1, 0.01, 0.01, 30 + i, conf] \
            + [0] * 9 + [strain, 0, 0, 0, strain, 0, 0, 0, strain] + [10, 1, 0, 0, 0]
        rows.append("\t".join(f"{v:g}" for v in row))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("%\tSpaceGroup:225\n%\tLattice Parameter:4.08 4.08 4.08 90 90 90\n"
                    + HEADER + "\n" + "\n".join(rows) + "\n")


def test_ff_columns_by_name_and_plates(tmp_path):
    _grains(tmp_path / "LayerNr_1" / "Grains.csv")
    g, meta = W.read_grains_csv(tmp_path / "LayerNr_1" / "Grains.csv")
    assert g["Confidence"][0] == 0.9 and g["eKen22"][0] == 50 and meta["SpaceGroup"] == "225"
    plates, finds, tiles, meta = W.ff_plates(str(tmp_path))
    assert [p.key for p in plates] == ["ff_positions", "ff_hist", "ff_strain"]
    assert all(p.png_b64 for p in plates) and not finds
    assert any(t.value == "100 µε" for t in tiles)   # a = 1.0001 a0


def test_ff_findings(tmp_path):
    _grains(tmp_path / "Grains.csv", conf=0.3, strain=2500)
    titles = [f.title for f in W.ff_plates(str(tmp_path))[1]]
    assert any("below confidence" in t for t in titles) and any("2500" in t for t in titles)


def test_ff_empty_grains_fails(tmp_path):
    (tmp_path / "Grains.csv").write_text(HEADER + "\n")
    _, finds, _, _ = W.ff_plates(str(tmp_path))
    assert finds[0].severity == "fail"


def test_pf_grain_map(tmp_path):
    out = tmp_path / "LayerNr_1" / "Output"
    out.mkdir(parents=True)
    lines = ["voxel_idx x_um y_um z_um grain_id"]
    k = 0
    for x in range(10):
        for y in range(10):
            lines.append(f"{k} {x * 5} {y * 5} 0 {-1 if (x + y) % 7 == 0 else (x // 5) * 2 + y // 5}")
            k += 1
    (out / "voxel_grid.csv").write_text("\n".join(lines) + "\n")
    plates, finds, tiles, _ = W.pf_plates(str(tmp_path))
    assert [p.key for p in plates] == ["pf_grains", "pf_sizes"]
    assert dict((t.key, t.value) for t in tiles)["Grains"] == "4"


def test_tomo_stack_and_sweep(tmp_path):
    tifffile = pytest.importorskip("tifffile")
    vol = np.zeros((6, 32, 32), np.float32)
    vol[:, 10:20, 10:20] = 1
    tifffile.imwrite(tmp_path / "recon.tif", vol)
    (tmp_path / "center_sweep").mkdir()
    for c in (510, 512, 514):
        tifffile.imwrite(tmp_path / "center_sweep" / f"{c}.00.tiff", vol[0])
    keys = [p.key for p in W.tomo_plates(str(tmp_path))[0]]
    assert keys == ["tomo_views", "tomo_line", "tomo_center_sweep"]


def test_pdf(tmp_path):
    r = np.linspace(0, 20, 400)
    G = np.exp(-((r - 2.5) / 0.1) ** 2) * 5 - 0.3 * r * (r < 2)
    np.savetxt(tmp_path / "sample.gr", np.column_stack([r, G]), header="r(A)  G(r)")
    plates, _, tiles, _ = W.pdf_plates(str(tmp_path))
    assert plates[0].key == "pdf_gr" and "2.5" in tiles[1].value


def test_series_waterfall_and_dead_frame(tmp_path):
    tth = np.linspace(2, 10, 200)
    for i in range(6):
        d = tmp_path / f"scan_{i:03d}"
        d.mkdir()
        y = (100 + 50 * np.exp(-((tth - 5) / 0.05) ** 2)) * (0.001 if i == 3 else 1)
        np.savetxt(d / f"scan_{i:03d}_lineout.xy", np.column_stack([tth, y]))
    plates, finds, tiles, _ = W.series_plates(str(tmp_path))
    assert [p.key for p in plates] == ["series_waterfall", "series_trend"]
    assert "1 frame" in finds[0].title and "scan_003" in finds[0].body


def test_unrelated_folder_gives_none(tmp_path):
    (tmp_path / "notes.txt").write_text("hello")
    assert all(p(str(tmp_path)) is None for p in W.PROVIDERS)


def test_report_includes_ff_plates(tmp_path):
    _grains(tmp_path / "LayerNr_1" / "Grains.csv")
    spec = build_report({}, run_dir=str(tmp_path))
    assert {"ff_positions", "ff_strain"} <= {p.key for p in spec.plates}
    assert "Grain centroids" in render_html(spec)
