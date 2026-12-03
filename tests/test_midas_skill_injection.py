"""MIDAS's own per-technique skills are vendored and injected with the spine.

Peter (1-ID, Dec 2026): APEXA was not loading the MIDAS skills. The nf-hedm skill
carries the developers' must-know list, e.g. accept a refinement only if the full
map improves -- the exact mistake APEXA made on the gold NF calibration.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import capsule_registry as cr  # noqa: E402
from apexa_agents import AgentRunner  # noqa: E402

CAPSULES = Path(__file__).resolve().parents[1] / "knowledge_base" / "capsules"


def test_every_vendored_technique_with_a_midas_skill_has_it():
    for t in ("nf-hedm", "ff-hedm", "pf-hedm", "calibrate-integrate", "tomo", "pdf"):
        assert (CAPSULES / t / "SKILL.md").is_file(), t
        body = cr.skill_doc(t)
        assert body and not body.startswith("---"), t          # front matter stripped


def test_spine_context_leads_with_the_midas_skill():
    ctx = cr.spine_context("nf-hedm")
    assert ctx.lstrip().startswith("=== MIDAS skill: nf-hedm")
    assert "full map" in ctx.lower()                            # hard rule 26 reminder


def test_workflow_tools_resolve_to_their_technique():
    assert cr.technique_for_tool("refine_nf_parameters") == "nf-hedm"
    assert cr.technique_for_tool("midas_integrate_series") == "calibrate-integrate"
    assert cr.technique_for_tool("compute_pair_distribution") == "pdf"
    assert cr.technique_for_tool("run_ff_hedm_full_workflow") == "ff-hedm"
    assert cr.technique_for_tool("overlay_ff_nf_results") == ""     # still never guesses
    assert cr.technique_for_tool("query_hedm_knowledge") == ""


def test_first_nf_tool_call_injects_the_skill():
    msg = AgentRunner._maybe_capsule_msg("run_nf_hedm_reconstruction", set(), "{}", {})
    assert msg and "=== MIDAS skill: nf-hedm" in msg["content"]


def test_pin_records_the_skills():
    import json
    pin = json.loads((CAPSULES / "_pin.json").read_text())
    assert "SKILL.md" in pin["techniques"]["nf-hedm"]["files"]
