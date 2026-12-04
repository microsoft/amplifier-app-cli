"""Module management commands for the Amplifier CLI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from typing import Literal
from typing import cast

import click
from rich.panel import Panel
from rich.table import Table

from ..console import console
from ..module_manager import ModuleManager
from ..paths import ScopeNotAvailableError
from ..ui.item_renderer import ItemRenderer
from ..ui.view_policy import resolve_view
from ..ui.view_policy import view_flags
from ..utils.error_format import escape_markup
from ..paths import ScopeType
from ..paths import create_config_manager
from ..paths import create_foundation_resolver
from ..paths import get_effective_scope


@click.group(invoke_without_command=True)
@click.pass_context
def module(ctx: click.Context):
    """Manage Amplifier modules."""
    if ctx.invoked_subcommand is None:
        click.echo("\n" + ctx.get_help())
        ctx.exit()


@module.command("list")
@click.option(
    "--type",
    "-t",
    type=click.Choice(
        ["all", "orchestrator", "provider", "tool", "agent", "context", "hook"]
    ),
    default="all",
    help="Module type to list",
)
@view_flags
def list_modules(type: str, compact: bool, detailed: bool, fmt: str):
    """List installed modules."""
    from amplifier_core.loader import ModuleLoader

    loader = ModuleLoader()
    modules_info = asyncio.run(loader.discover())
    resolver = create_foundation_resolver()
    renderer = ItemRenderer(console)

    # Collect installed and cached modules separately (for rich table path)
    installed_items: list[dict[str, Any]] = []
    for module_info in modules_info:
        if type != "all" and type != module_info.type:
            continue

        try:
            source_obj, origin = resolver.resolve_with_layer(module_info.id)
            source_str = str(source_obj)
        except Exception:
            source_str = "unknown"
            origin = "unknown"

        installed_items.append(
            {
                "name": module_info.id,
                "enabled": True,
                "module_id": module_info.id,
                "source_uri": source_str if source_str != "unknown" else None,
                "behaviors": [origin] if origin and origin != "unknown" else [],
                "config_summary": {
                    "type": module_info.type,
                    "description": module_info.description,
                    "source": source_str,
                    "origin": origin,
                },
            }
        )

    local_override_names = _get_local_override_names()
    cached_modules = [
        m for m in _get_cached_modules(type) if m["id"] not in local_override_names
    ]
    cached_items: list[dict[str, Any]] = []
    for mod in cached_modules:
        cached_items.append(
            {
                "name": mod["id"],
                "enabled": True,
                "module_id": mod["id"],
                "source_uri": None,
                "behaviors": ["cached"],
                "config_summary": {
                    "type": mod["type"],
                    "ref": mod["ref"],
                    "sha": mod["sha"],
                    "mutable": "yes" if mod["is_mutable"] else "no",
                },
            }
        )

    all_items = installed_items + cached_items
    if not all_items:
        console.print("[dim]No installed modules found[/dim]")
        return

    if fmt == "json":
        renderer.render_json(all_items)
        return

    if compact:
        renderer.render(
            all_items, view="compact", category="module", section_title="modules"
        )
        if cached_items:
            console.print(
                "[dim]Note: Cached modules are downloaded on-demand when used.[/dim]"
            )
            console.print(
                "[dim]Use 'amplifier module update' to update cached modules.[/dim]"
            )
        return

    # Restored Rich Tables (default and --detailed)
    if installed_items:
        table = Table(
            title="Installed Modules (via entry points)",
            show_header=True,
            header_style="bold cyan",
        )
        table.add_column("Name", style="green")
        table.add_column("Type", style="yellow")
        table.add_column("Source", style="magenta")
        table.add_column("Origin", style="cyan")
        table.add_column("Description")

        for item in installed_items:
            cs = item["config_summary"]
            source_str = cs.get("source", "unknown")
            if len(source_str) > 40:
                source_str = source_str[:37] + "..."
            origin = cs.get("origin", "unknown")
            table.add_row(
                item["name"],
                cs.get("type", ""),
                source_str,
                origin,
                cs.get("description", ""),
            )
        console.print(table)
    else:
        console.print("[dim]No installed modules found[/dim]")

    if cached_items:
        console.print()
        table = Table(
            title="Cached Modules (downloaded from git)",
            show_header=True,
            header_style="bold magenta",
        )
        table.add_column("Name", style="green")
        table.add_column("Type", style="yellow")
        table.add_column("Ref", style="cyan")
        table.add_column("SHA", style="dim")
        table.add_column("Mutable", style="magenta")

        for item in cached_items:
            cs = item["config_summary"]
            table.add_row(
                item["name"],
                cs.get("type", ""),
                cs.get("ref", ""),
                cs.get("sha", ""),
                cs.get("mutable", ""),
            )
        console.print(table)
        console.print()
        console.print(
            "[dim]Note: Cached modules are downloaded on-demand when used.[/dim]"
        )
        console.print(
            "[dim]Use 'amplifier module update' to update cached modules.[/dim]"
        )


@module.command("show")
@click.argument("module_name")
@view_flags
def module_show(module_name: str, compact: bool, detailed: bool, fmt: str):
    """Show detailed information about a module."""
    from amplifier_core.loader import ModuleLoader

    loader = ModuleLoader()
    modules_info = asyncio.run(loader.discover())
    found_module = next((m for m in modules_info if m.id == module_name), None)

    if not found_module:
        console.print(
            f"[red]Module '{module_name}' not found in bundle or installed modules[/red]"
        )
        return

    view = resolve_view(
        ("module", "show"), compact_flag=compact, detailed_flag=detailed
    )
    renderer = ItemRenderer(console)

    try:
        resolver = create_foundation_resolver()
        source_obj, origin = resolver.resolve_with_layer(found_module.id)
        source_str = str(source_obj)
    except Exception:
        source_str = "unknown"
        origin = "unknown"

    item = {
        "name": found_module.id,
        "enabled": True,
        "module_id": found_module.id,
        "source_uri": source_str if source_str != "unknown" else None,
        "behaviors": [origin] if origin and origin != "unknown" else [],
        "config_summary": {
            "type": found_module.type,
            "description": found_module.description,
            "mount_point": str(getattr(found_module, "mount_point", "")),
            "version": str(getattr(found_module, "version", "")),
            "origin": "installed (entry point)",
        },
    }

    if fmt == "json":
        renderer.render_json(item)
        return

    renderer.render_one(item, view=view)


@module.command("add")
@click.argument("module_id")
@click.option("--source", "-s", help="Source URI (git+https://... or file path)")
@click.option("--local", "scope_flag", flag_value="local", hidden=True)
@click.option("--project", "scope_flag", flag_value="project", hidden=True)
@click.option(
    "--global", "scope_flag", flag_value="global", help="Add globally (all projects)"
)
def module_add(module_id: str, source: str | None, scope_flag: str | None):
    """Add a module override to settings.

    MODULE_ID should follow naming convention: provider-*, tool-*, hooks-*, etc.
    Use --source to specify where to load the module from.
    """
    # Infer module type from ID prefix
    module_type: (
        Literal["tool", "hook", "agent", "provider", "orchestrator", "context"] | None
    ) = None
    if module_id.startswith("tool-"):
        module_type = "tool"
    elif module_id.startswith("hooks-"):
        module_type = "hook"
    elif module_id.startswith("agent-"):
        module_type = "agent"
    elif module_id.startswith("provider-"):
        module_type = "provider"
    elif module_id.startswith("loop-"):
        module_type = "orchestrator"
    elif module_id.startswith("context-"):
        module_type = "context"
    else:
        console.print("[red]Error:[/red] Module ID must start with a known prefix")
        console.print("\nSupported prefixes:")
        console.print(
            "  provider-*     (LLM providers: provider-anthropic, provider-openai)"
        )
        console.print("  tool-*         (Tools: tool-filesystem, tool-bash)")
        console.print("  hooks-*        (Hooks: hooks-logging, hooks-approval)")
        console.print("  agent-*        (Agent configs: agent-custom)")
        console.print("  loop-*         (Orchestrators: loop-basic, loop-streaming)")
        console.print(
            "  context-*      (Context managers: context-simple, context-persistent)"
        )
        console.print("\nExamples:")
        console.print(
            "  amplifier module add provider-anthropic --source git+https://github.com/org/repo@main"
        )
        console.print("  amplifier module add tool-jupyter")
        return

    if scope_flag in ("local", "project"):
        raise click.UsageError(
            "Modules can only be added globally in ~/.amplifier/settings.yaml "
            "(omit --project/--local or pass --global)."
        )

    config_manager = create_config_manager()

    # Validate scope availability
    try:
        scope, was_fallback = get_effective_scope(
            cast(ScopeType, scope_flag) if scope_flag else None,
            config_manager,
            default_scope="global",
        )
        if was_fallback:
            console.print(
                "[yellow]Note:[/yellow] Running from home directory, using global scope (~/.amplifier/settings.yaml)"
            )
    except ScopeNotAvailableError as e:
        console.print(f"[red]Error:[/red] {escape_markup(e.message)}")
        return

    module_mgr = ModuleManager(config_manager)
    result = module_mgr.add_module(module_id, module_type, scope, source=source)  # type: ignore[arg-type]

    console.print(f"[green]✓ Added {module_id}[/green]")

    # Download the module if it's a git source
    if source and source.startswith("git+"):
        from amplifier_app_cli.lib.sources_compat import GitSource

        console.print("  Downloading module...", end="")
        try:
            git_source = GitSource.from_uri(source)
            git_source.resolve()  # Downloads to cache
            console.print(" [green]✓[/green]")
        except Exception as e:
            console.print(" [yellow]⚠[/yellow]")
            console.print(
                f"  [yellow]Warning: Could not download module: {escape_markup(str(e))}[/yellow]"
            )
            console.print("  [dim]Module will be downloaded on first use.[/dim]")
    console.print(f"  Type: {module_type}")
    console.print(f"  Scope: {scope}")
    if source:
        console.print(f"  Source: {source}")
    console.print(f"  File: {result.file}")


@module.command("remove")
@click.argument("module_id")
@click.option("--local", "scope_flag", flag_value="local", help="Remove from local")
@click.option(
    "--project", "scope_flag", flag_value="project", help="Remove from project"
)
@click.option("--global", "scope_flag", flag_value="global", help="Remove from global")
def module_remove(module_id: str, scope_flag: str | None):
    """Remove a module override from settings."""
    config_manager = create_config_manager()

    # Validate scope availability
    try:
        scope, was_fallback = get_effective_scope(
            cast(ScopeType, scope_flag) if scope_flag else None,
            config_manager,
            default_scope="global",
        )
        if was_fallback:
            console.print(
                "[yellow]Note:[/yellow] Running from home directory, using global scope (~/.amplifier/settings.yaml)"
            )
    except ScopeNotAvailableError as e:
        console.print(f"[red]Error:[/red] {escape_markup(e.message)}")
        return

    module_mgr = ModuleManager(config_manager)
    module_mgr.remove_module(module_id, scope)  # type: ignore[arg-type]

    console.print(f"[green]✓ Removed {module_id} from {scope}[/green]")


@module.command("current")
def module_current():
    """Display modules configured in settings overrides."""
    config_manager = create_config_manager()
    module_mgr = ModuleManager(config_manager)
    modules = module_mgr.get_current_modules()

    if not modules:
        console.print("[yellow]No modules configured in settings[/yellow]")
        console.print("\nAdd modules with:")
        console.print("  [cyan]amplifier module add <module-id>[/cyan]")
        return

    table = Table(title="Currently Configured Modules (from settings)")
    table.add_column("Module", style="green")
    table.add_column("Type", style="yellow")
    table.add_column("Source", style="cyan")

    for mod in modules:
        table.add_row(mod.module_id, mod.module_type, mod.source)

    console.print(table)
    console.print("\n[dim]Note: This shows modules added via settings.[/dim]")
    console.print("[dim]For all installed modules, use: amplifier module list[/dim]")


def _get_bundle_modules(bundle_name: str) -> list[dict[str, Any]]:
    """Return module metadata for a bundle.

    Note: Bundle module discovery is now handled by the bundle loader.
    Use 'amplifier bundle info' to see modules provided by a bundle.
    """
    # Bundle modules are discovered via bundle loader, not here
    return []


def _get_local_override_names() -> set[str]:
    """Get names of modules that have local source overrides.

    These modules use FileSource and should take precedence over cached versions.
    """
    from amplifier_app_cli.lib.sources_compat import FileSource

    resolver = create_foundation_resolver()
    local_names: set[str] = set()

    # Check all cached modules to see which have local overrides
    from ..utils.module_cache import scan_cached_modules

    for module in scan_cached_modules():
        try:
            source, _layer = resolver.resolve_with_layer(module.module_id)
            if isinstance(source, FileSource):
                local_names.add(module.module_id)
        except Exception:
            pass

    return local_names


def _get_cached_modules(type_filter: str = "all") -> list[dict[str, Any]]:
    """Return metadata for all cached modules.

    Uses centralized scan_cached_modules() utility and converts to dict format
    to match display layer expectations.
    """
    from ..utils.module_cache import scan_cached_modules

    modules = scan_cached_modules(type_filter)
    return [
        {
            "id": m.module_id,
            "type": m.module_type,
            "ref": m.ref,
            "sha": m.sha,
            "cached_at": m.cached_at,
            "is_mutable": m.is_mutable,
            "url": m.url,
        }
        for m in modules
    ]


@module.command("update")
@click.argument("module_id", required=False)
@click.option("--check-only", is_flag=True, help="Check for updates without installing")
@click.option(
    "--mutable-only",
    is_flag=True,
    help="Only update mutable refs (branches, not tags/SHAs)",
)
def module_update(module_id: str | None, check_only: bool, mutable_only: bool):
    """Update module cache.

    Clears cached git modules and re-downloads them immediately.
    Useful for updating modules pinned to branches (e.g., @main).

    Use --check-only to see available updates without installing.
    """
    from ..utils.display import show_modules_report
    from ..utils.module_cache import clear_module_cache
    from ..utils.module_cache import find_cached_module
    from ..utils.module_cache import get_cache_dir
    from ..utils.module_cache import update_module
    from ..utils.source_status import check_all_sources

    cache_dir = get_cache_dir()

    if not cache_dir.exists():
        console.print("[yellow]No module cache found[/yellow]")
        console.print("Modules will download on next use")
        return

    # Check-only mode: show status using shared display utilities
    if check_only:
        console.print("Checking for updates...")

        async def _check():
            import httpx

            async with httpx.AsyncClient(timeout=10.0) as client:
                return await check_all_sources(client=client, include_all_cached=True)

        report = asyncio.run(_check())
        show_modules_report(
            report.cached_git_sources, report.local_file_sources, check_only=True
        )
        return

    if module_id:
        # Update specific module - find it first to get URL and ref
        cached_module = find_cached_module(module_id)

        if not cached_module:
            console.print(f"[yellow]No cached module found for '{module_id}'[/yellow]")
            return

        # Check mutable-only flag
        if mutable_only and not cached_module.is_mutable:
            console.print(f"[dim]Skipping {module_id} - immutable ref (tag/SHA)[/dim]")
            return

        # Update: clear + immediate re-download
        console.print(f"Updating {module_id}@{cached_module.ref}...")
        try:
            asyncio.run(
                update_module(
                    url=cached_module.url,
                    ref=cached_module.ref,
                    progress_callback=lambda mid, status: console.print(
                        f"  {status}...", end="\r"
                    ),
                )
            )
            console.print(f"[green]✓ Updated {module_id}@{cached_module.ref}[/green]")
        except Exception as e:
            console.print(
                f"[red]✗ Failed to update {module_id}: {escape_markup(str(e))}[/red]"
            )
    else:
        # Update all modules - clear cache, modules will re-download on next use
        # For "all modules" case, we just clear (immediate re-download would take too long)
        cleared, skipped = clear_module_cache(mutable_only=mutable_only)

        console.print(f"[green]✓ Cleared {cleared} cached modules[/green]")
        if skipped > 0:
            console.print(f"[dim]Skipped {skipped} immutable refs (tags/SHAs)[/dim]")
        console.print("Modules will re-download on next use")


@module.command("validate")
@click.argument("module_path", type=click.Path(exists=True))
@click.option(
    "--type",
    "-t",
    "module_type",
    type=click.Choice(["provider", "tool", "hook", "orchestrator", "context"]),
    help="Module type (auto-detected from name if not specified)",
)
@click.option(
    "--output",
    "-o",
    "output_format",
    type=click.Choice(["human", "json"]),
    default="human",
    help="Output format",
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    default=False,
    help="Show additional details and actionable tips for failed checks",
)
@click.option(
    "--behavioral",
    "-b",
    is_flag=True,
    default=False,
    help="Run behavioral tests in addition to structural validation",
)
def module_validate(
    module_path: str,
    module_type: str | None,
    output_format: str,
    verbose: bool,
    behavioral: bool,
):
    """Validate a module against its contract.

    MODULE_PATH should be a path to a module directory.
    Module type is auto-detected from directory name (e.g., provider-*, tool-*, hooks-*).

    Use --behavioral to run pytest-based behavioral tests after structural validation.
    """
    asyncio.run(
        _module_validate_async(
            module_path, module_type, output_format, verbose, behavioral
        )
    )


async def _module_validate_async(
    module_path: str,
    module_type: str | None,
    output_format: str,
    verbose: bool,
    behavioral: bool,
):
    """Async implementation of module validate."""
    from amplifier_core.validation import ContextValidator
    from amplifier_core.validation import HookValidator
    from amplifier_core.validation import OrchestratorValidator
    from amplifier_core.validation import ProviderValidator
    from amplifier_core.validation import ToolValidator

    path = Path(module_path).resolve()

    # Auto-detect module type from directory name if not specified
    if module_type is None:
        module_type = _infer_module_type_for_validation(path.name)
        if module_type is None:
            console.print(
                "[red]Could not auto-detect module type from directory name.[/red]"
            )
            console.print(
                "Use --type flag to specify: provider, tool, hook, orchestrator, or context"
            )
            raise SystemExit(1)

    # Select validator
    validators = {
        "provider": ProviderValidator,
        "tool": ToolValidator,
        "hook": HookValidator,
        "orchestrator": OrchestratorValidator,
        "context": ContextValidator,
    }
    validator = validators[module_type]()

    # Run validation
    result = await validator.validate(path)

    # Output
    if output_format == "json":
        print(
            json.dumps(
                {
                    "module_type": result.module_type,
                    "module_path": result.module_path,
                    "passed": result.passed,
                    "checks": [
                        {
                            "name": c.name,
                            "passed": c.passed,
                            "message": c.message,
                            "severity": c.severity,
                        }
                        for c in result.checks
                    ],
                },
                indent=2,
            )
        )
    else:
        _display_validation_result(result, verbose=verbose)

    # Exit with error code if structural validation failed
    if not result.passed:
        raise SystemExit(1)

    # Run behavioral tests if requested
    if behavioral:
        behavioral_result = _run_behavioral_tests(str(path), module_type)
        if not behavioral_result:
            raise SystemExit(1)


def _run_behavioral_tests(module_path: str, module_type: str) -> bool:
    """Run pytest behavioral tests for a module.

    Args:
        module_path: Path to module directory
        module_type: Type of module (provider, tool, hook, orchestrator, context)

    Returns:
        True if tests passed, False otherwise
    """
    import subprocess

    console.print()
    console.print("[bold]Running behavioral tests...[/bold]")

    # Find the behavioral test file - look in amplifier-core package
    try:
        import amplifier_core

        core_path = Path(amplifier_core.__file__).parent
        test_file = core_path / "validation" / "behavioral" / f"test_{module_type}.py"

        if not test_file.exists():
            console.print(
                f"[yellow]No behavioral tests found for {module_type} modules[/yellow]"
            )
            return True  # Not a failure - tests just don't exist yet

    except ImportError:
        console.print(
            "[red]amplifier-core not installed - cannot run behavioral tests[/red]"
        )
        return False

    # Run pytest with the module path
    cmd = [
        "pytest",
        str(test_file),
        f"--module-path={module_path}",
        "-v",
        "--tb=short",
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode == 0:
        console.print("[green]✓ Behavioral tests passed[/green]")
        if result.stdout:
            console.print(result.stdout)
        return True

    console.print("[red]✗ Behavioral tests failed[/red]")
    if result.stdout:
        console.print(result.stdout)
    if result.stderr:
        console.print(f"[red]{escape_markup(result.stderr)}[/red]")
    return False


def _infer_module_type_for_validation(name: str) -> str | None:
    """Infer module type from directory/module name for validation."""
    prefixes = {
        "provider-": "provider",
        "tool-": "tool",
        "hooks-": "hook",
        "loop-": "orchestrator",
        "context-": "context",
    }
    for prefix, mod_type in prefixes.items():
        if prefix in name:
            return mod_type
    return None


def _display_validation_result(result, verbose: bool = False):
    """Display validation result with Rich formatting.

    Args:
        result: ValidationResult from the validator
        verbose: If True, show actionable tips for failed checks
    """
    # Summary header
    status_color = "green" if result.passed else "red"
    console.print(
        Panel(
            f"[{status_color}]{result.summary()}[/{status_color}]",
            title=f"Validation: {result.module_type}",
            subtitle=result.module_path,
        )
    )

    # Detailed checks table
    table = Table(show_header=True, header_style="bold")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Message")

    for check in result.checks:
        if check.passed:
            status = "[green]PASS[/green]"
        elif check.severity == "warning":
            status = "[yellow]WARN[/yellow]"
        else:
            status = "[red]FAIL[/red]"
        table.add_row(check.name, status, check.message)

    console.print(table)

    # Verbose mode: show actionable tips for failed checks
    if verbose and not result.passed:
        console.print()
        console.print("[dim]─── Actionable Tips ───[/dim]")
        for check in result.checks:
            if not check.passed:
                tip = _get_actionable_tip_for_check(check.name, result.module_type)
                if tip:
                    console.print(f"[dim]• {check.name}:[/dim] {tip}")


def _get_actionable_tip_for_check(check_name: str, module_type: str) -> str | None:
    """Generate an actionable tip based on the failed check name and module type."""
    check_lower = check_name.lower()

    # Common tips based on check patterns
    if "mount" in check_lower:
        return "Ensure your module exports an async mount(coordinator, config) function in __init__.py"

    if "package" in check_lower or "structure" in check_lower:
        return "Check that the module has a valid pyproject.toml and __init__.py"

    if "export" in check_lower:
        return "Verify that required exports are present in the module's __init__.py"

    if "signature" in check_lower:
        return f"Check that function signatures match the {module_type} contract"

    if "protocol" in check_lower or "compliance" in check_lower:
        return f"Ensure your module implements all required methods from the {module_type} protocol"

    if "entry" in check_lower or "entrypoint" in check_lower:
        return "Verify that pyproject.toml defines the correct entry point under [project.entry-points]"

    if "import" in check_lower:
        return "Check that the module has a valid __init__.py file in the package directory"

    # Module type specific tips
    if module_type == "provider" and "model" in check_lower:
        return "Provider must implement get_info() and list_models() methods"

    if module_type == "tool" and "execute" in check_lower:
        return "Tool must implement async execute(input) -> ToolResult method"

    if module_type == "hook" and "call" in check_lower:
        return "Hook must implement __call__(event, data) -> HookResult method"

    return None


# ----- Override Subcommands -----


@module.group("override")
def override_group():
    """Manage module source and config overrides.

    Overrides are stored in settings.yaml and take effect when bundles are prepared.
    Use these commands to point modules to local development copies or customize configs.

    Examples:
        amplifier module override set tool-task --source /local/path
        amplifier module override set tool-task --config inherit_context=recent
        amplifier module override list
        amplifier module override remove tool-task
    """
    pass


@override_group.command("set")
@click.argument("module_id")
@click.option(
    "--source",
    "-s",
    type=str,
    help="Source path or URI for the module (e.g., /local/path or git+https://...)",
)
@click.option(
    "--config",
    "-c",
    multiple=True,
    help="Config key=value pair (can be repeated, e.g., -c inherit_context=recent -c timeout=30)",
)
@click.option(
    "--scope",
    type=click.Choice(["local", "project", "global"]),
    default="global",
    help="Where to save the override (default: global; folder scopes are not supported)",
)
def override_set(
    module_id: str, source: str | None, config: tuple[str, ...], scope: str
):
    """Set a module override.

    Examples:
        # Override source to local path
        amplifier module override set tool-task --source /path/to/local/module

        # Override config values
        amplifier module override set tool-task -c inherit_context=recent -c timeout=30

        # Override both source and config
        amplifier module override set tool-task --source /local/path -c debug=true
    """
    import json

    from ..lib.settings import AppSettings

    if scope in ("local", "project"):
        raise click.UsageError(
            "Module overrides can only be saved globally in "
            "~/.amplifier/settings.yaml (omit --scope project/local or pass --scope global)."
        )

    if not source and not config:
        console.print("[red]Error:[/red] Must specify --source and/or --config")
        raise SystemExit(1)

    # Parse config key=value pairs
    config_dict: dict[str, Any] = {}
    for item in config:
        if "=" not in item:
            console.print(
                f"[red]Error:[/red] Invalid config format '{item}', expected key=value"
            )
            raise SystemExit(1)
        key, value = item.split("=", 1)
        # Try to parse value as JSON for complex types
        try:
            config_dict[key] = json.loads(value)
        except json.JSONDecodeError:
            # Keep as string if not valid JSON
            config_dict[key] = value

    try:
        settings = AppSettings()
        settings.set_module_override(
            module_id=module_id,
            source=source,
            config=config_dict if config_dict else None,
            scope=cast(ScopeType, scope),
        )

        # Build confirmation message
        parts = []
        if source:
            parts.append(f"source={source}")
        if config_dict:
            config_str = ", ".join(f"{k}={v}" for k, v in config_dict.items())
            parts.append(f"config=[{config_str}]")

        console.print(
            f"[green]✓[/green] Override set for [cyan]{module_id}[/cyan]: {', '.join(parts)}"
        )
        console.print(f"[dim]Scope: {scope}[/dim]")

    except Exception as e:
        from ..utils.error_format import format_error_message

        console.print(
            f"[red]Error setting override:[/red] {escape_markup(format_error_message(e))}"
        )
        raise SystemExit(1)


@override_group.command("remove")
@click.argument("module_id")
@click.option(
    "--scope",
    type=click.Choice(["local", "project", "global"]),
    default="project",
    help="Scope to remove from (default: project)",
)
def override_remove(module_id: str, scope: str):
    """Remove a module override.

    Example:
        amplifier module override remove tool-task
    """
    from ..lib.settings import AppSettings

    try:
        settings = AppSettings()
        removed = settings.remove_module_override(
            module_id, scope=cast(ScopeType, scope)
        )

        if removed:
            console.print(
                f"[green]✓[/green] Removed override for [cyan]{module_id}[/cyan] from {scope}"
            )
        else:
            console.print(
                f"[yellow]No override found for {module_id} in {scope}[/yellow]"
            )

    except Exception as e:
        from ..utils.error_format import format_error_message

        console.print(
            f"[red]Error removing override:[/red] {escape_markup(format_error_message(e))}"
        )
        raise SystemExit(1)


@override_group.command("list")
@click.option(
    "--scope",
    type=click.Choice(["all", "local", "project", "global"]),
    default="all",
    help="Which scope(s) to show (default: all merged)",
)
@view_flags
def override_list(scope: str, compact: bool, detailed: bool, fmt: str):
    """List all module overrides.

    Shows overrides from settings.yaml. Use --scope to filter by location.
    """
    from ..lib.settings import AppSettings

    settings = AppSettings()
    if scope == "all":
        overrides = settings.get_module_overrides(trusted_only=True)
    else:
        raw_scope = settings._read_scope(cast(ScopeType, scope))
        raw_overrides = (
            raw_scope.get("overrides") if isinstance(raw_scope, dict) else {}
        )
        overrides = raw_overrides if isinstance(raw_overrides, dict) else {}

    if not overrides:
        console.print("[dim]No module overrides configured[/dim]")
        console.print("\n[dim]To add an override:[/dim]")
        console.print(
            "  amplifier module override set <module-id> --source /local/path"
        )
        return

    view = resolve_view(
        ("module", "override", "list"), compact_flag=compact, detailed_flag=detailed
    )
    renderer = ItemRenderer(console)

    items: list[dict[str, Any]] = []
    for module_id, override in overrides.items():
        source = override.get("source", "-")
        config = override.get("config", {})
        config_str = ", ".join(f"{k}={v}" for k, v in config.items()) if config else ""
        items.append(
            {
                "name": module_id,
                "enabled": True,
                "source_uri": str(source) if source and source != "-" else None,
                "config_summary": {"config": config_str} if config_str else {},
            }
        )

    if fmt == "json":
        renderer.render_json(items)
        return

    renderer.render(
        items, view=view, category="module", section_title="module overrides"
    )


__all__ = ["module"]
