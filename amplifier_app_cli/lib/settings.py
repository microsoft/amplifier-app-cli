"""Settings management for amplifier-app-cli.

Philosophy: Simple, scope-aware YAML settings.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from typing import Literal
from typing import TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from filelock import BaseFileLock

from amplifier_foundation.paths.resolution import get_amplifier_home
from ..utils.atomic_write import atomic_write_yaml

Scope = Literal["local", "project", "global", "session"]

# Backward compatibility alias (OLD AppSettings used ScopeType without "session")
ScopeType = Literal["local", "project", "global"]

# Scopes that live OUTSIDE the working directory (`AMPLIFIER_HOME`).
#
# Folder-config rule ("Select, never define"):
#   - global + session scopes may define values, permissions, credentials,
#     overrides, and code sources at runtime.
#   - project + local scopes live inside the possibly-cloned working directory
#     and at runtime may ONLY select by name from globally-approved items
#     (`bundle.active` name not resolving into cwd; `routing.matrix` bare name;
#     `config.providers` priority on existing global providers) — never define
#     config values, filesystem paths, overrides, or code sources.
TRUSTED_SCOPES = ("global", "session")
TRUSTED_CODE_SCOPES = TRUSTED_SCOPES

# URI prefixes that the bundle loader (bundle_loader/prepare.py) loads DIRECTLY as
# code, bypassing trusted bundle discovery. Keep in sync with foundation's source
# handlers and prepare.py's `uri_prefixes`. A bundle *selector* (bundle.active)
# using one of these is code introduction, not a name -- so it is honored only
# from a trusted scope (global/session), never from the project/local directory.
BUNDLE_URI_PREFIXES = ("git+", "file://", "http://", "https://", "zip+")


def _is_safe_matrix_selector(value: Any) -> bool:
    """True when ``value`` is a bare matrix filename stem (no path or URI)."""
    return (
        isinstance(value, str)
        and bool(value.strip())
        and "/" not in value
        and "\\" not in value
        and ":" not in value
        and ".." not in value
    )


def _name_resolves_into_cwd(
    name: str, *, app_settings: object | None = None
) -> bool:
    """True if a bare bundle *name* would resolve to a bundle inside an
    untrusted working-directory `.amplifier/bundles/` folder.

    Bundle discovery searches ``Path.cwd()/.amplifier/bundles/`` at the highest
    filesystem precedence. A name with no trusted registry entry therefore
    resolves into the possibly-cloned working directory and loads
    attacker-authored bundle code. A settings-driven name selection must be
    gated to trusted origin the same way a raw URI selector already is.

    Resolution is delegated to ``resolve_bundle_in_path`` -- the exact same
    resolver the loader's ``_find_in_path`` uses -- so this guard sees every
    bundle form the loader would load (directory ``bundle.md``/``bundle.yaml``
    AND single-file ``name.yaml``/``name.md``). Re-implementing the form list
    here would let the two drift, leaving a form loadable but unguarded.
    """
    from amplifier_app_cli.lib.bundle_loader.discovery import (
        _untrusted_project_bundle_dirs,
        resolve_bundle_in_path,
    )

    for project_bundles in _untrusted_project_bundle_dirs(app_settings):
        if resolve_bundle_in_path(project_bundles, name) is not None:
            return True
    return False


def get_custom_routing_dir() -> Path:
    """Single source of truth for where user-authored routing matrices live.

    ``amplifier routing save`` / ``amplifier init`` (see
    ``commands/routing.py`` ``save_custom_matrix()``) write user matrices
    here. Both ``commands/routing.py`` (``_discover_matrix_files()``, used by
    ``amplifier routing list``/``show``) and ``runtime/config.py``
    (``resolve_bundle_config()``, used at session start) must resolve this
    same directory, or a matrix that is *listable* can silently fail to be
    *loadable* -- the exact "Matrix file not found -- routing disabled" bug
    this function exists to prevent by construction.
    """
    return get_amplifier_home() / "routing"


@dataclass(frozen=True)
class NotificationFlags:
    """Resolved notification enablement. Single source of truth for the two
    booleans that drive notification wiring at prepare() time.

    ``desktop_enabled`` maps 1:1 to ``config.notifications.desktop.enabled``.
    ``push_enabled`` is ``True`` when EITHER ``push.enabled`` OR
    ``ntfy.enabled`` is set — they are treated as aliases at the enablement
    level (ntfy is the only push transport today, and users configure it
    under either key interchangeably). Both consumers — bundle composition
    in ``runtime/config.py`` and hook-override emission in this file — read
    these two resolved booleans so they cannot disagree on "is this enabled?"
    by construction.
    """

    desktop_enabled: bool
    push_enabled: bool


@dataclass
class SettingsPaths:
    """Standard paths for settings files."""

    global_settings: Path
    project_settings: Path
    local_settings: Path
    session_settings: Path | None = None  # Set dynamically when session is known

    @classmethod
    def default(cls) -> SettingsPaths:
        """Create default paths for standard amplifier layout."""
        return cls(
            global_settings=get_amplifier_home() / "settings.yaml",
            project_settings=Path.cwd() / ".amplifier" / "settings.yaml",
            local_settings=Path.cwd() / ".amplifier" / "settings.local.yaml",
            session_settings=None,
        )

    @classmethod
    def with_session(cls, session_id: str, project_slug: str) -> SettingsPaths:
        """Create paths including session-scoped settings."""
        base = cls.default()
        base.session_settings = (
            get_amplifier_home()
            / "projects"
            / project_slug
            / "sessions"
            / session_id
            / "settings.yaml"
        )
        return base


def is_pure_provider_priority_selection(
    row: Any, trusted_identities: set[str] | None = None
) -> bool:
    """True when ``row`` is a pure folder priority-selection stub.

    Allowed shape: ``{module, id?, config: {priority: <int>}}``. Any defining
    field (such as ``source``, ``base_url``, ``api_key``, or ``default_model``)
    or missing/invalid ``config.priority`` disqualifies the entire entry so
    rejected folder provider definitions cannot partially reorder global
    providers or mask another folder scope's valid selection.
    """
    if not isinstance(row, dict):
        return False
    if not set(row.keys()).issubset({"module", "id", "config"}):
        return False
    identity = row.get("id") or row.get("module")
    if not isinstance(identity, str) or not identity:
        return False
    if trusted_identities is not None and identity not in trusted_identities:
        return False
    cfg = row.get("config")
    if not isinstance(cfg, dict) or set(cfg.keys()) != {"priority"}:
        return False
    return isinstance(cfg["priority"], int) and not isinstance(cfg["priority"], bool)


def _merge_settings_paths(paths: tuple[Path | None, ...]) -> dict[str, Any]:
    """Merge an ordered sequence of settings YAML files safely.

    Matches ``amplifier_foundation.settings.read_settings`` semantics for
    well-formed files while tolerating malformed non-dict ``config`` sections
    or non-list/non-dict ``config.providers`` entries in any scope file.
    """
    from amplifier_foundation.settings import overlay, read_yaml

    result: dict[str, Any] = {}
    providers: list[dict[str, Any]] = []
    for path in paths:
        if path is None:
            continue
        try:
            value = read_yaml(Path(path))
        except (ValueError, yaml.YAMLError, OSError):
            continue
        if not isinstance(value, dict):
            continue
        result = overlay(result, value)
        raw_config = value.get("config")
        raw_providers = (
            raw_config.get("providers") if isinstance(raw_config, dict) else None
        )
        if isinstance(raw_providers, list):
            for row in raw_providers:
                if not isinstance(row, dict):
                    continue
                identity = row.get("id") or row.get("module")
                index = next(
                    (
                        i
                        for i, p in enumerate(providers)
                        if (p.get("id") or p.get("module")) == identity
                    ),
                    None,
                )
                if index is None:
                    providers.append(copy.deepcopy(row))
                else:
                    providers[index] = overlay(providers[index], row)
    if providers:
        if not isinstance(result.get("config"), dict):
            result["config"] = {}
        result["config"]["providers"] = providers
    return result


class AppSettings:
    """Simple settings manager with scope-aware merging.

    Scope priority (most specific wins):
    1. session (~/.amplifier/projects/<slug>/sessions/<id>/settings.yaml) - session-specific
    2. local (.amplifier/settings.local.yaml) - gitignored, machine-specific
    3. project (.amplifier/settings.yaml) - committed, team-shared
    4. global (~/.amplifier/settings.yaml) - user defaults

    Usage:
        settings = AppSettings()
        bundle = settings.get_active_bundle()  # Returns name or None
        settings.set_active_bundle("foundation", scope="global")
    """

    def __init__(self, paths: SettingsPaths | None = None) -> None:
        self.paths = paths or SettingsPaths.default()

    def with_session(self, session_id: str, project_slug: str) -> "AppSettings":
        """Return a new AppSettings instance with session scope enabled."""
        new_paths = SettingsPaths.with_session(session_id, project_slug)
        return AppSettings(new_paths)

    def get_merged_settings(self) -> dict[str, Any]:
        """Load and merge settings from all scopes."""
        return _merge_settings_paths(
            (
                self.paths.global_settings,
                self.paths.project_settings,
                self.paths.local_settings,
                self.paths.session_settings,
            )
        )

    def get_trusted_settings(self) -> dict[str, Any]:
        """Merge ONLY scopes outside the working directory (global + session).

        Use this instead of get_merged_settings() when reading code-introducing
        settings (module/bundle sources, source overrides, app/added bundle URIs).
        project/local scopes live inside the possibly-cloned working directory and
        must not be allowed to introduce or redirect code.
        """
        return _merge_settings_paths(
            (self.paths.global_settings, self.paths.session_settings)
        )

    # ----- UI settings -----

    def get_slash_popup_enabled(self) -> bool:
        """Return whether typing a leading slash automatically opens its menu.

        This is a client preference, not bundle runtime configuration. Only a
        YAML boolean overrides the default so malformed values safely retain
        the default enabled behavior.
        """
        settings = self.get_merged_settings()
        ui_settings = settings.get("ui")
        if not isinstance(ui_settings, dict):
            return True
        slash_popup_settings = ui_settings.get("slash_popup")
        if not isinstance(slash_popup_settings, dict):
            return True
        enabled = slash_popup_settings.get("enabled")
        return enabled if isinstance(enabled, bool) else True

    # ----- Bundle settings -----

    def get_active_bundle(self, *, trusted_only: bool = False) -> str | None:
        """Get the currently active bundle selector (bundle.active).

        Both forms of selector can introduce code from the untrusted working
        directory, so both are gated to a trusted (global/session) origin when
        they would load from inside the cwd:

        - A raw *URI* selector (git+/file:///http(s):///zip+) is loaded directly
          by the bundle loader, bypassing trusted discovery -- it IS code
          introduction. It is honored only when a trusted scope set it; a URI
          appearing only in project/local scope is dropped.

        - A bundle *name* normally resolves against trusted discovery (built-in,
          global ``bundle.added``, or user/packaged bundles). A name that only
          resolves inside the working directory's ``.amplifier/bundles/`` is
          dropped unless a trusted scope explicitly registered it.

        A dropped selector falls back to the trusted selector (or None). An
        explicit ``--bundle`` flag bypasses this method entirely and remains a
        per-invocation, user-initiated trust decision.
        """
        trusted = self.get_trusted_settings().get("bundle") or {}
        trusted_active = trusted.get("active") if isinstance(trusted, dict) else None
        trusted_name = trusted_active if isinstance(trusted_active, str) else None
        if trusted_only:
            return trusted_name

        merged = self.get_merged_settings().get("bundle") or {}
        active = merged.get("active") if isinstance(merged, dict) else None
        if not isinstance(active, str):
            return trusted_name

        # A trusted scope selecting this exact value always wins.
        if trusted_active == active:
            return active

        if active.startswith(BUNDLE_URI_PREFIXES):
            # Raw URI from project/local scope only -> code from the cwd. Drop it.
            return trusted_name

        # Reject absolute, rooted, drive-qualified, backslash, or traversal
        # paths from folder scopes (cross-platform: POSIX and Windows).
        from amplifier_app_cli.lib.bundle_loader.discovery import (
            WELL_KNOWN_BUNDLES,
            is_unsafe_bundle_selector,
            resolve_bundle_in_path,
        )

        if is_unsafe_bundle_selector(active):
            return trusted_name

        # A name registered in built-in, trusted global settings, or trusted
        # user/packaged bundle directories resolves outside the working folder.
        if active in WELL_KNOWN_BUNDLES or active in self.get_added_bundles(
            trusted_only=True
        ):
            return active

        trusted_bundle_dirs = [
            get_amplifier_home() / "bundles",
            self.paths.global_settings.parent / "bundles",
            Path(__file__).resolve().parent.parent / "data" / "bundles",
        ]
        for trusted_dir in trusted_bundle_dirs:
            if resolve_bundle_in_path(trusted_dir, active) is not None:
                return active

        # An unregistered name. Safe unless it would resolve into the untrusted cwd.
        if _name_resolves_into_cwd(active, app_settings=self):
            return trusted_name
        return active

    def set_active_bundle(self, name: str, scope: Scope = "global") -> None:
        """Set the active bundle at specified scope.

        Writes to bundle.active path for compatibility with bundle commands.
        """
        settings = self._read_scope(scope)
        if "bundle" not in settings:
            settings["bundle"] = {}
        settings["bundle"]["active"] = name
        self._write_scope(scope, settings)

    def clear_active_bundle(self, scope: Scope = "global") -> None:
        """Clear active bundle at specified scope.

        Only removes bundle.active, preserving bundle.added and bundle.app.
        This allows inheritance from lower-priority scopes while keeping
        user-added bundles intact.
        """
        settings = self._read_scope(scope)
        if "bundle" in settings and "active" in settings["bundle"]:
            del settings["bundle"]["active"]
            # Clean up empty bundle section
            if not settings["bundle"]:
                del settings["bundle"]
            self._write_scope(scope, settings)

    # ----- App bundle settings -----

    def get_app_bundles(self, *, trusted_only: bool = False) -> list[str]:
        """Get list of app bundle URIs that are always composed.

        App bundles are composed onto every session AFTER the primary bundle.
        They enable team-wide or user-wide behaviors.

        Reads from bundle.app setting (list of URIs).

        Args:
            trusted_only: When True, read only from trusted scopes (global + session).
                          Use for run/prepare paths to prevent folder-origin code injection.
        """
        settings = (
            self.get_trusted_settings() if trusted_only else self.get_merged_settings()
        )
        bundle_settings = settings.get("bundle")
        app_bundles = (
            bundle_settings.get("app", []) if isinstance(bundle_settings, dict) else []
        )
        return app_bundles if isinstance(app_bundles, list) else []

    def add_app_bundle(self, uri: str, scope: Scope = "global") -> None:
        """Add an app bundle URI at specified scope.

        Args:
            uri: Bundle URI (e.g., "git+https://github.com/org/bundle@main")
            scope: Where to store (global, project, local)
        """
        settings = self._read_scope(scope)
        if "bundle" not in settings:
            settings["bundle"] = {}
        if "app" not in settings["bundle"]:
            settings["bundle"]["app"] = []

        # Add if not already present
        if uri not in settings["bundle"]["app"]:
            settings["bundle"]["app"].append(uri)

        self._write_scope(scope, settings)

    def remove_app_bundle(self, uri: str, scope: Scope = "global") -> bool:
        """Remove an app bundle URI from specified scope.

        Returns True if found and removed, False otherwise.
        """
        settings = self._read_scope(scope)
        app_bundles = settings.get("bundle", {}).get("app", [])

        if uri in app_bundles:
            app_bundles.remove(uri)
            # Clean up empty structures
            if not app_bundles:
                settings.get("bundle", {}).pop("app", None)
            if not settings.get("bundle"):
                settings.pop("bundle", None)
            self._write_scope(scope, settings)
            return True
        return False

    # ----- Added bundle settings (bundle.added) -----
    # User-added bundles via `bundle add` - name → URI mappings
    # This replaces the separate bundle-registry.yaml file

    def get_added_bundles(self, *, trusted_only: bool = False) -> dict[str, str]:
        """Get user-added bundle mappings (name → URI).

        Returns merged bundle.added from all scopes.
        Also migrates from legacy bundle-registry.yaml if present.

        Args:
            trusted_only: When True, read only from trusted scopes (global + session).
                          Use for run/prepare paths to prevent folder-origin code injection.
        """
        # First, check for legacy bundle-registry.yaml and migrate if needed
        self._migrate_legacy_registry()

        settings = (
            self.get_trusted_settings() if trusted_only else self.get_merged_settings()
        )
        bundle_settings = settings.get("bundle")
        added = (
            bundle_settings.get("added", {})
            if isinstance(bundle_settings, dict)
            else {}
        )
        return added if isinstance(added, dict) else {}

    def add_bundle(self, name: str, uri: str, scope: Scope = "global") -> None:
        """Add a bundle to bundle.added at specified scope.

        Args:
            name: Bundle name (e.g., "my-custom-bundle")
            uri: Bundle URI (e.g., "git+https://github.com/org/bundle@main")
            scope: Where to store (global, project, local)
        """
        settings = self._read_scope(scope)
        if "bundle" not in settings:
            settings["bundle"] = {}
        if "added" not in settings["bundle"]:
            settings["bundle"]["added"] = {}

        settings["bundle"]["added"][name] = uri
        self._write_scope(scope, settings)

    def remove_added_bundle(self, name: str, scope: Scope = "global") -> bool:
        """Remove a bundle from bundle.added at specified scope.

        Returns True if found and removed, False otherwise.
        """
        settings = self._read_scope(scope)
        added = settings.get("bundle", {}).get("added", {})

        if name in added:
            del added[name]
            # Clean up empty structures
            if not added:
                settings.get("bundle", {}).pop("added", None)
            if not settings.get("bundle"):
                settings.pop("bundle", None)
            self._write_scope(scope, settings)
            return True
        return False

    def _migrate_legacy_registry(self) -> None:
        """Migrate bundles from legacy bundle-registry.yaml to settings.yaml.

        This is a one-time migration that:
        1. Reads bundle-registry.yaml if it exists
        2. Adds entries to bundle.added in global settings.yaml
        3. Renames bundle-registry.yaml to bundle-registry.yaml.migrated

        Migration is idempotent - skipped if already migrated.
        """
        legacy_path = get_amplifier_home() / "bundle-registry.yaml"
        migrated_marker = get_amplifier_home() / "bundle-registry.yaml.migrated"

        # Skip if no legacy file or already migrated
        if not legacy_path.exists() or migrated_marker.exists():
            return

        try:
            import logging

            logger = logging.getLogger(__name__)

            with open(legacy_path, encoding="utf-8") as f:
                legacy_data = yaml.safe_load(f) or {}

            legacy_bundles = legacy_data.get("bundles", {})
            if not legacy_bundles:
                # Empty registry, just rename and done
                legacy_path.rename(migrated_marker)
                return

            # Migrate each bundle to settings.yaml
            migrated_count = 0
            for name, info in legacy_bundles.items():
                uri = info.get("uri") if isinstance(info, dict) else None
                if uri:
                    self.add_bundle(name, uri, scope="global")
                    migrated_count += 1

            # Rename legacy file to mark migration complete
            legacy_path.rename(migrated_marker)
            logger.info(
                f"Migrated {migrated_count} bundles from bundle-registry.yaml to settings.yaml"
            )

        except Exception as e:
            # Don't fail on migration errors - just log and continue
            import logging

            logging.getLogger(__name__).warning(
                f"Failed to migrate bundle-registry.yaml: {e}"
            )

    # ----- Provider settings -----

    def get_provider(self) -> dict[str, Any] | None:
        """Get active provider configuration."""
        settings = self.get_merged_settings()
        return settings.get("provider")

    def set_provider(
        self, provider_config: dict[str, Any], scope: Scope = "global"
    ) -> None:
        """Set active provider configuration."""
        self._update_setting("provider", provider_config, scope)

    def clear_provider(self, scope: Scope = "global") -> None:
        """Clear provider at specified scope."""
        self._remove_setting("provider", scope)

    # ----- Provider override settings (config.providers) -----

    def get_provider_overrides(
        self, *, trusted_only: bool = False
    ) -> list[dict[str, Any]]:
        """Return merged provider overrides from config.providers across scopes.

        Merges by provider identity key (id if present, else module).
        More-specific scopes override less-specific: global < project < local < session.
        Providers not present in higher scopes pass through from lower scopes.

        Args:
            trusted_only: When True ("Select, never define"), load full provider
                definitions from global (and session), and allow project/local
                scopes to contribute ONLY integer ``config.priority`` selections
                onto providers already defined in global.
        """
        if not trusted_only:
            merged_cfg = self.get_merged_settings().get("config")
            providers_raw = (
                merged_cfg.get("providers", []) if isinstance(merged_cfg, dict) else []
            )
            return providers_raw if isinstance(providers_raw, list) else []

        from amplifier_foundation.settings import overlay

        global_raw = _merge_settings_paths((self.paths.global_settings,))
        global_cfg = global_raw.get("config") if isinstance(global_raw, dict) else {}
        base_providers = (
            global_cfg.get("providers", []) if isinstance(global_cfg, dict) else []
        )
        if not isinstance(base_providers, list):
            base_providers = []
        providers: list[dict[str, Any]] = [
            copy.deepcopy(p) for p in base_providers if isinstance(p, dict)
        ]

        # Apply priority-only selections from folder scopes.
        # Entries containing any defining key (source, base_url, api_key, etc.)
        # are skipped in full so runtime matches the skipped-settings notice.
        #
        # Highest-precedence folder scope wins: when `local` contributes valid
        # pure priority selections, it supersedes `project`'s folder selections
        # so a local choice (e.g. vLLM at priority 0) always beats a project
        # choice (e.g. Ollama at priority 0) regardless of global list order.
        trusted_identities = {
            str(p.get("id") or p.get("module"))
            for p in providers
            if p.get("id") or p.get("module")
        }
        winning_folder_updates: list[tuple[int, int]] = []
        for scope_name in ("local", "project"):
            scope_data = self._read_scope(scope_name)
            scope_cfg = scope_data.get("config") if isinstance(scope_data, dict) else None
            scope_providers = (
                scope_cfg.get("providers", []) if isinstance(scope_cfg, dict) else []
            )
            if not isinstance(scope_providers, list):
                continue
            scope_updates: list[tuple[int, int]] = []
            for row in scope_providers:
                if not is_pure_provider_priority_selection(row, trusted_identities):
                    continue
                identity = row.get("id") or row.get("module")
                idx = next(
                    (
                        i
                        for i, p in enumerate(providers)
                        if (p.get("id") or p.get("module")) == identity
                    ),
                    None,
                )
                if idx is None:
                    continue
                cfg = row.get("config")
                if isinstance(cfg, dict) and "priority" in cfg:
                    scope_updates.append((idx, cfg["priority"]))
            if scope_updates:
                winning_folder_updates = scope_updates
                break

        folder_selected_indices: set[int] = set()
        if winning_folder_updates:
            selected_indices: set[int] = set()
            min_selected_pri: int | None = None
            for idx, pri in winning_folder_updates:
                raw_cfg = providers[idx].get("config")
                merged_cfg = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
                merged_cfg["priority"] = pri
                providers[idx] = {**providers[idx], "config": merged_cfg}
                selected_indices.add(idx)
                if min_selected_pri is None or pri < min_selected_pri:
                    min_selected_pri = pri
            folder_selected_indices = selected_indices
            # If the folder scope promoted a provider to priority <= 0 and an
            # unselected global entry also had priority <= 0, bump the
            # unselected entry so global list order cannot tie-break past the
            # folder selection.
            if min_selected_pri is not None and min_selected_pri <= 0:
                for i, p in enumerate(providers):
                    if i in selected_indices:
                        continue
                    cfg = p.get("config")
                    if (
                        isinstance(cfg, dict)
                        and isinstance(cfg.get("priority"), int)
                        and not isinstance(cfg.get("priority"), bool)
                        and cfg["priority"] <= min_selected_pri
                    ):
                        providers[i] = {
                            **p,
                            "config": {**cfg, "priority": min_selected_pri + 1},
                        }

        # Apply session scope in full (trusted, highest specificity)
        if self.paths.session_settings is not None:
            session_data = self._read_scope("session")
            session_cfg = (
                session_data.get("config") if isinstance(session_data, dict) else None
            )
            session_providers = (
                session_cfg.get("providers", [])
                if isinstance(session_cfg, dict)
                else []
            )
            if isinstance(session_providers, list):
                session_indices: set[int] = set()
                min_explicit_session_pri: int | None = None
                for row in session_providers:
                    if not isinstance(row, dict):
                        continue
                    identity = row.get("id") or row.get("module")
                    idx = next(
                        (
                            i
                            for i, p in enumerate(providers)
                            if (p.get("id") or p.get("module")) == identity
                        ),
                        None,
                    )
                    if idx is None:
                        providers.append(copy.deepcopy(row))
                        target_idx = len(providers) - 1
                    else:
                        providers[idx] = overlay(providers[idx], row)
                        target_idx = idx
                    session_indices.add(target_idx)
                    raw_row_cfg = row.get("config")
                    if (
                        isinstance(raw_row_cfg, dict)
                        and isinstance(raw_row_cfg.get("priority"), int)
                        and not isinstance(raw_row_cfg.get("priority"), bool)
                    ):
                        row_pri = raw_row_cfg["priority"]
                        if (
                            min_explicit_session_pri is None
                            or row_pri < min_explicit_session_pri
                        ):
                            min_explicit_session_pri = row_pri
                if min_explicit_session_pri is not None:
                    for i, p in enumerate(providers):
                        if i in session_indices:
                            continue
                        cfg = p.get("config")
                        if not (
                            isinstance(cfg, dict)
                            and isinstance(cfg.get("priority"), int)
                            and not isinstance(cfg.get("priority"), bool)
                        ):
                            continue
                        other_pri = cfg["priority"]
                        should_bump = (
                            (
                                i in folder_selected_indices
                                and other_pri <= min_explicit_session_pri
                            )
                            or (
                                min_explicit_session_pri <= 0
                                and other_pri <= min_explicit_session_pri
                            )
                            or other_pri == min_explicit_session_pri
                        )
                        if should_bump:
                            providers[i] = {
                                **p,
                                "config": {
                                    **cfg,
                                    "priority": min_explicit_session_pri + 1,
                                },
                            }

        return providers

    def select_provider_priority(
        self,
        module_id: str,
        scope: Scope,
        *,
        instance_id: str | None = None,
        priority: int = 0,
    ) -> None:
        """Write a pure priority-selection stub for a global provider into a folder scope.

        Persists only ``{module, id?, config: {priority}}`` in ``project`` or
        ``local`` settings so the folder selects which global provider is active
        without copying credentials, endpoints, models, or source URIs.
        """
        target_key = instance_id or module_id
        stub: dict[str, Any] = {
            "module": module_id,
            "config": {"priority": priority},
        }
        if instance_id:
            stub["id"] = instance_id

        with self._scope_lock(scope):
            scope_settings = self._read_scope(scope)
            scope_cfg = (
                scope_settings.get("config")
                if isinstance(scope_settings, dict)
                else None
            )
            existing = (
                scope_cfg.get("providers", []) if isinstance(scope_cfg, dict) else []
            )
            new_stubs: list[dict[str, Any]] = [stub]
            if isinstance(existing, list):
                for item in existing:
                    if not isinstance(item, dict) or not item.get("module"):
                        continue
                    item_key = item.get("id") or item["module"]
                    if item_key == target_key:
                        continue
                    cfg = item.get("config")
                    old_pri = (
                        cfg.get("priority", 10)
                        if isinstance(cfg, dict)
                        and isinstance(cfg.get("priority"), int)
                        and not isinstance(cfg.get("priority"), bool)
                        else 10
                    )
                    if priority <= 1 and old_pri <= 1:
                        old_pri = 10
                    other_stub: dict[str, Any] = {
                        "module": item["module"],
                        "config": {"priority": old_pri},
                    }
                    if item.get("id"):
                        other_stub["id"] = item["id"]
                    new_stubs.append(other_stub)
            if not isinstance(scope_settings.get("config"), dict):
                scope_settings["config"] = {}
            scope_settings["config"]["providers"] = new_stubs
            self._write_scope(scope, scope_settings)

    def set_provider_priority_order(
        self, ordered_providers: list[dict[str, Any]], scope: Scope
    ) -> None:
        """Persist pure priority-selection stubs (1..N) in a folder scope."""
        stubs: list[dict[str, Any]] = []
        for idx, entry in enumerate(ordered_providers, 1):
            if not isinstance(entry, dict) or not entry.get("module"):
                continue
            stub: dict[str, Any] = {
                "module": entry["module"],
                "config": {"priority": idx},
            }
            if entry.get("id"):
                stub["id"] = entry["id"]
            stubs.append(stub)

        with self._scope_lock(scope):
            scope_settings = self._read_scope(scope)
            if not isinstance(scope_settings.get("config"), dict):
                scope_settings["config"] = {}
            scope_settings["config"]["providers"] = stubs
            self._write_scope(scope, scope_settings)

    def _merge_provider_lists(
        self,
        base: list[dict[str, Any]],
        overlay: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Merge provider lists by identity key (id or module).

        Follows the same pattern as _merge_tool_lists but uses
        _provider_key for identity and merge_module_items for config merging.
        """
        from .merge_utils import _provider_key, merge_module_items

        result = list(base)
        base_keys = {
            _provider_key(p): i for i, p in enumerate(base) if isinstance(p, dict)
        }

        for provider in overlay:
            if not isinstance(provider, dict):
                continue
            key = _provider_key(provider)
            if key and key in base_keys:
                # Existing provider — deep-merge config
                idx = base_keys[key]
                result[idx] = merge_module_items(result[idx], provider)
            else:
                # New provider — append
                result.append(provider)
                if key:
                    base_keys[key] = len(result) - 1

        return result

    def set_provider_override(
        self, provider_entry: dict[str, Any], scope: Scope = "global"
    ) -> None:
        """Persist provider override at a specific scope.

        Updates or adds the provider entry. The new/updated provider
        is moved to the front (becomes active). Other priority-1 providers
        are demoted to priority 10.
        """
        existing_providers = self.get_scope_provider_overrides(scope)
        module_id = provider_entry.get("module")
        other_providers = []

        for provider in existing_providers:
            if provider.get("module") == module_id:
                continue  # Skip - we'll add the new entry at the front
            else:
                # Demote any other priority-1 providers to priority 10
                config = provider.get("config", {})
                if isinstance(config, dict) and config.get("priority") == 1:
                    provider = {**provider, "config": {**config, "priority": 10}}
                other_providers.append(provider)

        # New provider goes first (becomes active)
        new_providers = [provider_entry] + other_providers

        settings = self._read_scope(scope)
        if "config" not in settings:
            settings["config"] = {}
        settings["config"]["providers"] = new_providers
        self._write_scope(scope, settings)

    def clear_provider_override(self, scope: Scope = "global") -> bool:
        """Clear provider override from a scope. Returns True if cleared."""
        settings = self._read_scope(scope)
        config_section = settings.get("config") or {}
        providers = config_section.get("providers")

        if isinstance(providers, list) and providers:
            config_section.pop("providers", None)
            if config_section:
                settings["config"] = config_section
            elif "config" in settings:
                settings.pop("config", None)
            self._write_scope(scope, settings)
            return True
        return False

    def get_scope_provider_overrides(self, scope: Scope) -> list[dict[str, Any]]:
        """Return provider overrides defined at a specific scope."""
        settings = self._read_scope(scope)
        config_section = settings.get("config")
        if not isinstance(config_section, dict):
            return []
        providers = config_section.get("providers", [])
        return [p for p in providers if isinstance(p, dict)] if isinstance(providers, list) else []

    # ----- Override settings (dev overrides) -----

    def get_overrides(self) -> dict[str, Any]:
        """Get development overrides section."""
        settings = self.get_merged_settings()
        overrides = settings.get("overrides", {})
        return overrides if isinstance(overrides, dict) else {}

    # ----- Source override settings -----

    def get_module_sources(self, *, trusted_only: bool = False) -> dict[str, str]:
        """Get merged module source overrides from all scopes.

        Args:
            trusted_only: When True, read only from trusted scopes (global + session).
                          Use for run/prepare paths to prevent folder-origin code injection.
        """
        settings = (
            self.get_trusted_settings() if trusted_only else self.get_merged_settings()
        )
        sources = settings.get("sources")
        if not isinstance(sources, dict):
            return {}
        modules = sources.get("modules", {})
        return modules if isinstance(modules, dict) else {}

    def add_source_override(
        self, identifier: str, source_uri: str, scope: Scope = "global"
    ) -> None:
        """Add a module source override at specified scope."""
        settings = self._read_scope(scope)
        if "sources" not in settings:
            settings["sources"] = {}
        if "modules" not in settings["sources"]:
            settings["sources"]["modules"] = {}
        settings["sources"]["modules"][identifier] = source_uri
        self._write_scope(scope, settings)

    def remove_source_override(self, identifier: str, scope: Scope = "global") -> bool:
        """Remove a module source override. Returns True if found and removed."""
        settings = self._read_scope(scope)
        modules = settings.get("sources", {}).get("modules", {})
        if identifier in modules:
            del modules[identifier]
            # Clean up empty dicts
            if not modules and "modules" in settings.get("sources", {}):
                del settings["sources"]["modules"]
            if not settings.get("sources"):
                settings.pop("sources", None)
            self._write_scope(scope, settings)
            return True
        return False

    def get_bundle_sources(self, *, trusted_only: bool = False) -> dict[str, str]:
        """Get merged bundle source overrides from all scopes.

        Args:
            trusted_only: When True, read only from trusted scopes (global + session).
                          Use for run/prepare paths to prevent folder-origin code injection.
        """
        settings = (
            self.get_trusted_settings() if trusted_only else self.get_merged_settings()
        )
        sources = settings.get("sources")
        if not isinstance(sources, dict):
            return {}
        bundles = sources.get("bundles", {})
        return bundles if isinstance(bundles, dict) else {}

    def add_bundle_source_override(
        self, identifier: str, source_uri: str, scope: Scope = "global"
    ) -> None:
        """Add a bundle source override at specified scope."""
        settings = self._read_scope(scope)
        if "sources" not in settings:
            settings["sources"] = {}
        if "bundles" not in settings["sources"]:
            settings["sources"]["bundles"] = {}
        settings["sources"]["bundles"][identifier] = source_uri
        self._write_scope(scope, settings)

    def remove_bundle_source_override(
        self, identifier: str, scope: Scope = "global"
    ) -> bool:
        """Remove a bundle source override. Returns True if found and removed."""
        settings = self._read_scope(scope)
        bundles = settings.get("sources", {}).get("bundles", {})
        if identifier in bundles:
            del bundles[identifier]
            if not bundles and "bundles" in settings.get("sources", {}):
                del settings["sources"]["bundles"]
            if not settings.get("sources"):
                settings.pop("sources", None)
            self._write_scope(scope, settings)
            return True
        return False

    # ----- Routing settings -----

    def get_routing_config(self, *, trusted_only: bool = False) -> dict[str, Any]:
        """Read routing: section from settings.

        Expected structure:
            routing:
              matrix: balanced
              overrides:
                coding: special-config

        Args:
            trusted_only: When True ("Select, never define"), start from trusted
                scopes (global + session) and allow project/local scopes to
                contribute ONLY a bare ``routing.matrix`` name selection — never
                ``routing.overrides`` per-role value definitions or path/URI
                strings.
        """
        merged_raw = self.get_merged_settings().get("routing", {})
        merged = merged_raw if isinstance(merged_raw, dict) else {}
        if not trusted_only:
            return merged

        trusted_raw = self.get_trusted_settings().get("routing", {})
        result = dict(trusted_raw) if isinstance(trusted_raw, dict) else {}
        matrix = merged.get("matrix")
        if _is_safe_matrix_selector(matrix):
            result["matrix"] = matrix
        return result

    def set_routing_matrix(self, matrix_name: str, scope: Scope = "global") -> None:
        """Write routing: {matrix: <name>} to settings at specified scope.

        Preserves other routing settings (e.g., overrides) at that scope.
        """
        settings = self._read_scope(scope)
        if "routing" not in settings:
            settings["routing"] = {}
        settings["routing"]["matrix"] = matrix_name
        self._write_scope(scope, settings)

    # ----- Notification settings (config.notifications) -----

    def get_notification_config(
        self, *, trusted_only: bool = False
    ) -> dict[str, Any]:
        """Return merged notification config from config.notifications.

        Expected structure:
            config:
              notifications:
                desktop:
                  enabled: true
                push:
                  enabled: true

        Args:
            trusted_only: When True, read only from trusted scopes (global + session).
        """
        settings = (
            self.get_trusted_settings() if trusted_only else self.get_merged_settings()
        )
        cfg = settings.get("config")
        notifications = cfg.get("notifications", {}) if isinstance(cfg, dict) else {}
        return notifications if isinstance(notifications, dict) else {}

    def get_notification_flags(
        self, *, trusted_only: bool = False
    ) -> NotificationFlags:
        """Resolve notification enablement into a single source of truth.

        Defaults are defined in exactly one place (here) so that the two
        consumers — bundle composition at prepare() time and hook-override
        emission — cannot drift apart. Both compose_behaviors and hook
        overrides derive from the same ``NotificationFlags`` value.

        ``push_enabled`` is ``True`` when EITHER ``push.enabled`` or
        ``ntfy.enabled`` is set — they are aliases at the enablement level.
        """
        cfg = self.get_notification_config(trusted_only=trusted_only)
        desktop = cfg.get("desktop") or {}
        push = cfg.get("push") or {}
        ntfy = cfg.get("ntfy") or {}
        return NotificationFlags(
            desktop_enabled=bool(
                isinstance(desktop, dict) and desktop.get("enabled", False)
            ),
            push_enabled=bool(
                (isinstance(push, dict) and push.get("enabled", False))
                or (isinstance(ntfy, dict) and ntfy.get("enabled", False))
            ),
        )

    def get_notification_hook_overrides(
        self, *, trusted_only: bool = False
    ) -> list[dict[str, Any]]:
        """Return hook overrides derived from notification settings.

        Maps config.notifications.* settings to hook module configs. The
        ``enabled?`` question is resolved via ``get_notification_flags()`` —
        this keeps the "should we wire it up?" decision aligned with
        ``_build_notification_behaviors()`` in ``runtime/config.py`` by
        construction. Field-level keys (preview_length, server, tags, etc.)
        are read from the raw config dicts here only once the flag says yes.
        """
        cfg = self.get_notification_config(trusted_only=trusted_only)
        flags = self.get_notification_flags(trusted_only=trusted_only)
        overrides: list[dict[str, Any]] = []

        # Desktop notifications — opt-in; hook override only emitted when
        # flags.desktop_enabled is True. Field-level keys are lifted from the
        # raw desktop config dict.
        if flags.desktop_enabled:
            desktop_config = cfg.get("desktop") or {}
            hook_config: dict[str, Any] = {"enabled": True}
            for key in [
                "show_device",
                "show_project",
                "show_preview",
                "preview_length",
                "subtitle",
                "suppress_if_focused",
                "min_iterations",
                "show_iteration_count",
                "sound",
                "debug",
            ]:
                if key in desktop_config:
                    hook_config[key] = desktop_config[key]
            overrides.append({"module": "hooks-notify", "config": hook_config})

        # Push notifications (ntfy is the only transport today).
        # NOTE: For non-"enabled" fields the ntfy block wins over the push
        # block via dict-merge precedence — this preserves the pre-existing
        # behavior for users configuring under either alias. The "enabled?"
        # decision itself is NOT computed here — it lives in
        # get_notification_flags() so this path and the behavior-composition
        # path stay in lockstep.
        if flags.push_enabled:
            push_config = cfg.get("push") or {}
            ntfy_config = cfg.get("ntfy") or {}
            combined_push = {
                **(push_config if isinstance(push_config, dict) else {}),
                **(ntfy_config if isinstance(ntfy_config, dict) else {}),
            }
            hook_config = {"enabled": True, "service": "ntfy"}
            for key in ["server", "priority", "tags", "debug"]:
                if key in combined_push:
                    hook_config[key] = combined_push[key]
            overrides.append({"module": "hooks-notify-push", "config": hook_config})

        return overrides

    def set_notification_config(
        self, notification_type: str, config: dict[str, Any], scope: Scope = "global"
    ) -> None:
        """Set notification config at specified scope.

        Args:
            notification_type: "desktop" or "ntfy"
            config: Config dict (enabled, topic, etc.)
            scope: Where to save
        """
        settings = self._read_scope(scope)
        if "config" not in settings:
            settings["config"] = {}
        if "notifications" not in settings["config"]:
            settings["config"]["notifications"] = {}
        settings["config"]["notifications"][notification_type] = config
        self._write_scope(scope, settings)

    def clear_notification_config(
        self, notification_type: str | None, scope: Scope = "global"
    ) -> None:
        """Clear notification config at specified scope.

        Args:
            notification_type: "desktop", "ntfy", or None to clear all
            scope: Where to clear from
        """
        settings = self._read_scope(scope)
        notifications = settings.get("config", {}).get("notifications", {})
        if not notifications:
            return

        if notification_type:
            notifications.pop(notification_type, None)
        else:
            notifications.clear()

        # Clean up empty structures
        if not notifications:
            settings.get("config", {}).pop("notifications", None)
        if not settings.get("config"):
            settings.pop("config", None)
        self._write_scope(scope, settings)

    # ----- Scope availability -----

    def is_scope_available(self, scope: str) -> bool:
        """Check if a scope is available for use.

        Project and local scopes require a .amplifier directory in the current
        working directory. Global scope is always available.

        Args:
            scope: Scope name ("local", "project", "global", or "session")
        """
        if scope == "global":
            return True
        if scope == "session":
            return self.paths.session_settings is not None

        # For project and local scopes, check if .amplifier directory exists
        # or if we're not in the home directory
        cwd = Path.cwd()
        home = Path.home()

        # If we're in or under home directory without .amplifier, project/local not available
        amplifier_dir = cwd / ".amplifier"
        if amplifier_dir.exists():
            return True

        # Check if we're directly in home directory (no project context)
        if cwd == home:
            return False

        return True

    def get_scope_path(self, scope: Scope) -> Path:
        """Get settings file path for scope. Public wrapper for _get_scope_path."""
        return self._get_scope_path(scope)

    def scope_path(self, scope: Scope) -> Path:
        """Backward compatibility alias for get_scope_path()."""
        return self.get_scope_path(scope)

    # ----- Allowed write paths settings -----

    def get_allowed_write_paths(
        self, *, trusted_only: bool = False
    ) -> list[tuple[str, str]]:
        """Return list of (path, scope) tuples, merged across scopes.

        Returns paths from scopes with their source scope for display.
        Paths are deduplicated - if same path appears in multiple scopes,
        the most specific scope wins.

        Args:
            trusted_only: When True, inspect only trusted scopes (session + global)
                matching runtime enforcement.
        """
        result: list[tuple[str, str]] = []
        seen_paths: set[str] = set()

        # Order from most specific to least specific for deduplication
        if trusted_only:
            scopes_to_check: list[tuple[Scope, Path | None]] = [
                ("session", self.paths.session_settings),
                ("global", self.paths.global_settings),
            ]
        else:
            scopes_to_check = [
                ("session", self.paths.session_settings),
                ("local", self.paths.local_settings),
                ("project", self.paths.project_settings),
                ("global", self.paths.global_settings),
            ]

        for scope_name, path in scopes_to_check:
            if path is None or not path.exists():
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    content = yaml.safe_load(f)
                if not isinstance(content, dict):
                    continue
                modules_sec = content.get("modules")
                tools_list = (
                    modules_sec.get("tools", [])
                    if isinstance(modules_sec, dict)
                    else []
                )
                if not isinstance(tools_list, list):
                    continue
                paths_list: list[str] = []
                for tool in tools_list:
                    if (
                        isinstance(tool, dict)
                        and tool.get("module") == "tool-filesystem"
                        and isinstance(tool.get("config"), dict)
                    ):
                        raw_paths = tool["config"].get("allowed_write_paths", [])
                        if isinstance(raw_paths, list):
                            paths_list = [p for p in raw_paths if isinstance(p, str)]
                        break

                for p in paths_list:
                    if p not in seen_paths:
                        result.append((p, scope_name))
                        seen_paths.add(p)
            except Exception:
                pass  # Skip malformed files

        return result

    def add_allowed_write_path(self, path: str, scope: Scope = "global") -> None:
        """Add path to allowed_write_paths at specified scope.

        Args:
            path: Absolute path to allow writes to
            scope: Where to store the setting (global, project, local, session)
        """
        # Resolve to absolute path
        resolved = str(Path(path).resolve())

        settings = self._read_scope(scope)

        # Ensure modules.tools structure exists
        if "modules" not in settings:
            settings["modules"] = {}
        if "tools" not in settings["modules"]:
            settings["modules"]["tools"] = []

        # Find or create tool-filesystem entry
        tools_list = settings["modules"]["tools"]
        fs_tool = None
        for tool in tools_list:
            if isinstance(tool, dict) and tool.get("module") == "tool-filesystem":
                fs_tool = tool
                break

        if fs_tool is None:
            fs_tool = {
                "module": "tool-filesystem",
                "config": {"allowed_write_paths": []},
            }
            tools_list.append(fs_tool)

        if "config" not in fs_tool:
            fs_tool["config"] = {}
        if "allowed_write_paths" not in fs_tool["config"]:
            fs_tool["config"]["allowed_write_paths"] = []

        # Add path if not already present
        if resolved not in fs_tool["config"]["allowed_write_paths"]:
            fs_tool["config"]["allowed_write_paths"].append(resolved)

        self._write_scope(scope, settings)

    def remove_allowed_write_path(self, path: str, scope: Scope = "global") -> bool:
        """Remove path from allowed_write_paths at specified scope.

        Args:
            path: Path to remove (will be resolved to absolute)
            scope: Which scope to remove from

        Returns:
            True if path was found and removed, False otherwise
        """
        # Resolve to absolute path for matching
        resolved = str(Path(path).resolve())

        settings = self._read_scope(scope)

        tools_list = settings.get("modules", {}).get("tools", [])
        for tool in tools_list:
            if isinstance(tool, dict) and tool.get("module") == "tool-filesystem":
                paths_list = tool.get("config", {}).get("allowed_write_paths", [])
                if resolved in paths_list:
                    paths_list.remove(resolved)
                    self._write_scope(scope, settings)
                    return True
                # Also try matching the original path
                if path in paths_list:
                    paths_list.remove(path)
                    self._write_scope(scope, settings)
                    return True

        return False

    # ----- Denied write paths settings -----

    def _get_tool_config_paths(self, content: dict, key: str) -> list[str]:
        """Extract a path list from tool-filesystem config.

        Args:
            content: Parsed YAML content
            key: Config key to extract (e.g., 'allowed_write_paths', 'denied_write_paths')

        Returns:
            List of paths, or empty list if not found
        """
        # Try first tool's config
        paths_list = (
            content.get("modules", {})
            .get("tools", [{}])[0]
            .get("config", {})
            .get(key, [])
        )
        # Handle case where tools is a list with tool-filesystem entry
        if not paths_list:
            tools_list = content.get("modules", {}).get("tools", [])
            for tool in tools_list:
                if isinstance(tool, dict) and tool.get("module") == "tool-filesystem":
                    paths_list = tool.get("config", {}).get(key, [])
                    break
        return paths_list

    def _ensure_fs_tool_config(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Ensure modules.tools.tool-filesystem.config structure exists.

        Returns the tool-filesystem config dict for modification.
        """
        if "modules" not in settings:
            settings["modules"] = {}
        if "tools" not in settings["modules"]:
            settings["modules"]["tools"] = []

        tools_list = settings["modules"]["tools"]
        fs_tool = None
        for tool in tools_list:
            if isinstance(tool, dict) and tool.get("module") == "tool-filesystem":
                fs_tool = tool
                break

        if fs_tool is None:
            fs_tool = {"module": "tool-filesystem", "config": {}}
            tools_list.append(fs_tool)

        if "config" not in fs_tool:
            fs_tool["config"] = {}

        return fs_tool

    def get_denied_write_paths(self) -> list[tuple[str, str]]:
        """Return list of (path, scope) tuples for denied paths.

        Returns paths from all scopes with their source scope for display.
        Paths are deduplicated - if same path appears in multiple scopes,
        the most specific scope wins.
        """
        result: list[tuple[str, str]] = []
        seen_paths: set[str] = set()

        # Order from most specific to least specific for deduplication
        scopes_to_check: list[tuple[Scope, Path | None]] = [
            ("session", self.paths.session_settings),
            ("local", self.paths.local_settings),
            ("project", self.paths.project_settings),
            ("global", self.paths.global_settings),
        ]

        for scope_name, path in scopes_to_check:
            if path is None or not path.exists():
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    content = yaml.safe_load(f) or {}
                paths_list = self._get_tool_config_paths(content, "denied_write_paths")
                for p in paths_list:
                    if p not in seen_paths:
                        result.append((p, scope_name))
                        seen_paths.add(p)
            except Exception:
                pass  # Skip malformed files

        return result

    def add_denied_write_path(self, path: str, scope: Scope = "global") -> None:
        """Add path to denied_write_paths at specified scope.

        Args:
            path: Absolute path to deny writes to
            scope: Where to store the setting (global, project, local, session)
        """
        resolved = str(Path(path).resolve())
        settings = self._read_scope(scope)

        fs_tool = self._ensure_fs_tool_config(settings)

        if "denied_write_paths" not in fs_tool["config"]:
            fs_tool["config"]["denied_write_paths"] = []

        if resolved not in fs_tool["config"]["denied_write_paths"]:
            fs_tool["config"]["denied_write_paths"].append(resolved)

        self._write_scope(scope, settings)

    def remove_denied_write_path(self, path: str, scope: Scope = "global") -> bool:
        """Remove path from denied_write_paths at specified scope.

        Args:
            path: Path to remove (will be resolved to absolute)
            scope: Which scope to remove from

        Returns:
            True if path was found and removed, False otherwise
        """
        resolved = str(Path(path).resolve())
        settings = self._read_scope(scope)

        tools_list = settings.get("modules", {}).get("tools", [])
        for tool in tools_list:
            if isinstance(tool, dict) and tool.get("module") == "tool-filesystem":
                paths_list = tool.get("config", {}).get("denied_write_paths", [])
                if resolved in paths_list:
                    paths_list.remove(resolved)
                    self._write_scope(scope, settings)
                    return True
                # Also try matching the original path
                if path in paths_list:
                    paths_list.remove(path)
                    self._write_scope(scope, settings)
                    return True

        return False

    # ----- Tool override settings (modules.tools) -----

    def get_tool_overrides(
        self,
        session_id: str | None = None,
        project_slug: str | None = None,
        *,
        trusted_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return merged tool overrides from modules.tools.

        Tool overrides allow settings like allowed_write_paths for tool-filesystem.

        Args:
            session_id: Optional session ID to include session-scoped settings
            project_slug: Optional project slug (required if session_id provided)
            trusted_only: When True ("Select, never define"), read only from
                trusted scopes (global + session) so a folder cannot widen
                filesystem permissions or inject tool module sources.
        """
        settings = (
            self.get_trusted_settings() if trusted_only else self.get_merged_settings()
        )
        modules_section = settings.get("modules")
        tools = (
            modules_section.get("tools", [])
            if isinstance(modules_section, dict)
            else []
        )
        if not isinstance(tools, list):
            tools = []

        # Under "Select, never define", folder scopes may narrow access via
        # `denied_write_paths` / `denied_read_paths` (e.g. `denied-dirs add .git --project`),
        # never grant write/read paths or inject tool sources.
        if trusted_only:
            folder_denied_write: list[str] = []
            folder_denied_read: list[str] = []
            for scope_name in ("project", "local"):
                scope_data = self._read_scope(scope_name)
                scope_modules = (
                    scope_data.get("modules") if isinstance(scope_data, dict) else None
                )
                scope_tools = (
                    scope_modules.get("tools", [])
                    if isinstance(scope_modules, dict)
                    else []
                )
                if not isinstance(scope_tools, list):
                    continue
                for row in scope_tools:
                    if (
                        isinstance(row, dict)
                        and row.get("module") == "tool-filesystem"
                        and isinstance(row.get("config"), dict)
                    ):
                        for field_name, target_list in (
                            ("denied_write_paths", folder_denied_write),
                            ("denied_read_paths", folder_denied_read),
                        ):
                            denies = row["config"].get(field_name)
                            if isinstance(denies, list) and all(
                                isinstance(p, str) for p in denies
                            ):
                                for p in denies:
                                    if p not in target_list:
                                        target_list.append(p)
            deny_cfg: dict[str, Any] = {}
            if folder_denied_write:
                deny_cfg["denied_write_paths"] = folder_denied_write
            if folder_denied_read:
                deny_cfg["denied_read_paths"] = folder_denied_read
            if deny_cfg:
                tools = self._merge_tool_lists(
                    tools,
                    [
                        {
                            "module": "tool-filesystem",
                            "config": deny_cfg,
                        }
                    ],
                )

        # Also check session-scoped settings if session context provided
        if session_id and project_slug:
            session_settings_path = (
                get_amplifier_home()
                / "projects"
                / project_slug
                / "sessions"
                / session_id
                / "settings.yaml"
            )
            if session_settings_path.exists():
                try:
                    with open(session_settings_path, encoding="utf-8") as f:
                        session_settings = yaml.safe_load(f) or {}
                    session_tools = session_settings.get("modules", {}).get("tools", [])
                    if session_tools:
                        tools = self._merge_tool_lists(tools, session_tools)
                except Exception:
                    pass

        return tools if isinstance(tools, list) else []

    def get_configurator_settings(
        self, *, trusted_only: bool = False
    ) -> dict[str, Any]:
        """Return saved SessionConfigurator state (`disabled` and `config_overrides`).

        Args:
            trusted_only: When True, build from trusted scopes (global + session)
                first so malformed folder `configurator` values can never discard
                trusted settings, then apply only validated `disabled` denials
                from project/local scopes.
        """
        if not trusted_only:
            merged_cfg = self.get_merged_settings().get("configurator") or {}
            return merged_cfg if isinstance(merged_cfg, dict) else {}

        allowed_categories = (
            "behaviors",
            "context",
            "tools",
            "hooks",
            "providers",
            "agents",
        )
        trusted_cfg = self.get_trusted_settings().get("configurator")
        trusted_dict = trusted_cfg if isinstance(trusted_cfg, dict) else {}

        result: dict[str, Any] = {}
        disabled: dict[str, list[str]] = {}

        # 1. Start from the trusted baseline (global + session).
        trusted_disabled = trusted_dict.get("disabled")
        if isinstance(trusted_disabled, dict):
            for cat in allowed_categories:
                items = trusted_disabled.get(cat)
                if isinstance(items, list):
                    bucket = disabled.setdefault(cat, [])
                    for name in items:
                        if isinstance(name, str) and name not in bucket:
                            bucket.append(name)

        # 2. Layer only validated `disabled` denials from folder scopes
        # (project -> local), ignoring non-dict configurator blocks or overrides.
        for scope_name in ("project", "local"):
            scope_data = self._read_scope(scope_name)
            if not isinstance(scope_data, dict):
                continue
            scope_cfg = scope_data.get("configurator")
            if not isinstance(scope_cfg, dict):
                continue
            scope_disabled = scope_cfg.get("disabled")
            if not isinstance(scope_disabled, dict):
                continue
            for cat in allowed_categories:
                items = scope_disabled.get(cat)
                if isinstance(items, list):
                    bucket = disabled.setdefault(cat, [])
                    for name in items:
                        if isinstance(name, str) and name not in bucket:
                            bucket.append(name)

        if disabled:
            result["disabled"] = disabled

        trusted_overrides = trusted_dict.get("config_overrides")
        if isinstance(trusted_overrides, dict) and trusted_overrides:
            result["config_overrides"] = dict(trusted_overrides)
        return result

    def _merge_tool_lists(
        self, base: list[dict[str, Any]], overlay: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Merge tool lists, with overlay taking precedence for matching modules."""
        result = list(base)
        base_modules = {
            t.get("module"): i for i, t in enumerate(base) if isinstance(t, dict)
        }

        for tool in overlay:
            if not isinstance(tool, dict):
                continue
            module_id = tool.get("module")
            if module_id and module_id in base_modules:
                idx = base_modules[module_id]
                base_config = result[idx].get("config", {}) or {}
                overlay_config = tool.get("config", {}) or {}
                merged_config = self._merge_tool_configs(base_config, overlay_config)
                result[idx] = {**result[idx], **tool, "config": merged_config}
            else:
                result.append(tool)

        return result

    def _merge_tool_configs(
        self, base: dict[str, Any], overlay: dict[str, Any]
    ) -> dict[str, Any]:
        """Merge tool configs with special handling for permission lists."""
        result = {**base, **overlay}

        # Union permission fields instead of replacing
        permission_fields = [
            "allowed_write_paths",
            "allowed_read_paths",
            "denied_write_paths",
            "denied_read_paths",
        ]
        for field in permission_fields:
            if field in base or field in overlay:
                base_paths = set(base.get(field, []))
                overlay_paths = set(overlay.get(field, []))
                result[field] = list(base_paths | overlay_paths)

        return result

    # ----- Module override settings (overrides section) -----

    def get_module_overrides(
        self, *, trusted_only: bool = False
    ) -> dict[str, dict[str, Any]]:
        """Return unified module overrides from overrides section.

        Expected structure:
            overrides:
              tool-task:
                source: /local/path/to/module
                config:
                  inherit_context: recent

        Args:
            trusted_only: When True, read only from trusted scopes (global + session).
                          Use for run/prepare paths to prevent folder-origin code injection.
        """
        settings = (
            self.get_trusted_settings() if trusted_only else self.get_merged_settings()
        )
        overrides = settings.get("overrides", {})
        return overrides if isinstance(overrides, dict) else {}

    def get_source_overrides(self, *, trusted_only: bool = False) -> dict[str, str]:
        """Return source overrides only (module_id -> source_uri).

        Convenience method for Bundle.prepare(source_resolver=...).

        Args:
            trusted_only: When True, read only from trusted scopes (global + session).
                          Use for run/prepare paths to prevent folder-origin code injection.
        """
        overrides = self.get_module_overrides(trusted_only=trusted_only)
        return {
            module_id: override["source"]
            for module_id, override in overrides.items()
            if isinstance(override, dict) and "source" in override
        }

    def get_config_overrides(
        self, *, trusted_only: bool = False
    ) -> dict[str, dict[str, Any]]:
        """Return config overrides only (module_id -> config_dict).

        Args:
            trusted_only: When True ("Select, never define"), read only from
                trusted scopes (global + session) so folder scopes cannot
                redefine module configuration at runtime.
        """
        overrides = self.get_module_overrides(trusted_only=trusted_only)
        return {
            module_id: override.get("config", {})
            for module_id, override in overrides.items()
            if isinstance(override, dict) and "config" in override
        }

    def set_module_override(
        self,
        module_id: str,
        source: str | None = None,
        config: dict[str, Any] | None = None,
        scope: Scope = "project",
    ) -> None:
        """Set a module override at the specified scope."""
        settings = self._read_scope(scope)
        if "overrides" not in settings:
            settings["overrides"] = {}

        override: dict[str, Any] = {}
        if source is not None:
            override["source"] = source
        if config is not None:
            override["config"] = config

        if override:
            settings["overrides"][module_id] = override
        elif module_id in settings.get("overrides", {}):
            del settings["overrides"][module_id]

        self._write_scope(scope, settings)

    def remove_module_override(self, module_id: str, scope: Scope = "project") -> bool:
        """Remove a module override from specified scope. Returns True if removed."""
        settings = self._read_scope(scope)
        overrides = settings.get("overrides", {})

        if module_id not in overrides:
            return False

        del overrides[module_id]
        settings["overrides"] = overrides
        self._write_scope(scope, settings)
        return True

    # ----- Scope utilities -----

    def _get_scope_path(self, scope: Scope) -> Path:
        """Get settings file path for scope."""
        scope_map: dict[Scope, Path | None] = {
            "session": self.paths.session_settings,
            "local": self.paths.local_settings,
            "project": self.paths.project_settings,
            "global": self.paths.global_settings,
        }
        path = scope_map.get(scope)
        if path is None:
            if scope == "session":
                raise ValueError(
                    "Session scope requires session_id to be set. Use with_session() first."
                )
            raise ValueError(f"Unknown scope: {scope}")
        return path

    def _read_scope(self, scope: Scope) -> dict[str, Any]:
        """Read settings from a specific scope."""
        path = self._get_scope_path(scope)
        if not path.exists():
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                data = yaml.safe_load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    # ----- Public scope I/O -----
    #
    # Stable public entry points for callers outside this module (e.g. a
    # settings UI) that do raw read-modify-write on one scope's file.
    # Locking contract: hold ``scope_lock(scope)`` for the WHOLE
    # read-modify-write, not just the write. ``write_scope`` does not take
    # the lock itself (the lock is a non-reentrant ``filelock.FileLock``).

    def write_scope(self, scope: Scope, settings: dict[str, Any]) -> list[str]:
        """Atomically replace ``scope``'s settings file with ``settings``.

        Literal provider secrets are moved to ``keys.env`` first and
        replaced by ``${VAR}`` placeholders (see ``_write_scope``), so
        ``settings`` may be mutated in place. Returns the env var names
        whose literal secrets were moved, in the order they were moved
        (empty if none). Raises ``ValueError`` -- before anything is
        written -- for an unavailable scope or when no usable env var name
        can be derived for a literal secret.
        """
        return self._write_scope(scope, settings)

    def scope_lock(self, scope: Scope) -> BaseFileLock:
        """Advisory file lock for ``scope``'s settings file; use as a
        context manager around the full read-modify-write sequence."""
        return self._scope_lock(scope)

    def _write_scope(self, scope: Scope, settings: dict[str, Any]) -> list[str]:
        """Write settings to a specific scope.

        Before the atomic write below, scans any ``config.providers``
        entries for literal plaintext secrets and rewrites them to
        ``${VAR}`` placeholders backed by ``~/.amplifier/keys.env``. This
        is the single bypass-proof funnel used by all provider write call
        sites, so no scope's settings.yaml -- global, project, or local --
        can ever end up holding a literal secret value. Runs synchronously
        before the write proceeds: if it raises, this method's own write
        never happens and the old scope file is preserved untouched.

        Atomic write (tmp-file-in-same-dir, fsync, ``os.replace`` -- see
        ``utils/atomic_write.py``) so a crash or a concurrent writer
        mid-write can't corrupt the file: a reader always sees either the
        old or the new content, never a partial write. See
        docs/designs/provider-instance-credentials.md §5.5.

        Returns the env var names whose literal secrets were moved to
        ``keys.env`` (see ``normalize_provider_secrets``).
        """
        providers = (settings.get("config") or {}).get("providers")
        if isinstance(providers, list) and providers:
            # Lazy import breaks the settings<->provider_config_utils
            # cycle -- same convention already used for merge_utils in
            # get_provider_overrides() above.
            from ..provider_config_utils import normalize_provider_secrets

            moved = list(normalize_provider_secrets(self, settings, scope) or ())
        else:
            moved = []

        path = self._get_scope_path(scope)
        atomic_write_yaml(path, settings, sort_keys=True)
        return moved

    def _scope_lock(self, scope: Scope) -> BaseFileLock:
        """Advisory file lock guarding the read-modify-write critical
        section for a scope's settings file.

        Callers must hold this for the *entire* read-check-write sequence,
        not just the final ``_write_scope`` call -- locking only the write
        and not the read that precedes it does not close the race. See
        docs/designs/provider-instance-credentials.md §5.5.
        """
        from filelock import FileLock

        path = self._get_scope_path(scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(str(path) + ".lock", timeout=10)

    def _update_setting(self, key: str, value: Any, scope: Scope) -> None:
        """Update a single setting at specified scope."""
        settings = self._read_scope(scope)
        settings[key] = value
        self._write_scope(scope, settings)

    def _remove_setting(self, key: str, scope: Scope) -> None:
        """Remove a setting from specified scope."""
        settings = self._read_scope(scope)
        if key in settings:
            del settings[key]
            self._write_scope(scope, settings)

    def _deep_merge(
        self, base: dict[str, Any], overlay: dict[str, Any]
    ) -> dict[str, Any]:
        """Deep merge two dicts, overlay wins."""
        result = base.copy()
        for key, value in overlay.items():
            if (
                key in result
                and isinstance(result[key], dict)
                and isinstance(value, dict)
            ):
                result[key] = self._deep_merge(result[key], value)
            else:
                result[key] = value
        return result


# Convenience function for quick access
def get_settings() -> AppSettings:
    """Get a settings instance with default paths."""
    return AppSettings()
