"""Undeclared tool arguments are refused, and workspace-relative paths resolve correctly.

Regressions: an FF-NF run passed confidence_threshold to a tool whose parameter is
min_confidence (silently dropped, 0.7 default used while 0.8 was reported), and
finalize_result calls with workspace_root wrote manifests into the APEXA install folder.
"""
import asyncio
import json
from types import SimpleNamespace

from argo_mcp_client import APEXAClient

SCHEMA = {"type": "object",
          "properties": {"nf_mic_file": {"type": "string"}, "min_confidence": {"type": "number"},
                         "manifest_path": {"type": "string"}, "workspace_root": {"type": "string"}},
          "required": ["nf_mic_file"]}


def _client(calls, schema=SCHEMA):
    async def call_tool(name, arguments):
        calls.append((name, dict(arguments)))
        return SimpleNamespace(content=[{"type": "text", "text": json.dumps({"status": "success"})}])

    client = APEXAClient.__new__(APEXAClient)
    client._tool_registry = {"probe_tool": "test"}
    client._available_tools = [{"type": "function",
                                "function": {"name": "probe_tool", "parameters": schema}}]
    client.sessions = {"test": SimpleNamespace(call_tool=call_tool)}
    client.context = SimpleNamespace(add_analysis=lambda *a: None)
    return client


def test_undeclared_argument_is_refused_before_running():
    calls = []
    out = json.loads(asyncio.run(_client(calls).execute_tool_call(
        "probe_tool", {"nf_mic_file": "nf.mic", "confidence_threshold": 0.8})))
    assert out["status"] == "error" and out["nothing_was_run"] and out["gate"] == "unknown_arguments"
    assert "confidence_threshold" in out["error"] and "min_confidence" in out["error"]
    assert calls == []


def test_declared_arguments_pass_through():
    calls = []
    asyncio.run(_client(calls).execute_tool_call("probe_tool", {"nf_mic_file": "nf.mic",
                                                                "min_confidence": 0.8}))
    assert calls and calls[0][1]["min_confidence"] == 0.8


def test_open_schema_is_not_checked():
    calls = []
    open_schema = dict(SCHEMA, additionalProperties=True)
    asyncio.run(_client(calls, open_schema).execute_tool_call(
        "probe_tool", {"nf_mic_file": "nf.mic", "extra": 1}))
    assert calls and calls[0][1]["extra"] == 1


def test_relative_paths_resolve_against_workspace_root(tmp_path):
    calls = []
    asyncio.run(_client(calls).execute_tool_call("probe_tool", {
        "nf_mic_file": "nf.mic", "workspace_root": str(tmp_path),
        "manifest_path": "result_manifest.json"}))
    assert calls[0][1]["manifest_path"] == str((tmp_path / "result_manifest.json").resolve())
