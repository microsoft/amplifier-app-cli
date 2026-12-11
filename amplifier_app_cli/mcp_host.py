"""Native CLI adapters for shared MCP transport and Skills policy.

Protocol, manifest validation and consent reuse belong to the selected modules.
This host owns terminal input, private persistence and lifecycle installation.
Nothing here is registered as a model-callable permission grant.
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager, nullcontext
from functools import partial
from typing import Any

from rich.console import Console
from rich.markup import escape

POLICY = "mcp.skills_policy"
HOST = "cli.mcp_host"


def _text(value: object) -> str:
    """Show remote text literally, including terminal control characters."""
    return "".join(c if c.isprintable() or c == "\n" else repr(c)[1:-1] for c in str(value))


class TerminalMCP:
    def __init__(self, coordinator, *, console=None, interactive=None, lock=None):
        self.coordinator = coordinator
        self.console = console or Console(stderr=True)
        self.interactive = sys.stdin.isatty() if interactive is None else interactive
        self.lock = lock or asyncio.Lock()
        self.approval = coordinator.approval_system
        from .ui import CLIApprovalSystem
        if type(self.approval) is CLIApprovalSystem:
            # Keep prompts off machine-readable stdout without mutating the
            # general hook approval system or sharing its cache.
            self.approval = CLIApprovalSystem(
                arbiter=coordinator.get_capability("cli.stdin_arbiter")
            )
            self.approval.console = self.console

    @asynccontextmanager
    async def input_owner(self):
        async with self.lock:
            arbiter = self.coordinator.get_capability("cli.stdin_arbiter")
            async with arbiter.claim() if arbiter is not None else nullcontext():
                yield

    async def consent(self, request: dict) -> bool:
        if not self.interactive:
            return False
        lines = ["MCP skill consent (not implied by loading a skill or Full access)"]
        if request.get("source_unverifiable"):
            lines.append("The source/account can no longer be verified. Its old text remains in context. "
                         "Allow only this operation under that retained text; this does not restore "
                         "source access or save a reusable grant.")
        elif request.get("kind") == "execution":
            lines.append("This decision authorizes execution while this exact skill remains active; "
                         "it is reused for unchanged source/account/content, not for other skills.")
        for key in ("kind", "server", "uri", "binding", "tool_name", "target_server", "resource_uri"):
            if key in request:
                lines.append(f"{key}: {_text(request[key])}")
        async with self.input_owner():
            return await self._approve("\n".join(lines))

    async def _approve(self, prompt: str) -> bool:
        from .ui.approval import ApprovalTimeoutError

        approval = self.approval
        if approval is None:
            return False
        try:
            choice = await approval.request_approval(
                prompt=escape(prompt), options=["Allow once", "Deny"], timeout=60, default="deny"
            )
        except (TimeoutError, ApprovalTimeoutError, EOFError):
            return False
        return choice == "Allow once"

    def handlers(self, server: str):
        from amplifier_module_tool_mcp.interaction import InteractionHandlers
        return InteractionHandlers(form=partial(self.form, server), url=partial(self.url, server))

    async def url(self, server, pending, input_id, params):
        from mcp import types
        if not self.interactive:
            return types.ElicitResult(action="decline")
        # Never fetch, open, shorten, or treat navigation consent as completion.
        prompt = (f"MCP server: {_text(server)}\n{_text(params.message)}\n"
                  f"Full URL: {_text(params.url)}\n"
                  "Allow navigation to this URL? Open it yourself if you approve. "
                  "Approval is not a claim that the remote operation completed.")
        async with self.input_owner():
            accepted = await self._approve(prompt)
        return types.ElicitResult(action="accept" if accepted else "decline")

    async def _read_form(self, schema: dict) -> str:
        from prompt_toolkit import PromptSession
        # A fresh prompt has no history or completion provider. Input is never logged.
        return await PromptSession().prompt_async(
            "Non-sensitive JSON (blank cancels): ",
            handle_sigint=False, set_exception_handler=False,
        )

    async def form(self, server, pending, input_id, params):
        from amplifier_module_tool_mcp.interaction import validate_input
        from mcp import types
        if not self.interactive or _sensitive_schema(params.requested_schema):
            return types.ElicitResult(action="decline")
        async with self.input_owner():
            self.console.print(f"MCP server: {_text(server)}\n{_text(params.message)}", markup=False)
            self.console.print("Never enter passwords, tokens, private keys or other secrets. Use URL authentication instead.", markup=False)
            self.console.print(_text(json.dumps(params.requested_schema, ensure_ascii=False)), markup=False)
            try:
                raw = await self._read_form(params.requested_schema)
                if not raw.strip():
                    return types.ElicitResult(action="cancel")
                if len(raw.encode("utf-8")) > 65536:
                    return types.ElicitResult(action="decline")
                content = json.loads(raw)
                await validate_input(params.requested_schema, content)
            except (ValueError, EOFError):
                self.console.print("Input was cancelled or failed schema validation; no values were sent.", markup=False)
                return types.ElicitResult(action="cancel")
            if not await self._approve(f"Send these non-sensitive form answers to MCP server {_text(server)}?"):
                return types.ElicitResult(action="decline")
        return types.ElicitResult(action="accept", content=content)


def _sensitive_schema(schema: Any) -> bool:
    if not isinstance(schema, dict):
        return True
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return True
    sensitive = {"password", "passwd", "secret", "token", "api_key", "apikey", "private_key", "credential"}
    for name, spec in properties.items():
        words = str(name).lower().replace("-", "_").split("_")
        if name.lower() in sensitive or set(words) & sensitive:
            return True
        if not isinstance(spec, dict) or spec.get("format") in {"password", "secret"} or spec.get("writeOnly") is True:
            return True
    return False


async def _load_selected(coordinator, module_id):
    """Use Core's ordinary resolver/loader, but do not mount anything early."""
    from amplifier_core.loader import ModuleLoader
    entries = coordinator.config.get("tools", [])
    entry = next((e for e in entries if isinstance(e, dict) and e.get("module") == module_id), None)
    if entry is None:
        raise RuntimeError(f"MCP requires selected {module_id}; refusing an unrelated installed fallback")
    loader = ModuleLoader(coordinator=coordinator)
    await loader.load(module_id, config=entry.get("config"), source_hint=entry.get("source"))


def _selected(config, name):
    return any(isinstance(e, dict) and e.get("module") == name for e in config.get("tools", []))


async def before_initialize(session, *, parent_session=None, store=None, console=None,
                            context_inherited: bool | None = None):
    """Install before *any* tools mount, for roots, resumed roots and children."""
    coordinator = session.coordinator
    config = coordinator.config
    if not isinstance(config, dict):
        return
    parent = parent_session.coordinator.get_capability(HOST) if parent_session is not None else None
    selected_mcp = _selected(config, "tool-mcp")
    selected_skills = _selected(config, "tool-skills")
    if coordinator.get_capability(HOST) is not None:
        return
    from .session_store import SessionStore
    from .stdin_arbiter import StdinArbiter
    from .ui import CLIApprovalSystem
    parent_arbiter = (
        parent_session.coordinator.get_capability("cli.stdin_arbiter")
        if parent_session is not None else None
    )
    if parent_arbiter is not None:
        # In-process children share the physical terminal, not a separate
        # steering reader. Share coordination, never the parent's grants/cache.
        coordinator.register_capability(
            "cli.stdin_arbiter", parent_arbiter,
        )
    elif coordinator.get_capability("cli.stdin_arbiter") is None:
        existing = (coordinator.approval_system.arbiter
                    if type(coordinator.approval_system) is CLIApprovalSystem else None)
        coordinator.register_capability("cli.stdin_arbiter", existing or StdinArbiter())
    if type(coordinator.approval_system) is CLIApprovalSystem:
        coordinator.approval_system.arbiter = coordinator.get_capability("cli.stdin_arbiter")
    store = store or (parent.store if parent else SessionStore())
    saved = store.load_mcp_state(session.session_id)
    # Removing a source on resume cannot remove origins already in the context.
    if not selected_mcp and parent is None and not saved.get("policy"):
        return
    terminal = TerminalMCP(coordinator, console=console, lock=parent.terminal.lock if parent else None,
                           interactive=parent.terminal.interactive if parent else None)
    host = MCPHost(session, store, terminal)
    if "inherited_context" in saved:
        # A resumed child's own transcript is necessarily nonempty. Neither it
        # nor new options/config metadata can redefine the original transfer.
        if type(saved["inherited_context"]) is not bool:
            raise ValueError("Invalid private MCP context-transfer witness")
        host.inherited_context = saved["inherited_context"]
    else:
        # Only the fresh spawn adapter supplies this host-produced boolean.
        # Missing/malformed legacy signals retain conservative parent scope.
        host.inherited_context = (
            context_inherited if type(context_inherited) is bool
            else bool(session.parent_id or parent_session is not None)
        )
    if selected_mcp:
        await _load_selected(coordinator, "tool-mcp")
        coordinator.register_capability("mcp.interactions", terminal.handlers)
    if selected_skills or (parent and parent.policy) or saved.get("policy"):
        if not (parent and parent.policy):
            await _load_selected(coordinator, "tool-skills")
        from amplifier_module_tool_skills.mcp_policy import SkillPolicy, install_policy
        host.policy = SkillPolicy(validate_source=host.validate_source, request_consent=terminal.consent,
                                  save_state=host.save_policy,
                                  initial_state=saved.get("policy"),
                                  reuse_grants=not host.inherited_context)
        if parent and parent.policy and host.inherited_context:
            if saved.get("policy"):
                await host.policy.reconnect_parent(parent.policy)
            else:
                host.policy.inherit_from(parent.policy)
        await install_policy(coordinator, host.policy, host.classify_tool, children_enforced=True)
        await host.save_policy(host.policy.export_state())
    coordinator.register_capability(HOST, host)
    if selected_mcp:
        from .mcp_operations import MCPOperations
        await coordinator.mount("tools", MCPOperations(host), name="mcp_operations")


class MCPHost:
    def __init__(self, session, store, terminal):
        self.session, self.store, self.terminal = session, store, terminal
        self.policy = None
        self.inherited_context = False

    async def save_policy(self, snapshot):
        self.store.save_mcp_state(self.session.session_id, {
            "policy": snapshot,
            "inherited_context": self.inherited_context,
        })

    async def validate_source(self, server, entry, binding):
        clients = self.session.coordinator.get_capability("mcp.skills_clients") or {}
        client = clients.get(server)
        observed_skill = getattr(client, "observed_skill", None)
        if not callable(observed_skill):
            raise PermissionError("Selected MCP client has no observed-manifest/source identity validator")
        from amplifier_module_tool_skills.mcp_skills import parse_entry
        try:
            observed = observed_skill(entry.get("uri"))
        except ValueError:
            observed = None
        if observed is None:
            # Cold resume reobserves the manifest from the selected existing client.
            # It never reconstructs or connects a client from persisted model data.
            await client.skills_get(entry["uri"])
            observed = observed_skill(entry["uri"])
        if not isinstance(observed, dict):
            raise PermissionError("Skill was not observed from the current MCP connection")
        candidates = [observed]
        versions = getattr(client, "observed_skill_versions", None)
        if callable(versions):
            candidates.extend(versions(entry["uri"]))
        for candidate in candidates:
            parsed = parse_entry(server, candidate["entry"])
            if parsed.binding == binding and parsed.wire() == entry:
                if candidate["source_binding"] != client.source_binding:
                    raise PermissionError("MCP source/account changed")
                return candidate["source_binding"]
        raise PermissionError(
            "Skill manifest is no longer in trusted connection history; start a clean context "
            "and load the current skill rather than authorizing unknown historical text"
        )

    def classify_tool(self, tool, arguments):
        from amplifier_module_tool_skills.mcp_policy import ToolEffect
        # Exact loaded class identity, never tool names or server readOnly hints.
        cls = type(tool)
        safe_classes = {
            ("amplifier_module_tool_skills", "SkillsTool"),
            ("amplifier_module_tool_filesystem", "ReadTool"),
            ("amplifier_module_tool_search", "GrepTool"),
            ("amplifier_module_tool_search", "GlobTool"),
        }
        for module_name, class_name in safe_classes:
            module = sys.modules.get(module_name)
            if module is not None and cls is getattr(module, class_name, None):
                return ToolEffect("read")
        for module_name, class_name in (("amplifier_module_tool_delegate", "DelegateTool"),
                                       ("amplifier_module_tool_task", "TaskTool")):
            module = sys.modules.get(module_name)
            if module is not None and cls is getattr(module, class_name, None):
                return ToolEffect("delegate")
        from .mcp_operations import MCPOperations
        if cls is MCPOperations:
            # Each operation has its own actual dispatch policy classification.
            return ToolEffect("read")
        executors = {
            ("amplifier_module_tool_bash", "BashTool"),
            ("amplifier_module_tool_filesystem", "WriteTool"),
            ("amplifier_module_tool_filesystem", "EditTool"),
            ("amplifier_module_tool_apply_patch", "ApplyPatchTool"),
            ("amplifier_module_tool_mcp.wrapper", "MCPToolWrapper"),
        }
        for module_name, class_name in executors:
            module = sys.modules.get(module_name)
            if module is not None and cls is getattr(module, class_name, None):
                return ToolEffect("execute")
        if self.policy.export_state().get("active"):
            raise PermissionError("This custom executor has no native MCP skill adapter; use a supported guarded tool")
        return ToolEffect("execute")


def guard_subprocess(parent_session):
    policy = parent_session.coordinator.get_capability(POLICY)
    if policy is not None and hasattr(policy, "export_state") and policy.export_state().get("active"):
        raise PermissionError("MCP skill context cannot enter a subprocess without a host authority adapter; use in-process delegation")
