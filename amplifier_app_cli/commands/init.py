"""First-run detection, auto-initialization, and init dashboard for Amplifier."""

import logging

import click
from rich.console import Console
from rich.prompt import Confirm
from rich.prompt import InvalidResponse
from rich.prompt import Prompt
from rich.table import Table

from ..key_manager import KeyManager
from ..lib.settings import AppSettings, Scope
from ..paths import create_config_manager
from ..ui.scope import (
    is_scope_change_available,
    print_scope_indicator,
    prompt_scope_change,
)
from ..provider_config_utils import configure_provider
from ..provider_manager import ProviderManager
from ..provider_env_detect import (
    CredentialedProviderModuleMissingError,
    detect_provider_from_env,
)
from ..provider_sources import install_known_providers
from ..utils.error_format import escape_markup
from .routing import _discover_matrix_files
from .routing import _get_configured_provider_types
from .routing import _load_all_matrices
from .routing import _resolve_role
from ..lib.merge_utils import _provider_key

console = Console()
logger = logging.getLogger(__name__)


def _get_settings() -> AppSettings:
    """Get AppSettings instance. Extracted for testability."""
    return AppSettings()


def _is_provider_module_installed(provider_id: str) -> bool:
    """Check if a provider module is actually installed and importable.

    This catches the case where provider settings exist but the module
    was uninstalled (e.g., after `amplifier update` which wipes the venv).

    Args:
        provider_id: Provider module ID (e.g., "provider-anthropic")

    Returns:
        True if the module can be imported, False otherwise
    """
    from ..provider_sources import is_provider_module_installed

    return is_provider_module_installed(provider_id)


def _configured_provider_modules(
    config: AppSettings, active_module_id: str
) -> list[str]:
    """Ordered unique provider module IDs configured in settings.

    The active provider is always first: it is configured by definition, and
    check_first_run()'s return value is driven by it.

    Reads `config.providers` via the same accessor the rest of the install path
    uses (`provider_sources.get_effective_provider_sources()` reads it too), so
    install time and this check agree on what "configured" means. Malformed
    entries are skipped rather than raised on - a hand-edited settings.yaml
    must never prevent Amplifier from booting.

    Args:
        config: Config manager (AppSettings) to read configured providers from
        active_module_id: Module ID of the currently active provider

    Returns:
        Ordered list of unique provider module IDs, active provider first
    """
    modules = [active_module_id]

    try:
        configured = config.get_provider_overrides(trusted_only=True)
    except Exception as e:  # pragma: no cover - defensive, settings are best-effort
        logger.debug(f"Could not read configured providers: {e}")
        return modules

    if not isinstance(configured, list):
        return modules

    for entry in configured:
        if not isinstance(entry, dict):
            continue
        module_id = entry.get("module")
        if module_id and module_id not in modules:
            modules.append(module_id)

    return modules


def check_first_run() -> bool:
    """Check if this appears to be first run (no provider configured).

    Returns True if the user needs to add a provider before starting a session.

    Detection is based on whether a provider is configured in settings - NOT on
    API key presence, since not all providers require API keys (e.g., Ollama, vLLM,
    Azure OpenAI with CLI auth).

    IMPORTANT: If no provider is configured, the user must run
    `amplifier provider add`. We do NOT silently pick a default provider based
    on environment variables - the user must explicitly configure their provider.
    This ensures:
    1. User explicitly chooses their provider
    2. No surprise defaults that may not match bundle requirements
    3. Clear error path when nothing is configured

    If ANY configured provider's module is missing (post-update scenario where
    `amplifier update` wiped the venv), this function will automatically reinstall
    all known provider modules without user interaction. We install ALL providers
    (not just the configured one) because bundles may include multiple providers.

    The repair is gated on every configured module, not just the active one:
    `amplifier update` and `amplifier reset` install no providers themselves, so
    this is the single funnel for update, reset, and fresh install. Gating on the
    active provider alone would leave a hole - if the active provider happens to
    be installed but another configured provider is missing (a transient install
    failure, a hand-edited settings.yaml, a single-provider `amplifier provider
    install`), no boot would ever repair it.

    Return value stays driven by the ACTIVE provider only: True means "push the
    user into the add-a-provider prompt", which a non-active provider failing to
    install must never trigger.
    """
    config = create_config_manager()
    provider_mgr = ProviderManager(config)
    current_provider = provider_mgr.get_current_provider(trusted_only=True)

    logger.debug(
        f"check_first_run: current_provider={current_provider.module_id if current_provider else None}"
    )

    # No provider configured = MUST add one
    # Do NOT silently pick defaults from env vars - user must explicitly configure
    if current_provider is None:
        logger.info(
            "No provider configured in settings. "
            "User must explicitly configure a provider via 'amplifier provider add'."
        )
        return True

    # Provider is configured - check whether EVERY configured module is installed.
    # This is a find_spec per configured module: no subprocess, no network.
    configured_modules = _configured_provider_modules(
        config, current_provider.module_id
    )
    missing = [m for m in configured_modules if not _is_provider_module_installed(m)]
    logger.debug(
        f"check_first_run: provider={current_provider.module_id}, "
        f"configured_modules={configured_modules}, missing={missing}"
    )

    if missing:
        # Post-update scenario: settings exist but provider modules were wiped.
        # `amplifier update`/`amplifier reset` wipe the whole tool venv, not just
        # the active provider's module, so we must reinstall ALL known provider
        # modules here, not just the configured one -- otherwise every other
        # provider instance the user has configured silently fails to mount.
        # This is safe: install_known_providers(force=False) skips any provider
        # that is already installed, so it never overwrites a working/pinned
        # install -- it only repairs what's genuinely missing.
        logger.info(
            f"Configured provider modules not installed: {', '.join(missing)}. "
            "Auto-installing all known providers (this can happen after 'amplifier update')..."
        )
        console.print("[dim]Installing provider modules...[/dim]")

        installed = install_known_providers(config, console, verbose=True)

        # A configured provider whose module is neither a known provider nor
        # carries a `source:` cannot be repaired here. Say so and move on --
        # blocking would trap the user in the init prompt on every boot.
        still_missing = [m for m in missing if m not in installed]
        if still_missing:
            logger.warning(
                "Could not install configured provider module(s): "
                f"{', '.join(still_missing)}. Instances using them will not load."
            )
            console.print(
                f"[yellow]Could not install: {', '.join(still_missing)}. "
                "Instances using them will not load.[/yellow]"
            )

        # Ask whether the module is importable -- do not trust the repair's
        # self-report. install_known_providers() appends a module to `installed`
        # on subprocess rc == 0 alone, without ever importing it, so an install
        # that exits 0 but yields an unusable module (broken dependency, entry
        # point naming a module absent from the built package, stranded
        # .dist-info) is still reported as installed. Same principle as
        # is_provider_module_installed()'s docstring: a registered entry point
        # is NOT sufficient evidence that a provider is usable. Membership in
        # `installed` is weaker still. It is also not a superset -- a provider
        # installed locally for development (`uv pip install -e ...`, no
        # `source:` in settings) is never iterated by install_known_providers()
        # and so never appears there, despite working fine.
        if _is_provider_module_installed(current_provider.module_id):
            # Active provider is usable - session can start.
            logger.debug("check_first_run: auto-install succeeded, no init needed")
            console.print()
            return False
        else:
            # Auto-fix failed for the ACTIVE provider - fall back to add prompt.
            logger.warning(
                "Failed to auto-install providers after detecting missing modules. "
                "Will prompt user to add a provider."
            )
            return True

    # Provider configured and all configured modules installed - no init needed
    logger.debug(
        f"check_first_run: provider {current_provider.module_id} configured and installed, "
        "no init needed"
    )
    return False


def _bounded_confirm(
    console_arg: Console,
    prompt: str,
    default: bool = True,
    max_attempts: int = 3,
) -> bool:
    """Attempt-bounded replacement for ``rich.prompt.Confirm.ask()``.

    GAP-020: ``Confirm.ask()`` re-prompts on invalid (non-y/n) input with
    **no bound** -- forever, if the user never types a recognized response.
    Reproduced live: two non-y/n inputs in a row just re-prompt a third
    time, with nothing indicating there's any limit at all. That's a real
    gap at a first-run gate a brand-new user hits before anything else
    works: anyone who doesn't type exactly "y" or "n" (a stray keypress, a
    pasted line, an automation sending the wrong thing) is stuck with no
    signal that it will ever end.

    EOF and Ctrl-C were investigated too and are deliberately left alone:
    Click's own ``BaseCommand.main()`` already catches ``(EOFError,
    KeyboardInterrupt)`` globally and converts them to a clean "Aborted!"
    exit (verified from Click's source and confirmed live on native
    Windows for both Ctrl-C and Ctrl-Z -- Windows' real console EOF key;
    Ctrl-D, POSIX's EOF key, has no special meaning to the Windows console
    subsystem at all and is simply inert there, not a bug). Catching EOF
    here too would just relitigate something Click already gets right, and
    would silently change "the user asked to stop" into "skip setup and
    keep going" -- exactly the kind of quiet fallback the far more
    predictable existing "Aborted!" exit avoids.

    This bounds only the retry count, falling through to the same "setup
    skipped" messaging an explicit "n" answer already produces once
    ``max_attempts`` is exhausted, so a run that can't get a valid answer
    still terminates the prompt loudly and predictably instead of hanging.
    """
    prompt_obj = Confirm(prompt, console=console_arg)
    for _ in range(max_attempts):
        value = prompt_obj.get_input(
            console_arg, prompt_obj.make_prompt(default), False
        )
        if value == "":
            return default
        try:
            return prompt_obj.process_response(value)
        except InvalidResponse as error:
            prompt_obj.on_validate_error(value, error)

    console_arg.print(
        f"[yellow]No valid y/n response after {max_attempts} attempts. "
        "Skipping setup.[/yellow]"
    )
    return False


def prompt_first_run_init(console_arg: Console) -> bool:
    """Prompt user to run init on first run. Returns True if provider was added.

    When no providers are configured, guides the user to `amplifier init`
    or auto-triggers the provider management flow.

    Note: Post-update scenarios (settings exist but module missing) are auto-fixed
    in check_first_run() and won't reach this function.
    """
    console_arg.print()
    console_arg.print("[yellow]⚠️  No provider configured![/yellow]")
    console_arg.print()
    console_arg.print("Amplifier needs an AI provider. Let's set one up:")
    console_arg.print(
        "[dim]Tip: Run [bold]amplifier init[/bold] to configure providers and routing[/dim]"
    )
    console_arg.print()

    if _bounded_confirm(console_arg, "Run setup now?", default=True):
        from .provider import provider_manage_loop

        settings = _get_settings()
        provider_manage_loop(settings, scope="global")
        # Check if a provider was actually added
        providers = settings.get_provider_overrides(trusted_only=True)
        return len(providers) > 0
    console_arg.print()
    console_arg.print("[yellow]Setup skipped.[/yellow] To configure later, run:")
    console_arg.print("  [cyan]amplifier init[/cyan]")
    console_arg.print()
    console_arg.print("Or add a provider directly:")
    console_arg.print("  [cyan]amplifier provider add[/cyan]")
    console_arg.print()
    return False


def auto_init_from_env(console_arg: Console | None = None) -> bool:
    """Auto-configure from environment variables in non-interactive contexts.

    Equivalent to 'amplifier provider add --yes' but called programmatically.
    Used when check_first_run() returns True and stdin is not a TTY
    (Docker containers, CI pipelines, shadow environments).

    Returns True if a provider was configured, False otherwise.
    This is best-effort — failures are logged but never raised.
    """
    # Declared before the try block so the except handlers can always read it,
    # including when the failure happens before the install step runs.
    install_failures: list[tuple[str, str]] = []

    try:
        logger.info(
            "Non-interactive environment detected, "
            "attempting auto-init from environment variables"
        )

        config = create_config_manager()

        # Install providers quietly.
        #
        # Capture why any install failed. This runs with verbose=False and
        # console=None, so nothing is printed and the reason would otherwise
        # only reach the log -- yet an install failure here is the most likely
        # cause of the "module is not installed" condition detected on the very
        # next line. Holding onto the reason lets that report name the actual
        # cause instead of just the symptom.
        install_failures: list[tuple[str, str]] = []
        install_known_providers(
            config_manager=config,
            console=None,
            verbose=False,
            failures_out=install_failures,
        )

        # Detect provider from environment
        module_id = detect_provider_from_env()
        if module_id is None:
            msg = (
                "No provider credentials found in environment. "
                "Set ANTHROPIC_API_KEY, OPENAI_API_KEY, etc. "
                "or run 'amplifier provider add' interactively."
            )
            logger.warning(msg)
            if console_arg:
                console_arg.print(f"[yellow]{msg}[/yellow]")
            return False

        # Configure provider non-interactively
        key_manager = KeyManager()
        provider_mgr = ProviderManager(config)

        provider_config = configure_provider(
            module_id, key_manager, non_interactive=True
        )
        if provider_config is None:
            logger.warning("Auto-init: provider configuration failed")
            if console_arg:
                console_arg.print(
                    "[yellow]Auto-init failed. Run 'amplifier provider add' manually.[/yellow]"
                )
            return False

        # Save provider configuration
        provider_mgr.use_provider(
            module_id, scope="global", config=provider_config, source=None
        )

        display_name = module_id.removeprefix("provider-")
        logger.info(f"Auto-configured {display_name} from environment")
        if console_arg:
            console_arg.print(
                f"[green]\u2713 Auto-configured {display_name} from environment[/green]"
            )
        return True

    except CredentialedProviderModuleMissingError as e:
        # GAP-003: environment credentials were found for a real provider,
        # but its module isn't usable. This must be loud and specific --
        # NOT collapsed into the generic warning below, and NOT allowed to
        # silently fall through to Ollama (detect_provider_from_env() never
        # returns "provider-ollama" once this exception is raised, so there
        # is nothing to silently configure here; we just report and stop).
        # If the install attempt for this exact provider failed earlier in
        # this same call, that failure IS the explanation. Report it next to
        # the symptom rather than making the user re-run and go log-diving to
        # discover it -- the message otherwise says "not installed" while the
        # process that just tried to install it knew precisely why it didn't.
        message = str(e)
        install_reason = next(
            (
                reason
                for module_id, reason in install_failures
                if module_id == e.provider_id
            ),
            None,
        )
        if install_reason:
            message = (
                f"{message}\n"
                f"  The install attempt for {e.provider_id} failed with: "
                f"{install_reason}"
            )

        logger.error(f"Auto-init: {message}")
        if console_arg:
            console_arg.print(f"[bold red]\u2717 {escape_markup(message)}[/bold red]")
        return False

    except Exception as e:
        logger.warning(f"Auto-init failed: {e}")
        if console_arg:
            console_arg.print(
                f"[yellow]Auto-init failed: {e}. "
                f"Run 'amplifier provider add' manually.[/yellow]"
            )
        return False


# ============================================================
# Task 3: init dashboard — combined setup
# ============================================================


def _display_name(module_id: str) -> str:
    """Get display name from module ID (strip provider- prefix)."""
    return module_id.replace("provider-", "")


def init_dashboard_loop(settings: AppSettings, scope: Scope = "global") -> None:
    """Combined setup dashboard — composes provider and routing management."""
    current_scope: Scope = scope
    while True:
        console.print(
            "\n  [bold]══════════════════════════════════════════════════════[/bold]"
        )
        console.print("  [bold]Amplifier Setup[/bold]")
        console.print(
            "  [bold]══════════════════════════════════════════════════════[/bold]\n"
        )
        print_scope_indicator(console, settings, current_scope)
        console.print()

        # 1. Display provider summary table (condensed)
        providers = settings.get_provider_overrides(trusted_only=True)
        if not providers:
            console.print("  [yellow]No providers configured.[/yellow]\n")
        else:
            # Build source map: which scope contributed each provider
            source_map: dict[str, str] = {}
            for check_scope in ("local", "project", "global"):
                scope_providers = settings.get_scope_provider_overrides(check_scope)  # type: ignore[arg-type]
                for p in scope_providers:
                    key = _provider_key(p)
                    if key and key not in source_map:
                        source_map[key] = check_scope

            table = Table(title="Providers")
            table.add_column("Name/ID", style="cyan")
            table.add_column("Default Model")
            table.add_column("Priority", justify="right")
            table.add_column("Source", style="dim")

            # Find min priority for star marker
            priorities = []
            for p in providers:
                config = p.get("config", {})
                pri = config.get("priority", 100) if isinstance(config, dict) else 100
                priorities.append(pri)
            min_priority = min(priorities) if priorities else 0

            for p in providers:
                module = p.get("module", "unknown")
                display = p.get("id") or _display_name(module)
                config = p.get("config", {})
                model = (
                    config.get("default_model", "-")
                    if isinstance(config, dict)
                    else "-"
                )
                pri = config.get("priority", 100) if isinstance(config, dict) else 100

                is_primary = pri == min_priority
                name_col = f"★ {display}" if is_primary else f"  {display}"
                source = source_map.get(_provider_key(p), "global")

                table.add_row(name_col, model, str(pri), source)

            console.print(table)

        # 2. Display routing summary (condensed resolution)
        routing_config = settings.get_routing_config(trusted_only=True)
        active_matrix = routing_config.get("matrix", "balanced")
        console.print(f"  Routing: [bold]{active_matrix}[/bold]")

        # Show condensed resolution if matrices are available
        matrix_files = _discover_matrix_files()
        matrices = _load_all_matrices(matrix_files)
        if active_matrix in matrices:
            matrix_data = matrices[active_matrix]
            provider_types = _get_configured_provider_types(settings)
            roles = matrix_data.get("roles", {})

            if roles:
                table = Table(title=f"Routing: {active_matrix}")
                table.add_column("Role", style="cyan")
                table.add_column("Model", style="green")
                table.add_column("Provider")

                for role_name, role_config in roles.items():
                    model, provider_type = _resolve_role(role_config, provider_types)
                    if model and provider_type:
                        table.add_row(role_name, model, provider_type)
                    else:
                        table.add_row(
                            role_name,
                            "[yellow]⚠ (no provider)[/yellow]",
                            "[dim]-[/dim]",
                        )

                console.print(table)

        # 3. Actions
        console.print("\n  Actions:")
        console.print("    \\[p] Manage providers")
        console.print("    \\[r] Manage routing")
        if is_scope_change_available():
            console.print("    \\[w] Change write scope")
        console.print("    \\[d] Done")
        console.print()

        try:
            choice = Prompt.ask("  Choice", default="d").strip().lower()
        except (EOFError, KeyboardInterrupt):
            break

        if choice == "d":
            break
        elif choice == "w" and is_scope_change_available():
            current_scope = prompt_scope_change(console, settings, current_scope)
        elif choice == "p":
            from .provider import provider_manage_loop

            current_scope = provider_manage_loop(settings, scope=current_scope)
            # Returns here, re-renders dashboard
        elif choice == "r":
            from .routing import routing_manage_loop

            current_scope = routing_manage_loop(settings, scope=current_scope)
            # Returns here, re-renders dashboard


@click.command("init")
def init_cmd() -> None:
    """Interactive setup — manage providers and routing."""
    from .provider import _ensure_providers_ready

    try:
        _ensure_providers_ready()
    except SystemExit:
        pass
    settings = _get_settings()

    # First-run: if no providers, go straight to provider manage
    providers = settings.get_provider_overrides(trusted_only=True)
    if not providers:
        console.print(
            "\n  [yellow]No providers configured. Let's set one up:[/yellow]\n"
        )
        from .provider import provider_manage_loop

        provider_manage_loop(settings, scope="global")

    init_dashboard_loop(settings)
