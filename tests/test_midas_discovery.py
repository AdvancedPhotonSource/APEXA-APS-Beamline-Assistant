"""MIDAS install discovery must not hang server startup or probe other accounts' homes.

Regression for copland, Dec 2026: with an invalid MIDAS_PATH, startup enumerated
/home/beams/S*USER and froze for minutes on a stat() of an unresponsive NFS share.
"""
import pathlib
import time

import midas_comprehensive_server as mcs


def test_probe_within_returns_value_or_none_on_timeout():
    assert mcs._probe_within(lambda: 42, 1.0) == 42
    assert mcs._probe_within(lambda: time.sleep(2), 0.1) is None
    assert mcs._probe_within(lambda: 1 / 0, 1.0) is False


def test_discovery_does_not_probe_other_accounts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MIDAS_PATH", str(tmp_path / "missing_midas"))
    monkeypatch.chdir(tmp_path)
    probed = []
    real_exists = pathlib.Path.exists

    def recording_exists(self, *a, **k):
        probed.append(str(self))
        return real_exists(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "exists", recording_exists)
    mcs.find_midas_installation()
    assert not [p for p in probed if p.startswith("/home/beams/")], probed


def test_unresponsive_path_does_not_block_startup(tmp_path, monkeypatch):
    slow = tmp_path / "slow_share" / "MIDAS"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MIDAS_PATH", str(slow))
    monkeypatch.setenv("APEXA_FS_PROBE_TIMEOUT", "0.2")
    monkeypatch.chdir(tmp_path)
    real_exists = pathlib.Path.exists

    def hanging_exists(self, *a, **k):
        if str(self).startswith(str(slow)):
            time.sleep(5)
        return real_exists(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "exists", hanging_exists)
    start = time.monotonic()
    mcs.find_midas_installation()
    assert time.monotonic() - start < 3.0
