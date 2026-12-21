"""Shared Agent-Skill registry + loader.

Single source of truth for the tool -> Agent Skill mapping and for reading a
skill's canonical procedure (``.agents/skills/<name>/SKILL.md``) into a model's
context.

History / why this module exists: the mapping used to live only in
``midas_comprehensive_server.py`` and was used solely to *name* skills in
``recommend_workflow`` output — nothing ever read the SKILL.md body into the
agent's context, so the "load the canonical procedure before you run" guidance
was a pointer the model could ignore. This module lets the agent loop
(``apexa_agents.py``) actually pre-load the relevant skill(s) into a specialist's
system prompt, while the server imports the same ``SKILL_FOR_TOOL`` map so the
two never drift.

Kept intentionally dependency-free (stdlib only) so importing it into the agent
loop never spins up the MCP server.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import List

# Anchor to THIS module's directory, not the process CWD — the agent loop uses
# Path.cwd() for the working dir, which is not necessarily the repo root.
SKILLS_DIR = Path(__file__).resolve().parent / ".agents" / "skills"


# tool name -> skill dir name. First token of a tool string is matched by
# ``skill_for_tool`` so "read_grains_summary / compute_grain_stress" resolves on
# the head.
SKILL_FOR_TOOL = {
    "generate_run_report": "apexa-report",
    "read_logbook": "apexa-report",
    "read_esaf": "apexa-report",
    # calibration
    "midas_auto_calibrate": "midas-calibrate",
    "run_ff_calibration": "midas-calibrate",
    "estimate_parameters_from_image": "midas-calibrate",
    # integration
    "midas_integrate_series": "midas-integrate",
    "midas_batch_integrate": "midas-integrate",
    "midas_integrate_2d_to_1d": "midas-integrate",
    "verify_calibrant_integration": "midas-integrate",
    # FF-HEDM
    "run_ff_hedm_full_workflow": "midas-ff-hedm",
    "calibrate_ring_thresholds": "midas-ff-hedm",   # RingThresh procedure (FF §6b)
    "generate_ff_reconstruction_report": "midas-ff-hedm",
    "verify_ff_reconstruction": "midas-ff-hedm",
    "run_ff_pipeline": "midas-ffpipeline",
    "refine_grain_lattice": "midas-ffpipeline",
    # NF / PF / general HEDM
    "run_nf_hedm_reconstruction": "midas-hedm",
    "convert_nf_to_dream3d": "midas-hedm",
    "extract_grain_centroids": "midas-hedm",
    "preprocess_nf_data": "midas-hedm",
    "refine_nf_parameters": "midas-hedm",           # NF refine-params (NF §7)
    "run_pf_hedm_workflow": "midas-hedm",
    # forward simulation (FF ForwardSimulationCompressed / NF simulateNF) —
    # dedicated skill carrying manuals/Forward_Simulation.md procedure + traps
    "run_forward_simulation": "midas-forward-sim",
    "run_nf_forward_simulation": "midas-forward-sim",
    "match_grains": "midas-hedm",
    "calculate_misorientation": "midas-hedm",
    "read_grains_summary": "midas-hedm",
    "compute_grain_stress": "midas-hedm",
    "analyze_slip_systems": "midas-hedm",
    # detector masking
    "build_detector_mask": "midas-mask",
    # tomography (tomo_server.py, TomoPy backend) — survey + reconstruct
    "survey_tomo_stack": "tomo-reconstruct",
    "run_tomo_reconstruction": "tomo-reconstruct",
    # in-situ synthesis XRD (synthesis_server.py) — batch phase evolution vs T
    "synth_ingest_xy": "insitu-synthesis",
    "synth_position_map": "insitu-synthesis",
    "synth_inspect_series": "insitu-synthesis",
    "synth_track_reflection": "insitu-synthesis",
    "synth_identify_phases": "insitu-synthesis",
    "synth_pca_map": "insitu-synthesis",
    "synth_fit_series": "insitu-synthesis",
    "synth_recommend_step": "insitu-synthesis",
    "synth_fit_kinetics": "insitu-synthesis",
    "synth_report": "insitu-synthesis",
    "synth_live_start": "insitu-synthesis",
    "synth_live_status": "insitu-synthesis",
    "synth_live_stop": "insitu-synthesis",
    "furnace_status": "insitu-synthesis",
    "furnace_request_cool": "insitu-synthesis",
    # BCDI (bcdi_server.py, cohere backend)
    "check_bcdi_environment": "bcdi-cohere",
    "pick_bcdi_targets": "bcdi-cohere",
    "setup_bcdi_experiment": "bcdi-cohere",
    "run_bcdi": "bcdi-cohere",
    "summarize_bcdi_run": "bcdi-cohere",
    "estimate_bcdi_fringes": "bcdi-cohere",
    "map_bcdi_reflections": "bcdi-cohere",
    "prepare_bcdi_multipeak": "bcdi-cohere",
    # phase / refinement
    "run_gsas_refinement": "midas-gsasii",
    # autonomous refinement (gsas2_server.py) -- a separate skill from
    # midas-gsasii because the input formats do not overlap: that tool
    # takes MIDAS caked .zarr.zip, these take any powder pattern.
    "refine_pattern": "gsas2-agentic",
    "propose_structures": "gsas2-agentic",
    "refine_series_submit": "gsas2-agentic",
    "refinement_status": "gsas2-agentic",
    "assess_refinement": "gsas2-agentic",
    "plan_refinement": "gsas2-agentic",
    "powder_refine_submit": "gsas2-agentic",
    "powder_job_control": "gsas2-agentic",
    "powder_live_ingest": "gsas2-agentic",
    "powder_report": "gsas2-agentic",
    "powder_evidence": "gsas2-agentic",
    "powder_advise": "gsas2-agentic",
    "powder_trial": "gsas2-agentic",
    "powder_session_create": "gsas2-agentic",
    "powder_session_status": "gsas2-agentic",
    "powder_session_evidence": "gsas2-agentic",
    "powder_session_control": "gsas2-agentic",
    "powder_adopt": "gsas2-agentic",
    "powder_improve": "gsas2-agentic",
    "powder_review_prepare": "gsas2-agentic",
    "powder_review_control": "gsas2-agentic",
    "powder_strategy_sweep_submit": "gsas2-agentic",
    "powder_compare": "gsas2-agentic",
    "gsas2_tutorials": "gsas2-agentic",
    "gsas2_capabilities": "gsas2-agentic",
    "gsas2_workflow_submit": "gsas2-agentic",
    "gsas2_workflow_status": "gsas2-agentic",
    "gsas2_workflow_cancel": "gsas2-agentic",
    # inspect / validate
    "recommend_workflow": "midas-validate",
    "inspect_dataset_file": "midas-validate",
    "validate_parameter_file": "midas-validate",
    "diagnose_parameter_file": "midas-validate",
    # visualize
    "run_midas_viewer": "midas-visualize",
    # motor
    "get_motor_position": "motor-control",
    "move_motor_absolute": "motor-control",
    "move_motor_relative": "motor-control",
    "jog_motor": "motor-control",
    "tweak_motor": "motor-control",
}


def skill_for_tool(tool: str) -> str | None:
    """Resolve the Agent Skill dir for a tool string (matches on the first token)."""
    if not tool:
        return None
    head = tool.strip().split()[0].split("/")[0].strip()
    return SKILL_FOR_TOOL.get(head)


def _strip_frontmatter(text: str) -> str:
    """Drop a leading YAML frontmatter block (``---\\n...\\n---``) if present."""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            nl = text.find("\n", end + 1)
            if nl != -1:
                return text[nl + 1:].lstrip("\n")
    return text


@lru_cache(maxsize=None)
def _load_skill_text_cached(skill_name: str) -> str:
    """Return a skill's SKILL.md body (frontmatter stripped), or "" if missing.

    Cached per process — each SKILL.md is read at most once. Never raises into
    the agent loop; a missing/unreadable file yields "".
    """
    if not skill_name:
        return ""
    path = SKILLS_DIR / skill_name / "SKILL.md"
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    return _strip_frontmatter(raw).strip()


def load_skill_text(skill_name: str) -> str:
    """Check study policy before any warm cache; approved bytes are hash-checked."""
    from apexa_knowledge_policy import current_policy, read_knowledge_text
    if current_policy() is None:
        return _load_skill_text_cached(skill_name)
    if not skill_name:
        return ""
    raw = read_knowledge_text(SKILLS_DIR / skill_name / "SKILL.md")
    return _strip_frontmatter(raw).strip()


load_skill_text.cache_clear = _load_skill_text_cached.cache_clear


def skills_for_tools(tool_names) -> List[str]:
    """Distinct skill dirs for a list of tool names, order preserved."""
    seen: List[str] = []
    for t in tool_names or []:
        sk = skill_for_tool(t)
        if sk and sk not in seen:
            seen.append(sk)
    return seen


_HEADER = (
    "=== CANONICAL PROCEDURE (Agent Skills) — follow before editing parameter "
    "files or running tools ===\n"
    "These are the verified MIDAS handbook procedures for the tools you can call. "
    "They are the source of truth for exact flags, units, paths, and traps. "
    "Prefer them over recall.\n"
)


def skill_context_for_tools(tool_names) -> str:
    """Assemble the injectable skill block for a specialist's tool set.

    Returns "" when no tool maps to a skill (e.g. the unified agent whose
    ``tool_names`` is empty). Otherwise: a short header followed by each relevant
    SKILL.md body.
    """
    names = skills_for_tools(tool_names)
    bodies = []
    for name in names:
        body = load_skill_text(name)
        if body:
            bodies.append(f"\n----- Skill: {name} -----\n{body}")
    if not bodies:
        return ""
    return "\n\n" + _HEADER + "".join(bodies) + "\n"
