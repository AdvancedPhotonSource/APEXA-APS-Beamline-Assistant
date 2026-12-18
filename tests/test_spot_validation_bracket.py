"""validate_spot_counts comparison: acceptance bracketed between grains centred in
the beam and grains touching it; one acceptance must fit every ring."""
import json

import pytest

import apexa_forward_validation as FV

ACCS = [0.0, 0.5, 1.0, 2.0]


def _ring(hkl, centre, touching):
    c = {}
    for a, vc, vt in zip(ACCS, centre, touching):
        c[f"centre@{a:g}"] = {"runs": {"mean": vc, "sd": 0.0}, "spots": {"mean": vc}}
        c[f"touching@{a:g}"] = {"runs": {"mean": vt, "sd": 0.0}, "spots": {"mean": vt}}
    return {"hkl": list(hkl), "r_px": 500.0, "counts": c}


def _cls(meas):
    return {"phases": [{"name": "Ni", "rings": [
        {"hkl": list(h), "n_spots": n, "class": "spotty", "spot_counting": "resolved"}
        for h, n in meas.items()]}]}


def test_bracket_between_touching_and_centre():
    fwd = {"acceptance_deg": ACCS, "rings": [_ring((1, 1, 1), [10, 20, 30, 50], [20, 40, 60, 100])]}
    r = FV.compare(_cls({(1, 1, 1): 30}), fwd, "Ni")["rings"][0]
    assert r["acceptance_fit_deg"] == pytest.approx(1.0)            # centre
    assert r["acceptance_fit_deg_touching"] == pytest.approx(0.25)  # touching
    assert r["acceptance_bracket_deg"] == pytest.approx([0.25, 1.0])


def test_rings_agree_only_when_brackets_overlap():
    fwd = {"acceptance_deg": ACCS, "rings": [
        _ring((1, 1, 1), [10, 20, 30, 50], [20, 40, 60, 100]),   # bracket 0.25–1.0
        _ring((2, 0, 0), [5, 10, 15, 25], [10, 20, 30, 50])]}    # measured 12 → 0.1–0.7
    v = FV.compare(_cls({(1, 1, 1): 30, (2, 0, 0): 12}), fwd, "Ni")["verdict"]
    assert v["rings_agree"] and v["acceptance_consistent_deg"] == pytest.approx([0.25, 0.7])
    # centre fits differ 2x (old factor-2 test passed this); brackets now disjoint
    fwd["rings"][1] = _ring((2, 0, 0), [5, 6, 7, 9], [5.5, 6.5, 7.5, 9.5])
    v = FV.compare(_cls({(1, 1, 1): 30, (2, 0, 0): 9}), fwd, "Ni")["verdict"]
    assert v["rings_agree"] is False


def test_below_zero_acceptance_is_hidden_overlap():
    fwd = {"acceptance_deg": ACCS, "rings": [_ring((3, 1, 1), [60, 80, 100, 140], [90, 120, 150, 200])]}
    out = FV.compare(_cls({(3, 1, 1): 43}), fwd, "Ni")
    r = out["rings"][0]
    assert r.get("hidden_overlap") and "merged overlapping" in r["note"]
    assert out["verdict"]["hidden_overlap_rings"] == [[3, 1, 1]]


def test_plate_shows_centre_fit_drift_with_beam(tmp_path):
    pytest.importorskip("matplotlib")
    from apexa_workflow_plates import spot_validation_plates
    for name, bv, centre in (("f245", 125, [10, 20, 30, 50]), ("f249", 75, [6, 12, 18, 30]),
                             ("f253", 25, [2, 4, 6, 12])):
        d = tmp_path / name / "spot_validation"          # the layout APEXA writes
        d.mkdir(parents=True)
        fwd = {"acceptance_deg": ACCS, "rings": [_ring((1, 1, 1), centre, [c * 3 for c in centre])]}
        n = 20 if bv == 125 else (15 if bv == 75 else 9)   # centre fit 0.5, 0.75, 1.5 deg
        v = FV.compare(_cls({(1, 1, 1): n}), fwd, "Ni")
        (d / "spot_count_validation.json").write_text(json.dumps(v))
        (d / "forward_job.json").write_text(json.dumps({"beam": {"h_um": 100, "v_um": bv}}))
    plates, finds, tiles, meta = spot_validation_plates(str(tmp_path))
    assert plates and plates[0].png_b64
    titles = " | ".join(f.title for f in finds)
    assert "grows as the beam shrinks" in titles
    assert "One acceptance fits" in titles
