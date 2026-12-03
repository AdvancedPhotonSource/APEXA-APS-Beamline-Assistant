"""device="auto" is resolved before reaching MIDAS NF (torch.device rejects "auto")."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import midas_comprehensive_server as srv  # noqa: E402


def test_auto_resolves_to_cpu_without_working_cuda(monkeypatch):
    monkeypatch.setattr(srv, "_local_accelerator", lambda: (False, "cpu"))
    assert srv._concrete_device("auto", "t") == "cpu"
    monkeypatch.setattr(srv, "_local_accelerator", lambda: (True, "mps"))
    assert srv._concrete_device("auto", "t") == "cpu"      # NF uses float64; no MPS


def test_auto_resolves_to_cuda_when_it_works_and_explicit_wins(monkeypatch):
    monkeypatch.setattr(srv, "_local_accelerator", lambda: (True, "cuda"))
    assert srv._concrete_device("auto", "t") == "cuda"
    assert srv._concrete_device("cpu", "t") == "cpu"


def test_both_nf_tools_resolve_before_dispatch():
    import inspect
    for fn in (srv.run_nf_hedm_reconstruction, srv.refine_nf_parameters):
        src = inspect.getsource(getattr(fn, "__wrapped__", fn))
        assert "_concrete_device(device" in src
