"""Read-only storage diagnosis commands pass the run_command allowlist."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import beamline_core_server as core  # noqa: E402


def test_quota_tools_allowed():
    for cmd in ("quota -s", "mmlsquota -u s1iduser gdata", "findmnt -T /gdata/dm",
                "df -h /gdata/dm/1ID && quota -s"):
        assert core._legacy_command_allowed(cmd), cmd


def test_lfs_still_blocked():
    assert not core._legacy_command_allowed("lfs quota -u s1iduser /gdata")
