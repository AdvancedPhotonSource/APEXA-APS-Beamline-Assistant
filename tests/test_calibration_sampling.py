"""Sampling defaults must not turn an omitted field into division by zero."""
from types import SimpleNamespace

import pytest

from _calibrate_runner import calibration_sampling_defaults


def test_sparse_template_uses_calibration_defaults_and_records_them(tmp_path):
    path = tmp_path / "template.txt"
    path.write_text("SpaceGroup 225\n# RBinSize 0 is only a comment\n")
    parsed = SimpleNamespace(RBinSize=0., EtaBinSize=5., pxY=100.)
    notes = calibration_sampling_defaults(
        parsed, path, SimpleNamespace(RBinSize=.25, EtaBinSize=5.))
    assert parsed.RBinSize == .25 and parsed.EtaBinSize == 5.
    assert parsed.pxY == 100.  # Never infer or repair the physical scale.
    assert len(notes) == 2 and "RBinSize omitted" in notes[0]


def test_explicit_sampling_is_preserved(tmp_path):
    path = tmp_path / "template.txt"
    path.write_text("RBinSize .125 # px\nEtaBinSize 2\n")
    parsed = SimpleNamespace()
    assert calibration_sampling_defaults(
        parsed, path, SimpleNamespace(RBinSize=.25, EtaBinSize=5.)) == []
    assert parsed.RBinSize == .125 and parsed.EtaBinSize == 2.


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "bad", ""])
@pytest.mark.parametrize("key", ["RBinSize", "EtaBinSize"])
def test_explicit_invalid_sampling_is_refused(tmp_path, key, value):
    path = tmp_path / "template.txt"
    path.write_text(f"{key} {value}\n")
    with pytest.raises(ValueError, match=f"{key} must be"):
        calibration_sampling_defaults(
            SimpleNamespace(), path, SimpleNamespace(RBinSize=.25, EtaBinSize=5.))
