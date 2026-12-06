import asyncio
import base64
import hashlib
import json
from types import SimpleNamespace

import pytest

from apexa_plan import APEXAPlan, PowderRefinement
from apexa_powder import advise
import gsas2_server as gsas


def test_artifact_publisher_has_one_owner_and_releases_portable_lock(tmp_path, monkeypatch):
    import apexa_powder_exports as exports
    from apexa_sessions import file_lock
    path = tmp_path / "export-request.json"
    path.write_text(json.dumps({"output_dir": str(tmp_path), "max_wait_seconds": 30}))
    published = []
    def publish(*args):
        published.append(args)
        return {"state": "published"}
    monkeypatch.setattr(exports, "publish", publish)
    with file_lock(path.with_suffix('.lock'), blocking=False):
        exports.follow(path)
        assert not published
    exports.follow(path)
    assert len(published) == 1
    assert json.loads((tmp_path / "export-status.json").read_text())["state"] == "published"
    with file_lock(path.with_suffix('.lock'), blocking=False):
        pass


def test_powder_plan_roundtrip_preserves_per_observation_bindings():
    observations = [{"data_path": "lab.xye", "instrument_path": "lab.prm", "cif_paths": ["phase.cif"]},
                    {"data_path": "beamline.xye", "instrument_path": "synchrotron.prm", "cif_paths": ["phase.cif"]}]
    plan = APEXAPlan(technique="powder-refinement", refinement=PowderRefinement(observations=observations))
    restored = APEXAPlan.from_dict(plan.to_dict())
    assert restored.validate() == []
    assert restored.to_powder_refine_kwargs()["observations"] == observations


def test_powder_plan_rejects_missing_instrument():
    plan = APEXAPlan(technique="powder-refinement", refinement=PowderRefinement(observations=[{"data_path": "a"}]))
    assert plan.validate()


def test_trust_does_not_infer_qualification_from_no_warnings():
    result = {"Rwp": 2., "history": [{"accepted": True}], "scientific_status": "provisional"}
    assert gsas._trust(result)["trustworthy"] is False


def test_advisor_sends_image_bytes_with_evidence_identity(tmp_path):
    path = tmp_path / "panel.png"
    data = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j8ioAAAAASUVORK5CYII=")
    path.write_bytes(data)
    bundle = {"observation_id": "observed", "snapshot_sha256": "snapshot",
              "panels": [{"id": "peak_1", "image_path": str(path), "image_sha256": hashlib.sha256(data).hexdigest()}]}
    class Provider:
        async def chat(self, messages, **kwargs):
            self.messages = messages
            return SimpleNamespace(content=json.dumps({"proposals": [], "abstention_reason": "ambiguous peak"}))
    provider = Provider()
    result = asyncio.run(advise(provider, bundle))
    content = provider.messages[1]["content"]
    image = next(block for block in content if block["type"] == "image_url")
    assert base64.b64decode(image["image_url"]["url"].split(",",1)[1]) == data
    assert result["image_count"] == 1
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="contents changed"):
        asyncio.run(advise(provider, bundle))


def test_advisor_rejects_string_only_transport():
    provider = type("ArgoProvider", (), {})()
    with pytest.raises(ValueError, match="structured"):
        asyncio.run(advise(provider, {"panels": []}))


def test_unconfigured_vision_is_explicit(monkeypatch, tmp_path):
    for key in ("APEXA_POWDER_VISION_MODEL", "ARGO_USER", "ANL_USERNAME"):
        monkeypatch.delenv(key, raising=False)
    result = json.loads(asyncio.run(gsas.powder_advise(str(tmp_path / "missing.json"), str(tmp_path))))
    assert result["status"] == "unavailable"


def test_individual_live_job_status(monkeypatch, tmp_path):
    import apexa_powder
    job_id = "a" * 24
    monkeypatch.setattr(gsas, "JOBS_DIR", tmp_path)
    monkeypatch.setattr(apexa_powder, "status", lambda *args: {"jobs": [{"id": job_id, "state": "queued"}]})
    result = json.loads(asyncio.run(gsas.refinement_status(job_id)))
    assert result["status"] == "queued"
    assert result["jobs"][0]["id"] == job_id


def test_powder_report_preserves_provisional_science():
    from apexa_report import build_report, render_html
    report = build_report({"tool": "refinement_status", "status": "complete", "jobs": [
        {"id": "pattern1", "state": "completed", "result": {"Rwp": 2.1, "scientific_status": "provisional",
         "evidence_coverage": {"calibration": {"status": "unavailable"}}, "weight_fractions": {"A": .7, "B": .3}}}]}, with_plates=False)
    assert report.verdict == "look"
    text = render_html(report)
    assert "calibration" in text and "70.00%" in text and "provisional" in text


def test_watcher_dispatches_powder_and_recognizes_submission(monkeypatch):
    import apexa_acquisition_watcher as watcher
    calls = []
    async def submit(**kwargs):
        calls.append(kwargs)
        return json.dumps({"status": "submitted", "job_id": "gsas2-test", "job_ids": ["enginejob"]})
    monkeypatch.setattr(gsas, "powder_refine_submit", submit)
    plan = APEXAPlan(technique="powder-refinement", refinement=PowderRefinement(observations=[
        {"data_path": "scan.xye", "instrument_path": "inst.prm", "cif_paths": ["phase.cif"]}]))
    result = watcher.execute_plan(plan)
    assert calls[0]["observations"][0]["data_path"] == "scan.xye"
    assert watcher._accepted_powder_submission(result)
    assert not watcher._successful_result(result)
    assert not watcher._accepted_powder_submission({"status": "submitted"})


@pytest.mark.parametrize('parameters', [{}, {'atom': -1}, {'atom': True}, {'atom': 99}])
def test_advisor_refuses_ambiguous_atomic_scope(tmp_path, parameters):
    path = tmp_path / 'panel.png'
    path.write_bytes(b'fixture image')
    bundle = {'observation_id': 'obs', 'snapshot_sha256': 'snap',
              'execution_policy': {'sha256': 'policy'}, 'allowed_actions': ['uiso'],
              'atoms': [{'phase_index': 0, 'atom_index': 2}],
              'panels': [{'id': 'p', 'histogram': 0, 'image_path': str(path),
                          'image_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}]}
    proposal = dict(observation_id='obs', snapshot_sha256='snap', action='uiso',
                    histogram=0, phase=0, parameters=parameters, evidence_ids=['p'])
    class Provider:
        async def chat(self, *args, **kwargs):
            return SimpleNamespace(content=json.dumps({'proposals': [proposal]}))
    with pytest.raises(ValueError, match='explicit atom index'):
        asyncio.run(advise(Provider(), bundle))
    proposal['parameters'] = {'atom': 2}
    result = asyncio.run(advise(Provider(), bundle))
    assert result['advisor_provenance']['execution_policy_sha256'] == 'policy'
    assert result['proposals'][0]['parameters'] == {'atom': 2}


def test_loop_filters_stale_policy_and_solver_results():
    from copy import deepcopy
    from apexa_powder_sessions import current_candidates
    bundle = {'execution_policy': {'sha256': 'policy'}, 'snapshot_sha256': 'snap', 'observation_id': 'obs'}
    valid = {'accepted': True, 'status': 'evaluated', 'execution_policy_sha256': 'policy',
             'solver_execution': {'status': 'completed', 'fresh': True}, 'Rwp_after': 12.,
             'proposal': {'snapshot_sha256': 'snap', 'observation_id': 'obs'}}
    stale_policy = {**valid, 'execution_policy_sha256': 'old'}
    stale_solve = {**valid, 'solver_execution': {'status': 'completed', 'fresh': False}}
    nonfinite = {**valid, 'Rwp_after': float('nan')}
    stale_snapshot = deepcopy(valid)
    stale_snapshot['proposal']['snapshot_sha256'] = 'old'
    assert current_candidates([stale_policy, stale_solve, nonfinite, stale_snapshot, valid], bundle) == [valid]
    with pytest.raises(ValueError, match='recorded execution policy'):
        current_candidates([valid], {**bundle, 'execution_policy': None})


def test_improvement_defaults_to_manual_adoption():
    import inspect
    from apexa_powder_sessions import start_improvement
    assert inspect.signature(start_improvement).parameters['auto_adopt'].default is False
    assert inspect.signature(gsas.powder_improve).parameters['auto_adopt'].default is False


def test_review_bridge_prepares_without_refinement(monkeypatch):
    import apexa_powder_review as bridge
    captured = {}
    def call(python, repo, code, payload, timeout):
        captured.update(code=code, payload=payload)
        return {'status': 'awaiting_review', 'refinement_executed': False}
    monkeypatch.setattr(bridge, 'engine_call', call)
    result = bridge.review_call('python', 'repo', 'prepare', dict(
        mode='independent', observations=[{}], refine_atoms=False, bkg_terms=6, recipe={}, output_dir='out'))
    assert result['refinement_executed'] is False
    assert 'ReviewWorkflow.prepare' in captured['code'] and '.advance(' not in captured['code']


def test_parameter_report_preserves_held_displacement_reason():
    from apexa_report import build_report, render_html
    result = {'Rwp': 11., 'scientific_status': 'provisional', 'parameter_audit': {
        'actual_variable_count': 1, 'parameters': [
            {'parameter': ':0:Scale', 'label': 'Scale', 'status': 'refined', 'value': 2.},
            {'parameter': ':0:Shift', 'label': 'Sample displacement', 'status': 'fixed',
             'value': 0., 'eligibility_now': 'verified radius unavailable'}]}}
    spec = build_report({'tool':'refinement_status','jobs':[{'id':'xray','state':'completed','result':result}]},with_plates=False)
    text = render_html(spec)
    assert 'what was refined' in text and 'verified radius unavailable' in text
