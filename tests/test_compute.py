"""Resource-aware planning and batch execution.

The bugs these guard against are the two that motivated the layer:

* routing work to a GPU because one *exists* rather than because it *helps*
  (measured: calibration on an A6000 is 224.7 s vs 230.0 s on CPU, and the
  A6000's float64 rate is 4x below copland's own CPUs);
* planning concurrency from nominal thread counts rather than free resources,
  which left 95 of 96 cores idle for 2.7 hours.
"""
import pytest

import apexa_compute as C


def res(cores=96, load1=0.0, mem_free=1800.0, gpus=1, gpu_free=40.0):
    return C.Resources(
        host="testhost", cores=cores, load1=load1,
        mem_total_gb=2000.0, mem_free_gb=mem_free,
        gpus=[C.GPU(i, f"GPU{i}", 48.0, gpu_free, uuid=f"GPU-fixture-{i}") for i in range(gpus)])


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("APEXA_RESOURCE_DB", str(tmp_path / "resources.sqlite3"))
    monkeypatch.setattr(C, "APEXA_DIR", tmp_path)
    monkeypatch.setattr(C, "PROFILES_JSON", tmp_path / "task_profiles.json")
    monkeypatch.setattr(C, "INVENTORY_JSON", tmp_path / "compute_cache.json")
    yield


# ── the device gate ──────────────────────────────────────────────────────────

def test_gpu_declined_when_measured_no_faster():
    """The headline fix: two idle GPUs present, still CPU."""
    prof = C.TaskProfile(task="calibration", gpu_speedup=1.0, rss_gb=7.0)
    p = C.plan(43, profile=prof, resources=res(gpus=2))
    assert p.device == "cpu"


def test_gpu_used_when_measured_faster():
    prof = C.TaskProfile(task="t", gpu_speedup=8.0, rss_gb=4.0, vram_gb=4.0)
    assert C.plan(10, profile=prof, resources=res(gpus=2)).device.startswith("cuda")


def test_gpu_declined_when_it_would_not_fit():
    prof = C.TaskProfile(task="t", gpu_speedup=8.0, rss_gb=4.0, vram_gb=60.0)
    assert C.plan(10, profile=prof, resources=res(gpu_free=12.0)).device == "cpu"


def test_unmeasured_task_defaults_to_cpu():
    """An unknown task must not inherit optimism about hardware."""
    assert C.DEFAULT_PROFILE.gpu_speedup < C.GPU_MIN_SPEEDUP
    assert C.plan(10, "never-measured", resources=res(gpus=2)).device == "cpu"


# ── concurrency caps ─────────────────────────────────────────────────────────

def test_core_bound_plan_matches_measured_sweet_spot():
    """96 cores idle, 4 threads each, 25% reserve -> 18 workers."""
    prof = C.TaskProfile(task="calibration", threads_per_worker=4, rss_gb=7.0)
    p = C.plan(43, profile=prof, resources=res(load1=0.0))
    assert p.n_workers == 18 and p.threads_per_worker == 4
    assert "cores-bound" in p.reason


def test_load_from_other_users_shrinks_the_plan():
    """copland sat at load 40 from other users during the measurements."""
    prof = C.TaskProfile(task="calibration", threads_per_worker=4, rss_gb=7.0)
    busy = C.plan(43, profile=prof, resources=res(load1=80.0)).n_workers
    idle = C.plan(43, profile=prof, resources=res(load1=0.0)).n_workers
    assert busy < idle and busy >= 1


def test_memory_can_be_the_binding_cap():
    prof = C.TaskProfile(task="hog", threads_per_worker=1, rss_gb=100.0)
    p = C.plan(43, profile=prof, resources=res(mem_free=350.0))
    assert p.n_workers == 2 and "memory-bound" in p.reason  # 25% memory reserve


def test_never_more_workers_than_items():
    prof = C.TaskProfile(task="t", threads_per_worker=1, rss_gb=1.0)
    p = C.plan(3, profile=prof, resources=res())
    assert p.n_workers == 3 and "items-bound" in p.reason


def test_reserve_is_honoured():
    prof = C.TaskProfile(task="t", threads_per_worker=1, rss_gb=1.0)
    greedy = C.plan(999, profile=prof, resources=res(), reserve=0.0).n_workers
    polite = C.plan(999, profile=prof, resources=res(), reserve=0.5).n_workers
    assert polite < greedy


def test_explicit_cap_wins():
    prof = C.TaskProfile(task="t", threads_per_worker=1, rss_gb=1.0)
    p = C.plan(999, profile=prof, resources=res(), max_workers=6)
    assert p.n_workers == 6


def test_internally_parallel_task_is_not_fanned_out():
    """FF/NF already shard via parsl/OMP; two of them would just contend."""
    prof = C.TaskProfile(task="ff", internally_parallel=True)
    p = C.plan(8, profile=prof, resources=res())
    assert p.n_workers == 1 and p.threads_per_worker > 1
    assert "internally" in p.reason


def test_zero_items_is_not_an_error():
    assert C.plan(0, "calibration", resources=res()).n_workers == 0


def test_unreachable_host_plans_conservatively(monkeypatch):
    monkeypatch.setattr(C, "_remote_inventory", lambda *a, **k: None)
    assert C.inventory("nope", force=True).cores == 1
    assert C.plan(1, "calibration", host="nope").n_workers == 0


@pytest.mark.parametrize("free", [0.0, 0.1, 6.9])
def test_insufficient_memory_admits_no_workers(free):
    p = C.plan(4, profile=C.TaskProfile("fit", rss_gb=7), resources=res(mem_free=free))
    assert p.n_workers == 0
    assert "nothing admitted" in p.reason


def test_internally_parallel_engine_requires_memory_too():
    p = C.plan(1, profile=C.TaskProfile("ff", rss_gb=16, internally_parallel=True),
               resources=res(mem_free=2))
    assert p.n_workers == 0


def test_unknown_memory_is_not_unlimited():
    assert C.plan(1, profile=C.TaskProfile("fit", rss_gb=1),
                  resources=C.Resources(cores=32)).n_workers == 0


def test_busy_cpu_does_not_force_one_worker(monkeypatch):
    monkeypatch.setenv("APEXA_BUSY_HOST_FLOOR", "0")
    assert C.plan(1, "calibration", resources=res(load1=100)).n_workers == 0


def test_busy_host_floor_admits_one_light_worker_and_says_so():
    """1-ID-C, Dec 2026: copland at load 94-121/96 from other users refused a
    4-thread calibration for an hour. One light job is admitted, flagged."""
    p = C.plan(1, "calibration", resources=res(load1=121))
    assert (p.n_workers, p.threads_per_worker, p.busy_floor) == (1, 4, True)
    assert p.cpu_budget == 4 and "busy-host floor" in p.reason and "slower" in p.reason
    with C.reserve_worker(p):           # the reservation accepts the floor budget
        pass


def test_busy_host_floor_never_stacks_apexa_jobs_or_ignores_memory(monkeypatch):
    p = C.plan(1, "calibration", resources=res(load1=121))
    with C.reserve_worker(p):
        assert C.plan(1, "calibration", resources=res(load1=121)).n_workers == 0
    assert C.plan(1, "calibration", resources=res(load1=121, mem_free=1.0)).n_workers == 0
    monkeypatch.setenv("APEXA_BUSY_FLOOR_THREADS", "2")
    assert C.plan(1, "calibration", resources=res(load1=121)).threads_per_worker == 2


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("busy_cpus,quota", [(2, 8), (8, 8), (2, 4)])
def test_cpu_admission_measures_the_allocated_cpus(monkeypatch, remote, busy_cpus, quota):
    """Host load 44 cannot consume all eight pinned CPUs; their own usage can."""
    monkeypatch.setenv("APEXA_BUSY_HOST_FLOOR", "0")
    if remote:
        namespace = {}
        exec(C._CPU_PROBE_SRC, namespace)
        sample = namespace["_allocation_load"]
    else:
        sample = C._allocation_load
    allowed = set(range(32, 40))
    before = {i: (1000, 800) for i in range(112)}
    after = {i: (1100, 800 if i in range(32, 32 + busy_cpus) else 900)
             for i in range(112)}
    snapshots = iter([before, after])
    monkeypatch.setitem(sample.__globals__, "_read_cpu_ticks", lambda: next(snapshots))
    monkeypatch.setattr(C.time, "sleep", lambda _: None)
    load, kind = sample(quota, allowed, 112, 44)
    assert kind == "allocation_cpu_usage"
    assert load == pytest.approx(quota * busy_cpus / 8)
    resources = res(cores=quota, load1=load, gpus=0)
    plan = C.plan(1, "calibration", resources=resources)
    assert plan.n_workers == (0 if busy_cpus == 8 else 1)


def test_unrestricted_inventory_retains_the_host_load(monkeypatch):
    monkeypatch.setattr(C, "_read_cpu_ticks", lambda: pytest.fail("No sampling needed"))
    assert C._allocation_load(112, set(range(112)), 112, 120) == (120, "host_load_average")


def test_unknown_allocation_usage_is_not_treated_as_free(monkeypatch):
    def missing():
        raise OSError("proc counters unavailable")
    monkeypatch.setattr(C, "_read_cpu_ticks", missing)
    assert C._allocation_load(8, set(range(32, 40)), 112, 1) == (
        8.0, "allocation_cpu_usage_unavailable")


def test_vram_caps_concurrency_separately_from_host_rss():
    p = C.plan(50, profile=C.TaskProfile("gpu-fit", rss_gb=1, vram_gb=12,
                                       threads_per_worker=1, gpu_speedup=8),
               resources=res(gpus=1, gpu_free=40))
    assert p.device == "cuda:0"
    assert p.n_workers == 2  # 30 GiB after reserve admits two 12 GiB workers
    assert "vram-bound" in p.reason


def test_explicit_gpu_requires_a_known_vram_budget():
    p = C.plan(1, profile=C.TaskProfile("gpu-fit", rss_gb=1),
               resources=res(), device="cuda:0")
    assert p.n_workers == 0
    assert "VRAM profile unknown" in p.reason


def test_competing_worker_lease_is_refused_then_released():
    resources = res(cores=4, mem_free=8, gpus=0)
    profile = C.TaskProfile("fit", threads_per_worker=3, rss_gb=5)
    first = C.plan(1, profile=profile, resources=resources)
    # Both callers can form a plan before either one reserves capacity.
    second = C.plan(1, profile=profile, resources=resources)
    with C.reserve_worker(first):
        assert C.plan(1, profile=profile, resources=resources).n_workers == 0
        with pytest.raises(C.ResourceUnavailable):
            with C.reserve_worker(second):
                pytest.fail("competing worker must not start")
    with C.reserve_worker(second):
        pass
    assert C._reserved("")["cpu"] == 0


def test_automatic_gpu_selection_avoids_an_already_leased_device():
    resources = res(cores=16, mem_free=64, gpus=2, gpu_free=20)
    profile = C.TaskProfile("fit", threads_per_worker=2, rss_gb=1, vram_gb=12, gpu_speedup=4)
    first = C.plan(1, profile=profile, resources=resources)
    with C.reserve_worker(first):
        second = C.plan(1, profile=profile, resources=resources)
        assert first.device != second.device


def test_gpu_inventory_respects_cuda_visibility_and_remaps_logical_index(monkeypatch):
    devices = [C.GPU(0, "first", 48, 40, uuid="GPU-aaa"),
               C.GPU(2, "second", 48, 32, uuid="GPU-bbb")]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2")
    visible = C._visible_gpus(devices)
    assert len(visible) == 1
    assert visible[0].index == 0 and visible[0].uuid == "GPU-bbb"
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    assert C._visible_gpus(devices) == []
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "MIG-unqualified")
    assert C._visible_gpus(devices) == []


def test_child_is_pinned_to_the_admitted_physical_gpu():
    p = C.ExecutionPlan(device="cuda:2", gpu_uuid="GPU-qualified", threads_per_worker=3)
    base = {"CUDA_VISIBLE_DEVICES": "0,1,2"}
    child = C.worker_env(p, base)
    assert child["CUDA_VISIBLE_DEVICES"] == "GPU-qualified"
    assert p.child_device == "cuda:0"
    assert base["CUDA_VISIBLE_DEVICES"] == "0,1,2"


# ── execution ────────────────────────────────────────────────────────────────

def _plan(n_workers):
    return C.ExecutionPlan(n_workers=n_workers, threads_per_worker=1)


@pytest.mark.parametrize("workers", [1, 4])
def test_results_come_back_in_input_order(workers):
    """Completion order is not input order; outputs must not depend on timing."""
    items = list(range(12))
    out = C.run_batch(items, lambda i: {"status": "success", "i": i},
                      _plan(workers), progress=False)
    assert [r["i"] for r in out.records] == items


@pytest.mark.parametrize("workers", [1, 4])
def test_a_crashing_item_never_aborts_the_batch(workers):
    def fn(i):
        if i == 5:
            raise RuntimeError("boom")
        return {"status": "success", "i": i}
    out = C.run_batch(list(range(10)), fn, _plan(workers), progress=False)
    assert len(out.records) == 10
    assert out.n_ok == 9 and out.n_fail == 1
    assert "boom" in out.records[5]["error"]


def test_empty_batch():
    out = C.run_batch([], lambda x: x, _plan(4), progress=False)
    assert out.records == [] and out.n_ok == 0


def test_worker_env_pins_every_thread_runtime():
    """Without this, N workers each spawn N_cores BLAS threads and thrash."""
    env = C.worker_env(C.ExecutionPlan(n_workers=12, threads_per_worker=4), base={})
    for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                "NUMBA_NUM_THREADS"):
        assert env[var] == "4"


# ── profiles ─────────────────────────────────────────────────────────────────

def test_measured_calibration_profile_is_shipped():
    p = C.profile_for("calibration")
    assert p.gpu_speedup == 1.0 and p.threads_per_worker == 4
    assert p.rss_gb == pytest.approx(7.0)
    assert "copland" in p.measured_on


def test_saved_profile_overrides_the_builtin():
    C.save_profile(C.TaskProfile(task="calibration", gpu_speedup=9.0))
    assert C.profile_for("calibration").gpu_speedup == 9.0


def test_builtin_survives_a_partial_override():
    C.save_profile(C.TaskProfile(task="calibration", gpu_speedup=9.0, rss_gb=7.0))
    assert C.profile_for("calibration").threads_per_worker == 4


def test_corrupt_profile_file_falls_back_to_builtins():
    C.PROFILES_JSON.write_text("{not json", encoding="utf-8")
    assert C.profile_for("calibration").threads_per_worker == 4


# ── server integration: the measured device gate ─────────────────────────────

def test_pick_compute_target_declines_gpu_for_a_measured_task(monkeypatch):
    """With task= supplied, a measured no-benefit profile beats 'a GPU exists'."""
    import midas_comprehensive_server as M
    monkeypatch.setattr(M, "_local_accelerator", lambda: (True, "cuda"))
    t = M._pick_compute_target(43, 8.3, task="calibration")
    assert t["target"] == "local-cpu" and "measured" in t["reason"]


def test_pick_compute_target_does_not_assume_unmeasured_gpu_benefit(monkeypatch):
    """Unknown workloads stay on CPU until a measured profile establishes benefit."""
    import midas_comprehensive_server as M
    monkeypatch.setattr(M, "_local_accelerator", lambda: (True, "cuda"))
    assert M._pick_compute_target(43, 8.3)["target"] == "local-cpu"


def test_calibration_device_resolution(monkeypatch):
    import midas_comprehensive_server as M
    monkeypatch.delenv("APEXA_MIDAS_DEVICE", raising=False)
    assert M._resolve_calib_device("cuda:1") == "cuda:1"          # explicit wins
    monkeypatch.setenv("APEXA_MIDAS_DEVICE", "cpu")
    assert M._resolve_calib_device("") == "cpu"                   # env honoured
    assert M._resolve_calib_device("auto") in ("cpu", "cuda", "mps") or \
        M._resolve_calib_device("auto").startswith("cuda:")       # auto resolves


def test_few_items_share_the_spare_cores(monkeypatch):
    """4 frames on an idle 96-core host: not 4 x 4 threads with 80 cores idle."""
    monkeypatch.delenv("APEXA_MAX_THREADS_PER_WORKER", raising=False)
    prof = C.TaskProfile(task="calibration", threads_per_worker=4, rss_gb=7.0)
    p = C.plan(4, profile=prof, resources=res(load1=0.0), spread_spare=True)
    assert p.n_workers == 4 and p.threads_per_worker == 16
    monkeypatch.setenv("APEXA_MAX_THREADS_PER_WORKER", "8")
    assert C.plan(4, profile=prof, resources=res(load1=0.0),
                  spread_spare=True).threads_per_worker == 8
    # a full host keeps the measured per-worker count
    assert C.plan(43, profile=prof, resources=res(load1=0.0),
                  spread_spare=True).threads_per_worker == 4
    # a worker re-planning inside a batch never spreads
    assert C.plan(1, profile=prof, resources=res(load1=0.0)).threads_per_worker == 4
