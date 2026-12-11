"""Routing matrix management commands."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import click
import yaml
from rich.console import Console
from rich.prompt import Confirm, Prompt
from rich.table import Table

from amplifier_foundation.paths.resolution import get_amplifier_home
from amplifier_foundation.model_patterns import (
    is_glob_pattern as _is_glob,
    select_model_pattern,
)
from ..lib.bundle_loader.discovery import WELL_KNOWN_BUNDLES
from ..lib.routing_provenance import resolve_matrix_origins, resolve_winning_paths
from ..lib.settings import AppSettings, Scope, get_custom_routing_dir
from ..provider_config_utils import _should_show_field
from ..provider_loader import get_provider_info, get_provider_models
from ..provider_manager import resolve_provider_entry
from ..ui.item_renderer import ItemRenderer
from ..utils.atomic_write import atomic_write_yaml
from ..ui.view_policy import resolve_view, view_flags
from ..ui.scope import (
    is_scope_change_available,
    print_scope_indicator,
    prompt_scope_change,
    validate_scope_cli,
)

console = Console()
logger = logging.getLogger(__name__)

# Single source of truth for the routing-matrix bundle URL lives in
# WELL_KNOWN_BUNDLES (discovery.py). The CLI lazy-fetches on first use so
# that `amplifier routing list` works on a clean install without requiring
# a prior `amplifier update`.
_ROUTING_BUNDLE_URI = str(WELL_KNOWN_BUNDLES["routing-matrix"]["remote"])

# Custom matrix names. Must be a subset of what hooks-routing's
# ``matrix_loader.validate_matrix_name`` accepts (``[a-z][a-z0-9_-]*``),
# otherwise the CLI saves a matrix the runtime rejects as "Invalid matrix
# ID" (e.g. "Fast" or "2x"). The 64-char cap is the CLI's own.
MATRIX_NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")

INFRASTRUCTURE_CONFIG_FIELDS = frozenset(
    {
        "base_url",
        "api_key",
        "host",
        "azure_endpoint",
        "api_version",
        "deployment_name",
        "managed_identity_client_id",
        "use_managed_identity",
        "use_default_credential",
    }
)


def _get_routing_config_fields(provider_id: str) -> list[dict[str, Any]]:
    """Get config fields from a provider that are relevant for routing matrix candidates.

    Filters out secrets (API keys) and infrastructure fields (base_url, endpoints).
    Returns only model-behavior fields (reasoning_effort, 1M context, prompt caching, etc.).

    Returns empty list if provider info is unavailable.
    """
    info = get_provider_info(provider_id)
    config_fields = info.get("config_fields", []) if info else []
    return [
        field
        for field in config_fields
        if field.get("field_type") != "secret"
        and field.get("id") not in INFRASTRUCTURE_CONFIG_FIELDS
    ]


def _get_settings() -> AppSettings:
    """Get AppSettings instance. Extracted for testability."""
    return AppSettings()


def _ensure_routing_bundle_cached() -> None:
    """Fetch the routing-matrix bundle into the cache if not yet present.

    Called lazily from _discover_matrix_files() so `amplifier routing list`
    works on a clean install without requiring the user to run
    `amplifier update` first. FoundationGitSource.resolve() is a sync
    wrapper that is safe to call from a synchronous CLI command (it spawns
    a ThreadPoolExecutor internally if an event loop is already running).

    Failures are reported both to the debug log and visibly to the user so
    that a silent blocking clone followed by a silent empty list can never
    happen.
    """
    from ..lib.bundle_loader.resolvers import FoundationGitSource

    try:
        FoundationGitSource(_ROUTING_BUNDLE_URI).resolve()
    except Exception as e:
        logger.warning("Could not fetch routing-matrix bundle: %s", e)
        console.print(f"[yellow]Could not fetch routing-matrix bundle: {e}[/yellow]")


def _discover_matrix_files(*, fetch: bool = True) -> list[Path]:
    """Discover available routing matrix YAML files.

    Looks in:
    1. ~/.amplifier/cache/amplifier-bundle-routing-matrix-*/routing/*.yaml (bundle)
    2. ~/.amplifier/routing/*.yaml (custom user matrices)

    On a clean install where the bundle is not yet cached, this lazily
    fetches the routing-matrix bundle on first use. That makes `amplifier
    routing list` work out of the box instead of silently returning an
    empty list and telling the user to run a different command.

    Pass ``fetch=False`` for a pure, offline filesystem scan: the bundle is
    never fetched (no network, no console output) and only already-cached
    and custom matrices are returned. For non-interactive callers (e.g. a
    settings UI) that must not block on, or trigger, a download.
    """
    files: list[Path] = []

    # Bundle cache matrices (lazy-fetch on first use)
    cache_base = get_amplifier_home() / "cache"
    bundle_dirs = (
        list(cache_base.glob("amplifier-bundle-routing-matrix-*"))
        if cache_base.exists()
        else []
    )
    if not bundle_dirs and fetch:
        # First run on a clean install — fetch the bundle with visible feedback.
        # This can take 5-30s on a slow network so we must NOT block silently.
        console.print("[dim]Fetching routing-matrix bundle...[/dim]")
        _ensure_routing_bundle_cached()
        bundle_dirs = (
            list(cache_base.glob("amplifier-bundle-routing-matrix-*"))
            if cache_base.exists()
            else []
        )

    for bundle_dir in bundle_dirs:
        routing_dir = bundle_dir / "routing"
        if routing_dir.is_dir():
            files.extend(routing_dir.glob("*.yaml"))

    # Custom user matrices (single source of truth: get_custom_routing_dir())
    custom_dir = get_custom_routing_dir()
    if custom_dir.is_dir():
        files.extend(custom_dir.glob("*.yaml"))

    return sorted(files)


def _load_matrix(path: Path) -> dict[str, Any] | None:
    """Load and parse a matrix YAML file."""
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return None


def _load_all_matrices_with_paths(
    matrix_files: list[Path],
    origins: Mapping[str, Any] | None = None,
) -> dict[str, tuple[dict[str, Any], Path]]:
    """Load one row per matrix: file stem -> (data, the file that wins).

    Keyed by **file stem**, and the file behind each row is the one
    ``resolve_matrix_source()`` would load. Both halves of that sentence are
    the fix; the previous implementation was::

        matrices: dict[str, tuple[dict[str, Any], Path]] = {}
        for path in matrix_files:
            data = _load_matrix(path)
            if data and "name" in data:
                matrices[data["name"]] = (data, path)

    which keyed on the ``name:`` field *inside* each YAML and let the LAST
    file in ``sorted(_discover_matrix_files())`` overwrite the entry. Neither
    half matches the loader:

    * hooks-routing resolves ``f"{matrix_name}.yaml"`` -- by **file stem**. A
      file whose internal ``name:`` disagrees with its stem was listed under a
      name the loader can never resolve: listable, not loadable.
    * hooks-routing takes the **first** hit in ``[*custom_routing_dirs,
      bundle routing/]``. Last-write-wins agreed with that only because
      ``sorted()`` happens to put ``~/.amplifier/cache/...`` before
      ``~/.amplifier/routing/...``.

    Only the winning file is parsed into the row, so a shadowed file can never
    supply the description, ``updated:`` date or compatibility count shown for
    a matrix. A stem whose winner is unparseable is dropped entirely rather
    than falling back to a file the loader would not read.

    A row survives on exactly the loader's own terms: ``load_matrix()`` accepts
    any file that parses to a mapping (``"Matrix file must contain a YAML
    mapping"``) and ``validate_matrix()`` asks for ``general``/``fast`` roles.
    **Neither reads the YAML's ``name:`` field** -- as of routing-matrix
    ``972b0ce``, ``matrix_loader.py`` and ``resolver_class.py`` contain no read
    of it at all. This function used to require it anyway::

        if data and "name" in data:
            matrices[stem] = (data, path)

    which made a matrix the runtime loads and routes through invisible here:
    absent from ``list`` (contributing to neither the active nor the disabled
    count) and "not found" in ``show``. Measured on a live host with
    ``routing.matrix = anthropic-knob-consistent`` in effect and 13 agents
    routing through it, the CLI reported ``Matrix 'anthropic-knob-consistent'
    not found`` and ``0 active, 9 disabled`` -- the opposite of the truth, from
    the tool an operator reaches for precisely when routing is misbehaving.

    ``name:`` is CLI-facing metadata. It is reported when it disagrees with the
    stem (see :func:`_print_name_stem_note`), and never decides existence.

    Args:
        matrix_files: Every discovered matrix file.
        origins: Result of ``resolve_matrix_origins()``, if already computed.

    Returns:
        ``{stem: (parsed_yaml, winning_path)}``.
    """
    winners = resolve_winning_paths(matrix_files, origins)

    matrices: dict[str, tuple[dict[str, Any], Path]] = {}
    for stem, path in winners.items():
        data = _load_matrix(path)
        # The loader's rule, not ours: a non-empty YAML mapping. An empty or
        # non-mapping file raises in load_matrix(), so it has no runtime
        # identity to report and must not gain a row here either.
        if isinstance(data, dict) and data:
            matrices[stem] = (data, path)
    return matrices


def _load_all_matrices(matrix_files: list[Path]) -> dict[str, dict[str, Any]]:
    """Load all matrix files into a stem -> data dict.

    The key is the file stem because that is the string every consumer of this
    dict compares against ``settings.routing.matrix`` -- and that setting is
    what hooks-routing appends ``.yaml`` to. Keying on the YAML's internal
    ``name:`` made ``amplifier routing use <name>`` able to write a value the
    loader cannot resolve.
    """
    return {
        name: data
        for name, (data, _) in _load_all_matrices_with_paths(matrix_files).items()
    }


def load_matrices(*, fetch: bool = True) -> dict[str, tuple[dict[str, Any], Path]]:
    """Every matrix the runtime could load: ``{stem: (data, winning_path)}``.

    Public wrapper over ``_discover_matrix_files`` +
    ``_load_all_matrices_with_paths`` -- same keys, rows and winner selection
    as ``amplifier routing list``. ``fetch=False`` never fetches the
    routing-matrix bundle (no network, no console output) and returns only
    already-cached and custom matrices; use it from non-interactive callers.
    """
    return _load_all_matrices_with_paths(_discover_matrix_files(fetch=fetch))


def _declared_name(data: Mapping[str, Any]) -> str:
    """The ``name:`` field inside a matrix YAML (may differ from its stem)."""
    return str(data.get("name", ""))


def _disagreeing_name(data: Mapping[str, Any], stem: str) -> str | None:
    """The declared ``name:`` when it is present AND differs from *stem*.

    ``None`` covers both "agrees" and "not declared at all", which are the two
    cases an operator must not be warned about. Absence is not disagreement:
    the runtime never reads ``name:``, so a file without one is entirely
    ordinary, and a warning there would send someone looking for a problem
    that does not exist -- the same wasted trip the "not found" message caused.
    """
    if "name" not in data:
        return None
    declared = _declared_name(data)
    return declared if declared != stem else None


def _print_matrix_not_found(
    matrix_name: str,
    loaded: Mapping[str, tuple[dict[str, Any], Path]],
) -> None:
    """Report an unknown matrix, and rescue the ``name:``-vs-filename case.

    Rows are keyed by file stem because that is what hooks-routing resolves.
    A user who read the old listing (keyed by the YAML's internal ``name:``)
    may type that name instead; rather than the bare "not found" they get told
    which filename actually carries it.
    """
    available = ", ".join(sorted(loaded.keys())) if loaded else "none"
    console.print(
        f"[red]Matrix '{matrix_name}' not found.[/red] Available: {available}"
    )

    by_declared = [
        stem
        for stem, (data, _) in loaded.items()
        if _declared_name(data) == matrix_name
    ]
    if by_declared:
        console.print(
            f"[yellow]'{matrix_name}' is the 'name:' inside "
            f"{', '.join(sorted(by_declared))}.yaml — routing resolves by "
            f"filename, so use: {sorted(by_declared)[0]}[/yellow]"
        )


def _print_name_stem_note(mismatched: list[tuple[str, str]]) -> None:
    """Report every row whose YAML ``name:`` disagrees with its filename.

    Silent on the normal case, so an agreeing tree's output is unchanged.
    """
    if not mismatched:
        return

    count = len(mismatched)
    noun = "matrix declares a" if count == 1 else "matrices declare a"
    console.print(
        f"[yellow]⚠ {count} {noun} 'name:' that differs from its filename — "
        f"routing resolves by filename:[/yellow]"
    )
    for stem, declared in mismatched:
        console.print(
            f"    [green]resolves as[/green]  {stem}"
            f"    [dim](file says name: {declared})[/dim]",
            soft_wrap=True,
        )
    console.print()


def _display_path(path: Path) -> str:
    """Render a path with ``~`` for the home directory, for readable output.

    The ``~/`` abbreviation is a POSIX-style spelling, so the remainder is
    rendered with forward slashes on every platform (``as_posix``). Without
    that, Windows produced the mixed form ``~/.amplifier\\routing\\openai.yaml``
    -- the separator switched mid-path -- in `routing list`/`show` output and
    in the JSON ``matrix_file`` field, which the CLI's own help text spells as
    ``~/.amplifier/routing/...``. A path outside the home directory is
    returned as-is, in its native form, because it is not being abbreviated.
    """
    try:
        return f"~/{path.relative_to(Path.home()).as_posix()}"
    except ValueError:
        return str(path)


def _shadow_label(origin: Any) -> str:
    """Short marker text naming what kind of file this matrix suppresses."""
    sources = sorted({src for _, src in origin.shadowed})
    return "/".join(sources) if sources else "matrix"


def _print_shadowing_footer(shadowed: list[tuple[str, Any]]) -> None:
    """Print the shadowing relationships: winner path, then what it suppresses.

    Only called when at least one matrix is shadowed, so an unshadowed host
    sees exactly the output it saw before.
    """
    if not shadowed:
        return

    count = len(shadowed)
    noun = "matrix is" if count == 1 else "matrices are"
    console.print(
        f"[yellow]⚠ {count} {noun} shadowed — only the 'in use' file is loaded:[/yellow]"
    )
    for name, origin in shadowed:
        console.print(f"  [bold]{name}[/bold]")
        _print_origin_paths(origin)
    console.print()


def _print_origin_paths(origin: Any) -> None:
    """Print the winning path, then each path it suppresses, one per line.

    ``soft_wrap`` keeps Rich from reflowing a long absolute path into the
    middle of the label column.
    """
    winner = _display_path(origin.path) if origin.path else "(none)"
    console.print(f"    [green]in use[/green]      {winner}", soft_wrap=True)
    for path, source in origin.shadowed:
        console.print(
            f"    [red]suppressed[/red]  {_display_path(path)}  [dim]({source})[/dim]",
            soft_wrap=True,
        )


def _provider_family_aliases() -> dict[str, tuple[str, ...]]:
    """The routing hook's family-alias table, or ``{}`` if the hook isn't importable.

    Read from the hook module itself so this display can never disagree with
    what the resolver actually does at routing time -- the table has exactly
    one home. The hook is editable-installed from the bundle cache, so the
    import succeeds on any host that has ever loaded the routing-matrix
    bundle; on a clean install before that first fetch it degrades to "no
    aliases", which is the pre-alias behaviour, not an error.
    """
    try:
        from amplifier_module_hooks_routing.resolver import PROVIDER_FAMILY_ALIASES
    except Exception:  # pragma: no cover - import environment dependent
        return {}
    return dict(PROVIDER_FAMILY_ALIASES)


def _get_configured_provider_types(settings: AppSettings) -> set[str]:
    """Get the set of configured provider identifiers a matrix candidate may reference.

    Includes both the bare module type (without 'provider-' prefix) AND each
    provider's instance `id:`, when set. Matrix candidates can legitimately
    reference a provider either way -- by bare module type (single-instance
    providers) or by instance id (multi-instance disambiguation, e.g. two
    provider-chat-completions entries named "qwen-3.6" and "ornith") -- and
    both forms must be recognized as "configured" here to match how
    find_provider_by_type() resolves candidates at actual routing time.

    ALSO includes every family name a configured module SATISFIES via the
    hook's ``PROVIDER_FAMILY_ALIASES``. ``openai-chatgpt`` (the ChatGPT-
    subscription backend) satisfies ``provider: openai`` at routing time, so a
    ChatGPT-only user must see the openai candidates as configured here too --
    before this, `routing show` told exactly that user "not configured" for
    every openai role while the session routed them fine.

    E.g., {'anthropic', 'openai', 'github-copilot', 'ornith', 'qwen-3.6'}
    """
    providers = settings.get_provider_overrides(trusted_only=True)
    types: set[str] = set()
    for p in providers:
        module = p.get("module", "")
        if module.startswith("provider-"):
            types.add(module.removeprefix("provider-"))
        else:
            types.add(module)
        provider_id = p.get("id")
        if provider_id:
            types.add(provider_id)

    # A configured alias module satisfies its canonical family name.
    for canonical, aliases in _provider_family_aliases().items():
        if any(alias in types for alias in aliases):
            types.add(canonical)
    return types


def _check_compatibility(
    matrix_data: dict[str, Any], provider_types: set[str]
) -> tuple[int, int]:
    """Check how many roles have at least one matching provider.

    Returns (covered_count, total_count).
    """
    roles = matrix_data.get("roles", {})
    total = len(roles)
    covered = 0
    for _role_name, role_config in roles.items():
        candidates = role_config.get("candidates", [])
        for candidate in candidates:
            if candidate.get("provider") in provider_types:
                covered += 1
                break
    return covered, total


def _best_glob_match(pattern: str, models: list[str]) -> str | None:
    """Use Foundation's public matcher, whether or not the hook is installed."""
    return select_model_pattern(pattern, models)


# Wall-clock cap on ONE provider's live model listing, in seconds.
#
# Why a cap and not just "let it fail": a provider with no usable credentials
# does not fail fast -- provider-anthropic, for one, retries list_models() up
# to 5 times with backoff (its __init__.py: max_retries=5), which measured at
# ~35s per provider. `show` is a display command; a user with one dead key
# must not wait half a minute per role for it. Anything that misses the cap is
# reported as UNVERIFIED, exactly like a provider that could not be listed at
# all. Override with AMPLIFIER_ROUTING_LIST_TIMEOUT (seconds) when a slow but
# healthy backend needs more.
_LIVE_LIST_TIMEOUT_S = 6.0


def _list_models_bounded(selector: str, settings: AppSettings) -> list[str] | None:
    """`_list_models_for_provider` with a hard wall-clock cap.

    Runs the listing on a worker thread and abandons it on timeout. The thread
    is left to finish on its own (``shutdown(wait=False)``) -- for a CLI that
    is about to exit that is the right trade, and it cannot leak into the
    process's own event loop because the listing helper builds its own.
    Returns ``None`` on timeout, the same "could not list" value the helper
    itself uses for every other failure.
    """
    import concurrent.futures
    import os

    try:
        timeout = float(
            os.environ.get("AMPLIFIER_ROUTING_LIST_TIMEOUT", _LIVE_LIST_TIMEOUT_S)
        )
    except ValueError:
        timeout = _LIVE_LIST_TIMEOUT_S
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(_list_models_for_provider, selector, settings)
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        logger.debug(
            "list_models() for %r exceeded %.1fs; treating as unverified",
            selector,
            timeout,
        )
        return None
    except Exception:
        return None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


class LiveModels:
    """Memoized live ``list_models()`` per matrix provider name, for `show`.

    WHY `show` NEEDS THIS. "Configured" is a property of the PROVIDER; a
    candidate's model is a GLOB that must also match something that provider
    actually lists. `show` used to mark a candidate active on provider presence
    alone, so it claimed models the session could not serve -- measured
    2026-09-07 in a DTU with only `gpt-5.6-terra` configured: `fast -> *
    openai / gpt-?.?-luna <- active`, a model nothing would resolve.

    One ``list_models()`` per DISTINCT matrix provider name, fetched lazily
    (only for candidates that are actually evaluated) and memoized across
    roles, so a typical matrix costs a handful of calls, not one per candidate.
    Alias-aware: a `provider: openai` candidate lists models from whichever
    openai-family backend is configured, canonical first -- the same
    preference the resolver applies.

    Honest about what it could not check: a provider whose list could not be
    fetched (offline, no key, module not installed) is UNVERIFIED,
    never "no match". Unverified candidates render exactly as before this
    class existed, and `show` names them once in a footer.
    """

    def __init__(self, settings: AppSettings) -> None:
        self._settings = settings
        self._cache: dict[str, list[str] | None] = {}
        self.unverified: set[str] = set()

    def _configured_selector(self, provider: str) -> str | None:
        """The configured provider (type or instance) a candidate name resolves to.

        Canonical name first, then its family aliases -- mirrors the resolver.
        Checks against the RAW configured names (module types + instance ids),
        not the alias-expanded set `_get_configured_provider_types` returns:
        with only `openai-chatgpt` configured that set contains "openai" too,
        and listing models from a provider entry that does not exist would
        silently return [] and mark every openai candidate unverified.
        """
        raw: set[str] = set()
        for p in self._settings.get_provider_overrides(trusted_only=True):
            module = str(p.get("module", ""))
            raw.add(module.removeprefix("provider-"))
            if p.get("id"):
                raw.add(str(p["id"]))
        for name in (provider, *_provider_family_aliases().get(provider, ())):
            if name in raw:
                return name
        return None

    def models_for(self, provider: str) -> list[str] | None:
        if provider in self._cache:
            return self._cache[provider]
        selector = self._configured_selector(provider)
        models: list[str] | None = None
        if selector is not None:
            models = _list_models_bounded(selector, self._settings)
        if models is None:
            self.unverified.add(provider)
        self._cache[provider] = models
        return models

    def resolve(self, provider: str, model: str) -> tuple[str, str | None]:
        """Return ``(status, resolved_id)``.

        status is ``"active"`` (an exact name, or a glob with a live match),
        ``"no-match"`` (a glob that matches nothing the provider lists), or
        ``"unverified"`` (the list could not be fetched -- treated as active,
        exactly as before, and named in the footer).
        """
        if not _is_glob(model):
            # The resolver passes exact names straight to the API without
            # consulting list_models(); so does this.
            return "active", model
        models = self.models_for(provider)
        if models is None:
            return "unverified", None
        best = _best_glob_match(model, models)
        return ("active", best) if best else ("no-match", None)

    def print_footer(self) -> None:
        if not self.unverified:
            return
        console.print(
            f"\n[dim]Model lists not fetched for: {', '.join(sorted(self.unverified))} "
            f"-- their globs are shown as configured but not verified live.[/dim]"
        )


# Backward-compatible private alias; internal code and tests keep using it.
_LiveModels = LiveModels


def _resolve_role(
    role_config: dict[str, Any],
    provider_types: set[str],
    live: _LiveModels | None = None,
) -> tuple[str | None, str | None]:
    """Resolve a role to its first matching candidate.

    Returns (model_pattern, provider_type) or (None, None) if unresolvable.
    With *live*, a configured candidate whose glob matches no live model is
    skipped -- the resolver would skip it too -- so the winner shown is the
    winner the session gets. Without *live* (the compatibility counts in
    `routing list`, which must stay offline-fast) this is provider-presence
    only, byte-identical to before.
    """
    candidates = role_config.get("candidates", [])
    for candidate in candidates:
        provider = candidate.get("provider", "")
        if provider not in provider_types:
            continue
        model = candidate.get("model", "?")
        if live is not None and live.resolve(provider, model)[0] == "no-match":
            continue
        return model, provider
    return None, None


# ============================================================
# Command group
# ============================================================


@click.group("routing")
def routing_group():
    """Manage model routing matrices."""
    pass


# ============================================================
# Task 13: routing list
# ============================================================


@routing_group.command("list")
@view_flags
def routing_list(compact: bool, detailed: bool, fmt: str):
    """List available routing matrices with compatibility indicators."""
    settings = _get_settings()
    matrix_files = _discover_matrix_files()

    if not matrix_files:
        console.print("[yellow]No routing matrices found.[/yellow]")
        console.print(
            "[dim]Run 'amplifier update' to fetch the routing-matrix bundle.[/dim]"
        )
        return

    # Shadowing provenance, derived from hooks-routing's own
    # resolve_matrix_source() -- never from a search order re-derived here.
    # An empty dict means "provenance unknown" (bundle too old / unreachable),
    # NOT "nothing is shadowed", so no marker is drawn in that case.
    # It is resolved BEFORE the matrices are loaded because it also decides
    # which file each row is loaded FROM.
    origins = resolve_matrix_origins(matrix_files)

    loaded = _load_all_matrices_with_paths(matrix_files, origins)
    if not loaded:
        console.print("[yellow]No valid routing matrices found.[/yellow]")
        return

    routing_config = settings.get_routing_config(trusted_only=True)
    active_matrix = routing_config.get("matrix", "balanced")
    provider_types = _get_configured_provider_types(settings)
    view = resolve_view(
        ("routing", "list"), compact_flag=compact, detailed_flag=detailed
    )
    renderer = ItemRenderer(console)

    items: list[dict[str, Any]] = []
    shadowed: list[tuple[str, Any]] = []
    mismatched: list[tuple[str, str]] = []
    for name, (data, source_path) in sorted(loaded.items()):
        is_active = name == active_matrix
        description = data.get("description", "")
        updated = str(data.get("updated", ""))

        compat_str = "no providers"
        if provider_types:
            covered, total = _check_compatibility(data, provider_types)
            compat_str = f"{covered}/{total} roles"

        origin = origins.get(source_path.stem)
        is_shadowing = origin is not None and origin.is_shadowed
        declared = _disagreeing_name(data, name)
        name_disagrees = declared is not None

        config_summary: dict[str, Any] = {
            "description": description,
            "compatibility": compat_str,
            "updated": updated,
        }
        item: dict[str, Any] = {
            "name": ("→ " if is_active else "  ")
            + name
            + (f"  ⚠ shadows {_shadow_label(origin)}" if is_shadowing else "")
            + (f"  ⚠ file says name: {declared}" if name_disagrees else ""),
            "enabled": is_active,
            "behaviors": ["active" if is_active else "available"],
            "config_summary": config_summary,
        }
        # The row key is the file stem -- what hooks-routing resolves and what
        # `routing use` must write. `declared_name` is reported alongside so a
        # disagreement is visible instead of silently keying on the wrong one.
        item["matrix_file"] = _display_path(source_path)
        if declared is not None:
            mismatched.append((name, declared))
            config_summary["declared_name"] = declared

        if is_shadowing:
            shadowed.append((name, origin))
            config_summary["shadows"] = ", ".join(
                _display_path(p) for p, _ in origin.shadowed
            )
            # Provenance payload, verbatim from hooks-routing's MatrixSource.
            item["routing_source"] = origin.to_dict()

        items.append(item)

    if fmt == "json":
        renderer.render_json(items)
        return

    renderer.render(
        items, view=view, category="routing", section_title="routing matrices"
    )
    _print_shadowing_footer(shadowed)
    _print_name_stem_note(mismatched)


# ============================================================
# Task 14: routing use
# ============================================================


@routing_group.command("use")
@click.argument("matrix_name")
@click.option(
    "--scope",
    default="global",
    type=click.Choice(["global", "project", "local"]),
    help="Settings scope to write to.",
)
def routing_use(matrix_name: str, scope: str):
    """Select a routing matrix."""
    validate_scope_cli(scope)
    settings = _get_settings()
    matrix_files = _discover_matrix_files()
    loaded = _load_all_matrices_with_paths(matrix_files)
    matrices = {name: data for name, (data, _) in loaded.items()}

    if matrix_name not in matrices:
        _print_matrix_not_found(matrix_name, loaded)
        return

    settings.set_routing_matrix(matrix_name, scope=cast(Scope, scope))
    console.print(
        f"[green]✓ Routing matrix set to '{matrix_name}' ({scope} scope)[/green]"
    )

    # Show the effective resolution as a preview
    _show_matrix_resolution(matrices[matrix_name], settings, matrix_name)


# ============================================================
# Task 15: routing show
# ============================================================


@routing_group.command("show")
@click.argument("matrix_name", required=False)
@view_flags
def routing_show(matrix_name: str | None, compact: bool, detailed: bool, fmt: str):
    """Show effective model routing for each role.

    Default view shows the resolved role-to-model mapping.
    Use --detailed to show the full candidate waterfall for each role.
    """
    settings = _get_settings()
    matrix_files = _discover_matrix_files()
    origins = resolve_matrix_origins(matrix_files)
    loaded = _load_all_matrices_with_paths(matrix_files, origins)
    matrices = {name: data for name, (data, _) in loaded.items()}

    if not matrices:
        console.print("[yellow]No routing matrices found.[/yellow]")
        return

    # Determine which matrix to show
    if matrix_name is None:
        routing_config = settings.get_routing_config(trusted_only=True)
        matrix_name = routing_config.get("matrix", "balanced")

    if matrix_name not in matrices:
        _print_matrix_not_found(matrix_name, loaded)
        return

    view = resolve_view(
        ("routing", "show"), compact_flag=compact, detailed_flag=detailed
    )
    matrix_data, source_path = loaded[matrix_name]
    origin = origins.get(source_path.stem)

    if fmt == "json":
        renderer = ItemRenderer(console)
        payload: dict[str, Any] = {"matrix": matrix_name, "data": matrix_data}
        payload["matrix_file"] = _display_path(source_path)
        if origin is not None and origin.is_shadowed:
            payload["routing_source"] = origin.to_dict()
        renderer.render_json(payload)
        return

    _print_shadowing_note(origin)
    declared = _disagreeing_name(matrix_data, matrix_name)
    if declared is not None:
        _print_name_stem_note([(matrix_name, declared)])

    # detailed view → full waterfall; regular/compact → resolved routing.
    # `matrix_name` is the file stem the runtime resolved, so the heading names
    # the identity in effect rather than the YAML's own `name:` field.
    if view == "detailed":
        _show_matrix_details(matrix_data, settings, matrix_name)
    else:
        _show_matrix_resolution(matrix_data, settings, matrix_name)


def _print_shadowing_note(origin: Any) -> None:
    """Name the file in use and what it suppresses, for one matrix.

    Prints nothing at all when the matrix is not shadowed (or when provenance
    is unavailable), so unshadowed output is unchanged.
    """
    if origin is None or not origin.is_shadowed:
        return

    console.print(
        f"\n[yellow]⚠ '{origin.name}' shadows a {_shadow_label(origin)} matrix "
        f"of the same name — only the 'in use' file is loaded:[/yellow]"
    )
    _print_origin_paths(origin)
    console.print()


def _resolved_identity(matrix_data: Mapping[str, Any], stem: str | None) -> str:
    """What to call this matrix in a heading.

    *stem* -- the file stem the runtime resolved -- wins whenever the caller
    knows it, because that is the identity in effect: it is what
    ``routing.matrix`` holds and what ``resolve_matrix_source()`` appends
    ``.yaml`` to. Titling by the YAML's own ``name:`` printed a string the
    runtime never reads, which for a file carrying no ``name:`` rendered as
    the actively misleading ``Matrix: unknown``.

    ``None`` is for the one caller with no stem to offer -- the unsaved
    working copy inside ``routing edit`` -- which keeps its previous heading.
    """
    if stem is not None:
        return stem
    return str(matrix_data.get("name", "unknown"))


def _show_matrix_resolution(
    matrix_data: dict[str, Any],
    settings: AppSettings,
    stem: str | None = None,
) -> None:
    """Display a role-by-role resolution table for a matrix."""
    matrix_name = _resolved_identity(matrix_data, stem)
    provider_types = _get_configured_provider_types(settings)

    roles = matrix_data.get("roles", {})
    if not roles:
        console.print(f"[yellow]Matrix '{matrix_name}' has no roles defined.[/yellow]")
        return

    table = Table(title=f"Routing: {matrix_name}")
    table.add_column("Role", style="cyan")
    table.add_column("Model", style="green")
    table.add_column("Provider")

    live = _LiveModels(settings)
    rows: list[tuple[str, str, str]] = []
    with console.status(
        "[dim]Checking globs against live model lists...[/dim]", spinner="dots"
    ):
        for role_name, role_config in roles.items():
            model, provider_type = _resolve_role(role_config, provider_types, live)
            if model and provider_type:
                status, resolved = live.resolve(provider_type, model)
                shown = (
                    f"{model} → {resolved}"
                    if status == "active" and resolved and resolved != model
                    else model
                )
                rows.append((role_name, shown, provider_type))
            elif any(
                c.get("provider", "") in provider_types
                for c in role_config.get("candidates", [])
            ):
                # A provider IS configured; no candidate glob matches what it lists.
                rows.append(
                    (
                        role_name,
                        "[yellow]⚠ (no matching model)[/yellow]",
                        "[dim]-[/dim]",
                    )
                )
            else:
                rows.append(
                    (role_name, "[yellow]⚠ (no provider)[/yellow]", "[dim]-[/dim]")
                )
    for row in rows:
        table.add_row(*row)

    console.print(table)
    live.print_footer()

    # Show provider summary
    if provider_types:
        # Find primary provider (lowest integer priority number)
        providers = settings.get_provider_overrides(trusted_only=True)

        def _safe_pri(entry: dict[str, Any]) -> int:
            cfg = entry.get("config")
            if isinstance(cfg, dict):
                pri = cfg.get("priority")
                if isinstance(pri, int) and not isinstance(pri, bool):
                    return pri
            return 100

        primary = min(providers, key=_safe_pri) if providers else {}
        primary_module = primary.get("module", "") if isinstance(primary, dict) else ""
        primary_type = primary_module.removeprefix("provider-")

        provider_display = []
        for pt in sorted(provider_types):
            if pt == primary_type:
                provider_display.append(f"{pt} (★)")
            else:
                provider_display.append(pt)
        console.print(f"\n[dim]Providers: {', '.join(provider_display)}[/dim]")
    else:
        console.print(
            "\n[yellow]No providers configured. Run: amplifier provider add[/yellow]"
        )


def _show_matrix_details(
    matrix_data: dict[str, Any],
    settings: AppSettings,
    stem: str | None = None,
) -> None:
    """Display the full candidate waterfall for a routing matrix.

    Shows every candidate for each role with ★/✓/✗ indicators based on
    whether the provider is configured, and highlights the active winner.
    """
    name = _resolved_identity(matrix_data, stem)
    description = matrix_data.get("description", "")
    updated = str(matrix_data.get("updated", ""))

    # Header
    console.print(f"\n  Matrix: [bold]{name}[/bold]")
    if description:
        console.print(f"  {description}")
    if updated:
        console.print(f"  Updated: {updated}")

    provider_types = _get_configured_provider_types(settings)
    roles = matrix_data.get("roles", {})
    live = _LiveModels(settings)

    for role_name, role_config in roles.items():
        role_desc = role_config.get("description", "")
        header = f"\n  [bold cyan]{role_name}[/bold cyan]"
        if role_desc:
            header += f" — {role_desc}"
        console.print(header)

        candidates = role_config.get("candidates", [])
        winner_found = False
        any_configured = False

        for candidate in candidates:
            provider = candidate.get("provider", "")
            model = candidate.get("model", "?")
            config = candidate.get("config", {})

            # Build inline config string if present
            # Use \[ to escape the literal bracket from Rich's markup parser
            config_str = ""
            if config:
                pairs = ", ".join(f"{k}: {v}" for k, v in config.items())
                config_str = f"  [dim]\\[{pairs}][/dim]"

            is_configured = provider in provider_types
            any_configured = any_configured or is_configured
            status, resolved = (
                live.resolve(provider, model)
                if is_configured
                else ("unconfigured", None)
            )

            if status == "no-match":
                # The provider is here; nothing it lists matches this glob. The
                # resolver would fall through, and so does this display.
                line = (
                    f"    [dim]✗ {provider} / {model}[/dim]"
                    f"{config_str}  [yellow]no model matches this glob[/yellow]"
                )
            elif is_configured and not winner_found:
                winner_found = True
                tail = (
                    f" ({resolved})"
                    if status == "active" and resolved and resolved != model
                    else ""
                )
                line = (
                    f"    [green]★ {provider} / {model}[/green]"
                    f"{config_str}  [green]← active{tail}[/green]"
                )
            elif is_configured:
                line = f"    [dim]✓ {provider} / {model}[/dim]{config_str}"
            else:
                line = (
                    f"    [dim]✗ {provider} / {model}[/dim]"
                    f"{config_str}  [dim]not configured[/dim]"
                )

            console.print(line)

        if not winner_found:
            if any_configured:
                console.print(
                    "    [yellow]⚠ A provider is configured but none of its models "
                    "matches any candidate glob[/yellow]"
                )
            else:
                console.print(
                    "    [yellow]⚠ No configured provider can serve this role[/yellow]"
                )

    live.print_footer()


# ============================================================
# Task 2: routing manage — interactive dashboard
# ============================================================


def routing_manage_loop(settings: AppSettings, scope: Scope = "global") -> Scope:
    """Interactive routing management loop.

    Callable from CLI command or from init dashboard.
    Tracks current_scope internally, returns it when done.
    """
    current_scope: Scope = scope
    while True:
        # 1. Show active matrix name
        routing_config = settings.get_routing_config(trusted_only=True)
        active_matrix = routing_config.get("matrix", "balanced")
        console.print(f"\n  Active Routing Matrix: [bold]{active_matrix}[/bold]\n")
        print_scope_indicator(console, settings, current_scope)
        console.print()

        # 2. Show available matrices table
        matrix_files = _discover_matrix_files()
        matrices = _load_all_matrices(matrix_files)

        if not matrices:
            console.print("  [yellow]No routing matrices found.[/yellow]")
            console.print(
                "  [dim]Run 'amplifier update' to fetch the routing-matrix bundle.[/dim]\n"
            )
        else:
            provider_types = _get_configured_provider_types(settings)

            table = Table(title="Available Matrices")
            table.add_column("#", justify="right", width=3)
            table.add_column("", width=2)  # Arrow indicator
            table.add_column("Name", style="cyan")
            table.add_column("Description")
            table.add_column("Compatibility", justify="right")

            matrix_names = sorted(matrices.keys())
            for i, name in enumerate(matrix_names, 1):
                data = matrices[name]
                is_active = name == active_matrix
                indicator = "→" if is_active else ""
                description = data.get("description", "")

                if provider_types:
                    covered, total = _check_compatibility(data, provider_types)
                    if covered == total:
                        compat = f"[green]✓ {covered}/{total} roles[/green]"
                    elif covered > 0:
                        compat = f"[yellow]~ {covered}/{total} roles[/yellow]"
                    else:
                        compat = f"[red]✗ {covered}/{total} roles[/red]"
                else:
                    compat = "[dim]no providers[/dim]"

                name_style = "bold cyan" if is_active else "cyan"
                table.add_row(
                    str(i),
                    indicator,
                    f"[{name_style}]{name}[/{name_style}]",
                    description,
                    compat,
                )

            console.print(table)

            # 3. Show current resolution table
            if active_matrix in matrices:
                _show_matrix_resolution(
                    matrices[active_matrix], settings, active_matrix
                )

        # 4. Actions menu
        console.print("\n  Actions:")
        console.print("    \\[s] Select a different matrix (enter number)")
        console.print("    \\[v] View full details of a matrix")
        console.print("    \\[c] Create / edit custom matrix")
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
        elif choice == "w" and is_scope_change_available():
            current_scope = prompt_scope_change(console, settings, current_scope)
        elif choice.startswith("s"):
            _manage_select_matrix(settings, choice, matrices, scope=current_scope)
        elif choice.startswith("v"):
            _manage_view_matrix(settings, choice, matrices)
        elif choice == "c":
            _routing_edit_matrix(settings)


def _manage_select_matrix(
    settings: AppSettings,
    choice: str,
    matrices: dict[str, dict[str, Any]],
    scope: Scope = "global",
) -> None:
    """Select a routing matrix from the manage loop."""
    if not matrices:
        console.print("  [yellow]No matrices available.[/yellow]")
        return

    matrix_names = sorted(matrices.keys())
    num_str = choice[len("s") :].strip()
    if not num_str:
        try:
            num_str = Prompt.ask("  Enter number").strip()
        except (EOFError, KeyboardInterrupt):
            return

    try:
        num = int(num_str)
        if 1 <= num <= len(matrix_names):
            name = matrix_names[num - 1]
            settings.set_routing_matrix(name, scope=scope)
            console.print(f"\n  [green]✓ Routing matrix set to '{name}'[/green]")
        else:
            console.print(f"  [red]Invalid number. Enter 1-{len(matrix_names)}.[/red]")
    except ValueError:
        console.print("  [red]Invalid input. Enter a number.[/red]")


def _manage_view_matrix(
    settings: AppSettings,
    choice: str,
    matrices: dict[str, dict[str, Any]],
) -> None:
    """View resolution for a specific matrix from the manage loop."""
    if not matrices:
        console.print("  [yellow]No matrices available.[/yellow]")
        return

    matrix_names = sorted(matrices.keys())
    num_str = choice[len("v") :].strip()
    if not num_str:
        try:
            num_str = Prompt.ask("  Enter number").strip()
        except (EOFError, KeyboardInterrupt):
            return

    try:
        num = int(num_str)
        if 1 <= num <= len(matrix_names):
            name = matrix_names[num - 1]
            _show_matrix_details(matrices[name], settings, name)
        else:
            console.print(f"  [red]Invalid number. Enter 1-{len(matrix_names)}.[/red]")
    except ValueError:
        console.print("  [red]Invalid input. Enter a number.[/red]")


@routing_group.command("manage")
@click.option(
    "--scope",
    default="global",
    type=click.Choice(["global", "project", "local"]),
    help="Initial write scope for settings.",
)
def routing_manage(scope: str):
    """Interactive routing matrix management dashboard."""
    validate_scope_cli(scope)
    from .provider import _ensure_providers_ready

    try:
        _ensure_providers_ready()
    except SystemExit:
        pass
    settings = _get_settings()
    routing_manage_loop(settings, scope=cast(Scope, scope))


# ============================================================
# Helpers: role discovery + custom matrix saving
# ============================================================


def discover_roles_from_matrices(matrix_files: list[Path]) -> dict[str, str]:
    """Discover all unique roles and descriptions from matrix files.

    Loads each YAML file, extracts role names and descriptions.
    First description wins when a role appears in multiple matrices.

    Returns:
        Dict mapping role_name -> description.
    """
    roles: dict[str, str] = {}
    for path in matrix_files:
        data = _load_matrix(path)
        if not data:
            continue
        for role_name, role_config in data.get("roles", {}).items():
            if role_name not in roles:
                desc = role_config.get("description", "")
                roles[role_name] = desc
    return roles


def save_custom_matrix(
    name: str,
    assignments: dict[str, dict[str, str]],
    output_dir: Path,
) -> Path:
    """Save a custom routing matrix to YAML.

    Args:
        name: Matrix name (used as filename and in YAML).
        assignments: Dict of role_name -> {description, provider, model}.
        output_dir: Directory to write the YAML file.

    Returns:
        Path to the saved file.
    """
    import datetime

    output_dir.mkdir(parents=True, exist_ok=True)

    roles: dict[str, Any] = {}
    for role_name, info in assignments.items():
        roles[role_name] = {
            "description": info["description"],
            "candidates": [
                {
                    "provider": info["provider"],
                    "model": info["model"],
                },
            ],
        }

    matrix_data = {
        "name": name,
        "description": f"Custom matrix: {name}",
        "updated": datetime.date.today().isoformat(),
        "roles": roles,
    }

    output_path = output_dir / f"{name}.yaml"
    # Atomic: a routing matrix is registry state every starting session reads.
    atomic_write_yaml(output_path, matrix_data)

    return output_path


# ============================================================
# routing create — interactive matrix creator
# ============================================================


def _provider_type_name(p: dict[str, Any]) -> str:
    """Strip the 'provider-' prefix from a provider entry's module name."""
    module = p.get("module", "")
    return (
        module.removeprefix("provider-") if module.startswith("provider-") else module
    )


def _get_provider_names(settings: AppSettings) -> list[str]:
    """Get list of provider selectors for routing matrix candidates.

    Returns the short module type name (e.g. ``"anthropic"``) when exactly
    one instance of that module is configured -- the common case, and what
    the routing matrix resolver's type-name mode
    (``find_provider_by_type()``) expects.

    When MULTIPLE instances of the same module are configured (e.g. two
    ``provider-chat-completions`` entries with distinct ``id:`` values, such
    as ``qwen-3.6`` and ``ornith``), the bare type name is ambiguous: the
    routing matrix resolver has no way to tell which mounted instance a
    candidate naming just ``"chat-completions"`` should target, and would
    silently resolve to whichever instance happens to be mounted under that
    key. In that case each instance's ``id:`` is returned instead, so a
    saved matrix (see ``save_custom_matrix()``) can address the exact
    instance via ``find_provider_by_type()``'s instance-ID mode.
    """
    providers = settings.get_provider_overrides(trusted_only=True)

    # Count instances per module type first so ambiguous (multi-instance)
    # types can be told apart from the common single-instance case.
    type_counts: dict[str, int] = {}
    for p in providers:
        name = _provider_type_name(p)
        if name:
            type_counts[name] = type_counts.get(name, 0) + 1

    seen: set[str] = set()
    names: list[str] = []
    for p in providers:
        name = _provider_type_name(p)
        if not name:
            continue
        # Ambiguous (2+ instances of the same module): prefer the instance
        # id, which is what makes the provider addressable in a matrix.
        # Falls back to the type name if the instance has no id set -- a
        # config the CLI can't disambiguate any further than before.
        selector = p.get("id") or name if type_counts[name] > 1 else name
        if selector not in seen:
            seen.add(selector)
            names.append(selector)
    return names


def _resolve_provider_module(provider_selector: str, settings: AppSettings) -> str:
    """Resolve a provider selector (type name or instance id) to its module id.

    ``_get_provider_names()`` may return an instance id (e.g. ``"ornith"``)
    instead of a module type name when multiple instances of one module are
    configured. Model-listing helpers (``get_provider_models()``,
    ``get_provider_info()``) need the actual module id (e.g.
    ``"provider-chat-completions"``) to load the right provider
    implementation -- passing the instance id straight through as
    ``f"provider-{selector}"`` would look for a nonexistent
    ``provider-ornith`` module.

    Returns the module id with a ``provider-`` prefix. Falls back to
    treating ``provider_selector`` as the type name itself when no matching
    settings entry is found (preserves prior behavior for callers without a
    matching provider override, e.g. defaults with no explicit config).
    """
    for p in settings.get_provider_overrides(trusted_only=True):
        module = p.get("module", "")
        if not module:
            continue
        if (
            p.get("id") == provider_selector
            or _provider_type_name(p) == provider_selector
        ):
            return module if module.startswith("provider-") else f"provider-{module}"
    return (
        f"provider-{provider_selector}"
        if not provider_selector.startswith("provider-")
        else provider_selector
    )


def _get_provider_config(
    provider_name: str, settings: AppSettings
) -> dict[str, Any] | None:
    """Look up the stored config dict for a provider by type name, module name,
    or instance id.

    Accepts the short type name (e.g. ``"anthropic"``), the full module name
    (e.g. ``"provider-anthropic"``), or an instance ``id:`` (e.g.
    ``"ornith"`` -- the selector _get_provider_names() returns for one of
    multiple configured instances of the same module).  Returns the
    provider's ``config`` sub-dict, or ``None`` if no matching provider is
    found.

    Delegates matching (including ambiguous-instance priority tie-break) to
    the shared resolve_provider_entry() -- see provider_manager.py.
    """
    entry = resolve_provider_entry(
        settings.get_provider_overrides(trusted_only=True), provider_name
    )
    if entry is None:
        return None
    return entry.get("config", {})


def _build_model_cache(
    provider_names: list[str], settings: AppSettings
) -> dict[str, list]:
    """Fetch models for all providers upfront. Returns provider_name → [ModelInfo]."""
    model_cache: dict[str, list] = {}
    with console.status(
        "[dim]Fetching models for all providers...[/dim]", spinner="dots"
    ):
        for pname in provider_names:
            try:
                cfg = _get_provider_config(pname, settings)
                # pname may be an instance id (e.g. "ornith") when multiple
                # instances of one module are configured -- resolve to the
                # actual module id so the right provider implementation is
                # loaded for model listing. The cache stays keyed by the
                # original pname so downstream lookups by display name work.
                provider_id = _resolve_provider_module(pname, settings)
                models = get_provider_models(provider_id, collected_config=cfg)
                model_cache[pname] = models
            except Exception:
                model_cache[pname] = []
    for pname in provider_names:
        count = len(model_cache[pname])
        if count:
            console.print(f"  [green]✓[/green] {pname}: {count} model(s)")
        else:
            console.print(f"  [yellow]✗[/yellow] {pname}: could not fetch models")
    console.print()
    return model_cache


def _list_models_for_provider(
    provider_name: str, settings: AppSettings | None = None
) -> list[str] | None:
    """List available models for a provider. Returns model name strings.

    If settings is provided, looks up the provider's config (API keys, base_url, etc.)
    and passes it to get_provider_models for authenticated model listing.
    """
    try:
        from ..provider_loader import get_provider_models

        collected_config = (
            _get_provider_config(provider_name, settings) if settings else None
        )
        # provider_name may be an instance id (e.g. "ornith") when multiple
        # instances of one module are configured -- resolve to the actual
        # module id so the right provider implementation is loaded.
        provider_id = (
            _resolve_provider_module(provider_name, settings)
            if settings
            else (
                f"provider-{provider_name}"
                if not provider_name.startswith("provider-")
                else provider_name
            )
        )
        models = get_provider_models(
            provider_id, collected_config=collected_config, require_catalog=True
        )
        # ModelInfo's identifier is `.id`, not `.name`. This helper had no
        # caller until `_LiveModels` arrived, so the old `getattr(m, "name",
        # m)` -- which fell through to str(m) and returned the whole dataclass
        # repr (`"id='gpt-5.6-terra' display_name=..."`) -- went unnoticed: a
        # list of reprs matches no glob, and every live-verified candidate
        # showed "no model matches". Measured on this host, 2026-09-07.
        return [
            str(getattr(m, "id", None) or getattr(m, "name", None) or m) for m in models
        ]
    except Exception:
        return None


def _prompt_provider_and_model(
    role_name: str,
    role_desc: str,
    provider_names: list[str],
    settings: AppSettings | None = None,
    model_cache: dict[str, list] | None = None,
) -> tuple[str, str] | None:
    """Prompt user to select a provider and model for a role.

    Returns (provider, model) or None if skipped.
    """
    console.print(f"\n  [bold cyan]{role_name}[/bold cyan]: {role_desc}")

    # Show providers as numbered list + skip option
    for i, pname in enumerate(provider_names, 1):
        console.print(f"    [{i}] {pname}")
    console.print("    \\[s] Skip")

    try:
        choice = Prompt.ask("    Provider", default="s").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return None

    if choice == "s":
        return None

    try:
        idx = int(choice)
        if idx < 1 or idx > len(provider_names):
            console.print("    [red]Invalid choice.[/red]")
            return None
        provider = provider_names[idx - 1]
    except ValueError:
        console.print("    [red]Invalid choice.[/red]")
        return None

    # Get cached models (raw ModelInfo objects) or None
    cached_models = model_cache.get(provider) if model_cache else None

    # Look up provider config from settings for authenticated model fetching
    provider_config = _get_provider_config(provider, settings) if settings else None

    from ..provider_config_utils import _prompt_model_selection

    # provider may be an instance id (e.g. "ornith") when multiple instances
    # of one module are configured -- resolve to the actual module id so the
    # right provider implementation is loaded for model listing.
    provider_id = (
        _resolve_provider_module(provider, settings)
        if settings
        else (
            f"provider-{provider}" if not provider.startswith("provider-") else provider
        )
    )
    selected = _prompt_model_selection(
        provider_id,
        default_model=None,
        collected_config=provider_config,
        models=cached_models,
    )

    if selected is None:  # Ctrl-C or cancel
        return None

    model = selected

    if not model:
        return None

    return provider, model


def _edit_role(
    role_name: str,
    role_desc: str,
    provider_names: list[str],
    settings: AppSettings,
    model_cache: dict[str, list] | None = None,
    current_candidate: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Edit a routing matrix role: pick provider, model, and config.

    Args:
        role_name: Name of the role being edited (e.g., "security-audit")
        role_desc: Description of the role
        provider_names: List of configured provider type names
        settings: AppSettings instance for config lookup
        model_cache: Pre-fetched ModelInfo objects per provider (from upfront cache)
        current_candidate: Existing candidate dict if editing (for defaults).
            Has keys: provider, model, config

    Returns:
        Dict with {provider, model, config} for the candidate, or None if cancelled/skipped.
    """
    # Step 1 — Print role header
    console.print(f"\n  [bold cyan]{role_name}[/bold cyan]: {role_desc}")

    # Step 2 — Provider selection
    for i, pname in enumerate(provider_names, 1):
        marker = (
            "→ "
            if current_candidate and pname == current_candidate.get("provider")
            else "  "
        )
        console.print(f"  {marker}[{i}] {pname}")
    console.print(
        "    \\[s] Skip (keep current)" if current_candidate else "    \\[s] Skip"
    )

    try:
        default = "s"
        if current_candidate:
            for i, pname in enumerate(provider_names, 1):
                if pname == current_candidate.get("provider"):
                    default = str(i)
                    break
        choice = Prompt.ask("    Provider", default=default).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return None

    if choice == "s":
        return current_candidate  # Keep existing or skip (None if no current)

    try:
        idx = int(choice)
        if idx < 1 or idx > len(provider_names):
            console.print("    [red]Invalid choice.[/red]")
            return None
        provider = provider_names[idx - 1]
    except ValueError:
        console.print("    [red]Invalid choice.[/red]")
        return None

    # Step 3 — Model selection
    cached_models = model_cache.get(provider) if model_cache else None

    # Look up provider config from settings
    provider_config = _get_provider_config(provider, settings)

    from ..provider_config_utils import _prompt_model_selection

    default_model = (
        current_candidate.get("model")
        if current_candidate and current_candidate.get("provider") == provider
        else None
    )

    # provider may be an instance id (e.g. "ornith") when multiple instances
    # of one module are configured -- resolve to the actual module id so the
    # right provider implementation is loaded for model listing.
    provider_id = _resolve_provider_module(provider, settings)
    selected_model = _prompt_model_selection(
        provider_id,
        default_model=default_model,
        collected_config=provider_config,
        models=cached_models,
    )

    if selected_model is None:  # Ctrl-C
        return None

    # Step 4 — Config field prompting (simplified: direct Prompt/Confirm, no env-var wrapping)
    config_fields = _get_routing_config_fields(provider_id)
    candidate_config: dict[str, Any] = {}

    if config_fields:
        console.print(f"\n  [bold]Config for {provider} / {selected_model}:[/bold]")
        existing_config = (
            current_candidate.get("config", {}) if current_candidate else {}
        )

        for field_dict in config_fields:
            field_id = field_dict.get("id", "")
            display = field_dict.get("display_name", field_id)
            field_type = field_dict.get("field_type", "text")
            default = existing_config.get(field_id) or field_dict.get("default")
            choices = field_dict.get("choices")
            description = field_dict.get("description", "")

            # Check show_when conditions (simple key=value evaluation)
            # The selected model lives alongside config in a routing candidate,
            # but model-dependent fields still need it to evaluate show_when.
            predicate_context = {**candidate_config, "default_model": selected_model}
            if not _should_show_field(field_dict, predicate_context):
                continue

            try:
                if description:
                    console.print(f"  [dim]{description}[/dim]")

                if field_type == "boolean":
                    bool_default = default in ("true", "True", True, "yes")
                    value = Confirm.ask(f"  {display}", default=bool_default)
                    candidate_config[field_id] = str(value).lower()
                elif field_type == "choice" and choices:
                    for i, c in enumerate(choices, 1):
                        marker = " (current)" if str(c) == str(default) else ""
                        console.print(f"  [{i}] {c}{marker}")
                    default_idx = None
                    if default:
                        for i, c in enumerate(choices, 1):
                            if str(c) == str(default):
                                default_idx = str(i)
                                break
                    choice_str = Prompt.ask(
                        f"  {display}",
                        choices=[str(i) for i in range(1, len(choices) + 1)],
                        default=default_idx,
                    )
                    if choice_str is not None:
                        candidate_config[field_id] = choices[int(choice_str) - 1]
                else:
                    value = Prompt.ask(
                        f"  {display}", default=str(default) if default else ""
                    )
                    if value:
                        candidate_config[field_id] = value
            except (EOFError, KeyboardInterrupt):
                return None

    # Step 5 — Return result
    return {
        "provider": provider,
        "model": selected_model,
        "config": candidate_config,
    }


def _pick_base_matrix(
    settings: AppSettings,
    matrices: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Let user pick a matrix to clone and customize.

    Shows all available matrices with indicators for active (→) and custom (custom).
    Returns a deep copy of the selected matrix data, or None if cancelled.
    """
    import copy

    routing_config = settings.get_routing_config(trusted_only=True)
    active_matrix = routing_config.get("matrix", "balanced")

    # Custom matrices live under ~/.amplifier/routing/
    custom_dir = get_amplifier_home() / "routing"

    matrix_names = sorted(matrices.keys())

    console.print("\n  Choose a matrix to customize:")

    default_idx = 1
    for i, name in enumerate(matrix_names, 1):
        is_active = name == active_matrix
        is_custom = (custom_dir / f"{name}.yaml").exists()

        if is_active:
            default_idx = i

        prefix = "→ " if is_active else "  "
        suffixes = []
        if is_active:
            suffixes.append("(active)")
        if is_custom:
            suffixes.append("(custom)")
        suffix_str = "  " + "  ".join(suffixes) if suffixes else ""
        console.print(f"    [{i}] {prefix}{name}{suffix_str}")

    try:
        choices = [str(i) for i in range(1, len(matrix_names) + 1)]
        num_str = Prompt.ask("  Matrix", choices=choices, default=str(default_idx))
        idx = int(num_str) - 1
        selected_name = matrix_names[idx]
        return copy.deepcopy(matrices[selected_name])
    except (EOFError, KeyboardInterrupt):
        console.print("\n[dim]Cancelled.[/dim]")
        return None


def _routing_create_interactive(settings: AppSettings) -> None:
    """Interactive custom matrix creation. Callable from CLI or manage loop."""
    provider_names = _get_provider_names(settings)

    if not provider_names:
        console.print(
            "[yellow]No providers configured. Run: amplifier provider add[/yellow]"
        )
        return

    # Discover roles from existing matrices
    matrix_files = _discover_matrix_files()
    roles = discover_roles_from_matrices(matrix_files)

    if not roles:
        # Minimal default roles
        roles = {
            "general": "Balanced catch-all for unspecialized tasks",
            "fast": "Quick parsing, classification, utility work",
        }

    console.print("\n[bold]Create Custom Routing Matrix[/bold]")
    console.print(f"[dim]Providers: {', '.join(provider_names)}[/dim]\n")

    # Fetch models for all providers upfront
    model_cache = _build_model_cache(provider_names, settings)

    # Walk through each role
    assignments: dict[str, dict[str, str]] = {}
    for role_name, role_desc in roles.items():
        result = _prompt_provider_and_model(
            role_name,
            role_desc,
            provider_names,
            settings=settings,
            model_cache=model_cache,
        )
        if result:
            provider, model = result
            assignments[role_name] = {
                "description": role_desc,
                "provider": provider,
                "model": model,
            }
            console.print(
                f"    [green]\u2713 {role_name} \u2192 {provider} / {model}[/green]"
            )

    # Ensure required roles
    for required in ("general", "fast"):
        if required not in assignments:
            console.print(
                f"\n[yellow]Required role '{required}' was skipped. "
                f"Please assign it.[/yellow]"
            )
            result = _prompt_provider_and_model(
                required,
                roles.get(required, ""),
                provider_names,
                settings=settings,
                model_cache=model_cache,
            )
            if result:
                provider, model = result
                assignments[required] = {
                    "description": roles.get(required, ""),
                    "provider": provider,
                    "model": model,
                }
                console.print(
                    f"    [green]\u2713 {required} \u2192 {provider} / {model}[/green]"
                )
            else:
                console.print("[red]Cannot create matrix without required roles.[/red]")
                return

    # Summary table
    console.print("\n")
    summary = Table(title="Matrix Summary")
    summary.add_column("Role", style="cyan")
    summary.add_column("Provider")
    summary.add_column("Model", style="green")
    for rname, rinfo in assignments.items():
        summary.add_row(rname, rinfo["provider"], rinfo["model"])
    console.print(summary)

    # Post-summary menu loop
    while True:
        console.print("\n  \\[a] Add a custom role")
        console.print("  \\[r] Remove a custom-added role")
        console.print("  \\[e] Edit a role's assignment")
        console.print("  \\[s] Save")
        console.print("  \\[q] Quit without saving")

        try:
            action = Prompt.ask("  Action", default="s").strip().lower()
        except (EOFError, KeyboardInterrupt):
            console.print("\n[dim]Cancelled.[/dim]")
            return

        if action == "q":
            console.print("[dim]Cancelled.[/dim]")
            return
        elif action == "s":
            break
        elif action == "a":
            try:
                new_name = Prompt.ask("  Role name").strip()
                new_desc = Prompt.ask("  Description").strip()
            except (EOFError, KeyboardInterrupt):
                continue
            result = _prompt_provider_and_model(
                new_name,
                new_desc,
                provider_names,
                settings=settings,
                model_cache=model_cache,
            )
            if result:
                provider, model = result
                assignments[new_name] = {
                    "description": new_desc,
                    "provider": provider,
                    "model": model,
                }
                console.print(
                    f"    [green]\u2713 {new_name} \u2192 {provider} / {model}[/green]"
                )
        elif action == "r":
            try:
                rm_name = Prompt.ask("  Role to remove").strip()
            except (EOFError, KeyboardInterrupt):
                continue
            if rm_name in ("general", "fast"):
                console.print(f"  [red]Cannot remove required role '{rm_name}'.[/red]")
            elif rm_name in assignments:
                del assignments[rm_name]
                console.print(f"  [green]Removed '{rm_name}'.[/green]")
            else:
                console.print(f"  [yellow]Role '{rm_name}' not found.[/yellow]")
        elif action == "e":
            try:
                edit_name = Prompt.ask("  Role to edit").strip()
            except (EOFError, KeyboardInterrupt):
                continue
            if edit_name in assignments:
                desc = assignments[edit_name]["description"]
                result = _prompt_provider_and_model(
                    edit_name,
                    desc,
                    provider_names,
                    settings=settings,
                    model_cache=model_cache,
                )
                if result:
                    provider, model = result
                    assignments[edit_name]["provider"] = provider
                    assignments[edit_name]["model"] = model
                    console.print(
                        f"    [green]\u2713 {edit_name} \u2192 {provider} / {model}[/green]"
                    )
            else:
                console.print(f"  [yellow]Role '{edit_name}' not found.[/yellow]")

    # Save
    try:
        matrix_name = Prompt.ask("  Matrix name").strip()
    except (EOFError, KeyboardInterrupt):
        console.print("\n[dim]Cancelled.[/dim]")
        return

    if not matrix_name:
        console.print("[red]Name cannot be empty.[/red]")
        return

    if not MATRIX_NAME_RE.fullmatch(matrix_name):
        console.print(
            "[red]Matrix name must start with a lowercase letter and contain only "
            "lowercase letters, digits, hyphens, and underscores (max 64 chars).[/red]"
        )
        return

    output_dir = get_amplifier_home() / "routing"
    saved = save_custom_matrix(matrix_name, assignments, output_dir)
    console.print(f"\n[green]\u2713 Saved to {saved}[/green]")


def _routing_edit_matrix(settings: AppSettings) -> None:
    """Interactive matrix editor — clone an existing matrix and customize it."""
    import datetime

    # Phase 1 — Setup
    provider_names = _get_provider_names(settings)
    if not provider_names:
        console.print(
            "[yellow]No providers configured. Run: amplifier provider add[/yellow]"
        )
        return

    matrix_files = _discover_matrix_files()
    matrices = _load_all_matrices(matrix_files)

    if not matrices:
        console.print("[yellow]No routing matrices found.[/yellow]")
        console.print(
            "[dim]Run 'amplifier update' to fetch the routing-matrix bundle.[/dim]"
        )
        return

    base_matrix = _pick_base_matrix(settings, matrices)
    if base_matrix is None:
        return

    working_copy = base_matrix  # already a deep copy from _pick_base_matrix

    # Phase 2 — Upfront model fetch
    model_cache = _build_model_cache(provider_names, settings)

    # Phase 3 — Edit loop
    changed = False
    roles = working_copy.get("roles", {})

    while True:
        # Show numbered role index then waterfall view
        role_list = list(roles.keys())
        console.print("  Roles:")
        for i, rname in enumerate(role_list, 1):
            console.print(f"  [{i}] {rname}")
        console.print()
        _show_matrix_details(working_copy, settings)

        console.print("\n  Actions:")
        console.print("    \\[e<N>] Edit a role (e.g., e1)")
        console.print("    \\[a] Add a new role")
        console.print("    \\[r<N>] Remove a role")
        console.print("    \\[s] Save")
        console.print("    \\[q] Quit without saving")
        console.print()

        try:
            action = Prompt.ask("  Action", default="s").strip().lower()
        except (EOFError, KeyboardInterrupt):
            if changed:
                try:
                    if not Confirm.ask("  Unsaved changes. Quit?", default=False):
                        continue
                except (EOFError, KeyboardInterrupt):
                    pass
            return

        if action == "q":
            if changed:
                try:
                    if not Confirm.ask("  Unsaved changes. Quit?", default=False):
                        continue
                except (EOFError, KeyboardInterrupt):
                    pass
            return

        elif action == "s":
            break  # Go to save phase

        elif action == "a":
            # Add a new role
            try:
                new_name = Prompt.ask("  Role name").strip()
                new_desc = Prompt.ask("  Description").strip()
            except (EOFError, KeyboardInterrupt):
                continue
            if not new_name:
                console.print("  [red]Name cannot be empty.[/red]")
                continue
            if new_name in roles:
                console.print(
                    f"  [yellow]Role '{new_name}' already exists. "
                    f"Use [e] to edit it.[/yellow]"
                )
                continue
            result = _edit_role(
                new_name, new_desc, provider_names, settings, model_cache=model_cache
            )
            if result:
                roles[new_name] = {
                    "description": new_desc,
                    "candidates": [result],
                }
                changed = True
                console.print(
                    f"  [green]\u2713 Added {new_name} \u2192 "
                    f"{result['provider']} / {result['model']}[/green]"
                )

        elif action.startswith("r"):
            # Remove a role
            num_str = action[1:].strip()
            if not num_str:
                try:
                    num_str = Prompt.ask("  Role number to remove").strip()
                except (EOFError, KeyboardInterrupt):
                    continue
            try:
                num = int(num_str)
                if num < 1 or num > len(role_list):
                    console.print(f"  [red]Invalid. Enter 1-{len(role_list)}.[/red]")
                    continue
                role_name = role_list[num - 1]
            except ValueError:
                console.print("  [red]Invalid number.[/red]")
                continue

            if role_name in ("general", "fast"):
                console.print(
                    f"  [red]Cannot remove required role '{role_name}'.[/red]"
                )
                continue

            try:
                if not Confirm.ask(f"  Remove '{role_name}'?", default=False):
                    continue
            except (EOFError, KeyboardInterrupt):
                continue

            del roles[role_name]
            changed = True
            console.print(f"  [green]\u2713 Removed {role_name}[/green]")

        elif action.startswith("e"):
            # Edit a role
            num_str = action[1:].strip()
            if not num_str:
                try:
                    num_str = Prompt.ask("  Role number to edit").strip()
                except (EOFError, KeyboardInterrupt):
                    continue
            try:
                num = int(num_str)
                if num < 1 or num > len(role_list):
                    console.print(f"  [red]Invalid. Enter 1-{len(role_list)}.[/red]")
                    continue
                role_name = role_list[num - 1]
            except ValueError:
                console.print("  [red]Invalid number.[/red]")
                continue

            role_data = roles[role_name]
            role_desc = role_data.get("description", "")
            candidates = role_data.get("candidates", [])
            current_candidate = candidates[0] if candidates else None

            result = _edit_role(
                role_name,
                role_desc,
                provider_names,
                settings,
                model_cache=model_cache,
                current_candidate=current_candidate,
            )
            if result and result != current_candidate:
                roles[role_name]["candidates"] = [result]
                changed = True
                config_str = ""
                if result.get("config"):
                    pairs = ", ".join(f"{k}: {v}" for k, v in result["config"].items())
                    config_str = f"  [{pairs}]"
                console.print(
                    f"  [green]\u2713 {role_name} \u2192 "
                    f"{result['provider']} / {result['model']}{config_str}[/green]"
                )

    # Phase 4 — Save
    try:
        default_name = working_copy.get("name", "custom")
        matrix_name = Prompt.ask("  Matrix name", default=default_name).strip()
    except (EOFError, KeyboardInterrupt):
        console.print("\n[dim]Cancelled.[/dim]")
        return

    if not matrix_name:
        console.print("[red]Name cannot be empty.[/red]")
        return

    if not MATRIX_NAME_RE.fullmatch(matrix_name):
        console.print(
            "[red]Matrix name must start with a lowercase letter and contain only "
            "lowercase letters, digits, hyphens, and underscores (max 64 chars).[/red]"
        )
        return

    output_dir = get_amplifier_home() / "routing"
    output_file = output_dir / f"{matrix_name}.yaml"

    # Check for overwrite
    if output_file.exists():
        try:
            if not Confirm.ask(
                f"  '{matrix_name}' already exists. Overwrite?", default=False
            ):
                return
        except (EOFError, KeyboardInterrupt):
            return

    # Build matrix dict — write directly to support config in candidates
    matrix_roles: dict[str, Any] = {}
    for role_name, role_data in roles.items():
        candidates_out: list[dict[str, Any]] = []
        for cand in role_data.get("candidates", []):
            cand_entry: dict[str, Any] = {
                "provider": cand.get("provider", ""),
                "model": cand.get("model", ""),
            }
            if cand.get("config"):
                cand_entry["config"] = cand["config"]
            candidates_out.append(cand_entry)
        matrix_roles[role_name] = {
            "description": role_data.get("description", ""),
            "candidates": candidates_out,
        }

    matrix_data: dict[str, Any] = {
        "name": matrix_name,
        "description": f"Custom matrix: {matrix_name}",
        "updated": datetime.date.today().isoformat(),
        "roles": matrix_roles,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    # Atomic: a routing matrix is registry state every starting session reads.
    atomic_write_yaml(output_file, matrix_data)

    console.print(f"\n[green]\u2713 Saved to {output_file}[/green]")


@routing_group.command("create")
def routing_create():
    """Interactively create a custom routing matrix."""
    settings = _get_settings()
    _routing_create_interactive(settings)
