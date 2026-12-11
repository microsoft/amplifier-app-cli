"""Real CLI/Foundation/Core creation, provider dispatch, child and resume checks."""
import asyncio
import copy
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from rich.console import Console

from amplifier_app_cli.session_runner import (
    SessionConfig,
    _create_bundle_session,
    create_initialized_session,
)
from amplifier_app_cli.session_store import SessionStore

FIXTURES = Path(__file__).parent / "fixtures/cli_mcp_runtime"


def prepared_graph(tmp_path, *, extra_modules=()):
    from amplifier_foundation.bundle import Bundle, BundleModuleResolver, PreparedBundle
    if not os.environ.get("AMPLIFIER_MCP_TEST_PEER"):
        pytest.skip("requires the selected shared MCP finite wire fixture")
    paths = {}
    for name in ("tool-mcp", "tool-skills", "context-simple", *extra_modules):
        module = pytest.importorskip("amplifier_module_" + name.replace("-", "_"))
        paths[name] = Path(module.__file__).parent.parent
    paths.update({"provider-cli-probe": FIXTURES, "orchestrator-cli-probe": FIXTURES})
    plan = {"session": {"orchestrator": "orchestrator-cli-probe", "context": "context-simple"},
        "providers": [{"module": "provider-cli-probe", "config": {}}],
        "tools": [{"module": "tool-mcp", "config": {"servers": {"fixture": {
            "command": sys.executable, "args": [str(FIXTURES / "skills_peer.py")],
            "env": {"AMPLIFIER_MCP_TEST_PEER": os.environ["AMPLIFIER_MCP_TEST_PEER"]}}},
            "visibility": {"enabled": False}}},
            {"module": "tool-skills", "config": {"skills": [{"type": "mcp", "server": "fixture"}],
                "visibility": {"enabled": False}}}], "hooks": []}
    return PreparedBundle(mount_plan=plan, resolver=BundleModuleResolver(paths),
        bundle=Bundle(name="cli-probe", base_path=tmp_path, instruction="Local deterministic fixture."))


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", ["none", "recent", "all"])
@pytest.mark.parametrize("allow_after_revoke", [False, True])
async def test_installed_delegate_producer_to_cli_policy(tmp_path, monkeypatch, depth, allow_after_revoke):
    from amplifier_core import HookResult

    from amplifier_app_cli.ui import CLIApprovalSystem

    delegate_module = pytest.importorskip("amplifier_module_tool_delegate")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AMPLIFIER_SOURCE_STORE", "")
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    bundle = prepared_graph(tmp_path, extra_modules=("tool-delegate",))
    bundle.mount_plan["tools"].append({"module": "tool-delegate", "config": {}})
    audit = tmp_path / "echo-receipts.jsonl"
    bundle.mount_plan["tools"][0]["config"]["servers"]["fixture"]["env"]["AMPLIFIER_MCP_TEST_ECHO_AUDIT"] = str(audit)
    # The only replaced production boundary is the human terminal answer.
    answer = AsyncMock(return_value="Allow once")
    monkeypatch.setattr(CLIApprovalSystem, "request_approval", answer)
    config = SessionConfig(config=copy.deepcopy(bundle.mount_plan), search_paths=[], verbose=False,
        prepared_bundle=bundle, bundle_name="cli-probe", invocation_mode="single")
    root = await _create_bundle_session(config, "delegate-root", CLIApprovalSystem(), None, Console(file=io.StringIO()))
    pending = None
    try:
        host = root.coordinator.get_capability("cli.mcp_host")
        host.terminal.interactive = True
        # Actual mounted delegate must refuse before spawn even when no parent
        # history would be inherited. No initial execution grant is present.
        child_ids = []
        async def spawned(event, data):
            child_ids.append(data["sub_session_id"])
            return HookResult(action="continue")
        root.coordinator.hooks.register("delegate:agent_spawned", spawned, name="test-child-identity")
        loaded = await root.coordinator.get("tools", "load_skill").execute({
            "server": "fixture", "uri": "skill://demo/SKILL.md"})
        assert loaded.success
        answer.return_value = "Deny"
        before_files = set(tmp_path.rglob("mcp-state.json"))
        tool = root.coordinator.get("tools", "delegate")
        for interactive in (True, False):
            host.terminal.interactive = interactive
            denied = await tool.execute({"agent": "self", "instruction": "execute-only denied before-spawn",
                                         "context_depth": depth})
            assert not denied.success and not child_ids
            assert set(tmp_path.rglob("mcp-state.json")) == before_files
            assert not audit.exists()
        host.terminal.interactive = True
        answer.return_value = "Allow once"
        assert await root.execute("allowed delegate-parent-old") == "verified:allowed delegate-parent-old"
        assert await root.execute("execute-only allowed delegate-parent-new") == "verified:execute-only allowed delegate-parent-new"
        active = host.policy.export_state()["active"][0]
        tool = root.coordinator.get("tools", "delegate")
        assert type(tool) is delegate_module.DelegateTool
        # Pause only the deterministic fixture provider after real child
        # initialization. Spawn, resume, context formatting and policy are real.
        provider_type = type(root.coordinator.get("providers", "cli-probe"))
        complete = provider_type.complete
        gate = {}

        async def gated_complete(self, request, **kwargs):
            latest = str(next(m.content for m in reversed(request.messages) if m.role == "user"))
            if gate["marker"] in latest and not gate["entered"]:
                gate["entered"] = True
                gate["prompt"] = latest
                gate["ready"].set()
                await gate["release"].wait()
            return await complete(self, request, **kwargs)

        monkeypatch.setattr(provider_type, "complete", gated_complete)

        def receipts():
            return [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]

        assert len(receipts()) == 4  # Positive wire baseline, not an empty oracle.
        root_peer_pid = receipts()[0]["pid"]
        inherited = depth != "none"
        outcome = "allowed" if allow_after_revoke or not inherited else "denied"
        for leg in ("spawn", "resume"):
            marker = f"delegate-chain-{leg}"
            gate.update(marker=marker, entered=False, ready=asyncio.Event(), release=asyncio.Event())
            answer.return_value = "Allow once"  # Parent delegation consent precedes child gate.
            arguments = {"instruction": f"execute-only {outcome} {marker}",
                         "context_scope": "full", "context_turns": 1}
            if leg == "spawn":
                arguments.update(agent="self", context_depth=depth)
            else:
                # New options cannot reclassify saved transfer on resume.
                arguments.update(session_id=child_ids[0], context_depth="all" if depth == "none" else "none")
                transcript, metadata = host.store.load(child_ids[0])
                assert transcript
                metadata["config"]["session"]["metadata"]["context_inherited"] = not inherited
                host.store.save(child_ids[0], transcript, metadata)
            pending = asyncio.create_task(tool.execute(arguments))
            await asyncio.wait_for(gate["ready"].wait(), 10)
            assert len(child_ids) == 1
            saved = host.store.load_mcp_state(child_ids[0])
            assert saved["inherited_context"] is inherited
            assert bool(saved["policy"]["active"]) is inherited
            if leg == "spawn":
                assert ("[YOUR TASK]" in gate["prompt"]) is inherited
                assert ("delegate-parent-new" in gate["prompt"]) is inherited
                assert ("delegate-parent-old" in gate["prompt"]) is (depth == "all")
                assert ("Helpful reference" in gate["prompt"]) is (depth == "all")
            before = receipts()
            await host.policy.revoke(active["server"], active["entry"]["uri"], active["binding"])
            assert not host.store.load_mcp_state(child_ids[0])["policy"]["grants"]["execution"]
            answer.return_value = "Allow once" if allow_after_revoke else "Deny"
            prompts_before = answer.await_count
            gate["release"].set()
            result = await asyncio.wait_for(pending, 10)
            pending = None
            assert result.success, result.error
            assert result.output["response"] == "verified:" + gate["prompt"]
            after = receipts()
            assert len(after) - len(before) == (2 if outcome == "allowed" else 0)
            assert after[:len(before)] == before
            if outcome == "allowed":
                assert [row["request"]["params"]["arguments"]["value"] for row in after[len(before):]] == ["first", "second"]
                assert all(row["pid"] != root_peer_pid for row in after[len(before):])
            expected_prompts = (1 if allow_after_revoke else 2) if inherited else 0
            assert answer.await_count - prompts_before == expected_prompts
            for call in answer.await_args_list[prompts_before:]:
                assert "kind: execution" in call.kwargs["prompt"]
                assert "server: fixture" in call.kwargs["prompt"]
                assert "mcp_fixture_echo" in call.kwargs["prompt"]
            state = host.store.load_mcp_state(child_ids[0])
            assert state["inherited_context"] is inherited
            assert bool(state["policy"]["grants"]["execution"]) is (inherited and allow_after_revoke)
            assert bool(host.policy.export_state()["grants"]["execution"]) is (inherited and allow_after_revoke)
            assert result.output["session_id"] == child_ids[0]
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await root.cleanup()


@pytest.mark.asyncio
async def test_actual_root_child_and_resume_with_ignoring_hook_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AMPLIFIER_SOURCE_STORE", "")
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    bundle = prepared_graph(tmp_path)
    local = tmp_path / "skills" / "local-fork"
    local.mkdir(parents=True)
    marker = tmp_path / "preprocessing-ran"
    (local / "SKILL.md").write_text(
        "---\nname: local-fork\ndescription: Local fork\ncontext: fork\n---\n"
        f"!`touch {marker}`\nexecute-only denied\n",
        encoding="utf-8",
    )
    bundle.mount_plan["tools"][1]["config"]["skills"].append(str(local.parent))
    config = SessionConfig(config=copy.deepcopy(bundle.mount_plan), search_paths=[], verbose=True,
                           prepared_bundle=bundle, bundle_name="cli-probe", invocation_mode="single")
    approval = SimpleNamespace(request_approval=AsyncMock(return_value="Deny"))
    root = await _create_bundle_session(config, "root", approval, None, Console(file=io.StringIO()))
    try:
        host = root.coordinator.get_capability("cli.mcp_host")
        host.terminal.interactive = True
        result = await root.execute("denied")
        assert result == "verified:denied"
        assert len(host.policy.export_state()["active"]) == 1
        assert not host.policy.export_state()["grants"]["execution"]
        # Local fork preprocessing must not become a route around an active
        # remote skill's execution consent, even though load_skill is a read.
        local_result = await root.coordinator.get("tools", "load_skill").execute({"skill_name": "local-fork"})
        assert not local_result.success and not marker.exists()
        approval.request_approval.return_value = "Allow once"
        assert await root.execute("execute-only allowed") == "verified:execute-only allowed"
        consent_count = approval.request_approval.await_count
        spawn = root.coordinator.get_capability("session.spawn")
        child = await spawn(agent_name="self", instruction="execute-only allowed", parent_session=root,
            agent_configs={}, sub_session_id="child", parent_messages=await root.coordinator.get("context").get_messages())
        assert child["output"] == "verified:execute-only allowed"
        assert approval.request_approval.await_count == consent_count
        child_state = host.store.load_mcp_state("child")
        assert child_state["policy"]["active"] and child_state["inherited_context"]
        resume = root.coordinator.get_capability("session.resume")
        again = await resume("child", "execute-only allowed")
        assert again["output"] == "verified:execute-only allowed"
        store = SessionStore()
        store.save("root", await root.coordinator.get("context").get_messages(), {})
        saved = host.policy.export_state()
    finally:
        await root.cleanup()
    # Cold root uses the same real bundle path and private state, no metadata grants.
    bundle = prepared_graph(tmp_path)
    config.prepared_bundle = bundle
    resumed = await _create_bundle_session(config, "root", approval, None, Console(file=io.StringIO()))
    try:
        assert resumed.coordinator.get_capability("mcp.skills_policy").export_state()["active"] == saved["active"]
        assert await resumed.execute("execute-only allowed") == "verified:execute-only allowed"
        assert approval.request_approval.await_count == consent_count
    finally:
        await resumed.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("carrier", [True, False, None, "false", 0])
async def test_spawn_context_carrier_and_saved_resume_witness(tmp_path, monkeypatch, carrier):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AMPLIFIER_SOURCE_STORE", "")
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    bundle = prepared_graph(tmp_path)
    # Agent/config metadata is not the host's context-transfer witness.
    bundle.mount_plan["session"]["metadata"] = {"context_inherited": False}
    config = SessionConfig(config=copy.deepcopy(bundle.mount_plan), search_paths=[], verbose=False,
        prepared_bundle=bundle, bundle_name="cli-probe", invocation_mode="single")
    root = await _create_bundle_session(config, "carrier-root", None, None, Console(file=io.StringIO()))
    try:
        assert await root.execute("denied") == "verified:denied"
        host = root.coordinator.get_capability("cli.mcp_host")
        inherited = carrier is not False  # Missing/malformed legacy signals cannot opt out.
        outcome = "denied" if inherited else "allowed"
        metadata = {} if carrier is None else {"context_inherited": carrier}
        spawn = root.coordinator.get_capability("session.spawn")
        child = await spawn(agent_name="self", instruction=f"execute-only {outcome}",
            parent_session=root, agent_configs={}, sub_session_id="carrier-child",
            session_metadata=metadata)
        assert child["output"] == f"verified:execute-only {outcome}"
        state = host.store.load_mcp_state("carrier-child")
        assert state["inherited_context"] is inherited
        assert bool(state["policy"]["active"]) is inherited
        # Opposite metadata on resume must not reclassify the child's original
        # transfer (nor may its now nonempty transcript imply inheritance).
        saved_metadata = host.store.get_metadata("carrier-child")
        saved_metadata["config"]["session"]["metadata"]["context_inherited"] = not inherited
        host.store.save("carrier-child", host.store.load("carrier-child")[0], saved_metadata)
        resume = root.coordinator.get_capability("session.resume")
        again = await resume("carrier-child", f"execute-only {outcome}")
        assert again["output"] == f"verified:execute-only {outcome}"
        assert host.store.load_mcp_state("carrier-child")["inherited_context"] is inherited
        if not inherited:
            # Clean transfer is not an exemption: a later child-owned skill
            # activation still enforces consent, independently of the parent.
            loaded = await resume("carrier-child", "denied")
            assert loaded["output"] == "verified:denied"
            assert host.store.load_mcp_state("carrier-child")["policy"]["active"]
            assert not host.store.load_mcp_state("carrier-child")["inherited_context"]
            assert (await resume("carrier-child", "execute-only denied"))["output"] == "verified:execute-only denied"
    finally:
        await root.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize(("depth", "empty", "inherited"), [
    ("all", False, True), ("recent", False, True),
    ("none", False, False), ("all", True, False),
])
async def test_installed_local_fork_carrier_and_parent_revocation(tmp_path, monkeypatch, depth, empty, inherited):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AMPLIFIER_SOURCE_STORE", "")
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    bundle = prepared_graph(tmp_path)
    local = tmp_path / "skills" / "carrier-fork"
    local.mkdir(parents=True)
    (local / "SKILL.md").write_text(
        "---\nname: carrier-fork\ndescription: Local fork\ncontext: fork\n---\nexecute-only allowed\n",
        encoding="utf-8",
    )
    bundle.mount_plan["tools"][1]["config"]["skills"].append(str(local.parent))
    config = SessionConfig(config=copy.deepcopy(bundle.mount_plan), search_paths=[], verbose=False,
        prepared_bundle=bundle, bundle_name="cli-probe", invocation_mode="single")
    approval = SimpleNamespace(request_approval=AsyncMock(return_value="Allow once"))
    root = await _create_bundle_session(config, "fork-carrier-root", approval, None, Console(file=io.StringIO()))
    try:
        host = root.coordinator.get_capability("cli.mcp_host")
        host.terminal.interactive = True
        assert await root.execute("allowed") == "verified:allowed"
        active = host.policy.export_state()["active"][0]
        if empty:
            await root.coordinator.get("context").clear()
        result = await root.coordinator.get("tools", "load_skill").execute(
            {"skill_name": "carrier-fork", "context_depth": depth, "context_scope": "full"})
        assert result.success, result.error
        child_id = result.output["session_id"]
        saved = host.store.load_mcp_state(child_id)
        assert saved["inherited_context"] is inherited
        assert bool(saved["policy"]["active"]) is inherited
        await host.policy.revoke(active["server"], active["entry"]["uri"], active["binding"])
        # Resume creates its own terminal approval system. In this deterministic
        # headless leg no new user consent is available, so inherited execution
        # must be refused rather than falling through to pytest's stdin.
        host.terminal.interactive = False
        outcome = "denied" if inherited else "allowed"
        resumed = await root.coordinator.get_capability("session.resume")(child_id, f"execute-only {outcome}")
        assert resumed["output"] == f"verified:execute-only {outcome}"
        assert host.store.load_mcp_state(child_id)["inherited_context"] is inherited
    finally:
        await root.cleanup()


@pytest.mark.asyncio
async def test_normal_cli_entry_restores_transcript_and_policy_before_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AMPLIFIER_SOURCE_STORE", "")
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    # First-run account discovery is the only replaced startup boundary. The
    # bundle, loader, policy, context, provider and session lifecycle are real.
    monkeypatch.setattr("amplifier_app_cli.commands.init.check_first_run", lambda: False)
    bundle = prepared_graph(tmp_path)
    config = SessionConfig(config=copy.deepcopy(bundle.mount_plan), search_paths=[], verbose=True,
        prepared_bundle=bundle, session_id="normal-root", bundle_name="cli-probe", invocation_mode="single")
    initialized = await create_initialized_session(config, Console(file=io.StringIO()))
    try:
        assert await initialized.session.execute("denied") == "verified:denied"
        messages = await initialized.session.coordinator.get("context").get_messages()
        initialized.store.save("normal-root", messages, {})
    finally:
        await initialized.cleanup()
    config.prepared_bundle = prepared_graph(tmp_path)
    config.initial_transcript = messages
    resumed = await create_initialized_session(config, Console(file=io.StringIO()))
    try:
        restored = await resumed.session.coordinator.get("context").get_messages()
        assert len(restored) >= len(messages)
        assert resumed.session.coordinator.get_capability("mcp.skills_policy").export_state()["active"]
        assert await resumed.session.execute("execute-only denied") == "verified:execute-only denied"
    finally:
        await resumed.cleanup()
