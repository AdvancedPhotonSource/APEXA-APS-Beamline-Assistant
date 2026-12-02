"""export_results: stage a verified bundle on the data host, or pull to the edge."""
import asyncio
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apexa_export  # noqa: E402
import apexa_remote_exec as rx  # noqa: E402


def _sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("APEXA_EXPORT_DIR", "APEXA_EXPORT_ROUTE", "APEXA_EXPORT_ACCOUNT",
              "APEXA_EXPORT_ALLOWED_ROOTS", "APEXA_FORCE_REMOTE_EXEC",
              "APEXA_ALLOW_DATA_WRITE", "APEXA_PROTECTED_DATA_ROOTS"):
        monkeypatch.delenv(k, raising=False)
    # Stage-mode tests must never SSH anywhere: any probe reports "not there".
    monkeypatch.setattr(rx, "remote_run", lambda *a, **k: {
        "success": False, "ssh_failed": False, "stdout": "", "stderr": "mocked"})
    monkeypatch.setattr(rx, "remote_get", lambda *a, **k: pytest.fail("unexpected scp"))


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "analysis" / "run_000269"
    (d / "figs").mkdir(parents=True)
    (d / "report.html").write_text("<html>report</html>")
    (d / "refined_MIDAS_params_v2.txt").write_text("Lsd 1000000\n")
    (d / "figs" / "rail.png").write_bytes(b"\x89PNG" + bytes(range(50)))
    secret = d / "manifest.json"
    secret.write_text('{"ok": 1}')
    os.chmod(secret, 0o600)  # the 0600 manifest that blocked another account
    return d


# ── stage mode ────────────────────────────────────────────────────────────────

def test_stage_bundle_manifest_hashes_and_permissions(run_dir, monkeypatch):
    monkeypatch.setenv("APEXA_EXPORT_DIR", "~/Box/beamtime 2026")
    monkeypatch.setenv("APEXA_EXPORT_ROUTE", "-J alice@jump.aps.anl.gov")
    monkeypatch.setenv("APEXA_EXPORT_ACCOUNT", "s1iduser@copland")
    out = apexa_export.export_results([str(run_dir)], name="ceria cal")
    assert out["status"] == "success" and out["mode"] == "stage"
    bundle = Path(out["bundle_dir"])
    assert bundle.parent == run_dir and bundle.name.startswith("export_ceria_cal_")

    manifest = json.loads((bundle / "export_manifest.json").read_text())
    assert manifest["n_files"] == 4
    rels = {f["path"] for f in manifest["files"]}
    assert rels == {"run_000269/report.html", "run_000269/refined_MIDAS_params_v2.txt",
                    "run_000269/figs/rail.png", "run_000269/manifest.json"}
    for f in manifest["files"]:
        staged = bundle / f["path"]
        assert f["sha256"] == _sha(staged) == _sha(f["source"])
        assert f["size"] == staged.stat().st_size
        assert "mtime" in f
        assert staged.stat().st_mode & 0o040, f"{f['path']} not group-readable"
    # The 0600 source was copied, not hardlinked (a hardlink would keep 0600 or
    # chmod the original); the original keeps its own mode.
    m = next(f for f in manifest["files"] if f["path"].endswith("manifest.json"))
    assert m["method"] == "copy"
    assert stat.S_IMODE((run_dir / "manifest.json").stat().st_mode) == 0o600
    for meta in ("export_manifest.json", "SHA256SUMS"):
        assert (bundle / meta).stat().st_mode & 0o040
    assert bundle.stat().st_mode & 0o050 == 0o050

    sums = (bundle / "SHA256SUMS").read_text().splitlines()
    assert len(sums) == 4 and all(len(line.split("  ")[0]) == 64 for line in sums)

    cmd = out["pull_command"]
    assert "-J alice@jump.aps.anl.gov" in cmd
    assert f"s1iduser@copland:{bundle}/" in cmd
    assert "Box/'beamtime 2026'" in cmd or "Box/beamtime 2026" in cmd
    assert cmd.startswith("mkdir -p ~/")  # ~ left for the laptop's shell to expand
    assert "shasum -a 256 -c SHA256SUMS" in out["verify_command"]
    assert out["dest_dir_configured"] is True


def test_stage_verify_command_actually_verifies(run_dir, tmp_path):
    out = apexa_export.export_results([str(run_dir)], dest_dir=str(tmp_path / "laptop"))
    bundle = Path(out["bundle_dir"])
    # Simulate the laptop: copy the bundle where the command expects it, then run
    # the python verify one-liner exactly as returned.
    shutil.copytree(bundle, tmp_path / "laptop" / bundle.name)
    r = subprocess.run(out["verify_command_python"], shell=True, capture_output=True,
                       text=True)
    assert r.stdout.strip() == "OK", r.stderr


def test_stage_placeholder_when_dest_unset(run_dir):
    out = apexa_export.export_results([str(run_dir / "report.html")])
    assert out["status"] == "success"
    assert apexa_export.DEST_PLACEHOLDER in out["pull_command"]
    assert out["dest_dir_configured"] is False
    assert any("APEXA_EXPORT_DIR" in n for n in out["notes"])
    # Default account: current user @ this host.
    assert "@" in out["account"]
    # single file → bundle beside it
    assert Path(out["bundle_dir"]).parent == run_dir


def test_stage_skips_previous_export_bundles(run_dir):
    first = apexa_export.export_results([str(run_dir)], name="a")
    second = apexa_export.export_results([str(run_dir)], name="b")
    assert second["n_files"] == first["n_files"] == 4


def test_stage_bare_route_becomes_jump(run_dir, monkeypatch):
    monkeypatch.setenv("APEXA_EXPORT_ROUTE", "bob@gateway")
    out = apexa_export.export_results([str(run_dir / "report.html")])
    assert "ssh -J bob@gateway" in out["pull_command"]


# ── refusals ────────────────────────────────────────────────────────────────────

def test_missing_path_refused_nothing_run(run_dir):
    missing = str(run_dir / "nope.html")
    out = apexa_export.export_results([str(run_dir / "report.html"), missing])
    assert out["status"] == "refused" and out["nothing_was_run"] is True
    assert missing in out["error"]
    assert not any(p.name.startswith("export_") for p in run_dir.iterdir())


def test_empty_paths_refused():
    out = apexa_export.export_results([])
    assert out["status"] == "refused" and out["nothing_was_run"]


def test_secret_paths_refused(tmp_path):
    key = tmp_path / ".ssh" / "id_ed25519"
    key.parent.mkdir()
    key.write_text("PRIVATE")
    out = apexa_export.export_results([str(key)])
    assert out["status"] == "refused" and "secret" in out["error"]


def test_outside_allowed_roots_refused(run_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("APEXA_EXPORT_ALLOWED_ROOTS", str(tmp_path / "elsewhere"))
    out = apexa_export.export_results([str(run_dir)])
    assert out["status"] == "refused" and "APEXA_EXPORT_ALLOWED_ROOTS" in out["error"]


def test_bundle_inside_raw_data_tree_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("APEXA_PROTECTED_DATA_ROOTS", str(tmp_path))
    raw = tmp_path / "exp" / "data"
    raw.mkdir(parents=True)
    (raw / "frame.h5").write_bytes(b"x")
    out = apexa_export.export_results([str(raw)])
    assert out["status"] == "refused" and out["nothing_was_run"]
    assert not any(p.name.startswith("export_") for p in raw.iterdir())


# ── pull mode (SSH transport mocked) ─────────────────────────────────────────

class _FakeRemote:
    """A fake data host whose filesystem is a local tmp dir."""

    def __init__(self, root, corrupt=()):
        self.root = Path(root)
        self.corrupt = set(corrupt)
        self.gets = []
        self.runs = []

    def remote_run(self, host, command, **kw):
        self.runs.append((host, command))
        # Execute the generated python manifest script locally — the same code
        # the data host would run.
        r = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
        return {"success": r.returncode == 0, "stdout": r.stdout, "stderr": r.stderr,
                "ssh_failed": False, "host": host}

    def remote_get(self, host, remote_path, local_path, **kw):
        self.gets.append((host, remote_path))
        data = Path(remote_path).read_bytes()
        if Path(remote_path).name in self.corrupt:
            data += b"corrupted in transit"
        Path(local_path).write_bytes(data)
        return {"success": True, "stderr": "", "host": host}


def test_pull_mode_fetches_and_verifies(run_dir, tmp_path, monkeypatch):
    fake = _FakeRemote(run_dir)
    monkeypatch.setattr(rx, "remote_run", fake.remote_run)
    monkeypatch.setattr(rx, "remote_get", fake.remote_get)
    monkeypatch.setenv("APEXA_EXPORT_ACCOUNT", "s1iduser@datahost")
    dest = tmp_path / "Box"
    out = apexa_export.export_results([str(run_dir)], name="cal", dest_dir=str(dest),
                                      host="datahost")
    assert out["status"] == "success" and out["mode"] == "pull", out
    assert out["n_verified"] == 4 and out["n_failed"] == 0
    assert out["host"] == "s1iduser@datahost"  # pulled as the owning account
    assert all(h == "s1iduser@datahost" for h, _ in fake.gets)
    bundle = Path(out["bundle_dir"])
    assert bundle.parent == dest
    for f in out["files"]:
        assert f["status"] == "verified"
        assert _sha(bundle / f["path"]) == f["sha256_remote"]
    assert (bundle / "export_manifest.json").is_file()


def test_pull_mode_flags_checksum_mismatch(run_dir, tmp_path, monkeypatch):
    fake = _FakeRemote(run_dir, corrupt={"report.html"})
    monkeypatch.setattr(rx, "remote_run", fake.remote_run)
    monkeypatch.setattr(rx, "remote_get", fake.remote_get)
    out = apexa_export.export_results([str(run_dir)], dest_dir=str(tmp_path / "d"),
                                      host="datahost")
    assert out["status"] == "partial"
    bad = [f for f in out["files"] if f["status"] != "verified"]
    assert [f["path"] for f in bad] == ["run_000269/report.html"]
    assert bad[0]["status"] == "checksum_mismatch"


def test_pull_mode_missing_remote_path_refused(run_dir, tmp_path, monkeypatch):
    fake = _FakeRemote(run_dir)
    monkeypatch.setattr(rx, "remote_run", fake.remote_run)
    monkeypatch.setattr(rx, "remote_get", fake.remote_get)
    gone = str(run_dir / "gone.txt")
    out = apexa_export.export_results([gone], dest_dir=str(tmp_path / "d"), host="datahost")
    assert out["status"] == "refused" and out["nothing_was_run"]
    assert gone in out["error"] and not fake.gets


def test_pull_mode_requires_destination(run_dir, monkeypatch):
    fake = _FakeRemote(run_dir)
    monkeypatch.setattr(rx, "remote_run", fake.remote_run)
    out = apexa_export.export_results([str(run_dir)], host="datahost")
    assert out["status"] == "refused" and "APEXA_EXPORT_DIR" in out["error"]
    assert not fake.runs


def test_pull_mode_ssh_failure_gives_hint(run_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(rx, "remote_run", lambda *a, **k: {
        "success": False, "ssh_failed": True, "stdout": "", "stderr": "Permission denied"})
    out = apexa_export.export_results([str(run_dir)], dest_dir=str(tmp_path / "d"),
                                      host="datahost")
    assert out["status"] == "refused" and "ssh_hint" in out


# ── MCP tool + surface ─────────────────────────────────────────────────────────

def test_mcp_tool_returns_json(run_dir):
    from beamline_core_server import export_results
    out = json.loads(asyncio.run(export_results([str(run_dir / "report.html")])))
    assert out["tool"] == "export_results" and out["status"] == "success"


def test_export_is_on_core_surface_and_searchable():
    from apexa_toolsurface import CORE_TOOLS
    assert "export_results" in CORE_TOOLS
