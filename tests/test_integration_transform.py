"""ImTransOpt travels from the calibration to integration (1-ID-C, Dec 2026)."""
import json

import midas_comprehensive_server as S


def _params(p, extra=""):
    p.write_text("Lsd 988946\nBC 1442.5 1409.1\nWavelength 0.202153\npx 150\n"
                 "NrPixelsY 2880\nNrPixelsZ 2880\n" + extra)
    return p


def test_merge_writes_the_transform_the_fit_applied(tmp_path):
    t = _params(tmp_path / "template.txt", "SpaceGroup 225\n")
    pt = _params(tmp_path / "paramstest.txt", "ty -0.39\n")
    out, notes = S._merge_refined_params(t, pt, tmp_path / "refined.txt", im_trans=[2])
    assert S._read_param_value(tmp_path / "refined.txt", "ImTransOpt") == "2"
    assert any("ImTransOpt 2 written" in n for n in notes)


def test_integration_takes_the_transform_from_the_calibration_manifest(tmp_path):
    p = _params(tmp_path / "refined_MIDAS_params_v2.txt")
    (tmp_path / "APEXA_calibration.json").write_text(json.dumps(
        {"refined_param_file": str(p), "im_trans_applied": [2]}))
    codes, src = S._transform_for_params(p)
    assert codes == ["2"] and "APEXA_calibration.json" in src
    q = _params(tmp_path / "other.txt", "ImTransOpt 1\n")
    assert S._transform_for_params(q) == (["1"], "other.txt")


def test_integrator_fatal_line_is_found_in_its_log(tmp_path):
    (tmp_path / "stdout").mkdir()
    (tmp_path / "stdout" / "x.zip_integrator_out.csv").write_text(
        "Number of bytes read: 27367\nNrTransOpt: 1\n"
        "TransformationOptions can only be 0, 1, 2.\nExiting.\n")
    lines = S._integrator_fatal_lines(tmp_path, "", "", since=0)
    assert "TransformationOptions can only be 0, 1, 2." in lines and "Exiting." in lines
