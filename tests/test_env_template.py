"""The .env template documents every setting the code reads, and seeds new .env files."""
import io
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

# Read internally, not by users: benchmark harness, values set by APEXA itself.
_INTERNAL = {"APEXA_ACTIVE_PROFILE", "APEXA_DIR", "APEXA_PROCEDURE_AUDIT",
             "APEXA_PROVIDER_HOLD_FILE"}
_SKIP_DIRS = {"tests", ".venv", "manuscripts", "benchmark", "node_modules", "frontend"}


def _settings_read_by_code():
    names = set()
    for py in ROOT.rglob("*.py"):
        if _SKIP_DIRS & set(py.relative_to(ROOT).parts):
            continue
        names |= set(re.findall(r"[\"'](APEXA_[A-Z0-9_]+)[\"']", py.read_text(errors="ignore")))
    return {n for n in names if not n.startswith("APEXA_BENCH_")} - _INTERNAL


def test_every_setting_is_described_in_the_template():
    tpl = (ROOT / ".env.template").read_text()
    index = tpl.split("RECOMMENDED SETTINGS")[0]
    words = set(re.findall(r"APEXA_[A-Z0-9_]+", index))
    missing = sorted(_settings_read_by_code() - words)
    assert not missing, f"add a one-line description to .env.template for: {missing}"


def test_new_env_is_seeded_from_template():
    import setup_user as su
    from dotenv import dotenv_values
    seed = su.template_seed(ROOT)
    assert "START HERE" in seed
    values = dotenv_values(stream=io.StringIO(seed))
    assert "ANL_USERNAME" not in values           # placeholder is commented out
    out = su.env_text(seed, {"ANL_USERNAME": "someone"})
    assert dotenv_values(stream=io.StringIO(out))["ANL_USERNAME"] == "someone"
    assert "START HERE" in out
