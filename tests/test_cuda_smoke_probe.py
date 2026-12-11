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

_REAL_NVML = N._nvml_mismatch


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(N, "_cuda_smoke_cache", None)
    monkeypatch.setattr(N, "_last_cuda_smoke_failure", None)
    monkeypatch.delenv("APEXA_CUDA_SMOKE_TEST", raising=False)
    monkeypatch.delenv("APEXA_CUDA_SMOKE_TIMEOUT", raising=False)
    monkeypatch.setattr(N, "_nvml_mismatch", lambda: None)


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


def test_nvml_mismatch_warns_but_smoke_test_decides(monkeypatch, capsys):
    """copland 10 Dec 2026: nvidia-smi reported a mismatch while NF fits ran fine
    on CUDA; trusting the message sent APEXA's run to 4 CPU cores for hours."""
    _fake_torch(monkeypatch, True)
    _child(monkeypatch, "print('ok')")
    monkeypatch.setattr(N, "_nvml_mismatch",
                        lambda: "nvidia-smi: Failed to initialize NVML: Driver/library version mismatch")
    assert N._has_torch_accelerator() == (True, "cuda")
    assert "version mismatch" in capsys.readouterr().err


def test_nvml_mismatch_and_failing_kernel_is_unusable(monkeypatch):
    _fake_torch(monkeypatch, True)
    _child(monkeypatch, "raise RuntimeError('CUDA error: no kernel image')")
    monkeypatch.setattr(N, "_nvml_mismatch", lambda: "nvidia-smi: mismatch")
    assert N._has_torch_accelerator() == (False, "cuda-unusable")


def test_nvml_probe_parses_nvidia_smi(monkeypatch, tmp_path):
    exe = tmp_path / "nvidia-smi"
    exe.write_text("#!/bin/sh\necho 'Failed to initialize NVML: Driver/library version mismatch'\n"
                   "echo 'NVML library version: 610.43'\nexit 18\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    reason = _REAL_NVML()
    assert reason and "version mismatch" in reason and "reboot" in reason


def test_nvml_probe_healthy_or_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert _REAL_NVML() is None            # no nvidia-smi at all
    exe = tmp_path / "nvidia-smi"
    exe.write_text("#!/bin/sh\necho 'GPU 0: A100'\nexit 0\n")
    exe.chmod(0o755)
    assert _REAL_NVML() is None


def _fake_midas_integrate(monkeypatch, built):
    from types import ModuleType, SimpleNamespace
    pkg = ModuleType("midas_integrate"); pkg.__version__ = "0.4.2"
    params = SimpleNamespace(RMin=0.0, RMax=1151.0, RBinSize=0.25, EtaMin=-180.0,
                             EtaMax=180.0, EtaBinSize=5.0, NrPixelsY=1475,
                             NrPixelsZ=1679, n_r_bins=4606, n_eta_bins=72,
                             validate=lambda: None)
    mods = {
        "midas_integrate": pkg,
        "midas_integrate.params": SimpleNamespace(parse_params=lambda p: params),
        "midas_integrate.detector_mapper": SimpleNamespace(
            build_map=lambda *a, **k: built.append(1)),
        "midas_integrate.bin_io": SimpleNamespace(PixelMap=object),
        "midas_integrate.kernels": SimpleNamespace(build_csr=None, integrate=None,
                                                   profile_1d=None, r_axis=None),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)


def test_cpu_only_integration_defers_to_cpp(monkeypatch, tmp_path):
    """mostafaei_oct26: Pilatus map build ran >300 s single-threaded on CPU."""
    _fake_torch(monkeypatch, False)
    built = []
    _fake_midas_integrate(monkeypatch, built)
    img = tmp_path / "f.tiff"; img.write_bytes(b"x")
    par = tmp_path / "p.txt"; par.write_text("x")
    with pytest.raises(N.MidasEngineUnavailable) as e:
        N.native_integrate_2d_to_1d(image_file=str(img), calibration_file=str(par),
                                    result_folder=str(tmp_path / "out"))
    assert "C++ integrator" in str(e.value.install_hint)
    assert built == []          # never started the slow map build
