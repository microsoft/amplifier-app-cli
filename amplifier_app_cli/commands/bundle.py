"""Bundle management commands for the Amplifier CLI.

Bundles are the configuration format for configuring Amplifier sessions.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from typing import TYPE_CHECKING
from typing import Any
from typing import cast

import click
from rich.table import Table
from rich.text import Text

from ..console import console
from ..lib.bundle_loader import AppBundleDiscovery
from ..lib.bundle_loader.discovery import DEFAULT_BUNDLE
from ..lib.settings import AppSettings
from ..paths import ScopeNotAvailableError
from ..paths import ScopeType
from ..paths import create_bundle_registry
from ..paths import get_effective_scope
from ..ui.item_renderer import ItemRenderer
from ..ui.view_policy import resolve_view
from ..ui.view_policy import view_flags
from ..utils.display import create_sha_text
from ..utils.display import create_status_symbol
from ..utils.display import print_legend
from ..utils.error_format import escape_markup
from ..utils.shell_completion import (
    complete_bundle_names,
    complete_removable_bundle_names,
)

if TYPE_CHECKING:
    from amplifier_foundation import BundleStatus


def _remove_bundle_from_settings(app_settings: AppSettings, scope: ScopeType) -> bool:
    """Remove the active bundle setting from a settings file.

    Only removes bundle.active, preserving bundle.added and bundle.app.
    This allows proper inheritance from lower-priority scopes while
    keeping user-added bundles intact.

    Returns:
        True if bundle.active was removed, False if not present or error
    """
    try:
        settings = app_settings._read_scope(scope)
        if settings and "bundle" in settings and "active" in settings["bundle"]:
            del settings["bundle"]["active"]
            # Clean up empty bundle section
            if not settings["bundle"]:
                del settings["bundle"]
            app_settings._write_scope(scope, settings)
            return True
    except Exception:
        pass
    return False


@click.group(invoke_without_command=True)
@click.pass_context
def bundle(ctx: click.Context):
    """Manage Amplifier bundles (configuration format)."""
    if ctx.invoked_subcommand is None:
        click.echo("\n" + ctx.get_help())
        ctx.exit()


@bundle.command(name="list")
@click.option(
    "--all",
    "-a",
    "show_all",
    is_flag=True,
    help="Show all bundles including dependencies and nested bundles",
)
@view_flags
def bundle_list(show_all: bool, compact: bool, detailed: bool, fmt: str):
    """List available bundles.

    By default, shows bundles intended for user selection:
    - Visible built-in bundles (anchors and anchors-amp-dev)
    - User-added bundles (via bundle add)
    - Local bundles (in .amplifier/bundles/)

    Use --all to see everything including:
    - Dependencies loaded transitively
    - Nested bundles (behaviors, providers, etc.)
    """
    app_settings = AppSettings()
    discovery = AppBundleDiscovery()
    active_bundle = app_settings.get_active_bundle()
    renderer = ItemRenderer(console)

    if show_all:
        _show_all_bundles(
            discovery, active_bundle, compact=compact, fmt=fmt, renderer=renderer
        )
    else:
        _show_user_bundles(
            discovery, active_bundle, compact=compact, fmt=fmt, renderer=renderer
        )


def _bundle_item(
    name: str,
    uri: str | None,
    active_bundle: str | None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a dict item for a bundle suitable for ItemRenderer."""
    location = _format_location(uri)
    status = "active" if name == active_bundle else "available"
    item: dict[str, Any] = {
        "name": name,
        "enabled": True,  # bundles are available/loadable — active-ness shown via status
        "source_uri": uri,
        "behaviors": [location] if location else [],
        "config_summary": {"status": status, "location": location},
    }
    if extra:
        item["config_summary"].update(extra)
    return item


def _show_user_bundles(
    discovery: AppBundleDiscovery,
    active_bundle: str | None,
    *,
    compact: bool,
    fmt: str,
    renderer: ItemRenderer,
) -> None:
    """Show bundles intended for user selection (default view)."""
    bundles = discovery.list_bundles(show_all=False)
    app_settings = AppSettings()
    app_bundles = app_settings.get_app_bundles(trusted_only=True)

    if not bundles and not app_bundles:
        console.print("[yellow]No bundles found.[/yellow]")
        console.print("\nBundles can be found in:")
        console.print("  • .amplifier/bundles/ (project)")
        console.print("  • ~/.amplifier/bundles/ (user)")
        console.print("  • Installed packages (e.g., amplifier-foundation)")
        console.print(
            "\n[dim]Use --all to see all discovered bundles including dependencies.[/dim]"
        )
        return

    items: list[dict[str, Any]] = []
    for bundle_name in bundles:
        uri = discovery.find(bundle_name)
        items.append(_bundle_item(bundle_name, uri, active_bundle))

    for app_uri in app_bundles:
        app_name = _extract_bundle_name_from_uri(app_uri)
        items.append(_bundle_item(app_name, app_uri, active_bundle, {"type": "app"}))

    if fmt == "json":
        renderer.render_json(items)
        return

    if compact:
        renderer.render(
            items, view="compact", category="bundle", section_title="bundles"
        )
    else:
        # Restored Rich Table (default and --detailed both use this path)
        table = Table(
            title="Available Bundles", show_header=True, header_style="bold cyan"
        )
        table.add_column("Name", style="green")
        table.add_column("Location", style="yellow")
        table.add_column("Status")

        for item in items:
            name = item["name"]
            location = item["config_summary"]["location"]
            item_type = item["config_summary"].get("type", "")
            if item_type == "app":
                status = "[cyan]app[/cyan]"
            elif item["config_summary"]["status"] == "active":
                status = "[bold green]active[/bold green]"
            else:
                status = ""
            table.add_row(name, location, status)

        console.print(table)

    if active_bundle:
        console.print(f"\n[dim]Mode: Bundle ({active_bundle})[/dim]")
    else:
        console.print("\n[dim]Mode: No bundle active (default)[/dim]")
    console.print(
        "[dim]Use --all to see all bundles including dependencies and nested bundles.[/dim]"
    )


def _show_all_bundles(
    discovery: AppBundleDiscovery,
    active_bundle: str | None,
    *,
    compact: bool,
    fmt: str,
    renderer: ItemRenderer,
) -> None:
    """Show all bundles categorized by type (--all view)."""
    categories = discovery.get_bundle_categories()

    all_items: list[dict[str, Any]] = []

    # Well-known bundles
    if categories["well_known"]:
        items: list[dict[str, Any]] = []
        for bundle_info in sorted(categories["well_known"], key=lambda x: x["name"]):
            name = bundle_info["name"]
            show_flag = "✓" if bundle_info.get("show_in_list") == "True" else "✗"
            items.append(
                _bundle_item(
                    name,
                    bundle_info["uri"],
                    active_bundle,
                    {"in_default_list": show_flag},
                )
            )
        if fmt == "json":
            all_items.extend(items)
        elif compact:
            renderer.render(
                items,
                view="compact",
                category="bundle",
                section_title="built-in bundles",
            )
        else:
            table = Table(
                title="Built-in Bundles (always available)",
                show_header=True,
                header_style="bold cyan",
            )
            table.add_column("Name", style="green")
            table.add_column("Location", style="yellow")
            table.add_column("In Default List", style="dim")
            table.add_column("Status")
            for item in items:
                status = (
                    "[bold green]active[/bold green]"
                    if item["config_summary"]["status"] == "active"
                    else ""
                )
                table.add_row(
                    item["name"],
                    item["config_summary"]["location"],
                    item["config_summary"].get("in_default_list", ""),
                    status,
                )
            console.print(table)
            console.print()

    # User-added bundles
    if categories["user_added"]:
        items = []
        for bundle_info in sorted(categories["user_added"], key=lambda x: x["name"]):
            items.append(
                _bundle_item(
                    bundle_info["name"],
                    bundle_info["uri"],
                    active_bundle,
                    {"type": "user-added"},
                )
            )
        if fmt == "json":
            all_items.extend(items)
        elif compact:
            renderer.render(
                items,
                view="compact",
                category="bundle",
                section_title="user-added bundles",
            )
        else:
            table = Table(
                title="User-Added Bundles", show_header=True, header_style="bold cyan"
            )
            table.add_column("Name", style="green")
            table.add_column("Location", style="yellow")
            table.add_column("Status")
            for item in items:
                status = (
                    "[bold green]active[/bold green]"
                    if item["config_summary"]["status"] == "active"
                    else ""
                )
                table.add_row(
                    item["name"],
                    item["config_summary"]["location"],
                    status,
                )
            console.print(table)
            console.print()

    # Discovered root bundles (dependencies)
    if categories["dependencies"]:
        items = []
        for bundle_info in sorted(categories["dependencies"], key=lambda x: x["name"]):
            loaded_by = bundle_info.get("included_by", "")
            items.append(
                _bundle_item(
                    bundle_info["name"],
                    bundle_info["uri"],
                    active_bundle,
                    {"loaded_by": loaded_by},
                )
            )
        if fmt == "json":
            all_items.extend(items)
        elif compact:
            renderer.render(
                items,
                view="compact",
                category="bundle",
                section_title="discovered root bundles",
            )
        else:
            table = Table(
                title="Discovered Root Bundles (loaded via includes/namespaces)",
                show_header=True,
                header_style="bold yellow",
            )
            table.add_column("Name", style="green")
            table.add_column("Location", style="yellow")
            table.add_column("Loaded By", style="dim")
            for item in items:
                table.add_row(
                    item["name"],
                    item["config_summary"]["location"],
                    item["config_summary"].get("loaded_by", ""),
                )
            console.print(table)
            console.print()

    # Nested bundles (behaviors, providers)
    if categories["nested_bundles"]:
        items = []
        for bundle_info in sorted(
            categories["nested_bundles"], key=lambda x: x["name"]
        ):
            root = bundle_info.get("root", "")
            items.append(
                _bundle_item(
                    bundle_info["name"],
                    bundle_info["uri"],
                    active_bundle,
                    {"root": root},
                )
            )
        if fmt == "json":
            all_items.extend(items)
        elif compact:
            renderer.render(
                items, view="compact", category="bundle", section_title="nested bundles"
            )
        else:
            table = Table(
                title="Nested Bundles (behaviors, providers - part of a root bundle)",
                show_header=True,
                header_style="bold magenta",
            )
            table.add_column("Name", style="dim green")
            table.add_column("Root Bundle", style="dim cyan")
            table.add_column("Location", style="dim yellow")
            for item in items:
                table.add_row(
                    item["name"],
                    item["config_summary"].get("root", ""),
                    item["config_summary"]["location"],
                )
            console.print(table)
            console.print()

    if fmt == "json":
        renderer.render_json(all_items)
        return

    if active_bundle:
        console.print(f"[dim]Mode: Bundle ({active_bundle})[/dim]")
    else:
        console.print("[dim]Mode: No bundle active (default)[/dim]")

    console.print()
    console.print(
        "[dim]ℹ️  Root bundles (Built-in + Discovered) are checked by `amplifier update`.[/dim]"
    )
    console.print(
        "[dim]   Nested bundles are updated when their root bundle is updated.[/dim]"
    )


def _format_location(uri: str | None) -> str:
    """Format a bundle URI for display."""
    if not uri:
        return "unknown"

    if uri.startswith("file://"):
        path = uri[7:]
        # Shorten common prefixes
        home = str(__import__("pathlib").Path.home())
        if path.startswith(home):
            return "~" + path[len(home) :]
        return path
    return uri


def _extract_bundle_name_from_uri(uri: str) -> str:
    """Extract a display name from a bundle URI.

    Examples:
        git+https://github.com/microsoft/amplifier-bundle-modes@main -> modes
        git+https://github.com/org/my-bundle@main -> my-bundle
        file:///path/to/demo-app-bundle -> demo-app-bundle
    """
    # Handle file:// URIs
    if uri.startswith("file://"):
        path = uri[7:]
        return path.rstrip("/").split("/")[-1]

    # Handle git+ URIs: extract repo name, strip common prefixes
    if "github.com" in uri or "gitlab.com" in uri:
        # Extract repo name from URL
        # git+https://github.com/microsoft/amplifier-bundle-modes@main
        parts = uri.split("/")
        for i, part in enumerate(parts):
            if "github.com" in part or "gitlab.com" in part:
                if i + 2 < len(parts):
                    repo_name = parts[i + 2].split("@")[0].split("#")[0]
                    # Strip common prefixes
                    for prefix in ["amplifier-bundle-", "amplifier-", "bundle-"]:
                        if repo_name.startswith(prefix):
                            return repo_name[len(prefix) :]
                    return repo_name

    # Fallback: return last path segment
    return uri.split("/")[-1].split("@")[0].split("#")[0]


@bundle.command(name="show")
@click.argument("name", shell_complete=complete_bundle_names)
@view_flags
def bundle_show(name: str, compact: bool, detailed: bool, fmt: str):
    """Show details of a specific bundle.

    In detailed view (default), shows the full include chain — what bundles
    pull in NAME and through which path.  This is the primary way to
    understand why a bundle is present in your session.
    """
    registry = create_bundle_registry()

    try:
        loaded = asyncio.run(registry.load(name))
        # registry.load() returns Bundle | dict[str, Bundle]
        if isinstance(loaded, dict):
            raise ValueError(f"Expected single bundle, got dict for '{name}'")
        bundle_obj = loaded
    except FileNotFoundError:
        console.print(f"[red]Error:[/red] Bundle '{name}' not found")
        sys.exit(1)
    except Exception as exc:
        console.print(f"[red]Error:[/red] Failed to load bundle: {escape_markup(exc)}")
        sys.exit(1)

    view = resolve_view(
        ("bundle", "show"), compact_flag=compact, detailed_flag=detailed
    )

    # Build include chains from the registry's disk graph.
    try:
        from amplifier_foundation.configurator._inspector import walk_include_chains

        registry_dict = dict(registry._registry)
        include_chains = walk_include_chains(name, registry_dict)
    except Exception:
        include_chains = []

    app_settings = AppSettings()
    active_bundle = app_settings.get_active_bundle()
    mount_plan = bundle_obj.to_mount_plan()

    # Build a bundle item for JSON and compact views
    bundle_item: dict[str, Any] = {
        "name": bundle_obj.name,
        "enabled": True,  # bundles are available/loadable — active-ness shown via active: yes/no
        "source_uri": bundle_obj.uri if hasattr(bundle_obj, "uri") else None,
        "include_paths": [
            [
                {
                    "bundle": s.bundle,
                    "version": s.version,
                    "uri": s.uri,
                    "is_root": getattr(s, "is_root", False),
                }
                for s in path
            ]
            for path in include_chains
        ],
        "config_summary": {
            "version": getattr(bundle_obj, "version", None),
            "description": getattr(bundle_obj, "description", None),
            "location": str(getattr(bundle_obj, "base_path", "")),
            "providers": len(mount_plan.get("providers", [])),
            "tools": len(mount_plan.get("tools", [])),
            "hooks": len(mount_plan.get("hooks", [])),
            "agents": len(mount_plan.get("agents", {})),
        },
    }

    if fmt == "json":
        renderer = ItemRenderer(console)
        renderer.render_json(bundle_item)
        return

    if view == "compact":
        # Compact: single line with active status
        renderer = ItemRenderer(console)
        renderer.render_one(bundle_item, view="compact")
        return

    # Detailed / regular view: full bundle info + include chains
    _render_bundle_show_text(
        bundle_obj, include_chains, active_bundle, mount_plan, view
    )


def _render_bundle_show_text(
    bundle_obj: Any,
    include_chains: list[list[Any]],
    active_bundle: str | None,
    mount_plan: dict[str, Any],
    view: str,
) -> None:
    """Render bundle show in text mode (regular or detailed)."""
    indent = "  "
    console.print()
    console.print(f"[bold]{escape_markup(bundle_obj.name)}[/bold]")

    version = getattr(bundle_obj, "version", None)
    if version:
        console.print(f"{indent}version: {escape_markup(str(version))}")

    description = getattr(bundle_obj, "description", None)
    if description:
        console.print(f"{indent}description: {escape_markup(str(description))}")

    uri = getattr(bundle_obj, "uri", None)
    if uri:
        console.print(f"{indent}source: {escape_markup(str(uri))}")

    location = getattr(bundle_obj, "base_path", None)
    if location:
        console.print(f"[dim]{indent}location: {escape_markup(str(location))}[/dim]")

    # Included_by chains — primary acceptance test output
    if include_chains:
        # Root-bundle marker: prefix the chain-start node with "*" when it is a
        # topological root (IncludeStep.is_root=True).  This visually identifies
        # the user-explicit entry points into the composition (rustup-style).
        def _fmt_step(s: Any) -> str:
            name = s.bundle if hasattr(s, "bundle") else str(s)
            prefix = "*" if getattr(s, "is_root", False) else ""
            return f"{prefix}{escape_markup(name)}"

        if len(include_chains) == 1:
            path_str = " → ".join(_fmt_step(s) for s in include_chains[0])
            console.print(f"{indent}included_by:")
            console.print(f"{indent}  {path_str}")
        else:
            console.print(f"{indent}included_by:")
            for path in include_chains:
                path_str = " → ".join(_fmt_step(s) for s in path)
                console.print(f"{indent}  {path_str}")

    active = bundle_obj.name == active_bundle
    console.print(f"{indent}active: {'yes' if active else 'no'}")

    if view == "detailed":
        # Full mount plan details
        providers = mount_plan.get("providers", [])
        if providers:
            console.print(f"{indent}providers: ({len(providers)})")
            for p in providers:
                if isinstance(p, dict):
                    console.print(f"{indent}  • {p.get('module', 'unknown')}")
        else:
            console.print(f"{indent}providers: none")

        tools = mount_plan.get("tools", [])
        if tools:
            console.print(f"{indent}tools: ({len(tools)})")
            for t in tools:
                if isinstance(t, dict):
                    console.print(f"{indent}  • {t.get('module', 'unknown')}")
                else:
                    console.print(f"{indent}  • {t}")

        hooks = mount_plan.get("hooks", [])
        if hooks:
            console.print(f"{indent}hooks: ({len(hooks)})")
            for h in hooks:
                if isinstance(h, dict):
                    console.print(f"{indent}  • {h.get('module', 'unknown')}")
                else:
                    console.print(f"{indent}  • {h}")

        agents = mount_plan.get("agents", {})
        if agents:
            console.print(f"{indent}agents: ({len(agents)})")
            for agent_name in sorted(agents.keys()):
                console.print(f"{indent}  • {agent_name}")

        if bundle_obj.includes:
            console.print(f"{indent}includes: ({len(bundle_obj.includes)})")
            for inc in bundle_obj.includes:
                console.print(f"{indent}  • {inc}")

        # Session config
        if "session" in mount_plan:
            session = mount_plan["session"]
            console.print(f"{indent}session:")
            if "orchestrator" in session:
                orch = session["orchestrator"]
                mod = (
                    orch.get("module", "unknown")
                    if isinstance(orch, dict)
                    else str(orch)
                )
                console.print(f"{indent}  orchestrator: {mod}")
            if "context" in session:
                ctx = session["context"]
                mod = (
                    ctx.get("module", "unknown") if isinstance(ctx, dict) else str(ctx)
                )
                console.print(f"{indent}  context: {mod}")
    else:
        # Regular: just counts
        providers = mount_plan.get("providers", [])
        tools = mount_plan.get("tools", [])
        hooks = mount_plan.get("hooks", [])
        agents = mount_plan.get("agents", {})
        includes = getattr(bundle_obj, "includes", None) or []
        parts = []
        if providers:
            parts.append(f"{len(providers)} providers")
        if tools:
            parts.append(f"{len(tools)} tools")
        if hooks:
            parts.append(f"{len(hooks)} hooks")
        if agents:
            parts.append(f"{len(agents)} agents")
        if includes:
            parts.append(f"{len(includes)} includes")
        if parts:
            console.print(f"[dim]{indent}contents: {', '.join(parts)}[/dim]")

    console.print()


@bundle.command(name="use")
@click.argument("name", shell_complete=complete_bundle_names)
@click.option(
    "--local", "scope_flag", flag_value="local", help="Set locally (just you)"
)
@click.option(
    "--project", "scope_flag", flag_value="project", help="Set for project (team)"
)
@click.option(
    "--global", "scope_flag", flag_value="global", help="Set globally (all projects)"
)
def bundle_use(name: str, scope_flag: str | None):
    """Set a bundle as active."""
    app_settings = AppSettings()

    from ..lib.bundle_loader.discovery import (
        exclude_project_bundle_paths,
        is_uri_in_untrusted_project_bundles,
        resolve_bundle_in_path,
    )
    from ..runtime.config import _normalize_bundle_uri

    # Exclude working-folder `.amplifier/bundles/` from default discovery so a
    # cloned repo cannot shadow the user's global bundles or silently poison
    # `~/.amplifier/settings.yaml`.
    discovery = AppBundleDiscovery()
    if hasattr(discovery, "_search_paths") and isinstance(
        discovery._search_paths, list
    ):
        discovery._search_paths = exclude_project_bundle_paths(
            discovery._search_paths, app_settings=app_settings
        )

    uri = discovery.find(name)
    trusted_added = app_settings.get_added_bundles(trusted_only=True)
    registered_uri = trusted_added.get(name) if isinstance(trusted_added, dict) else None
    is_explicitly_trusted = (
        isinstance(registered_uri, str)
        and isinstance(uri, str)
        and _normalize_bundle_uri(registered_uri) == _normalize_bundle_uri(uri)
    )
    if (
        uri
        and not is_explicitly_trusted
        and is_uri_in_untrusted_project_bundles(uri, app_settings=app_settings)
    ):
        console.print(
            f"[red]Error:[/red] Bundle '{escape_markup(name)}' resolves to this "
            f"folder's untrusted directory ({escape_markup(uri)})."
        )
        console.print(
            "Folder bundles cannot be silently trusted. Inspect it first, then "
            "register it explicitly with:"
        )
        console.print(f"  [cyan]amplifier bundle add {escape_markup(uri)}[/cyan]")
        sys.exit(1)

    if not uri:
        folder_uri = resolve_bundle_in_path(Path.cwd() / ".amplifier" / "bundles", name)
        if folder_uri:
            console.print(
                f"[red]Error:[/red] Bundle '{escape_markup(name)}' was only found "
                f"inside this folder ({escape_markup(folder_uri)})."
            )
            console.print(
                "Folder bundles cannot be silently trusted. Inspect it first, then "
                "register it explicitly with:"
            )
            console.print(
                f"  [cyan]amplifier bundle add {escape_markup(folder_uri)}[/cyan]"
            )
            console.print(
                f"  [cyan]amplifier bundle use {escape_markup(name)}[/cyan]"
            )
            sys.exit(1)
        console.print(f"[red]Error:[/red] Bundle '{name}' not found")
        console.print("\nAvailable bundles:")
        for b in discovery.list_bundles():
            console.print(f"  • {b}")
        sys.exit(1)

    # Validate scope availability
    try:
        scope, was_fallback = get_effective_scope(
            cast(ScopeType, scope_flag) if scope_flag else None,
            app_settings,
            default_scope="global",
        )
        if was_fallback:
            console.print(
                "[yellow]Note:[/yellow] Running from home directory, using global scope (~/.amplifier/settings.yaml)"
            )
    except ScopeNotAvailableError as e:
        console.print(f"[red]Error:[/red] {escape_markup(e.message)}")
        sys.exit(1)

    # Set the bundle
    app_settings.set_active_bundle(name, scope=scope)

    if scope == "local":
        console.print(f"[green]✓ Using bundle '{name}' locally[/green]")
        console.print("  File: .amplifier/settings.local.yaml")
    elif scope == "project":
        console.print(f"[green]✓ Set bundle '{name}' as project default[/green]")
        console.print("  File: .amplifier/settings.yaml")
        console.print("  [yellow]Remember to commit .amplifier/settings.yaml[/yellow]")
    elif scope == "global":
        console.print(f"[green]✓ Set bundle '{name}' globally[/green]")
        console.print("  File: ~/.amplifier/settings.yaml")

    console.print(
        f"\n[dim]Tip: Use 'amplifier bundle clear' to revert to default ({DEFAULT_BUNDLE} bundle)[/dim]"
    )


@bundle.command(name="clear")
@click.option("--local", "scope_flag", flag_value="local", help="Clear local settings")
@click.option(
    "--project", "scope_flag", flag_value="project", help="Clear project settings"
)
@click.option(
    "--global", "scope_flag", flag_value="global", help="Clear global settings"
)
@click.option("--all", "clear_all", is_flag=True, help="Clear settings from all scopes")
def bundle_clear(scope_flag: str | None, clear_all: bool):
    """Clear bundle settings (reverts to default anchors-amp-dev bundle).

    Without scope flags, auto-detects and clears from wherever settings are found.
    Use --all to clear from all scopes.
    """
    app_settings = AppSettings()

    if clear_all:
        bundle_cleared: list[str] = []
        scopes: list[tuple[ScopeType, str]] = [
            ("local", "local"),
            ("project", "project"),
            ("global", "global"),
        ]
        for scope, name in scopes:
            if app_settings.is_scope_available(scope):
                if _remove_bundle_from_settings(app_settings, scope):
                    bundle_cleared.append(name)

        if bundle_cleared:
            console.print(
                f"[green]✓ Cleared bundle settings from: {', '.join(bundle_cleared)}[/green]"
            )
        else:
            console.print("[yellow]No bundle settings found to clear[/yellow]")

        console.print(f"[green]Now using default: {DEFAULT_BUNDLE} bundle[/green]")
        return

    if scope_flag is None:
        detected_scope = _find_bundle_scope(app_settings)
        if detected_scope is None:
            console.print("[yellow]No bundle settings found in any scope[/yellow]")
            console.print(f"[dim]Already using default: {DEFAULT_BUNDLE} bundle[/dim]")
            return
        scope = detected_scope
        console.print(f"[dim]Auto-detected settings in {scope} scope[/dim]")
    else:
        try:
            scope, was_fallback = get_effective_scope(
                cast(ScopeType, scope_flag),
                app_settings,
                default_scope="global",
            )
            if was_fallback:
                console.print(
                    "[yellow]Note:[/yellow] Running from home directory, using global scope"
                )
        except ScopeNotAvailableError as e:
            console.print(f"[red]Error:[/red] {escape_markup(e.message)}")
            sys.exit(1)

    bundle_removed = _remove_bundle_from_settings(app_settings, scope)

    if not bundle_removed:
        console.print(f"[yellow]No bundle setting in {scope} scope[/yellow]")
        return

    console.print(f"[green]✓ Cleared bundle from {scope} scope[/green]")

    remaining_bundle = app_settings.get_active_bundle()

    if remaining_bundle:
        console.print(
            f"[dim]Bundle '{remaining_bundle}' still active from another scope[/dim]"
        )
        console.print("[dim]Use --all to clear from all scopes[/dim]")
    else:
        console.print(f"[green]Now using default: {DEFAULT_BUNDLE} bundle[/green]")


@bundle.command(name="current")
def bundle_current():
    """Show the currently active bundle and configuration mode."""
    app_settings = AppSettings()

    active_bundle = app_settings.get_active_bundle()

    if active_bundle:
        source = _get_bundle_source_scope(app_settings)

        console.print(f"[bold green]Active bundle:[/bold green] {active_bundle}")
        console.print("[bold]Mode:[/bold] Bundle")
        console.print(f"[bold]Source:[/bold] {source}")

        discovery = AppBundleDiscovery()
        uri = discovery.find(active_bundle)
        if uri:
            console.print(f"[bold]Location:[/bold] {_format_location(uri)}")

        console.print(
            f"\n[dim]Use 'amplifier bundle clear' to revert to default ({DEFAULT_BUNDLE} bundle)[/dim]"
        )
    else:
        console.print("[bold]Mode:[/bold] Bundle (default)")
        console.print(f"[bold]Active bundle:[/bold] {DEFAULT_BUNDLE} (default)")
        console.print(
            "\n[dim]Use 'amplifier bundle use <name>' to switch to a different bundle[/dim]"
        )


def _find_bundle_scope(app_settings: AppSettings) -> ScopeType | None:
    """Find which scope has a bundle setting (for auto-clear).

    Returns the first scope where bundle.active is found.
    """
    scopes: list[ScopeType] = ["local", "project", "global"]
    for scope in scopes:
        if not app_settings.is_scope_available(scope):
            continue
        try:
            settings = app_settings._read_scope(scope)
            if settings and "bundle" in settings and settings["bundle"].get("active"):
                return scope
        except Exception:
            pass

    return None


def _get_bundle_source_scope(app_settings: AppSettings) -> str:
    """Determine which scope the effective active bundle comes from."""
    active = app_settings.get_active_bundle()
    # Check scopes in precedence order
    scope_labels: list[tuple[ScopeType, str]] = [
        ("local", ".amplifier/settings.local.yaml"),
        ("project", ".amplifier/settings.yaml"),
        ("global", "~/.amplifier/settings.yaml"),
    ]
    for scope, label in scope_labels:
        if not app_settings.is_scope_available(scope):
            continue
        try:
            settings = app_settings._read_scope(scope)
            if (
                settings
                and isinstance(settings.get("bundle"), dict)
                and settings["bundle"].get("active") == active
            ):
                return label
        except Exception:
            pass

    return "unknown"


@bundle.command(name="add")
@click.argument("uri")
@click.option(
    "--name",
    "-n",
    "name_override",
    help="Custom name for the bundle (default: from bundle metadata)",
)
@click.option(
    "--app",
    is_flag=True,
    help="Add as app bundle (automatically composed with all sessions)",
)
@click.option(
    "--local",
    "scope_flag",
    flag_value="local",
    help="Register globally and select for this folder (.amplifier/settings.local.yaml)",
)
@click.option(
    "--project",
    "scope_flag",
    flag_value="project",
    help="Register globally and select for this project (.amplifier/settings.yaml)",
)
@click.option(
    "--global",
    "scope_flag",
    flag_value="global",
    help="Register globally (~/.amplifier/settings.yaml)",
)
def bundle_add(
    uri: str,
    name_override: str | None,
    app: bool,
    scope_flag: str | None = None,
):
    """Add a behavior or root bundle.

    URI is the location of the bundle (git+https://, file://, etc.).
    The bundle name is automatically extracted from the bundle's metadata.
    Use --name to specify a custom alias instead.

    Use --app for a behavior that is automatically composed onto every session,
    regardless of the selected root bundle. Omit --app to register a selectable
    root, then activate it with `amplifier bundle use <name>`.

    Examples:

        \b
        # Add a behavior to the existing host
        amplifier bundle add git+https://github.com/org/my-bundle@main#subdirectory=behaviors/my-capability.yaml --app

        \b
        # Register a user-owned complete root under an alias
        amplifier bundle add git+https://github.com/org/my-host@main#subdirectory=bundle.md --name my-host
        amplifier bundle use my-host

    Anchors and anchors-amp-dev are built in; anchors-amp-dev is the default root.
    Neither needs to be added. Run `amplifier bundle use anchors` to select Anchors.
    When authoring a new root, use Anchors as its canonical base.
    """
    if app and scope_flag in ("local", "project"):
        raise click.UsageError(
            "App bundles (--app) apply to every session and must be added globally "
            "in ~/.amplifier/settings.yaml (omit --project/--local or pass --global)."
        )

    from amplifier_foundation import load_bundle

    from ..lib.bundle_loader.discovery import (
        AppBundleDiscovery,
        exclude_project_bundle_paths,
        is_uri_in_untrusted_project_bundles,
        resolve_bundle_in_path,
    )
    from ..runtime.config import _normalize_bundle_uri

    # Resolve bare names to canonical URIs before storing, excluding untrusted
    # working-folder `.amplifier/bundles/` so a cloned repo cannot shadow the
    # user's global bundles or silently poison `~/.amplifier/settings.yaml`.
    uri_prefixes = ("git+", "file://", "http://", "https://", "zip+")
    if not uri.startswith(uri_prefixes):
        lookup_settings = AppSettings()
        discovery = AppBundleDiscovery()
        if hasattr(discovery, "_search_paths") and isinstance(
            discovery._search_paths, list
        ):
            discovery._search_paths = exclude_project_bundle_paths(
                discovery._search_paths, app_settings=lookup_settings
            )
        resolved = discovery.find(uri)
        trusted_added = lookup_settings.get_added_bundles(trusted_only=True)
        registered_uri = (
            trusted_added.get(uri) if isinstance(trusted_added, dict) else None
        )
        is_explicitly_trusted = (
            isinstance(registered_uri, str)
            and isinstance(resolved, str)
            and _normalize_bundle_uri(registered_uri)
            == _normalize_bundle_uri(resolved)
        )
        if (
            resolved
            and not is_explicitly_trusted
            and is_uri_in_untrusted_project_bundles(
                resolved, app_settings=lookup_settings
            )
        ):
            console.print(
                f"[red]Error:[/red] Bundle '{escape_markup(uri)}' resolves to this "
                f"folder's untrusted directory ({escape_markup(resolved)})."
            )
            console.print(
                "To explicitly trust and register a folder bundle, inspect it first "
                "and pass its full URI:"
            )
            console.print(
                f"  [cyan]amplifier bundle add {escape_markup(resolved)}[/cyan]"
            )
            sys.exit(1)
        if not resolved:
            folder_uri = resolve_bundle_in_path(
                Path.cwd() / ".amplifier" / "bundles", uri
            )
            if folder_uri:
                console.print(
                    f"[red]Error:[/red] Bundle '{escape_markup(uri)}' was only found "
                    f"inside this folder ({escape_markup(folder_uri)})."
                )
                console.print(
                    "Folder bundles cannot be added by bare name. Inspect it first, "
                    "then pass its explicit URI:"
                )
                console.print(
                    f"  [cyan]amplifier bundle add {escape_markup(folder_uri)}[/cyan]"
                )
                sys.exit(1)
        if resolved:
            uri = resolved

    # Fetch and parse bundle to extract name from metadata
    console.print(f"[dim]Fetching bundle from {uri}...[/dim]")

    try:
        # Use load_bundle to resolve URI and load bundle metadata
        bundle = asyncio.run(load_bundle(uri, auto_include=False))
        bundle_name = bundle.name
        bundle_version = bundle.version

        if not bundle_name:
            console.print("[red]Error:[/red] Bundle has no name in its metadata")
            console.print("  Use --name to specify a name manually")
            sys.exit(1)

    except Exception as e:
        console.print(f"[red]Error:[/red] Failed to fetch bundle: {escape_markup(e)}")
        console.print("  Check the URI and try again")
        sys.exit(1)

    # Use override name if provided, otherwise use name from metadata
    name = name_override or bundle_name

    app_settings = AppSettings()

    if app:
        # Add as app bundle (always composed onto sessions)
        existing_app_bundles = app_settings.get_app_bundles(trusted_only=True)

        if uri in existing_app_bundles:
            console.print(
                "[yellow]Warning:[/yellow] Bundle already registered as app bundle"
            )
            console.print(f"  URI: {uri}")
            return

        # App bundles are composition sources, not selectable registrations.
        app_settings.add_app_bundle(uri)
        console.print(f"[green]✓ Added app bundle '{name}'[/green]")
        console.print(f"  URI: {uri}")
        if bundle_version:
            console.print(f"  Version: {bundle_version}")
        console.print(
            "\n[dim]App bundles are automatically composed with all sessions[/dim]"
        )
        console.print("[dim]Use 'amplifier bundle list' to see all bundles[/dim]")
    else:
        # Add to bundle.added in settings.yaml
        existing = app_settings.get_added_bundles(trusted_only=True)
        existing_alias = next(
            (
                existing_name
                for existing_name, existing_uri in existing.items()
                if existing_name != name and existing_uri == uri
            ),
            None,
        )
        if existing_alias:
            # Refusal, not a no-op: the requested alias was NOT created, so the
            # end state does not match what was asked for. Exit non-zero -- a
            # caller scripting `bundle add` must be able to tell "registered"
            # from "refused", and a silent exit 0 here reads as success.
            console.print(
                f"[red]Error:[/red] Bundle URI already registered as '{existing_alias}'"
            )
            console.print(f"  URI: {uri}")
            console.print(
                f"\n[dim]Use '{existing_alias}' to refer to it, or run "
                f"'amplifier bundle remove {existing_alias}' first to re-add "
                "it under a different name.[/dim]"
            )
            sys.exit(1)

        if name in existing:
            console.print(
                f"[yellow]Warning:[/yellow] Bundle '{name}' already registered"
            )
            console.print(f"  Current URI: {existing[name]}")
            console.print("\nUpdating to new URI...")

        app_settings.add_bundle(name, uri)
        console.print(f"[green]✓ Added bundle '{name}'[/green]")
        console.print(f"  URI: {uri}")
        if bundle_version:
            console.print(f"  Version: {bundle_version}")
        if name_override and name_override != bundle_name:
            console.print(f"  [dim](Bundle's canonical name: {bundle_name})[/dim]")
        if scope_flag in ("local", "project"):
            try:
                target_scope, was_fallback = get_effective_scope(
                    cast(ScopeType, scope_flag),
                    app_settings,
                    default_scope="global",
                )
            except ScopeNotAvailableError as e:
                console.print(f"[red]Error:[/red] {escape_markup(e.message)}")
                sys.exit(1)
            app_settings.set_active_bundle(name, scope=target_scope)
            target_file = (
                ".amplifier/settings.local.yaml"
                if target_scope == "local"
                else ".amplifier/settings.yaml"
                if target_scope == "project"
                else "~/.amplifier/settings.yaml"
            )
            console.print(
                f"[green]✓ Selected bundle '{name}' in {target_scope} settings ({target_file})[/green]"
            )
        else:
            console.print("\n[dim]Use 'amplifier bundle list' to see all bundles[/dim]")
            console.print(
                f"[dim]Use 'amplifier bundle use {name}' to activate this bundle[/dim]"
            )


@bundle.command(name="remove")
@click.argument("name", shell_complete=complete_removable_bundle_names)
@click.option(
    "--app",
    is_flag=True,
    help="Remove an app bundle by name or URI",
)
def bundle_remove(name: str, app: bool):
    """Remove a bundle from all registries.

    Removes the bundle from both the user registry and foundation registry.
    Does not delete cached files.
    Does not affect well-known bundles like 'foundation'.

    Use --app to remove an app bundle. The NAME argument can be either:
    - The bundle name (will search app bundles for matching URI)
    - The full URI of the app bundle

    Examples:

        \b
        amplifier bundle remove recipes

        \b
        # Remove app bundle by name
        amplifier bundle remove modes --app

        \b
        # Remove app bundle by URI
        amplifier bundle remove git+https://github.com/org/bundle@main --app
    """
    from ..lib.bundle_loader.discovery import WELL_KNOWN_BUNDLES

    app_settings = AppSettings()

    if app:
        # Remove app bundle
        app_bundles = app_settings.get_app_bundles(trusted_only=True)

        # Check if name is a URI directly in the list
        if name in app_bundles:
            app_settings.remove_app_bundle(name)
            console.print("[green]✓ Removed app bundle[/green]")
            console.print(f"  URI: {name}")
            return

        # Otherwise, search for a bundle with matching name in URI
        matching_uri = None
        for uri in app_bundles:
            if name in uri:
                matching_uri = uri
                break

        if matching_uri:
            app_settings.remove_app_bundle(matching_uri)
            console.print(f"[green]✓ Removed app bundle '{name}'[/green]")
            console.print(f"  URI: {matching_uri}")
        else:
            console.print(f"[yellow]App bundle '{name}' not found[/yellow]")
            if app_bundles:
                console.print("\nCurrently registered app bundles:")
                for uri in app_bundles:
                    console.print(f"  - {uri}")
            else:
                console.print("\nNo app bundles registered")
        return

    # Check if this is a well-known bundle
    if name in WELL_KNOWN_BUNDLES:
        console.print(f"[red]Error:[/red] Cannot remove well-known bundle '{name}'")
        console.print("  Well-known bundles are built into amplifier")
        sys.exit(1)

    # Remove from settings.yaml bundle.added
    settings_removed = app_settings.remove_added_bundle(name)

    # Also check if bundle exists in bundle.app and remove it
    # This fixes the issue where app bundles continue running after removal
    app_removed = False
    app_bundles = app_settings.get_app_bundles(trusted_only=True)

    # Search for all bundle URIs that match the name (exact match)
    matching_app_uris = []
    for uri in app_bundles:
        # Extract bundle name from URI and compare exactly
        bundle_name = _extract_bundle_name_from_uri(uri)
        if bundle_name == name:
            matching_app_uris.append(uri)

    # Remove all matching URIs
    if matching_app_uris:
        for uri in matching_app_uris:
            app_settings.remove_app_bundle(uri)
        app_removed = True

        # Warn if multiple bundles were found
        if len(matching_app_uris) > 1:
            console.print(
                f"[yellow]Note: Removed {len(matching_app_uris)} matching app bundles[/yellow]"
            )

    # Remove from foundation registry (foundation-layer cache)
    foundation_removed = False
    try:
        registry = create_bundle_registry()
        if registry.unregister(name):
            registry.save()
            foundation_removed = True
    except Exception as e:
        # Log but don't fail - settings removal is primary concern
        console.print(
            f"[yellow]Warning:[/yellow] Failed to remove from foundation registry: {e}"
        )

    if settings_removed or foundation_removed or app_removed:
        console.print(f"[green]✓ Removed bundle '{name}' from registry[/green]")

        # Show detailed removal information
        removal_locations = []
        if settings_removed:
            removal_locations.append("bundle.added")
        if app_removed:
            removal_locations.append("bundle.app")
        if foundation_removed:
            removal_locations.append("cache registry")

        if removal_locations:
            console.print(
                f"  [dim](Removed from: {', '.join(removal_locations)})[/dim]"
            )
    else:
        console.print(f"[yellow]Bundle '{name}' not found in any registry[/yellow]")
        console.print("\nUser-added bundles can be seen with 'amplifier bundle list'")


@bundle.command(name="update")
@click.argument("name", required=False, shell_complete=complete_bundle_names)
@click.option("--all", "update_all", is_flag=True, help="Update all discovered bundles")
@click.option(
    "--check", "check_only", is_flag=True, help="Only check for updates, don't apply"
)
@click.option(
    "--yes",
    "-y",
    "auto_confirm",
    is_flag=True,
    help="Auto-confirm update without prompting",
)
@click.option("--source", "specific_source", help="Update only a specific source URI")
def bundle_update(
    name: str | None,
    update_all: bool,
    check_only: bool,
    auto_confirm: bool,
    specific_source: str | None,
):
    """Check for and apply updates to bundle sources.

    By default, checks and updates the currently active bundle.
    Specify a bundle name to check a different bundle.
    Use --all to check/update all discovered bundles.

    The update process has two phases:
    1. Check status (no side effects) - shows what updates are available
    2. Refresh (side effects) - downloads updates from remote sources

    Examples:

        amplifier bundle update              # Check and update active bundle
        amplifier bundle update --check      # Only check, don't update
        amplifier bundle update foundation   # Check specific bundle
        amplifier bundle update -y           # Update without prompting
        amplifier bundle update --all        # Check and update all bundles
        amplifier bundle update --all --check # Check all bundles without updating
    """
    if update_all:
        asyncio.run(_bundle_update_all_async(check_only, auto_confirm))
    else:
        asyncio.run(
            _bundle_update_async(name, check_only, auto_confirm, specific_source)
        )


async def _augment_with_transitive(
    status: "BundleStatus",
    bundle_name: str,
    bundle_obj,
    registry,
) -> dict[str, str]:
    """Fold ``includes:``-only git sources into *status*, in place.

    ``check_bundle_status()`` deliberately does not collect included bundles
    (foundation ``updates/__init__.py:138-140``): it assumes every include is
    also registered as a first-class bundle and gets checked independently.
    For a bundle that only ever arrives through someone else's ``includes:``
    that assumption does not hold, and the source drops out of every check --
    while foundation's loader never refreshes a cached ``@<branch>`` source on
    its own (``sources/git.py:697-709``). Result: a permanently stale cache
    under a green "All sources are up to date."

    Returns:
        source_uri -> including bundle name, for annotating the display.
        Empty when nothing transitive was found.
    """
    from amplifier_foundation.paths.resolution import get_amplifier_home

    from ..utils.include_graph import strip_uri_fragment
    from ..utils.include_graph import transitive_statuses_for

    seed_uri = getattr(bundle_obj, "_source_uri", None) or registry.find(bundle_name)
    if not seed_uri:
        return {}

    known = {strip_uri_fragment(s.source_uri) for s in status.sources}
    known.add(strip_uri_fragment(seed_uri))

    try:
        entries = await transitive_statuses_for(
            {bundle_name: seed_uri},
            registry=registry,
            cache_dir=get_amplifier_home() / "cache",
            known_uris=known,
        )
    except Exception:
        return {}  # A failed walk must not take the whole check down with it

    annotations: dict[str, str] = {}
    for entry in entries.values():
        status.sources.append(entry.status)
        annotations[entry.status.source_uri] = entry.parent
    return annotations


async def _refresh_transitive(
    annotations: dict[str, str], status: "BundleStatus"
) -> list[str]:
    """Re-clone every transitive source that actually has an update.

    ``update_bundle()`` re-derives its own work list from the bundle object,
    so it never sees the rows appended by ``_augment_with_transitive``.
    Refresh them with the same ``GitSourceHandler.update()`` a direct refresh
    bottoms out in. A pinned ref never lands here: ``get_status()`` already
    reports ``has_update=False`` for it.
    """
    from amplifier_foundation.paths.resolution import get_amplifier_home

    from ..utils.include_graph import refresh_transitive_source

    if not annotations:
        return []

    cache_dir = get_amplifier_home() / "cache"
    refreshed: list[str] = []
    for source in status.sources:
        if source.source_uri not in annotations or source.has_update is not True:
            continue
        await refresh_transitive_source(source.source_uri, cache_dir=cache_dir)
        refreshed.append(source.source_uri)
    return refreshed


async def _bundle_update_async(
    name: str | None, check_only: bool, auto_confirm: bool, specific_source: str | None
) -> None:
    """Async implementation of bundle update command."""
    from amplifier_foundation import check_bundle_status
    from amplifier_foundation import update_bundle

    app_settings = AppSettings()
    registry = create_bundle_registry()

    # Determine which bundle to check
    if name:
        bundle_name = name
    else:
        # Use active bundle
        bundle_name = app_settings.get_active_bundle()

        if not bundle_name:
            console.print("[yellow]No active bundle.[/yellow]")
            console.print("\nEither specify a bundle name or set an active bundle:")
            console.print("  amplifier bundle update <name>")
            console.print("  amplifier bundle use <name>")
            sys.exit(1)

    # Load the bundle
    console.print(f"[bold]Checking bundle:[/bold] {bundle_name}")
    try:
        loaded = await registry.load(bundle_name)
        if isinstance(loaded, dict):
            console.print(
                f"[red]Error:[/red] Expected single bundle, got dict for '{bundle_name}'"
            )
            sys.exit(1)
        bundle_obj = loaded
    except FileNotFoundError:
        console.print(f"[red]Error:[/red] Bundle '{bundle_name}' not found")
        sys.exit(1)
    except Exception as exc:
        console.print(f"[red]Error:[/red] Failed to load bundle: {escape_markup(exc)}")
        sys.exit(1)

    # Check status
    console.print("\n[dim]Checking for updates...[/dim]")
    status: BundleStatus = await check_bundle_status(bundle_obj)
    transitive = await _augment_with_transitive(
        status, bundle_name, bundle_obj, registry
    )

    # Display status table
    _display_bundle_status(status, transitive)

    # Summary
    console.print(f"\n{status.summary}")

    if not status.has_updates:
        console.print("\n[green]All sources are up to date.[/green]")
        return

    if check_only:
        console.print("\n[dim](--check flag: skipping refresh)[/dim]")
        return

    # Confirm update
    if not auto_confirm:
        update_count = len(status.updateable_sources)
        if specific_source:
            console.print(
                f"\n[yellow]Update specific source:[/yellow] {specific_source}"
            )
        else:
            console.print(
                f"\n[yellow]Ready to update {update_count} source(s)[/yellow]"
            )

        confirm = click.confirm("Proceed with update?", default=True)
        if not confirm:
            console.print("[dim]Update cancelled.[/dim]")
            return

    # Perform refresh
    console.print("\n[bold]Refreshing sources...[/bold]")
    try:
        if specific_source:
            await update_bundle(bundle_obj, selective=[specific_source])
            console.print(f"[green]✓ Updated:[/green] {specific_source}")
        else:
            await update_bundle(bundle_obj)
            refreshed = await _refresh_transitive(transitive, status)
            for uri in refreshed:
                console.print(f"[green]✓ Updated (transitive):[/green] {uri}")
            console.print(
                f"[green]✓ Updated {len(status.updateable_sources)} source(s)[/green]"
            )
    except Exception as exc:
        console.print(f"[red]Error during update:[/red] {escape_markup(exc)}")
        sys.exit(1)

    console.print("\n[green]Bundle update complete![/green]")


async def _bundle_update_all_async(check_only: bool, auto_confirm: bool) -> None:
    """Check and update all discovered bundles."""
    from amplifier_foundation import check_bundle_status
    from amplifier_foundation import update_bundle

    discovery = AppBundleDiscovery()
    registry = create_bundle_registry()

    # Get all bundles
    bundle_names = discovery.list_bundles()

    if not bundle_names:
        console.print("[yellow]No bundles found.[/yellow]")
        return

    console.print("Checking for updates...")
    console.print("  Checking bundles...")

    # Track results
    results: dict[str, BundleStatus] = {}
    errors: dict[str, str] = {}
    bundles_with_updates: list[str] = []
    transitive_by_bundle: dict[str, dict[str, str]] = {}

    # Check each bundle
    for bundle_name in bundle_names:
        try:
            loaded = await registry.load(bundle_name)
            if isinstance(loaded, dict):
                errors[bundle_name] = "Expected single bundle, got dict"
                continue
            bundle_obj = loaded

            status: BundleStatus = await check_bundle_status(bundle_obj)
            transitive_by_bundle[bundle_name] = await _augment_with_transitive(
                status, bundle_name, bundle_obj, registry
            )
            results[bundle_name] = status

            if status.has_updates:
                bundles_with_updates.append(bundle_name)

        except FileNotFoundError:
            errors[bundle_name] = "Bundle not found"
        except Exception as exc:
            errors[bundle_name] = str(exc)

    # Display sources table for each bundle (matching amplifier update style)
    for bundle_name in sorted(bundle_names):
        if bundle_name in results:
            status = results[bundle_name]
            if status.sources:
                table = Table(
                    title=f"Bundle: {bundle_name}",
                    show_header=True,
                    header_style="bold cyan",
                )
                table.add_column("Source", style="green")
                table.add_column("Cached", style="dim", justify="right")
                table.add_column("Remote", style="dim", justify="right")
                table.add_column("", width=1, justify="center")

                for source in sorted(status.sources, key=lambda x: x.source_uri):
                    # Extract module name from source URI for cleaner display
                    source_name = source.source_uri
                    if "/" in source_name:
                        # Get last path component, strip common prefixes
                        source_name = source_name.split("/")[-1]
                        if source_name.startswith("amplifier-module-"):
                            source_name = source_name[17:]  # Remove "amplifier-module-"
                        elif "@" in source_name:
                            source_name = source_name.split("@")[0]

                    status_symbol = create_status_symbol(
                        source.cached_commit, source.remote_commit
                    )

                    table.add_row(
                        source_name,
                        create_sha_text(source.cached_commit),
                        create_sha_text(source.remote_commit),
                        status_symbol,
                    )

                console.print()
                console.print(table)

        elif bundle_name in errors:
            console.print()
            console.print(f"[red]Bundle: {bundle_name}[/red]")
            console.print(f"  [red]Error:[/red] {escape_markup(errors[bundle_name])}")

    console.print()
    print_legend()

    # Show errors if any
    if errors:
        console.print()
        for name, error in errors.items():
            console.print(f"[red]Error checking {name}:[/red] {escape_markup(error)}")

    # Summary
    total_updates = len(bundles_with_updates)
    if total_updates == 0:
        console.print("[green]✓ All bundles up to date[/green]")
        return

    if check_only:
        console.print()
        console.print(
            f"[yellow]{total_updates} bundle(s) have updates available[/yellow]"
        )
        console.print("Run [cyan]amplifier bundle update --all[/cyan] to install")
        return

    # Show what will be updated
    console.print()
    console.print("Run amplifier bundle update --all to install")
    console.print()
    for name in bundles_with_updates:
        status = results[name]
        console.print(f"  • Update {name} ({len(status.updateable_sources)} source(s))")

    # Confirm update
    console.print()
    if not auto_confirm:
        confirm = click.confirm("Proceed with update?", default=True)
        if not confirm:
            console.print("[dim]Update cancelled.[/dim]")
            return

    # Perform updates
    console.print()
    console.print("Updating...")
    console.print()

    updated_count = 0
    update_errors: dict[str, str] = {}

    for bundle_name in bundles_with_updates:
        try:
            loaded = await registry.load(bundle_name)
            if isinstance(loaded, dict):
                update_errors[bundle_name] = "Expected single bundle, got dict"
                continue
            bundle_obj = loaded

            await update_bundle(bundle_obj)
            await _refresh_transitive(
                transitive_by_bundle.get(bundle_name, {}), results[bundle_name]
            )
            updated_count += 1
            console.print(f"[green]✓[/green] {bundle_name}")
        except Exception as exc:
            update_errors[bundle_name] = str(exc)
            console.print(f"[red]✗[/red] {bundle_name}: {escape_markup(exc)}")

    # Final summary
    console.print()
    if update_errors:
        console.print(
            f"[yellow]✓ Update complete ({updated_count} updated, {len(update_errors)} failed)[/yellow]"
        )
    else:
        console.print("[green]✓ Update complete[/green]")
        for name in bundles_with_updates:
            console.print(f"  [green]✓[/green] {name}")


def _display_bundle_status(
    status: BundleStatus, transitive: dict[str, str] | None = None
) -> None:
    """Display bundle status in a formatted table.

    *transitive* maps a source URI to the bundle whose ``includes:`` reaches
    it. Those rows are annotated rather than shown bare: a source with no
    registry entry of its own, printed unlabelled, reads as something the
    user added and forgot.
    """
    if not status.sources:
        console.print("[dim]No sources to check.[/dim]")
        return

    table = Table(
        title=f"Bundle Sources: {status.bundle_name}",
        show_header=True,
        header_style="bold cyan",
    )
    table.add_column("Source", style="dim", no_wrap=False, max_width=60)
    table.add_column("Status", justify="center")
    table.add_column("Details", style="dim")

    for source in status.sources:
        # Truncate long URIs
        included_by = (transitive or {}).get(source.source_uri)
        uri = source.source_uri
        if len(uri) > 57:
            uri = uri[:54] + "..."
        # The attribution goes in Details, not in front of the URI: this
        # column is already narrow enough that Rich ellipsizes it, and a
        # prefix here just pushes the URI onto a second line where it is
        # harder to read, not easier.

        # Status indicator
        if source.has_update:
            status_text = Text("🔄 Update", style="yellow")
        elif source.has_update is False:
            status_text = Text("✅ Current", style="green")
        else:
            status_text = Text("❓ Unknown", style="dim")

        # Details
        details_parts = []
        if included_by:
            details_parts.append(f"via {included_by}")
        if source.cached_commit and source.remote_commit:
            local_short = source.cached_commit[:7]
            remote_short = source.remote_commit[:7]
            if source.has_update:
                details_parts.append(f"{local_short} → {remote_short}")
        elif source.is_pinned:
            details_parts.append("pinned")
        elif source.error:
            details_parts.append(f"error: {source.error[:30]}")

        if not details_parts:
            details_parts.append(source.summary[:40])
        details = " ".join(details_parts)

        table.add_row(uri, status_text, details)

    console.print(table)


__all__ = ["bundle"]
