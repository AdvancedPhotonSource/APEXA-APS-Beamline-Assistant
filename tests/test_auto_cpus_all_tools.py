"""Every compute tool defaults to an automatic core count (1-ID, Dec 2026)."""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apexa_cpus  # noqa: E402

TOOLS = ["run_ff_hedm_full_workflow", "run_pf_hedm_workflow", "run_nf_hedm_reconstruction",
         "refine_nf_parameters", "run_forward_simulation", "run_nf_forward_simulation",
         "midas_integrate_2d_to_1d", "midas_integrate_series", "midas_batch_integrate",
         "run_gsas_refinement", "run_live_analysis", "run_ff_pipeline"]


def test_helper_rules(monkeypatch):
    monkeypatch.setattr(apexa_cpus.os, "cpu_count", lambda: 96)
    monkeypatch.setattr(apexa_cpus.os, "getloadavg", lambda: (10.0, 0, 0))
    assert apexa_cpus.auto_cpus(6) == (6, "requested")
    assert apexa_cpus.auto_cpus(0)[0] == 24
    assert apexa_cpus.auto_cpus(0, fraction=8, lo=2, hi=8)[0] == 8
    n, note = apexa_cpus.auto_cpus(0, remote_host="copland",
                                   remote_run=lambda h, c, timeout=30: {"stdout": "16\n"})
    assert n == 4 and "host copland" in note


def test_all_midas_tools_default_to_automatic():
    import midas_comprehensive_server as srv
    src = inspect.getsource(srv)
    for name in TOOLS:
        fn = getattr(srv, name)
        fn = getattr(fn, "__wrapped__", fn)
        params = inspect.signature(fn).parameters
        key = "num_cpus" if "num_cpus" in params else "n_cpus"
        assert params[key].default == 0, name
    assert src.count("_cpu_note = _auto_cpus(") >= len(TOOLS) - 1


def test_tomo_and_gsas_default_to_automatic():
    tomo = (Path(__file__).resolve().parents[1] / "tomo_server.py").read_text()
    gsas = (Path(__file__).resolve().parents[1] / "gsas2_server.py").read_text()
    assert "n_cpus: int = 0" in tomo and "auto_cpus(n_cpus)" in tomo
    assert gsas.count("workers: int = 0") == 2 and gsas.count("_auto_workers(workers)") == 2
