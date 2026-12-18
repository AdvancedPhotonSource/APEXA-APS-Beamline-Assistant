"""n_cpus=-1 takes every idle core; a remote host without activate finds APEXA_MIDAS_BIN."""
import os

import apexa_cpus
from apexa_remote_exec import remote_midas_command


def _fake(stdout):
    return lambda host, cmd, timeout=30: {"stdout": stdout}


def test_idle_cores_remote_subtracts_load():
    n, note = apexa_cpus.auto_cpus(-1, remote_host="chutoro", remote_run=_fake("64\n0.43\n"))
    assert n == 63 and "all idle cores" in note


def test_idle_cores_busy_host_keeps_floor():
    n, _ = apexa_cpus.auto_cpus(-1, remote_host="copland", remote_run=_fake("96\n220.5\n"))
    assert n == 4


def test_idle_cores_local(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 96)
    monkeypatch.setattr(os, "getloadavg", lambda: (10.2, 0, 0))
    assert apexa_cpus.auto_cpus(-1)[0] == 85


def test_zero_still_means_quarter(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 96)
    assert apexa_cpus.auto_cpus(0)[0] == 24


def test_activate_wins(monkeypatch):
    monkeypatch.setenv("APEXA_MIDAS_BIN", "/opt/midas/bin")
    assert remote_midas_command("midas-pipeline run", {"activate": "conda activate m"}) \
        == "conda activate m && midas-pipeline run"


def test_midas_bin_appended_when_no_activate(monkeypatch):
    monkeypatch.setenv("APEXA_MIDAS_BIN", "/home/beams/X/envs/midas/bin/")
    cmd = remote_midas_command("midas-pipeline run", {"host": "chutoro"})
    assert cmd == ('if [ -d /home/beams/X/envs/midas/bin ]; then export '
                   'PATH="$PATH:"/home/beams/X/envs/midas/bin; fi; midas-pipeline run')


def test_no_midas_bin_leaves_command_bare(monkeypatch):
    monkeypatch.delenv("APEXA_MIDAS_BIN", raising=False)
    assert remote_midas_command("midas-pipeline run", None) == "midas-pipeline run"
