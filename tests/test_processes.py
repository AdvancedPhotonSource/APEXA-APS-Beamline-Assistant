"""list_processes / stop_process, and the approval gate for stopping processes."""
import asyncio
import subprocess
import sys
import time

import pytest

import apexa_processes as P


@pytest.fixture
def sleeper():
    proc = subprocess.Popen([sys.executable, "-c",
        "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "print('midas-fake ready', flush=True); time.sleep(60)"], stdout=subprocess.PIPE, text=True)
    proc.stdout.readline()
    yield proc
    proc.kill()


def test_list_marks_own_chain_and_finds_child(sleeper):
    out = P.list_processes(match="time.sleep(60)")
    pids = {r["pid"] for r in out["processes"]}
    assert sleeper.pid in pids
    mine = P.list_processes(match="pytest")
    assert any(r.get("note", "").startswith("this APEXA") for r in mine["processes"])


def test_stop_signals_children_first(sleeper):
    rows = P._rows("", P._user(""))
    kids = P._descendants(rows, sleeper.pid)
    assert kids
    out = P.stop_process(sleeper.pid, wait_s=5)
    sleeper.wait(timeout=5)
    assert out["status"] == "stopped" and out["signalled"][-1] == sleeper.pid
    assert set(kids) <= set(out["signalled"])


def test_refusals():
    import os
    with pytest.raises(P.ProcessError):
        P.stop_process(os.getpid())
    with pytest.raises(P.ProcessError):
        P.stop_process(1)
    with pytest.raises(P.ProcessError):
        P.stop_process(12345, signal="STOP")


def test_kill_detector():
    from argo_mcp_client import _is_kill_command
    assert _is_kill_command("kill -TERM 123") and _is_kill_command("ls; pkill -f midas")
    assert _is_kill_command('bash -c "killall python"')
    assert not _is_kill_command("grep kill log.txt") and not _is_kill_command("ls /tmp/kill")


def _client():
    from argo_mcp_client import APEXAClient

    class _Session:
        async def call_tool(self, name, args):
            raise AssertionError("must not dispatch")
    c = APEXAClient.__new__(APEXAClient)
    c._tool_registry = {"stop_process": "core", "run_command": "core"}
    c.sessions = {"core": _Session()}
    c.permission_callback = None
    c._busy_server = None
    return c


def test_stop_and_shell_kill_need_approval():
    c = _client()
    assert "NOT stopped" in asyncio.run(c.execute_tool_call("stop_process", {"pid": 99, "reason": "stuck"}))
    assert "NOT stopped" in asyncio.run(c.execute_tool_call("run_command", {"command": "kill 99"}))
