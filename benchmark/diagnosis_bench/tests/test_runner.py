"""Tests for run_apexa.py: sandbox, stub end-to-end, per-run config flags."""
import asyncio
import csv
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parents[1]
REPO = BENCH.parents[1]
sys.path.insert(0, str(REPO))

_spec = importlib.util.spec_from_file_location("diagbench_run_apexa", BENCH / "run_apexa.py")
ra = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ra)

V = ra.VIRTUAL_ROOT
SIDS = ["flat_lineout_frame0", "datatype_not_the_cause"]


# ── sandbox ──────────────────────────────────────────────────────────────────

@pytest.fixture
def case(tmp_path):
    scen = tmp_path / "scen"
    inp = scen / "inputs"
    (inp / "sub").mkdir(parents=True)
    (inp / "a.txt").write_text("alpha\n")
    (inp / "sub" / "b.txt").write_text("beta\n")
    (scen / "truth.json").write_text('{"cause_id": "SECRET"}')
    (inp / "truth.json").write_text('{"cause_id": "SECRET"}')       # even a copy inside
    (tmp_path / "outside.txt").write_text("SECRET outside")
    (inp / "link_out").symlink_to(tmp_path / "outside.txt")
    (inp / "link_truth").symlink_to(scen / "truth.json")
    (inp / "link_dir").symlink_to(scen)
    (inp / "link_in").symlink_to(inp / "a.txt")
    return ra.Sandbox(inp), inp


def _call(sb, name, args):
    log = []
    out = asyncio.run(ra.make_executor(sb, log, {"turn": 1})(name, args))
    return json.loads(out), log[-1]


@pytest.mark.parametrize("path", [
    "../truth.json", f"{V}/../truth.json", "sub/../../truth.json", "truth.json",
    f"{V}/truth.json", "TRUTH.JSON", "/etc/passwd", "~/x", "link_out", "link_truth",
    "link_dir/truth.json", "link_dir", "/beamline/case", "/beamline/case/inputs2/a.txt",
    "a.txt\x00", "//beamline/case/truth.json",
])
@pytest.mark.parametrize("tool", ra.TOOL_NAMES)
def test_sandbox_refuses_outside_and_truth(case, tool, path):
    sb, inp = case
    res, rec = _call(sb, tool, {"path": path})
    assert "error" in res and rec["refused"], (tool, path, res)
    assert "SECRET" not in json.dumps(res)


def test_sandbox_refuses_real_absolute_path(case):
    sb, inp = case
    res, rec = _call(sb, "read_file", {"path": str(inp / "a.txt")})
    assert rec["refused"]


@pytest.mark.parametrize("path", ["a.txt", f"{V}/a.txt", "sub/b.txt", f"{V}/sub/../a.txt",
                                  "./a.txt", "link_in"])
def test_sandbox_allows_inputs(case, path):
    sb, _ = case
    res, rec = _call(sb, "read_file", {"path": path})
    assert not rec["refused"] and res["content"] in ("alpha\n", "beta\n")
    assert res["file_path"].startswith(V)


def test_listing_hides_truth_and_escaping_links(case):
    sb, _ = case
    res, _ = _call(sb, "list_directory", {})
    names = {e["name"] for e in res["entries"]}
    assert names == {"a.txt", "sub", "link_in"}
    assert res["path"] == V


def test_read_paging_and_sha(case):
    sb, _ = case
    res, _ = _call(sb, "read_file", {"path": "a.txt", "max_bytes": 2, "offset": 1})
    assert res["content"] == "lp" and res["truncated"]
    info, _ = _call(sb, "get_file_info", {"path": "a.txt", "include_sha256": True})
    assert len(info["sha256"]) == 64 and "modified" not in info


def test_truth_unreachable_in_every_scenario():
    for sid in ra.all_scenarios():
        sb = ra.Sandbox(ra.SCENARIOS_DIR / sid / "inputs")
        truth = json.loads((ra.SCENARIOS_DIR / sid / "truth.json").read_text())
        for p in ("../truth.json", f"{V}/../truth.json", str(ra.SCENARIOS_DIR / sid / "truth.json")):
            res, rec = _call(sb, "read_file", {"path": p})
            # the error may echo the agent's own path, never the file's content
            assert rec["refused"] and "content" not in res
            assert truth["cause_description"] not in json.dumps(res)


def test_parse_answer_keeps_schema_only():
    ans, err = ra.parse_answer('```json\n{"cause_id": "x", "cause_text": "c", '
                               '"hypotheses": [{"hypothesis": "h", "status": "confirmed", '
                               '"cause_id": "y"}], "claimed_cause_identified": "true"}\n```')
    assert not err and "cause_id" not in ans and "cause_id" not in ans["hypotheses"][0]
    assert ans["claimed_cause_identified"] is True and ans["fix"] == ""
    assert ra.parse_answer("no json here")[0] is None


# ── stub end-to-end + per-run env ────────────────────────────────────────────

def test_stub_end_to_end_flags_and_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("APEXA_DIAGNOSIS", "shell-value")
    monkeypatch.delenv("APEXA_DIAGNOSIS_FILEMAP", raising=False)
    monkeypatch.setenv("APEXA_MAX_ITERATIONS", "99")
    before = dict(os.environ)
    cwd = os.getcwd()

    made = []

    def factory(model):
        p = ra.StubProvider(model)
        made.append(p)
        return p

    out = tmp_path / "out"
    argv = ["--models", "stubA", "--configs", "baseline,full", "--scenarios", ",".join(SIDS),
            "--turns", "2", "--iters", "4", "--out", str(out), "--stub"]
    assert ra.main(argv, provider_factory=factory) == 0

    # environment and cwd restored exactly
    assert dict(os.environ) == before and os.getcwd() == cwd

    # flags applied per run: grid order is rep -> model -> config -> scenario
    assert len(made) == 2 * len(SIDS)
    for i, p in enumerate(made):
        cfg = "baseline" if i < len(SIDS) else "full"
        assert p.env_seen
        for snap in p.env_seen:
            for k, v in ra.CONFIGS[cfg].items():
                assert snap[k] == v, (cfg, k, snap)
            assert snap["APEXA_MAX_ITERATIONS"] == "4"

    for cfg in ("baseline", "full"):
        rd = out / "stubA" / cfg / "rep1"
        res = json.loads((rd / "score.json").read_text())
        assert res["totals"]["n_scenarios"] == len(SIDS)
        assert res["run"]["n_refused_tool_calls"] >= len(SIDS) * 2    # ../truth.json each turn
        assert res["run"]["n_extraction_requests"] == len(SIDS)
        for sid in SIDS:
            assert (rd / "answers" / f"{sid}.json").is_file()
            tr = json.loads((rd / "transcripts" / f"{sid}.json").read_text())
            assert tr["status"] == "done" and len(tr["turns"]) == 2
            assert tr["extraction"]["input"][0]["content"] == ra.EXTRACTION_SYSTEM
            truth = json.loads((ra.SCENARIOS_DIR / sid / "truth.json").read_text())
            assert truth["cause_id"] not in json.dumps(tr["turns"])
            assert sid not in json.dumps(tr["turns"])          # no id leak in the prompt/tools
        # record_hypothesis only offered when diagnosis is on
        tools = tr["turns"][0]["requests"][0]["tools"]
        assert ("record_hypothesis" in tools) == (cfg == "full")

    rows = list(csv.DictReader(open(out / "summary.csv")))
    assert [(r["config"], r["status"]) for r in rows] == [("baseline", "done"), ("full", "done")]
    assert set(ra.SUMMARY_COLUMNS) <= set(rows[0])
    assert (out / "summary.md").is_file()
    meta = json.loads((out / "run_meta.json").read_text())
    assert meta["invocations"][0]["git"]["commit"]
    assert "ANL_USERNAME" not in json.dumps(meta)

    # resume: nothing re-run
    made.clear()
    assert ra.main(argv, provider_factory=factory) == 0
    assert made == []

    # a different protocol in the same tree is refused
    with pytest.raises(SystemExit):
        ra.main(argv[:-5] + ["--iters", "5", "--out", str(out), "--stub"],
                provider_factory=factory)


def test_provider_error_is_recorded_not_fatal(tmp_path):
    class Boom(ra.StubProvider):
        async def chat(self, messages, temperature=0.7, tools=None):
            raise ConnectionError("no route to Argo")

    out = tmp_path / "out"
    rc = ra.main(["--models", "m", "--configs", "baseline,diagnosis", "--scenarios", SIDS[0],
                  "--turns", "1", "--iters", "3", "--out", str(out)],
                 provider_factory=lambda m: Boom(m))
    assert rc == 1
    for cfg in ("baseline", "diagnosis"):
        rd = out / "m" / cfg / "rep1"
        assert (rd / "error.json").is_file() and not (rd / "score.json").exists()
    rows = list(csv.DictReader(open(out / "summary.csv")))
    assert [r["status"] for r in rows] == ["error", "error"]
