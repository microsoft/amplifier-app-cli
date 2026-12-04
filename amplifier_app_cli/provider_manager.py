"""Provider configuration management."""

import importlib.metadata
import logging
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

from .lib.home_env import uv_target_args
from .lib.settings import AppSettings
from .lib.settings import ScopeType
from .provider_loader import ProviderSourceError
from .provider_loader import get_provider_info
from .provider_sources import _get_ordered_providers
from .provider_sources import ensure_provider_installed
from .provider_sources import get_effective_provider_sources
from .provider_sources import is_local_path
from .provider_sources import source_from_uri

logger = logging.getLogger(__name__)

# Proper display names for well-known providers
# Used as fallback when provider info isn't available
_PROVIDER_DISPLAY_NAMES = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "openai-chatgpt": "OpenAI ChatGPT",
    "azure-openai": "Azure OpenAI",
    "gemini": "Google Gemini",
    "ollama": "Ollama",
    "github-copilot": "GitHub Copilot",
    "vllm": "vLLM",
    "chat-completions": "OpenAI-Compatible",
}


def _get_provider_display_name(module_id: str) -> str:
    """Get proper display name for a provider module.

    Args:
        module_id: Module ID like "provider-openai" or just "openai"

    Returns:
        Proper display name like "OpenAI" (not "Openai")
    """
    # Strip "provider-" prefix if present
    name = module_id.replace("provider-", "")
    # Use known display name or fall back to title case
    return _PROVIDER_DISPLAY_NAMES.get(name, name.replace("-", " ").title())


def resolve_provider_entry(
    providers: list[dict[str, Any]], name: str
) -> dict[str, Any] | None:
    """Resolve a caller-supplied provider name/type to its raw config entry.

    Shared resolver consolidating matching logic that was independently
    duplicated -- and independently bugfixed for the same first-match-wins
    priority anti-pattern in PR #214 and #215 -- across three call sites:
      - ProviderManager.get_provider_config() (this module)
      - commands/routing.py::_get_provider_config()
      - commands/provider.py::_find_provider_entry()

    All three consume the exact same underlying data shape: a list[dict]
    from AppSettings.get_provider_overrides() / get_scope_provider_overrides(),
    each dict having sibling 'module' / 'id' (optional) / 'config' keys, with
    'priority' living inside 'config'.

    Matching, in order:
      1. 'id' field match -- unambiguous by convention (ids are expected to
         be unique), returned immediately with no priority tie-break.
      2. 'module' field match, tried against the union of forms used by the
         original 3 implementations:
           - module == name                              (full match)
           - module == f"provider-{name}"                 (prefixed match)
           - module.removeprefix("provider-") == name      (stripped match)
           - module.replace("provider-", "") == name       (display-name
             match -- mirrors commands/provider.py::_display_name(); unlike
             removeprefix() this strips ALL occurrences of "provider-", not
             just a leading prefix)
         If 0 entries match, returns None. If 1+ match, resolves
         deterministically to the highest-priority (lowest
         config.get("priority", 100)) instance rather than whichever happens
         to be first in list order.

    Args:
        providers: Raw provider override dicts, as returned by
            AppSettings.get_provider_overrides() or
            get_scope_provider_overrides().
        name: Caller-supplied selector -- a bare type name (e.g.
            "anthropic"), a full module id (e.g. "provider-anthropic"), or
            an instance id.

    Returns:
        The matching provider entry dict (with its 'module'/'id'/'config'
        keys intact), or None if no entry matches.
    """
    for p in providers:
        if p.get("id") == name:
            return p

    def _module_matches(p: dict[str, Any]) -> bool:
        module = p.get("module", "")
        if not module:
            return False
        return (
            module == name
            or module == f"provider-{name}"
            or module.removeprefix("provider-") == name
            or module.replace("provider-", "") == name
        )

    matches: list[dict[str, Any]] = [p for p in providers if _module_matches(p)]

    if not matches:
        return None

    def _priority(p: dict[str, Any]) -> int:
        config = p.get("config", {})
        if not isinstance(config, dict):
            return 100
        pri = config.get("priority", 100)
        return pri if isinstance(pri, int) and not isinstance(pri, bool) else 100

    return min(matches, key=_priority)


@dataclass
class ProviderInfo:
    """Information about active provider."""

    module_id: str
    config: dict
    source: str  # Which scope provided it


@dataclass
class ConfigureResult:
    """Result of provider configuration."""

    provider: str
    scope: str
    file: str
    config: dict


@dataclass
class ResetResult:
    """Result of resetting provider."""

    scope: str
    removed: bool


class ProviderManager:
    """Manage provider configuration across scopes."""

    def __init__(self, config: "AppSettings | None" = None):
        """Initialize provider manager.

        Args:
            config: AppSettings instance (creates default if None).
                Legacy callers may pass any object with get_module_sources()
                and get_merged_settings() — duck-typed for backward compat.
        """
        self.config = config or AppSettings()
        self._settings = (
            config if isinstance(config, AppSettings) else AppSettings()
        )

    def use_provider(
        self,
        provider_id: str,
        scope: ScopeType,
        config: dict,
        source: str | None = None,
    ) -> ConfigureResult:
        """Configure provider at specified scope.

        Args:
            provider_id: Provider module ID (provider-anthropic, provider-openai, etc.)
            scope: Where to save configuration (local/project/global)
            config: Provider-specific configuration (model, api_key, etc.)
            source: Module source URL (optional, will use effective source if not provided)

        Returns:
            ConfigureResult with what changed and where
        """
        # Determine provider source (explicit, or from effective sources which includes
        # user overrides from settings - supports local file paths)
        if source:
            provider_source = source
        else:
            effective_sources = get_effective_provider_sources(self.config)
            provider_source = effective_sources.get(provider_id)

        # Build provider config entry with high priority (lower = higher priority)
        # Priority 1 ensures explicitly configured provider wins over defaults (100)
        if scope == "global":
            config_with_priority = {**config, "priority": 1}
            provider_entry = {"module": provider_id, "config": config_with_priority}
            if provider_source:
                provider_entry["source"] = provider_source
            self._settings.set_provider_override(provider_entry, scope)
        else:
            # "Define in global, select in project/local":
            # Save the full provider definition in global without displacing an
            # existing global default (preserving stored priority, including
            # when absent), then write a priority-selection stub to scope.
            def _effective_pri(entry: dict[str, Any]) -> int:
                cfg = entry.get("config")
                if isinstance(cfg, dict):
                    pri = cfg.get("priority")
                    if isinstance(pri, int) and not isinstance(pri, bool):
                        return pri
                return 100

            clean_cfg = {k: v for k, v in config.items() if k != "priority"}
            with self._settings._scope_lock("global"):
                global_settings = self._settings._read_scope("global")
                global_cfg = global_settings.get("config")
                raw_providers = (
                    global_cfg.get("providers", [])
                    if isinstance(global_cfg, dict)
                    else []
                )
                current_list = (
                    [p for p in raw_providers if isinstance(p, dict)]
                    if isinstance(raw_providers, list)
                    else []
                )
                existing_idx = next(
                    (
                        i
                        for i, p in enumerate(current_list)
                        if p.get("module") == provider_id and not p.get("id")
                    ),
                    None,
                )
                if existing_idx is not None:
                    existing_cfg = current_list[existing_idx].get("config")
                    if isinstance(existing_cfg, dict) and "priority" in existing_cfg:
                        clean_cfg["priority"] = existing_cfg["priority"]
                elif not current_list:
                    clean_cfg["priority"] = 1
                else:
                    clean_cfg["priority"] = (
                        max((_effective_pri(p) for p in current_list), default=0) + 1
                    )

                provider_entry = {"module": provider_id, "config": clean_cfg}
                if provider_source:
                    provider_entry["source"] = provider_source

                if existing_idx is not None:
                    current_list[existing_idx] = provider_entry
                else:
                    current_list.append(provider_entry)

                if not isinstance(global_settings.get("config"), dict):
                    global_settings["config"] = {}
                global_settings["config"]["providers"] = current_list
                self._settings._write_scope("global", global_settings)

            self._settings.select_provider_priority(provider_id, scope, priority=0)

        logger.info(f"Configured {provider_id} at {scope} scope")

        # Get file path for return value
        file_path = str(self._settings.scope_path(scope))

        return ConfigureResult(
            provider=provider_id, scope=scope, file=file_path, config=config
        )

    def get_current_provider(
        self, *, trusted_only: bool = False
    ) -> ProviderInfo | None:
        """Get currently active provider from settings.

        Args:
            trusted_only: When True, inspect trusted scopes plus folder priority
                selections.

        Returns:
            ProviderInfo with provider details and source, or None
        """
        providers = self._settings.get_provider_overrides(trusted_only=trusted_only)

        if providers:
            scope_rank = {
                "session": 0,
                "local": 1,
                "project": 2,
                "global": 3,
                "bundle": 4,
            }
            def _provider_priority(entry: dict[str, Any]) -> int:
                cfg = entry.get("config")
                if isinstance(cfg, dict):
                    pri = cfg.get("priority")
                    if isinstance(pri, int) and not isinstance(pri, bool):
                        return pri
                return 100

            provider = min(
                providers,
                key=lambda p: (
                    _provider_priority(p),
                    scope_rank.get(
                        self._determine_provider_source(p, trusted_only=trusted_only),
                        4,
                    ),
                ),
            )

            # Determine source (which scope provided it)
            source = self._determine_provider_source(
                provider, trusted_only=trusted_only
            )

            return ProviderInfo(
                module_id=provider["module"],
                config=provider.get("config", {}),
                source=source,
            )

        return None

    def get_provider_config(
        self,
        provider_id: str,
        scope: ScopeType | None = None,
        *,
        trusted_only: bool = False,
    ) -> dict[str, Any] | None:
        """Get configuration for a specific provider by module ID.

        Looks through provider overrides to find configuration for the specified
        provider. Useful for getting existing config values as defaults when
        re-configuring a provider.

        Args:
            provider_id: Provider module ID (e.g., "provider-anthropic", "provider-openai")
            scope: Optional scope to read from. If None, reads from merged settings
                   (LOCAL > PROJECT > USER). If specified, reads from that scope only.
                   Use "global" for USER scope to find prior global configs.
            trusted_only: When True (and scope is None), inspect trusted scopes
                   plus pure folder priority selections only.

        Returns:
            Provider config dict if found, None otherwise
        """
        if scope is not None:
            # Read from specific scope only
            providers = self._settings.get_scope_provider_overrides(scope)
            scope_path = self._settings.scope_path(scope)
            logger.debug(
                f"get_provider_config: reading from {scope} scope at {scope_path}"
            )
        else:
            # Read from merged settings (default behavior)
            providers = self._settings.get_provider_overrides(
                trusted_only=trusted_only
            )
            logger.debug("get_provider_config: reading from merged settings")

        logger.debug(f"get_provider_config: found {len(providers)} providers")
        entry = resolve_provider_entry(providers, provider_id)

        if entry is None:
            logger.debug(
                f"get_provider_config: no matching provider found for '{provider_id}'"
            )
            return None

        config = entry.get("config", {})
        logger.debug(
            f"get_provider_config: found matching config with keys: {list(config.keys())}"
        )
        return config

    def list_providers(self) -> list[tuple[str, str, str]]:
        """List available provider module IDs via dynamic discovery.

        Discovers providers from:
        1. Installed modules (entry points)
        2. Known provider sources (resolved via GitSource, uses cache)

        Returns:
            List of (module_id, display_name, description) tuples
        """
        # Select sources before any provider import. Full module discovery can
        # execute installed packages and cache their children from another root.
        providers = self._discover_providers_from_sources()
        selected_sources = get_effective_provider_sources(self.config)
        for ep in importlib.metadata.entry_points(group="amplifier.modules"):
            module_id = ep.name
            if not module_id.startswith("provider-") or module_id in selected_sources:
                continue
            info = get_provider_info(module_id)
            providers[module_id] = (
                module_id,
                (info or {}).get("display_name", _get_provider_display_name(module_id)),
                (info or {}).get("description", f"Provider: {module_id}"),
            )

        # Sort alphabetically by display name (second element of tuple)
        return sorted(providers.values(), key=lambda p: p[1].lower())

    def _discover_providers_from_sources(self) -> dict[str, tuple[str, str, str]]:
        """Discover providers by resolving effective sources.

        Uses source_from_uri() to create appropriate source (FileSource or GitSource),
        then resolves to get module paths (same mechanism as runtime module loading),
        then imports modules directly.

        Effective sources include:
        1. DEFAULT_PROVIDER_SOURCES (known providers)
        2. User-added provider modules from settings

        Supports both git URLs (git+https://...) and local file paths
        (./path, ../path, /absolute/path, file://path).

        Returns:
            Dict mapping module_id to (module_id, display_name, description) tuples
        """
        import importlib

        providers: dict[str, tuple[str, str, str]] = {}

        # Use effective sources (includes both default and user-added providers)
        # Order by dependencies so that e.g. provider-openai is processed before
        # provider-azure-openai (which imports from the openai provider module)
        effective_sources = get_effective_provider_sources(self.config)
        ordered_providers = _get_ordered_providers(effective_sources)
        for module_id, source_uri in ordered_providers:
            try:
                # Resolve source to path (handles both git URLs and local paths)
                try:
                    source = source_from_uri(source_uri)
                    module_path = source.resolve()
                except Exception as exc:
                    raise ProviderSourceError(
                        f"Could not resolve the selected source for provider '{module_id}'"
                    ) from exc

                # Add to sys.path if not already there
                path_str = str(module_path)
                if path_str not in sys.path:
                    sys.path.insert(0, path_str)
                    logger.debug(f"Added module path to sys.path: {path_str}")

                # Invalidate import caches
                importlib.invalidate_caches()

                # Try to get provider info via direct import
                info = get_provider_info(module_id, source_path=module_path)
                if info:
                    display_name = info.get(
                        "display_name", _get_provider_display_name(module_id)
                    )
                    description = info.get("description", f"Provider: {module_id}")
                    providers[module_id] = (module_id, display_name, description)
                    logger.debug(f"Discovered provider from source: {module_id}")
                else:
                    # Even if we can't get info, verify module is importable
                    provider_name = module_id.replace("provider-", "")
                    module_name = (
                        f"amplifier_module_provider_{provider_name.replace('-', '_')}"
                    )
                    importlib.import_module(module_name)
                    display_name = _get_provider_display_name(module_id)
                    providers[module_id] = (
                        module_id,
                        display_name,
                        f"Provider: {module_id}",
                    )
                    logger.debug(
                        f"Discovered provider from source (no info): {module_id}"
                    )

            except ProviderSourceError:
                # An origin conflict is not a missing SDK. Do not overwrite an
                # installed provider or fall back to a different copy to hide it.
                raise
            except Exception as e:
                # For local sources, try to install with deps (same as install_known_providers)
                if is_local_path(source_uri):
                    logger.debug(
                        f"Local provider {module_id} not importable, attempting install: {e}"
                    )
                    try:
                        # Resolve source to get path
                        source = source_from_uri(source_uri)
                        module_path = source.resolve()

                        # Install with deps to current Python environment
                        result = subprocess.run(
                            [
                                "uv",
                                "pip",
                                "install",
                                "-e",
                                str(module_path),
                                *uv_target_args(),
                            ],
                            capture_output=True,
                            text=True,
                        )
                        if result.returncode != 0:
                            raise RuntimeError(f"Install failed: {result.stderr}")

                        # Invalidate caches and retry import
                        importlib.invalidate_caches()

                        # Add to sys.path if needed
                        path_str = str(module_path)
                        if path_str not in sys.path:
                            sys.path.insert(0, path_str)

                        # Retry getting provider info
                        info = get_provider_info(module_id, source_path=module_path)
                        if info:
                            display_name = info.get(
                                "display_name", _get_provider_display_name(module_id)
                            )
                            description = info.get(
                                "description", f"Provider: {module_id}"
                            )
                            providers[module_id] = (
                                module_id,
                                display_name,
                                description,
                            )
                            logger.debug(
                                f"Discovered local provider after install: {module_id}"
                            )
                        else:
                            # Use provider_name (without "provider-" prefix) as ID
                            provider_name = module_id.replace("provider-", "")
                            display_name = _get_provider_display_name(provider_name)
                            providers[provider_name] = (
                                provider_name,
                                display_name,
                                f"Provider: {provider_name}",
                            )
                            logger.debug(
                                f"Discovered local provider after install (no info): {module_id}"
                            )

                    except ProviderSourceError:
                        raise
                    except Exception as install_error:
                        # Install failed - show fallback with consistent description
                        logger.warning(
                            f"Could not install local provider {module_id}: {install_error}"
                        )
                        provider_name = module_id.replace("provider-", "")
                        display_name = _get_provider_display_name(provider_name)
                        providers[provider_name] = (
                            provider_name,
                            display_name,
                            f"Provider: {provider_name} (install failed - check pyproject.toml)",
                        )
                else:
                    # Git source: install with deps on-demand, then retry import.
                    # On a clean install none of the provider SDK dependencies
                    # (anthropic, openai, google-generativeai, …) are present, so
                    # the initial import always fails.  Installing here makes all
                    # entries from DEFAULT_PROVIDER_SOURCES appear in the picker
                    # regardless of installation state.
                    logger.debug(
                        f"Git provider {module_id} not importable, attempting install: {e}"
                    )
                    installed = ensure_provider_installed(
                        module_id, config_manager=self.config
                    )
                    if installed:
                        # Refresh Python's view of newly installed packages
                        importlib.invalidate_caches()
                        info = get_provider_info(module_id, source_path=module_path)
                        if info:
                            display_name = info.get(
                                "display_name", _get_provider_display_name(module_id)
                            )
                            description = info.get(
                                "description", f"Provider: {module_id}"
                            )
                            providers[module_id] = (
                                module_id,
                                display_name,
                                description,
                            )
                            logger.debug(
                                f"Discovered git provider after install: {module_id}"
                            )
                        else:
                            # Installed but still can't get info — use display name
                            display_name = _get_provider_display_name(module_id)
                            providers[module_id] = (
                                module_id,
                                display_name,
                                f"Provider: {module_id}",
                            )
                            logger.debug(
                                f"Discovered git provider after install (no info): {module_id}"
                            )
                    else:
                        # Install failed — still show provider with display name so
                        # it appears in the picker rather than silently vanishing.
                        logger.warning(
                            f"Could not install git provider {module_id}, "
                            f"showing with fallback display name"
                        )
                        display_name = _get_provider_display_name(module_id)
                        providers[module_id] = (
                            module_id,
                            display_name,
                            f"Provider: {module_id}",
                        )

        return providers

    def reset_provider(self, scope: ScopeType) -> ResetResult:
        """Remove provider override at scope.

        Args:
            scope: Which scope to reset (local/project/global)

        Returns:
            ResetResult indicating success
        """
        removed = self._settings.clear_provider_override(scope)

        if removed:
            logger.info(f"Reset provider at {scope} scope")
            return ResetResult(scope=scope, removed=True)

        return ResetResult(scope=scope, removed=False)

    def _determine_provider_source(
        self, provider: dict, *, trusted_only: bool = False
    ) -> str:
        """Determine which scope provided or selected this provider."""
        from .lib.settings import is_pure_provider_priority_selection

        target_key = provider.get("id") or provider["module"]

        # Check session first (highest priority)
        if getattr(self._settings.paths, "session_settings", None) is not None:
            session_providers = self._settings.get_scope_provider_overrides("session")
            if any(
                (p.get("id") or p.get("module")) == target_key
                for p in session_providers
            ):
                return "session"

        user_providers = self._settings.get_scope_provider_overrides("global")
        trusted_identities = {
            str(p.get("id") or p.get("module"))
            for p in user_providers
            if isinstance(p, dict) and (p.get("id") or p.get("module"))
        }

        def _scope_has_match(scope_name: ScopeType) -> tuple[bool, bool]:
            """Return (any_valid_in_scope, target_matched_in_scope)."""
            rows = self._settings.get_scope_provider_overrides(scope_name)
            if not trusted_only:
                matched = any(
                    (p.get("id") or p.get("module")) == target_key for p in rows
                )
                return (bool(rows), matched)
            valid_rows = [
                p for p in rows if is_pure_provider_priority_selection(p, trusted_identities)
            ]
            matched = any(
                (p.get("id") or p.get("module")) == target_key for p in valid_rows
            )
            return (bool(valid_rows), matched)

        # Check local first (highest folder priority)
        local_has_any, local_matched = _scope_has_match("local")
        if local_matched:
            return "local"

        # Check project (unless local superseded the folder priority layer in trusted mode)
        if not (trusted_only and local_has_any):
            _, project_matched = _scope_has_match("project")
            if project_matched:
                return "project"

        # Check user
        if any((p.get("id") or p.get("module")) == target_key for p in user_providers):
            return "global"

        return "bundle"  # Must be from bundle
