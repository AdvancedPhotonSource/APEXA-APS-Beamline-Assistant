"""Resource-aware execution: how many workers, how many threads, which device.

The failure this exists to prevent
----------------------------------
APEXA under-uses the hardware it runs on. Measured on copland (96 cores, 2 TB
RAM, 2x RTX A6000) against the real 43-frame VarexD rotation series:

    one calibration, CPU 48 threads  230.0 s
    one calibration, CPU  4 threads  221.1 s
    one calibration, GPU (A6000)     224.7 s

A single four-stage fit is **not compute-bound**: four threads match 48, and the
GPU matches both. It occupies roughly one effective core and ~7 GB. So 43 frames
ran serially for ~2.7 hours while 95 cores and two GPUs sat idle.

Fan-out is the entire win, and it was measured too:

    1 concurrent  225 s  (1.0x)
    4 concurrent  250 s  (3.6x)
   12 concurrent  317 s  (8.5x)

-> 43 frames in ~19 minutes instead of 2.7 hours.

What was missing
----------------
``_pick_compute_target()`` decides **where one job runs** and has no concept of
**how many run at once** — the axis that actually mattered. Worse, its rule
"local accelerator present -> use the GPU" is wrong for this workload: the A6000
is no faster here, and its float64 throughput (0.56 TFLOP/s measured) is 4x
*below* copland's own CPUs (2.33 TFLOP/s). A layer that infers "GPU exists, so
use it" produces a slower run and an idle machine at the same time.

The design
----------
Three facts decide a plan, and two of the three are *measured, never assumed*:

1. **Inventory** — what the host actually has free right now.
2. **TaskProfile** — how this particular task behaves (effective cores, memory,
   whether a GPU helps *at all*). Unmeasured tasks default to
   ``gpu_speedup=1.0``, i.e. no benefit, so the layer never routes to a GPU on
   the mere evidence that one exists.
3. **Politeness** — beamline hosts are shared. copland sat at load 40 from other
   users during the measurements above. Plans are made against *currently free*
   resources with a reserve held back.

The same planner handles opposite strategies because the *profile* differs, not
the code: calibration (``effective_cores=1``) fans out wide, while FF
reconstruction (``internally_parallel=True``, it already shards through
parsl/OMP) correctly gets exactly one worker with many threads.
"""
from __future__ import annotations

import json
import math
import os
import shlex
import subprocess
import csv
import io
import inspect
from contextlib import contextmanager
from contextvars import ContextVar
import sys
import time
from dataclasses import dataclass, asdict, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

APEXA_DIR      = Path(os.environ.get("APEXA_HOME", str(Path.home() / ".apexa")))
PROFILES_JSON  = APEXA_DIR / "task_profiles.json"
INVENTORY_JSON = APEXA_DIR / "compute_cache.json"

#: Inventory is cached for the same reason apexa_network caches reachability: a
#: probe on the hot path is how APEXA once hung on a beamline host. Short enough
#: that a machine filling up with other users' work is noticed within a batch.
INVENTORY_TTL_S = 120

#: Fraction of the machine to leave for everyone else. Beamline analysis hosts
#: are shared; taking every core is antisocial and gets APEXA throttled socially
#: long before it gets throttled technically.
DEFAULT_RESERVE = float(os.environ.get("APEXA_COMPUTE_RESERVE", "0.25"))

#: A GPU must be convincingly faster before we pay the transfer and the risk of
#: a second code path. 1.0 means "measured as no better than CPU".
GPU_MIN_SPEEDUP = float(os.environ.get("APEXA_GPU_MIN_SPEEDUP", "1.25"))


# ── inventory ────────────────────────────────────────────────────────────────

@dataclass
class GPU:
    index: int
    name: str
    mem_total_gb: float
    mem_free_gb: float
    util_pct: float = 0.0
    uuid: str = ""


@dataclass
class Resources:
    host: str = ""
    cores: int = 1
    load1: float = 0.0
    mem_total_gb: float = 0.0
    mem_free_gb: float = 0.0
    gpus: List[GPU] = field(default_factory=list)
    source: str = "local"
    cpu_load_kind: str = "host_load_average"

    @property
    def free_cores(self) -> float:
        """Cores not already busy; zero means no capacity can be admitted.

        Unrestricted hosts use the one-minute load average. A restricted CPU
        allocation uses busy CPU-equivalents measured on its allowed CPUs;
        subtracting whole-host load from that smaller allocation mixes scopes.
        """
        return max(0.0, float(self.cores) - max(0.0, self.load1))

    def describe(self) -> str:
        g = f", {len(self.gpus)} GPU" + ("s" if len(self.gpus) != 1 else "") if self.gpus else ", no GPU"
        metric = "load" if self.cpu_load_kind == "host_load_average" else "busy CPU-equivalents"
        return (f"{self.host or 'local'}: {self.cores} cores "
                f"({self.free_cores:.0f} free, {metric} {self.load1:.1f}), "
                f"{self.mem_free_gb:.0f}/{self.mem_total_gb:.0f} GB free{g}")


def _darwin_correction(load1: float, cores: int):
    """macOS: busy cores from CPU idle time, free memory from the kernel's own level.

    On macOS the load average counts threads blocked in I/O and sync daemons: a
    Mac 75% idle read load 197 on 10 cores, so cores - load1 admitted nothing.
    psutil's `available` also ignores memory the compressor can reclaim (6 GB
    "available" while the kernel reported 40% free). Linux hosts are unchanged.
    """
    if sys.platform != "darwin":
        return load1, None
    try:
        import psutil
        load1 = cores * psutil.cpu_percent(interval=0.5) / 100.0
    except Exception:
        pass
    try:
        pct = float(subprocess.run(["sysctl", "-n", "kern.memorystatus_level"], capture_output=True,
                                   text=True, timeout=2).stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        pct = None
    return load1, pct


def _read_cpu_ticks():
    """Per-logical-CPU (total, idle) counters; guest time is already in user time."""
    result = {}
    for line in Path("/proc/stat").read_text().splitlines():
        fields = line.split()
        if not fields or not fields[0].startswith("cpu") or not fields[0][3:].isdigit():
            continue
        values = list(map(int, fields[1:9]))
        if len(values) < 4:
            raise ValueError("Incomplete per-CPU counters")
        result[int(fields[0][3:])] = (sum(values), values[3] + (values[4] if len(values) > 4 else 0))
    return result


def _allocation_load(cores, allowed, host_cores, host_load):
    """Match busy-capacity units to the affinity/quota-limited core count."""
    if cores >= host_cores and len(allowed) >= host_cores:
        return host_load, "host_load_average"
    try:
        before = _read_cpu_ticks()
        time.sleep(0.1)
        after = _read_cpu_ticks()
        busy = []
        for cpu in allowed:
            total = after[cpu][0] - before[cpu][0]
            idle = after[cpu][1] - before[cpu][1]
            if total <= 0 or idle < 0 or idle > total:
                raise ValueError("Invalid per-CPU counter delta")
            busy.append(1.0 - idle / total)
        if not busy:
            raise ValueError("Empty CPU affinity")
        return cores * sum(busy) / len(busy), "allocation_cpu_usage"
    except (OSError, ValueError, KeyError):
        # Missing allocation telemetry is not evidence that its CPUs are idle.
        return float(cores), "allocation_cpu_usage_unavailable"


# Embed the same dependency-free helpers in the remote probe, so its scope
# arithmetic cannot diverge from the local inventory implementation.
_CPU_PROBE_SRC = ("import time\nfrom pathlib import Path\n" + inspect.getsource(_read_cpu_ticks)
                  + "\n" + inspect.getsource(_allocation_load))

#: Dependency-free inventory for data hosts. NVIDIA telemetry uses nvidia-smi,
#: not importing a heavyweight tensor runtime just to populate a resource badge.
_PROBE_SRC = _CPU_PROBE_SRC + r'''
import csv, io, json, os, subprocess
d = {"cores": os.cpu_count() or 1, "load1": os.getloadavg()[0], "gpus": []}
host_cores = d["cores"]
allowed = set(range(host_cores))
try:
    allowed = os.sched_getaffinity(0)
    d["cores"] = min(d["cores"], len(allowed))
except (AttributeError, OSError):
    pass
d["load1"], d["cpu_load_kind"] = _allocation_load(d["cores"], allowed, host_cores, d["load1"])
try:
    for line in open("/proc/meminfo"):
        k, v = line.split(":")[0], line.split()[1]
        if k == "MemTotal": d["mem_total_gb"] = int(v) / 1048576
        elif k == "MemAvailable": d["mem_free_gb"] = int(v) / 1048576
except OSError:
    pass
try:
    r = subprocess.run(["nvidia-smi", "--query-gpu=index,name,memory.total,memory.free,utilization.gpu,uuid",
                        "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=2)
    if r.returncode == 0:
        for row in csv.reader(io.StringIO(r.stdout)):
            i, name, total, free, util, uuid = [v.strip() for v in row]
            d["gpus"].append({"index": int(i), "name": name,
                              "mem_total_gb": float(total) / 1024,
                              "mem_free_gb": float(free) / 1024, "util_pct": float(util), "uuid": uuid})
except (OSError, ValueError, subprocess.SubprocessError):
    pass
visible = os.environ.get("CUDA_VISIBLE_DEVICES")
if visible is None:
    visible = os.environ.get("SLURM_STEP_GPUS", os.environ.get("SLURM_JOB_GPUS"))
if visible is not None:
    selected = []
    for logical, token in enumerate(visible.split(",")):
        token = token.strip()
        matches = [g for g in d["gpus"] if (token.isdigit() and g["index"] == int(token))
                   or (token.startswith("GPU-") and g["uuid"].startswith(token))]
        if len(matches) != 1:
            selected = []
            break
        selected.append(dict(matches[0], index=logical))
    d["gpus"] = selected
print(json.dumps(d))
'''


def _visible_gpus(gpus: List[GPU]) -> List[GPU]:
    """Respect scheduler/CUDA visibility and return CUDA logical device indices."""
    visible = os.environ.get("CUDA_VISIBLE_DEVICES")
    if visible is None:
        visible = os.environ.get("SLURM_STEP_GPUS", os.environ.get("SLURM_JOB_GPUS"))
    if visible is None:
        return gpus
    if not visible.strip() or visible.strip() == "-1":
        return []
    selected = []
    for logical, token in enumerate(visible.split(",")):
        token = token.strip()
        matches = [g for g in gpus if (token.isdigit() and g.index == int(token))
                   or (token.startswith("GPU-") and g.uuid and g.uuid.startswith(token))]
        if len(matches) != 1:
            # MIG/unknown identifiers need qualified telemetry; never expose
            # an unrelated physical GPU just because the query found it.
            return []
        selected.append(replace(matches[0], index=logical))
    return selected


def _local_inventory() -> Resources:
    host_cores = cores = os.cpu_count() or 1
    allowed = set(range(host_cores))
    try:
        allowed = os.sched_getaffinity(0)
        cores = min(cores, len(allowed))
    except (AttributeError, OSError):
        pass
    try:
        allocation = int(os.environ.get("SLURM_CPUS_PER_TASK", "0"))
        if allocation > 0:
            cores = min(cores, allocation)
    except ValueError:
        pass
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            cores = min(cores, max(1, math.floor(int(quota) / int(period))))
    except (OSError, ValueError, ZeroDivisionError):
        pass
    try:
        load1 = os.getloadavg()[0]
    except (OSError, AttributeError):
        load1 = 0.0
    load1, darwin_mem_pct = _darwin_correction(load1, cores)
    cpu_load_kind = "host_load_average" if sys.platform != "darwin" else "cpu_usage"
    if sys.platform.startswith("linux"):
        load1, cpu_load_kind = _allocation_load(cores, allowed, host_cores, load1)
    mem_total = mem_free = 0.0
    try:
        import psutil
        vm = psutil.virtual_memory()
        mem_total, mem_free = vm.total / 2**30, vm.available / 2**30
        if darwin_mem_pct is not None:
            mem_free = max(mem_free, mem_total * darwin_mem_pct / 100.0)
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        if limit != "max":
            usage = int(Path("/sys/fs/cgroup/memory.current").read_text())
            mem_total = min(mem_total, int(limit) / 2**30)
            mem_free = min(mem_free, max(0, int(limit) - usage) / 2**30)
    except (OSError, ValueError, ImportError):
        pass
    gpus: List[GPU] = []
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,memory.total,memory.free,utilization.gpu,uuid",
             "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=2)
        if r.returncode == 0:
            for row in csv.reader(io.StringIO(r.stdout)):
                i, name, total, free, util, uuid = [v.strip() for v in row]
                gpus.append(GPU(int(i), name, float(total) / 1024,
                                float(free) / 1024, float(util), uuid))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    gpus = _visible_gpus(gpus)
    return Resources("", cores, load1, mem_total, mem_free, gpus, "local", cpu_load_kind)


def _remote_inventory(host: str, python: str = "") -> Optional[Resources]:
    """One SSH round trip. Returns None when the host cannot be probed."""
    try:
        from apexa_remote_exec import remote_run, host_record
    except Exception:
        return None
    interp = python
    if not interp:
        try:
            rec = host_record(host) or {}
            mp = rec.get("midas_path") or ""
            interp = f"{mp}/python" if mp else "python3"
        except Exception:
            interp = "python3"
    cmd = f"{shlex.quote(interp)} -c {shlex.quote(_PROBE_SRC)}"
    try:
        r = remote_run(host, cmd, timeout=30)          # never raises, by contract
    except Exception:
        return None
    if not r.get("success"):
        return None
    try:
        d = json.loads((r.get("stdout") or "").strip().splitlines()[-1])
    except Exception:
        return None
    return Resources(host=host, cores=int(d.get("cores", 1)),
                     load1=float(d.get("load1", 0.0)),
                     mem_total_gb=float(d.get("mem_total_gb", 0.0)),
                     mem_free_gb=float(d.get("mem_free_gb", 0.0)),
                     gpus=[GPU(**g) for g in d.get("gpus", [])],
                     source="remote", cpu_load_kind=d.get("cpu_load_kind", "host_load_average"))


def inventory(host: str = "", *, force: bool = False,
              ttl: int = INVENTORY_TTL_S) -> Resources:
    """What ``host`` ("" = local) has available, from cache unless stale."""
    key = host or "__local__"
    if not force:
        try:
            blob = json.loads(INVENTORY_JSON.read_text(encoding="utf-8"))
            hit = blob.get(key)
            if hit and (time.time() - float(hit.get("at", 0))) < ttl:
                r = hit["res"]
                return Resources(host=r["host"], cores=r["cores"], load1=r["load1"],
                                 mem_total_gb=r["mem_total_gb"],
                                 mem_free_gb=r["mem_free_gb"],
                                 gpus=[GPU(**g) for g in r["gpus"]],
                                 source=r.get("source", "cache"),
                                 cpu_load_kind=r.get("cpu_load_kind", "host_load_average"))
        except Exception:
            pass
    res = (_remote_inventory(host) if host else _local_inventory())
    if res is None:                     # unreachable: a conservative stand-in,
        res = Resources(host=host, cores=1, source="unreachable")   # not admissible
    try:
        APEXA_DIR.mkdir(parents=True, exist_ok=True)
        blob = {}
        if INVENTORY_JSON.exists():
            try:
                blob = json.loads(INVENTORY_JSON.read_text(encoding="utf-8"))
            except Exception:
                blob = {}
        blob[key] = {"at": time.time(), "res": asdict(res)}
        INVENTORY_JSON.write_text(json.dumps(blob, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass                            # a read-only home must never be fatal
    return res


# ── task profiles ────────────────────────────────────────────────────────────

@dataclass
class TaskProfile:
    """How one work item of a given task behaves. Measured, not assumed."""

    task: str
    #: Cores a single item can actually keep busy. Calibration measured ~1:
    #: 4 threads (221.1 s) matched 48 threads (230.0 s).
    effective_cores: float = 1.0
    #: Threads to give each worker. Not the same as effective_cores — calibration
    #: is fastest at 4 even though it only *uses* about one, and a 2-thread run
    #: was pathologically slow (12 concurrent failed to finish in 600 s).
    threads_per_worker: int = 4
    #: Peak RSS per worker, GB. Calibration measured ~7.
    rss_gb: float = 2.0
    #: Measured GPU wall-time ratio (cpu/gpu). 1.0 == no benefit, which is the
    #: DEFAULT for anything unmeasured, and what calibration actually measured
    #: (224.7 s GPU vs 230.0 s CPU).
    gpu_speedup: float = 1.0
    #: Measured peak GPU memory, distinct from host RSS. Zero means unknown.
    vram_gb: float = 0.0
    #: True for tasks that already shard internally (FF/NF via parsl/OMP). The
    #: planner then returns ONE worker with many threads instead of fanning out.
    internally_parallel: bool = False
    #: Provenance, so a stale profile is recognisable.
    measured_on: str = ""
    measured_at: str = ""
    note: str = ""


#: Seeded from the measurements in the module docstring. Everything absent here
#: falls back to DEFAULT_PROFILE, which assumes no GPU benefit on purpose.
BUILTIN_PROFILES: Dict[str, TaskProfile] = {
    "calibration": TaskProfile(
        task="calibration", effective_cores=1.0, threads_per_worker=4, rss_gb=7.0,
        gpu_speedup=1.0, internally_parallel=False,
        measured_on="copland", measured_at="2026-10-14",
        note=("43-frame VarexD series: 4 threads 221.1 s == 48 threads 230.0 s == "
              "A6000 224.7 s. Fan-out 1/4/12 -> 225/250/317 s (8.5x at 12).")),
    "integration": TaskProfile(
        task="integration", effective_cores=2.0, threads_per_worker=4, rss_gb=3.0,
        gpu_speedup=1.0, note="inherits the pre-existing n_parallel behaviour"),
    "ff_reconstruction": TaskProfile(
        task="ff_reconstruction", effective_cores=0.0, threads_per_worker=0,
        rss_gb=16.0, internally_parallel=True,
        note="shards itself via midas-pipeline parsl/OMP; must NOT be fanned out"),
    "nf_reconstruction": TaskProfile(
        task="nf_reconstruction", effective_cores=0.0, threads_per_worker=0,
        rss_gb=16.0, internally_parallel=True,
        note="same as FF: internally parallel"),
}

DEFAULT_PROFILE = TaskProfile(task="unknown", note="unmeasured; assumes no GPU benefit")


def load_profiles() -> Dict[str, TaskProfile]:
    """Built-ins overlaid with anything ``benchmark`` has measured on this host."""
    out = {k: v for k, v in BUILTIN_PROFILES.items()}
    try:
        raw = json.loads(PROFILES_JSON.read_text(encoding="utf-8"))
    except Exception:
        return out
    for key, body in (raw or {}).items():
        if not isinstance(body, dict):
            continue
        fields = {k: v for k, v in body.items() if k in TaskProfile.__dataclass_fields__}
        fields.pop("task", None)
        base = out.get(key)
        try:
            out[key] = replace(base, **fields) if base else TaskProfile(task=key, **fields)
        except TypeError:
            continue
    return out


def profile_for(task: str) -> TaskProfile:
    return load_profiles().get(task) or replace(DEFAULT_PROFILE, task=task)


def save_profile(p: TaskProfile) -> bool:
    try:
        APEXA_DIR.mkdir(parents=True, exist_ok=True)
        raw = {}
        if PROFILES_JSON.exists():
            try:
                raw = json.loads(PROFILES_JSON.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
        raw[p.task] = asdict(p)
        PROFILES_JSON.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        return True
    except Exception:
        return False


# ── planning ─────────────────────────────────────────────────────────────────

@dataclass
class ExecutionPlan:
    n_workers: int = 1
    threads_per_worker: int = 1
    device: str = "cpu"
    host: str = ""
    reason: str = ""
    # Carried for the audit trail / the `compute` block tools already emit.
    task: str = ""
    n_items: int = 0
    resources: str = ""
    # Admission bounds are shared by cooperating processes on this controller
    # host. A facility scheduler is still needed for other users/remote hosts.
    cpu_budget: int = 0
    memory_budget_gb: float = 0.0
    worker_rss_gb: float = 0.0
    worker_vram_gb: float = 0.0
    gpu_budget_gb: float = 0.0
    admission_scope: str = "same_host_registry"
    gpu_uuid: str = ""
    #: True when admitted by the busy-host floor (other users fill the cores).
    busy_floor: bool = False

    @property
    def child_device(self) -> str:
        return "cuda:0" if self.device.startswith("cuda:") and self.gpu_uuid else self.device

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ResourceUnavailable(RuntimeError):
    """Shared admission refused or the local reservation registry unavailable."""


_current_resource_lease = ContextVar("apexa_resource_lease", default=None)


def attach_current_child(pid: int, process_group=None):
    """Attach a spawned local child to the task's reservation, if one exists.

    The subprocess owner must stop/reap its child if this fails. Every attached
    child/group is retained; a later spawn never overwrites earlier ownership.
    """
    lease = _current_resource_lease.get()
    if lease is not None:
        lease.attach_child(pid, process_group=process_group)


def resource_registry():
    """Shared by independent processes using the same local registry path."""
    from apexa_resource_leases import ResourceRegistry
    return ResourceRegistry(os.environ.get("APEXA_RESOURCE_DB", str(APEXA_DIR / "runtime" / "resources.sqlite3")))


def _reserved(host: str) -> dict:
    try:
        return resource_registry().reserved(host)
    except (OSError, RuntimeError) as exc:
        raise ResourceUnavailable(f"shared resource registry unavailable: {type(exc).__name__}") from exc
    except Exception as exc:
        # Database errors must fail closed, not silently revert to a private pool.
        raise ResourceUnavailable(f"shared resource registry unavailable: {type(exc).__name__}") from exc


@contextmanager
def reserve_worker(execution_plan: ExecutionPlan):
    """Atomically reserve one worker across cooperating same-host processes.

    Keep this context around the awaited owned child and all cleanup. The yielded
    lease optionally records child ownership. Process death retains capacity as
    uncertain until explicit stopped-execution evidence releases it. Remote
    targets are coordinated only among processes on this controller, not against
    other remote services or controllers.
    """
    p = execution_plan
    if p.n_workers <= 0:
        raise ResourceUnavailable("execution plan admits no workers")
    if p.device.startswith("cuda:") and not p.gpu_uuid:
        raise ResourceUnavailable("shared GPU admission requires a physical GPU UUID")
    try:
        lease = resource_registry().reserve(
            target=p.host, cpu=p.threads_per_worker, ram=p.worker_rss_gb,
            cpu_limit=p.cpu_budget, ram_limit=p.memory_budget_gb,
            gpu=p.gpu_uuid if p.device.startswith("cuda:") else None,
            vram=p.worker_vram_gb if p.device.startswith("cuda:") else 0.0,
            gpu_limit=p.gpu_budget_gb if p.device.startswith("cuda:") else 0.0)
    except Exception as exc:
        raise ResourceUnavailable(str(exc)) from exc
    token = _current_resource_lease.set(lease)
    try:
        yield lease
    finally:
        _current_resource_lease.reset(token)
        # Normal exception/cancellation paths must finish process cleanup before
        # leaving this context. If cleanup was uncertain, call mark_uncertain.
        lease.release()


def plan(n_items: int, task: str = "", *, host: str = "",
         profile: Optional[TaskProfile] = None,
         resources: Optional[Resources] = None,
         reserve: float = DEFAULT_RESERVE,
         max_workers: int = 0, device: str = "",
         spread_spare: bool = False) -> ExecutionPlan:
    """Decide concurrency, threads, and device for ``n_items`` of ``task``.

    ``spread_spare``: when the job count (not cores or memory) limits the plan,
    give each worker a share of the idle cores. Only the TOP-level planner of a
    batch may ask for it; a worker that re-plans itself inside a batch must not,
    or the first one takes every spare core and the rest are refused.

    Three caps, and the binding one is named in ``reason`` so a surprising plan
    can be explained without re-deriving it.
    """
    prof = profile or profile_for(task)
    res  = resources if resources is not None else inventory(host)
    n_items = max(0, int(n_items))
    if n_items == 0:
        return ExecutionPlan(0, 1, "cpu", host, "no work items", task, 0, res.describe())

    reserve = max(0.0, min(0.9, float(reserve)))
    if not math.isfinite(prof.rss_gb) or prof.rss_gb < 0:
        raise ValueError("profile rss_gb must be finite and nonnegative")
    if not math.isfinite(prof.vram_gb) or prof.vram_gb < 0:
        raise ValueError("profile vram_gb must be finite and nonnegative")
    if res.source == "unreachable":
        return ExecutionPlan(0, 1, "cpu", host, "host inventory unavailable; nothing admitted",
                             task, n_items, res.describe())
    try:
        held = _reserved(host)
    except ResourceUnavailable as exc:
        return ExecutionPlan(0, 1, "cpu", host, str(exc), task, n_items, res.describe())
    requested_device = (device or "auto").lower().strip()
    available = replace(res, gpus=[replace(g, mem_free_gb=max(
        0.0, g.mem_free_gb - held["gpu"].get(g.uuid or f"cuda:{g.index}", 0.0) / (1.0 - reserve)))
        for g in res.gpus])
    device = _choose_device(prof, available)
    if requested_device not in ("", "auto"):
        if requested_device == "cpu":
            device = "cpu"
        elif requested_device == "cuda" or requested_device.startswith("cuda:"):
            gpu = (max(res.gpus, key=lambda g: g.mem_free_gb) if res.gpus else None)
            if requested_device.startswith("cuda:"):
                gpu = next((g for g in res.gpus if f"cuda:{g.index}" == requested_device), None)
            if gpu is None or prof.vram_gb <= 0:
                return ExecutionPlan(0, 1, requested_device, host,
                                     "requested GPU unavailable or peak VRAM profile unknown; nothing admitted",
                                     task, n_items, res.describe())
            device = f"cuda:{gpu.index}"
        elif requested_device == "mps":
            return ExecutionPlan(0, 1, requested_device, host,
                                 "MPS resource admission is not qualified; select CPU",
                                 task, n_items, res.describe())
        else:
            raise ValueError(f"unsupported compute device: {requested_device}")
    total_cores = max(0, int(res.free_cores * (1.0 - reserve)))
    budget_cores = max(0, total_cores - held["cpu"])
    memory_known = math.isfinite(res.mem_free_gb) and res.mem_total_gb > 0
    total_mem = max(0.0, res.mem_free_gb * (1.0 - reserve)) if memory_known else 0.0
    budget_mem = max(0.0, total_mem - held["ram"])
    # Missing memory telemetry must not be interpreted as unlimited capacity.
    by_mem = int(budget_mem // prof.rss_gb) if prof.rss_gb > 0 else n_items
    if not memory_known and prof.rss_gb > 0:
        by_mem = 0

    by_vram = n_items
    total_vram = 0.0
    if device.startswith("cuda:"):
        gpu = next(g for g in res.gpus if f"cuda:{g.index}" == device)
        total_vram = gpu.mem_free_gb * (1.0 - reserve)
        by_vram = int(max(0.0, total_vram - held["gpu"].get(gpu.uuid or device, 0.0)) // prof.vram_gb)
    from apexa_resource_leases import target_key
    allocation = dict(admission_scope="same_host_registry" if target_key(host) == "local" else "controller_host_only",
                      cpu_budget=total_cores, memory_budget_gb=total_mem,
                      worker_rss_gb=prof.rss_gb, worker_vram_gb=prof.vram_gb,
                      gpu_budget_gb=total_vram,
                      gpu_uuid=gpu.uuid if device.startswith("cuda:") else "")

    def busy_floor(reason_if_refused: str):
        """One light worker on a host other users have filled (see _busy_floor_threads)."""
        thr_f = _busy_floor_threads(prof, held, budget_cores, by_mem, by_vram, memory_known)
        if not thr_f:
            return None
        alloc = dict(allocation, cpu_budget=thr_f)
        why = (f"1 worker x {thr_f} thread(s) on {host or 'local'} [busy-host floor: other users "
               f"hold the cores ({res.describe()}); this job shares them and will run slower "
               f"than on an idle host. APEXA_BUSY_HOST_FLOOR=0 refuses instead]")
        return ExecutionPlan(1, thr_f, device, host, why, task, n_items, res.describe(),
                             busy_floor=True, **alloc)

    # An internally parallel engine still needs RAM admission and a CPU budget.
    if prof.internally_parallel:
        thr = max(1, budget_cores)
        n = int(budget_cores > 0 and by_mem > 0 and by_vram > 0)
        reason = (f"{task or 'task'} parallelises internally — {n} worker with {thr} threads"
                  if n else "insufficient CPU/RAM capacity; nothing admitted")
        if not n:
            fl = busy_floor(reason)
            if fl is not None:
                return fl
        return ExecutionPlan(n, thr, device, host, reason, task, n_items, res.describe(), **allocation)

    thr = max(1, min(int(prof.threads_per_worker or 1), max(1, budget_cores)))
    by_cores = budget_cores // thr
    caps = {"cores": by_cores, "memory": by_mem, "items": n_items}
    if device.startswith("cuda:"):
        caps["vram"] = by_vram
    if max_workers and max_workers > 0:
        caps["max_workers"] = int(max_workers)
    n = max(0, min(caps.values()))
    binding = min(caps, key=lambda k: caps[k])
    # Fewer jobs than the host can hold: give each worker a share of the spare
    # cores instead of leaving them idle. The profile's thread count is the
    # minimum that saturates the optimiser, but the numba detector mapper keeps
    # scaling -- 4 CeO2 frames on copland's 96 cores ran 4 x 4 threads and took
    # 22 min each against 7.5 min for one frame with numba unpinned. Capped so
    # one batch cannot take the whole host from the next user.
    if (spread_spare and n > 0 and binding in ("items", "max_workers")
            and not device.startswith("cuda:")):
        cap = max(thr, int(os.environ.get("APEXA_MAX_THREADS_PER_WORKER", "16")))
        thr = max(thr, min(cap, budget_cores // n))
    reason = (f"{n} worker(s) x {thr} thread(s) on {host or 'local'} "
              f"[{binding}-bound: " + ", ".join(f"{k} {v}" for k, v in caps.items()) + "]")
    if not n:
        if binding == "cores":
            fl = busy_floor(reason)
            if fl is not None:
                return fl
        reason += "; insufficient capacity, nothing admitted — retry after resources free up"
    return ExecutionPlan(n, thr, device, host, reason, task, n_items, res.describe(), **allocation)


def _busy_floor_threads(prof: "TaskProfile", held: dict, budget_cores: int,
                        by_mem: int, by_vram: int, memory_known: bool) -> int:
    """Threads for one worker on a host whose cores other users have filled, or 0.

    Live analysis cannot wait for a shared host to go idle: at 1-ID-C (Dec 2026) a
    4-thread calibration was refused for an hour on copland at load 94-121/96 while
    another user's FF reconstruction and a tomography batch ran. A job that keeps
    about one core busy adds a few percent to such a load; refusing it stalls the
    experiment. So when CPU is the only shortfall, admit ONE worker at the
    profile's thread count (capped by APEXA_BUSY_FLOOR_THREADS, default 4), but
    only if memory and GPU memory fit and no other APEXA job already holds CPU on
    that host -- APEXA's own jobs still never stack on a saturated machine.
    """
    if os.environ.get("APEXA_BUSY_HOST_FLOOR", "1").strip().lower() in ("0", "false", "no", "off"):
        return 0
    if budget_cores > 0 and not prof.internally_parallel:
        return 0                                   # cores exist; normal plan applies
    if held.get("cpu", 0) > 0 or by_mem <= 0 or by_vram <= 0 or not memory_known:
        return 0
    try:
        cap = int(os.environ.get("APEXA_BUSY_FLOOR_THREADS", "4"))
    except ValueError:
        cap = 4
    return max(1, min(cap, int(prof.threads_per_worker or 1)))


def _choose_device(prof: TaskProfile, res: Resources) -> str:
    """A GPU is used only when it was MEASURED to help.

    This is the rule that ``_pick_compute_target`` got wrong: it routed to a GPU
    whenever one existed. On copland that sends float64, latency-bound work to an
    A6000 that is 4x slower than the host's own CPUs.
    """
    if prof.gpu_speedup < GPU_MIN_SPEEDUP:
        return "cpu"
    if not res.gpus:
        return "cpu"
    best = max(res.gpus, key=lambda g: g.mem_free_gb)
    if prof.vram_gb <= 0 or best.mem_free_gb < prof.vram_gb:
        return "cpu"                    # would not fit; silently thrashing is worse
    return f"cuda:{best.index}"


# ── execution ────────────────────────────────────────────────────────────────

@dataclass
class BatchResult:
    records: List[Any]
    plan: ExecutionPlan
    elapsed_s: float
    n_ok: int
    n_fail: int


def run_batch(items: Sequence[Any], fn: Callable[[Any], Any],
              execution_plan: ExecutionPlan, *,
              label: Callable[[Any], str] = str,
              ok: Callable[[Any], bool] = lambda r: isinstance(r, dict)
              and r.get("status") == "success",
              progress: bool = True) -> BatchResult:
    """Run ``fn`` over ``items`` at the plan's concurrency.

    Generalises the pool ``midas_integrate_series`` already had, and keeps its
    three hard-won properties:

    * **a worker crash never aborts the batch** — the item gets an error record;
    * **input order is restored**, so outputs stay deterministic even though
      completion order is not;
    * progress goes to stderr, so it streams into the agent/CLI immediately.
    """
    t0 = time.monotonic()
    items = list(items)
    n = len(items)
    if n == 0:
        return BatchResult([], execution_plan, 0.0, 0, 0)

    if execution_plan.n_workers <= 0:
        records = [{"status": "resource_unavailable", "success": False, "nothing_was_run": True,
                    "error": execution_plan.reason or "execution plan admits zero workers",
                    "item": label(it)} for it in items]
        return BatchResult(records, execution_plan, time.monotonic() - t0, 0, n)

    results: Dict[int, Any] = {}
    done = 0

    def _emit(i: int, rec: Any) -> None:
        if progress:
            state = "ok " if ok(rec) else "FAIL"
            print(f"  [{state}] ({done}/{n}) {label(items[i])}", file=sys.stderr)

    if execution_plan.n_workers <= 1:
        for i, it in enumerate(items):
            try:
                rec = fn(it)
            except Exception as e:                       # noqa: BLE001
                rec = {"status": "error", "error": f"worker crashed: {e}",
                       "item": label(it)}
            results[i] = rec
            done += 1
            _emit(i, rec)
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=execution_plan.n_workers) as ex:
            futs = {ex.submit(fn, it): i for i, it in enumerate(items)}
            for fut in as_completed(futs):
                i = futs[fut]
                try:
                    rec = fut.result()
                except Exception as e:                   # noqa: BLE001
                    rec = {"status": "error", "error": f"worker crashed: {e}",
                           "item": label(items[i])}
                results[i] = rec
                done += 1
                _emit(i, rec)

    ordered = [results[i] for i in range(n)]
    n_ok = sum(1 for r in ordered if ok(r))
    return BatchResult(ordered, execution_plan, time.monotonic() - t0, n_ok, n - n_ok)


async def run_batch_async(items: Sequence[Any], fn: Callable[[Any], Any],
                          execution_plan: ExecutionPlan, *,
                          label: Callable[[Any], str] = str,
                          ok: Callable[[Any], bool] = lambda r: isinstance(r, dict)
                          and r.get("status") == "success",
                          progress: bool = True) -> BatchResult:
    """``run_batch`` for coroutine work functions.

    Every MCP tool is ``async def``, so a series tool that wants to reuse an
    existing tool (and therefore all of its gates, verification and manifest
    writing, rather than reimplementing them) needs this form. Concurrency is
    bounded by a semaphore instead of a pool; the guarantees are identical —
    crashes are recorded not raised, and input order is restored.
    """
    import asyncio

    t0 = time.monotonic()
    items = list(items)
    n = len(items)
    if n == 0:
        return BatchResult([], execution_plan, 0.0, 0, 0)

    sem = asyncio.Semaphore(max(1, execution_plan.n_workers))
    if execution_plan.n_workers <= 0:
        records = [{"status": "resource_unavailable", "success": False, "nothing_was_run": True,
                    "error": execution_plan.reason or "execution plan admits zero workers",
                    "item": label(it)} for it in items]
        return BatchResult(records, execution_plan, time.monotonic() - t0, 0, n)

    results: Dict[int, Any] = {}
    done = 0

    async def _one(i: int, it: Any) -> None:
        nonlocal done
        async with sem:
            try:
                rec = await fn(it)
            except Exception as e:                       # noqa: BLE001
                rec = {"status": "error", "error": f"worker crashed: {e}",
                       "item": label(it)}
            results[i] = rec
            done += 1
            if progress:
                state = "ok " if ok(rec) else "FAIL"
                print(f"  [{state}] ({done}/{n}) {label(it)}", file=sys.stderr)

    tasks = [asyncio.create_task(_one(i, it)) for i, it in enumerate(items)]
    group = asyncio.gather(*tasks, return_exceptions=True)
    try:
        outcomes = await asyncio.shield(group)
    except BaseException:
        for child in tasks:
            if not child.done() and not child.cancelling():
                child.cancel()
        while not group.done():
            try:
                await asyncio.shield(group)
            except asyncio.CancelledError:
                continue  # repeated cancellation must not interrupt child cleanup
        raise
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    ordered = [results[i] for i in range(n)]
    n_ok = sum(1 for r in ordered if ok(r))
    return BatchResult(ordered, execution_plan, time.monotonic() - t0, n_ok, n - n_ok)


def worker_env(execution_plan: ExecutionPlan, base: Optional[Dict[str, str]] = None
               ) -> Dict[str, str]:
    """Environment that pins a worker to its thread budget.

    Without this the pool oversubscribes catastrophically: every BLAS/OMP
    runtime defaults to "all cores", so N workers each spawn N_cores threads.
    """
    env = dict(base if base is not None else os.environ)
    t = str(max(1, execution_plan.threads_per_worker))
    # NUMBA_NUM_THREADS too: midas_integrate's detector mapper is numba, which
    # ignores OMP_NUM_THREADS and starts one thread per core -- a 4-thread
    # calibration on copland ran at ~2900% CPU because of it.
    for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMBA_NUM_THREADS"):
        env[var] = t
    env["OMP_DYNAMIC"] = "FALSE"
    env["MKL_DYNAMIC"] = "FALSE"
    if execution_plan.gpu_uuid and execution_plan.device.startswith("cuda:"):
        # Pin the admitted physical device, independently of CUDA ordinal order.
        # The worker sees only that GPU and must receive child_device (cuda:0).
        env["CUDA_VISIBLE_DEVICES"] = execution_plan.gpu_uuid
    return env
