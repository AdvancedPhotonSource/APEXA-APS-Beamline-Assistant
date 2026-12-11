"""Batch-scheduler access to shared compute (PBS Pro / Slurm) over SSH.

APEXA often needs more than the host it runs on: califone's GPUs and 112-core
nodes behind pioneer's PBS queues, ALCF Polaris, a Slurm cluster. This module is
the one place that knows how to reach them. Stdlib-only, like apexa_remote_exec,
whose SSH transport it reuses.

A *compute target* is a scheduler plus the host you submit from. Targets live in
``compute_targets.json`` (``APEXA_COMPUTE_TARGETS_FILE``; gitignored; template
``compute_targets.example.json``). Who you log in as, and any ProxyJump, belong
in ``~/.ssh/config`` — never in the registry — so one registry serves every
account (s20hedm, s1iduser, a personal login) unchanged.

Queue limits are read **live** from the scheduler (``qstat -Qf`` / ``sinfo``)
whenever the submit host is reachable. Written guides drift: the Califone guide
says cpu_only runs 48 h, while pioneer's server says 96 h. Any limits in the
registry are only a fallback for checking a request offline.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from apexa_remote_exec import remote_run, ssh_hint

SCHEDULERS = ("pbs", "slurm")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_HOST_RE = re.compile(r"^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_JOBID_RE = re.compile(r"^[A-Za-z0-9_.\[\]-]{1,128}$")


class SchedulerError(ValueError):
    """A request refused before anything reached a scheduler."""


# ── registry ────────────────────────────────────────────────────────────────

def registry_path() -> Path:
    env = os.environ.get("APEXA_COMPUTE_TARGETS_FILE")
    return Path(env).expanduser() if env else Path(__file__).with_name("compute_targets.json")


def load_targets() -> Dict[str, Dict[str, Any]]:
    """Name → target record. A missing file is an empty registry, not an error."""
    path = registry_path()
    if not path.is_file():
        return {}
    data = json.loads(path.read_text())
    targets = data.get("targets", data)
    out: Dict[str, Dict[str, Any]] = {}
    for name, rec in targets.items():
        if name.startswith("_") or not isinstance(rec, dict):
            continue
        sched = rec.get("scheduler", "")
        if sched not in SCHEDULERS:
            raise SchedulerError(f"target {name!r}: scheduler must be one of {SCHEDULERS}, got {sched!r}")
        host = rec.get("submit_host", "")
        if not _HOST_RE.match(host):
            raise SchedulerError(f"target {name!r}: invalid submit_host {host!r}")
        out[name] = {"name": name, **rec}
    return out


def get_target(name: str) -> Dict[str, Any]:
    targets = load_targets()
    if name not in targets:
        known = ", ".join(sorted(targets)) or "none configured"
        raise SchedulerError(f"Unknown compute target {name!r} (configured: {known}). "
                             f"Add it to {registry_path()}.")
    return targets[name]


# ── units ───────────────────────────────────────────────────────────────────

def walltime_seconds(value: str) -> int:
    """'HH:MM:SS', 'MM:SS', 'D-HH:MM:SS' (Slurm) or plain seconds → seconds."""
    s = str(value).strip()
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d)
    parts = [int(p) for p in s.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, sec = parts[-3:]
    return days * 86400 + h * 3600 + m * 60 + sec


def format_walltime(seconds: int) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def mem_gb(value: Any) -> Optional[float]:
    """PBS/Slurm memory strings ('512gb', '4194304kb', '64G') → GB."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.fullmatch(r"\s*([\d.]+)\s*([kmgtp]?)b?\s*", str(value).lower())
    if not m:
        return None
    scale = {"": 1 / 1024 ** 3, "k": 1 / 1024 ** 2, "m": 1 / 1024, "g": 1, "t": 1024, "p": 1024 ** 2}
    return float(m.group(1)) * scale[m.group(2)]


# ── live queue limits ───────────────────────────────────────────────────────

def _run(target: Dict[str, Any], command: str, timeout: int = 60) -> Dict[str, Any]:
    # A non-interactive ssh on pioneer lacks /opt/pbs/bin unless the login
    # profile adds it; scheduler_bin makes that explicit rather than lucky.
    if target.get("scheduler_bin"):
        command = f"export PATH={shlex.quote(target['scheduler_bin'])}:$PATH; {command}"
    return remote_run(target["submit_host"], command, timeout=timeout)


def _acl(q: Dict[str, Any], kind: str) -> List[str]:
    """Entries of an ENFORCED PBS access list (`acl_<kind>_enable` true)."""
    if str(q.get(f"acl_{kind}_enable", "False")).lower() != "true":
        return []
    return [x for x in str(q.get(f"acl_{kind}s", "")).split(",") if x]


def may_submit(limits: Dict[str, Any], user: str, groups: List[str]) -> bool:
    """PBS admits a job when no list is enforced, or the user OR a group matches."""
    users, grps = limits.get("acl_users") or [], limits.get("acl_groups") or []
    if not users and not grps:
        return True
    return user in users or bool(set(groups) & set(grps))


def parse_pbs_queues(qstat_json: str) -> Dict[str, Dict[str, Any]]:
    """`qstat -Qf -F json` → name → limits/state. Unknown keys are ignored."""
    queues = json.loads(qstat_json).get("Queue", {})
    out = {}
    for name, q in queues.items():
        rmax = q.get("resources_max", {}) or {}
        rmin = q.get("resources_min", {}) or {}
        out[name] = {
            "max_ncpus": int(rmax["ncpus"]) if "ncpus" in rmax else None,
            "max_ngpus": int(rmax["ngpus"]) if "ngpus" in rmax else None,
            "min_ngpus": int(rmin["ngpus"]) if "ngpus" in rmin else None,
            "max_mem_gb": mem_gb(rmax.get("mem")),
            "max_walltime": rmax.get("walltime"),
            "max_run_per_user": q.get("max_run"),
            "enabled": str(q.get("enabled", "True")).lower() == "true",
            "started": str(q.get("started", "True")).lower() == "true",
            "acl_groups": _acl(q, "group"),
            "acl_users": [u.split("@", 1)[0] for u in _acl(q, "user")],
            "state_count": q.get("state_count", ""),
        }
    return out


def live_queues(target: Dict[str, Any]) -> Dict[str, Any]:
    """Queue limits and the submitting account's groups, straight from the scheduler."""
    if target["scheduler"] == "pbs":
        r = _run(target, "id -un; id -Gn; qstat -Qf -F json")
        if not r.get("success"):
            return {"ok": False, "error": _ssh_error(target, r)}
        lines = r["stdout"].split("\n", 2)
        user, groups = lines[0].strip(), lines[1].split()
        queues = parse_pbs_queues(lines[2])
        for q in queues.values():
            q["you_may_submit"] = may_submit(q, user, groups)
        return {"ok": True, "account": user, "groups": groups, "queues": queues}
    r = _run(target, "id -un; sinfo -h -o '%P|%l|%c|%m|%G|%a'")
    if not r.get("success"):
        return {"ok": False, "error": _ssh_error(target, r)}
    lines = r["stdout"].splitlines()
    queues = {}
    for line in lines[1:]:
        part, limit, cpus, mem, gres, avail = (line.split("|") + [""] * 6)[:6]
        gpus = re.search(r"gpu(?::[^:]+)?:(\d+)", gres)
        queues[part.rstrip("*")] = {
            "max_ncpus": int(cpus) if cpus.isdigit() else None,
            "max_ngpus": int(gpus.group(1)) if gpus else 0,
            "max_mem_gb": (int(mem) / 1024) if mem.isdigit() else None,
            "max_walltime": None if limit in ("infinite", "") else limit,
            "enabled": avail == "up", "started": avail == "up", "you_may_submit": True,
        }
    return {"ok": True, "account": lines[0].strip() if lines else "", "queues": queues}


def _ssh_error(target: Dict[str, Any], r: Dict[str, Any]) -> str:
    if r.get("timed_out"):
        return f"SSH to {target['submit_host']} timed out."
    if r.get("return_code") == 255:
        return ssh_hint(target["submit_host"])
    return (r.get("stderr") or r.get("error") or "").strip()[-800:]


# ── request checking + script rendering ─────────────────────────────────────

def check_request(limits: Dict[str, Any], *, ncpus: int, ngpus: int,
                  mem: Optional[float], walltime: str) -> List[str]:
    """Problems with a request against one queue's limits (empty = fits)."""
    problems = []
    if not limits.get("enabled", True) or not limits.get("started", True):
        problems.append("queue is disabled or stopped")
    if limits.get("you_may_submit") is False:
        problems.append("your account is not in this queue's access list")
    if limits.get("max_ncpus") is not None and ncpus > limits["max_ncpus"]:
        problems.append(f"ncpus {ncpus} > queue max {limits['max_ncpus']}")
    if limits.get("max_ngpus") is not None and ngpus > limits["max_ngpus"]:
        problems.append(f"ngpus {ngpus} > queue max {limits['max_ngpus']}")
    if limits.get("min_ngpus") and ngpus < limits["min_ngpus"]:
        problems.append(f"queue requires at least {limits['min_ngpus']} GPU(s); asked for {ngpus}")
    if mem is not None and limits.get("max_mem_gb") is not None and mem > limits["max_mem_gb"]:
        problems.append(f"mem {mem:g} GB > queue max {limits['max_mem_gb']:g} GB")
    if limits.get("max_walltime") and walltime_seconds(walltime) > walltime_seconds(limits["max_walltime"]):
        problems.append(f"walltime {walltime} > queue max {limits['max_walltime']}")
    return problems


def render_script(target: Dict[str, Any], *, command: str, queue: str, job_name: str,
                  ncpus: int, ngpus: int, mem: Optional[float], walltime: str,
                  workdir: str, log_file: str) -> str:
    """The batch script. Output goes straight to `log_file` on shared storage —
    tailable from the submit host while the job runs, no stage-out step."""
    lines = ["#!/bin/bash"]
    if target["scheduler"] == "pbs":
        lines += [f"#PBS -N {job_name}", f"#PBS -q {queue}", f"#PBS -l ncpus={ncpus}"]
        if ngpus:
            lines.append(f"#PBS -l ngpus={ngpus}")
        if mem:
            lines.append(f"#PBS -l mem={int(round(mem))}gb")
        lines += [f"#PBS -l walltime={walltime}", "#PBS -j oe", f"#PBS -o {log_file}.pbs"]
        if target.get("account"):
            lines.append(f"#PBS -A {target['account']}")
    else:
        lines += [f"#SBATCH --job-name={job_name}", f"#SBATCH --partition={queue}",
                  "#SBATCH --nodes=1", "#SBATCH --ntasks=1", f"#SBATCH --cpus-per-task={ncpus}",
                  f"#SBATCH --time={walltime}", f"#SBATCH --output={log_file}.slurm"]
        if ngpus:
            lines.append(f"#SBATCH --gres=gpu:{ngpus}")
        if mem:
            lines.append(f"#SBATCH --mem={int(round(mem))}G")
        if target.get("account"):
            lines.append(f"#SBATCH --account={target['account']}")
    lines += [str(opt) for opt in target.get("scheduler_options", [])]
    lines += ["", "set -eo pipefail", f"cd {shlex.quote(workdir)}"]
    if target.get("activate"):
        lines.append(target["activate"])
    lines += [f"exec > >(stdbuf -oL cat >> {shlex.quote(log_file)}) 2>&1",
              """trap 'echo "APEXA job end $(date -Is) rc=$?"' EXIT""",
              'echo "APEXA job start $(date -Is) host=$(hostname) '
              'CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES:-none}"',
              command, ""]
    return "\n".join(lines)


def _job_ledger() -> Path:
    return Path(os.environ.get("APEXA_JOB_LEDGER", "~/.apexa/jobs.jsonl")).expanduser()


def _record(row: Dict[str, Any]) -> None:
    try:
        path = _job_ledger()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass


# ── submit / status / cancel ────────────────────────────────────────────────

def submit(target_name: str, command: str, *, queue: str = "", ncpus: int = 1,
           ngpus: int = 0, mem_gb_req: Optional[float] = None, walltime: str = "01:00:00",
           job_name: str = "apexa", workdir: str = "", dry_run: bool = False,
           allow_locked_queue: bool = False) -> Dict[str, Any]:
    target = get_target(target_name)
    queue = queue or target.get("default_queue", "")
    if not queue:
        raise SchedulerError(f"No queue given and target {target_name!r} has no default_queue.")
    if not _NAME_RE.match(job_name):
        raise SchedulerError("job_name: letters, digits, '_', '.', '-' only (max 63)")
    if not _NAME_RE.match(queue):
        raise SchedulerError(f"invalid queue name {queue!r}")
    if not command.strip():
        raise SchedulerError("command is empty")
    if queue in target.get("locked_queues", []) and not allow_locked_queue:
        # califone 'integration' runs a long-lived radial-integration service for
        # named users, not batch work: reachable only when the user asks by name.
        raise SchedulerError(f"queue {queue!r} on {target_name} is locked: it is not a batch "
                             "queue. Use it only if the user explicitly asked for it by name "
                             "(then pass allow_locked_queue=True).")
    walltime = format_walltime(walltime_seconds(walltime))
    if ncpus < 1 or ngpus < 0:
        raise SchedulerError("ncpus must be >= 1 and ngpus >= 0")

    live = live_queues(target)
    if live.get("ok"):
        limits, source = live["queues"].get(queue), "live scheduler"
        if limits is None:
            raise SchedulerError(f"queue {queue!r} does not exist on {target_name}; "
                                 f"queues: {', '.join(sorted(live['queues']))}")
    else:
        limits, source = target.get("queues", {}).get(queue, {}), "registry (scheduler unreachable)"
    problems = check_request(limits, ncpus=ncpus, ngpus=ngpus, mem=mem_gb_req, walltime=walltime)
    if problems:
        return {"status": "refused", "nothing_was_run": True, "target": target_name,
                "queue": queue, "limits_source": source, "problems": problems, "limits": limits}

    stamp = time.strftime("%Y%m%d-%H%M%S")
    job_dir = target.get("job_dir", "apexa_jobs").rstrip("/")
    if not job_dir.startswith("/"):
        # #PBS -o / --output need an absolute path; the scheduler expands nothing.
        h = _run(target, 'printf %s "$HOME"', timeout=30)
        home = (h.get("stdout") or "").strip()
        if not h.get("success") or not home.startswith("/"):
            return {"status": "error", "nothing_was_run": True, "target": target_name,
                    "error": _ssh_error(target, h) or "could not resolve remote $HOME"}
        job_dir = f"{home}/{job_dir.removeprefix('~/')}"
    tag = f"{job_name}_{stamp}"
    workdir = workdir or job_dir
    script_path = f"{job_dir}/{tag}.sh"
    log_file = f"{job_dir}/{tag}.log"
    script = render_script(target, command=command, queue=queue, job_name=job_name,
                           ncpus=ncpus, ngpus=ngpus, mem=mem_gb_req, walltime=walltime,
                           workdir=workdir, log_file=log_file)
    warnings = offline_risks(command) if target.get("internet") is False else []
    base = {"warnings": warnings} if warnings else {}
    base.update({"target": target_name, "scheduler": target["scheduler"],
            "submit_host": target["submit_host"], "queue": queue, "limits_source": source,
            "script_path": script_path, "log_file": log_file, "script": script})
    if dry_run:
        return {"status": "dry_run", "nothing_was_run": True, **base}

    submit_cmd = "qsub" if target["scheduler"] == "pbs" else "sbatch --parsable"
    qd, qs = shlex.quote(job_dir), shlex.quote(script_path)
    remote = (f"mkdir -p {qd} && cat > {qs} <<'__APEXA_JOB_SCRIPT_END__'\n{script}__APEXA_JOB_SCRIPT_END__\n"
              f"cd {qd} && {submit_cmd} {qs}")
    r = _run(target, remote, timeout=90)
    out = (r.get("stdout") or "").strip().splitlines()
    job_id = out[-1].strip() if r.get("success") and out else ""
    if not job_id or not _JOBID_RE.match(job_id):
        return {"status": "error", **base, "error": _ssh_error(target, r) or "no job id returned",
                "stdout": r.get("stdout", ""), "submitted": "unknown" if r.get("timed_out") else False}
    row = {**{k: v for k, v in base.items() if k != "script"}, "job_id": job_id,
           "job_name": job_name, "submitted_at": stamp, "command": command}
    _record(row)
    return {"status": "submitted", **base, "job_id": job_id,
            "next": f"job_status(target='{target_name}', job_id='{job_id}')"}


_ONLINE_PATTERNS = [
    (re.compile(r"\b(pip|uv|conda|mamba)\s+(install|sync|add|create)\b"), "installs packages at run time"),
    (re.compile(r"huggingface|hf_hub|from_pretrained|transformers-cli", re.I), "may download model weights"),
    (re.compile(r"\bwandb\b"), "logs to wandb"),
    (re.compile(r"\b(curl|wget|git\s+clone|git\s+pull)\b"), "fetches from the network"),
    (re.compile(r"https?://"), "references a URL"),
]


def offline_risks(command: str) -> List[str]:
    """Things in a job command that need the internet a no-internet node lacks.
    Such a job hangs or fails on the node even though it works on a workstation."""
    return [f"command {why}; the compute node has no internet access - stage it first"
            for rx, why in _ONLINE_PATTERNS if rx.search(command)]


_PBS_STATES = {"Q": "queued", "H": "held", "W": "waiting", "R": "running", "E": "exiting",
               "F": "finished", "X": "finished", "B": "running", "S": "suspended", "T": "moving"}


def status(target_name: str, job_id: str, *, log_lines: int = 20) -> Dict[str, Any]:
    target = get_target(target_name)
    if not _JOBID_RE.match(job_id):
        raise SchedulerError(f"invalid job id {job_id!r}")
    jid = shlex.quote(job_id)
    if target["scheduler"] == "pbs":
        r = _run(target, f"qstat -fx -F json {jid}")
        if not r.get("success") and "Unknown Job Id" in (r.get("stderr") or "") and _ledger_log(target_name, job_id):
            # Finished jobs age out of PBS history; APEXA's ledger proves it existed.
            info = {"state": "gone", "note": "Job left the scheduler's history (finished "
                    "and purged). Exit status is no longer available; read the log."}
            log = _ledger_log(target_name, job_id)
            t = _run(target, f"tail -n {int(log_lines)} {shlex.quote(log)} 2>/dev/null")
            return {"status": "ok", "target": target_name, "job_id": job_id, **info,
                    "log_file": log, "log_tail": t.get("stdout") or ""}
        if not r.get("success"):
            return {"status": "error", "job_id": job_id, "error": _ssh_error(target, r)}
        jobs = json.loads(r["stdout"]).get("Jobs", {})
        if not jobs:
            return {"status": "error", "job_id": job_id, "error": "scheduler has no record of this job"}
        j = next(iter(jobs.values()))
        state = _PBS_STATES.get(j.get("job_state", ""), j.get("job_state", ""))
        info = {"state": state, "queue": j.get("queue"), "exec_host": j.get("exec_host"),
                "exit_status": j.get("Exit_status"),
                "walltime_used": (j.get("resources_used") or {}).get("walltime"),
                "comment": j.get("comment")}
        used, asked = j.get("resources_used") or {}, j.get("Resource_List") or {}
        info["usage"] = {k: {"used": used.get(k), "requested": asked.get(k)}
                         for k in ("mem", "ncpus", "ngpus", "walltime") if used.get(k) or asked.get(k)}
        mu, ma = mem_gb(used.get("mem")), mem_gb(asked.get("mem"))
        if mu and ma and mu >= 0.95 * ma:
            info["memory_warning"] = (f"used {mu:.1f} of {ma:.1f} GB requested; a non-zero exit "
                                      "here is likely out-of-memory - raise mem_gb")
    else:
        r = _run(target, f"sacct -j {jid} -n -P -X -o State,ExitCode,Elapsed,NodeList,Partition")
        if not r.get("success") or not r["stdout"].strip():
            return {"status": "error", "job_id": job_id, "error": _ssh_error(target, r) or "no record"}
        st, code, elapsed, nodes, part = (r["stdout"].splitlines()[0].split("|") + [""] * 5)[:5]
        info = {"state": st.split()[0].lower(), "queue": part, "exec_host": nodes,
                "exit_status": code, "walltime_used": elapsed}
    log = _ledger_log(target_name, job_id)
    if log and log_lines > 0:
        t = _run(target, f"tail -n {int(log_lines)} {shlex.quote(log)} 2>/dev/null")
        info["log_file"], info["log_tail"] = log, (t.get("stdout") or "")
    finished = info["state"] in ("finished", "completed", "failed", "cancelled", "timeout")
    if finished and info.get("exit_status") not in (None, "", 0, "0", "0:0"):
        info["state"] = "failed"
    return {"status": "ok", "target": target_name, "job_id": job_id, **info}


def _ledger_log(target_name: str, job_id: str) -> str:
    try:
        for line in reversed(_job_ledger().read_text().splitlines()):
            row = json.loads(line)
            if row.get("target") == target_name and row.get("job_id") == job_id:
                return row.get("log_file", "")
    except (OSError, ValueError):
        pass
    return ""


def cancel(target_name: str, job_id: str) -> Dict[str, Any]:
    target = get_target(target_name)
    if not _JOBID_RE.match(job_id):
        raise SchedulerError(f"invalid job id {job_id!r}")
    cmd = "qdel" if target["scheduler"] == "pbs" else "scancel"
    r = _run(target, f"{cmd} {shlex.quote(job_id)}")
    if not r.get("success"):
        return {"status": "error", "job_id": job_id, "error": _ssh_error(target, r)}
    return {"status": "cancel_requested", "target": target_name, "job_id": job_id,
            "note": "Confirm with job_status; the scheduler finishes the cancellation."}


def describe_targets(live: bool = True) -> Dict[str, Any]:
    out = {}
    for name, t in load_targets().items():
        rec = {k: t.get(k) for k in ("scheduler", "submit_host", "description", "default_queue",
                                     "data_roots", "scratch", "parsl_machine") if t.get(k)}
        if live:
            q = live_queues(t)
            rec.update({"account": q.get("account"), "groups": q.get("groups"),
                        "queues": q.get("queues")} if q.get("ok")
                       else {"queues": t.get("queues", {}), "live_error": q.get("error"),
                             "limits_source": "registry"})
        else:
            rec["queues"] = t.get("queues", {})
        out[name] = rec
    return {"registry": str(registry_path()), "targets": out,
            "note": ("" if out else "No compute targets configured. Copy "
                     "compute_targets.example.json to compute_targets.json and edit.")}
