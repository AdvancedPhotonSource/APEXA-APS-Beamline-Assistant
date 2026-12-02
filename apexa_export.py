"""Get analysis deliverables onto the user's own computer ("edge machine").

Beamline hosts (copland) have no public internet and cannot open connections to
laptops, which accept no incoming connections. So APEXA never PUSHES files to a
user machine. The only direction that works everywhere is a PULL from the edge
machine over SSH, as the account that owns the files. ``export_results`` picks
one of two modes automatically:

* **pull** -- APEXA itself runs on the edge machine and the data lives on a remote
  host known to ``apexa_remote_exec`` (registry prefix / explicit ``host=``). A
  sha256 manifest is computed ON the remote host, every file is fetched with
  ``remote_get`` into the export folder, and each pulled file is re-hashed locally
  and compared against that manifest.
* **stage** -- APEXA runs on the data host. The files are hardlinked or copied into
  ``<run_dir>/export_<name>_<timestamp>/`` with ``export_manifest.json`` and
  ``SHA256SUMS``, made group-readable (never 0600), and a ready-to-run pull command
  plus a checksum-verify command are returned for the user to run on their laptop.

Settings (all optional, read from the environment / ``.env``):
    APEXA_EXPORT_DIR      destination folder on the edge machine
    APEXA_EXPORT_ROUTE    ssh route to the data host: ``-J user@jumphost`` or a bare
                          ProxyJump spec ``user@jumphost``
    APEXA_EXPORT_ACCOUNT  ``account@host`` that owns the files (default: the current
                          user @ this hostname)
    APEXA_EXPORT_ALLOWED_ROOTS  ':'-separated roots exports may read from (unset =
                          no extra root restriction; secrets are always refused)

No cloud credentials are read, stored or needed: Box/OneDrive/Dropbox sync is the
edge machine's job once the files land in a synced folder.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import apexa_data_guard as _data_guard
import apexa_remote_exec as _rx

MANIFEST_NAME = "export_manifest.json"
SUMS_NAME = "SHA256SUMS"
DEST_PLACEHOLDER = "<YOUR_LOCAL_EXPORT_DIR>"
MAX_PULL_FILES = 2000

# Never export these, whatever root they sit under: keys, tokens, env files.
_SECRET_PARTS = {".ssh", ".gnupg", ".aws", ".azure", ".config/gcloud", ".netrc",
                 ".env", ".git-credentials", ".pgpass", ".boxsync", ".docker"}
_SECRET_NAME_RE = re.compile(r"^(id_[a-z0-9]+(\.pub)?|.*\.(pem|key|p12|pfx)|\.env(\..*)?|"
                             r"credentials(\.json)?|token(s)?\.json)$", re.IGNORECASE)


def _now_tag() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._")
    return cleaned[:80]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


def _file_mode() -> int:
    # Respect the umask, but a deliverable the user's group cannot read is the bug
    # this tool exists to avoid (a 0600 manifest blocked a colleague's pull).
    return (0o666 & ~_umask()) | 0o640


def _dir_mode() -> int:
    return (0o777 & ~_umask()) | 0o750


def settings() -> Dict[str, str]:
    """The export settings as configured, with the documented defaults applied."""
    account = (os.environ.get("APEXA_EXPORT_ACCOUNT") or "").strip()
    if not account:
        try:
            user = getpass.getuser()
        except Exception:  # noqa: BLE001
            user = os.environ.get("USER", "user")
        account = f"{user}@{socket.gethostname()}"
    return {
        "dest_dir": (os.environ.get("APEXA_EXPORT_DIR") or "").strip(),
        "route": (os.environ.get("APEXA_EXPORT_ROUTE") or "").strip(),
        "account": account,
    }


def _route_opts(route: str) -> str:
    """Turn APEXA_EXPORT_ROUTE into ssh options: ``-J ...`` passes through, a bare
    ``user@jump`` becomes ``-J user@jump``."""
    route = (route or "").strip()
    if not route:
        return ""
    return route if route.startswith("-") else f"-J {route}"


def _is_secret(path: Path) -> bool:
    text = path.as_posix()
    parts = set(path.parts)
    if any(p in parts for p in _SECRET_PARTS if "/" not in p):
        return True
    if any(f"/{p}/" in text + "/" for p in _SECRET_PARTS if "/" in p):
        return True
    return bool(_SECRET_NAME_RE.match(path.name))


def _allowed_roots() -> List[str]:
    raw = (os.environ.get("APEXA_EXPORT_ALLOWED_ROOTS") or "").strip()
    return [os.path.normpath(os.path.expanduser(r)) for r in raw.split(":") if r.strip()]


def _path_refusal(path: str) -> Optional[str]:
    """A reason this source path may not be exported, else None."""
    p = Path(os.path.normpath(os.path.expanduser(path)))
    if _is_secret(p):
        return f"{path}: looks like a credential/secret file; exports never include those"
    roots = _allowed_roots()
    if roots and not any(_rx._path_under(str(p), r) for r in roots):
        return f"{path}: outside APEXA_EXPORT_ALLOWED_ROOTS ({':'.join(roots)})"
    return None


def _refused(error: str, **extra) -> Dict[str, Any]:
    return {"tool": "export_results", "status": "refused", "nothing_was_run": True,
            "error": error, **extra}


# ── local enumeration (stage mode) ──────────────────────────────────────────────

def _enumerate_local(paths: List[Path]) -> List[Dict[str, Any]]:
    """[{src, rel}] for every regular file. A directory keeps its own name as the
    top-level folder, so exporting ``run_dir`` yields ``run_dir/...`` entries."""
    entries: List[Dict[str, Any]] = []
    for p in paths:
        if p.is_file():
            entries.append({"src": p, "rel": p.name})
            continue
        for sub in sorted(p.rglob("*")):
            if sub.is_symlink() or not sub.is_file():
                continue
            # A previous export bundle inside the run dir is not a deliverable.
            rel_parts = sub.relative_to(p).parts
            if rel_parts and rel_parts[0].startswith("export_"):
                continue
            if _is_secret(sub):
                continue
            entries.append({"src": sub, "rel": (Path(p.name) / sub.relative_to(p)).as_posix()})
    return entries


def _bundle_parent(paths: List[Path]) -> Path:
    if len(paths) == 1 and paths[0].is_dir():
        return paths[0]
    return Path(os.path.commonpath([str(p if p.is_dir() else p.parent) for p in paths]))


def _place(src: Path, dst: Path) -> str:
    """Hardlink when that cannot change the original's permissions, else copy."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    st = src.stat()
    group_readable = bool(st.st_mode & 0o040)
    if group_readable:
        try:
            os.link(src, dst)
            return "hardlink"
        except OSError:
            pass
    shutil.copy2(src, dst)
    os.chmod(dst, _file_mode())
    return "copy"


def _open_dirs(root: Path) -> None:
    """mkdir honours a strict umask (0700); make every bundle dir group-traversable."""
    os.chmod(root, _dir_mode())
    for d in root.rglob("*"):
        if d.is_dir() and not d.is_symlink():
            os.chmod(d, _dir_mode())


def build_pull_command(bundle_dir: str, dest_dir: str = "", *, route: str = "",
                       account: str = "") -> Dict[str, str]:
    """The commands the user runs ON THEIR LAPTOP to pull and verify a bundle."""
    cfg = settings()
    dest = (dest_dir or cfg["dest_dir"]).rstrip("/")
    account = account or cfg["account"]
    route = route if route else cfg["route"]
    bundle = Path(bundle_dir)
    name = bundle.name
    # Keep a literal "~" / "$HOME" expandable by the user's shell; quote the rest.
    local_parent = dest or DEST_PLACEHOLDER

    def _q(p: str) -> str:
        if p == DEST_PLACEHOLDER:
            return p
        if p.startswith("~/"):
            return "~/" + shlex.quote(p[2:])
        if p.startswith("$HOME/"):
            return '"$HOME"/' + shlex.quote(p[6:])
        return shlex.quote(p)

    local_bundle = f"{local_parent}/{name}"
    ssh_e = f"ssh {_route_opts(route)}".strip()
    pull = (f"mkdir -p {_q(local_parent)} && "
            f"rsync -av -e {shlex.quote(ssh_e)} "
            f"{shlex.quote(account + ':' + str(bundle) + '/')} {_q(local_bundle)}/")
    verify = f"cd {_q(local_bundle)} && shasum -a 256 -c {SUMS_NAME}"
    verify_py = (f"cd {_q(local_bundle)} && python3 -c " + shlex.quote(
        "import json,hashlib;m=json.load(open('" + MANIFEST_NAME + "'));"
        "bad=[f['path'] for f in m['files'] if hashlib.sha256(open(f['path'],'rb').read())"
        ".hexdigest()!=f['sha256']];print('OK' if not bad else 'MISMATCH: '+', '.join(bad))"))
    return {"pull_command": pull, "verify_command": verify,
            "verify_command_python": verify_py, "local_bundle": local_bundle}


def stage_export(paths: List[str], name: str = "", dest_dir: str = "") -> Dict[str, Any]:
    """Stage a bundle next to the analysis and return the edge-machine pull command."""
    resolved = [Path(os.path.expanduser(p)).resolve() for p in paths]
    entries = _enumerate_local(resolved)
    if not entries:
        return _refused("No regular files found under the given paths; nothing to export.")
    seen: Dict[str, Path] = {}
    for e in entries:
        if e["rel"] in seen and seen[e["rel"]] != e["src"]:
            return _refused(f"Two inputs map to the same export name {e['rel']!r} "
                            f"({seen[e['rel']]} and {e['src']}); export them separately "
                            "or export their common directory.")
        seen[e["rel"]] = e["src"]

    parent = _bundle_parent(resolved)
    tag = _safe_name(name)
    bundle = parent / (f"export_{tag}_{_now_tag()}" if tag else f"export_{_now_tag()}")
    refuse = _data_guard.check_write_target(bundle, what="stage an export bundle")
    if refuse:
        return _refused(refuse)
    if bundle.exists():
        return _refused(f"Export bundle {bundle} already exists; retry in a second or "
                        "pass a different name.")
    bundle.mkdir(parents=True)
    os.chmod(bundle, _dir_mode())

    files = []
    for e in entries:
        dst = bundle / e["rel"]
        method = _place(e["src"], dst)
        st = dst.stat()
        files.append({"path": e["rel"], "source": str(e["src"]), "size": st.st_size,
                      "sha256": _sha256(dst), "mtime": st.st_mtime,
                      "mtime_iso": time.strftime("%Y-%m-%dT%H:%M:%S",
                                                 time.localtime(st.st_mtime)),
                      "method": method})
    cfg = settings()
    manifest = {"schema_version": 1, "written_by": "export_results",
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "source_host": socket.gethostname(), "account": cfg["account"],
                "bundle_dir": str(bundle), "n_files": len(files),
                "total_bytes": sum(f["size"] for f in files), "files": files}
    (bundle / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")
    (bundle / SUMS_NAME).write_text("".join(f"{f['sha256']}  {f['path']}\n" for f in files))
    for meta in (MANIFEST_NAME, SUMS_NAME):
        os.chmod(bundle / meta, _file_mode())
    _open_dirs(bundle)

    cmds = build_pull_command(str(bundle), dest_dir)
    dest_set = bool(dest_dir or cfg["dest_dir"])
    notes = ["Run pull_command ON YOUR OWN COMPUTER (laptop/Box machine). The beamline "
             "host cannot connect to your laptop, so it never pushes.",
             f"Pull as {cfg['account']} (the account that owns these files); another "
             "account may be unable to read them."]
    if not dest_set:
        notes.append(f"APEXA_EXPORT_DIR is not set: replace {DEST_PLACEHOLDER} with a folder "
                     "on your computer (e.g. ~/Box/beamtime), or set APEXA_EXPORT_DIR in "
                     "APEXA's .env (or pass dest_dir=) so the command is ready to paste.")
    if not cfg["route"]:
        notes.append("APEXA_EXPORT_ROUTE is not set: the command assumes your laptop can "
                     "ssh to the data host directly. Off-site, set it to a jump host, e.g. "
                     "APEXA_EXPORT_ROUTE='-J you@jumphost'.")
    return {"tool": "export_results", "status": "success", "mode": "stage",
            "bundle_dir": str(bundle), "manifest_path": str(bundle / MANIFEST_NAME),
            "n_files": len(files), "total_bytes": manifest["total_bytes"],
            "files": [{k: f[k] for k in ("path", "size", "sha256", "method")} for f in files],
            "dest_dir": dest_dir or cfg["dest_dir"] or DEST_PLACEHOLDER,
            "dest_dir_configured": dest_set, "route": cfg["route"],
            "account": cfg["account"], **cmds, "notes": notes}


# ── remote enumeration + pull (pull mode) ───────────────────────────────────────

_REMOTE_MANIFEST_PY = r"""
import hashlib, json, os, sys
out = {"files": [], "missing": []}
for p in sys.argv[1:]:
    p = os.path.normpath(p)
    if os.path.isfile(p):
        items = [(p, os.path.basename(p))]
    elif os.path.isdir(p):
        items = []
        base = os.path.basename(p)
        for root, dirs, names in os.walk(p):
            dirs[:] = sorted(d for d in dirs if not (root == p and d.startswith("export_")))
            for n in sorted(names):
                f = os.path.join(root, n)
                if os.path.isfile(f) and not os.path.islink(f):
                    items.append((f, os.path.join(base, os.path.relpath(f, p))))
    else:
        out["missing"].append(p)
        continue
    for f, rel in items:
        h = hashlib.sha256()
        try:
            with open(f, "rb") as s:
                for c in iter(lambda: s.read(1048576), b""):
                    h.update(c)
        except OSError as e:
            out["files"].append({"remote": f, "path": rel, "error": str(e)})
            continue
        st = os.stat(f)
        out["files"].append({"remote": f, "path": rel, "size": st.st_size,
                             "sha256": h.hexdigest(), "mtime": st.st_mtime})
print(json.dumps(out))
"""


def _pull_target(decided_host: str) -> str:
    """ssh target for the pull: APEXA_EXPORT_ACCOUNT when it names the same host
    (files must be read by the account that owns them), else the decided host."""
    acct = (os.environ.get("APEXA_EXPORT_ACCOUNT") or "").strip()
    if acct and "@" in acct:
        a_host = acct.rsplit("@", 1)[1].lower()
        d_host = decided_host.rsplit("@", 1)[-1].lower()
        if a_host == d_host or a_host.split(".", 1)[0] == d_host.split(".", 1)[0]:
            return acct
    return decided_host


def remote_manifest(host: str, paths: List[str]) -> Dict[str, Any]:
    cmd = "python3 -c " + shlex.quote(_REMOTE_MANIFEST_PY) + " " + " ".join(
        shlex.quote(p) for p in paths)
    r = _rx.remote_run(host, cmd, timeout=1800)
    if not r.get("success"):
        return {"error": (r.get("stderr") or "remote manifest failed").strip(),
                "ssh_failed": bool(r.get("ssh_failed"))}
    try:
        return json.loads((r.get("stdout") or "").strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        return {"error": f"could not parse remote manifest: {exc}"}


def pull_export(paths: List[str], host: str, name: str = "", dest_dir: str = "") -> Dict[str, Any]:
    cfg = settings()
    dest = dest_dir or cfg["dest_dir"]
    if not dest:
        return _refused("No destination on this computer: set APEXA_EXPORT_DIR in .env "
                        "(e.g. APEXA_EXPORT_DIR=~/Box/beamtime) or pass dest_dir=.",
                        mode="pull", host=host)
    dest_root = Path(os.path.expanduser(dest)).resolve()
    refuse = _data_guard.check_write_target(dest_root, what="write the export")
    if refuse:
        return _refused(refuse, mode="pull", host=host)

    target = _pull_target(host)
    rm = remote_manifest(target, paths)
    if rm.get("error"):
        extra = {"ssh_hint": _rx.ssh_hint(target)} if rm.get("ssh_failed") else {}
        return _refused(f"Could not build the remote manifest on {target}: {rm['error']}",
                        mode="pull", host=target, **extra)
    if rm.get("missing"):
        return _refused("These paths do not exist on " + target + ": "
                        + ", ".join(rm["missing"]), mode="pull", host=target,
                        missing=rm["missing"])
    files = [f for f in rm.get("files", []) if not _is_secret(Path(f["path"]))]
    if not files:
        return _refused("No regular files found under the given paths on " + target,
                        mode="pull", host=target)
    if len(files) > MAX_PULL_FILES:
        return _refused(f"{len(files)} files exceeds the per-call limit of {MAX_PULL_FILES}; "
                        "export a narrower set (the report, params, manifests) or use the "
                        "staged bundle + rsync from the data host.", mode="pull", host=target)
    rels = [f["path"] for f in files]
    if len(rels) != len(set(rels)):
        return _refused("Two inputs map to the same export name; export them separately "
                        "or export their common directory.", mode="pull", host=target)

    tag = _safe_name(name)
    bundle = dest_root / (f"export_{tag}_{_now_tag()}" if tag else f"export_{_now_tag()}")
    bundle.mkdir(parents=True, exist_ok=False)
    os.chmod(bundle, _dir_mode())
    report = []
    for f in files:
        entry = {"path": f["path"], "remote": f["remote"], "size": f.get("size"),
                 "sha256_remote": f.get("sha256")}
        if f.get("error"):
            entry.update(status="unreadable_remote", error=f["error"])
            report.append(entry)
            continue
        local = bundle / f["path"]
        local.parent.mkdir(parents=True, exist_ok=True)
        g = _rx.remote_get(target, f["remote"], str(local))
        if not g.get("success") or not local.is_file():
            entry.update(status="pull_failed", error=(g.get("stderr") or "").strip())
            report.append(entry)
            continue
        os.chmod(local, _file_mode())
        actual = _sha256(local)
        entry["sha256_local"] = actual
        entry["status"] = "verified" if actual == f.get("sha256") else "checksum_mismatch"
        report.append(entry)

    ok = [e for e in report if e["status"] == "verified"]
    manifest = {"schema_version": 1, "written_by": "export_results", "mode": "pull",
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "source_host": target,
                "bundle_dir": str(bundle), "n_files": len(report),
                "files": [{"path": e["path"], "size": e.get("size"),
                           "sha256": e.get("sha256_remote"), "status": e["status"]}
                          for e in report]}
    (bundle / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")
    (bundle / SUMS_NAME).write_text("".join(f"{e['sha256_remote']}  {e['path']}\n"
                                            for e in ok))
    _open_dirs(bundle)
    status = "success" if len(ok) == len(report) else ("partial" if ok else "error")
    return {"tool": "export_results", "status": status, "mode": "pull", "host": target,
            "bundle_dir": str(bundle), "manifest_path": str(bundle / MANIFEST_NAME),
            "n_files": len(report), "n_verified": len(ok),
            "n_failed": len(report) - len(ok), "files": report,
            "notes": ["Every 'verified' file was re-hashed here and matches the sha256 "
                      "computed on the data host. Do not report any other file as "
                      "delivered."]}


# ── entry point ────────────────────────────────────────────────────────────────

def export_results(paths, name: str = "", dest_dir: str = "", host: str = "") -> Dict[str, Any]:
    """Choose pull vs stage and run it. Returns a JSON-able payload."""
    if isinstance(paths, str):
        paths = [paths]
    paths = [str(p).strip() for p in (paths or []) if str(p).strip()]
    if not paths:
        return _refused("No paths given; pass the files/dirs (or the run directory) to export.")
    expanded = [os.path.normpath(os.path.expanduser(p)) for p in paths]
    refusals = [r for r in (_path_refusal(p) for p in expanded) if r]
    if refusals:
        return _refused("; ".join(refusals))

    decision = _rx.decide_exec_host(*expanded, host=host)
    if decision.get("error"):
        return _refused(decision.get("reason", "ambiguous host"))
    if decision.get("unreachable"):
        return _refused(f"Data host {decision.get('host')} is unreachable over SSH; "
                        "nothing was exported.", ssh_hint=_rx.ssh_hint(decision.get("host") or ""))
    if decision.get("is_remote"):
        out = pull_export(expanded, decision["host"], name=name, dest_dir=dest_dir)
        out["exec_decision"] = decision.get("reason")
        return out

    missing = [p for p in expanded if not os.path.exists(p)]
    if missing:
        return _refused("These paths do not exist on this host (" + socket.gethostname()
                        + "): " + ", ".join(missing), missing=missing)
    out = stage_export(expanded, name=name, dest_dir=dest_dir)
    out["exec_decision"] = decision.get("reason")
    return out
