"""App-layer bundle discovery implementing filesystem search paths.

This module implements CLI-specific bundle discovery with search paths.

Per KERNEL_PHILOSOPHY: Search paths are APP LAYER POLICY.
Per MODULAR_DESIGN_PHILOSOPHY: Bundles are just content - mechanism is generic.

Uses BundleRegistry from amplifier-foundation for central bundle management,
adding CLI-specific policy (search paths, well-known bundles).

Packaged bundles (foundation, design-intelligence, recipes, etc.) are discovered
via a general mechanism that finds bundles co-located with Python packages.
This is app-layer policy - the foundation library knows nothing about specific bundles.
"""

from __future__ import annotations

import importlib
import logging
import os
from pathlib import Path
from pathlib import PurePosixPath
from pathlib import PureWindowsPath

from amplifier_foundation import BundleRegistry
from amplifier_foundation.paths.resolution import get_amplifier_home


logger = logging.getLogger(__name__)

# ===========================================================================
# WELL-KNOWN BUNDLES (APP-LAYER POLICY)
# ===========================================================================
DEFAULT_BUNDLE = "anchors-amp-dev"

# Following the foundation-first pattern (see AGENTS.md "Foundation-First
# Development Strategy"), these are bundles the CLI knows about by default.
#
# Each entry maps bundle name → info dict with:
#   - package: Python package name (for local editable install check)
#   - remote: Git URL (fallback when package not installed)
#   - show_in_list: Whether to show in default `bundle list` output (default: True)
#
# Local package is checked first for performance (editable installs).
# Remote URL is used as fallback, ensuring bundles ALWAYS resolve.
WELL_KNOWN_BUNDLES: dict[str, dict[str, str | bool]] = {
    "foundation": {
        "package": "amplifier_foundation",
        "remote": "git+https://github.com/microsoft/amplifier-foundation@main",
        "show_in_list": False,  # Namespace resolution and legacy selections
    },
    # Lean principle-driven bundle, the canonical base for authoring new roots.
    "anchors": {
        "package": "",  # No Python package - bundle-only
        "remote": "git+https://github.com/microsoft/amplifier-foundation@main#subdirectory=bundles/anchors/bundle.md",
        "show_in_list": True,
    },
    # CLI default when no bundle is explicitly configured.
    "anchors-amp-dev": {
        "package": "",  # No Python package - bundle-only
        "remote": "git+https://github.com/microsoft/amplifier-foundation@main#subdirectory=bundles/anchors-amp-dev/bundle.md",
        "show_in_list": True,
    },
    "recipes": {
        "package": "",  # No Python package - bundle-only
        "remote": "git+https://github.com/microsoft/amplifier-bundle-recipes@main",
        "show_in_list": False,  # Included by foundation, not standalone
    },
    "design-intelligence": {
        "package": "",  # No Python package - bundle-only
        "remote": "git+https://github.com/microsoft/amplifier-bundle-design-intelligence@main",
        "show_in_list": False,  # Included by foundation, not standalone
    },
    # Experimental delegation-only bundle (subdirectory of foundation)
    "exp-delegation": {
        "package": "",  # Experimental bundle in foundation/experiments/
        "remote": "git+https://github.com/microsoft/amplifier-foundation@main#subdirectory=experiments/delegation-only",
        "show_in_list": False,  # Retained for legacy selections
    },
    # Amplifier ecosystem development bundle - multi-repo workflows, shadow environments
    "amplifier-dev": {
        "package": "",  # Bundle in foundation/bundles/
        "remote": "git+https://github.com/microsoft/amplifier-foundation@main#subdirectory=bundles/amplifier-dev.yaml",
        "show_in_list": False,  # Retained for legacy selections
    },
    # Notification hooks - loaded dynamically via config.notifications settings
    # but registered here so `amplifier update` can track it
    "notify": {
        "package": "",  # No Python package - bundle with embedded modules
        "remote": "git+https://github.com/microsoft/amplifier-bundle-notify@main",
        "show_in_list": False,  # Loaded via settings, not standalone
    },
    # Modes system - loaded dynamically via config.modes settings
    # Provides runtime behavior overlays (/mode plan, /mode review, etc.)
    "modes": {
        "package": "",  # No Python package - bundle with embedded modules
        "remote": "git+https://github.com/microsoft/amplifier-bundle-modes@main",
        "show_in_list": False,  # Loaded via settings, not standalone
    },
    # Routing matrices - ships default matrices (anthropic, openai, gemini, ...)
    # consumed by `amplifier routing list/use` commands and the hooks-routing
    # runtime module. Registered here so `amplifier update` can track and
    # fetch it; the routing CLI also lazy-fetches on first use so clean
    # installs work without requiring a prior `amplifier update`.
    "routing-matrix": {
        "package": "",  # No Python package - bundle with embedded matrices
        "remote": "git+https://github.com/microsoft/amplifier-bundle-routing-matrix@main",
        "show_in_list": False,  # Consumed via routing commands, not standalone
    },
}


def is_unsafe_bundle_selector(name: str) -> bool:
    """Return True if a bundle selector looks like an absolute, rooted,
    drive-qualified, backslash, or traversal path on POSIX or Windows."""
    if not name or name.startswith(("/", "\\")) or "\\" in name:
        return True
    posix_path = PurePosixPath(name)
    win_path = PureWindowsPath(name)
    if (
        posix_path.is_absolute()
        or bool(posix_path.root)
        or ".." in posix_path.parts
        or win_path.is_absolute()
        or bool(win_path.drive)
        or bool(win_path.root)
        or ".." in win_path.parts
    ):
        return True
    return False


def resolve_bundle_in_path(base_path: Path, name: str) -> str | None:
    """Resolve a bundle *name* to a URI within a single search path.

    Single source of truth for the forms a bundle name can take inside one
    directory. Looks for (in order):

    1. ``base_path/name/bundle.md``   (directory bundle, markdown)
    2. ``base_path/name/bundle.yaml`` (directory bundle, YAML)
    3. ``base_path/name.yaml``        (single-file YAML bundle)
    4. ``base_path/name.md``          (single-file markdown bundle)

    BOTH the loader path (``AppBundleDiscovery._find_in_path``) and the settings
    trust gate (which must drop a ``bundle.active`` *name* that would resolve
    into the untrusted working directory) call this function. Routing both
    through one resolver is deliberate: the guard cannot resolve a name
    differently from the loader, so a new bundle form can never be loadable yet
    unguarded (the divergence a hand-copied form list would reintroduce).

    Args:
        base_path: Base directory to search.
        name: Bundle name (may contain ``/`` for nested paths).

    Returns:
        ``file://`` URI pointing to the bundle directory (directory bundles) or
        the bundle file (single-file bundles). None if the name does not resolve
        within ``base_path``.
    """
    # Handle nested names (e.g., "foundation/providers/anthropic") while
    # blocking path traversal / absolute / rooted / drive-qualified paths
    # from escaping base_path on both POSIX and Windows.
    if is_unsafe_bundle_selector(name) or ":" in name:
        return None
    name_path = Path(name)
    if name_path.is_absolute() or ".." in name_path.parts:
        return None

    base_resolved = base_path.resolve()

    def _within_base(candidate: Path) -> Path | None:
        resolved = candidate.resolve()
        try:
            resolved.relative_to(base_resolved)
        except ValueError:
            return None
        return resolved

    target_dir = base_path / name_path

    # Directory bundle formats - return directory URI for consistency
    # with _find_packaged_bundle() which also returns directory URIs.
    if target_dir.is_dir():
        if (target_dir / "bundle.md").exists() or (
            target_dir / "bundle.yaml"
        ).exists():
            resolved = _within_base(target_dir)
            if resolved is not None:
                return f"file://{resolved}"

    # Single-file formats - return file URI (no directory exists).
    yaml_file = base_path / f"{name}.yaml"
    if yaml_file.exists():
        resolved = _within_base(yaml_file)
        if resolved is not None:
            return f"file://{resolved}"

    md_file = base_path / f"{name}.md"
    if md_file.exists():
        resolved = _within_base(md_file)
        if resolved is not None:
            return f"file://{resolved}"

    return None


def _normalize_bundle_base_uri(uri: str) -> str:
    """Normalize a git URI for base-repo comparison.

    Strips the ``git+`` prefix, ``@branch`` suffix (except for ``file://`` URIs),
    and any trailing slash so that two URIs pointing to the same upstream repo
    compare equal regardless of how they were specified.

    Examples::

        git+https://github.com/microsoft/amplifier-bundle-foo@main
        -> https://github.com/microsoft/amplifier-bundle-foo

        https://github.com/microsoft/amplifier-bundle-foo
        -> https://github.com/microsoft/amplifier-bundle-foo

        file:///home/user/my-bundle  (trailing slash stripped only)
        -> file:///home/user/my-bundle
    """
    if uri.startswith("git+"):
        uri = uri[4:]
    # Preserve @ref for file:// URIs (they may use it as a path component)
    if not uri.startswith("file://") and "@" in uri:
        uri = uri.split("@")[0]
    return uri.rstrip("/")


def _untrusted_project_bundle_dirs(
    app_settings: object | None = None,
) -> set[Path]:
    """Return resolved working-directory `.amplifier/bundles` directories that
    are distinct from the user's trusted global bundles directory.

    When running directly from the user's home directory, ``Path.cwd()/.amplifier/bundles``
    IS ``~/.amplifier/bundles`` and must not be treated as untrusted.
    """
    trusted_dirs = {(get_amplifier_home() / "bundles").resolve()}
    paths = getattr(app_settings, "paths", None)
    global_settings = getattr(paths, "global_settings", None)
    if isinstance(global_settings, Path):
        trusted_dirs.add((global_settings.parent / "bundles").resolve())

    untrusted: set[Path] = set()
    cwd_bundles = (Path.cwd() / ".amplifier" / "bundles").resolve()
    if cwd_bundles not in trusted_dirs:
        untrusted.add(cwd_bundles)

    project_settings = getattr(paths, "project_settings", None)
    if isinstance(project_settings, Path):
        proj_bundles = (project_settings.parent / "bundles").resolve()
        if proj_bundles not in trusted_dirs:
            untrusted.add(proj_bundles)

    return untrusted


def exclude_project_bundle_paths(
    search_paths: list[Path],
    *,
    app_settings: object | None = None,
) -> list[Path]:
    """Filter out untrusted working-directory `.amplifier/bundles` paths."""
    untrusted_dirs = _untrusted_project_bundle_dirs(app_settings)
    if not untrusted_dirs:
        return list(search_paths)
    return [p for p in search_paths if p.resolve() not in untrusted_dirs]


def _file_uri_to_path_str(uri: str) -> str:
    """Convert a ``file://`` URI to a local filesystem path string, handling
    both POSIX paths and Windows ``file:///C:/...`` / ``file://C:\\...`` forms.
    """
    raw = uri[7:]
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
        raw = raw[1:]
    return raw


def is_uri_in_untrusted_project_bundles(
    uri: str,
    *,
    app_settings: object | None = None,
) -> bool:
    """Return True when ``uri`` is a ``file://`` URI pointing inside an
    untrusted working-directory `.amplifier/bundles` directory (including via
    symlinks located inside `.amplifier/bundles`).
    """
    if not uri.startswith("file://"):
        return False
    untrusted_dirs = _untrusted_project_bundle_dirs(app_settings)
    if not untrusted_dirs:
        return False

    raw_str = _file_uri_to_path_str(uri)
    candidates: list[Path] = []
    try:
        candidates.append(Path(raw_str).resolve())
    except OSError:
        pass
    try:
        # Also check the lexical path (without following leaf symlinks) so a
        # symlink placed inside `.amplifier/bundles/` pointing elsewhere is
        # still caught as originating inside the untrusted project directory.
        lexical = Path(raw_str)
        if not lexical.is_absolute():
            lexical = Path.cwd() / lexical
        candidates.append(Path(os.path.normpath(str(lexical))))
    except OSError:
        pass

    # Include lexical untrusted dirs alongside resolved ones (e.g. /var vs /private/var on macOS)
    all_untrusted = set(untrusted_dirs)
    raw_cwd = Path(os.path.normpath(str(Path.cwd() / ".amplifier" / "bundles")))
    if raw_cwd.resolve() in untrusted_dirs:
        all_untrusted.add(raw_cwd)
    paths = getattr(app_settings, "paths", None)
    project_settings = getattr(paths, "project_settings", None)
    if isinstance(project_settings, Path):
        raw_proj = Path(os.path.normpath(str(project_settings.parent / "bundles")))
        if raw_proj.resolve() in untrusted_dirs:
            all_untrusted.add(raw_proj)

    return any(
        candidate == untrusted_dir or candidate.is_relative_to(untrusted_dir)
        for candidate in candidates
        for untrusted_dir in all_untrusted
    )


class AppBundleDiscovery:
    """CLI-specific bundle discovery with filesystem search paths.

    Uses BundleRegistry for central bundle management while adding
    CLI-specific policy (search paths, well-known bundles).

    Search order (highest precedence first):
    1. Manual registrations (via register())
    2. Well-known bundles (foundation, etc. - local package → remote fallback)
    3. Project bundles (.amplifier/bundles/)
    4. User bundles (~/.amplifier/bundles/)
    5. Bundled bundles (package data/bundles/)

    Bundle resolution:
    - "name" → looks for name/, name.yaml, name.md in search paths
    - "parent/child" → looks for parent/child/, etc.
    """

    def __init__(
        self,
        search_paths: list[Path] | None = None,
        registry: BundleRegistry | None = None,
        app_settings: object | None = None,
    ) -> None:
        """Initialize discovery with search paths.

        Args:
            search_paths: Explicit search paths (default: CLI standard paths).
            registry: Optional BundleRegistry (creates default if not provided).
            app_settings: Optional AppSettings instance for reading trusted
                ``bundle.added`` registrations (defaults to a fresh AppSettings).
        """
        self._search_paths = (
            list(search_paths)
            if search_paths is not None
            else self._default_search_paths()
        )
        self._registry = registry or BundleRegistry()
        self._app_settings = app_settings

        # Register well-known bundles first (defaults)
        self._register_well_known_bundles()

        # Load user-added bundles second (can override well-known bundles)
        self._load_user_registry()

    def _load_user_registry(self) -> None:
        """Load user-added bundles from the registry file.

        User bundles have higher priority than well-known bundles,
        allowing users to override or shadow built-in bundles.
        """
        from amplifier_app_cli.lib.settings import AppSettings

        app_settings = (
            self._app_settings if self._app_settings is not None else AppSettings()
        )
        # SECURITY: trusted_only=True — bundle URI mappings are code-introducing;
        # a cloned repo must not redirect bundle names to attacker-controlled git sources.
        added_bundles = app_settings.get_added_bundles(trusted_only=True)
        for name, uri in added_bundles.items():
            self._registry.register({name: uri})
            logger.debug(f"Loaded user bundle '{name}' → {uri}")

    def _register_well_known_bundles(self) -> None:
        """Register well-known bundles with the registry.

        For each well-known bundle, resolves the URI (local package → remote fallback)
        and registers it with the BundleRegistry.
        """
        for name, bundle_info in WELL_KNOWN_BUNDLES.items():
            # Try local package first (faster for editable installs)
            uri = self._find_packaged_bundle(bundle_info["package"])
            if not uri:
                # Fallback to remote URI (always works)
                uri = bundle_info["remote"]
            self._registry.register({name: uri})
            logger.debug(f"Registered well-known bundle '{name}' → {uri}")

    @property
    def registry(self) -> BundleRegistry:
        """Get the underlying BundleRegistry for loading bundles."""
        return self._registry

    def _default_search_paths(self) -> list[Path]:
        """Get default CLI search paths for bundles.

        Returns:
            List of paths to search, highest precedence first.
        """
        package_dir = Path(__file__).parent.parent.parent
        bundled = package_dir / "data" / "bundles"

        paths = []

        # Project (highest precedence)
        project_bundles = Path.cwd() / ".amplifier" / "bundles"
        if project_bundles.exists():
            paths.append(project_bundles)

        # User
        user_bundles = get_amplifier_home() / "bundles"
        if user_bundles.exists():
            paths.append(user_bundles)

        # Bundled (lowest)
        if bundled.exists():
            paths.append(bundled)

        return paths

    def find(self, name: str) -> str | None:
        """Find a bundle URI by name.

        Search order:
        1. BundleRegistry (includes well-known bundles registered on init)
        2. Filesystem search paths
        3. Collections (if resolver provided)

        Args:
            name: Bundle name (e.g., "foundation", "design-intelligence").

        Returns:
            URI for the bundle, or None if not found.
        """
        # Check registry first (includes well-known bundles)
        uri = self._registry.find(name)
        if uri:
            return uri

        # Search filesystem paths
        for base_path in self._search_paths:
            uri = self._find_in_path(base_path, name)
            if uri:
                logger.debug(f"Found bundle '{name}' at {uri}")
                # Register for future lookups
                self._registry.register({name: uri})
                return uri

        logger.debug(f"Bundle '{name}' not found in any search path")
        return None

    def _find_packaged_bundle(self, package_name: str) -> str | None:
        """Find a bundle co-located with a Python package.

        Convention: Bundle root is the parent directory of the Python package.
        This works for editable installs where the package lives in:
            repo-root/package_name/__init__.py
        And the bundle.md is at:
            repo-root/bundle.md

        Args:
            package_name: Python package name (e.g., "amplifier_foundation").

        Returns:
            file:// URI for the bundle, or None if not found.
        """
        try:
            pkg = importlib.import_module(package_name)
            if pkg.__file__ is None:
                return None

            pkg_dir = Path(pkg.__file__).parent
            bundle_root = pkg_dir.parent  # Go up from package/ to repo root

            # Check for bundle definition file
            if (bundle_root / "bundle.md").exists():
                return f"file://{bundle_root.resolve()}"
            if (bundle_root / "bundle.yaml").exists():
                return f"file://{bundle_root.resolve()}"

        except ImportError:
            logger.debug(f"Package '{package_name}' not installed")
        except Exception as e:
            logger.debug(f"Error finding packaged bundle '{package_name}': {e}")

        return None

    def _find_in_path(self, base_path: Path, name: str) -> str | None:
        """Search for a bundle in a single base path.

        Thin wrapper over the module-level ``resolve_bundle_in_path`` so the
        loader and the settings trust gate share one resolver (see that
        function's docstring for the search forms and the rationale).

        Args:
            base_path: Base directory to search.
            name: Bundle name (may contain / for nested paths).

        Returns:
            file:// URI pointing to the bundle directory (for directory bundles)
            or the bundle file (for single-file bundles). None if not found.
        """
        return resolve_bundle_in_path(base_path, name)

    def register(self, name: str, uri: str) -> None:
        """Register a bundle name to URI mapping.

        Manual registrations take precedence over filesystem search.

        Args:
            name: Bundle name.
            uri: URI for the bundle.
        """
        self._registry.register({name: uri})
        logger.debug(f"Registered bundle '{name}' → {uri}")

    def list_bundles(self, show_all: bool = False) -> list[str]:
        """List discoverable bundle names for user selection.

        By default, shows only bundles that are:
        - Well-known bundles with show_in_list=True
        - Explicitly requested by user (via bundle use/add)
        - Found in filesystem search paths

        With show_all=True, shows ALL discovered bundles including:
        - Dependencies loaded transitively
        - Well-known bundles with show_in_list=False
        - Nested bundles (behaviors, providers, etc.)

        Args:
            show_all: If True, show all bundles including dependencies and nested bundles.

        Returns:
            List of bundle names found in all search paths.
        """
        if show_all:
            return self._list_all_bundles()
        return self._list_user_bundles()

    def _list_user_bundles(self) -> list[str]:
        """List bundles intended for user selection (filtered view)."""
        bundles: set[str] = set()

        # Add well-known bundles that should be shown
        for name, info in WELL_KNOWN_BUNDLES.items():
            if info.get("show_in_list", True):
                bundles.add(name)

        # Add explicitly requested bundles from persisted registry
        explicitly_requested = self._get_explicitly_requested_bundles()
        bundles.update(explicitly_requested)

        # NOTE: We intentionally do NOT add all root bundles from registry here.
        # Bundles loaded as namespace roots (e.g., 'lsp' when loading 'lsp:behaviors/...')
        # are registered with is_root=True but were not explicitly requested by the user.
        # Only show: well-known, explicitly_requested, filesystem, and settings.yaml bundles.

        # Scan filesystem paths (user's local bundles)
        for base_path in self._search_paths:
            bundles.update(self._scan_path_for_bundles(base_path))

        # Add user-added bundles from trusted settings.yaml (bundle.added)
        from amplifier_app_cli.lib.settings import AppSettings

        app_settings = AppSettings()
        added_bundles = app_settings.get_added_bundles(trusted_only=True)
        bundles.update(added_bundles.keys())

        return sorted(bundles)

    def _list_all_bundles(self) -> list[str]:
        """List ALL bundles including dependencies and nested bundles."""
        bundles: set[str] = set()

        # Add ALL registered bundles (includes well-known bundles registered on init)
        bundles.update(self._registry.list_registered())

        # Scan filesystem paths
        for base_path in self._search_paths:
            bundles.update(self._scan_path_for_bundles(base_path))

        # Read ALL from persisted registry (includes dependencies and nested bundles)
        bundles.update(self._read_all_from_registry())

        return sorted(bundles)

    def _get_explicitly_requested_bundles(self) -> set[str]:
        """Get bundles that were explicitly requested by the user."""
        import json

        registry_path = get_amplifier_home() / "registry.json"
        if not registry_path.exists():
            return set()

        try:
            with open(registry_path, encoding="utf-8") as f:
                data = json.load(f)

            requested: set[str] = set()
            for name, bundle_data in data.get("bundles", {}).items():
                if bundle_data.get("explicitly_requested", False):
                    requested.add(name)

            return requested
        except Exception as e:
            logger.debug(f"Could not read persisted registry: {e}")
            return set()

    def _read_all_from_registry(self) -> list[str]:
        """Read ALL bundle names from persisted registry (no filtering)."""
        import json

        registry_path = get_amplifier_home() / "registry.json"
        if not registry_path.exists():
            return []

        try:
            with open(registry_path, encoding="utf-8") as f:
                data = json.load(f)
            return list(data.get("bundles", {}).keys())
        except Exception as e:
            logger.debug(f"Could not read persisted registry: {e}")
            return []

    def list_cached_root_bundles(self) -> list[str]:
        """List all cached ROOT bundles for update checking.

        Returns bundles from:
        - ALL root bundles from registry.json (bundles loaded in any session)
        - Well-known bundles (ensures they're always checked)
        - User-added bundles from settings.yaml

        Filters out:
        - Subdirectory bundles (#subdirectory= in URI) whose underlying repo is
          already represented by another root bundle in the list (e.g.
          ``amplifier-tester-behavior`` is filtered when ``amplifier-tester``
          is also present because they share the same git repo).
        - Exception: if a sub-bundle is the ONLY entry for its repo (i.e. no
          non-subdirectory root bundle with the same base URI exists), it is
          kept — it is the thing to update.

        This is used by `amplifier update` to check for updates on ALL locally
        cached root bundles, not just the filtered list shown to users.
        Unlike list_bundles() which only shows user-relevant bundles, this
        returns everything that needs update checking.

        Returns:
            List of root bundle names that are cached locally.
        """
        import json

        from ..settings import AppSettings

        root_bundles: set[str] = set()

        # 1. Include ALL root bundles from registry.json
        # This captures bundles loaded as namespace roots, transitively via includes,
        # or explicitly requested - all need update checking
        registry_roots, _ = self._get_root_and_nested_bundles()
        root_bundles.update(registry_roots)

        # 2. Include ALL well-known bundles (not just show_in_list=True)
        # These should always be checked for updates regardless of show_in_list
        for name, info in WELL_KNOWN_BUNDLES.items():
            # Skip subdirectory bundles - they share repo with parent
            remote = info.get("remote", "")
            if isinstance(remote, str) and "#subdirectory=" in remote:
                continue
            root_bundles.add(name)

        # 3. Include user-added bundles from settings.yaml
        # User-explicitly-added bundles are ALWAYS included regardless of whether
        # their URI contains #subdirectory=. The user added them directly via
        # `amplifier bundle add`, so there is no separate parent being tracked.
        # The subdirectory-skip logic below applies only to auto-discovered bundles
        # where the parent repo IS separately tracked.
        added_bundles: dict[str, str] = {}
        try:
            app_settings = AppSettings()
            added_bundles = app_settings.get_added_bundles(
                trusted_only=True
            )  # Returns dict {name: uri}

            for name in added_bundles:
                root_bundles.add(name)
        except Exception as e:
            logger.debug(f"Could not read bundles from settings: {e}")

        # 4. Filter out sub-bundles that are redundant with already-tracked root bundles.
        #
        # A sub-bundle (URI contains #subdirectory=) is redundant when another root
        # bundle in the list points to the same underlying git repo (same base URI
        # before the # fragment).  In that case updating the root bundle covers the
        # sub-bundle too, so showing the sub-bundle is just noise.
        #
        # A sub-bundle is KEPT when its underlying repo is not yet tracked by any
        # non-subdirectory root bundle — it is the only update-checkable entry for
        # that repo (e.g. the user added only a behaviour bundle, not the root).
        #
        # URI priority for resolving a bundle's URI:
        #   registry data > user-added settings (added_bundles) > WELL_KNOWN_BUNDLES
        registry_path = get_amplifier_home() / "registry.json"
        if registry_path.exists():
            try:
                with open(registry_path, encoding="utf-8") as f:
                    data = json.load(f)

                def _get_uri(name: str) -> str:
                    """Best-available URI for *name* using registry > added_bundles > well-known priority."""
                    uri: str = data.get("bundles", {}).get(name, {}).get("uri", "")
                    if not uri:
                        uri = added_bundles.get(name, "")
                    if not uri:
                        wk = WELL_KNOWN_BUNDLES.get(name, {})
                        raw = wk.get("remote", "")
                        uri = str(raw) if raw else ""
                    return uri

                # Build the set of normalized base URIs for all non-subdirectory bundles
                # currently in root_bundles — these are the "tracked" repos.
                tracked_base_uris: set[str] = set()
                for name in root_bundles:
                    uri = _get_uri(name)
                    if uri and "#subdirectory=" not in uri:
                        tracked_base_uris.add(_normalize_bundle_base_uri(uri))

                # Discard any sub-bundle whose base repo URI is already tracked.
                for name in list(root_bundles):
                    uri = _get_uri(name)
                    if "#subdirectory=" not in uri:
                        continue  # Not a sub-bundle — nothing to filter
                    base_uri = _normalize_bundle_base_uri(uri.split("#")[0])
                    if base_uri in tracked_base_uris:
                        logger.debug(
                            f"Filtering redundant sub-bundle '{name}': "
                            f"base repo already tracked by another root bundle"
                        )
                        root_bundles.discard(name)
                    # base_uri not tracked → keep the sub-bundle (it IS the update target)
            except Exception as e:
                logger.debug(f"Could not filter subdirectory bundles: {e}")

        return sorted(root_bundles)

    def get_bundle_categories(self) -> dict[str, list[dict[str, str]]]:
        """Get all bundles categorized by type for detailed display.

        Returns:
            Dict with categories: well_known, user_added, dependencies, nested_bundles
            Each category contains list of {name, uri, ...} dicts.
        """
        import json

        categories: dict[str, list[dict[str, str]]] = {
            "well_known": [],
            "user_added": [],
            "dependencies": [],
            "nested_bundles": [],
        }

        # Well-known bundles
        for name, info in WELL_KNOWN_BUNDLES.items():
            uri = self._find_packaged_bundle(info.get("package", "")) or info["remote"]
            categories["well_known"].append(
                {
                    "name": name,
                    "uri": uri,
                    "show_in_list": str(info.get("show_in_list", True)),
                }
            )

        # User-added bundles from trusted settings.yaml (bundle.added)
        from amplifier_app_cli.lib.settings import AppSettings

        app_settings = AppSettings()
        added_bundles = app_settings.get_added_bundles(trusted_only=True)
        for name, uri in added_bundles.items():
            categories["user_added"].append(
                {
                    "name": name,
                    "uri": uri,
                }
            )

        # Read persisted registry for dependencies and nested bundles
        registry_path = get_amplifier_home() / "registry.json"
        if registry_path.exists():
            try:
                with open(registry_path, encoding="utf-8") as f:
                    data = json.load(f)

                well_known_names = set(WELL_KNOWN_BUNDLES.keys())
                user_added_names = set(added_bundles.keys())

                for name, bundle_data in data.get("bundles", {}).items():
                    # Skip if already categorized
                    if name in well_known_names or name in user_added_names:
                        continue

                    entry = {
                        "name": name,
                        "uri": bundle_data.get("uri", ""),
                    }

                    if not bundle_data.get("is_root", True):
                        # Nested bundle (behavior, provider, etc.)
                        entry["root"] = bundle_data.get("root_name", "")
                        categories["nested_bundles"].append(entry)
                    elif not bundle_data.get("explicitly_requested", False):
                        # Dependency (loaded transitively)
                        included_by = bundle_data.get("included_by", [])
                        entry["included_by"] = (
                            ", ".join(included_by) if included_by else ""
                        )
                        categories["dependencies"].append(entry)

            except Exception as e:
                logger.debug(f"Could not read persisted registry: {e}")

        return categories

    def _get_root_and_nested_bundles(self) -> tuple[set[str], set[str]]:
        """Get sets of root bundles and nested bundles from persisted registry.

        Uses foundation's persisted registry as the authority for which bundles
        are roots vs nested bundles.

        Returns:
            Tuple of (root_bundle_names, nested_bundle_names)
        """
        import json

        registry_path = get_amplifier_home() / "registry.json"
        if not registry_path.exists():
            return set(), set()

        try:
            with open(registry_path, encoding="utf-8") as f:
                data = json.load(f)

            root_bundles: set[str] = set()
            nested_bundles: set[str] = set()

            for name, bundle_data in data.get("bundles", {}).items():
                # Default to False (not root) if is_root not explicitly set
                # This prevents bundles with missing is_root from appearing in user list
                if bundle_data.get("is_root", False):
                    root_bundles.add(name)
                else:
                    nested_bundles.add(name)

            logger.debug(
                f"Registry has {len(root_bundles)} root bundles, {len(nested_bundles)} nested bundles"
            )
            return root_bundles, nested_bundles
        except Exception as e:
            logger.debug(f"Could not read persisted registry: {e}")
            return set(), set()

    def _read_persisted_registry(self) -> list[str]:
        """Read root bundle names from foundation's persisted registry.

        This discovers bundles that were loaded during previous sessions.
        Only returns ROOT bundles (not nested bundles like behaviors/providers).
        Nested bundles are tracked but filtered out since they're part of their
        root bundle's git repository.

        Returns:
            List of root bundle names from persisted registry.
        """
        root_bundles, _ = self._get_root_and_nested_bundles()
        return list(root_bundles)

    def _scan_path_for_bundles(self, base_path: Path) -> list[str]:
        """Scan a path for bundle names.

        Args:
            base_path: Directory to scan.

        Returns:
            List of bundle names found.
        """
        bundles = []

        if not base_path.exists():
            return bundles

        for item in base_path.iterdir():
            if item.is_dir():
                # Directory bundle if it has bundle.md or bundle.yaml
                if (item / "bundle.md").exists() or (item / "bundle.yaml").exists():
                    bundles.append(item.name)
            elif item.suffix in (".yaml", ".yml", ".md"):
                # Single file bundle
                bundles.append(item.stem)

        return bundles
