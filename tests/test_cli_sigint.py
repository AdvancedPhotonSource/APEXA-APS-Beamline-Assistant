"""Ctrl-C must abort a running query after the first prompt (1-ID, Dec 2026).

prompt_toolkit removes the loop's SIGINT handler when a prompt closes and does not
restore the previous one, so a handler installed once at start-up was gone after the
first prompt: Ctrl-C mid-run did nothing and the operator used Ctrl-Z instead.
"""
from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal handling")


def test_prompt_toolkit_style_teardown_drops_a_handler_installed_once():
    async def scenario():
        loop = asyncio.get_running_loop()
        hits = []
        ours = lambda: hits.append("ours")  # noqa: E731
        loop.add_signal_handler(signal.SIGINT, ours)
        # What prompt_toolkit does around every prompt:
        loop.add_signal_handler(signal.SIGINT, lambda: hits.append("pt"))
        loop.remove_signal_handler(signal.SIGINT)
        assert signal.SIGINT not in getattr(loop, "_signal_handlers", {})   # ours is gone
        loop.add_signal_handler(signal.SIGINT, ours)                        # the fix
        os.kill(os.getpid(), signal.SIGINT)
        await asyncio.sleep(0.05)
        loop.remove_signal_handler(signal.SIGINT)
        return hits
    assert asyncio.run(scenario()) == ["ours"]


def test_cli_reinstalls_the_handler_before_each_query():
    src = (ROOT / "argo_mcp_client.py").read_text()
    m = re.search(r"_install_sigint\(\)[^\n]*\n\s*self\._active_task = asyncio\.create_task\(", src)
    assert m, "the SIGINT handler must be re-installed right before each query starts"
