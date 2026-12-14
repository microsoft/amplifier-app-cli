"""Provider management commands."""

import os
import re
import time
from typing import Any, NamedTuple, cast

import click
from rich.console import Console
from rich.prompt import Confirm
from rich.prompt import Prompt
from rich.table import Table

from ..key_manager import KeyManager
from ..lib.merge_utils import _provider_key
from ..lib.settings import AppSettings, Scope
from ..paths import create_config_manager
from ..provider_config_utils import (
    _config_claimed_env_vars,
    _normalize_id,
    _preserve_reserved_keys,
    _run_provider_login,
    _secret_env_var_for,
    _secret_field_id_for,
    _suggest_instance_env_var,
    configure_provider,
)
from ..provider_loader import _try_instantiate_provider
from ..provider_loader import get_provider_info
from ..provider_loader import get_provider_models
from ..provider_loader import load_provider_class
from ..provider_manager import ProviderManager
from ..provider_manager import resolve_provider_entry
from ..provider_sources import ensure_provider_installed
from ..provider_sources import get_effective_provider_sources
from ..provider_sources import install_known_providers
from ..provider_sources import is_provider_module_installed
from ..ui.item_renderer import ItemRenderer
from ..ui.scope import (
    is_scope_change_available,
    print_scope_indicator,
    prompt_scope_change,
    validate_scope_cli,
)
from ..ui.view_policy import resolve_view, view_flags
from ..utils.error_format import escape_markup
from ..utils.shell_completion import complete_configured_provider_names

console = Console()


def _get_settings() -> AppSettings:
    """Get AppSettings instance. Extracted for testability."""
    return AppSettings()


def _ensure_providers_ready() -> None:
    """Ensure provider modules are installed (post-update fix).

    Called by subcommands that need providers to be available.
    The 'install' subcommand skips this since it IS the install.
    """
    from .init import check_first_run

    check_first_run()


def ensure_providers_ready() -> None:
    """Public name for ``_ensure_providers_ready``: make sure provider
    modules are installed before using them (runs the first-run check)."""
    _ensure_providers_ready()


def _normalize_module_id(provider_id: str) -> str:
    """Normalize provider ID to full module ID."""
    if provider_id.startswith("provider-"):
        return provider_id
    return f"provider-{provider_id}"


def _display_name(module_id: str) -> str:
    """Get display name from module ID (strip provider- prefix)."""
    return module_id.replace("provider-", "")


def _effective_priority(entry: dict[str, Any]) -> int:
    """Return an entry's integer priority, defaulting to 100 when absent/invalid."""
    cfg = entry.get("config")
    if isinstance(cfg, dict):
        pri = cfg.get("priority")
        if isinstance(pri, int) and not isinstance(pri, bool):
            return pri
    return 100


def _next_global_priority(global_providers: list[dict[str, Any]]) -> int:
    """Compute a global priority that never displaces any existing global provider."""
    valid_entries = [p for p in global_providers if isinstance(p, dict)]
    if not valid_entries:
        return 1
    return max(_effective_priority(p) for p in valid_entries) + 1


def _merge_edited_global_config(
    new_config: dict[str, Any],
    target_entry: dict[str, Any] | None,
    global_providers: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the saved global config for an edited provider profile.

    Preserves the target profile's stored global ``priority`` verbatim —
    including keeping ``priority`` absent when it was absent in global settings
    — so a folder's effective priority (e.g. ``0``) never leaks into
    ``~/.amplifier/settings.yaml`` and alters defaults in unrelated folders.
    """
    cleaned = {k: v for k, v in new_config.items() if k != "priority"}
    if target_entry is not None:
        target_cfg = target_entry.get("config")
        if isinstance(target_cfg, dict) and "priority" in target_cfg:
            cleaned["priority"] = target_cfg["priority"]
    else:
        cleaned["priority"] = _next_global_priority(global_providers)
    return cleaned


def _build_trusted_provider_source_map(settings: AppSettings) -> dict[str, str]:
    """Map each configured provider key to its effective scope under trusted rules.

    Mirrors ``AppSettings.get_provider_overrides(trusted_only=True)``: only pure
    folder priority selections targeting an existing global provider count, and
    a valid ``local`` selection supersedes ``project``.
    """
    from ..lib.settings import is_pure_provider_priority_selection

    source_map: dict[str, str] = {}
    global_providers = settings.get_scope_provider_overrides("global")
    trusted_identities = {
        str(p.get("id") or p.get("module"))
        for p in global_providers
        if isinstance(p, dict) and (p.get("id") or p.get("module"))
    }
    for check_scope in ("local", "project"):
        scope_providers = settings.get_scope_provider_overrides(
            cast(Scope, check_scope)
        )
        valid_rows = [
            p
            for p in scope_providers
            if is_pure_provider_priority_selection(p, trusted_identities)
        ]
        if valid_rows:
            for p in valid_rows:
                key = _provider_key(p)
                if key:
                    source_map[key] = check_scope
            break
    for p in global_providers:
        key = _provider_key(p)
        if key and key not in source_map:
            source_map[key] = "global"
    return source_map


def _find_global_target_entry(
    global_providers: list[dict[str, Any]],
    selected_entry: dict[str, Any],
) -> dict[str, Any] | None:
    """Find the exact global profile corresponding to a selected provider entry.

    Unlike ``_find_provider_entry(global_providers, name)``, this carries the
    selected profile's stable identity through to the save path so differing
    folder vs. global priorities can never redirect an edit onto a sibling
    profile of the same module.
    """
    selected_id = selected_entry.get("id")
    if selected_id:
        for candidate in global_providers:
            if candidate.get("id") == selected_id:
                return candidate
        return None

    module_id = selected_entry.get("module")
    unnamed_candidates = [
        p
        for p in global_providers
        if not p.get("id") and p.get("module") == module_id
    ]
    if not unnamed_candidates:
        return None
    if len(unnamed_candidates) == 1:
        return unnamed_candidates[0]

    # Rare legacy case: multiple unnamed profiles for the same module in global.
    # Match by pre-edit non-priority config (and source) first so we update the
    # exact profile opened in the wizard, falling back to lowest priority number.
    def _non_priority_signature(
        item: dict[str, Any],
    ) -> tuple[Any, dict[str, Any]]:
        cfg = item.get("config")
        stripped = (
            {k: v for k, v in cfg.items() if k != "priority"}
            if isinstance(cfg, dict)
            else {}
        )
        return (item.get("source"), stripped)

    selected_sig = _non_priority_signature(selected_entry)
    exact_matches = [
        p for p in unnamed_candidates if _non_priority_signature(p) == selected_sig
    ]
    pool = exact_matches or unnamed_candidates
    return min(pool, key=_effective_priority)


def _find_provider_entry(
    providers: list[dict[str, Any]], name: str
) -> dict[str, Any] | None:
    """Find a provider entry by name/id.

    Matches against:
    - 'id' field (for multi-instance providers) -- unambiguous by definition
      (ids are expected to be unique), so an id match is returned immediately.
    - 'module' field stripped of 'provider-' prefix, or the full 'module'
      field -- this can match 2+ instances of the same module when none of
      them (or multiple of them) have a distinct id set. In that ambiguous
      case, resolve deterministically to the highest-priority (lowest
      `config.priority` value, defaulting to 100 when absent) instance
      instead of whichever happens to be first in list order.

    Delegates to the shared resolve_provider_entry() -- see
    provider_manager.py -- which also backs
    ProviderManager.get_provider_config() and
    commands/routing.py::_get_provider_config().
    """
    return resolve_provider_entry(providers, name)


def _get_max_priority(providers: list[dict[str, Any]]) -> int:
    """Get the maximum priority value from configured providers."""
    max_pri = 0
    for p in providers:
        config = p.get("config", {})
        if isinstance(config, dict):
            pri = config.get("priority", 0)
            if isinstance(pri, int) and pri > max_pri:
                max_pri = pri
    return max_pri


# ============================================================
# Bug 1 (id uniqueness) + Bug 3 (per-instance credential binding) helpers
# See docs/designs/provider-instance-credentials.md
# ============================================================


def _id_collides(scope_providers: list[dict[str, Any]], candidate_id: str) -> bool:
    """True if `candidate_id` (NFC-normalized) matches an existing entry's
    identity key in `scope_providers` (design §6, Bug 1)."""
    new_key = _normalize_id(candidate_id)
    return any(_normalize_id(_provider_key(p)) == new_key for p in scope_providers)


def _id_collision_status(
    settings: AppSettings, scope: Scope, candidate_id: str
) -> tuple[bool, str | None]:
    """Check `candidate_id` against the Bug 1 id-uniqueness rules.

    Returns ``(blocked, warning)``:
    - ``blocked=True``: candidate_id collides with an entry already in
      `scope` itself -- hard stop, caller must reject/re-prompt.
    - ``warning``: a one-line message when candidate_id matches an entry in
      a *different* scope -- soft warning only, never blocks (cross-scope
      shadowing can be intentional override behavior).
    """
    if _id_collides(settings.get_scope_provider_overrides(scope), candidate_id):
        return True, None

    # Only check trusted scopes for cross-scope shadowing warnings; untrusted
    # folder files cannot define provider instances and must not spoof collisions.
    for other_scope in ("global", "session"):
        if other_scope == scope:
            continue
        try:
            other_providers = settings.get_scope_provider_overrides(
                cast(Scope, other_scope)
            )
        except ValueError:
            continue
        if _id_collides(other_providers, candidate_id):
            return False, (
                f"An instance with id '{candidate_id}' already exists in "
                f"{other_scope} scope. This new instance will shadow it "
                f"where both are in effect."
            )
    return False, None


def _find_claimed_env_var_owner(settings: AppSettings, env_var: str) -> str:
    """Best-effort label for the existing instance that already uses
    `env_var`, for the collision-explanation message (design §5.2 step 4a
    / §6 UX copy). Falls back to a generic label if no matching entry is
    found (e.g. the claim came from a hand-edited literal value)."""
    placeholder = f"${{{env_var}}}"
    for p in settings.get_provider_overrides(trusted_only=True):
        config = p.get("config", {})
        if isinstance(config, dict) and placeholder in config.values():
            module = p.get("module", "")
            return p.get("id") or _display_name(module)
    return "an existing instance"


class CredentialDecision(NamedTuple):
    """How a provider instance binds to its credential env var.

    ``env_var_overrides``: ``{type_default_env_var: instance_env_var}`` rename
    map threaded into ``configure_provider`` (empty ⇒ use the type default).

    ``binding_modes``: ``{resolved_env_var: "shared" | "separate"}`` threaded
    into ``configure_provider`` so a *shared* credential is never prompted
    for or overwritten, and a *separate* one may be left unset for runtime
    injection. Empty ⇒ today's behavior (no per-instance binding decision).
    """

    env_var_overrides: dict[str, str]
    binding_modes: dict[str, str]


def _count_instances_using_env_var(settings: AppSettings, env_var: str) -> int:
    """Number of configured provider instances (across all merged scopes)
    whose config references ``${env_var}``. ``>= 2`` means the credential is
    genuinely shared, so editing any one of them must preserve the shared
    binding rather than overwrite the common secret.
    """
    placeholder = f"${{{env_var}}}"
    count = 0
    for p in settings.get_provider_overrides(trusted_only=True):
        config = p.get("config", {})
        if isinstance(config, dict) and placeholder in config.values():
            count += 1
    return count


def _prompt_separate_env_var(
    key_manager: KeyManager,
    module_id: str,
    instance_id: str | None,
    default_name: str,
    claimed: set[str],
) -> str:
    """Derive, prefill, prompt for and validate a *distinct* credential env
    var for a same-type instance that opted for a separate credential
    (design §5.2 step 4). Returns the chosen, validated, unclaimed name.
    Raises (EOFError, KeyboardInterrupt) on cancel, or ValueError if the id
    can't produce a usable, non-colliding suggestion (§5.4.2).
    """
    suggested = _suggest_instance_env_var(module_id, instance_id or module_id, claimed)

    # Exact-name prefill only (design §5.4.3) -- a single os.environ.get()
    # lookup on the name we just derived, never a scan across the
    # environment (the fuzzy cross-environment scan was cut in v2 review).
    live_value = os.environ.get(suggested)
    if live_value:
        console.print(f"  [dim]({suggested} is already set in your environment)[/dim]")

    while True:
        try:
            chosen_name = Prompt.ask(
                "  Env var for this instance's key", default=suggested
            )
        except (EOFError, KeyboardInterrupt):
            raise
        if not re.match(r"^[A-Z_][A-Z0-9_]*$", chosen_name):
            console.print(
                "  [red]Invalid env var name -- use uppercase letters, "
                "digits, and underscores only, starting with a letter or "
                "underscore.[/red]"
            )
            continue
        if chosen_name in claimed:
            console.print(
                f"  [red]{chosen_name} is already in use by another "
                "instance. Choose a different name.[/red]"
            )
            continue
        break

    # Stale-credential check (design §5.4.4): warn-and-reuse when the name
    # resolves to a keys.env-only leftover, not the live-environment
    # prefill hit above.
    if key_manager.has_key(chosen_name) and key_manager.has_stored_key(chosen_name):
        console.print(
            f"  [yellow]A stored credential already exists for "
            f"{chosen_name} from a previous instance. It will be reused "
            f"for this instance.[/yellow]"
        )

    return chosen_name


def _prompt_credential_binding(
    settings: AppSettings,
    key_manager: KeyManager,
    module_id: str,
    instance_id: str | None,
    default_name: str,
    claimed: set[str],
) -> CredentialDecision:
    """Interactive fork for a same-type instance whose type-default
    credential env var is already claimed: reuse the existing credential
    (default) or configure a separate one.

    * Reuse  -> bind to ``default_name``; never prompt for or overwrite its
      value (``binding_modes = {default_name: "shared"}``).
    * Separate -> derive/validate a distinct name and rename to it
      (``env_var_overrides = {default_name: chosen}``,
      ``binding_modes = {chosen: "separate"}``).

    Raises (EOFError, KeyboardInterrupt) on cancel, or ValueError if the id
    can't produce a usable, non-colliding suggestion for the separate path.
    """
    owner = _find_claimed_env_var_owner(settings, default_name)
    console.print(
        f"\n  [bold]Another '{module_id}' instance already uses "
        f"{default_name} (instance '{owner}').[/bold]"
    )
    console.print("  How should this instance authenticate?")
    console.print(
        f"    [1] Reuse {default_name} -- same credential, different "
        f"model/settings [dim](default)[/dim]"
    )
    console.print(
        "    [2] Separate credential -- its own env var (different account/org/key)"
    )
    choice = Prompt.ask("  Choice", choices=["1", "2"], default="1")

    if choice == "1":
        # Reuse: bind to the existing credential; the secret prompt is
        # skipped entirely and the stored value is left untouched.
        console.print(f"  [dim]This instance will reuse {default_name}.[/dim]")
        return CredentialDecision({}, {default_name: "shared"})

    chosen_name = _prompt_separate_env_var(
        key_manager, module_id, instance_id, default_name, claimed
    )
    return CredentialDecision({default_name: chosen_name}, {chosen_name: "separate"})


def _resolve_env_var_overrides(
    settings: AppSettings,
    key_manager: KeyManager,
    module_id: str,
    instance_id: str | None,
) -> CredentialDecision:
    """Resolve the credential binding for a NEW provider instance (design
    §5.2). Returns an empty decision when no collision is detected -- the
    first instance of a type keeps today's no-extra-prompt UX. When the
    type-default name is already claimed, forks to reuse-vs-separate via
    ``_prompt_credential_binding`` (offer to reuse -- the default -- or
    configure a separate credential).

    May raise (EOFError, KeyboardInterrupt) on user cancel, or ValueError if
    the instance id cannot produce a usable, non-colliding suggestion for a
    separate credential (design §5.4.2) -- caller decides how to react
    (re-prompt vs. exit).

    Collision detection asks "does another *configured instance* already own
    this name?", so it uses ``_config_claimed_env_vars`` (${VAR} references
    in some scope's provider config) and NOT the write-side
    ``_claimed_env_vars``, which also counts every name sitting in
    ``keys.env``. A keys.env-only leftover -- e.g. the key a previously
    removed instance left behind, since remove deliberately doesn't delete
    it (§8 risk 6) -- is owned by nobody: the first instance of that type
    must keep today's no-extra-prompt UX (§5.2 step 3) and land on the
    stale-credential warn-and-reuse path (§5.4.4), not be pushed into a
    collision rename against an instance that doesn't exist.
    """
    claimed = _config_claimed_env_vars(settings)
    default_name = _secret_env_var_for(module_id)
    if not default_name or default_name not in claimed:
        return CredentialDecision({}, {})

    return _prompt_credential_binding(
        settings, key_manager, module_id, instance_id, default_name, claimed
    )


def _recover_env_var_override(
    settings: AppSettings,
    module_id: str,
    instance_id: str | None,
    existing_config: dict[str, Any] | None,
) -> CredentialDecision:
    """Recover an instance's existing credential binding from its stored
    placeholder so re-configuring it doesn't reset to the type default and
    silently re-collide with another instance (design §5.3 -- the
    "must not miss" fix).

    If the recovered env var is shared by another configured instance, mark
    it ``"shared"`` so editing this instance never prompts for or overwrites
    the common secret (the reuse invariant must survive edits, not just the
    initial add).
    """
    if not existing_config:
        return CredentialDecision({}, {})
    default_name = _secret_env_var_for(module_id)
    field_id = _secret_field_id_for(module_id)
    if not default_name or not field_id:
        return CredentialDecision({}, {})
    raw_value = existing_config.get(field_id)
    if not (
        isinstance(raw_value, str)
        and raw_value.startswith("${")
        and raw_value.endswith("}")
    ):
        return CredentialDecision({}, {})

    current_name = raw_value[2:-1]
    if not current_name:
        return CredentialDecision({}, {})

    overrides: dict[str, str] = {}
    if current_name != default_name:
        overrides = {default_name: current_name}

    binding_modes: dict[str, str] = {}
    if _count_instances_using_env_var(settings, current_name) >= 2:
        binding_modes = {current_name: "shared"}

    return CredentialDecision(overrides, binding_modes)


@click.group()
def provider():
    """Manage AI providers."""
    pass


# ============================================================
# provider install (kept from original)
# ============================================================


@provider.command("install")
@click.argument("provider_ids", nargs=-1)
@click.option("--all", "install_all", is_flag=True, help="Install all known providers")
@click.option(
    "--quiet", "-q", is_flag=True, help="Suppress progress output (for CI/CD)"
)
@click.option("--force", is_flag=True, help="Reinstall even if already installed")
@click.pass_context
def provider_install(
    ctx: click.Context,
    provider_ids: tuple[str, ...],
    install_all: bool,
    quiet: bool,
    force: bool,
) -> None:
    """Install provider modules.

    Downloads and installs provider modules without configuring them.
    Useful for CI/CD, pre-init setup, or recovering after updates.

    If no PROVIDER_IDs are specified, installs all known providers.

    Examples:
      amplifier provider install              # Install all providers
      amplifier provider install anthropic    # Install just Anthropic
      amplifier provider install anthropic openai  # Install specific providers
      amplifier provider install -q           # Silent install (CI/CD)
      amplifier provider install --force      # Reinstall even if installed
    """
    config_manager = create_config_manager()
    sources = get_effective_provider_sources(config_manager)

    # Determine which providers to install
    if provider_ids:
        # Validate and normalize provider IDs
        normalized_ids: list[str] = []
        for pid in provider_ids:
            module_id = pid if pid.startswith("provider-") else f"provider-{pid}"
            if module_id not in sources:
                console.print(f"[red]Error:[/red] Unknown provider '{pid}'")
                console.print("\nKnown providers:")
                for known_id in sorted(sources.keys()):
                    console.print(f"  - {known_id.replace('provider-', '')}")
                ctx.exit(1)
            normalized_ids.append(module_id)

        # Install specific providers
        failed: list[str] = []
        for module_id in normalized_ids:
            display = module_id.replace("provider-", "")

            # Check if already installed (unless --force)
            if not force:
                try:
                    import importlib.metadata

                    eps = importlib.metadata.entry_points(group="amplifier.modules")
                    already_installed = any(ep.name == module_id for ep in eps)
                    if already_installed:
                        if not quiet:
                            console.print(
                                f"[dim]{display} already installed (use --force to reinstall)[/dim]"
                            )
                        continue
                except Exception:
                    pass  # Continue with installation if check fails

            success = ensure_provider_installed(
                module_id,
                config_manager=config_manager,
                console=None if quiet else console,
            )
            if not success:
                failed.append(display)

        if failed:
            if not quiet:
                console.print(f"\n[red]Failed to install: {', '.join(failed)}[/red]")
            ctx.exit(1)
        elif not quiet:
            console.print("\n[green]✓ Provider installation complete[/green]")

    else:
        # Install all known providers (default behavior or --all flag)
        if not quiet:
            console.print("[bold]Installing all known providers...[/bold]")

        installed = install_known_providers(
            config_manager=config_manager,
            console=None if quiet else console,
            verbose=not quiet,
            force=force,
        )

        if not installed and not quiet:
            console.print("[red]No providers were installed[/red]")
            ctx.exit(1)
        elif not quiet:
            console.print(f"\n[green]✓ Installed {len(installed)} provider(s)[/green]")


# ============================================================
# Task 7: provider add [type]
# ============================================================


@provider.command("add")
@click.argument("provider_type", required=False)
@click.option(
    "--scope",
    default="global",
    type=click.Choice(["global", "project", "local"]),
    help="Settings scope to write to.",
)
@click.pass_context
def provider_add(ctx: click.Context, provider_type: str | None, scope: str) -> None:
    """Add and configure a provider.

    If PROVIDER_TYPE is not specified, shows an interactive picker.

    Examples:
      amplifier provider add anthropic
      amplifier provider add openai
      amplifier provider add          # interactive picker
      amplifier provider add anthropic --scope project
    """
    validate_scope_cli(scope)
    target_scope = cast(Scope, scope)
    _ensure_providers_ready()

    settings = _get_settings()
    provider_mgr = ProviderManager(settings)

    # If type not provided, show picker
    if provider_type is None:
        available = provider_mgr.list_providers()
        if not available:
            console.print(
                "[red]No providers available. Run: amplifier provider install[/red]"
            )
            return

        console.print("\n[bold]Available providers:[/bold]")
        provider_map: dict[str, str] = {}
        for idx, (module_id, name, _desc) in enumerate(available, 1):
            provider_map[str(idx)] = module_id
            console.print(f"  [{idx}] {name}")

        choice = Prompt.ask("Which provider?", choices=list(provider_map.keys()))
        module_id = provider_map[choice]
    else:
        module_id = _normalize_module_id(provider_type)

    display = _display_name(module_id)

    # Check for multi-instance: is there already a provider with this module?
    existing_providers = settings.get_provider_overrides(trusted_only=True)
    same_module = [p for p in existing_providers if p.get("module") == module_id]
    instance_id: str | None = None

    if same_module:
        console.print(f"\n[yellow]A {display} provider is already configured.[/yellow]")
        suggested_id = f"{display}-{len(same_module) + 1}"
        instance_id = Prompt.ask("Enter an ID for this instance", default=suggested_id)

        # Bug 1: id-uniqueness (NFC-normalized) -- definitions always save in
        # global scope, so check global collision only (untrusted folder entries
        # cannot define instances and must not block adding a global profile).
        blocked_global, warning_global = _id_collision_status(
            settings, "global", instance_id
        )
        if warning_global and not blocked_global:
            console.print(f"[yellow]{warning_global}[/yellow]")
        if blocked_global:
            console.print(
                f"[red]An instance with id '{instance_id}' already exists "
                f"in global scope.[/red]"
            )
            ctx.exit(1)

    # Bug 3: resolve this instance's credential env var BEFORE running the
    # field wizard (design §5.2), so the secret is saved under the right
    # name in one pass.
    key_manager = KeyManager()
    try:
        credential = _resolve_env_var_overrides(
            settings, key_manager, module_id, instance_id
        )
    except ValueError as e:
        console.print(f"\n  [red]⚠  {escape_markup(str(e))}[/red]\n")
        ctx.exit(1)
    except (EOFError, KeyboardInterrupt):
        console.print("\n[dim]Cancelled.[/dim]")
        return

    # Run the configuration wizard
    try:
        config = configure_provider(
            module_id,
            key_manager,
            env_var_overrides=credential.env_var_overrides,
            credential_binding_modes=credential.binding_modes,
            settings=settings,
        )
    except (click.Abort, click.ClickException):
        raise  # Let Click handle aborts and CLI errors cleanly
    except Exception as e:
        console.print(
            f"\n  [red]⚠  Provider configuration failed:[/red]\n\n  {escape_markup(str(e))}\n"
        )
        ctx.exit(1)

    if config is None:
        console.print("[red]Configuration cancelled.[/red]")
        return

    clean_config = {k: v for k, v in config.items() if k != "priority"}

    # Determine source
    effective_sources = get_effective_provider_sources(settings)
    source = effective_sources.get(module_id)

    # Save full definition to global settings — under "Select, never define",
    # provider setup always lives in ~/.amplifier/settings.yaml. Compute global
    # priority strictly from global_providers (never folder-merged priorities)
    # so adding a provider inside a folder never displaces the global default.
    with settings._scope_lock("global"):
        global_settings = settings._read_scope("global")
        global_cfg = global_settings.get("config")
        raw_providers = (
            global_cfg.get("providers", []) if isinstance(global_cfg, dict) else []
        )
        global_providers = (
            [p for p in raw_providers if isinstance(p, dict)]
            if isinstance(raw_providers, list)
            else []
        )

        if instance_id and _id_collides(global_providers, instance_id):
            console.print(
                f"[red]An instance with id '{instance_id}' already exists "
                f"in global scope (added concurrently). Please "
                f"retry with a different id.[/red]"
            )
            ctx.exit(1)

        if instance_id:
            entry_config = {
                **clean_config,
                "priority": _next_global_priority(global_providers),
            }
            provider_entry: dict[str, Any] = {
                "module": module_id,
                "id": instance_id,
                "config": entry_config,
            }
            if source:
                provider_entry["source"] = source
            global_providers.append(provider_entry)
        else:
            old_idx = next(
                (
                    i
                    for i, p in enumerate(global_providers)
                    if not p.get("id") and p.get("module") == module_id
                ),
                None,
            )
            old_entry = global_providers[old_idx] if old_idx is not None else None
            if old_entry is not None:
                merged_cfg = _preserve_reserved_keys(
                    old_entry.get("config"), clean_config
                )
                entry_config = _merge_edited_global_config(
                    merged_cfg, old_entry, global_providers
                )
            else:
                entry_config = {
                    **clean_config,
                    "priority": _next_global_priority(global_providers),
                }
            provider_entry = {
                "module": module_id,
                "config": entry_config,
            }
            if source:
                provider_entry["source"] = source
            if old_idx is not None:
                global_providers[old_idx] = provider_entry
            else:
                global_providers.append(provider_entry)

        if not isinstance(global_settings.get("config"), dict):
            global_settings["config"] = {}
        global_settings["config"]["providers"] = global_providers
        settings._write_scope("global", global_settings)

    if target_scope != "global":
        settings.select_provider_priority(
            module_id, target_scope, instance_id=instance_id, priority=0
        )

    # Show confirmation
    model = config.get("default_model", "")
    model_display = f" ({model})" if model else ""
    name_display = instance_id or display
    if target_scope == "global":
        console.print(
            f"\n[green]✓ Provider added: {name_display}{model_display} "
            f"(saved to global settings)[/green]"
        )
    else:
        console.print(
            f"\n[green]✓ Provider added: {name_display}{model_display} "
            f"(saved to global settings, selected in {target_scope} settings)[/green]"
        )


# ============================================================
# Task 8: provider list (redesigned)
# ============================================================


@provider.command("list")
@click.option(
    "--scope",
    default=None,
    type=click.Choice(["global", "project", "local"]),
    help="Show providers from a specific scope only.",
)
@view_flags
def provider_list(scope: str | None, compact: bool, detailed: bool, fmt: str) -> None:
    """List configured providers.

    Shows all configured providers with their type, model, priority, and status.
    The primary provider (lowest priority) is marked with ★.

    Without --scope, shows the effective merged view with a Source column indicating
    which scope contributed each provider.  With --scope, shows only that scope's
    providers.
    """
    _ensure_providers_ready()

    settings = _get_settings()
    view = resolve_view(
        ("provider", "list"), compact_flag=compact, detailed_flag=detailed
    )
    renderer = ItemRenderer(console)

    if scope is not None:
        validate_scope_cli(scope)
        typed_scope = cast(Scope, scope)
        providers = settings.get_scope_provider_overrides(typed_scope)
        scope_path = settings._get_scope_path(typed_scope)  # type: ignore[attr-defined]

        if not providers:
            console.print(
                f"[yellow]No providers in {scope} scope ({scope_path}).[/yellow]"
            )
            console.print("Run: [cyan]amplifier provider add[/cyan]")
            return

        priorities = [_effective_priority(p) for p in providers]
        min_priority = min(priorities) if priorities else 0

        items: list[dict[str, Any]] = []
        for p in providers:
            module = p.get("module", "unknown")
            display = p.get("id") or _display_name(module)
            ptype = _display_name(module)
            config = p.get("config")
            model = (
                config.get("default_model", "-") if isinstance(config, dict) else "-"
            )
            pri = _effective_priority(p)
            is_primary = pri == min_priority
            items.append(
                {
                    "name": ("★ " if is_primary else "") + display,
                    "enabled": True,
                    "behaviors": [scope],
                    "config_summary": {
                        "type": ptype,
                        "model": model,
                        "priority": str(pri),
                    },
                }
            )

        if fmt == "json":
            renderer.render_json(items)
            return
        renderer.render(
            items, view=view, category="provider", section_title=f"providers ({scope})"
        )

    else:
        providers = settings.get_provider_overrides(trusted_only=True)

        if not providers:
            console.print("[yellow]No providers configured.[/yellow]")
            console.print("Run: [cyan]amplifier provider add[/cyan]")
            return

        # Build source_map matching trusted runtime rules (pure folder priority
        # selections only; local supersedes project).
        source_map = _build_trusted_provider_source_map(settings)

        priorities_list = [_effective_priority(p) for p in providers]
        min_priority = min(priorities_list) if priorities_list else 0

        items = []
        for p in providers:
            module = p.get("module", "unknown")
            display = p.get("id") or _display_name(module)
            ptype = _display_name(module)
            config = p.get("config", {})
            model = (
                config.get("default_model", "-") if isinstance(config, dict) else "-"
            )
            pri = _effective_priority(p)
            is_primary = pri == min_priority
            key = _provider_key(p)
            source = source_map.get(key, "global")
            items.append(
                {
                    "name": ("★ " if is_primary else "") + display,
                    "enabled": True,
                    "behaviors": [source],
                    "config_summary": {
                        "type": ptype,
                        "model": model,
                        "priority": str(pri),
                        "scope": source,
                    },
                }
            )

        if fmt == "json":
            renderer.render_json(items)
            return
        renderer.render(
            items, view=view, category="provider", section_title="providers"
        )


# ============================================================
# Task 9: provider remove and provider edit
# ============================================================


@provider.command("remove")
@click.argument("name", shell_complete=complete_configured_provider_names)
def provider_remove(name: str) -> None:
    """Remove a configured provider.

    NAME can be a provider type (e.g., 'anthropic') or instance ID.

    Examples:
      amplifier provider remove anthropic
      amplifier provider remove anthropic-2
    """
    _ensure_providers_ready()

    settings = _get_settings()
    providers = settings.get_provider_overrides(trusted_only=True)

    entry = _find_provider_entry(providers, name)
    if entry is None:
        console.print(f"[red]Provider '{name}' not found.[/red]")
        if providers:
            console.print("\nConfigured providers:")
            for p in providers:
                display = p.get("id") or _display_name(p.get("module", ""))
                console.print(f"  • {display}")
        return

    # Show what will be removed
    module = entry.get("module", "unknown")
    display = entry.get("id") or _display_name(module)
    config = entry.get("config", {})
    model = config.get("default_model", "") if isinstance(config, dict) else ""
    console.print(f"\nWill remove: [bold]{display}[/bold]")
    if model:
        console.print(f"  Model: {model}")

    if not Confirm.ask("Continue?", default=False):
        console.print("[dim]Cancelled.[/dim]")
        return

    # Remove from settings — remove from all scopes
    for scope in ("local", "project", "global"):
        scope_providers = settings.get_scope_provider_overrides(scope)  # type: ignore[arg-type]
        original_len = len(scope_providers)

        # Filter out the matching entry
        target_key = _provider_key(entry)
        filtered = [p for p in scope_providers if _provider_key(p) != target_key]

        if len(filtered) < original_len:
            scope_settings = settings._read_scope(scope)  # type: ignore[arg-type]
            config_section = scope_settings.get("config", {})
            if filtered:
                config_section["providers"] = filtered
            else:
                config_section.pop("providers", None)
            if config_section:
                scope_settings["config"] = config_section
            elif "config" in scope_settings:
                scope_settings.pop("config", None)
            settings._write_scope(scope, scope_settings)  # type: ignore[arg-type]

    console.print(f"\n[green]✓ Removed provider: {display}[/green]")


@provider.command("edit")
@click.argument("name", shell_complete=complete_configured_provider_names)
@click.option(
    "--scope",
    default="global",
    type=click.Choice(["global", "project", "local"]),
    help="Settings scope to write to.",
)
def provider_edit(name: str, scope: str) -> None:
    """Re-configure an existing provider.

    Opens the configuration wizard with current values as defaults.

    Examples:
      amplifier provider edit anthropic
      amplifier provider edit anthropic-2
    """
    validate_scope_cli(scope)
    _ensure_providers_ready()

    settings = _get_settings()
    providers = settings.get_provider_overrides(trusted_only=True)

    entry = _find_provider_entry(providers, name)
    if entry is None:
        console.print(f"[red]Provider '{name}' not found.[/red]")
        if providers:
            console.print("\nConfigured providers:")
            for p in providers:
                display = p.get("id") or _display_name(p.get("module", ""))
                console.print(f"  • {display}")
        return

    module_id = entry.get("module", "")
    existing_config = entry.get("config", {})
    display = entry.get("id") or _display_name(module_id)

    # Bug 3 (design §5.3, "must not miss"): recover the instance's existing
    # credential env var from its stored placeholder so re-configuring it
    # doesn't reset to the type default and silently re-collide.
    credential = _recover_env_var_override(
        settings,
        module_id,
        entry.get("id"),
        existing_config if isinstance(existing_config, dict) else None,
    )

    # Run configure_provider with existing config as defaults
    key_manager = KeyManager()
    new_config = configure_provider(
        module_id,
        key_manager,
        existing_config=existing_config,
        env_var_overrides=credential.env_var_overrides,
        credential_binding_modes=credential.binding_modes,
        settings=settings,
    )

    if new_config is None:
        console.print("[red]Configuration cancelled.[/red]")
        return

    # Round-trip reserved, user-owned keys (e.g. extra_request_params) that
    # the wizard never collects -- see _preserve_reserved_keys()'s docstring.
    new_config = _preserve_reserved_keys(
        existing_config if isinstance(existing_config, dict) else None, new_config
    )

    # Update in global settings by matching the selected profile's stable
    # identity (never re-resolving `name` against global priorities, which can
    # differ from folder-merged priorities and overwrite a sibling profile) and
    # preserving the profile's stored global priority verbatim (including when
    # absent) so a folder's effective priority never leaks into global settings.
    target_scope = cast(Scope, scope)
    with settings._scope_lock("global"):
        global_settings = settings._read_scope("global")
        global_cfg = global_settings.get("config")
        raw_providers = (
            global_cfg.get("providers", []) if isinstance(global_cfg, dict) else []
        )
        global_providers = (
            [p for p in raw_providers if isinstance(p, dict)]
            if isinstance(raw_providers, list)
            else []
        )
        target_entry = _find_global_target_entry(global_providers, entry)

        updated_entry: dict[str, Any] = {
            "module": module_id,
            "config": _merge_edited_global_config(
                new_config, target_entry, global_providers
            ),
        }
        if entry.get("id"):
            updated_entry["id"] = entry["id"]
        if entry.get("source"):
            updated_entry["source"] = entry["source"]

        new_list = []
        replaced = False
        for p in global_providers:
            if not replaced and target_entry is not None and p is target_entry:
                new_list.append(updated_entry)
                replaced = True
            else:
                new_list.append(p)

        if not replaced:
            new_list.append(updated_entry)

        if not isinstance(global_settings.get("config"), dict):
            global_settings["config"] = {}
        global_settings["config"]["providers"] = new_list
        settings._write_scope("global", global_settings)

    if target_scope != "global":
        settings.select_provider_priority(
            module_id, target_scope, instance_id=entry.get("id"), priority=0
        )

    model = new_config.get("default_model", "")
    model_display = f" ({model})" if model else ""
    console.print(f"\n[green]✓ Provider updated: {display}{model_display}[/green]")


# ============================================================
# Task 10: provider test [name]
# ============================================================


@provider.command("test")
@click.argument("name", required=False, shell_complete=complete_configured_provider_names)
def provider_test(name: str | None) -> None:
    """Check provider catalog accessibility (not inference).

    Tests one or all configured providers by calling list_models().
    A successful empty catalog is valid. No inference or model entitlement is tested.

    Examples:
      amplifier provider test              # test all
      amplifier provider test anthropic    # test specific
    """
    _ensure_providers_ready()

    settings = _get_settings()
    providers = settings.get_provider_overrides(trusted_only=True)

    if not providers:
        console.print("[yellow]No providers configured.[/yellow]")
        console.print("Run: [cyan]amplifier provider add[/cyan]")
        return

    # Determine which providers to test
    if name:
        entry = _find_provider_entry(providers, name)
        if entry is None:
            console.print(f"[red]Provider '{name}' not found.[/red]")
            return
        to_test = [entry]
    else:
        to_test = providers

    table = Table(title="Provider Test Results")
    table.add_column("Name", style="cyan")
    table.add_column("Status")
    table.add_column("Latency", justify="right")
    table.add_column("Details")

    for p in to_test:
        module_id = p.get("module", "unknown")
        display = p.get("id") or _display_name(module_id)
        config = p.get("config", {})

        start = time.time()
        try:
            models = get_provider_models(module_id, collected_config=config, require_catalog=True)
            elapsed = time.time() - start
            latency = f"{elapsed:.1f}s"
            model_count = len(models)
            table.add_row(
                display,
                "[green]✓[/green]",
                latency,
                f"Catalog accessible: {model_count} model(s) listed; inference not tested",
            )
        except Exception as e:
            elapsed = time.time() - start
            latency = f"{elapsed:.1f}s"
            error_msg = f"{type(e).__name__}: {e}"
            if len(error_msg) > 60:
                error_msg = error_msg[:57] + "..."
            table.add_row(
                display,
                "[red]✗[/red]",
                latency,
                escape_markup(error_msg),
            )

    console.print(table)


# ============================================================
# provider models (kept from original)
# ============================================================


@provider.command("models")
@click.argument(
    "provider_id", required=False, shell_complete=complete_configured_provider_names
)
@click.pass_context
def provider_models(ctx: click.Context, provider_id: str | None) -> None:
    """List available models for a provider.

    If PROVIDER_ID is omitted, uses the currently active provider.

    Examples:
      amplifier provider models anthropic
      amplifier provider models openai
      amplifier provider models  # uses current provider
    """
    # Ensure providers are installed (post-update fix)
    _ensure_providers_ready()

    config_manager = create_config_manager()

    # Determine which provider to query
    if provider_id is None:
        manager = ProviderManager(config_manager)
        current = manager.get_current_provider(trusted_only=True)
        if current is None:
            console.print(
                "[yellow]No active provider. Run 'amplifier provider add' first "
                "or specify a provider ID.[/]"
            )
            ctx.exit(1)
        provider_id = current.module_id

    # Resolve configured instance ids before normalizing module aliases.  An
    # instance id such as "astra-fixture" is not itself a module, and turning
    # it into "provider-astra-fixture" would lose the entry's module and
    # per-instance endpoint/credentials.  _find_provider_entry delegates to
    # the shared resolver, which checks exact ids first and applies the normal
    # priority rule only for module aliases.
    entry = _find_provider_entry(
        _get_settings().get_provider_overrides(trusted_only=True), provider_id
    )
    if entry is not None:
        module_id = _normalize_module_id(entry["module"])
        stored_config = entry.get("config", {})
        display = (
            provider_id
            if entry.get("id") == provider_id
            else _display_name(module_id)
        )
    else:
        # Preserve the original fallback for an unconfigured module alias.
        module_id = _normalize_module_id(provider_id)
        display = _display_name(module_id)
        manager = ProviderManager(config_manager)
        stored_config = manager.get_provider_config(module_id, trusted_only=True)

    # Fetch models
    try:
        model_list = get_provider_models(
            module_id, config_manager, collected_config=stored_config, require_catalog=True
        )
    except Exception as e:
        console.print(
            f"[red]Failed to load provider '{display}': {escape_markup(str(e))}[/]"
        )
        # Provide helpful next steps
        if stored_config:
            console.print(
                f"\nRe-configure with: [cyan]amplifier provider edit {display}[/]"
            )
        else:
            console.print(
                f"\nConfigure first with: [cyan]amplifier provider add {display}[/]"
            )
        ctx.exit(1)

    # Handle empty list
    if not model_list:
        console.print(f"[yellow]The model catalog for '{display}' returned no models.[/]")
        console.print("Provider defaults may filter this list. You can still specify an exact model manually.")
        return

    # Build and display table
    table = Table(title=f"Models for {display}")
    table.add_column("Model ID", style="cyan")
    table.add_column("Display Name")
    table.add_column("Context", justify="right")
    table.add_column("Max Output", justify="right")
    table.add_column("Capabilities")
    for model in model_list:
        table.add_row(
            model.id,
            model.display_name or model.id,
            f"{model.context_window:,}" if model.context_window else "-",
            f"{model.max_output_tokens:,}" if model.max_output_tokens else "-",
            ", ".join(model.capabilities) if model.capabilities else "-",
        )

    console.print(table)

    from ..provider_diagnostics import format_model_pricing

    console.print("\nPrice estimates (provider catalog; not request charges):")
    for model in model_list:
        console.print(f"  {model.id}: {format_model_pricing(model)}", markup=False)


# ============================================================
# provider login
# ============================================================


@provider.command("login")
@click.argument("provider_id")
@click.pass_context
def provider_login(ctx: click.Context, provider_id: str) -> None:
    """Log in to an OAuth-capable provider.

    Runs the same browser-login flow the configuration wizard offers for
    a provider that supports it (declares an "auth:*" capability in its
    get_info()). Useful to (re)authenticate later, or if login was
    skipped/declined during `provider add` or `provider edit`.

    Examples:
      amplifier provider login openai-chatgpt
    """
    # Resolve an exact saved instance before treating the argument as a module
    # name. Login can replace credentials, so a module-only match must never
    # choose among several accounts by priority or list order.
    settings = _get_settings()
    providers = settings.get_provider_overrides(trusted_only=True)
    matches = [
        entry
        for entry in providers
        if entry.get("id")
        and _normalize_id(entry["id"]) == _normalize_id(provider_id)
    ]
    if not matches:
        requested_module = _normalize_module_id(provider_id)
        matches = [
            entry for entry in providers
            if _normalize_module_id(entry.get("module", "")) == requested_module
        ]
    if len(matches) > 1:
        raise click.ClickException(
            "More than one configured provider matches this module. "
            "Choose an exact instance ID from `amplifier provider list`."
        )
    entry = matches[0] if matches else None
    module_id = _normalize_module_id(entry["module"] if entry else provider_id)
    display = entry.get("id") if entry else None
    display = display or _display_name(module_id)

    if not is_provider_module_installed(module_id):
        console.print(f"[red]Provider '{display}' is not installed.[/red]")
        console.print(
            f"\nInstall it first with: [cyan]amplifier provider install {display}[/cyan]"
        )
        ctx.exit(1)

    info = get_provider_info(module_id)
    if info is None:
        console.print(f"[red]Error: Could not load provider '{display}'.[/red]")
        ctx.exit(1)

    capabilities = info.get("capabilities") or []
    if not any(str(c).startswith("auth:") for c in capabilities):
        console.print(
            f"[yellow]'{display}' uses API-key configuration -- see "
            f"`amplifier provider edit {display}`.[/yellow]"
        )
        return

    provider_class = load_provider_class(module_id)
    if provider_class is None:
        console.print(f"[red]Error: Could not load provider '{display}'.[/red]")
        ctx.exit(1)

    # Instantiate with the saved config for this instance when one
    # exists, so login uses the same connection values the wizard/runtime
    # would -- empty dict (not an error) when the provider has never been
    # configured yet.
    stored_config = entry.get("config", {}) if entry else {}

    provider_instance = _try_instantiate_provider(provider_class, stored_config)
    if provider_instance is None:
        console.print(f"[red]Error: Could not instantiate provider '{display}'.[/red]")
        ctx.exit(1)

    if not (
        hasattr(provider_instance, "auth_status")
        and hasattr(provider_instance, "login")
    ):
        console.print(
            f"[yellow]'{display}' uses API-key configuration -- see "
            f"`amplifier provider edit {display}`.[/yellow]"
        )
        return

    try:
        status = provider_instance.auth_status()
    except Exception as e:
        console.print(
            f"[red]Could not check login status: {escape_markup(str(e))}[/red]"
        )
        ctx.exit(1)

    console.print(f"Current status: [bold]{escape_markup(str(status))}[/bold]")
    if status == "authenticated":
        console.print(f"[green]✓ Already logged in to {display}[/green]")
        return

    success = _run_provider_login(provider_instance)

    try:
        final_status = provider_instance.auth_status()
    except Exception:
        final_status = "unauthenticated" if not success else status

    if success:
        console.print(
            f"[green]✓ Logged in to {display} "
            f"({escape_markup(str(final_status))})[/green]"
        )
    else:
        console.print(
            f"[red]✗ Login failed for {display} "
            f"({escape_markup(str(final_status))})[/red]"
        )
        ctx.exit(1)


# ============================================================
# Task 1: provider manage — interactive dashboard
# ============================================================


def provider_manage_loop(settings: AppSettings, scope: Scope = "global") -> Scope:
    """Interactive provider management loop.

    Callable from CLI command or from init dashboard.
    Tracks current_scope internally, returns it when done.
    """
    current_scope: Scope = scope
    while True:
        # 1. Display provider table
        providers = settings.get_provider_overrides(trusted_only=True)
        if not providers:
            console.print("\n  [dim]No providers configured.[/dim]\n")
        else:
            # Build source map matching trusted runtime rules
            source_map = _build_trusted_provider_source_map(settings)

            table = Table(title="Configured Providers")
            table.add_column("#", justify="right", width=3)
            table.add_column("Name/ID", style="cyan")
            table.add_column("Type", style="green")
            table.add_column("Default Model")
            table.add_column("Priority", justify="right")
            table.add_column("Source", style="dim")

            # Find min priority for star marker
            priorities = [_effective_priority(p) for p in providers]
            min_priority = min(priorities) if priorities else 0

            for i, p in enumerate(providers, 1):
                module = p.get("module", "unknown")
                display = p.get("id") or _display_name(module)
                ptype = _display_name(module)
                config = p.get("config", {})
                model = (
                    config.get("default_model", "-")
                    if isinstance(config, dict)
                    else "-"
                )
                pri = _effective_priority(p)

                is_primary = pri == min_priority
                name_col = f"★ {display}" if is_primary else f"  {display}"

                source_key = _provider_key(p)
                source = source_map.get(source_key, "global")

                table.add_row(str(i), name_col, ptype, model, str(pri), source)

            console.print(table)

        print_scope_indicator(console, settings, current_scope)

        # 2. Show actions menu
        console.print("  Actions:")
        console.print("    \\[a] Add a provider")
        console.print("    \\[e] Edit a provider (enter number)")
        console.print("    \\[r] Remove a provider (enter number)")
        console.print("    \\[p] Reorder priorities")
        console.print("    \\[t] Test connections")
        if is_scope_change_available():
            console.print("    \\[w] Change write scope")
        console.print("    \\[d] Done")
        console.print()

        try:
            choice = Prompt.ask("  Choice", default="d").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return current_scope

        if choice == "d":
            return current_scope
        elif choice == "a":
            _manage_add_provider(settings, scope=current_scope)
        elif choice.startswith("e"):
            _manage_edit_provider(settings, choice, providers, scope=current_scope)
        elif choice.startswith("r"):
            _manage_remove_provider(settings, choice, providers)
        elif choice == "p":
            _manage_reorder_providers(settings, providers, scope=current_scope)
        elif choice == "t":
            _manage_test_providers(settings, providers)
        elif choice == "w" and is_scope_change_available():
            current_scope = prompt_scope_change(console, settings, current_scope)


def _parse_number_from_choice(choice: str, prefix: str, count: int) -> int | None:
    """Parse a provider number from a choice string like 'e2' or 'r 3'.

    Returns 0-based index or None if invalid.
    """
    num_str = choice[len(prefix) :].strip()
    if not num_str:
        try:
            num_str = Prompt.ask("  Enter number").strip()
        except (EOFError, KeyboardInterrupt):
            return None
    try:
        num = int(num_str)
        if 1 <= num <= count:
            return num - 1
        console.print(f"  [red]Invalid number. Enter 1-{count}.[/red]")
        return None
    except ValueError:
        console.print("  [red]Invalid input. Enter a number.[/red]")
        return None


def _manage_add_provider(settings: AppSettings, scope: Scope = "global") -> None:
    """Add a provider from the manage loop."""
    try:
        _ensure_providers_ready()
    except SystemExit:
        return

    provider_mgr = ProviderManager(settings)
    available = provider_mgr.list_providers()
    if not available:
        console.print(
            "  [red]No providers available. Run: amplifier provider install[/red]"
        )
        return

    console.print("\n  [bold]Available providers:[/bold]")
    provider_map: dict[str, str] = {}
    for idx, (module_id, name, _desc) in enumerate(available, 1):
        provider_map[str(idx)] = module_id
        console.print(f"    [{idx}] {name}")

    try:
        choice = Prompt.ask("  Which provider?", choices=list(provider_map.keys()))
    except (EOFError, KeyboardInterrupt):
        return

    module_id = provider_map[choice]
    display = _display_name(module_id)

    # Check for multi-instance
    existing_providers = settings.get_provider_overrides(trusted_only=True)
    same_module = [p for p in existing_providers if p.get("module") == module_id]
    instance_id: str | None = None

    if same_module:
        console.print(
            f"\n  [yellow]A {display} provider is already configured.[/yellow]"
        )
        while True:
            try:
                suggested_id = f"{display}-{len(same_module) + 1}"
                candidate_id = Prompt.ask(
                    "  Enter an ID for this instance", default=suggested_id
                )
            except (EOFError, KeyboardInterrupt):
                return

            # Bug 1: id-uniqueness (NFC-normalized) -- definitions save in global
            # scope, so check global collision only (untrusted folder entries
            # cannot define instances and must not block adding a global profile).
            blocked_global, warning_global = _id_collision_status(
                settings, "global", candidate_id
            )
            if warning_global and not blocked_global:
                console.print(f"  [yellow]{warning_global}[/yellow]")
            if blocked_global:
                console.print(
                    f"  [red]An instance with id '{candidate_id}' already "
                    f"exists in global scope.[/red]"
                )
                continue
            instance_id = candidate_id
            break

    # Bug 3: resolve this instance's credential env var BEFORE running the
    # field wizard (design §5.2), so the secret is saved under the right
    # name in one pass.
    key_manager = KeyManager()
    try:
        credential = _resolve_env_var_overrides(
            settings, key_manager, module_id, instance_id
        )
    except ValueError as e:
        console.print(f"\n  [red]⚠  {escape_markup(str(e))}[/red]\n")
        return
    except (EOFError, KeyboardInterrupt):
        console.print("\n  [dim]Cancelled.[/dim]")
        return

    # Run configuration wizard
    try:
        config = configure_provider(
            module_id,
            key_manager,
            env_var_overrides=credential.env_var_overrides,
            credential_binding_modes=credential.binding_modes,
            settings=settings,
        )
    except (click.Abort, KeyboardInterrupt, EOFError):
        console.print("\n  [dim]Cancelled.[/dim]")
        return
    except Exception as e:
        console.print(
            f"\n  [red]⚠  Provider configuration failed:[/red]\n\n  {escape_markup(str(e))}\n"
        )
        return  # Return to provider management loop

    if config is None:
        console.print("  [red]Configuration cancelled.[/red]")
        return

    clean_config = {k: v for k, v in config.items() if k != "priority"}

    # Determine source
    effective_sources = get_effective_provider_sources(settings)
    source = effective_sources.get(module_id)

    # Save full definition to global settings; compute priority strictly from
    # global_providers (never folder-merged priorities) so adding a provider
    # inside a folder never displaces the user's global default.
    with settings._scope_lock("global"):
        global_settings = settings._read_scope("global")
        global_cfg = global_settings.get("config")
        raw_providers = (
            global_cfg.get("providers", []) if isinstance(global_cfg, dict) else []
        )
        global_providers = (
            [p for p in raw_providers if isinstance(p, dict)]
            if isinstance(raw_providers, list)
            else []
        )

        if instance_id and _id_collides(global_providers, instance_id):
            console.print(
                f"  [red]An instance with id '{instance_id}' already "
                f"exists in global scope (added concurrently). Please "
                f"retry with a different id.[/red]"
            )
            return

        if instance_id:
            entry_config = {
                **clean_config,
                "priority": _next_global_priority(global_providers),
            }
            provider_entry: dict[str, Any] = {
                "module": module_id,
                "id": instance_id,
                "config": entry_config,
            }
            if source:
                provider_entry["source"] = source
            global_providers.append(provider_entry)
        else:
            old_idx = next(
                (
                    i
                    for i, p in enumerate(global_providers)
                    if not p.get("id") and p.get("module") == module_id
                ),
                None,
            )
            old_entry = global_providers[old_idx] if old_idx is not None else None
            if old_entry is not None:
                merged_cfg = _preserve_reserved_keys(
                    old_entry.get("config"), clean_config
                )
                entry_config = _merge_edited_global_config(
                    merged_cfg, old_entry, global_providers
                )
            else:
                entry_config = {
                    **clean_config,
                    "priority": _next_global_priority(global_providers),
                }
            provider_entry = {
                "module": module_id,
                "config": entry_config,
            }
            if source:
                provider_entry["source"] = source
            if old_idx is not None:
                global_providers[old_idx] = provider_entry
            else:
                global_providers.append(provider_entry)

        if not isinstance(global_settings.get("config"), dict):
            global_settings["config"] = {}
        global_settings["config"]["providers"] = global_providers
        settings._write_scope("global", global_settings)

    if scope != "global":
        settings.select_provider_priority(
            module_id, scope, instance_id=instance_id, priority=0
        )

    model = config.get("default_model", "")
    model_display = f" ({model})" if model else ""
    name_display = instance_id or display
    if scope == "global":
        console.print(
            f"\n  [green]✓ Provider added: {name_display}{model_display} "
            f"(saved to global settings)[/green]"
        )
    else:
        console.print(
            f"\n  [green]✓ Provider added: {name_display}{model_display} "
            f"(saved to global settings, selected in {scope} settings)[/green]"
        )


def _manage_edit_provider(
    settings: AppSettings,
    choice: str,
    providers: list[dict[str, Any]],
    scope: Scope = "global",
) -> None:
    """Edit a provider from the manage loop."""
    if not providers:
        console.print("  [yellow]No providers to edit.[/yellow]")
        return
    idx = _parse_number_from_choice(choice, "e", len(providers))
    if idx is None:
        return

    entry = providers[idx]
    module_id = entry.get("module", "")
    existing_config = entry.get("config", {})
    display = entry.get("id") or _display_name(module_id)

    # Bug 3 (design §5.3, "must not miss"): recover the instance's existing
    # credential env var from its stored placeholder so re-configuring it
    # doesn't reset to the type default and silently re-collide.
    credential = _recover_env_var_override(
        settings,
        module_id,
        entry.get("id"),
        existing_config if isinstance(existing_config, dict) else None,
    )

    key_manager = KeyManager()
    try:
        new_config = configure_provider(
            module_id,
            key_manager,
            existing_config=existing_config,
            env_var_overrides=credential.env_var_overrides,
            credential_binding_modes=credential.binding_modes,
            settings=settings,
        )
    except (click.Abort, KeyboardInterrupt, EOFError):
        console.print("\n  [dim]Cancelled.[/dim]")
        return
    except Exception as e:
        console.print(
            f"\n  [red]⚠  Provider configuration failed:[/red]\n\n  {escape_markup(str(e))}\n"
        )
        return

    if new_config is None:
        console.print("  [red]Configuration cancelled.[/red]")
        return

    # Round-trip reserved, user-owned keys (e.g. extra_request_params) that
    # the wizard never collects -- see _preserve_reserved_keys()'s docstring.
    new_config = _preserve_reserved_keys(
        existing_config if isinstance(existing_config, dict) else None, new_config
    )

    # Update in global settings by matching the selected profile's stable
    # identity (never re-resolving by display name against global priorities,
    # which can redirect an edit onto a sibling profile of the same module) and
    # preserving the profile's stored global priority verbatim (including when
    # absent) so a folder's effective priority never leaks into global settings.
    with settings._scope_lock("global"):
        global_settings = settings._read_scope("global")
        global_cfg = global_settings.get("config")
        raw_providers = (
            global_cfg.get("providers", []) if isinstance(global_cfg, dict) else []
        )
        global_providers = (
            [p for p in raw_providers if isinstance(p, dict)]
            if isinstance(raw_providers, list)
            else []
        )
        target_entry = _find_global_target_entry(global_providers, entry)

        updated_entry: dict[str, Any] = {
            "module": module_id,
            "config": _merge_edited_global_config(
                new_config, target_entry, global_providers
            ),
        }
        if entry.get("id"):
            updated_entry["id"] = entry["id"]
        if entry.get("source"):
            updated_entry["source"] = entry["source"]

        new_list = []
        replaced = False
        for p in global_providers:
            if not replaced and target_entry is not None and p is target_entry:
                new_list.append(updated_entry)
                replaced = True
            else:
                new_list.append(p)
        if not replaced:
            new_list.append(updated_entry)

        if not isinstance(global_settings.get("config"), dict):
            global_settings["config"] = {}
        global_settings["config"]["providers"] = new_list
        settings._write_scope("global", global_settings)

    if scope != "global":
        settings.select_provider_priority(
            module_id, scope, instance_id=entry.get("id"), priority=0
        )

    model = new_config.get("default_model", "")
    model_display = f" ({model})" if model else ""
    console.print(f"\n  [green]✓ Provider updated: {display}{model_display}[/green]")


def _manage_remove_provider(
    settings: AppSettings, choice: str, providers: list[dict[str, Any]]
) -> None:
    """Remove a provider from the manage loop."""
    if not providers:
        console.print("  [yellow]No providers to remove.[/yellow]")
        return
    idx = _parse_number_from_choice(choice, "r", len(providers))
    if idx is None:
        return

    entry = providers[idx]
    module = entry.get("module", "unknown")
    display = entry.get("id") or _display_name(module)

    try:
        if not Confirm.ask(f"  Remove {display}?", default=False):
            console.print("  [dim]Cancelled.[/dim]")
            return
    except (EOFError, KeyboardInterrupt):
        return

    # Remove from all scopes
    for scope in ("local", "project", "global"):
        scope_providers = settings.get_scope_provider_overrides(scope)  # type: ignore[arg-type]
        original_len = len(scope_providers)

        target_key = _provider_key(entry)
        filtered = [p for p in scope_providers if _provider_key(p) != target_key]

        if len(filtered) < original_len:
            scope_settings = settings._read_scope(scope)  # type: ignore[arg-type]
            config_section = scope_settings.get("config", {})
            if filtered:
                config_section["providers"] = filtered
            else:
                config_section.pop("providers", None)
            if config_section:
                scope_settings["config"] = config_section
            elif "config" in scope_settings:
                scope_settings.pop("config", None)
            settings._write_scope(scope, scope_settings)  # type: ignore[arg-type]

    console.print(f"\n  [green]✓ Removed provider: {display}[/green]")


def _manage_reorder_providers(
    settings: AppSettings,
    providers: list[dict[str, Any]],
    scope: Scope = "global",
) -> None:
    """Reorder provider priorities from the manage loop."""
    if len(providers) < 2:
        console.print("  [dim]Need at least 2 providers to reorder.[/dim]")
        return

    console.print("\n  Current order:")
    for i, p in enumerate(providers, 1):
        module = p.get("module", "unknown")
        display = p.get("id") or _display_name(module)
        console.print(f"    [{i}] {display}")

    try:
        order_str = Prompt.ask("  Enter new order (e.g., 2 1 3)").strip()
    except (EOFError, KeyboardInterrupt):
        return

    try:
        new_order = [int(x) for x in order_str.split()]
    except ValueError:
        console.print("  [red]Invalid input. Enter numbers separated by spaces.[/red]")
        return

    if sorted(new_order) != list(range(1, len(providers) + 1)):
        console.print(
            f"  [red]Please enter all numbers from 1 to {len(providers)}.[/red]"
        )
        return

    # Reorder and reassign priorities
    reordered = []
    for priority, num in enumerate(new_order, 1):
        entry = dict(providers[num - 1])  # shallow copy
        raw_cfg = entry.get("config")
        config = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
        config["priority"] = priority
        entry["config"] = config
        reordered.append(entry)

    if scope == "global":
        scope_settings = settings._read_scope("global")
        if not isinstance(scope_settings.get("config"), dict):
            scope_settings["config"] = {}
        scope_settings["config"]["providers"] = reordered
        settings._write_scope("global", scope_settings)
    else:
        settings.set_provider_priority_order(reordered, scope)

    console.print("\n  [green]✓ Priorities updated.[/green]")


def _manage_test_providers(
    settings: AppSettings, providers: list[dict[str, Any]]
) -> None:
    """Check catalog accessibility from the manage loop; never run inference."""
    if not providers:
        console.print("  [yellow]No providers to test.[/yellow]")
        return

    table = Table(title="Provider Test Results")
    table.add_column("Name", style="cyan")
    table.add_column("Status")
    table.add_column("Latency", justify="right")
    table.add_column("Details")

    with console.status("[dim]Checking provider catalogs...[/dim]", spinner="dots"):
        for p in providers:
            module_id = p.get("module", "unknown")
            display = p.get("id") or _display_name(module_id)
            config = p.get("config", {})

            start = time.time()
            try:
                models = get_provider_models(module_id, collected_config=config, require_catalog=True)
                elapsed = time.time() - start
                latency = f"{elapsed:.1f}s"
                model_count = len(models)
                table.add_row(
                    display,
                    "[green]✓[/green]",
                    latency,
                    f"Catalog accessible: {model_count} model(s) listed; inference not tested",
                )
            except Exception as e:
                elapsed = time.time() - start
                latency = f"{elapsed:.1f}s"
                error_msg = f"{type(e).__name__}: {e}"
                if len(error_msg) > 60:
                    error_msg = error_msg[:57] + "..."
                table.add_row(
                    display,
                    "[red]✗[/red]",
                    latency,
                    escape_markup(error_msg),
                )

    console.print(table)


@provider.command("manage")
@click.option(
    "--scope",
    default="global",
    type=click.Choice(["global", "project", "local"]),
    help="Initial write scope for settings.",
)
def provider_manage(scope: str):
    """Interactive provider management dashboard."""
    validate_scope_cli(scope)  # type: ignore[arg-type]
    _ensure_providers_ready()
    settings = _get_settings()
    provider_manage_loop(settings, scope=scope)  # type: ignore[arg-type]
