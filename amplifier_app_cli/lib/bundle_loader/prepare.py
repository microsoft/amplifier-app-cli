"""Bundle preparation utilities for CLI app layer.

Bridges CLI discovery (search paths, packaged bundles) with foundation's
prepare workflow (load → compose → prepare → create_session).

This module enables the critical missing step: downloading and installing
modules from git sources before session creation.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from copy import copy
from typing import TYPE_CHECKING

from amplifier_foundation import Bundle, load_bundle
from amplifier_foundation.bundle import PreparedBundle

if TYPE_CHECKING:
    from amplifier_app_cli.lib.bundle_loader.discovery import AppBundleDiscovery

logger = logging.getLogger(__name__)

# App-layer POLICY: a module that fails to download or activate aborts session
# startup instead of being silently dropped.
#
# Foundation deliberately defaults to strict=False -- it is a library and cannot
# know whether a partial bundle is acceptable to its caller. For the CLI it is
# not: a session that starts without a tool the user's bundle declared is a
# session that will fail later, further from the cause, in a way the user reads
# as "the model ignored me" rather than "a download failed".
#
# Escape hatch, not a preference: converting a soft failure into a hard one can
# block a user entirely (a proxy that blocks one module host, a repo that went
# private). This env var lets them keep working while they fix the real problem.
_ALLOW_PARTIAL_ENV = "AMPLIFIER_ALLOW_PARTIAL_BUNDLE"

# These are @mentions rather than loaded content so foundation's system-prompt
# factory can resolve them against the current home and session working
# directory on every request.
_AGENTS_INSTRUCTION_TAIL = "@~/.amplifier/AGENTS.md\n@.amplifier/AGENTS.md"


def _append_agents_instruction_tail(instruction: str | None) -> str:
    """Return instruction with the CLI's optional AGENTS.md mentions at its tail."""
    if not instruction:
        return _AGENTS_INSTRUCTION_TAIL
    return f"{instruction}\n\n{_AGENTS_INSTRUCTION_TAIL}"


def _activation_is_strict() -> bool:
    """Whether module activation failures should abort session startup."""
    return os.environ.get(_ALLOW_PARTIAL_ENV, "").strip().lower() not in (
        "1",
        "true",
        "yes",
    )



# A "namespace:path" include (e.g. "foo:behaviors/extra") is a reference
# into the bundle registry's namespace lookup, not a fetchable URI. It must
# never be overridden by `sources.bundles` entries because a substring match
# between an override key and the namespace name would redirect the include
# and cause foundation's cycle detector to skip it. See issue #257.
#
# Namespace identifiers are 2+ alphanumeric/hyphen/underscore chars followed
# by ":". URI forms (git+https://, file:///, zip+..., http://, https://) are
# distinguished by containing "://" or starting with "git+"/"zip+".
_NAMESPACE_PATH_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]+:")


def _is_namespace_path(source: str) -> bool:
    """Return True if source is a namespace:path reference, not a URI."""
    if "://" in source or source.startswith(("git+", "zip+")):
        return False
    return bool(_NAMESPACE_PATH_PATTERN.match(source))


def _preserve_root_instruction(
    composed: Bundle,
    *,
    root_instruction: str | None,
    composed_bundle: Bundle,
    behavior_uri: str,
) -> None:
    """Keep the user's bundle in charge of the system prompt.

    THE DEFECT THIS EXISTS TO PREVENT
    ---------------------------------
    ``Bundle.compose()`` documents *"instruction: later replaces earlier"* and
    implements exactly that (foundation ``bundle/_dataclass.py``)::

        # Instruction: later replaces
        if other.instruction:
            result.instruction = other.instruction

    Every other section of ``compose()`` merges, accumulates, or namespaces:
    ``session``/``spawn`` deep-merge, ``providers``/``tools``/``hooks`` merge by
    module id, ``context`` accumulates under a bundle prefix, ``agents``
    updates by name.  ``instruction`` is the ONLY field whose earlier value is
    destroyed rather than combined -- which is why this guard is scoped to that
    one field and nothing else.

    Here the user's chosen bundle is ``self`` and app-level behaviors are
    ``others``, so a behavior whose ``bundle.md`` carries a markdown body
    silently took over the system prompt.  Measured on the reporting host: 54
    of 54 ``anchors-amp-dev`` sessions since 2026-08-26 ran with
    ``amplifier-bundle-notify``'s README as their entire system prompt, and the
    root's own body -- the single line ``@anchors-amp-dev:context/system.md``
    -- never reached the model.  The @mention was never even resolved, because
    the text carrying it was gone before mention expansion ran.

    Notify is only the bundle that fires today.  ``_build_notification_behaviors()``
    composes the notify ROOT bundle deliberately ("a minimal marker that just
    identifies the repo"), and that root ``bundle.md`` has a README body.  Any
    behavior or app bundle with a body does the same thing, so the guard lives
    here in the compose loop rather than in any one bundle.

    WHY RESTORE RATHER THAN REORDER
    -------------------------------
    The alternative was to compose behaviors into a base first and the user
    bundle LAST, so "later replaces earlier" favours the user -- which is what
    foundation itself does for ``includes:`` (``registry.py``: ``result =
    result.compose(included)`` in a loop, then ``return result.compose(bundle)``)
    and what ``compose()``'s own docstring calls typical usage.

    It is the better long-term shape and it is NOT what this fix does, because
    moving the user bundle to last also inverts precedence for ``session``,
    ``spawn``, ``providers``, ``tools``, ``hooks``, ``agents``, ``name``,
    ``version``, ``description`` and ``base_path`` -- nine surfaces that are
    not broken, across every app bundle a user has configured.  One defect in
    one field is repaired in that field; the reorder is a separate change that
    needs its own evidence.

    WHAT HAPPENS TO THE BEHAVIOR'S OWN BODY
    ---------------------------------------
    It is DROPPED, and a warning names the bundle that lost it.  A behavior
    bundle has no business supplying the session's system prompt, but dropping
    it silently would be the same class of defect in the other direction -- an
    author who put content in ``bundle.md`` expecting it to be read deserves to
    be told it was not.  The fix for such a bundle is to move that prose into
    ``README.md`` and leave ``bundle.md``'s body empty.

    A root bundle with NO body of its own still inherits a composed body: only
    a non-empty root instruction is restored, so a bodyless root behaves
    exactly as it did before this guard existed.

    Args:
        composed: Result of ``root.compose(composed_bundle)``.  Mutated in place.
        root_instruction: The user root bundle's instruction, captured before
            any behavior was composed.
        composed_bundle: The behavior/app bundle just composed in.
        behavior_uri: Its URI, for the warning message.
    """
    if not root_instruction or not composed_bundle.instruction:
        return
    if composed.instruction == root_instruction:
        return

    logger.warning(
        "Bundle '%s' (%s) carries a markdown body; dropping it. A composed "
        "behavior/app bundle must not replace the root bundle's system "
        "instruction. Move that prose into README.md and leave bundle.md's "
        "body empty.",
        composed_bundle.name or "<unnamed>",
        behavior_uri,
    )
    composed.instruction = root_instruction


async def load_and_prepare_bundle(
    bundle_name: str,
    discovery: AppBundleDiscovery,
    install_deps: bool = True,
    compose_behaviors: list[str] | None = None,
    source_overrides: dict[str, str] | None = None,
    progress_callback: Callable[[str, str], None] | None = None,
    bundle_source_overrides: dict[str, str] | None = None,
    compose_defaults: list[str] | None = None,
    resolved_uri: str | None = None,
) -> PreparedBundle:
    """Load bundle by name or URI and prepare it for execution.

    Uses CLI discovery to find the bundle URI, then foundation's prepare()
    to download/install all modules from git sources.

    This is the CORRECT way to load bundles with remote modules:
    1. Discovery: bundle_name → URI (via CLI search paths), or use URI directly
    2. Load: URI → Bundle (handles file://, git+, http://, zip+)
    3. Compose: Optionally compose additional behavior bundles
    4. Prepare: Bundle → PreparedBundle (downloads modules, installs deps)

    Args:
        bundle_name: Bundle name (e.g., "foundation") or URI (e.g., "git+https://...").
            If a URI is provided, it's used directly without discovery lookup.
        discovery: CLI bundle discovery for name → URI resolution.
        install_deps: Whether to install Python dependencies for modules.
        compose_behaviors: Optional list of behavior bundle URIs to compose
            onto the main bundle before preparation. These are typically
            app-level policy behaviors like notifications.
            Example: ["git+https://github.com/org/bundle@main#subdirectory=behaviors/foo.yaml"]
        source_overrides: Optional dict mapping module_id -> source_uri.
            Passed to bundle.prepare() to override module sources before download.
            This enables settings.yaml overrides to take effect at prepare time.
        progress_callback: Optional callback(action, detail) for progress reporting.
            Called at each phase transition during bundle preparation.
            Actions include "loading", "composing", "activating", "installing", etc.
        bundle_source_overrides: Optional dict mapping substring keys -> override URIs.
            Used to redirect bundle include URIs before foundation resolves them.
            Keys are matched as substrings of include URIs. If matched, the override
            URI is used instead.
            Example: {"amplifier-bundle-superpowers": "/local/path"}
        compose_defaults: Optional behavior URIs supplying defaults BELOW the
            selected root, before ordinary compose_behaviors. Unlike explicit
            app bundles, these must not overwrite a root's module configuration
            or runtime identity. Saved mount plans do not use this seam.

    Returns:
        PreparedBundle ready for create_session().

    Raises:
        FileNotFoundError: If bundle not found in any search path.
        RuntimeError: If preparation fails (download, install errors).

    Example:
        discovery = AppBundleDiscovery(search_paths=get_bundle_search_paths())
        prepared = await load_and_prepare_bundle("foundation", discovery)
        session = await prepared.create_session()

    Example with URI:
        prepared = await load_and_prepare_bundle(
            "git+https://github.com/microsoft/amplifier-foundation@main#subdirectory=bundles/amplifier-dev.yaml",
            discovery,
        )

    Example with behaviors:
        prepared = await load_and_prepare_bundle(
            "foundation",
            discovery,
            compose_behaviors=[
                "git+https://github.com/microsoft/amplifier-bundle-notify@main#subdirectory=behaviors/desktop-notifications.yaml"
            ],
        )

    Example with source overrides:
        prepared = await load_and_prepare_bundle(
            "foundation",
            discovery,
            source_overrides={"tool-task": "/local/path/to/module"},
        )
    """
    # Check if caller already resolved and approved a concrete URI (prevents
    # double-resolution divergence between trust checks and preparation).
    uri_prefixes = ("git+", "file://", "http://", "https://", "zip+")
    if resolved_uri is not None:
        uri = resolved_uri
    elif bundle_name.startswith(uri_prefixes):
        logger.info(f"Input is URI, loading directly: {bundle_name}")
        uri = bundle_name
    else:
        # 1. Discover bundle URI via CLI search paths
        uri = discovery.find(bundle_name)
    if not uri:
        available = discovery.list_bundles()
        raise FileNotFoundError(
            f"Bundle '{bundle_name}' not found. Available bundles: {', '.join(available) if available else 'none'}"
        )

    logger.info(f"Loading bundle '{bundle_name}' from {uri}")

    if progress_callback:
        progress_callback("loading", bundle_name)

    if bundle_source_overrides:
        include_resolver = _build_include_source_resolver(bundle_source_overrides)
        discovery.registry.set_include_source_resolver(include_resolver)
        logger.info(
            f"Bundle source overrides active: {list(bundle_source_overrides.keys())}"
        )

    # 2. Load bundle via foundation (handles file://, git+, http://, zip+)
    # CRITICAL: Pass discovery.registry so well-known bundles (foundation, etc.)
    # are available when resolving includes. Without this, includes fail because
    # load_bundle() creates an empty registry that doesn't know about well-known bundles.
    bundle = await load_bundle(uri, registry=discovery.registry)
    logger.debug(f"Loaded bundle: {bundle.name} v{bundle.version}")

    # Defaults contribute a capability without replacing an explicit root
    # setting (notably a paid-call denial). Foundation merges module lists by
    # identity, so a root already carrying the capability still mounts it once.
    # Compose into a new Bundle; never mutate the registry's cached root.
    for default_uri in compose_defaults or []:
        if progress_callback:
            progress_callback("composing", _extract_behavior_name(default_uri))
        try:
            default_bundle = await load_bundle(default_uri, registry=discovery.registry)
            composed = default_bundle.compose(bundle)
            # These root metadata fields are not merged by Bundle.compose().
            composed.includes = list(bundle.includes)
            composed.namespace_root = bundle.namespace_root
            bundle = composed
        except Exception as e:
            logger.warning(f"Failed to compose default behavior '{default_uri}': {e}")

    # 3. Compose additional behavior bundles (app-level policies like notifications)
    if compose_behaviors:
        # The user's own bundle owns the system prompt -- see
        # _preserve_root_instruction() for why this has to be re-asserted after
        # every single compose() call.
        root_instruction = bundle.instruction

        for behavior_uri in compose_behaviors:
            behavior_name = _extract_behavior_name(behavior_uri)
            logger.info(f"Composing behavior: {behavior_uri}")
            if progress_callback:
                progress_callback("composing", behavior_name)
            try:
                behavior_bundle = await load_bundle(
                    behavior_uri, registry=discovery.registry
                )
                composed = bundle.compose(behavior_bundle)
                _preserve_root_instruction(
                    composed,
                    root_instruction=root_instruction,
                    composed_bundle=behavior_bundle,
                    behavior_uri=behavior_uri,
                )
                bundle = composed
                logger.debug(
                    f"Composed behavior '{behavior_bundle.name}' onto '{bundle.name}'"
                )
            except Exception as e:
                logger.warning(f"Failed to compose behavior '{behavior_uri}': {e}")
                # Continue without this behavior - notifications are optional

    # Append only after every behavior has composed.  Appending before
    # composition would make a bodyless root instruction truthy and change the
    # behavior-body inheritance that _preserve_root_instruction() preserves.
    #
    # load_bundle() caches Bundle instances on the registry.  Work on a shallow
    # copy so preparing through the same registry again neither mutates its
    # cached root nor accumulates this tail.
    bundle = copy(bundle)
    bundle.instruction = _append_agents_instruction_tail(bundle.instruction)

    # 3b. Load agent metadata BEFORE prepare so the agent's declared modules
    # (tools/providers/hooks with `source:` URIs in their .md frontmatter) are
    # present in `mount_plan["agents"][name]` when `Bundle.prepare()` walks the
    # agent section to pre-activate child-session modules.
    #
    # `_parse_agents` only puts `{"name": name}` into `bundle.agents` for each
    # entry in `agents.include:`. The full frontmatter (tools, providers, hooks,
    # session) lives on disk and is loaded by `load_agent_metadata()`, which
    # uses `source_base_paths` (now fully populated after compose) to resolve
    # each agent's .md file. Calling it here, BEFORE prepare, lets agent-side
    # tool sources be activated at compose time alongside parent-side ones.
    #
    # Without this ordering, agent sub-sessions inherit the parent's prepared
    # module set and silently fail to load any tool the parent didn't also
    # declare. The downstream call at runtime/config.py is now redundant for
    # description population but kept idempotent for backward safety.
    bundle.load_agent_metadata()

    # 4. Prepare: download modules from git sources, install deps
    # Build source resolver callback if overrides provided
    def make_source_resolver(
        overrides: dict[str, str],
    ) -> Callable[[str, str], str]:
        def resolver(module_id: str, original_source: str) -> str:
            resolved = overrides.get(module_id, original_source)
            if resolved != original_source:
                logger.info(f"Source override: {module_id} -> {resolved}")
            return resolved

        return resolver

    resolver_callback = (
        make_source_resolver(source_overrides) if source_overrides else None
    )

    logger.info(f"Preparing bundle '{bundle_name}' (install_deps={install_deps})")
    prepared = await bundle.prepare(
        install_deps=install_deps,
        source_resolver=resolver_callback,
        progress_callback=progress_callback,
        strict=_activation_is_strict(),
    )
    logger.info(f"Bundle '{bundle_name}' prepared successfully")

    return prepared


async def compose_and_prepare_bundles(
    bundle_names: list[str],
    discovery: AppBundleDiscovery,
    install_deps: bool = True,
) -> PreparedBundle:
    """Load multiple bundles, compose them, and prepare.

    Later bundles override earlier bundles (same precedence as foundation's
    end_to_end example).

    Use this when you need to layer bundles, e.g.:
    - Base "foundation" bundle with common tools
    - Provider-specific bundle on top

    Args:
        bundle_names: Bundle names in order (first = base, later = overlays).
        discovery: CLI bundle discovery for name → URI resolution.
        install_deps: Whether to install Python dependencies for modules.

    Returns:
        PreparedBundle from composed bundles.

    Raises:
        ValueError: If bundle_names is empty.
        FileNotFoundError: If any bundle not found.
        RuntimeError: If preparation fails.

    Example:
        prepared = await compose_and_prepare_bundles(
            ["foundation", "my-provider-bundle"],
            discovery,
        )
        session = await prepared.create_session()
    """
    if not bundle_names:
        raise ValueError("At least one bundle name required")

    bundles: list[Bundle] = []
    for name in bundle_names:
        uri = discovery.find(name)
        if not uri:
            raise FileNotFoundError(f"Bundle '{name}' not found")

        logger.info(f"Loading bundle '{name}' from {uri}")
        # Pass registry so well-known bundles are available for include resolution
        bundle = await load_bundle(uri, registry=discovery.registry)
        bundles.append(bundle)

    # Compose: first bundle is base, others overlay
    if len(bundles) == 1:
        composed = bundles[0]
        logger.debug("Single bundle, no composition needed")
    else:
        composed = bundles[0].compose(*bundles[1:])
        logger.info(f"Composed {len(bundles)} bundles")

    # Prepare the composed bundle
    logger.info(f"Preparing composed bundle (install_deps={install_deps})")
    prepared = await composed.prepare(
        install_deps=install_deps, strict=_activation_is_strict()
    )
    logger.info("Composed bundle prepared successfully")

    return prepared


async def prepare_bundle_from_uri(
    uri: str,
    install_deps: bool = True,
) -> PreparedBundle:
    """Load and prepare a bundle directly from URI.

    Use this when you have a URI string and don't need CLI discovery.

    Args:
        uri: Bundle URI (file://, git+https://, https://, zip+).
        install_deps: Whether to install Python dependencies.

    Returns:
        PreparedBundle ready for create_session().

    Example:
        prepared = await prepare_bundle_from_uri(
            "git+https://github.com/org/my-bundle@main"
        )
        session = await prepared.create_session()
    """
    logger.info(f"Loading bundle from URI: {uri}")
    bundle = await load_bundle(uri)
    logger.debug(f"Loaded bundle: {bundle.name} v{bundle.version}")

    logger.info(f"Preparing bundle (install_deps={install_deps})")
    prepared = await bundle.prepare(
        install_deps=install_deps, strict=_activation_is_strict()
    )
    logger.info("Bundle prepared successfully")

    return prepared


def _build_include_source_resolver(
    bundle_overrides: dict[str, str],
) -> Callable[[str], str | None]:
    """Build a resolver callback for redirecting include sources during bundle loading.

    Args:
        bundle_overrides: Dict mapping source key substrings to override URIs.
            If a key is a substring of an include's source URI, that include
            will be loaded from the override URI instead. Namespace:path
            references (e.g. "foo:behaviors/extra") are never overridden
            by this mechanism - see issue #257.

    Returns:
        A resolver callable(source: str) -> str | None.
        Returns the override URI when a key matches, None when no key matches
        or when source is a namespace:path reference.
        Preserves the original URI's #fragment when the override has none.

    Examples:
        overrides = {"amplifier-bundle-superpowers": "/local/path/superpowers"}
        resolver = _build_include_source_resolver(overrides)
        resolver("git+https://github.com/org/amplifier-bundle-superpowers@main")
        # -> "/local/path/superpowers"

        # Fragment preservation:
        resolver("git+https://github.com/org/amplifier-bundle-superpowers@main#subdirectory=foo.yaml")
        # -> "/local/path/superpowers#subdirectory=foo.yaml"

        # Namespace:path references bypass the override mechanism even when
        # the override key is a substring of the namespace identifier:
        resolver_foo = _build_include_source_resolver({"foo": "/local/foo"})
        resolver_foo("foo:behaviors/extra")
        # -> None  (resolved via registry namespace lookup, not overrides)
    """
    if not bundle_overrides:
        return lambda _: None

    def resolver(source: str) -> str | None:
        # Issue #257: namespace:path references (e.g. "foo:behaviors/extra")
        # resolve via the bundle registry's namespace lookup. Substring-matching
        # them against override keys would redirect the include to the root
        # bundle and trigger false-positive cycle detection in foundation's
        # loader, silently dropping the sub-bundle and its agents.
        if _is_namespace_path(source):
            return None

        for key, override in bundle_overrides.items():
            if key in source:
                # If the original source has a fragment and the override does not,
                # preserve the fragment from the original.
                if "#" in source and "#" not in override:
                    fragment = source.split("#", 1)[1]
                    return f"{override}#{fragment}"
                # If override already has a fragment, override's fragment wins.
                return override
        return None

    return resolver


def _extract_behavior_name(uri: str) -> str:
    """Extract a human-readable behavior name from a bundle URI.

    Parses URIs like:
        git+https://github.com/microsoft/amplifier-bundle-modes@main#subdirectory=behaviors/modes.yaml
    Into friendly names like "modes".

    Falls back to the repo name or the raw URI if parsing fails.
    """
    # Try subdirectory fragment: ...#subdirectory=behaviors/modes.yaml → "modes"
    if "#subdirectory=" in uri:
        subdir = uri.split("#subdirectory=")[-1]
        # Get filename without extension from the subdirectory path
        name = subdir.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if name:
            return name

    # Fall back to repo name: ...amplifier-bundle-modes@main → "modes"
    if "github.com/" in uri:
        path = uri.split("github.com/")[-1].split("@")[0].split("#")[0]
        repo = path.rsplit("/", 1)[-1]
        if repo.startswith("amplifier-bundle-"):
            return repo[len("amplifier-bundle-") :]
        return repo

    return uri


__all__ = [
    "load_and_prepare_bundle",
    "compose_and_prepare_bundles",
    "prepare_bundle_from_uri",
]
