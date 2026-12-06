"""Thin platform bridge to the engine's scientist-reviewed preparation stages."""
from apexa_powder import engine_call


def review_call(python, repo, action, payload):
    prefix = "from agentic_gsas2.review_workflow import ReviewWorkflow\n"
    if action == "prepare":
        if payload.get("mode") not in ("independent", "joint"):
            raise ValueError("review mode must be independent or joint")
        if type(payload.get("refine_atoms")) is not bool or type(payload.get("bkg_terms")) is not int or not 1 <= payload["bkg_terms"] <= 36:
            raise ValueError("refine_atoms must be boolean and bkg_terms must be 1..36")
        code = prefix + '''from dataclasses import replace
from pathlib import Path
from agentic_gsas2.config import AgentConfig
config=replace(AgentConfig(),refine_atoms=payload['refine_atoms'],bkg_terms=payload['bkg_terms'],recipe=payload['recipe'])
obs=payload['observations']
if not obs: raise ValueError('observations must not be empty')
groups=[obs] if payload['mode']=='joint' else [[o] for o in obs]
root=Path(payload['output_dir']).expanduser().resolve()
reviews=[ReviewWorkflow.prepare(group,str(root/('review_%03d'%i)),config=config,workspace_dir=str(root)) for i,group in enumerate(groups)]
print(json.dumps(dict(status='awaiting_review',refinement_executed=False,workspace_dir=str(root),reviews=reviews)))'''
        return engine_call(python, repo, code, payload, timeout=120)
    operations = {
        "status": "workflow.status()",
        "revise": "workflow.revise(payload['plan'],expected_revision=payload['expected_revision'],expected_plan_sha256=payload['expected_plan_sha256'])",
        "advance": "workflow.advance(expected_revision=payload['expected_revision'],expected_plan_sha256=payload['expected_plan_sha256'],reviewer=payload['reviewer'],review_note=payload['review_note'])",
    }
    if action not in operations:
        raise ValueError("action must be status, revise or advance")
    code = prefix + "workflow=ReviewWorkflow(payload['review_dir'])\nprint(json.dumps(" + operations[action] + "))"
    return engine_call(python, repo, code, payload, timeout=600 if action == "advance" else 120)
