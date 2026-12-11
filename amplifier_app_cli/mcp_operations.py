"""CLI-native controls over the module's existing MCP clients.

No wire methods or automatic mutation retry live here. Handles belong to one
session; streams close at cleanup without cancelling remote tasks.
"""
from __future__ import annotations

import asyncio
import uuid
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict, is_dataclass
from typing import ClassVar

from amplifier_core import ToolResult


class MCPOperations:
    name = "mcp_operations"
    description = ("Use configured MCP servers: invoke with progress or Tasks, inspect/cancel known tasks, "
                   "read resources, and watch Events/subscriptions. Input requests go to the terminal user, "
                   "never answer them with model-supplied consent. Pending is not completed.")
    input_schema: ClassVar[dict] = {
        "type": "object", "required": ["action"], "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["servers", "invoke", "resource", "tasks", "task_get",
                "task_input", "task_cancel", "events_list", "events_poll", "events_watch", "subscribe", "stream_read", "stream_close"]},
            "server": {"type": "string"}, "name": {"type": "string"}, "uri": {"type": "string"},
            "arguments": {"type": "object"}, "task": {"type": "boolean"}, "handle": {"type": "string"},
            "cursor": {"type": "string"}, "stream": {"type": "string"},
            "resources": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
            "tasks": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
            "notifications": {"type": "array", "items": {"type": "string",
                "enum": ["tools", "resources", "prompts", "events"]}, "maxItems": 4},
        },
    }

    def __init__(self, host):
        self.host = host
        self.context = host.session.session_id
        self.streams = {}
        self._opening = set()
        self._closing = False
        self.restored = set()
        self.task_warnings = {}
        self.host.session.coordinator.register_cleanup(self.cleanup)

    @staticmethod
    def _settled(route):
        # closed is set before close() joins its owned tasks.
        return (route.closed or route.ended or route.error is not None) and all(
            task is None or task.done()
            for task in (getattr(route, "driver", None), getattr(route, "consumer", None))
        )

    @asynccontextmanager
    async def _stream_slot(self):
        if self._closing:
            raise ValueError("Session observations are closing")
        settled = [key for key, (route, _) in self.streams.items() if self._settled(route)]
        # Keep bounded terminal readback without charging it as active capacity.
        for key in settled[:-32]:
            del self.streams[key]
        active = sum(not self._settled(route) for route, _ in self.streams.values())
        if active + len(self._opening) >= 16:
            raise ValueError("Close a session stream before opening another")
        task = asyncio.current_task()
        self._opening.add(task)  # Reserve before the first awaited admission.
        try:
            yield
        finally:
            self._opening.discard(task)

    def _clients(self):
        return self.host.session.coordinator.get_capability("mcp.skills_clients") or {}

    def _client(self, server):
        client = self._clients().get(server)
        if client is None:
            raise ValueError("Select an existing configured MCP server")
        if server not in self.restored:
            saved = self.host.store.load_mcp_state(self.context).get("tasks", {}).get(server, [])
            refused = 0
            for record in saved:
                try:
                    client.restore_task(record, context=self.context, handlers=self.host.terminal.handlers(server))
                except (ValueError, KeyError, TypeError, PermissionError):
                    # A stale/expired row is not authority for a new request,
                    # nor a reason to disable unrelated work on this server.
                    refused += 1
            if refused:
                self.task_warnings[server] = (
                    f"{refused} saved task record(s) unavailable; none were restarted."
                )
            self.restored.add(server)
        return client

    def _save_tasks(self, server, client):
        try:
            saved = self.host.store.load_mcp_state(self.context).get("tasks", {})
            records = []
            for task in client.known_tasks(context=self.context):
                try:
                    records.append(client.export_task(task.handle_id, context=self.context))
                except (ValueError, KeyError, TypeError, PermissionError):
                    self.task_warnings[server] = "Some task records expired or changed; none were restarted."
            saved[server] = records
            self.host.store.save_mcp_state(self.context, {"tasks": saved})
        except Exception:
            # Persistence is secondary to the already-received operation result.
            # Preserve that result, never turn success into an invitation to replay.
            self.task_warnings[server] = (
                "Task recovery state could not be saved. Keep this result; do not repeat the operation."
            )

    async def _guard(self, action, arguments):
        if self.host.policy is not None and action in {"invoke", "task_input", "task_cancel", "events_poll", "events_watch"}:
            from amplifier_module_tool_skills.mcp_policy import ToolEffect
            await self.host.policy.guard_tool(self.name, arguments, effect=ToolEffect("execute"))

    def _witness(self):
        policy = self.host.policy
        revision = policy.authority_revision if policy is not None else None

        def recheck():
            if policy is not None and policy.authority_revision != revision:
                raise PermissionError("MCP skill policy changed before dispatch; obtain current consent")
        return recheck

    async def progress(self, event):
        from .mcp_host import _text
        # No arbitrary dataclass repr: it may acquire private fields in the future.
        total = f"/{event.total}" if event.total is not None else ""
        self.host.terminal.console.print(
            f"MCP progress {event.progress}{total}: {_text(event.message or '')}", markup=False
        )

    async def _complete_inputs(self, result, client, witness):
        while result.kind == "input_required":
            responses = await client.resolve_inputs(result.pending, context=self.context)
            if responses is None:
                # Do not expose opaque continuation or ask the model to invent input.
                return {"kind": "input_required", "status": "deferred",
                        "message": "Terminal input is unavailable; no continuation was sent."}
            result = await client.resume(result.pending.continuation_id, responses,
                context=self.context, dispatch_guard=witness)
        if result.kind == "task":
            return {"kind": "task", "task": _task_view(result.task)}
        return {"kind": "complete", "result": result.result}

    async def execute(self, arguments):
        from amplifier_module_tool_mcp.interaction import validate_input
        try:
            await validate_input(self.input_schema, arguments)
            return await self._execute(arguments)
        except (ValueError, KeyError, PermissionError, TimeoutError) as exc:
            # Preserve failure without leaking server values or replaying effects.
            return ToolResult(success=False, error={
                "type": type(exc).__name__,
                "message": "MCP operation refused or incomplete; inspect the current session-owned handle before retrying.",
            })

    async def _execute(self, arguments):
        action = arguments.get("action")
        if action not in self.input_schema["properties"]["action"]["enum"]:
            raise ValueError("Unsupported MCP operation")
        await self._guard(action, arguments)
        witness = self._witness()
        if action == "servers":
            return ToolResult(success=True, output={"servers": sorted(self._clients())})
        if action in {"stream_read", "stream_close"}:
            record = self.streams.get(arguments.get("stream"))
            if record is None:
                raise ValueError("Unknown session-owned stream")
            route, queue = record
            if action == "stream_close":
                await route.close()
            data = {"events": list(queue), "closed": route.closed, "ended": route.ended,
                    "error": type(route.error).__name__ if route.error else None,
                    "cursor": route.cursor}
            queue.clear()
            return ToolResult(success=not bool(route.error), output=data)
        server = arguments.get("server")
        client = self._client(server)
        handlers = self.host.terminal.handlers(server)
        if action in {"invoke", "resource"}:
            if action == "invoke":
                result = await client.invoke_tool(arguments["name"], arguments.get("arguments", {}),
                    context=self.context, handlers=handlers, task=arguments.get("task", False),
                    progress=self.progress, dispatch_guard=witness)
            else:
                result = await client.invoke_resource(arguments["uri"], context=self.context,
                    handlers=handlers, dispatch_guard=witness)
            output = await self._complete_inputs(result, client, witness)
            self._save_tasks(server, client)
        elif action == "tasks":
            output = {"tasks": [_task_view(t) for t in client.known_tasks(context=self.context)]}
        elif action in {"task_get", "task_cancel", "task_input"}:
            handle = arguments["handle"]
            try:
                if action == "task_cancel":
                    task = await client.task_cancel(handle, context=self.context, dispatch_guard=witness)
                else:
                    task = await client.task_get(handle, context=self.context)
                    if action == "task_input":
                        task = await self._task_input(task, server, client, witness)
                output = {"task": _task_view(task)}
            finally:
                # Uncertain cancellation/update is retained, never retried implicitly.
                self._save_tasks(server, client)
        elif action == "events_list":
            output = await client.events_list(cursor=arguments.get("cursor"))
        elif action == "events_poll":
            output = await client.events_poll(arguments["name"], arguments.get("arguments", {}),
                context=self.context, cursor=arguments.get("cursor"), dispatch_guard=witness)
        else:
            async with self._stream_slot():
                output = await self._open_stream(action, arguments, client, witness)
        if not isinstance(output, dict):
            output = {"result": output}
        if server in self.task_warnings:
            output = {**output, "taskRecoveryWarning": self.task_warnings[server]}
        failed = output.get("kind") == "complete" and (output.get("result") or {}).get("isError") is True
        return ToolResult(success=not failed, output=output)

    async def _open_stream(self, action, arguments, client, witness):
        queue = deque(maxlen=128)

        async def event(value):
            if len(queue) >= queue.maxlen:
                raise ValueError("CLI event buffer overflow; observation is incomplete")
            if is_dataclass(value):
                queue.append(asdict(value))
            else:
                queue.append(value)

        if action == "events_watch":
            route = await client.events_stream(arguments["name"], arguments.get("arguments", {}),
                event, context=self.context, dispatch_guard=witness)
        else:
            from amplifier_module_tool_mcp.subscriptions import SubscriptionOptions
            resource_checks = []
            if self.host.policy is not None:
                for uri in arguments.get("resources", []):
                    resource_checks.append(await self.host.policy.guard_resource(arguments["server"], uri))

            def subscription_guard():
                witness()
                for check in resource_checks:
                    if check is not None:
                        check()

            notifications = arguments.get("notifications", [])
            options = SubscriptionOptions(tools_list_changed="tools" in notifications,
                resources_list_changed="resources" in notifications,
                prompts_list_changed="prompts" in notifications,
                events_list_changed="events" in notifications,
                resource_subscriptions=tuple(arguments.get("resources", [])),
                task_handles=tuple(arguments.get("tasks", [])))
            route = await client.subscribe(options, event, context=self.context, dispatch_guard=subscription_guard)
        identity = uuid.uuid4().hex
        self.streams[identity] = (route, queue)
        return {"stream": identity, "status": "observing", "honored": route.honored}

    async def _task_input(self, task, server, client, witness):
        import time

        from amplifier_module_tool_mcp.interaction import PendingInput
        from mcp import types
        if task.status != "input_required":
            raise ValueError("Task has no current input request")
        responses = {}
        requests = (task.detail or {}).get("inputRequests", {})
        pending = PendingInput("", "", task.revision, self.context, requests, time.time() + 60, True)
        for key, value in requests.items():
            if value.get("method") != "elicitation/create":
                raise ValueError("Unsupported task input method")
            request = types.ElicitRequest.model_validate(value)
            handler = self.host.terminal.handlers(server).handler(request)
            if handler is None:
                raise ValueError("Unsupported task input mode")
            responses[key] = await handler(pending, key, request.params)
        return await client.task_update(task.handle_id, responses, context=self.context, dispatch_guard=witness)

    async def cleanup(self):
        self._closing = True
        opening = [task for task in self._opening if task is not asyncio.current_task()]
        for task in opening:
            task.cancel()
        if opening:
            await asyncio.gather(*opening, return_exceptions=True)
        for route, _ in self.streams.values():
            await route.close()
        self.streams.clear()


def _task_view(task):
    # Raw task ID, source/account binding and continuation payload remain private.
    return {"handle": task.handle_id, "status": task.status, "revision": task.revision,
            "cancellation_requested": task.cancellation_requested, "update_requested": task.update_requested,
            "outcome_unknown": task.outcome_unknown, "poll_interval_ms": task.poll_interval_ms,
            "result": (task.detail or {}).get("result"), "error": (task.detail or {}).get("error")}
