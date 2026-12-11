"""Real prompt-toolkit readers over one pipe, not mocked approval answers."""
import asyncio
import io
from types import SimpleNamespace

import pytest
from amplifier_core import AmplifierSession, ApprovalRequest
from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from amplifier_app_cli.approval_provider import CLIApprovalProvider
from amplifier_app_cli.mcp_host import before_initialize
from amplifier_app_cli.session_store import SessionStore
from amplifier_app_cli.stdin_arbiter import StdinArbiter
from amplifier_app_cli.steering_input import SteeringInputManager
from amplifier_app_cli.ui.approval import CLIApprovalSystem, ApprovalTimeoutError


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)

@pytest.fixture(autouse=True)
def synthetic_terminal_output(monkeypatch):
    # These tests route actual input through a pipe, not an OS console. Avoid
    # constructing a Win32 console before RealPrompt installs its DummyOutput.
    monkeypatch.setattr("prompt_toolkit.output.defaults.create_output", lambda **kwargs: DummyOutput())


@pytest.mark.asyncio
async def test_arbiter_waits_for_reader_cleanup_and_serializes_nested_owners():
    arbiter = StdinArbiter()
    started, releasing, released = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def reader():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            releasing.set()
            await released.wait()

    task = asyncio.create_task(reader())
    arbiter.track_steering(task)
    await started.wait()
    admitted = []

    async def approval(name):
        async with arbiter.claim():
            async with arbiter.claim():
                admitted.append(name)
                assert task.done()

    one = asyncio.create_task(approval("one"))
    await releasing.wait()
    two = asyncio.create_task(approval("two"))
    await asyncio.sleep(0)
    assert admitted == []
    released.set()
    await asyncio.gather(one, two)
    assert admitted == ["one", "two"]
    assert not arbiter.approval_active


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,interaction", [
    (mode, interaction)
    for mode in ("root", "child", "resumed-child")
    for interaction in ("consent", "url", "form")
] + [("legacy", "consent"), ("provider", "consent")])
@pytest.mark.parametrize("answer", ["Allow once", "Deny"])
async def test_real_prompt_excludes_root_steering(tmp_path, monkeypatch, mode, interaction, answer):
    needs_mcp = mode not in {"legacy", "provider"}
    if needs_mcp:
        pytest.importorskip("amplifier_module_tool_mcp", reason="Requires the selected MCP module; exercised in installed candidate-graph qualification")
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    console = Console(file=io.StringIO())
    approval = CLIApprovalSystem()
    config = {"session": {"orchestrator": "loop-basic", "context": "context-simple"},
              "tools": [{"module": "tool-mcp"}] if needs_mcp else []}
    root = AmplifierSession(config=config,
                            session_id="root", approval_system=approval)
    await before_initialize(root, store=store, console=console)
    root_host = root.coordinator.get_capability("cli.mcp_host")
    if root_host is not None:
        root_host.terminal.interactive = True
    host = root_host
    children = []
    if mode in {"child", "resumed-child"}:
        if mode == "resumed-child":
            store.save_mcp_state("child", {"inherited_context": True})
        child = AmplifierSession(config=config,
                                 session_id="child", parent_id="root",
                                 approval_system=CLIApprovalSystem())
        children.append(child)
        await before_initialize(child, parent_session=root, store=store, console=console)
        host = child.coordinator.get_capability("cli.mcp_host")
    arbiter = root.coordinator.get_capability("cli.stdin_arbiter")
    assert approval.arbiter is arbiter
    if host is not None:
        assert host.session.coordinator.get_capability("cli.stdin_arbiter") is arbiter
        assert host.terminal.interactive
    sessions = []
    readers = []
    with create_pipe_input() as pipe:
        class RealPrompt(PromptSession):
            def __init__(self, *args, **kwargs):
                kwargs.update(input=pipe, output=DummyOutput())
                super().__init__(*args, **kwargs)
                sessions.append(self)

            async def prompt_async(self, *args, **kwargs):
                task = asyncio.current_task()
                readers.append(task)
                try:
                    return await super().prompt_async(*args, **kwargs)
                finally:
                    readers.remove(task)

        monkeypatch.setattr("prompt_toolkit.PromptSession", RealPrompt)
        steering_session = RealPrompt()
        steering_started = asyncio.Event()

        async def input_provider():
            return await steering_session.prompt_async(
                "Steer: ", pre_run=steering_started.set,
                handle_sigint=False, set_exception_handler=False,
            )

        queued = []
        stop = asyncio.Event()
        steering = SteeringInputManager(steer_cap=queued.append, arbiter=arbiter,
                                        stop_event=stop, console=console,
                                        _input_provider=input_provider)
        steering_task = asyncio.create_task(steering.run())
        prompt_task = None
        try:
            await steering_started.wait()
            if mode == "legacy":
                prompt_task = asyncio.create_task(approval.request_approval(
                    "Proceed?", ["Allow once", "Deny"], 3, "deny"))
            elif mode == "provider":
                provider = CLIApprovalProvider(console, arbiter)
                prompt_task = asyncio.create_task(provider.request_approval(
                    ApprovalRequest(tool_name="fixture", action="test", risk_level="low", timeout=3)))
            elif interaction == "url":
                prompt_task = asyncio.create_task(host.terminal.url(
                    "fixture", None, "url-input",
                    SimpleNamespace(message="Navigate?", url="https://example.invalid/fixture")))
            elif interaction == "form":
                prompt_task = asyncio.create_task(host.terminal.form(
                    "fixture", None, "form-input",
                    SimpleNamespace(message="Enter a color", requested_schema={
                        "type": "object", "properties": {"color": {"type": "string"}},
                        "required": ["color"], "additionalProperties": False,
                    })))
            else:
                prompt_task = asyncio.create_task(host.terminal.consent({"kind": "execution", "server": "fixture"}))
            await until(lambda: len(sessions) == 2 and sessions[-1].app.is_running)
            assert arbiter.approval_active
            assert not steering_session.app.is_running
            if interaction == "form":
                pipe.send_text('{"color":"blue"}\n')
                await until(lambda: len(sessions) == 3 and sessions[-1].app.is_running)
                assert arbiter.approval_active
                assert not steering_session.app.is_running
                assert queued == []
            pipe.send_text(("y" if answer == "Allow once" else "n") + "\n" if mode == "provider" else answer + "\n")
            result = await asyncio.wait_for(prompt_task, 3)
            if mode == "legacy":
                assert result == answer
            elif mode == "provider":
                assert result.approved == (answer == "Allow once")
            elif interaction in {"form", "url"}:
                assert result.action == ("accept" if answer == "Allow once" else "decline")
                if interaction == "form" and answer == "Allow once":
                    assert result.content == {"color": "blue"}
            else:
                assert result is (answer == "Allow once")
            assert queued == []
            await until(lambda: steering_session.app.is_running)
            pipe.send_text("next steering message\n")
            await until(lambda: queued == ["next steering message"])
        finally:
            stop.set()
            if prompt_task and not prompt_task.done():
                prompt_task.cancel()
                await asyncio.gather(prompt_task, return_exceptions=True)
            steering_task.cancel()
            await asyncio.gather(steering_task, return_exceptions=True)
            assert readers == []
            assert not arbiter.approval_active
            for child in children:
                await child.cleanup()
            await root.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_or_cancel_releases_real_reader_without_stealing_next_input(monkeypatch, cancel):
    arbiter = StdinArbiter()
    approval = CLIApprovalSystem(arbiter)
    approval.console = Console(file=io.StringIO())
    sessions = []
    with create_pipe_input() as pipe:
        class RealPrompt(PromptSession):
            def __init__(self, *args, **kwargs):
                kwargs.update(input=pipe, output=DummyOutput())
                super().__init__(*args, **kwargs)
                sessions.append(self)
        monkeypatch.setattr("prompt_toolkit.PromptSession", RealPrompt)
        task = asyncio.create_task(approval.request_approval("old", ["Allow once", "Deny"], .15, "deny"))
        await until(lambda: sessions and sessions[0].app.is_running)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(ApprovalTimeoutError):
                await task
        assert not sessions[0].app.is_running
        assert not arbiter.approval_active
        next_reader = RealPrompt()
        later = asyncio.create_task(next_reader.prompt_async("New input: ", handle_sigint=False, set_exception_handler=False))
        await until(lambda: next_reader.app.is_running)
        pipe.send_text("not an approval\n")
        assert await asyncio.wait_for(later, 3) == "not an approval"
