"""Raw-data write gate: reading a file under data/ is allowed; writing is not."""
import asyncio


def _client(calls):
    from argo_mcp_client import APEXAClient

    class _Session:
        async def call_tool(self, name, args):
            calls.append(name)

            class R:
                content = [type("T", (), {"text": "{}", "type": "text"})()]
                isError = False
                structuredContent = None
            return R()
    c = APEXAClient.__new__(APEXAClient)
    c._tool_registry = {n: "core" for n in ("get_file_info", "read_file", "write_file")}
    c.sessions = {"core": _Session()}
    c.permission_callback = None
    c._busy_server = None
    return c


RAW = "/gdata/dm/1ID/2018/internal_dec18/data/ge3/LSHR_000043.ge3.bz2"


def test_reading_raw_data_is_not_blocked(monkeypatch):
    monkeypatch.delenv("APEXA_ALLOW_DATA_WRITE", raising=False)
    calls = []
    c = _client(calls)
    for tool in ("get_file_info", "read_file"):
        out = asyncio.run(c.execute_tool_call(tool, {"file_path": RAW}))
        assert "did NOT run" not in str(out)
    assert calls == ["get_file_info", "read_file"]


def test_writing_into_raw_data_is_blocked(monkeypatch):
    monkeypatch.delenv("APEXA_ALLOW_DATA_WRITE", raising=False)
    calls = []
    out = asyncio.run(_client(calls).execute_tool_call(
        "write_file", {"file_path": "/gdata/dm/1ID/2018/internal_dec18/data/notes.txt", "content": "x"}))
    assert "did NOT run" in str(out) and not calls
