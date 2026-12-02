"""CUDA smoke test gating the native PyTorch integrator.

Incident (copland, Dec 2026): driver/library version mismatch — torch said
cuda was available, the native integrator was chosen and hung >20 min instead
of falling back to the C++ integrator. `_has_torch_accelerator` must now only
report CUDA after a real (subprocess, time-bounded) workload succeeds.

torch is mocked via sys.modules; the probe child runs stand-in code, so these
tests need no GPU and no torch.
"""
import sys
import time
import types

import pytest

import apexa_midas_native as N


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(N, "_cuda_smoke_cache", None)
    monkeypatch.setattr(N, "_last_cuda_smoke_failure", None)
    monkeypatch.delenv("APEXA_CUDA_SMOKE_TEST", raising=False)
    monkeypatch.delenv("APEXA_CUDA_SMOKE_TIMEOUT", raising=False)


def _fake_torch(monkeypatch, cuda_available: bool):
    torch = types.ModuleType("torch")
    torch.cuda = types.SimpleNamespace(is_available=lambda: cuda_available)
    torch.backends = types.SimpleNamespace(
        mps=types.SimpleNamespace(is_available=lambda: False,
                                  is_built=lambda: False))
    monkeypatch.setitem(sys.modules, "torch", torch)


def _child(monkeypatch, code: str):
    monkeypatch.setattr(N, "_CUDA_SMOKE_CODE", code)


def test_cuda_available_and_working(monkeypatch):
    _fake_torch(monkeypatch, True)
    _child(monkeypatch, "print('ok')")
    assert N._has_torch_accelerator() == (True, "cuda")
    assert N.cuda_smoke_failure() is None


def test_cuda_available_but_failing(monkeypatch, capsys):
    _fake_torch(monkeypatch, True)
    _child(monkeypatch,
           "raise RuntimeError('Driver/library version mismatch')")
    assert N._has_torch_accelerator() == (False, "cuda-unusable")
    reason = N.cuda_smoke_failure()
    assert "version mismatch" in reason
    err = capsys.readouterr().err
    assert "CUDA reported available but failed a smoke test" in err
    assert "using the C++ integrator" in err
    assert "version mismatch" in N._cuda_unusable_detail("cuda-unusable")


def test_cuda_available_but_hanging(monkeypatch):
    _fake_torch(monkeypatch, True)
    monkeypatch.setenv("APEXA_CUDA_SMOKE_TIMEOUT", "1")
    _child(monkeypatch, "import time; time.sleep(60)")
    t0 = time.monotonic()
    assert N._has_torch_accelerator() == (False, "cuda-unusable")
    assert time.monotonic() - t0 < 8
    assert "timed out" in N.cuda_smoke_failure()


def test_cuda_unavailable_never_probes(monkeypatch):
    _fake_torch(monkeypatch, False)

    def boom(_t):
        raise AssertionError("probe must not run when CUDA is unavailable")
    monkeypatch.setattr(N, "_run_cuda_smoke_subprocess", boom)
    assert N._has_torch_accelerator() == (False, "cpu")


def test_result_cached_per_process(monkeypatch):
    _fake_torch(monkeypatch, True)
    calls = []

    def probe(_t):
        calls.append(1)
        return False, "boom"
    monkeypatch.setattr(N, "_run_cuda_smoke_subprocess", probe)
    for _ in range(3):
        assert N._has_torch_accelerator() == (False, "cuda-unusable")
    assert len(calls) == 1


def test_env_override_skips_probe(monkeypatch):
    _fake_torch(monkeypatch, True)
    monkeypatch.setenv("APEXA_CUDA_SMOKE_TEST", "0")

    def boom(_t):
        raise AssertionError("probe must be skipped")
    monkeypatch.setattr(N, "_run_cuda_smoke_subprocess", boom)
    assert N._has_torch_accelerator() == (True, "cuda")


def test_real_probe_code_is_valid_python():
    compile(N._CUDA_SMOKE_CODE, "<cuda-smoke>", "exec")
