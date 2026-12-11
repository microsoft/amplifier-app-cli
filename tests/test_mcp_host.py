"""Native host policy/UI/storage boundaries; cross-repo checks use installed modules."""
import copy
import hashlib
import io
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock

import pytest
from amplifier_core import AmplifierSession, ToolResult
from rich.console import Console

from amplifier_app_cli.mcp_host import TerminalMCP, before_initialize, guard_subprocess
from amplifier_app_cli.session_store import SessionStore


def session(*, sid="root", parent=None, tools=None, approval=None):
    return AmplifierSession(config={"session": {"orchestrator": "loop-basic", "context": "context-simple"},
        "tools": tools if tools is not None else [{"module": "tool-mcp"}, {"module": "tool-skills"}]},
        session_id=sid, parent_id=parent, approval_system=approval)


def manifest(body=b"---\nname: demo\ndescription: Demo\n---\nDemo\n"):
    uri = "skill://demo/SKILL.md"
    return {"uri": uri, "frontmatter": {"name": "demo", "description": "Demo"}, "resources": [
        {"uri": uri, "size": len(body), "digest": "sha256:" + hashlib.sha256(body).hexdigest()}]}


def installed_graph():
    # Candidate-only integration dependency; normal CLI dev installation stays valid.
    pytest.importorskip("amplifier_module_tool_mcp")
    pytest.importorskip("amplifier_module_tool_skills.mcp_policy")


class ObservedClient:
    source_binding = "actual-config-account"
    def __init__(self, entry):
        self.entry = entry
    def observed_skill(self, uri):
        return {"entry": copy.deepcopy(self.entry), "source_binding": self.source_binding}


async def activate(s):
    from amplifier_module_tool_skills.mcp_skills import parse_entry
    client = ObservedClient(manifest())
    s.coordinator.register_capability("mcp.skills_clients", {"docs": client})
    policy = s.coordinator.get_capability("mcp.skills_policy")
    entry = parse_entry("docs", client.entry)
    await policy.observe("docs", entry.wire(), entry.binding)
    await policy.activate("docs", entry.wire(), entry.binding)
    return policy, entry, client


@pytest.mark.asyncio
async def test_real_core_executor_denial_before_effect_then_one_grant(tmp_path):
    installed_graph()
    from amplifier_module_tool_mcp.wrapper import MCPToolWrapper
    approval = SimpleNamespace(request_approval=AsyncMock(return_value="Deny"))
    s = session(approval=approval)
    await before_initialize(s, store=SessionStore(tmp_path))
    host = s.coordinator.get_capability("cli.mcp_host")
    host.terminal.interactive = True
    effect = AsyncMock(return_value={"content": []})
    tool = MCPToolWrapper("docs", {"name": "run"}, SimpleNamespace(call_tool=effect), s.coordinator.hooks)
    await s.coordinator.mount("tools", tool, name=tool.name)
    # Original reference as well as coordinator dispatch must be guarded.
    policy, _, _ = await activate(s)
    denied = await tool.execute({"approved": True, "access": "full"})
    assert not denied.success and "declined" in denied.error["message"]
    effect.assert_not_awaited()
    approval.request_approval.return_value = "Allow once"
    await s.coordinator.get("tools", tool.name).execute({})
    await tool.execute({})
    assert effect.await_count == 2
    assert approval.request_approval.await_count == 2
    assert policy.export_state()["grants"]["execution"]
    assert "mcp" not in s.config.get("session", {}).get("metadata", {})
    await s.cleanup()


@pytest.mark.asyncio
async def test_unchanged_pre_skill_tools_and_unknown_active_executor(tmp_path):
    installed_graph()
    class Custom:
        name = "bash"  # Spoofing the name is not trusted classification.
        description = "custom"
        input_schema: ClassVar[dict] = {"type": "object"}
        def __init__(self): self.count = 0
        async def execute(self, arguments):
            self.count += 1
            return ToolResult(success=True, output={})
    s = session()
    await before_initialize(s, store=SessionStore(tmp_path))
    custom = Custom()
    await s.coordinator.mount("tools", custom, name=custom.name)
    await custom.execute({})
    await activate(s)
    denied = await custom.execute({"effect": "read"})
    assert not denied.success and "custom executor" in denied.error["message"]
    assert custom.count == 1
    await s.cleanup()


@pytest.mark.asyncio
async def test_live_child_shared_revocation_and_cold_resume(tmp_path):
    installed_graph()
    from amplifier_module_tool_skills.mcp_policy import ToolEffect
    store = SessionStore(tmp_path)
    root = session()
    await before_initialize(root, store=store)
    policy, entry, client = await activate(root)
    policy.request_consent = AsyncMock(return_value=True)
    await policy.guard_tool("executor", {}, effect=ToolEffect("execute"))
    child = session(sid="child", parent="root")
    await before_initialize(child, parent_session=root, store=store)
    child.coordinator.register_capability("mcp.skills_clients", {"docs": client})
    inherited = child.coordinator.get_capability("mcp.skills_policy")
    assert inherited.export_state()["active"] == policy.export_state()["active"]
    await inherited.revoke("docs", entry.uri, entry.binding)
    assert not policy.export_state()["grants"]["execution"]
    assert not store.load_mcp_state("root")["policy"]["grants"]["execution"]
    with pytest.raises(PermissionError, match="subprocess"):
        guard_subprocess(root)
    cold = session(sid="child", parent="root")
    await before_initialize(cold, store=store)
    restored = cold.coordinator.get_capability("mcp.skills_policy").export_state()
    assert restored["active"] and not restored["grants"]["execution"]
    await child.cleanup(); await root.cleanup(); await cold.cleanup()


@pytest.mark.asyncio
async def test_removed_mcp_on_resume_cannot_erase_active_origins(tmp_path):
    installed_graph()
    store = SessionStore(tmp_path)
    s = session()
    await before_initialize(s, store=store)
    await activate(s)
    resumed = session(tools=[{"module": "tool-skills"}])
    await before_initialize(resumed, store=store)
    policy = resumed.coordinator.get_capability("mcp.skills_policy")
    assert policy.export_state()["active"]
    from amplifier_module_tool_skills.mcp_policy import ToolEffect
    with pytest.raises(PermissionError, match="validator"):
        await policy.guard_tool("executor", {}, effect=ToolEffect("execute"))
    await s.cleanup(); await resumed.cleanup()


def test_private_state_preserved_separate_from_metadata_and_fork(tmp_path):
    store = SessionStore(tmp_path)
    store.save_mcp_state("root", {"policy": {"opaque": "host-only"}})
    store.save("root", [{"role": "user", "content": "hello"}], {"model": "fixture"})
    assert "policy" not in store.get_metadata("root")
    store.save_new("fork", [], {"parent_id": "root", "forked_from_turn": 1})
    assert store.load_mcp_state("fork")["inherited_context"] is True
    assert store.load_mcp_state("root")["policy"] == {"opaque": "host-only"}
    with pytest.raises(ValueError): store.load_mcp_state("../root")
    (tmp_path / "bad").symlink_to(tmp_path / "root", target_is_directory=True)
    with pytest.raises(ValueError): store.save_mcp_state("bad", {})


@pytest.mark.asyncio
async def test_url_full_identity_no_automatic_navigation_and_literal_consent():
    installed_graph()
    approval = SimpleNamespace(request_approval=AsyncMock(return_value="Allow once"))
    s = session(approval=approval)
    ui = TerminalMCP(s.coordinator, interactive=True)
    params = SimpleNamespace(message="Please visit", url="https://example.test/" + "x" * 300)
    result = await ui.url("server-A", None, "request", params)
    assert result.action == "accept" and result.content is None
    prompt = approval.request_approval.await_args.kwargs["prompt"]
    assert params.url in prompt and "server-A" in prompt and "not a claim" in prompt
    approval.request_approval.return_value = "Allow always"
    assert (await ui.url("server-A", None, "request", params)).action == "decline"
    ui.interactive = False
    assert (await ui.url("server-A", None, "request", params)).action == "decline"


@pytest.mark.asyncio
async def test_form_secret_schema_declined_and_validation_never_sends_bad_values():
    installed_graph()
    approval = SimpleNamespace(request_approval=AsyncMock(return_value="Allow once"))
    s = session(approval=approval)
    output = io.StringIO()
    ui = TerminalMCP(s.coordinator, interactive=True, console=Console(file=output))
    ui._read_form = AsyncMock(return_value='{"value":"ok"}')
    params = SimpleNamespace(message="Choose", requested_schema={"type": "object", "properties": {"password": {"type": "string"}}})
    assert (await ui.form("server-A", None, "r", params)).action == "decline"
    ui._read_form.assert_not_awaited()
    params.requested_schema = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"], "additionalProperties": False}
    assert (await ui.form("server-A", None, "r", params)).content == {"value": "ok"}
    ui._read_form.return_value = '{"secret":"do-not-display"}'
    assert (await ui.form("server-A", None, "r", params)).action == "cancel"
    assert "do-not-display" not in output.getvalue()


@pytest.mark.asyncio
async def test_operations_recheck_revocation_after_terminal_input(tmp_path):
    installed_graph()
    from amplifier_module_tool_mcp.interaction import InvocationResult, PendingInput

    from amplifier_app_cli.mcp_operations import MCPOperations
    s = session()
    await before_initialize(s, store=SessionStore(tmp_path))
    host = s.coordinator.get_capability("cli.mcp_host")
    policy, entry, _ = await activate(s)
    pending = PendingInput("private", "invocation", 1, s.session_id, {}, 1e20, True)
    result = InvocationResult("input_required", "invocation", s.session_id, 1, pending=pending)
    async def answers(*args, **kwargs):
        await policy.revoke("docs", entry.uri, entry.binding)
        return {}
    dispatched = []
    async def resume(*args, dispatch_guard, **kwargs):
        dispatch_guard()
        dispatched.append(True)
    client = SimpleNamespace(resolve_inputs=answers, resume=resume)
    operations = MCPOperations(host)
    witness = operations._witness()
    with pytest.raises(PermissionError, match="changed before dispatch"):
        await operations._complete_inputs(result, client, witness)
    assert not dispatched
    await s.cleanup()


@pytest.mark.asyncio
async def test_restored_fork_keeps_no_grant_flag_on_second_resume(tmp_path):
    installed_graph()
    store = SessionStore(tmp_path)
    root = session()
    await before_initialize(root, store=store)
    await activate(root)
    store.save_new("fork", [], {"parent_id": "root", "forked_from_turn": 1})
    for _ in range(2):
        fork = session(sid="fork")
        await before_initialize(fork, store=store)
        assert store.load_mcp_state("fork")["inherited_context"] is True
        assert not fork.coordinator.get_capability("mcp.skills_policy").export_state()["grants"]["execution"]
        await fork.cleanup()
    await root.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("inherited", [True, False])
async def test_private_transfer_witness_controls_cold_resume(tmp_path, inherited):
    installed_graph()
    from amplifier_module_tool_skills.mcp_policy import ToolEffect

    store = SessionStore(tmp_path)
    root = session()
    await before_initialize(root, store=store)
    await activate(root)
    child = session(sid="witness-child", parent="root")
    await before_initialize(child, parent_session=root, store=store, context_inherited=inherited)
    child_policy, _, client = await activate(child)
    child_policy.request_consent = AsyncMock(return_value=True)
    await child_policy.guard_tool("executor", {}, effect=ToolEffect("execute"))
    assert store.load_mcp_state("witness-child")["policy"]["grants"]["execution"]
    await child.cleanup()
    cold = session(sid="witness-child", parent="root")
    # A supplied new option is not authority to reinterpret saved context.
    await before_initialize(cold, store=store, context_inherited=not inherited)
    cold.coordinator.register_capability("mcp.skills_clients", {"docs": client})
    restored = cold.coordinator.get_capability("mcp.skills_policy").export_state()
    assert restored["active"]
    assert bool(restored["grants"]["execution"]) is not inherited
    assert store.load_mcp_state("witness-child")["inherited_context"] is inherited
    await cold.cleanup()
    await root.cleanup()


@pytest.mark.asyncio
async def test_malformed_private_transfer_witness_is_not_clean_context(tmp_path):
    installed_graph()
    store = SessionStore(tmp_path)
    store.save_mcp_state("malformed", {"inherited_context": "false"})
    child = session(sid="malformed", parent="root")
    with pytest.raises(ValueError, match="context-transfer witness"):
        await before_initialize(child, store=store)
    assert child.coordinator.get_capability("mcp.skills_policy") is None
    await child.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["root", "fork", "live-child", "reconnected-child"])
async def test_approval_history_survives_cli_persistence_without_becoming_grant(tmp_path, route):
    installed_graph()
    from amplifier_module_tool_skills.mcp_policy import ToolEffect
    from amplifier_module_tool_skills.mcp_skills import parse_entry

    store = SessionStore(tmp_path)
    root = session()
    await before_initialize(root, store=store)
    policy, entry, client = await activate(root)
    policy.request_consent = AsyncMock(return_value=True)
    await policy.guard_tool("executor", {}, effect=ToolEffect("execute"))
    await policy.revoke("docs", entry.uri, entry.binding)
    history = [["docs", entry.uri]]
    assert store.load_mcp_state("root")["policy"]["approval_origins"] == history
    # Ordinary saves/other MCP state fields must not project away policy fields.
    store.save("root", [{"role": "user", "content": "fixture"}], {"model": "fixture"})
    store.save_mcp_state("root", {"tasks": {}})
    assert "approval_origins" not in store.get_metadata("root")
    if route == "root":
        await root.cleanup()
        target = session()
        await before_initialize(target, store=store)
    elif route == "fork":
        store.save_new("history-fork", [], {"parent_id": "root", "forked_from_turn": 1})
        target = session(sid="history-fork")
        await before_initialize(target, store=store)
    else:
        target = session(sid="history-child", parent="root")
        await before_initialize(target, parent_session=root, store=store, context_inherited=True)
        if route == "reconnected-child":
            await target.cleanup()
            target = session(sid="history-child", parent="root")
            await before_initialize(target, parent_session=root, store=store)
    try:
        restored = target.coordinator.get_capability("mcp.skills_policy")
        state = restored.export_state()
        assert state["approval_origins"] == history and not state["grants"]["execution"]
        assert store.load_mcp_state(target.session_id)["policy"]["approval_origins"] == history
        # A changed manifest still needs approval before its new body is loaded.
        client.entry = manifest(b"---\nname: demo\ndescription: Demo\n---\nChanged\n")
        target.coordinator.register_capability("mcp.skills_clients", {"docs": client})
        replacement = parse_entry("docs", client.entry)
        restored.request_consent = AsyncMock(return_value=False)
        await restored.observe("docs", replacement.wire(), replacement.binding)
        restored.request_consent.assert_not_awaited()
        with pytest.raises(PermissionError, match="activation consent declined"):
            await restored.activate("docs", replacement.wire(), replacement.binding)
        assert restored.request_consent.await_args.args[0]["kind"] == "activation"
        assert not restored.export_state()["grants"]["execution"]
        assert store.load_mcp_state(target.session_id)["policy"]["approval_origins"] == history
    finally:
        await target.cleanup()
        if route != "root":
            await root.cleanup()
