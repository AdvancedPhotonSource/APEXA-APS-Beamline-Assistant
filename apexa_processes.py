"""List and stop the account's own processes, locally or on a remote host.

Why this exists: on copland an old APEXA client kept a NF reconstruction running
on 4 CPU cores and held the session lock, and the operator had to find PIDs by
hand. ``list_processes`` shows the account's MIDAS/APEXA processes (marking
APEXA's own process chain and session-lock holders); ``stop_process`` signals
one, after human approval at the client chokepoint.

Refusals (nothing is signalled): another account's process, PID <= 1, an unknown
signal, and APEXA's own process chain on this host (stopping it would kill the
tool mid-call). Child processes are signalled first, deepest first, so a
pipeline's workers do not outlive their driver. Stdlib only.
"""
from __future__ import annotations

import getpass
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SIGNALS = ("TERM", "INT", "HUP", "KILL")
_PS = "ps -u {user} -o pid=,ppid=,etime=,pcpu=,rss=,stat=,args="
_HOST_RE = re.compile(r"^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.-]*$")


class ProcessError(ValueError):
    """Refused before any signal was sent."""


def _local(host: str) -> bool:
    if not host:
        return True
    from apexa_remote_exec import is_local_host
    return is_local_host(host)


def _sh(host: str, command: str, timeout: int = 30) -> Dict[str, Any]:
    if _local(host):
        r = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=timeout)
        return {"success": r.returncode == 0, "stdout": r.stdout, "stderr": r.stderr,
                "return_code": r.returncode}
    if not _HOST_RE.match(host):
        raise ProcessError(f"invalid host {host!r}")
    from apexa_remote_exec import remote_run
    return remote_run(host, command, timeout=timeout)


def _user(host: str) -> str:
    if _local(host):
        return getpass.getuser()
    r = _sh(host, "id -un")
    if not r.get("success"):
        raise ProcessError(f"cannot reach {host}: {(r.get('stderr') or '').strip()[:200]}")
    return r["stdout"].strip()


def _kind(args: str) -> str:
    if "argo_mcp_client.py" in args or "web_server.py" in args or "apexa_desktop.py" in args:
        return "apexa-client"
    if re.search(r"\b\w+_server\.py\b", args):
        return "apexa-server"
    if "midas" in args.lower() or re.search(r"\b(ff|nf|pf)_MIDAS\.py\b", args):
        return "midas"
    return "other"


def _rows(host: str, user: str) -> List[Dict[str, Any]]:
    r = _sh(host, _PS.format(user=shlex.quote(user)))
    rows = []
    for line in (r.get("stdout") or "").splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7 or not parts[0].isdigit():
            continue
        pid, ppid, etime, pcpu, rss, stat, args = parts
        rows.append({"pid": int(pid), "ppid": int(ppid), "elapsed": etime,
                     "cpu_percent": float(pcpu), "rss_gb": round(int(rss) / 1048576, 2),
                     "state": stat, "command": args[:400], "kind": _kind(args)})
    return rows


def _own_chain() -> set:
    """This process and its ancestors on this host."""
    chain, pid = set(), os.getpid()
    for _ in range(64):
        chain.add(pid)
        try:
            out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
            pid = int(out)
        except (ValueError, OSError, subprocess.SubprocessError):
            break
        if pid <= 1:
            break
    return chain


def _lock_holders() -> Dict[int, str]:
    """pid -> session name, from lock files written by apexa_sessions.file_lock."""
    root = Path(os.environ.get("APEXA_SESSION_DIR", str(Path.home() / ".apexa" / "sessions"))).expanduser()
    out: Dict[int, str] = {}
    for f in root.glob(".*.turn.lock") if root.is_dir() else []:
        try:
            m = re.match(r"pid=(\d+)", f.read_text(errors="replace"))
        except OSError:
            continue
        if m:
            out[int(m.group(1))] = f.name[1:-len(".turn.lock")]
    return out


def _descendants(rows: List[Dict[str, Any]], pid: int) -> List[int]:
    """Children, grandchildren, ... deepest first."""
    kids: Dict[int, List[int]] = {}
    for r in rows:
        kids.setdefault(r["ppid"], []).append(r["pid"])
    order: List[int] = []

    def walk(p):
        for c in kids.get(p, []):
            walk(c)
            order.append(c)
    walk(pid)
    return order


def list_processes(match: str = "", host: str = "", all_kinds: bool = False) -> Dict[str, Any]:
    user = _user(host)
    rows = _rows(host, user)
    local = _local(host)
    chain = _own_chain() if local else set()
    holders = _lock_holders() if local else {}
    out = []
    for r in rows:
        if match and match.lower() not in r["command"].lower():
            continue
        if not match and not all_kinds and r["kind"] == "other":
            continue
        if r["pid"] in chain:
            r["note"] = "this APEXA (cannot be stopped from here)"
        if r["pid"] in holders:
            r["holds_session"] = holders[r["pid"]]
        out.append(r)
    return {"host": host or "this host", "user": user, "count": len(out), "processes": out,
            "note": "Only this account's processes are listed. stop_process needs the user's approval."}


def stop_process(pid: int, *, signal: str = "TERM", host: str = "",
                 include_children: bool = True, wait_s: float = 5.0) -> Dict[str, Any]:
    signal = signal.upper().removeprefix("SIG")
    if signal not in SIGNALS:
        raise ProcessError(f"signal must be one of {SIGNALS}")
    if int(pid) <= 1:
        raise ProcessError("refusing to signal pid <= 1")
    user = _user(host)
    rows = _rows(host, user)
    target = next((r for r in rows if r["pid"] == int(pid)), None)
    if target is None:
        raise ProcessError(f"pid {pid} is not a process of {user} on {host or 'this host'} "
                           "(it may have finished, or belong to another account)")
    if _local(host) and int(pid) in _own_chain():
        raise ProcessError(f"pid {pid} is this APEXA's own process chain; quit APEXA instead")
    victims = (_descendants(rows, int(pid)) if include_children else []) + [int(pid)]
    if _local(host):
        protected = _own_chain()
        victims = [v for v in victims if v not in protected]
    r = _sh(host, f"kill -{signal} " + " ".join(str(v) for v in victims) + " 2>&1; true")
    deadline = time.time() + max(0.0, wait_s)
    alive = victims
    while True:
        # A zombie (exited, not yet reaped by its parent) answers kill -0 but is gone.
        chk = _sh(host, "ps -o pid=,stat= -p " + ",".join(str(v) for v in victims) + "; true")
        alive = [int(ln.split()[0]) for ln in (chk.get("stdout") or "").splitlines()
                 if len(ln.split()) >= 2 and ln.split()[0].isdigit() and not ln.split()[1].startswith("Z")]
        if not alive or time.time() >= deadline:
            break
        time.sleep(0.5)
    return {"status": "stopped" if not alive else "still_running", "host": host or "this host",
            "pid": int(pid), "signal": signal, "command": target["command"],
            "signalled": victims, "still_alive": alive,
            "kill_output": (r.get("stdout") or "").strip()[:400],
            "next": ("" if not alive else
                     f"Still running after {wait_s:g}s. TERM lets it clean up; if it must go now, "
                     "ask the user before stop_process with signal='KILL'.")}
