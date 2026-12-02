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
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _base_rules(monkeypatch, tmp_path):
    """The original tests cover the base table rules; prediction and persistence
    behaviour is switched on explicitly in the tests below that cover it."""
    monkeypatch.setenv("APEXA_DIAGNOSIS_PREDICTIONS", "0")
    monkeypatch.setenv("APEXA_INVESTIGATION_DIR", str(tmp_path / "inv"))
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


def test_specialist_scope_plus_table_tool(monkeypatch):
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
    assert provider.seen[0][1] == ["midas_integrate_2d_to_1d", "record_hypothesis"]
    assert provider.seen[1][1] == ["midas_integrate_2d_to_1d", "record_hypothesis"]
    assert any(m.get("role") == "system" and "diagnose before changing anything" in m["content"]
               for m in provider.seen[0][0])
    assert len(catalogue) == 1                       # caller's catalogue not mutated


def test_diagnosis_doc_leads_with_apexa_incidents():
    doc = dg._diagnosis_doc("calibrate-integrate")
    assert doc.startswith("# APEXA field incidents")
    assert "raw" in doc and "zarr" in doc
    assert dg._diagnosis_doc("") == ""



# ── predictions (APEXA_DIAGNOSIS_PREDICTIONS) ───────────────────────────────

def test_predictions_required_and_must_differ(monkeypatch):
    monkeypatch.setenv("APEXA_DIAGNOSIS_PREDICTIONS", "1")
    props = dg.record_hypothesis_schema()["function"]["parameters"]["properties"]
    assert {"predicted_if_true", "predicted_if_false"} <= set(props)
    s = dg.DiagnosisState()
    # The incident: "warnings exist" was marked confirmed. Same outcome either way.
    out = json.loads(s.record({
        "hypothesis": "Integrator warnings caused the flat lineout",
        "test": "grep stdout for warnings", "result": "SkipFrame and dark warnings found",
        "predicted_if_true": "warnings appear in the log",
        "predicted_if_false": "Warnings appear in the log.", "status": "confirmed"}))
    assert s.hypotheses[0]["status"] == "inconclusive" and "cannot discriminate" in out["note"]
    out = json.loads(s.record({"hypothesis": "No predictions", "test": "t", "result": "r",
                               "status": "rejected"}))
    assert s.hypotheses[1]["status"] == "inconclusive"
    s.record({"hypothesis": "Integrator geometry differs from calibration",
              "test": "fit ring R vs eta in the cake",
              "predicted_if_true": "rings wave with eta",
              "predicted_if_false": "rings are straight in eta",
              "status": "untested"})
    s.record({"hypothesis": "Integrator geometry differs from calibration",
              "result": "rings wave, 5.1 px amplitude", "status": "confirmed"})
    assert s.hypotheses[2]["status"] == "confirmed"           # predictions carried on the row
    assert "| If true | If false |" in s.table_markdown()
    assert "predicted_if_true" in dg.protocol_text()


def test_schema_has_no_prediction_fields_when_off():
    props = dg.record_hypothesis_schema()["function"]["parameters"]["properties"]
    assert "predicted_if_true" not in props and "predicted_if_true" not in dg.protocol_text()


# ── persistence across turns (APEXA_DIAGNOSIS_PERSIST) ──────────────────────

def _flat_then_record_turns(monkeypatch, persist):
    monkeypatch.setenv("APEXA_DIAGNOSIS_PERSIST", persist)

    async def execute(name, args):
        return LINEOUT_FLAT
    runner = AgentRunner(execute)
    agent = APEXAAgent(name="unified", instructions="x", tool_names=[], temperature=0.3)
    turn1 = _Provider([
        AgentResponse(content="", tool_calls=[ToolCall(
            id="c1", name="midas_integrate_2d_to_1d", arguments={})]),
        AgentResponse(content="", tool_calls=[ToolCall(
            id="c2", name="record_hypothesis",
            arguments={"hypothesis": "Frame 0 is a throwaway frame", "test": "integrate frame 1",
                       "result": "also flat", "status": "rejected"})]),
        AgentResponse(content="Frame selection ruled out."),
    ])
    asyncio.run(runner.run(agent, "integrate", turn1, [], max_iterations=8))
    turn2 = _Provider([AgentResponse(content="Next: compare raw and converted frames.")])
    out2 = asyncio.run(runner.run(agent, "continue", turn2, [], max_iterations=8))
    return turn2, out2


def test_persisted_investigation_is_restated_next_turn(monkeypatch, tmp_path):
    turn2, out2 = _flat_then_record_turns(monkeypatch, "1")
    first = turn2.seen[0][0]
    carry = [m for m in first if m.get("role") == "system"
             and "INVESTIGATION SO FAR" in str(m.get("content"))]
    assert carry and "Frame 0 is a throwaway frame" in carry[0]["content"]
    assert "record_hypothesis" in turn2.seen[0][1]
    assert "Diagnosis triggers" not in out2           # no diagnosis work this turn
    saved = list((tmp_path / "inv").glob("*.json"))
    assert len(saved) == 1 and json.loads(saved[0].read_text())["hypotheses"][0]["status"] == "rejected"


def test_without_persistence_the_next_turn_starts_blank(monkeypatch, tmp_path):
    turn2, _ = _flat_then_record_turns(monkeypatch, "0")
    assert not any("INVESTIGATION SO FAR" in str(m.get("content")) for m in turn2.seen[0][0])
    assert not (tmp_path / "inv").exists()


def test_carryover_stops_after_three_idle_turns():
    s = dg.DiagnosisState()
    s.begin_turn()
    s.observe("midas_integrate_2d_to_1d", {}, LINEOUT_FLAT)
    for _ in range(3):
        s.begin_turn()
        assert s.carryover_message() is not None
    s.begin_turn()
    assert s.carryover_message() is None


def test_file_map_rides_with_protocol_when_enabled(monkeypatch):
    monkeypatch.setattr(dg, "_file_map", lambda: "caked zarr has no raw frames")
    monkeypatch.setenv("APEXA_DIAGNOSIS_FILEMAP", "1")
    m = dg.DiagnosisState().coaching_message("midas_integrate_2d_to_1d", ["x"])
    assert "caked zarr has no raw frames" in m["content"]
    monkeypatch.setenv("APEXA_DIAGNOSIS_FILEMAP", "0")
    m = dg.DiagnosisState().coaching_message("midas_integrate_2d_to_1d", ["x"])
    assert "caked zarr has no raw frames" not in m["content"]



def test_incident_tables_can_be_excluded(monkeypatch):
    monkeypatch.setenv("APEXA_DIAGNOSIS_INCIDENTS", "0")
    assert "APEXA field incidents" not in dg._diagnosis_doc("calibrate-integrate")


def test_first_record_opens_protocol_once():
    s = dg.DiagnosisState()
    s.begin_turn()
    s.record({"hypothesis": "h", "status": "untested"})
    m = s.protocol_on_first_record()
    assert m and "DIAGNOSIS MODE" in m["content"]
    assert s.protocol_on_first_record() is None


def test_brief_message_mentions_predictions_only_when_required(monkeypatch):
    assert "two outcomes" not in dg.brief_message()["content"]
    monkeypatch.setenv("APEXA_DIAGNOSIS_PREDICTIONS", "1")
    assert "two outcomes" in dg.brief_message()["content"]


def test_file_map_is_sourced_and_names_the_input_output_trap():
    text = dg._file_map()
    assert "13b091e2" in text                       # MIDAS commit it was read from
    assert ".analysis.MIDAS.zip" in text and "IntegrationResult" in text
