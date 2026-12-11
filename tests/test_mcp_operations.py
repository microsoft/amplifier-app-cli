"""CLI Events control regressions with the installed MCP validation dependency.

The real CLI execute/validation path is used; the already-selected client is a
bounded recording double. This is not transport, terminal, or installed proof.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from amplifier_app_cli.mcp_operations import MCPOperations


@pytest.fixture(autouse=True)
def selected_mcp_validation_dependency():
    pytest.importorskip("amplifier_module_tool_mcp", reason="Requires the selected MCP module; exercised in installed candidate-graph qualification")


class Route:
    def __init__(self):
        self.closed = False
        self.ended = False
        self.error = None
        self.cursor = None
        self.honored = {}
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1
        self.closed = True


class Client:
    def __init__(self):
        self.cursors = []
        self.open_calls = 0
        self.routes = []
        self.release_open = None
        self.fail_next = False

    async def events_list(self, *, cursor=None):
        self.cursors.append(cursor)
        if cursor is None:
            return {"events": [{"name": "first"}], "nextCursor": ""}
        assert cursor == ""
        return {"events": [{"name": "second"}]}

    async def events_stream(self, name, arguments, callback, *, context, dispatch_guard):
        self.open_calls += 1
        if self.release_open is not None:
            await self.release_open.wait()
        dispatch_guard()
        if self.fail_next:
            self.fail_next = False
            raise ValueError("Synthetic pre-admission failure")
        route = Route()
        self.routes.append(route)
        return route


def make_operations():
    client = Client()
    cleanups = []
    coordinator = SimpleNamespace(
        get_capability=lambda name: {"peer": client} if name == "mcp.skills_clients" else None,
        register_cleanup=cleanups.append,
    )
    host = SimpleNamespace(
        session=SimpleNamespace(session_id="events-regression", coordinator=coordinator),
        policy=None,
        store=SimpleNamespace(load_mcp_state=lambda session_id: {}),
        terminal=SimpleNamespace(handlers=lambda server: None),
    )
    return MCPOperations(host), client


@pytest.mark.asyncio
@pytest.mark.parametrize("save_fails", [False, True])
async def test_stale_task_recovery_cannot_mask_completed_mutation(save_fails):
    from unittest.mock import Mock, AsyncMock
    from amplifier_module_tool_mcp.interaction import StaleContinuation

    operations, client = make_operations()
    state = {"tasks": {"peer": [{"id": "expired"}, {"id": "valid"}]}}
    operations.host.store.load_mcp_state = lambda _: state
    saved = Mock(side_effect=OSError("synthetic private path") if save_fails else None)
    operations.host.store.save_mcp_state = saved
    def restore(record, **_):
        if record["id"] == "expired":
            raise StaleContinuation("private old record")
    client.restore_task = Mock(side_effect=restore)
    client.known_tasks = Mock(return_value=[
        SimpleNamespace(handle_id="expired"), SimpleNamespace(handle_id="valid"),
    ])
    def export(handle, **_):
        if handle == "expired":
            raise StaleContinuation("private expired record")
        return {"id": "valid"}
    client.export_task = Mock(side_effect=export)
    client.invoke_tool = AsyncMock(return_value=SimpleNamespace(kind="complete", result={"content": [], "done": True}))
    result = await operations.execute({"action": "invoke", "server": "peer", "name": "mutate"})
    assert result.success and result.output["result"]["done"]
    assert "taskRecoveryWarning" in result.output
    assert "private" not in str(result.output)
    client.invoke_tool.assert_awaited_once()
    assert client.restore_task.call_count == 2
    assert saved.call_args.args[1] == {"tasks": {"peer": [{"id": "valid"}]}}
    # A later explicit read does not try to restore the refused rows again.
    client.known_tasks.return_value = []
    assert (await operations.execute({"action": "tasks", "server": "peer"})).success
    assert client.restore_task.call_count == 2


async def open_stream(operations):
    return await operations.execute({"action": "events_watch", "server": "peer", "name": "changed"})


async def close_stream(operations, identity):
    return await operations.execute({"action": "stream_close", "stream": identity})


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [None, "", "opaque:+/=%20"])
async def test_events_list_forwards_cursor_without_truthiness_normalization(cursor):
    operations, client = make_operations()

    async def list_page(*, cursor=None):
        client.cursors.append(cursor)
        return {"events": []}

    client.events_list = list_page
    arguments = {"action": "events_list", "server": "peer"}
    if cursor is not None:
        arguments["cursor"] = cursor
    result = await operations.execute(arguments)
    assert result.success, result.error
    assert client.cursors == [cursor]


@pytest.mark.asyncio
async def test_events_list_can_reach_second_page_with_empty_opaque_cursor():
    operations, client = make_operations()
    first = await operations.execute({"action": "events_list", "server": "peer"})
    assert first.success, first.error
    second = await operations.execute({
        "action": "events_list", "server": "peer", "cursor": first.output["nextCursor"],
    })
    assert second.success, second.error
    assert client.cursors == [None, ""]
    assert [row["name"] for row in second.output["events"]] == ["second"]


@pytest.mark.asyncio
async def test_sequential_close_releases_capacity_and_keeps_latest_readback():
    operations, client = make_operations()
    try:
        for _ in range(40):
            opened = await open_stream(operations)
            assert opened.success, opened.error
            identity = opened.output["stream"]
            closed = await close_stream(operations, identity)
            assert closed.success and closed.output["closed"], closed.error
            readback = await operations.execute({"action": "stream_read", "stream": identity})
            assert readback.success and readback.output["closed"], readback.error
        assert client.open_calls == 40
        assert all(route.closed for route in client.routes)
    finally:
        await operations.cleanup()


@pytest.mark.asyncio
async def test_sixteen_active_streams_still_limit_admission_before_client_call():
    operations, client = make_operations()
    try:
        opened = [await open_stream(operations) for _ in range(16)]
        assert all(item.success for item in opened)
        rejected = await open_stream(operations)
        assert not rejected.success
        assert client.open_calls == 16
        await close_stream(operations, opened[0].output["stream"])
        replacement = await open_stream(operations)
        assert replacement.success, replacement.error
        assert client.open_calls == 17
        assert not any(route.closed for route in client.routes[1:])
    finally:
        await operations.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_kind", ["ended", "error"])
async def test_explicit_close_of_terminal_stream_releases_slot(terminal_kind):
    operations, client = make_operations()
    try:
        opened = [await open_stream(operations) for _ in range(16)]
        assert all(item.success for item in opened)
        route = client.routes[0]
        if terminal_kind == "ended":
            route.ended = True
        else:
            route.error = ValueError("Synthetic terminal error")
        closed = await close_stream(operations, opened[0].output["stream"])
        assert closed.output["closed"]
        assert closed.success is (terminal_kind == "ended")
        replacement = await open_stream(operations)
        assert replacement.success, replacement.error
        assert client.open_calls == 17
    finally:
        await operations.cleanup()


@pytest.mark.asyncio
async def test_opening_streams_reserve_capacity_across_await():
    operations, client = make_operations()
    client.release_open = asyncio.Event()
    tasks = [asyncio.create_task(open_stream(operations)) for _ in range(16)]
    try:
        async def entered():
            while client.open_calls < 16:
                await asyncio.sleep(0)
        await asyncio.wait_for(entered(), timeout=1)
        rejected = asyncio.create_task(open_stream(operations))
        tasks.append(rejected)
        result = await asyncio.wait_for(asyncio.shield(rejected), timeout=1)
        assert not result.success
        assert client.open_calls == 16
        client.release_open.set()
        accepted = await asyncio.gather(*tasks[:16])
        assert all(item.success for item in accepted)
    finally:
        client.release_open.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await operations.cleanup()


@pytest.mark.asyncio
async def test_failed_open_does_not_leak_reserved_slot():
    operations, client = make_operations()
    try:
        client.fail_next = True
        failed = await open_stream(operations)
        assert not failed.success
        accepted = [await open_stream(operations) for _ in range(16)]
        assert all(item.success for item in accepted)
        assert client.open_calls == 17
    finally:
        await operations.cleanup()


@pytest.mark.asyncio
async def test_cancelled_open_does_not_leak_reserved_slot():
    operations, client = make_operations()
    client.release_open = asyncio.Event()
    task = asyncio.create_task(open_stream(operations))
    try:
        async def entered():
            while client.open_calls < 1:
                await asyncio.sleep(0)
        await asyncio.wait_for(entered(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        client.release_open.set()
        accepted = [await open_stream(operations) for _ in range(16)]
        assert all(item.success for item in accepted)
        assert client.open_calls == 17
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        client.release_open.set()
        await operations.cleanup()


@pytest.mark.asyncio
async def test_cleanup_cancels_opening_and_refuses_new_streams():
    operations, client = make_operations()
    client.release_open = asyncio.Event()
    opening = asyncio.create_task(open_stream(operations))
    try:
        async def entered():
            while client.open_calls == 0:
                await asyncio.sleep(0)
        await asyncio.wait_for(entered(), 1)
        await operations.cleanup()
        assert opening.cancelled()
        assert not operations._opening
        refused = await open_stream(operations)
        assert not refused.success and client.open_calls == 1
    finally:
        opening.cancel()
        await asyncio.gather(opening, return_exceptions=True)


@pytest.mark.asyncio
async def test_closed_flag_does_not_free_capacity_until_close_settles():
    operations, client = make_operations()
    finished = asyncio.Event()
    try:
        opened = [await open_stream(operations) for _ in range(16)]
        route = client.routes[0]
        route.closed = True
        route.driver = asyncio.create_task(finished.wait())
        refused = await open_stream(operations)
        assert not refused.success and client.open_calls == 16
        finished.set()
        await route.driver
        replacement = await open_stream(operations)
        assert replacement.success
        readback = await operations.execute({"action": "stream_read", "stream": opened[0].output["stream"]})
        assert readback.output["closed"]
    finally:
        finished.set()
        await operations.cleanup()


@pytest.mark.asyncio
async def test_closed_history_is_bounded_without_evicting_active_handles():
    operations, client = make_operations()
    try:
        active = await open_stream(operations)
        for _ in range(80):
            opened = await open_stream(operations)
            assert opened.success
            await close_stream(operations, opened.output["stream"])
        assert len(operations.streams) <= 34
        assert active.output["stream"] in operations.streams
        assert not client.routes[0].closed
    finally:
        await operations.cleanup()
