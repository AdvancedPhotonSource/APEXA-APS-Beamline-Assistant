"""apexa_scheduler: live PBS limits, access lists, script rendering, submit flow."""
import json
from pathlib import Path

import pytest

import apexa_scheduler as S

QSTAT = (Path(__file__).parent / "fixtures_pioneer_qstat.json").read_text()


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = {"targets": {
        "califone": {"scheduler": "pbs", "submit_host": "pioneer.example", "default_queue": "cpu_only",
                     "job_dir": "/home/u/apexa_jobs", "locked_queues": ["integration"], "internet": False, "activate": "source /opt/env/bin/activate"},
        "slurmy": {"scheduler": "slurm", "submit_host": "login.example", "default_queue": "gpu",
                   "job_dir": "/h/jobs", "queues": {"gpu": {"max_ngpus": 4}}}}}
    p = tmp_path / "compute_targets.json"
    p.write_text(json.dumps(reg))
    monkeypatch.setenv("APEXA_COMPUTE_TARGETS_FILE", str(p))
    monkeypatch.setenv("APEXA_JOB_LEDGER", str(tmp_path / "jobs.jsonl"))
    return p


def fake_remote(responses, calls):
    def run(host, command, **kw):
        calls.append(command)
        for key, out in responses:
            if key in command:
                return {"success": True, "return_code": 0, "stdout": out, "stderr": ""}
        return {"success": False, "return_code": 1, "stdout": "", "stderr": "unexpected"}
    return run


def test_live_pioneer_limits_parse():
    q = S.parse_pbs_queues(QSTAT)
    assert q["cpu_only"]["max_ncpus"] == 112 and q["cpu_only"]["max_walltime"] == "96:00:00"
    assert q["training"]["max_ngpus"] == 2 and q["training"]["min_ngpus"] == 1
    assert q["inference"]["max_mem_gb"] == 256


def test_access_list_user_or_group():
    q = S.parse_pbs_queues(QSTAT)
    assert S.may_submit(q["cpu_only"], "ptripathi", ["xsdxmi"])
    assert not S.may_submit(q["cpu_only"], "s20hedm", ["s20hedm"])
    # integration admits three named users (and group xsdmpe) only
    assert S.may_submit(q["integration"], "dbeniwal", [])
    assert not S.may_submit(q["integration"], "ptripathi", ["xsdxmi"])


def test_check_request_names_every_violation():
    q = S.parse_pbs_queues(QSTAT)["cpu_only"]
    probs = S.check_request(q, ncpus=200, ngpus=1, mem=600, walltime="97:00:00")
    assert len(probs) == 4
    assert S.check_request(q, ncpus=112, ngpus=0, mem=512, walltime="96:00:00") == []
    gpu = S.parse_pbs_queues(QSTAT)["training"]
    assert any("at least 1 GPU" in p for p in S.check_request(gpu, ncpus=8, ngpus=0, mem=None, walltime="1:00:00"))


def test_units():
    assert S.walltime_seconds("1-02:00:00") == 93600
    assert S.walltime_seconds("30:00") == 1800
    assert S.mem_gb("4194304kb") == 4.0 and S.mem_gb("64G") == 64.0


def test_pbs_script_matches_califone_guide(registry):
    t = S.get_target("califone")
    sc = S.render_script(t, command="python run.py", queue="training", job_name="j", ncpus=8,
                         ngpus=1, mem=64, walltime="02:00:00", workdir="/gdata/x", log_file="/h/j.log")
    for line in ("#PBS -q training", "#PBS -l ncpus=8", "#PBS -l ngpus=1", "#PBS -l mem=64gb",
                 "#PBS -l walltime=02:00:00", "cd /gdata/x", "source /opt/env/bin/activate", "python run.py"):
        assert line in sc
    assert "trap" in sc  # end marker survives a failing command under set -e


def test_slurm_script(registry):
    sc = S.render_script(S.get_target("slurmy"), command="x", queue="gpu", job_name="j", ncpus=4,
                         ngpus=2, mem=None, walltime="01:00:00", workdir="/w", log_file="/l")
    assert "#SBATCH --gres=gpu:2" in sc and "#SBATCH --partition=gpu" in sc


def test_submit_refuses_over_limit_without_qsub(registry, monkeypatch):
    calls = []
    monkeypatch.setattr(S, "remote_run", fake_remote([("qstat -Qf", "ptripathi\nxsdxmi\n" + QSTAT)], calls))
    r = S.submit("califone", "python a.py", ncpus=500)
    assert r["status"] == "refused" and r["nothing_was_run"] and r["limits_source"] == "live scheduler"
    assert not any("qsub" in c for c in calls)


def test_submit_refuses_queue_you_cannot_use(registry, monkeypatch):
    monkeypatch.setattr(S, "remote_run", fake_remote([("qstat -Qf", "s20hedm\ns20hedm\n" + QSTAT)], []))
    r = S.submit("califone", "python a.py", queue="cpu_only")
    assert r["status"] == "refused" and any("access list" in p for p in r["problems"])


def test_submit_then_status(registry, monkeypatch):
    calls = []
    job = {"Jobs": {"125.pioneer": {"job_state": "F", "queue": "cpu_only", "Exit_status": 0,
                                    "exec_host": "califone/0*4", "resources_used": {"walltime": "00:01:01"}}}}
    monkeypatch.setattr(S, "remote_run", fake_remote([
        ("qstat -Qf", "ptripathi\nxsdxmi\n" + QSTAT), ("qsub", "125.pioneer.xray.aps.anl.gov\n"),
        ("qstat -fx", json.dumps(job)), ("tail -n", "APEXA job end rc=0\n")], calls))
    r = S.submit("califone", "python a.py", ncpus=4, job_name="t1")
    assert r["status"] == "submitted" and r["job_id"] == "125.pioneer.xray.aps.anl.gov"
    assert "<<'__APEXA_JOB_SCRIPT_END__'" in calls[-1]
    st = S.status("califone", r["job_id"])
    assert st["state"] == "finished" and st["log_tail"].startswith("APEXA job end")


def test_failed_exit_is_failed(registry, monkeypatch):
    job = {"Jobs": {"9.p": {"job_state": "F", "Exit_status": 1}}}
    monkeypatch.setattr(S, "remote_run", fake_remote([("qstat -fx", json.dumps(job))], []))
    assert S.status("califone", "9.p")["state"] == "failed"


def test_unreachable_falls_back_to_registry_limits(registry, monkeypatch):
    monkeypatch.setattr(S, "remote_run", lambda *a, **k: {"success": False, "return_code": 255, "stdout": "", "stderr": ""})
    r = S.submit("slurmy", "x", ngpus=8, dry_run=True)
    assert r["status"] == "refused" and r["limits_source"].startswith("registry")


def test_bad_inputs_refused(registry):
    with pytest.raises(S.SchedulerError):
        S.get_target("nope")
    with pytest.raises(S.SchedulerError):
        S.status("califone", "1; rm -rf ~")


def test_example_registry_loads(monkeypatch):
    monkeypatch.setenv("APEXA_COMPUTE_TARGETS_FILE", str(Path(S.__file__).with_name("compute_targets.example.json")))
    assert set(S.load_targets()) == {"califone", "polaris"}


def test_locked_queue_needs_explicit_request(registry):
    with pytest.raises(S.SchedulerError, match="locked"):
        S.submit("califone", "x", queue="integration", dry_run=True)


def test_offline_risks_flagged(registry, monkeypatch):
    monkeypatch.setattr(S, "remote_run", fake_remote([("qstat -Qf", "ptripathi\nxsdxmi\n" + QSTAT)], []))
    r = S.submit("califone", "pip install torch && python a.py", dry_run=True)
    assert r["status"] == "dry_run" and any("installs packages" in w for w in r["warnings"])
    assert S.offline_risks("midas-integrate-v2 p.txt --image f.tif") == []


def test_usage_and_memory_warning(registry, monkeypatch):
    job = {"Jobs": {"9.p": {"job_state": "F", "Exit_status": 137,
                            "resources_used": {"mem": "63gb", "walltime": "00:10:00"},
                            "Resource_List": {"mem": "64gb", "ncpus": 8}}}}
    monkeypatch.setattr(S, "remote_run", fake_remote([("qstat -fx", json.dumps(job))], []))
    st = S.status("califone", "9.p")
    assert st["state"] == "failed" and "out-of-memory" in st["memory_warning"]
    assert st["usage"]["mem"] == {"used": "63gb", "requested": "64gb"}


def test_purged_job_known_to_ledger_is_gone_not_error(registry, monkeypatch):
    (Path(S._job_ledger())).write_text(json.dumps({"target": "califone", "job_id": "7.p", "log_file": "/h/x.log"}) + "\n")
    def run(host, command, **kw):
        if "qstat -fx" in command:
            return {"success": False, "return_code": 153, "stdout": "", "stderr": "qstat: Unknown Job Id 7.p"}
        return {"success": True, "return_code": 0, "stdout": "APEXA job end rc=0\n", "stderr": ""}
    monkeypatch.setattr(S, "remote_run", run)
    st = S.status("califone", "7.p")
    assert st["state"] == "gone" and "rc=0" in st["log_tail"]


def test_scheduler_bin_prefixes_path(monkeypatch):
    seen = []
    monkeypatch.setattr(S, "remote_run", lambda h, c, **k: seen.append(c) or {"success": True, "stdout": ""})
    S._run({"submit_host": "h", "scheduler_bin": "/opt/pbs/bin"}, "qstat")
    assert seen[0].startswith("export PATH=/opt/pbs/bin:$PATH; qstat")
