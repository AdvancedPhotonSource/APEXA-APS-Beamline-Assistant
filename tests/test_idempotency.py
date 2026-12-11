

def test_unwritable_output_folder_is_an_error_not_a_crash(tmp_path):
    """copland 10 Dec 2026: a mistyped result_folder raised PermissionError out of
    the MCP tool as a traceback; the agent saw no diagnostic."""
    import asyncio, json, os
    from _idempotency import idempotent
    locked = tmp_path / "locked"
    locked.mkdir()
    os.chmod(locked, 0o500)
    calls = []

    @idempotent(engine_identity=lambda kw: None, tool="t", anchor=lambda kw: kw["result_folder"],
                salient=lambda kw: {})
    async def tool(result_folder: str) -> str:
        calls.append(1)
        return "{}"
    try:
        out = json.loads(asyncio.run(tool(result_folder=str(locked / "new"))))
    finally:
        os.chmod(locked, 0o700)
    assert out["status"] == "error" and out["nothing_was_run"] and "locked/new" in out["error"]
    assert not calls


def test_busy_session_names_the_holder(tmp_path):
    import os, pytest
    from apexa_sessions import file_lock, SessionBusy
    import subprocess, sys, time
    lock = tmp_path / "x.turn.lock"
    child = subprocess.Popen([sys.executable, "-c",
        "import sys,time; sys.path.insert(0, %r); from apexa_sessions import file_lock; from pathlib import Path\n"
        "with file_lock(Path(%r)):\n print('held', flush=True); time.sleep(5)" % (os.getcwd(), str(lock))],
        stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        with pytest.raises(SessionBusy, match=f"pid={child.pid}"):
            with file_lock(lock, blocking=False):
                pass
    finally:
        child.kill()
