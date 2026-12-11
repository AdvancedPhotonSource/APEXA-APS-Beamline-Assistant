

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
