"""Choose how many CPU cores an analysis run uses (stdlib only).

Every compute tool used to carry its own fixed default (1, 2, 4, 8, 10 or 16).
At 1-ID a 1440-frame FF peak search and the NF Lsd scans ran on 4 of copland's
96 cores while the host sat at load 220. ``0`` now means "automatic": a
fraction of the host's cores within bounds. An explicit request always wins.
"""
from __future__ import annotations

import os
from typing import Callable, Optional, Tuple


def auto_cpus(requested: int, *, remote_host: Optional[str] = None,
              remote_run: Optional[Callable] = None, fraction: int = 4,
              lo: int = 4, hi: int = 32) -> Tuple[int, str]:
    """Return ``(n, reason)``.

    ``requested > 0`` is honoured as is. ``requested < 0`` asks for the machine:
    every idle core (cores minus the 1-minute load), for "use max cores". Otherwise ``cores // fraction`` clamped
    to ``[lo, hi]``, where ``cores`` comes from the remote host (``nproc`` over
    ``remote_run``) when one is given, else from this host. A load above the
    core count is mentioned, since the run will then share the machine.
    """
    try:
        if requested and int(requested) > 0:
            return int(requested), "requested"
        want_all = int(requested or 0) < 0
    except (TypeError, ValueError):
        want_all = False
    if want_all:
        return _idle_cores(remote_host, remote_run, lo)
    cores = None
    where = f"host {remote_host}" if remote_host else "this host"
    if remote_host and remote_run is not None:
        try:
            r = remote_run(remote_host, "nproc", timeout=30)
            cores = int((r.get("stdout") or "").strip().split()[0])
        except Exception:
            cores = None
    elif not remote_host:
        cores = os.cpu_count()
    if not cores:
        return max(lo, min(hi, 8)), f"automatic; core count of {where} unknown"
    n = max(lo, min(hi, cores // max(1, fraction)))
    note = f"automatic: {cores} cores on {where}"
    if not remote_host:
        try:
            load1 = os.getloadavg()[0]
            if load1 > cores:
                note += (f"; load {load1:.0f} exceeds the core count, so the run "
                         "shares the machine and will be slower")
        except (OSError, AttributeError):
            pass
    return n, note


def _idle_cores(remote_host: Optional[str], remote_run: Optional[Callable],
                lo: int) -> Tuple[int, str]:
    """Cores not already busy: ``cores − ceil(load1)``, at least ``lo``. Taking
    every core of a loaded host would only oversubscribe it, so load is subtracted."""
    import math
    cores = load1 = None
    where = f"host {remote_host}" if remote_host else "this host"
    if remote_host:
        if remote_run is not None:
            try:
                r = remote_run(remote_host, "nproc; cut -d' ' -f1 /proc/loadavg", timeout=30)
                tok = (r.get("stdout") or "").split()
                cores, load1 = int(tok[0]), float(tok[1])
            except Exception:
                cores = None
    else:
        cores = os.cpu_count()
        try:
            load1 = os.getloadavg()[0]
        except (OSError, AttributeError):
            load1 = 0.0
    if not cores:
        return max(lo, 8), f"all idle cores requested; core count of {where} unknown"
    busy = math.ceil(load1 or 0.0)
    n = max(lo, min(cores, cores - busy))
    return n, f"all idle cores: {cores} cores on {where}, load {load1 or 0:.1f}"
