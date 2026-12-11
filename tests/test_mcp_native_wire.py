"""Candidate-graph checks against the MCP owner's maintained finite stdio peer.

Set AMPLIFIER_MCP_TEST_PEER to tests/fixtures/modern_features_peer.py from the
selected tool-mcp checkout. This avoids copying a second protocol test engine.
Only installed dependencies are imported; no neighboring checkout sys.path edits.
"""
import asyncio
import io
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from amplifier_core import AmplifierSession
from rich.console import Console

from amplifier_app_cli.mcp_host import before_initialize
from amplifier_app_cli.session_store import SessionStore


def peer():
    path = os.environ.get("AMPLIFIER_MCP_TEST_PEER")
    if not path:
        pytest.skip("candidate graph needs the shared module's maintained wire fixture")
    value = Path(path).resolve(strict=True)
    assert value.is_file()
    pytest.importorskip("amplifier_module_tool_mcp")
    pytest.importorskip("amplifier_module_tool_skills.mcp_policy")
    return value


async def wire_session(tmp_path, monkeypatch):
    fixture = peer()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    approval = SimpleNamespace(request_approval=AsyncMock(return_value="Allow once"))
    s = AmplifierSession(config={"session": {"orchestrator": "loop-basic", "context": "context-simple"},
        "tools": [{"module": "tool-mcp"}, {"module": "tool-skills"}]}, session_id="wire", approval_system=approval)
    output = io.StringIO()
    await before_initialize(s, store=SessionStore(tmp_path / "sessions"), console=Console(file=output))
    host = s.coordinator.get_capability("cli.mcp_host")
    host.terminal.interactive = True
    host.terminal._read_form = AsyncMock(return_value='{"value":"native"}')
    import amplifier_module_tool_mcp
    cleanup = await amplifier_module_tool_mcp.mount(s.coordinator, {
        "servers": {"fixture": {"command": sys.executable, "args": [str(fixture)]}},
        "visibility": {"enabled": False},
    })
    s.coordinator.register_cleanup(cleanup)
    return s, host, output


@pytest.mark.asyncio
async def test_native_form_url_and_progress_actual_wire(tmp_path, monkeypatch):
    s, _, output = await wire_session(tmp_path, monkeypatch)
    try:
        tools = s.coordinator.get("tools")
        form = await tools["mcp_fixture_form"].execute({"owner": "native"})
        assert form.success, form.error
        assert "native" in form.output["content"]
        url = await tools["mcp_fixture_url"].execute({"owner": "native"})
        assert url.success, url.error
        assert '"action": "accept"' in url.output["content"]
        prompt = s.coordinator.approval_system.request_approval.await_args.kwargs["prompt"]
        assert "fixture" in prompt and "https://example.test/private?state=not-a-secret" in prompt
        operations = tools["mcp_operations"]
        echo = await operations.execute({"action": "invoke", "server": "fixture", "name": "echo"})
        assert echo.success and echo.output["kind"] == "complete"
        assert "MCP progress 1" in output.getvalue()
    finally:
        await s.cleanup()


@pytest.mark.asyncio
async def test_tasks_update_cancel_and_events_are_usable_controls(tmp_path, monkeypatch):
    s, host, _ = await wire_session(tmp_path, monkeypatch)
    try:
        operations = s.coordinator.get("tools", "mcp_operations")
        async def action(operation, **kwargs):
            result = await operations.execute({"action": operation, "server": "fixture", **kwargs})
            assert result.success, result.error
            return result.output
        created = await action("invoke", name="task", task=True)
        handle = created["task"]["handle"]
        assert created["kind"] == "task" and created["task"]["status"] == "working"
        assert (await action("task_get", handle=handle))["task"]["status"] == "working"
        await asyncio.sleep(.005)
        updated = await action("task_input", handle=handle)
        assert updated["task"]["update_requested"] and updated["task"]["status"] == "input_required"
        await asyncio.sleep(.005)
        completed = await action("task_get", handle=handle)
        assert completed["task"]["status"] == "completed"
        created = await action("invoke", name="task", task=True)
        cancelled = await action("task_cancel", handle=created["task"]["handle"])
        assert cancelled["task"]["cancellation_requested"]
        assert cancelled["task"]["status"] != "cancelled"  # ACK alone is not completion.
        assert (await action("events_list"))["events"]
        assert (await action("events_poll", name="changed"))["cursor"] == "next"
        stream = await action("events_watch", name="changed")
        await asyncio.sleep(.05)
        events = await action("stream_read", stream=stream["stream"])
        assert events["events"] and not events["error"]
        await action("stream_close", stream=stream["stream"])
        subscription = await action("subscribe", resources=["resource://fixture"])
        await asyncio.sleep(.05)
        assert (await action("stream_read", stream=subscription["stream"]))["events"]
        state = host.store.load_mcp_state(s.session_id)
        assert len(state["tasks"]["fixture"]) == 2
    finally:
        await s.cleanup()
