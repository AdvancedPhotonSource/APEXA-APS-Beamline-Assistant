"""Volume fractions from ring intensities (direct comparison method)."""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

gemmi = pytest.importorskip("gemmi")
import apexa_phase_fractions as F  # noqa: E402

WL, LSD, PX, N = 0.173, 1_000_000.0, 200.0, 1024


def _geometry():
    yy, xx = np.mgrid[0:N, 0:N].astype(float)
    return np.hypot(xx - N / 2, yy - N / 2), np.degrees(np.arctan2(yy - N / 2, xx - N / 2))


def _r(tth):
    return LSD * math.tan(math.radians(tth)) / PX


def _frame(phases, fractions, K=4e3, seed=0, grain=0.0):
    rng = np.random.default_rng(seed)
    R, eta = _geometry()
    img = 200.0 + 0.002 * (600 - R) + rng.normal(0, 2, R.shape)
    tmax = math.degrees(math.atan(R.max() * PX / LSD))
    for ph, v in zip(F.parse_phases(phases), fractions):
        for rg in F.ring_strengths(ph, WL, tmax)["rings"]:
            r0 = _r(rg["two_theta_deg"])
            prof = np.exp(-0.5 * ((R - r0) / 1.2) ** 2)
            if grain:
                prof = prof * (1 + grain * rng.standard_normal() * np.cos(np.radians(3 * eta)))
            band = np.abs(R - r0) < 10
            total = K * v * rg["R"]
            # the whole ring's power spread over its full circle; the part off the
            # detector is lost, as in a measurement
            img[band] += total * prof[band] / (2 * math.pi * r0 * math.sqrt(2 * math.pi) * 1.2)
    return img, R, eta


NI = "Ni:225:3.524:Ni 0 0 0 0.4"
TIN = "TiN:225:4.24:Ti 0 0 0 0.4, N 0.5 0.5 0.5 0.4"


def test_structure_factor_matches_hand_value():
    s = F.ring_strengths(F.parse_phases(TIN.replace(" 0.4", " 0"))[0], WL, 8.0)
    r111 = next(r for r in s["rings"] if sorted(map(abs, r["hkl"])) == [1, 1, 1])
    stol2 = (1 / (2 * r111["d_A"])) ** 2
    f = 4 * (gemmi.Element("Ti").it92.calculate_sf(stol2) - gemmi.Element("N").it92.calculate_sf(stol2))
    assert r111["multiplicity"] == 8
    assert r111["f2_sum"] == pytest.approx(8 * f * f, rel=1e-4)
    assert abs(s["density_g_cm3"] - 5.40) < 0.05          # TiN


def test_two_phase_fractions_recovered_with_a_faint_precipitate():
    ph = F.parse_phases(NI + ";" + TIN)
    img, R, eta = _frame(NI + ";" + TIN, [0.97, 0.03])
    res = F.fractions_from_frame(img, R, eta, np.ones_like(img, bool), wavelength_A=WL,
                                 lsd_um=LSD, px_um=PX, phases=ph)
    got = {p["name"]: p for p in res["phases"]}
    assert got["TiN"]["detected"]
    assert got["TiN"]["volume_fraction"] == pytest.approx(0.03, abs=0.006)
    assert got["Ni"]["volume_fraction"] == pytest.approx(0.97, abs=0.006)
    assert got["Ni"]["ring_agreement_chi2_reduced"] < 4


def test_absent_phase_gets_an_upper_limit_not_a_fraction():
    ph = F.parse_phases(NI + ";" + TIN)
    img, R, eta = _frame(NI, [1.0])
    res = F.fractions_from_frame(img, R, eta, np.ones_like(img, bool), wavelength_A=WL,
                                 lsd_um=LSD, px_um=PX, phases=ph)
    tin = next(p for p in res["phases"] if p["name"] == "TiN")
    assert not tin["detected"]
    assert 0 < tin["volume_fraction_upper_3sigma"] < 0.02
    assert any("TiN: not detected" in f for f in res["findings"])


def test_grainy_ring_gets_a_wide_error_bar_from_its_sector_scatter():
    ph = F.parse_phases(NI)
    smooth, R, eta = _frame(NI, [1.0])
    grainy, _, _ = _frame(NI, [1.0], grain=0.6)
    s = F.fractions_from_frame(smooth, R, eta, np.ones_like(smooth, bool), wavelength_A=WL,
                               lsd_um=LSD, px_um=PX, phases=ph)
    g = F.fractions_from_frame(grainy, R, eta, np.ones_like(grainy, bool), wavelength_A=WL,
                               lsd_um=LSD, px_um=PX, phases=ph)
    rs = s["phases"][0]["per_ring"][0]
    rg = g["phases"][0]["per_ring"][0]
    assert rg["sigma"] > 3 * rs["sigma"]


def test_phase_spec_needs_atoms():
    with pytest.raises(ValueError, match="atoms"):
        F.parse_phases("Ni:225:3.524")
    assert F.parse_phases("X=/tmp/x.cif")[0]["cif"] == "/tmp/x.cif"


def test_a_lattice_off_the_cif_is_aligned_before_integrating():
    # the sample's Ni lattice (or its distance) is 1% off what the analysis is told
    img, R, eta = _frame("Ni:225:3.559:Ni 0 0 0 0.4;" + TIN.replace("4.24", "4.282"), [0.97, 0.03])
    res = F.fractions_from_frame(img, R, eta, np.ones_like(img, bool), wavelength_A=WL,
                                 lsd_um=LSD, px_um=PX, phases=F.parse_phases(NI + ";" + TIN))
    got = {p["name"]: p for p in res["phases"]}
    assert got["Ni"]["radius_scale"]["fitted"]
    assert got["Ni"]["radius_scale"]["scale"] == pytest.approx(1 / 1.01, abs=1.5e-3)
    assert got["Ni"]["volume_fraction"] == pytest.approx(0.97, abs=0.01)
    assert got["TiN"]["volume_fraction"] == pytest.approx(0.03, abs=0.01)


def test_phases_are_identified_one_by_one_strongest_first():
    """J. Almer's loop: phase 1 is the main phase, phase 2 the precipitate, and a
    candidate that is not there gets no phase ID."""
    nbc = "NbC:225:4.469:Nb 0 0 0, C 0.5 0.5 0.5"
    img, R, eta = _frame(NI + ";" + TIN, [0.95, 0.05])
    res = F.fractions_from_frame(img, R, eta, np.ones_like(img, bool), wavelength_A=WL,
                                 lsd_um=LSD, px_um=PX, phases=F.parse_phases(f"{NI};{TIN};{nbc}"))
    got = {p["name"]: p for p in res["phases"]}
    assert res["phase_ids"][:2] == ["Ni", "TiN"]
    assert got["Ni"]["phase_id"] == 1 and got["TiN"]["phase_id"] == 2
    assert got["NbC"]["phase_id"] is None and not got["NbC"]["detected"]


def test_candidates_can_be_a_folder_of_cifs(tmp_path):
    (tmp_path / "a.cif").write_text("x")
    (tmp_path / "b.cif").write_text("x")
    names = [p["name"] for p in F.parse_phases(str(tmp_path))]
    assert names == ["a", "b"]


def test_fit_figure_csv_and_html_report(tmp_path):
    img, R, eta = _frame(NI + ";" + TIN, [0.95, 0.05])
    res = F.fractions_from_frame(img, R, eta, np.ones_like(img, bool), wavelength_A=WL,
                                 lsd_um=LSD, px_um=PX, phases=F.parse_phases(NI + ";" + TIN))
    res["image_file"] = "sample1.h5"
    out = F.write_fit_outputs(res, str(tmp_path / "s1"), "sample1")
    assert "figure_error" not in out
    for ext in ("pdf", "png", "svg", "csv"):
        assert (tmp_path / "s1" / f"radial_fit.{ext}").stat().st_size > 0
    res["fit_outputs"] = out
    res.pop("_profile")
    page = F.write_html_report([res], str(tmp_path))
    text = open(page).read()
    assert "data:image/png;base64," in text and "Ni" in text and "TiN" in text


def test_main_medium_and_faint_rings_give_the_same_fraction_for_a_random_powder(tmp_path):
    img, R, eta = _frame(NI + ";" + TIN, [0.9, 0.1])
    res = F.fractions_from_frame(img, R, eta, np.ones_like(img, bool), wavelength_A=WL,
                                 lsd_um=LSD, px_um=PX, phases=F.parse_phases(NI + ";" + TIN))
    tin = next(p for p in res["phases"] if p["name"] == "TiN")
    cmp_ = tin["ring_comparison"]
    assert [c["role"] for c in cmp_][0] == "main" and len(cmp_) >= 2
    for c in cmp_:
        assert c["fraction_from_this_ring"] == pytest.approx(0.1, abs=0.02)
    assert not any("depends on the ring" in f for f in res["findings"])
    out = F.write_ring_comparison(res, str(tmp_path), "s")
    assert "figure_error" not in out and (tmp_path / "ring_comparison.png").stat().st_size > 0
