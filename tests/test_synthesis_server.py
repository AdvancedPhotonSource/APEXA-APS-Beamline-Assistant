"""Tests for synthesis_server.py — argument plumbing, env gating, error honesty."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import synthesis_server as S  # noqa: E402


@pytest.fixture
def captured(monkeypatch):
    calls = []

    def fake(subcmd, args, timeout=600, need_engine=False):
        calls.append((subcmd, list(args), timeout, need_engine))
        return {"status": "success"}

    monkeypatch.setattr(S, "_run_runner", fake)
    return calls


def _run(coro):
    return json.loads(asyncio.run(coro))


def test_fit_series_builds_his_recipe(captured):
    out = _run(S.synth_fit_series("/d/processed_S.h5", ["NFPP", "Na2FeP2O7", "NaFePO4"],
                                  abc_scale_permil=[5, 10, -10], begin=28, d_min=3.6, d_max=6,
                                  constraints="cooling", d_dependent_width=True))
    assert out["tool"] == "synth_fit_series"
    sub, args, timeout, engine = captured[0]
    assert sub == "fit" and engine is True and timeout >= 1800
    assert args[args.index("--phases") + 1] == "NFPP,Na2FeP2O7,NaFePO4"
    assert args[args.index("--abc-scale") + 1] == "5,10,-10"
    assert "--sd" in args and args[args.index("--begin") + 1] == "28"
    assert args[args.index("--constraints") + 1] == "cooling"


def test_ingest_passes_negative_calibration_safely(captured):
    out = _run(S.synth_ingest_xy(["/d/sam16_ramp772"], 0.1190806, 0.0264679, -2.00334e-09,
                                 2.338793, name="Sample16",
                                 t_calibration=[-2.5085, 0.97155, -7.7603e-05]))
    assert out["tool"] == "synth_ingest_xy"
    sub, args, _, engine = captured[0]
    assert sub == "ingest" and engine is False
    assert "--p2=-2.00334e-09" in args and "--t-cal=-2.5085,0.97155,-7.7603e-05" in args
    assert _run(S.synth_ingest_xy([], 1, 1, 1, 1))["status"] == "error"
    assert _run(S.synth_ingest_xy(["/x"], 1, 1, 1, 1, t_calibration=[1, 2]))["status"] == "error"



def test_position_map_args_and_validation(captured):
    out = _run(S.synth_position_map(["/d/zprofile_x"], 0.014, 0.0264, -3.3e-09, 2.4,
                                    detector=2, phases=["NFPP"], cif_dir="/c"))
    assert out["tool"] == "synth_position_map"
    sub, args, _, engine = captured[0]
    assert sub == "posmap" and engine is False
    assert "--p2=-3.3e-09" in args and "--column=2" in args
    assert args[args.index("--phases") + 1] == "NFPP"
    assert _run(S.synth_position_map([], 1, 1, 1, 1))["status"] == "error"
    assert _run(S.synth_position_map(["/x"], 1, 1, 1, 1, detector=3))["status"] == "error"
    assert _run(S.synth_position_map(["/x"], 1, 1, 1, 1, phases=["A"]))["status"] == "error"
    assert len(captured) == 1

def test_fit_series_rejects_mismatched_abc(captured):
    out = _run(S.synth_fit_series("/x.h5", ["A", "B"], abc_scale_permil=[1]))
    assert out["status"] == "error" and not captured


def test_fit_series_requires_phases(captured):
    assert _run(S.synth_fit_series("/x.h5", []))["status"] == "error"


def test_recommend_defaults_match_his_runs(captured):
    _run(S.synth_recommend_step(h5_path="/x.h5", replay=True))
    sub, args, _, engine = captured[0]
    assert sub == "recommend" and engine is False
    val = lambda k: args[args.index(k) + 1]
    assert (val("--box"), val("--change"), val("--dmin"), val("--dmax"), val("--d-min")) == \
        ("5", "2.0", "2.0", "20.0", "2.3")
    assert "--replay" in args


def test_recommend_rejects_unknown_signal(captured):
    assert _run(S.synth_recommend_step(signal="vibes"))["status"] == "error"


def test_error_payload_tells_model_nothing_was_computed(monkeypatch):
    monkeypatch.setattr(S, "_run_runner", lambda *a, **k: {"status": "error", "error": "boom"})
    out = _run(S.synth_inspect_series("/x.h5"))
    assert out["status"] == "error" and "Nothing was computed" in out["note"]


def test_env_missing_is_structured(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "DEFAULT_SYNTH_PYTHON", str(tmp_path / "no-python"))
    monkeypatch.setattr(S, "_ENV_PROBE_CACHE", None)
    out = S._run_runner("inspect", ["--h5", "x"])
    assert out["status"] == "error" and "APEXA_SYNTH_PYTHON" in out["error"]


def test_engine_required_only_for_fit(monkeypatch):
    monkeypatch.setattr(S, "_ENV_PROBE_CACHE", "")          # stack import ok
    monkeypatch.setattr(S, "DEFAULT_SYNTH_PYTHON", sys.executable)
    monkeypatch.setattr(S, "SYNTH_CODE", "")
    assert S._env_ok(need_engine=False) is None
    assert "APEXA_SYNTH_CODE" in S._env_ok(need_engine=True)


def test_tool_names_do_not_collide_with_xrd_ct_capsule():
    import capsule_registry as cr
    for name in ("synth_inspect_series", "synth_pca_map", "synth_fit_series",
                 "synth_recommend_step", "synth_fit_kinetics", "synth_report"):
        assert cr.technique_for_tool(name) != "xrd-ct"


def test_report_findings_flag_uniformly_poor_fit():
    import apexa_synthesis_report as SR
    man = {"scans": [28, 29, 30], "TC": [465, 480, 495], "reduced_chi2": 2205.0,
           "recipe": {"phases": ["A", "B"]},
           "transparency": {"per_scan_Rp": [0.82, 0.83, 0.84], "params_at_bounds": [],
                            "phase_zero_scale_scans": {}}}
    verdict, note, F, A = SR.findings(man)
    assert verdict == "look" and "poor fit" in note


def test_lattice_expansion_flags_non_thermal_motion(tmp_path):
    import apexa_synthesis_report as SR
    csv = tmp_path / "t.csv"
    rows = ["TC,weight1,a1,b1,c1,weight2,a2,b2,c2"]
    for i, T in enumerate(range(466, 702, 15)):
        f = i / 15
        # phase 1: a grows 3% (non-thermal); phase 2: 0.3% (thermal), frozen
        rows.append(f"{T},0.2,{18.0*(1+0.03*f)},6.56,{10.7*(1+0.002*f)},0.8,6.5,{9.5*(1+0.003*f)},11.0")
    csv.write_text("\n".join(rows))
    exp = SR.lattice_expansion(str(csv), ["NFPP", "Na2FeP2O7"], ["Na2FeP2O7"], [])
    flagged = {e["param"] for e in exp if e["exceeds"]}
    assert flagged == {"a1"}                   # c1 at 0.2% and frozen phase 2 not flagged
    man = {"scans": list(range(16)), "TC": list(range(466, 702, 15)), "reduced_chi2": 1.0,
           "recipe": {"phases": ["NFPP", "Na2FeP2O7"]}, "outputs": {"table_csv": str(csv)},
           "transparency": {"per_scan_Rp": [0.4] * 16, "params_at_bounds": [],
                            "phase_zero_scale_scans": {},
                            "constraint_frozen_phases": ["Na2FeP2O7"]}}
    verdict, note, *_ = SR.findings(man)
    assert verdict == "look" and "thermal expansion" in note


def test_report_findings_pass_and_interior_dropout():
    import apexa_synthesis_report as SR
    base = {"scans": [28, 29, 30, 31], "TC": [465, 480, 495, 510], "reduced_chi2": 10.0,
            "recipe": {"phases": ["A", "B"]}}
    # his own reference fits sit at median Rp ~0.42-0.47 — that must not read as poor
    ok = dict(base, transparency={"per_scan_Rp": [0.42, 0.44, 0.43, 0.47],
                                  "params_at_bounds": [], "phase_zero_scale_scans": {"A": [31]}})
    assert SR.findings(ok)[0] == "pass"        # absent at the window edge = physics
    mid = dict(base, transparency={"per_scan_Rp": [0.1, 0.11, 0.1, 0.12],
                                   "params_at_bounds": [], "phase_zero_scale_scans": {"A": [29]}})
    assert SR.findings(mid)[0] == "look"


def test_furnace_command_needs_operator_approval():
    from tests.test_agent_loop import _client_with_fake_session
    client = _client_with_fake_session()
    client._tool_registry["furnace_request_cool"] = "core"   # the fake session's only server
    args = {"target_temperature_C": 25, "ramp_rate_C_per_min": 30, "reason": "NFPP endpoint"}
    assert "NOT commanded" in asyncio.run(client.execute_tool_call("furnace_request_cool", args))

    async def _deny(tool_name, arguments, command):
        assert tool_name == "furnace_request_cool" and "cool to 25" in command
        return False
    client.permission_callback = _deny
    assert "NOT commanded" in asyncio.run(client.execute_tool_call("furnace_request_cool", args))


def test_live_start_validates_before_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "_env_ok", lambda need_engine=False: None)
    monkeypatch.setattr(S, "LIVE_DIR", tmp_path)
    assert _run(S.synth_live_start(["/x.xy"], str(tmp_path), 0, 1, 0, 2, criterion="bad"))["status"] == "error"
    assert "not a synth_fit_series" in _run(S.synth_live_start(["/x.xy"], str(tmp_path), 0, 1, 0, 2))["error"]
    assert "run_id" in _run(S.synth_live_status("../../etc"))["error"]


def test_live_start_passes_objective_and_hold(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "_env_ok", lambda need_engine=False: None)
    monkeypatch.setattr(S, "LIVE_DIR", tmp_path / "live")
    cal = tmp_path / "cal"
    cal.mkdir()
    (cal / "apexa_synthesis_manifest.json").write_text(
        json.dumps({"recipe": {"phases": ["NFPP", "Na2FeP2O7", "NaFePO4"]}}))
    bad = _run(S.synth_live_start(["/x"], str(cal), 0, 1, 0, 2, objective_weights={"Carbon": 1}))
    assert bad["status"] == "error" and "Carbon" in bad["error"]
    launched = []

    class FakeProc:
        pid = 4242

    monkeypatch.setattr(S.subprocess, "Popen", lambda args, **kw: launched.append(args) or FakeProc())
    out = _run(S.synth_live_start(["/x"], str(cal), 0, 1, -1e-9, 2.4, hold_temperature_C=440,
                                  objective_weights={"NaFePO4": -0.5}))
    assert out["status"] == "submitted"
    args = launched[0]
    assert "--objective=NaFePO4:-0.5" in args and "--hold-T=440" in args and "--hold-band=5.0" in args


def test_track_reflection_args_and_validation(captured):
    out = _run(S.synth_track_reflection("/d/p.h5", [5.603, 5.34], names=["NFPP_011", "NFPP_534"],
                                        begin=60, end=106, noise_T_range_C=[260, 400],
                                        x_axis="time"))
    assert out["tool"] == "synth_track_reflection"
    sub, args, _, engine = captured[0]
    assert sub == "track" and engine is False
    assert args[args.index("--d") + 1] == "5.603,5.34"
    assert args[args.index("--names") + 1] == "NFPP_011,NFPP_534"
    assert "--noise-T=260,400" in args and args[args.index("--begin") + 1] == "60"
    assert args[args.index("--x-axis") + 1] == "time"
    assert _run(S.synth_track_reflection("/x", []))["status"] == "error"
    assert _run(S.synth_track_reflection("/x", [5.6], names=["a", "b"]))["status"] == "error"
    assert _run(S.synth_track_reflection("/x", [5.6], x_axis="scan"))["status"] == "error"
    assert _run(S.synth_track_reflection("/x", [5.6], noise_T_range_C=[1]))["status"] == "error"
    assert len(captured) == 1


def test_identify_phases_args(captured):
    out = _run(S.synth_identify_phases("/d/p.h5", ["/c/a.cif", "/c/dir"], begin=107, end=111,
                                       reference_begin=97, reference_end=104))
    assert out["tool"] == "synth_identify_phases"
    sub, args, timeout, _ = captured[0]
    assert sub == "identify"
    assert args[args.index("--cifs") + 1:args.index("--cifs") + 3] == ["/c/a.cif", "/c/dir"]
    assert args[args.index("--ref-begin") + 1] == "97" and args[args.index("--ref-end") + 1] == "104"
    assert _run(S.synth_identify_phases("/x", []))["status"] == "error"
