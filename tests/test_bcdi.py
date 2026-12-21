"""BCDI (cohere) support: configs, FF targets, lint, results, runner probe, server."""
import asyncio
import json
import math
import os
import stat
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

import apexa_bcdi as B

ROOT = Path(__file__).resolve().parents[1]
LAYER = ROOT / "tests" / "data" / "bcdi_ff_layer"


# ── configs ─────────────────────────────────────────────────────────────────

def test_config_parse_strips_comments_and_round_trips():
    text = ('diffractometer = "20ide"\n// a comment line\n#DetX = 1714.9\nDetX = 1476.25\n'
            'energy = 41.97  // keV\nroi = [96, 950, 80, 80]\ncontrol_peak = None\nunwrap = True\n'
            'data_dir = "/a/b#c"\n')
    d = B.parse_cohere_config(text)
    assert d == {"diffractometer": "20ide", "DetX": 1476.25, "energy": 41.97,
                 "roi": [96, 950, 80, 80], "control_peak": None, "unwrap": True,
                 "data_dir": "/a/b#c"}
    assert B.parse_cohere_config(B.format_cohere_config(d)) == d


# ── FF targets ──────────────────────────────────────────────────────────────

def test_targets_on_real_midas_output():
    r = B.bcdi_targets(LAYER, [35772])
    assert r["status"] == "success" and r["n_targets"] == 12
    for t in r["targets"]:
        assert t["hkl_confident"] and t["cos"] > 0.9999
        h = (t["h"], t["k"], t["l"])
        assert sum(x * x for x in h) == (3 if t["RingNr"] == 1 else 4)   # {111} / {200}
        assert t["name"] == f"gr35772_s{t['SpotID']}"


def test_omega_pair_gives_one_hkl():
    """A reflection seen at ω and ω+180° with η → −η is the same hkl."""
    t = B.bcdi_targets(LAYER, [35772])["targets"]
    by = {}
    for x in t:
        by.setdefault((x["h"], x["k"], x["l"]), []).append(x)
    pairs = [v for v in by.values() if len(v) == 2]
    assert pairs
    for a, b in pairs:
        assert abs(abs(a["Omega"] - b["Omega"]) - 180) < 15
        assert abs(a["Eta"] + b["Eta"]) < 5


def _rot(seed=3):
    q = np.random.default_rng(seed).normal(size=4)
    q /= np.linalg.norm(q)
    w, x, y, z = q
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def test_inverse_of_the_forward_geometry():
    """Forward-simulate a spot for a known hkl and orientation; assign it back."""
    a, lam, lsd = 3.6, 0.2952, 1.0e6
    O = _rot()
    hk = {"h": [], "k": [], "l": [], "RingNr": [], "g1": [], "g2": [], "g3": []}
    for h in [(1, 1, 1), (-1, 1, 1), (1, -1, 1), (1, 1, -1), (-1, -1, 1), (-1, 1, -1), (1, -1, -1), (-1, -1, -1)]:
        for k, v in zip(("h", "k", "l"), h):
            hk[k].append(v)
        hk["RingNr"].append(1)
        for k, v in zip(("g1", "g2", "g3"), np.array(h) / a):
            hk[k].append(v)
    hk = {k: np.array(v, float) for k, v in hk.items()}
    for h in [(1, 1, 1), (-1, 1, -1)]:
        g_s = O @ (np.array(h, float) / a)
        gx_target = -(g_s @ g_s) * lam / 2
        r = math.hypot(g_s[0], g_s[1])
        if abs(gx_target) > r:
            continue
        phi = math.atan2(g_s[1], g_s[0])
        w = math.acos(gx_target / r) - phi      # cos(w+phi)·r = gx_target
        c, s = math.cos(w), math.sin(w)
        g_l = np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]]) @ g_s
        ko = np.array([1 / lam, 0, 0]) + g_l
        y, z = lsd * ko[1] / ko[0], lsd * ko[2] / ko[0]
        got, cos = B.assign_hkl(B.g_crystal(O, lsd, y, z, math.degrees(w)), 1, hk)
        assert got == h and cos > 0.999999


def test_targets_refuses_missing_files(tmp_path):
    assert B.bcdi_targets(tmp_path, [1])["status"] == "error"


# ── lint ────────────────────────────────────────────────────────────────────

DEV3 = {"cpu_xlogy": True, "cpu_get": 8, "threshold_int_cast": True, "deterministic": False,
        "mp_geometry_unsupported": ["aps_1ide", "aps_20ide"], "dark_fallback_ignored": ["aps_20ide"]}


def _mp_confs(**mp):
    base = {"scan": "1, 2", "orientations": [[1, 0, 0], [0, 1, 0]], "hkl_in": [1, 0, 0],
            "hkl_out": [0, 1, 0], "sample_axis": [0, 1, 0], "twin_plane": [0, 0, 1],
            "adapt_threshold_init": 0.0, "adapt_threshold_vals": [0.7, 0.8]}
    base.update(mp)
    return {"config": {"working_dir": "/w", "experiment_id": "e", "scan": "1, 2",
                       "beamline": "aps_20ide", "multipeak": True},
            "config_instr": {"data_dir": "/d", "darkfield_filename": "/d/dark.tif"},
            "config_rec": {"processing": "auto"}, "config_mp": base}


def _keys(traps, sev=None):
    return {t["key"] for t in traps if sev is None or t["severity"] == sev}


def test_multipeak_geometry_unsupported_is_an_error_unless_peaks_prepared():
    assert "multipeak" in _keys(B.lint_experiment(_mp_confs(), DEV3), "error")
    assert "multipeak" not in _keys(B.lint_experiment(_mp_confs(), DEV3, peak_geometry=True))
    ok = dict(DEV3, mp_geometry_unsupported=[])
    assert "multipeak" not in _keys(B.lint_experiment(_mp_confs(), ok))


def test_twin_plane_parallel_to_sample_axis_is_an_error():
    assert "twin_plane" in _keys(B.lint_experiment(_mp_confs(twin_plane=[0, 1, 0]), {}), "error")
    assert "twin_plane" not in _keys(B.lint_experiment(_mp_confs(twin_plane=[0, 0, 1]), {}))


def test_integer_threshold_warns_only_on_builds_that_truncate():
    c = _mp_confs(adapt_threshold_init=0)
    assert "adapt_threshold_init" in _keys(B.lint_experiment(c, DEV3, peak_geometry=True), "warning")
    fixed = dict(DEV3, threshold_int_cast=False)
    assert "adapt_threshold_init" not in _keys(B.lint_experiment(c, fixed, peak_geometry=True))


def test_cpu_processing_and_missing_dark():
    c = _mp_confs()
    c["config_rec"]["processing"] = "np"
    c["config_instr"].pop("darkfield_filename")
    t = B.lint_experiment(c, DEV3, peak_geometry=True)
    assert "processing" in _keys(t, "error")          # multi-peak .get() crash
    assert "reproducibility" in _keys(t, "info")
    # prepared peaks skip the beamline preprocess, the only step that uses the dark
    assert "darkfield_filename" not in _keys(t, "warning")
    single = {k: dict(v) for k, v in c.items() if k != "config_mp"}
    single["config"]["multipeak"] = False
    assert "darkfield_filename" in _keys(B.lint_experiment(single, DEV3), "warning")


def test_unknown_build_runs_only_build_independent_checks():
    t = B.lint_experiment({"config": {"beamline": "aps_20ide"}, "config_instr": {}}, {})
    assert _keys(t) == {"working_dir", "experiment_id", "scan", "data_dir", "DetZ"}


# ── results ─────────────────────────────────────────────────────────────────

def _results(tmp_path, *, rise=False, low_peak=False, edge=False):
    d = tmp_path / "exp" / "results_phasing"
    d.mkdir(parents=True)
    err = list(np.linspace(0.5, 0.02, 40)) + ([0.2] if rise else [0.021])
    (d / "errors.txt").write_text("\n".join(map(str, err)))
    (d / "metrics.txt").write_text("{'chi': 0.0774, 'sharpness': 1271.9, 'summed_phase': 8445.3, 'area': 17946}")
    if low_peak:
        np.savetxt(d / "peak_weights.txt", [[1, 1, 1], [0.9, 1.0, 0.3]])
    s = np.zeros((8, 8, 8), bool)
    s[2:6, 2:6, 2:6] = True
    if edge:
        s[0, 4, 4] = True
    np.save(d / "support.npy", s)
    return tmp_path / "exp"


def test_summary_reads_metrics_and_is_quiet_when_clean(tmp_path):
    r = B.summarize_results(_results(tmp_path))
    x = r["results"][0]
    assert x["metrics"]["chi"] == pytest.approx(0.0774) and x["findings"] == []
    assert x["support_voxels"] == 64 and r["flagged"] is False


def test_summary_flags_rise_low_peak_and_edge(tmp_path):
    r = B.summarize_results(_results(tmp_path, rise=True, low_peak=True, edge=True))
    titles = " ".join(f["title"] for f in r["results"][0]["findings"])
    assert "Final error" in titles and "Peak(s) [2]" in titles and "edge" in titles


def test_summary_without_results(tmp_path):
    assert B.summarize_results(tmp_path)["status"] == "error"


def test_report_provider_draws_bcdi_plates(tmp_path):
    pytest.importorskip("matplotlib")
    from apexa_workflow_plates import bcdi_plates
    exp = _results(tmp_path, low_peak=True)
    rng = np.random.default_rng(0)
    np.save(exp / "results_phasing" / "image.npy",
            (rng.random((8, 8, 8)) * np.exp(1j * rng.random((8, 8, 8)))).astype(np.complex64))
    plates, finds, tiles, meta = bcdi_plates(str(exp))
    assert {p.key.split("_")[1] for p in plates} >= {"err", "obj", "w"}
    assert any(t.key == "chi (final)" for t in tiles)
    assert meta["title"].startswith("BCDI")
    # no APEXA run log: the recipe says so rather than inventing a build
    assert any(a["title"] == "How it was run" for a in meta["appendix"])


def test_bcdi_surface_render_is_a_shaded_isosurface():
    pytest.importorskip("scipy")
    from apexa_workflow_plates import _surface_render
    z, y, x = np.mgrid[-10:11, -10:11, -10:11]
    amp = (x**2 + y**2 + z**2 < 49).astype(float)
    val, shade, hit = _surface_render(amp, y.astype(float), elev=0, azim=0)  # y lies in the image plane
    assert 100 < hit.sum() < 400                     # a disc of radius ~7, not the whole array
    assert np.nanmax(val) > 0 > np.nanmin(val)       # the colour field reaches the surface
    assert shade[hit].max() > shade[hit].min()       # lit, not flat
    _, _, hit_cut = _surface_render(amp, x.astype(float), elev=0, azim=0, clip=True)
    assert hit_cut.sum() <= hit.sum()


def test_bcdi_recipe_carries_conf_geometry_and_apexa_log(tmp_path):
    import json
    import apexa_report as R
    exp = _results(tmp_path, low_peak=False)
    (exp / "conf").mkdir(exist_ok=True)
    (exp / "conf" / "config_rec").write_text('algorithm_sequence = "3* (20*ER+180*HIO)+20*ER"\n')
    (exp / "mp_356_011").mkdir()
    (exp / "mp_356_011" / "geometry").write_text("hkl = [0, 1, 1]\n")
    (exp / "apexa_bcdi_log.json").write_text(json.dumps([{
        "time": "2026-12-18T10:00:00", "event": "run_bcdi", "status": "success", "host": "copland",
        "build": {"python": "/env/bin/python", "versions": {"cohere": "4.4.0"}},
        "env": {"CUDA_PATH": "/usr/local/cuda-12.8"},
        "commands": [{"command": "cohere_reconstruction x", "rc": 0, "elapsed_s": 12.0}],
        "apexa_changes": ["CUDA_PATH set to the toolkit matching cupy's NVRTC"]}]))
    spec = R.build_report({}, run_dir=str(exp), source_path=str(exp))
    titles = [a["title"] for a in spec.appendix]
    assert "conf/config_rec" in titles and "mp_356_011/geometry" in titles
    log = next(a for a in spec.appendix if a["title"] == "How APEXA ran it")
    assert "cohere 4.4.0" in log["text"] and "CUDA_PATH=/usr/local/cuda-12.8" in log["text"]
    assert "APEXA: CUDA_PATH set" in log["text"] and "rc=0" in log["text"]
    html = R.render_html(spec)
    assert "algorithm_sequence" in html and "How APEXA ran it" in html
    assert spec.to_dict()["appendix"]


def test_bcdi_report_header_and_data_plate_from_conf(tmp_path):
    pytest.importorskip("matplotlib")
    tifffile = pytest.importorskip("tifffile")
    import apexa_report as R
    exp = _results(tmp_path, low_peak=False)
    (exp / "conf").mkdir(exist_ok=True)
    (exp / "conf" / "config").write_text('experiment_id = "gr1"\nscan = "356"\nbeamline = "aps_20ide"\n')
    (exp / "conf" / "config_instr").write_text('detector = "Lambda"\nenergy = 41.97\n')
    (exp / "phasing_data").mkdir()
    tifffile.imwrite(str(exp / "phasing_data" / "data.tif"),
                     np.random.default_rng(1).poisson(3, (6, 8, 10)).astype(np.float32))
    spec = R.build_report({}, run_dir=str(exp), source_path=str(exp))
    assert spec.title == "BCDI · gr1" and "Lambda" in spec.subtitle
    assert ("Energy", "41.970 keV") in spec.header_pairs and ("Scan", "356") in spec.header_pairs
    assert any(p.key == "bcdi_data" for p in spec.plates)


# ── runner probe (feature detection in source) ──────────────────────────────

FAKE = {
    "cohere_core/__init__.py": "",
    "cohere_core/lib/__init__.py": "",
    "cohere_core/lib/nplib.py": "import numpy as np\ndef xlogy(x, y=None):\n    return np.xlogy(x, y)\n",
    "cohere_core/controller/__init__.py": "",
    "cohere_core/controller/phasing.py":
        "class C:\n    def f(self):\n        self.peak_threshold = devlib.array([self.params[\"adapt_threshold_init\"] for _ in range(3)])\n"
        "        x = y.get()\n",
    "cohere_beamlines/__init__.py": "",
    "cohere_beamlines/aps_20ide/__init__.py": "",
    "cohere_beamlines/aps_20ide/instrument.py":
        "class Instr:\n    def get_geometry(self, shape, scan, conf_maps):\n        pass\n",
    "cohere_beamlines/aps_20ide/detectors.py":
        "def f(h5f):\n    if self.darkfield is None:\n        try:\n"
        "            darkfield = h5f['exchange/data_dark'][:].T\n"
        "            if np.sum(darkfield) > 0:\n"
        "                self.darkfield = np.where(self.darkfield > 0, 0.0, 1.0)\n"
        "        except:\n            pass\n",
    "cohere_beamlines/aps_34idc/__init__.py": "",
    "cohere_beamlines/aps_34idc/instrument.py":
        "class Instr:\n    def get_geometry(self, shape, scan, conf_maps, **kwargs):\n        pass\n",
}


def test_runner_detects_defects_in_source(tmp_path):
    for rel, text in FAKE.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    env = dict(os.environ, PYTHONPATH=str(tmp_path))
    p = subprocess.run([sys.executable, str(ROOT / "_bcdi_runner.py"), "env"],
                       capture_output=True, text=True, env=env, timeout=60)
    d = json.loads(p.stdout.strip().splitlines()[-1])["defects"]
    assert d["cpu_xlogy"] and d["cpu_get"] == 1 and d["threshold_int_cast"]
    assert not d["deterministic"]
    assert d["mp_geometry_unsupported"] == ["aps_20ide"]
    assert d["dark_fallback_ignored"] == ["aps_20ide"]


# ── server ──────────────────────────────────────────────────────────────────

@pytest.fixture
def server(monkeypatch, tmp_path):
    import bcdi_server as S
    S._ENV_CACHE.clear()
    monkeypatch.setattr(S, "_defects", lambda host="": dict(DEV3))
    monkeypatch.setattr(S, "_runner", lambda args, host="", timeout=300:
                        {"status": "success", "verified": {"config": {"ok": True}}})
    monkeypatch.setattr(S, "_pick_gpu", lambda host: 1)
    bindir = tmp_path / "env" / "bin"
    bindir.mkdir(parents=True)
    scripts = {
        "beamline_preprocess": 'mkdir -p "$1/preprocessed_data"; echo x > "$1/preprocessed_data/prep_data.tif"',
        "standard_preprocess": 'mkdir -p "$1/phasing_data"; echo x > "$1/phasing_data/data.tif"',
        "cohere_reconstruction": ('mkdir -p "$1/results_phasing"; '
                                  'printf "0.5\\n0.1\\n0.05\\n" > "$1/results_phasing/errors.txt"; '
                                  "echo \"{'chi': 0.05, 'area': 10}\" > \"$1/results_phasing/metrics.txt\""),
        "beamline_postprocess": 'echo x > "$1/results_phasing/image.vts"',
    }
    for name, body in scripts.items():
        f = bindir / name
        f.write_text("#!/bin/sh\n" + body + "\n")
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("APEXA_COHERE_PYTHON", str(bindir / "python"))
    monkeypatch.delenv("APEXA_COHERE_HOST", raising=False)
    return S


def _run(coro):
    return json.loads(asyncio.run(coro))


def test_setup_requires_energy_and_detector(server, tmp_path):
    r = _run(server.setup_bcdi_experiment(str(tmp_path / "e"), "aps_20ide", "356", "/data"))
    assert r["status"] == "error" and "energy" in r["error"] and "detector" in r["error"]
    assert not (tmp_path / "e").exists()


def test_setup_writes_configs_and_floats_the_threshold(server, tmp_path):
    exp = tmp_path / "e"
    r = _run(server.setup_bcdi_experiment(
        str(exp), "aps_20ide", "356", "/data/lambda", detector="Lambda", energy_kev=41.97,
        instrument={"DetX": 1476.25, "DetY": 510.62, "DetZ": 14500, "darkfield_filename": "/d.tif"},
        prep={"roi": [96, 950, 80, 80], "roi_format": "center_point_dist"}))
    assert r["status"] == "success", r
    c = B.read_experiment_configs(exp)
    assert c["config"]["beamline"] == "aps_20ide" and c["config_instr"]["diffractometer"] == "20ide"
    assert c["config_instr"]["energy"] == 41.97 and c["config_prep"]["roi"] == [96, 950, 80, 80]
    again = _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "356", "/d", detector="Lambda",
                                              energy_kev=41.97))
    assert again["status"] == "error" and "overwrite" in again["error"]


def test_setup_multipeak_refuses_without_prepared_peaks(server, tmp_path):
    mp = {"orientations": [[0, 1, 1], [1, 0, 1]], "hkl_in": [1, 0, 0], "hkl_out": [0, 1, 0],
          "sample_axis": [0, 1, 0], "twin_plane": [0, 0, 1], "adapt_threshold_init": 0,
          "adapt_threshold_vals": [0.7]}
    r = _run(server.setup_bcdi_experiment(str(tmp_path / "m"), "aps_20ide", "1, 2", "/d",
                                          detector="Lambda", energy_kev=42.0, multipeak=mp,
                                          instrument={"darkfield_filename": "/d.tif"}))
    assert r["status"] == "error" and r["nothing_was_written"]
    assert "multipeak" in _keys(r["bcdi_traps"], "error")
    for name in ("mp_1_011", "mp_2_101"):
        (tmp_path / "m" / name / "phasing_data").mkdir(parents=True)
        (tmp_path / "m" / name / "geometry").write_text("peak_hkl = [0, 1, 1]\n")
    ok = _run(server.setup_bcdi_experiment(str(tmp_path / "m"), "aps_20ide", "1, 2", "/d",
                                           detector="Lambda", energy_kev=42.0, multipeak=mp,
                                           peaks_prepared=True,
                                           instrument={"darkfield_filename": "/d.tif"}))
    assert ok["status"] == "success"
    assert B.read_experiment_configs(tmp_path / "m")["config_mp"]["adapt_threshold_init"] == 0.0


def test_run_executes_steps_sets_gpu_and_reports_fresh_outputs(server, tmp_path):
    exp = tmp_path / "e"
    raw = tmp_path / "raw"
    raw.mkdir()
    _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "356", str(raw), detector="Lambda",
                                      energy_kev=41.97, instrument={"darkfield_filename": "/d.tif"}))
    r = _run(server.run_bcdi(str(exp)))
    assert r["status"] == "success", r
    assert B.read_experiment_configs(exp)["config_rec"]["device"] == [1]
    assert r["fresh_outputs"]["reconstruct"] and r["summary"]["results"][0]["metrics"]["chi"] == 0.05
    log = json.loads((exp / "apexa_bcdi_log.json").read_text())
    assert [e["event"] for e in log] == ["setup_bcdi_experiment", "run_bcdi"]
    assert log[-1]["status"] == "success" and log[-1]["commands"]
    assert all("elapsed_s" in c for c in log[-1]["commands"])
    assert _run(server.run_bcdi(str(exp), steps=["reconstruct"]))["steps_run"] == ["reconstruct"]


def test_run_reports_stale_when_nothing_is_written(server, tmp_path):
    exp = tmp_path / "e"
    raw = tmp_path / "raw"
    raw.mkdir()
    _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "356", str(raw), detector="Lambda",
                                      energy_kev=41.97, instrument={"darkfield_filename": "/d.tif"}))
    script = Path(os.environ["APEXA_COHERE_PYTHON"]).parent / "beamline_postprocess"
    script.write_text("#!/bin/sh\ntrue\n")          # exits 0, writes nothing
    r = _run(server.run_bcdi(str(exp), steps="postprocess"))
    assert r["status"] == "warning" and "postprocess" in r["run_note"]


def test_run_refuses_without_conf(server, tmp_path):
    assert _run(server.run_bcdi(str(tmp_path)))["status"] == "error"


def test_run_skips_postprocess_without_raw_data_and_preprocess_with_prepared(server, tmp_path):
    exp = tmp_path / "e"
    _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "356", str(tmp_path / "gone"),
                                      detector="Lambda", energy_kev=41.97,
                                      instrument={"darkfield_filename": "/d.tif"}))
    (exp / "preprocessed_data").mkdir()
    (exp / "preprocessed_data" / "prep_data.tif").write_bytes(b"x")
    r = _run(server.run_bcdi(str(exp)))
    assert r["steps_skipped"] == ["postprocess"] and r["status"] == "warning"
    assert r["steps_run"][0] == "standard_preprocess"
    assert r["log"][0]["command"].split()[0].endswith("/standard_preprocess")


def test_multipeak_postprocess_runs_without_raw_data(server, tmp_path):
    """cohere's multi-peak postprocess reads results_phasing only: an absent data_dir
    (the team's laptop path) must not skip it."""
    exp = tmp_path / "m"
    for name in ("mp_1_011", "mp_2_101"):
        (exp / name / "phasing_data").mkdir(parents=True)
        (exp / name / "geometry").write_text("peak_hkl = [0, 1, 1]\n")
    mp = {"orientations": [[0, 1, 1], [1, 0, 1]], "adapt_threshold_init": 0.0}
    ok = _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "1, 2", str(tmp_path / "laptop"),
                                           detector="Lambda", energy_kev=42.0, multipeak=mp,
                                           peaks_prepared=True))
    assert ok["status"] == "success", ok
    r = _run(server.run_bcdi(str(exp), steps="postprocess"))
    attempted = r.get("failed_step") == "postprocess" or "postprocess" in r.get("steps_run", [])
    assert attempted and not r.get("steps_skipped"), r


def test_setup_writes_converter_ver_and_lint_flags_a_missing_one():
    confs = {"config": {"beamline": "aps_20ide"}, "config_instr": {}, "config_rec": {}}
    traps = B.lint_experiment(confs, {"converter_ver": 5})
    assert any(t["key"] == "converter_ver" and t["severity"] == "error" for t in traps)
    confs["config"]["converter_ver"] = 5
    assert not any(t["key"] == "converter_ver" for t in B.lint_experiment(confs, {"converter_ver": 5}))


def test_cuda_header_mismatch_without_a_toolkit_blocks():
    confs = {"config": {"beamline": "aps_20ide", "converter_ver": 5}, "config_instr": {},
             "config_rec": {"processing": "auto"}}
    d = {"converter_ver": 5, "cuda_headers": {"mismatch": True, "nvrtc": "12.4", "cuda_path":
                                              "/usr/local/cuda", "cuda_path_version": "13.3"}}
    assert any(t["key"] == "CUDA_PATH" and t["severity"] == "error" for t in B.lint_experiment(confs, d))
    d["cuda_headers"]["matching_cuda_path"] = "/usr/local/cuda-12.8"
    assert not any(t["key"] == "CUDA_PATH" for t in B.lint_experiment(confs, d))


def test_cuda_env_prefers_explicit_then_matching(monkeypatch):
    import bcdi_server as S
    notes = []
    d = {"cuda_headers": {"mismatch": True, "matching_cuda_path": "/usr/local/cuda-12.8",
                          "matching_has_headers": False, "nvrtc": "12.4",
                          "cuda_path": "/usr/local/cuda", "cuda_path_version": "13.3"}}
    monkeypatch.delenv("APEXA_COHERE_CUDA_PATH", raising=False)
    assert S._cuda_env(d, notes) == {"CUDA_PATH": "/usr/local/cuda-12.8"} and "bundles" in notes[0]
    monkeypatch.setenv("APEXA_COHERE_CUDA_PATH", "/opt/cuda12")
    assert S._cuda_env(d, []) == {"CUDA_PATH": "/opt/cuda12"}


def test_multipeak_final_spike_is_reported_against_the_tail_median(tmp_path):
    d = tmp_path / "e" / "results_phasing"
    d.mkdir(parents=True)
    errs = [0.5] * 10 + [0.03, 0.04] * 50 + [0.17]
    (d / "errors.txt").write_text(" ".join(map(str, errs)))
    (d / "metrics.txt").write_text("{'chi': 0.17, 'area': 100}")
    (d / "peak_weights.txt").write_text("1.0 0.9\n1.0 0.9\n")
    r = B.summarize_results(tmp_path / "e")["results"][0]
    assert abs(r["error_tail_median"] - 0.035) < 0.006
    assert any("spike" in f["title"] for f in r["findings"])


# ── config from the scan file ───────────────────────────────────────────────

def _scan_h5(d, scan=519, layout="instrument/", peaks=((30, 40),), tower=(1480.63, -136.7), hot=True):
    h5py = pytest.importorskip("h5py")
    d.mkdir(parents=True, exist_ok=True)
    n, H, W = 20, 96, 80                       # file frames are (n, rows, cols)
    rng = np.random.default_rng(0)
    fr = rng.poisson(2, (n, H, W)).astype(np.uint32)
    yy, xx = np.mgrid[:H, :W]
    for j, (r, c) in enumerate(peaks):
        blob = np.exp(-((yy - r) ** 2 + (xx - c) ** 2) / 8.0)
        for k in range(n):
            fr[k] += (4000 / (j + 1) * blob * np.exp(-((k - 10 - j) ** 2) / 4.0)).astype(np.uint32)
    if hot:
        fr[::3, 0, 0] = 8192                   # bit-flip glitch at the corner
        fr[:, 5, 7] = 50_000_000               # stuck pixel, same in every frame
    with h5py.File(d / f"gr_s1_{scan:06d}.lmd.h5", "w") as h:
        h["exchange/data"] = fr
        h[f"{layout}SMS/E/HR/samRy"] = -120.43 + 0.002 * np.arange(n)
        h[f"{layout}HEM/Energy"] = [42.0017]
        if tower:
            h[f"{layout}DMS/D4_1/x"] = [tower[0]] * 5
            h[f"{layout}DMS/D4_1/y"] = [tower[1]] * 5
    with h5py.File(d / f"gr_s1_dark_before_{scan - 1:06d}.lmd.h5", "w") as h:
        h["exchange/data"] = rng.poisson(2, (5, H, W)).astype(np.uint32)
    return d


def test_config_from_scan_reads_both_layouts_and_finds_the_peak(tmp_path):
    for layout in ("", "instrument/"):
        d = _scan_h5(tmp_path / (layout.strip("/") or "root"), layout=layout)
        r = B.config_from_scan("aps_20ide", d, "519")
        assert r["status"] == "success", r
        i = r["instrument"]
        assert i["detector"] == "Lambda" and i["energy"] == pytest.approx(42.0017)
        assert i["scanmot"] == "samRy" and i["samRy"] == pytest.approx(-120.43)
        assert i["scanmot_del"] == pytest.approx(0.002)
        assert "DetX" not in i and r["tower_mm"] == {"x": 1480.63, "y": -136.7}
        assert i["darkfield_filename"].endswith("_dark_before_000518.lmd.h5")
        # cohere orientation is the transpose: roi centre = (col, row) of the peak
        assert r["prep"]["roi"][:2] == [40, 30] and r["prep"]["roi_format"] == "center_point_dist"
        assert r["cohere_reads_file"] is (layout == "")


def test_config_from_scan_two_peaks_lists_both_and_honours_peak_near(tmp_path):
    d = _scan_h5(tmp_path / "s", peaks=((30, 30), (70, 60)))
    r = B.config_from_scan("aps_20ide", d, "519")
    assert len(r["roi_detail"]["peaks"]) == 2 and r["prep"]["roi"][:2] == [30, 30]
    r2 = B.config_from_scan("aps_20ide", d, "519", peak_near_yx=[69, 61])
    assert r2["prep"]["roi"][:2][::-1] != [30, 30] and "nearest" in r2["roi_detail"]["chosen"]
    assert r2["roi_detail"]["peak_px"] == [60, 70]
    assert r2["roi_detail"]["capped_by_neighbour"] in (True, False)


def test_setup_builds_config_from_the_scan_and_needs_the_detector_offset(server, tmp_path):
    raw = _scan_h5(tmp_path / "raw")
    exp = tmp_path / "e"
    r = _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "519", str(raw),
                                          instrument={"DetZ": 13922}))
    assert r["status"] == "error" and any(t["key"] == "DetX" for t in r["bcdi_traps"])
    assert "offset" in next(t for t in r["bcdi_traps"] if t["key"] == "DetX")["message"]
    # the raw tower values passed as DetX/DetY are refused too
    r = _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "519", str(raw),
                                          instrument={"DetZ": 13922, "DetX": 1480.63, "DetY": -136.7}))
    assert r["status"] == "error" and "raw D4 tower" in json.dumps(r["bcdi_traps"])
    r = _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "519", str(raw),
                                          instrument={"DetZ": 13922}, detector_offset_mm=[346.8, 237.3]))
    assert r["status"] in ("success", "warning"), r
    c = B.read_experiment_configs(exp)["config_instr"]
    assert c["DetX"] == pytest.approx(1827.43) and c["DetY"] == pytest.approx(100.6)
    assert c["energy"] == pytest.approx(42.0017) and c["detector"] == "Lambda"
    assert c["scanmot"] == "samRy" and c["scanmot_del"] == pytest.approx(0.002)
    assert B.read_experiment_configs(exp)["config_prep"]["roi"][:2] == [40, 30]
    assert "offset 346.8" in r["derived_from_scan"]["DetX"]["source"]
    assert any("instrument/" in n for n in r["notes"])


def test_fringe_gate_reports_a_second_peak():
    rng = np.random.default_rng(1)
    n, H, W = 15, 60, 60
    f = rng.poisson(1, (n, H, W)).astype(np.float32)
    yy, xx = np.mgrid[:H, :W]
    for (r, c), a in (((20, 20), 3000), ((40, 42), 1500)):
        f += (a * np.exp(-((yy - r) ** 2 + (xx - c) ** 2) / 6.0))[None] * \
             np.exp(-((np.arange(n) - 7) ** 2) / 4.0)[:, None, None]
    res = B.fringe_size(f)
    assert res["peak_pixel_yx"] == [20, 20] and len(res["peak_candidates_yx"]) == 2
    assert any("2 peaks" in x["title"] for x in B.fringe_findings(res))
    near = B.fringe_size(f, peak_near_yx=[39, 41])
    assert abs(near["peak_pixel_yx"][0] - 40) <= 1 and abs(near["peak_pixel_yx"][1] - 42) <= 1
    body = next(x["body"] for x in B.fringe_findings(near) if "2 peaks" in x["title"])
    assert "others at [[20, 20]]" in body


def test_setup_lists_a_bare_device_and_refuses_a_three_value_roi(server, tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    exp = tmp_path / "e"
    r = _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "356", str(raw), detector="Lambda",
                                          energy_kev=41.97, rec={"device": 0},
                                          prep={"roi": [354, 42, 40], "roi_format": "center_point_dist"}))
    assert r["status"] == "error" and any(t["key"] == "roi" for t in r["bcdi_traps"])
    r = _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "356", str(raw), detector="Lambda",
                                          energy_kev=41.97, rec={"device": 0},
                                          instrument={"darkfield_filename": "/d.tif"},
                                          prep={"roi": [354, 42, 40, 40], "roi_format": "center_point_dist"}))
    assert B.read_experiment_configs(exp)["config_rec"]["device"] == [0]


def test_peak_candidates_merges_a_flat_top():
    img = np.zeros((60, 60))
    img[20:23, 30:34] = 100.0                  # a plateau: every pixel a local maximum
    img[45, 10] = 0.0
    _, peaks = B.peak_candidates(img, size=1, border=0)
    assert len(peaks) == 1


def test_fringe_minimum_threshold_is_two_sigma():
    # one dip 2.5 σ deep (Anscombe units) on each side of a central lobe
    x = np.arange(41)
    a = np.full(41, 40.0)
    a[20] = 60.0
    for m in (14, 26):
        a[m] = 40.0 - 2.5
    counts = (a / 2.0) ** 2 - 0.375              # inverse Anscombe
    two = B.fringe_minima(counts, 20)
    assert two["significance_sigma"] == 2.0 and {14, 26} <= set(two["minima_px"])
    three = B.fringe_minima(counts, 20, sig=3.0)
    assert not ({14, 26} & set(three["minima_px"]))


_ZERO_20ID = {"tower_mm": [-353.98, -230.00], "pixel_yx": [654.8, 277.2],
              "axes": {"row": "+y", "col": "+x"}}        # dec26 Lambda, logbook + measured


def test_detector_zero_maps_pixels_to_lab_and_back():
    z, err = B.detector_zero_check(_ZERO_20ID, "Lambda")
    assert not err and z["pixel_mm"] == 0.055
    tower = {"x": 1480.6343, "y": -136.7}
    pos = B.lab_position(z, tower, [711, 311])
    assert pos["x"] == pytest.approx(1832.755, abs=1e-3) and pos["y"] == pytest.approx(90.209, abs=1e-3)
    # a spot at that lab position is predicted at that pixel
    assert B.predicted_pixel(z, tower, [pos["x"], pos["y"]]) == pytest.approx([711, 311])
    # +4 mm on both towers moves a fixed spot +4/0.055 px along row and col
    moved = B.predicted_pixel(z, {"x": tower["x"] + 4, "y": tower["y"] + 4}, [pos["x"], pos["y"]])
    assert moved == pytest.approx([711 + 4 / 0.055, 311 + 4 / 0.055])
    # no target: a calculator-aimed tower puts the spot on the zero pixel
    assert B.predicted_pixel(z, tower) == [654.8, 277.2]


def test_detector_zero_needs_measured_axes_and_a_pitch():
    bad = dict(_ZERO_20ID, axes={"row": "+y", "col": "+y"})
    assert B.detector_zero_check(bad, "Lambda")[0] is None
    assert B.detector_zero_check({k: v for k, v in _ZERO_20ID.items() if k != "axes"}, "Lambda")[0] is None
    assert "pixel_mm" in B.detector_zero_check(_ZERO_20ID, "XYZ")[1]


def test_pick_predicted_refuses_far_or_ambiguous():
    cands = [[42, 354], [711, 311], [328, 344]]           # scan 519's three rocking peaks
    pick, why = B.pick_predicted(cands, [654.8, 277.2])
    assert pick == [711, 311] and "predicted" in why
    assert B.pick_predicted([[42, 354]], [654.8, 277.2])[0] is None
    assert B.pick_predicted([[600, 270], [700, 290]], [654.8, 277.2])[0] is None


def test_setup_phases_the_predicted_peak_and_writes_the_roi_lab_position(server, tmp_path):
    raw = _scan_h5(tmp_path / "raw", peaks=((30, 40), (70, 60)))
    zero = {"tower_mm": [1480.63 - 10, -136.7 - 20], "pixel_yx": [68, 58],
            "axes": {"row": "+y", "col": "+x"}}
    exp = tmp_path / "e"
    r = _run(server.setup_bcdi_experiment(str(exp), "aps_20ide", "519", str(raw),
                                          instrument={"DetZ": 13922}, detector_zero=zero))
    assert r["status"] in ("success", "warning"), r
    assert r["derived_from_scan"]["roi"]["prediction"]["picked_yx"] == [70, 60]
    assert not any(t["key"] == "roi" for t in r.get("bcdi_traps", []))
    cfg = B.read_experiment_configs(exp)
    col, row = cfg["config_prep"]["roi"][:2]
    assert abs(row - 70) <= 2 and abs(col - 60) <= 2
    assert cfg["config_instr"]["DetX"] == pytest.approx(10 - (col - 58) * 0.055, abs=1e-3)
    assert cfg["config_instr"]["DetY"] == pytest.approx(20 - (row - 68) * 0.055, abs=1e-3)
    assert "zero" in r["derived_from_scan"]["DetX"]["source"]
    # a zero whose prediction sits between the two peaks is refused, nothing written
    mid = dict(zero, pixel_yx=[50, 50])
    r = _run(server.setup_bcdi_experiment(str(tmp_path / "e2"), "aps_20ide", "519", str(raw),
                                          instrument={"DetZ": 13922}, detector_zero=mid))
    assert r["status"] == "error" and r["nothing_was_run"] and "peak_near_yx" in r["error"]


def test_roi_excludes_a_weak_neighbour_of_a_weak_target():
    # a bright other reflection far away, a weak target, and a fainter neighbour 22 px
    # from the target: 15 % of the target, < 5 % of the brightest
    img = np.zeros((200, 120))
    yy, xx = np.mgrid[:200, :120]
    for (r, c), a, w in (((30, 30), 10000.0, 6.0), ((120, 60), 1000.0, 60.0), ((142, 60), 150.0, 12.0)):
        img += a * np.exp(-((yy - r) ** 2 + (xx - c) ** 2) / w)
    img += 1e-3 * (yy + xx)                    # break median plateaus
    r = B.roi_from_image(img, near=(120, 60), min_size=16, frac=1e-2)
    cx, cy, size, _ = r["roi"]
    assert (cx, cy) == (120, 60) and r["capped_by_neighbour"]
    assert abs(142 - cx) >= size // 2 and not r["neighbours_inside"]


def test_find_aliens_flags_an_unpaired_cluster_and_keeps_a_paired_one():
    z, y, x = np.mgrid[:40, :48, :48]
    main = 2500 * np.exp(-((z - 20) ** 2 + (y - 24) ** 2 + (x - 24) ** 2) / 12.0)
    alien = 60 * np.exp(-((z - 20) ** 2 + (y - 42) ** 2 + (x - 24) ** 2) / 3.0)
    r = B.find_aliens(main + alien)
    assert len(r["aliens"]) == 1 and not r["kept"]
    a = r["aliens"][0]
    assert a["box_zyx"][1] <= 42 < a["box_zyx"][4] and a["partner"] < 0.2
    # cohere's block is [col, row, frame] start/end, as a string
    assert B.cohere_alien_blocks(r["aliens"]) == str([[a["box_zyx"][2], a["box_zyx"][1], a["box_zyx"][0],
                                                       a["box_zyx"][5], a["box_zyx"][4], a["box_zyx"][3]]])
    # the same blob mirrored about the peak is a fringe pair, not an alien
    twin = 60 * np.exp(-((z - 20) ** 2 + (y - 6) ** 2 + (x - 24) ** 2) / 3.0)
    r = B.find_aliens(main + alien + twin)
    assert not r["aliens"] and len(r["kept"]) == 2


def test_setup_reports_aliens_and_zeroes_them_on_request(server, tmp_path, monkeypatch):
    raw = _scan_h5(tmp_path / "raw")
    fake = {"aliens": [{"box_zyx": [5, 10, 12, 9, 14, 16], "voxels": 20, "rel_size": 0.03,
                        "partner": 0.0, "centre_zyx": [7, 12, 14]}], "kept": [], "main_voxels": 600}
    monkeypatch.setattr(B, "find_aliens", lambda cube, **k: fake)
    zero = {"tower_mm": [1480.63 - 10, -136.7 - 20], "pixel_yx": [30, 40], "axes": {"row": "+y", "col": "+x"}}
    r = _run(server.setup_bcdi_experiment(str(tmp_path / "e"), "aps_20ide", "519", str(raw),
                                          instrument={"DetZ": 13922}, detector_zero=zero))
    assert any(t["key"] == "aliens" for t in r["bcdi_traps"])
    assert "alien_alg" not in B.read_experiment_configs(tmp_path / "e")["config_data"]
    r = _run(server.setup_bcdi_experiment(str(tmp_path / "e2"), "aps_20ide", "519", str(raw),
                                          instrument={"DetZ": 13922}, detector_zero=zero,
                                          remove_aliens=True))
    cd = B.read_experiment_configs(tmp_path / "e2")["config_data"]
    assert cd["alien_alg"] == "block_aliens" and cd["aliens"] == "[[12, 10, 5, 16, 14, 9]]"
    assert not any(t["key"] == "aliens" for t in r.get("bcdi_traps", []))


def test_independent_starts_are_found_compared_and_flagged(tmp_path):
    """cohere without GA writes results_phasing/<n>/; summarize finds every start and
    says how many give the best start's object (twin counted as the same)."""
    rp = tmp_path / "results_phasing"
    z, y, x = np.mgrid[:32, :32, :32]
    cube = ((abs(z - 16) < 6) & (abs(y - 16) < 4) & (abs(x - 16) < 8)).astype(complex)
    blob = (((z - 14) ** 2 + (y - 18) ** 2 + (x - 15) ** 2) < 30).astype(complex)
    objs = {"0": (cube, 0.080), "1": (cube[::-1, ::-1, ::-1], 0.081), "2": (blob, 0.079), "3": (blob, 0.082)}
    for n, (o, chi) in objs.items():
        d = rp / n
        d.mkdir(parents=True)
        np.save(d / "image.npy", o)
        np.save(d / "support.npy", np.abs(o) > 0)
        (d / "metrics.txt").write_text(str({"chi": chi, "area": float(np.abs(o).sum())}))
        (d / "errors.txt").write_text("\n".join(str(v) for v in np.linspace(0.3, chi, 30)))
    s = B.summarize_results(tmp_path)
    assert s["n_results"] == 4
    st = s["starts"]
    assert st["best_start"] == "2" and st["compared"] == 3
    rows = {r["start"]: r for r in st["starts"]}
    assert rows["3"]["dice"] == 1.0                  # same object as the best
    assert rows["0"]["dice"] < 0.8 and rows["1"]["dice"] < 0.8
    assert st["agree_with_best"] == 1
    assert any("Independent starts disagree" in f["title"] for r in s["results"] for f in r["findings"])
    # a cube and its twin are the same object
    assert B.object_masks_agree(cube, cube[::-1, ::-1, ::-1])["dice"] == 1.0


def test_report_shows_only_the_best_start_and_the_agreement_plate(tmp_path):
    import apexa_workflow_plates as P
    rp = tmp_path / "results_phasing"
    z, y, x = np.mgrid[:24, :24, :24]
    obj = (((z - 12) ** 2 + (y - 12) ** 2 + (x - 12) ** 2) < 40).astype(complex)
    for n, chi in (("0", 0.09), ("1", 0.08)):
        d = rp / n
        d.mkdir(parents=True)
        np.save(d / "image.npy", obj)
        np.save(d / "support.npy", np.abs(obj) > 0)
        (d / "metrics.txt").write_text(str({"chi": chi}))
        (d / "errors.txt").write_text("\n".join(str(v) for v in np.linspace(0.3, chi, 30)))
    out = P.bcdi_plates(str(tmp_path))
    plates = out[0] if isinstance(out, tuple) else out["plates"]
    keys = [p.key for p in plates]
    assert "bcdi_starts" in keys
    err = [k for k in keys if k.startswith("bcdi_err_")]
    assert err == ["bcdi_err_results_phasing/1"]       # the best start only
