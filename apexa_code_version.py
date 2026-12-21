"""Warn when the APEXA code on disk is newer than the running session.

APEXA's servers import their modules once, at startup. A `git pull` or bundle
deploy while a session is open changes the files but not the running code, so
results keep coming from the old version and look current. This happened twice
at mpe_dec26: a run reported "no texture figure" because the session predated
the deploy that added it.

The commit is read from the `.git` files directly (no subprocess, works in a
worktree where `.git` is a file), and checked at most every few seconds.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

REPO_DIR = Path(__file__).resolve().parent
CHECK_EVERY_S = 5.0


def _git_dir(repo: Path) -> Optional[Path]:
    dot = repo / ".git"
    if dot.is_dir():
        return dot
    if dot.is_file():
        text = dot.read_text().strip()
        if text.startswith("gitdir:"):
            p = Path(text.split(":", 1)[1].strip())
            return p if p.is_absolute() else (repo / p).resolve()
    return None


def git_head(repo: Path = REPO_DIR) -> Optional[str]:
    """Commit id checked out in ``repo``, or None when it cannot be read."""
    try:
        gd = _git_dir(repo)
        if gd is None:
            return None
        head = (gd / "HEAD").read_text().strip()
        if not head.startswith("ref:"):
            return head or None
        ref = head.split(":", 1)[1].strip()
        common = gd
        if (gd / "commondir").is_file():
            common = (gd / (gd / "commondir").read_text().strip()).resolve()
        for base in (gd, common):
            f = base / ref
            if f.is_file():
                return f.read_text().strip() or None
        packed = common / "packed-refs"
        if packed.is_file():
            for line in packed.read_text().splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
    except OSError:
        return None
    return None


class StaleCodeCheck:
    """Remembers the startup commit; reports when the files on disk moved on."""

    def __init__(self, repo: Path = REPO_DIR):
        self.repo = repo
        self.startup = git_head(repo)
        self._last_check = 0.0
        self._current = self.startup

    def warning(self) -> str:
        if not self.startup:
            return ""
        now = time.monotonic()
        if now - self._last_check >= CHECK_EVERY_S:
            self._last_check = now
            self._current = git_head(self.repo) or self._current
        if self._current == self.startup:
            return ""
        return (f"APEXA code on disk changed since this session started (startup "
                f"{self.startup[:7]}, now {self._current[:7]}). This result came from "
                "the OLD code. Restart APEXA to use the new version, and tell the user.")

    def annotate(self, result_text: str) -> str:
        """Add the warning to a tool result without breaking its JSON."""
        if os.environ.get("APEXA_STALE_CODE_WARNING", "1").strip().lower() in ("0", "false", "no", "off"):
            return result_text
        msg = self.warning()
        if not msg:
            return result_text
        try:
            payload = json.loads(result_text)
        except (ValueError, TypeError):
            payload = None
        if isinstance(payload, dict):
            payload["stale_code_warning"] = msg
            return json.dumps(payload, default=str)
        return f"{result_text}\n\n⚠ {msg}"
