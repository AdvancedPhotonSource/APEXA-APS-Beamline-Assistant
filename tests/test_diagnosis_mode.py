"""Diagnosis mode: triggers from recorded checks, contradictions, hypothesis table.

Cases come from the 1-ID LaB6 incident (Dec 2026): the calibration gate passed at
0.013 px while every integrated lineout was flat, and the agent reported causes it
never tested.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apexa_diagnosis as dg  # noqa: E402
from apexa_agents import AgentResponse, AgentRunner, APEXAAgent, ToolCall  # noqa: E402

PF = "/data/rollett/refined_MIDAS_params_v2.txt"

GATE_PASS = json.dumps({"status": "success", "artifact_path": PF,
                        "gate": {"verdict": "PASS", "median_px": 0.013}})
LINEOUT_FLAT = json.dumps({"status": "warning", "postcondition": {
    "verdict": "NO_SIGNAL", "param_file": PF, "median_abs_offset_px": None,
    "message": "3/34 predicted LaB6 rings show signal"}})
LINEOUT_OFFSET = json.dumps({"status": "warning", "postcondition": {
    "verdict": "PASS", "param_file": PF, "median_abs_offset_px": 3.1}})


def test_plain_success_does_not_trigger():
    s = dg.DiagnosisState()
    assert s.observe("read_file", {}, "plain text") == []
    assert s.observe("midas_auto_calibrate", {}, GATE_PASS) == []
    assert not s.active


def test_failing_verdict_and_pass_qc_trigger_once():
    s = dg.DiagnosisState()
    new = s.observe("midas_integrate_2d_to_1d", {}, LINEOUT_FLAT)
    assert any("NO_SIGNAL" in r for r in new) and s.active
    assert s.observe("midas_integrate_2d_to_1d", {}, LINEOUT_FLAT) == []   # no repeat
    qc = json.dumps({"status": "success", "rings": [{"ring": 1, "pass_qc": False}]})
    assert any("pass_qc = false" in r for r in s.observe("peak_qc", {}, qc))
    assert s.observe("verify_ff_reconstruction", {},
                     json.dumps({"status": "fail", "summary": "0 seeds"}))[0].startswith(
        "verify_ff_reconstruction returned status 'fail'")


def test_gate_pass_then_no_signal_is_a_contradiction():
    s = dg.DiagnosisState()
    s.observe("midas_auto_calibrate", {}, GATE_PASS)
    new = s.observe("midas_integrate_2d_to_1d", {}, LINEOUT_FLAT)
    assert any(r.startswith("CONTRADICTION") and "0.013" in r for r in new)


def test_residual_jump_is_a_contradiction_but_small_change_is_not():
    s = dg.DiagnosisState()
    s.observe("midas_auto_calibrate", {}, GATE_PASS)
    new = s.observe("verify_calibrant_integration", {"param_file": PF}, LINEOUT_OFFSET)
    assert any("3.1 px" in r for r in new)
    s2 = dg.DiagnosisState()
    s2.observe("midas_auto_calibrate", {}, GATE_PASS)
    ok = json.dumps({"postcondition": {"verdict": "PASS", "param_file": PF,
                                       "median_abs_offset_px": 0.08}})
    assert s2.observe("midas_integrate_2d_to_1d", {}, ok) == []


def test_different_param_files_never_contradict():
    s = dg.DiagnosisState()
    s.observe("midas_auto_calibrate", {}, GATE_PASS)
    other = LINEOUT_OFFSET.replace(PF, "/data/other/params.txt")
    assert not any(r.startswith("CONTRADICTION")
                   for r in s.observe("midas_integrate_2d_to_1d", {}, other))


def test_record_hypothesis_updates_rows_and_keeps_verdicts_honest():
    s = dg.DiagnosisState()
    out = json.loads(s.record({"hypothesis": "Frame 0 is a GE5 throwaway frame",
                               "test": "integrate FrameNr 1", "status": "untested"}))
    assert out["status"] == "recorded" and out["row"] == 1
    # 'rejected' without a result is downgraded, not trusted
    out = json.loads(s.record({"hypothesis": "frame 0 is a GE5 throwaway frame",
                               "status": "rejected"}))
    assert s.hypotheses[0]["status"] == "inconclusive" and "note" in out
    s.record({"hypothesis": "Frame 0 is a GE5 throwaway frame",
              "result": "FrameNr_1 lineout also flat (median 2590, max 2740)",
              "status": "ruled_out"})
    assert len(s.hypotheses) == 1 and s.hypotheses[0]["status"] == "rejected"
    assert json.loads(s.record({"hypothesis": "x", "status": "maybe"}))["status"] == "error"
    assert json.loads(s.record({"status": "untested"}))["status"] == "error"


def test_annotate_final_appends_table_and_flags_untested_cause():
    s = dg.DiagnosisState()
    assert s.annotate_final("All good.") == "All good."      # inactive: untouched
    s.observe("midas_integrate_2d_to_1d", {}, LINEOUT_FLAT)
    s.record({"hypothesis": "Wrong DataType", "test": "rerun with DataType 8",
              "result": "still flat", "status": "rejected"})
    text = s.annotate_final("The root cause is the zarr conversion.")
    assert "| 1 | Wrong DataType | rerun with DataType 8 | still flat | rejected |" in text
    assert "Unverified" in text and "NO_SIGNAL" in text
    s.record({"hypothesis": "Conversion dropped the data",
              "test": "compare raw /exchange/data frame 1 with zarr frame 1",
              "result": "raw max 61000, zarr max 2740", "status": "confirmed"})
    assert "Unverified" not in s.annotate_final("The root cause is the zarr conversion.")


def test_coaching_message_sends_protocol_once():
    s = dg.DiagnosisState()
    m1 = s.coaching_message("midas_integrate_2d_to_1d", ["a"])
    m2 = s.coaching_message("midas_integrate_2d_to_1d", ["b"])
    assert "DIAGNOSIS MODE" in m1["content"] and "DIAGNOSIS MODE" not in m2["content"]
    assert s.coaching_message("x", []) is None


def test_env_switches(monkeypatch):
    monkeypatch.setenv("APEXA_DIAGNOSIS", "0")
    assert not dg.enabled()
    monkeypatch.setenv("APEXA_DIAGNOSIS_REASONING_EFFORT", "off")
    assert dg.reasoning_effort() is None
    monkeypatch.delenv("APEXA_DIAGNOSIS_REASONING_EFFORT")
    assert dg.reasoning_effort() == "high"


# ── through the real loop ───────────────────────────────────────────────────

class _Provider:
    structured_tools = True

    def __init__(self, script):
        self.model = "stubmodel"
        self._script = list(script)
        self.seen = []
        self.reasoning_effort = None
        self.efforts = []

    async def chat(self, messages, temperature=0.7, tools=None):
        self.seen.append(([dict(m) for m in messages],
                          [(t.get("function") or t).get("name") for t in tools or []]))
        self.efforts.append(self.reasoning_effort)
        return self._script.pop(0) if self._script else AgentResponse(content="done")


def test_loop_triggers_records_and_annotates(monkeypatch):
    monkeypatch.delenv("APEXA_DIAGNOSIS", raising=False)
    monkeypatch.delenv("APEXA_DIAGNOSIS_REASONING_EFFORT", raising=False)
    executed = []

    async def execute(name, args):
        executed.append(name)
        return LINEOUT_FLAT

    provider = _Provider([
        AgentResponse(content="", tool_calls=[ToolCall(
            id="c1", name="midas_integrate_2d_to_1d", arguments={"param_file": PF})]),
        AgentResponse(content="", tool_calls=[ToolCall(
            id="c2", name="record_hypothesis",
            arguments={"hypothesis": "Frame 0 is a throwaway frame",
                       "test": "integrate frame 1", "result": "also flat",
                       "status": "rejected"})]),
        AgentResponse(content="The lineout is flat; next test is raw vs zarr frame 1."),
    ])
    agent = APEXAAgent(name="unified", instructions="x", tool_names=[], temperature=0.3)
    out = asyncio.run(AgentRunner(execute).run(agent, "integrate", provider, [],
                                               max_iterations=8))
    assert executed == ["midas_integrate_2d_to_1d"]          # record_hypothesis is client-side
    assert "record_hypothesis" in provider.seen[0][1]
    second_msgs = provider.seen[1][0]
    assert any(m.get("role") == "system" and "DIAGNOSIS MODE" in str(m.get("content"))
               for m in second_msgs)
    assert provider.efforts[0] is None and provider.efforts[1] == "high"
    assert "| 1 | Frame 0 is a throwaway frame |" in out and "rejected" in out


def test_specialist_gets_table_tool_only_after_a_trigger(monkeypatch):
    monkeypatch.delenv("APEXA_DIAGNOSIS", raising=False)
    catalogue = [{"type": "function", "function": {
        "name": "midas_integrate_2d_to_1d", "description": "integrate",
        "parameters": {"type": "object", "properties": {}}}}]

    async def execute(name, args):
        return LINEOUT_FLAT

    provider = _Provider([
        AgentResponse(content="", tool_calls=[ToolCall(
            id="c1", name="midas_integrate_2d_to_1d", arguments={})]),
        AgentResponse(content="Flat lineout; not diagnosed yet."),
    ])
    agent = APEXAAgent(name="AnalysisAgent", instructions="x",
                       tool_names=["midas_integrate_2d_to_1d"], temperature=0.3)
    asyncio.run(AgentRunner(execute).run(agent, "integrate", provider, catalogue,
                                         max_iterations=6))
    assert provider.seen[0][1] == ["midas_integrate_2d_to_1d"]
    assert provider.seen[1][1] == ["midas_integrate_2d_to_1d", "record_hypothesis"]
    assert len(catalogue) == 1                       # caller's catalogue not mutated


def test_diagnosis_doc_leads_with_apexa_incidents():
    doc = dg._diagnosis_doc("calibrate-integrate")
    assert doc.startswith("# APEXA field incidents")
    assert "raw" in doc and "zarr" in doc
    assert dg._diagnosis_doc("") == ""
