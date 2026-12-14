"""Update command for Amplifier CLI."""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import replace
import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import SplitResult, parse_qs, unquote, urlsplit

import click
from rich.console import Console
from rich.table import Table
from rich.text import Text

from amplifier_foundation import BundleRegistry
from amplifier_foundation.updates import BundleStatus as _BundleStatus

from amplifier_foundation.paths.resolution import get_amplifier_home
from ..lib.bundle_loader import AppBundleDiscovery

# Reused rather than reimplemented: bundle preparation already derives a
# human-readable name from a behavior URI, and a second copy of that rule here
# would drift from the one users see everywhere else.
from ..lib.bundle_loader.prepare import _extract_behavior_name
from ..lib.settings import AppSettings
from ..paths import create_config_manager
from ..utils.atomic_write import atomic_write_json
from ..utils.display import create_sha_text
from ..utils.error_format import escape_markup
from ..utils.file_uri import file_uri_path_value as _file_uri_path_value
from ..utils.include_graph import local_source_path
from ..utils.settings_manager import save_update_last_check
from ..utils.source_status import check_all_sources
from ..utils.update_executor import execute_updates

if TYPE_CHECKING:
    from amplifier_foundation import BundleStatus

console = Console()


@dataclass
class TransitiveBundleStatus(_BundleStatus):
    """A bundle reachable only through another bundle's ``includes:``.

    A plain ``BundleStatus`` cannot say *why* a source is in the closure, and
    a transitive source needs exactly that: it has no registry entry and no
    settings entry, so without an attribution the row would appear from
    nowhere. Carrying it on the status object keeps
    ``_check_all_bundle_status()``'s return type unchanged -- several tests
    substitute a plain ``dict[str, BundleStatus]`` for it -- while letting the
    renderer and the executor branch on ``included_by``.
    """

    included_by: str = ""
    """Immediate includer -- the honest answer to 'who pulls this in?'."""

    included_under: str = ""
    """Registered root the walk started from -- what the table groups by."""

    is_pinned: bool = False
    """Ref is a commit SHA or version tag: reported, never refreshed."""


@dataclass
class DeclaredModuleStatus(TransitiveBundleStatus):
    """An exact module source, not a bundle URI to load or compose."""

    module_id: str = ""
    overridden_sources: tuple[str, ...] = ()

    @property
    def has_updates(self) -> bool:
        return any(
            source.has_update is True and not source.is_pinned and not source.error
            for source in self.sources
        )


SourceReportState = Literal[
    "current",
    "download",
    "update",
    "refresh_cache",
    "not_checked",
    "pinned",
    "pinned_missing",
    "local_changes",
    "mixed_actions",
    "local",
    "packaged",
    "missing_path",
    "check_failed",
]

_ACTIONABLE_REPORT_STATES = {"download", "update", "refresh_cache"}
_REPORT_STATE_LABELS: dict[SourceReportState, str] = {
    "current": "Current",
    "download": "Download",
    "update": "Update",
    "refresh_cache": "Refresh cache",
    "not_checked": "Not checked",
    "pinned": "Pinned",
    "pinned_missing": "Pinned; not cached",
    "local_changes": "Local changes",
    "mixed_actions": "Mixed actions",
    "local": "Local",
    "packaged": "Packaged",
    "missing_path": "Missing path",
    "check_failed": "Check failed",
}


_INVALID_APP_SOURCE_PREFIX = "<invalid-app-source:"


def _safe_urlsplit(uri: str) -> SplitResult | None:
    """Split a configured URI without allowing malformed input to break reporting."""

    try:
        return urlsplit(uri)
    except ValueError:
        return None


def _invalid_app_source_key(value: object) -> str:
    """Create a stable internal identity without rendering malformed settings."""

    digest = hashlib.sha256(repr(value).encode("utf-8", errors="backslashreplace")).hexdigest()
    return f"{_INVALID_APP_SOURCE_PREFIX}{digest}>"


def _is_valid_app_source(uri: str) -> bool:
    """Accept only location URIs the app-bundle setting can load."""

    transport_uri = uri.removeprefix("git+").removeprefix("zip+")
    parsed = _safe_urlsplit(transport_uri)
    if parsed is None:
        return False
    if parsed.scheme.lower() == "file":
        return _file_uri_path_value(transport_uri, windows=os.name == "nt") is not None
    if parsed.scheme.lower() not in {"http", "https", "ssh", "git"}:
        return False
    try:
        return bool(parsed.hostname)
    except ValueError:
        return False


def _file_uri_path(uri: str) -> Path | None:
    """Return the local path represented by a file URI, without its fragment."""

    path_value = _file_uri_path_value(uri, windows=os.name == "nt")
    if path_value is None:
        return None
    return Path(path_value)


def _app_cli_packaged_bundle_root() -> Path | None:
    """Return the wheel-only app-cli bundle directory, if this is a wheel install.

    A source checkout deliberately does *not* count: its overlay is at the
    repository root, whereas a built wheel force-includes it under the Python
    package's ``_bundle`` directory.
    """

    import amplifier_app_cli

    candidate = Path(amplifier_app_cli.__file__).resolve().parent / "_bundle"
    return candidate if candidate.is_dir() else None


def _is_packaged_app_cli_bundle(path: Path) -> bool:
    """Whether *path* is physically inside this installed wheel's overlay."""

    root = _app_cli_packaged_bundle_root()
    if root is None:
        return False
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _check_failure_reason(error: object) -> str:
    """Map arbitrary checker failures to a safe, stable user-facing reason."""

    message = str(error).lower()
    if message == "invalid source":
        return message
    if message == "incomplete cached module discovery":
        return "incomplete module discovery"
    if isinstance(error, TimeoutError) or "timeout" in message or "timed out" in message:
        return "timeout"
    if "rate limit" in message or "too many requests" in message or " 429" in message:
        return "rate limit"
    if (
        "authentication" in message
        or "unauthorized" in message
        or "credential" in message
        or " 401" in message
    ):
        return "authentication"
    if "permission" in message or "forbidden" in message or " 403" in message:
        return "permission"
    if "not found" in message or " 404" in message:
        return "not found"
    if any(
        token in message
        for token in ("network", "connection", "dns", "socket", "connect", "proxy")
    ):
        return "network"
    return "status check failed"


def _source_report_state_text(source: Any, state: SourceReportState | None = None) -> Text:
    """Render one source status, exposing failures without exposing exception text."""

    state = state or _classify_source_status(source)
    text = _report_state_text(state)
    if state == "check_failed":
        text.append(f": {_check_failure_reason(source.error)}", style="dim")
    return text


def _classify_source_status(
    source: Any, *, has_local_changes: bool = False
) -> SourceReportState:
    """Return a presentation-only status without deriving action eligibility."""

    if getattr(source, "error", None):
        return "check_failed"

    file_path = local_source_path(getattr(source, "source_uri", ""))
    if file_path is not None:
        if not file_path.exists():
            return "missing_path"
        if getattr(source, "is_pinned", False):
            return "pinned" if source.is_cached else "pinned_missing"
        if has_local_changes:
            return "local_changes"
        # A file URI is a local artifact first. A well-known editable bundle
        # retains Current/Update only after a complete remote comparison.
        has_confirmed_remote_comparison = (
            source.has_update is True
            and bool(source.cached_commit and source.remote_commit)
        ) or (
            source.has_update is False
            and bool(source.cached_commit)
            and source.cached_commit == source.remote_commit
        )
        if has_confirmed_remote_comparison:
            # Continue into the established Current/Update classification.
            pass
        else:
            return "packaged" if _is_packaged_app_cli_bundle(file_path) else "local"

    if getattr(source, "is_pinned", False):
        return "pinned" if source.is_cached else "pinned_missing"
    if has_local_changes:
        return "local_changes"
    if source.has_update is not True:
        if (
            source.has_update is False
            and source.is_cached
            and source.cached_commit
            and source.remote_commit
            and source.cached_commit == source.remote_commit
        ):
            return "current"
        return "not_checked"
    if not source.remote_commit:
        return "not_checked"
    if not source.is_cached:
        return "download"
    if not source.cached_commit:
        return "refresh_cache"
    return "update" if source.cached_commit != source.remote_commit else "not_checked"


def _revision_report_state(
    local_sha: str | None,
    remote_sha: str | None,
    *,
    has_local_changes: bool = False,
    checked: bool = True,
) -> SourceReportState:
    """Classify a known revision comparison for display only."""

    if has_local_changes:
        return "local_changes"
    if (
        not checked
        or not local_sha
        or not remote_sha
        or local_sha == "unknown"
        or remote_sha == "unknown"
    ):
        return "not_checked"
    return "current" if local_sha == remote_sha else "update"


def _bundle_source_states(status: "BundleStatus") -> tuple[SourceReportState, ...]:
    """Classify every source, treating an empty bundle as unchecked."""

    if not status.sources:
        return ("not_checked",)
    return tuple(
        _classify_source_status(
            source, has_local_changes=bool(getattr(source, "_has_local_changes", False))
        )
        for source in status.sources
    )


def _bundle_action_states(status: "BundleStatus") -> tuple[SourceReportState, ...]:
    """Return each distinct actionable source state in stable display order."""

    states = _bundle_source_states(status)
    return tuple(
        state
        for state in ("download", "refresh_cache", "update")
        if state in states
    )


def _classify_bundle_status(status: "BundleStatus") -> SourceReportState:
    """Collapse a bundle's source statuses into one visible, non-counting label."""

    if not status.sources:
        return "not_checked"
    if getattr(status, "is_pinned", False):
        return "pinned_missing" if any(not s.is_cached for s in status.sources) else "pinned"

    states = _bundle_source_states(status)
    action_states = _bundle_action_states(status)
    if len(action_states) > 1:
        return "mixed_actions"
    if action_states:
        return action_states[0]
    if "local_changes" in states:
        return "local_changes"
    if "check_failed" in states:
        return "check_failed"
    if "missing_path" in states:
        return "missing_path"
    if "local" in states:
        return "local"
    if "packaged" in states:
        return "packaged"
    if "not_checked" in states:
        return "not_checked"
    if "pinned_missing" in states:
        return "pinned_missing"
    if "pinned" in states:
        return "pinned"
    return "current"


def _bundle_report_plan(
    bundle_results: dict[str, "BundleStatus"] | None,
) -> dict[str, SourceReportState]:
    """Build the one presentation plan used by every update report surface."""

    return {
        name: _classify_bundle_status(status)
        for name, status in (bundle_results or {}).items()
    }


def _report_state_text(state: SourceReportState) -> Text:
    """Render a plain-language report state with the corresponding neutral color."""

    style = (
        "yellow"
        if state in _ACTIONABLE_REPORT_STATES
        else "cyan"
        if state == "local_changes"
        else "green"
        if state == "current"
        else "dim"
    )
    return Text(_REPORT_STATE_LABELS[state], style=style)


def _bundle_report_state_text(
    status: "BundleStatus", state: SourceReportState
) -> Text:
    """Describe a bundle's composite action plan without changing its selection."""

    if state == "mixed_actions":
        actions = " + ".join(
            _REPORT_STATE_LABELS[action].lower()
            for action in _bundle_action_states(status)
        )
        text = Text(f"Mixed actions ({actions})", style="yellow")
    else:
        text = _report_state_text(state)

    failure_reasons = sorted(
        {
            _check_failure_reason(source.error)
            for source in status.sources
            if getattr(source, "error", None)
        }
    )
    if failure_reasons:
        # An actionable sibling must stay actionable, but a failed check must
        # never disappear behind its sibling's Update label.
        if state != "check_failed":
            text.append("; check failed", style="dim")
        text.append(f": {', '.join(failure_reasons)}", style="dim")
    return text


def _bundle_action_phrase(status: "BundleStatus") -> str:
    """Turn a composite action set into a compact, grammatical noun phrase."""

    nouns = {
        "download": "downloads",
        "refresh_cache": "cache refreshes",
        "update": "updates",
    }
    parts = [nouns[action] for action in _bundle_action_states(status)]
    if len(parts) == 2:
        return f"{parts[0]} and {parts[1]}"
    if len(parts) > 2:
        return f"{', '.join(parts[:-1])}, and {parts[-1]}"
    return parts[0] if parts else "unconfirmed operations"


def _bundle_action_lines(
    bundle_names: list[str],
    plan: dict[str, SourceReportState],
    bundle_results: dict[str, "BundleStatus"],
) -> list[str]:
    """Group selected bundle targets by their existing, presentation-only plan."""

    counts: dict[tuple[SourceReportState, str], int] = {}
    mixed: dict[tuple[str, str], int] = {}
    for name in bundle_names:
        kind = (
            "module"
            if isinstance(bundle_results[name], DeclaredModuleStatus)
            else "bundle"
        )
        state = plan.get(name, "not_checked")
        if state == "mixed_actions":
            phrase = _bundle_action_phrase(bundle_results[name])
            mixed[phrase, kind] = mixed.get((phrase, kind), 0) + 1
        else:
            counts[state, kind] = counts.get((state, kind), 0) + 1
    lines = [
        f"{_REPORT_STATE_LABELS[state]} {count} {kind}{'s' if count != 1 else ''}"
        for kind in ("bundle", "module")
        for state in ("download", "refresh_cache", "update")
        if (count := counts.get((state, kind), 0))
    ]
    lines.extend(
        f"Process {count} {kind}{'s' if count != 1 else ''} with {phrase}"
        for (phrase, kind), count in mixed.items()
    )
    neutral_phrases = {
        "local_changes": "local changes",
        "local": "local sources",
        "packaged": "packaged sources",
        "missing_path": "missing paths",
        "check_failed": "failed checks",
        "not_checked": "unconfirmed sources",
    }
    lines.extend(
        f"Process {count} {kind}{'s' if count != 1 else ''} with {phrase}"
        for kind in ("bundle", "module")
        for state, phrase in neutral_phrases.items()
        if (count := counts.get((state, kind), 0))
    )
    return lines


def _bundle_completion_verb(state: SourceReportState | None) -> str:
    """Use the checked report plan for a completed bundle operation."""

    return {
        "download": "Downloaded",
        "refresh_cache": "Refreshed",
        "update": "Updated",
    }.get(state or "not_checked", "Processed")


def _bundle_failure_verb(state: SourceReportState | None) -> str:
    """Describe a failed operation without implying it completed successfully."""

    return {
        "download": "Failed to download",
        "refresh_cache": "Failed to refresh",
        "update": "Failed to update",
    }.get(state or "not_checked", "Failed to process")


def _unconfirmed_source_counts(
    report, bundle_results: dict[str, "BundleStatus"] | None, umbrella_deps
) -> tuple[int, int, int]:
    """Count report rows that cannot support an all-current claim."""

    unchecked: set[str] = set()
    local_changes: set[str] = set()
    pinned: set[str] = set()

    for status in (bundle_results or {}).values():
        if not status.sources:
            unchecked.add(status.bundle_source or status.bundle_name)
            continue
        for source in status.sources:
            key = source.source_uri
            state = _classify_source_status(
                source, has_local_changes=bool(getattr(source, "_has_local_changes", False))
            )
            if state in ("not_checked", "check_failed", "missing_path", "local", "packaged"):
                unchecked.add(key)
            elif state == "local_changes":
                local_changes.add(key)
            elif state in ("pinned", "pinned_missing"):
                pinned.add(key)

    for status in report.local_file_sources:
        key = f"local:{status.name}"
        if status.uncommitted_changes or status.unpushed_commits:
            local_changes.add(key)
        elif not status.has_remote or not status.remote_sha:
            unchecked.add(key)

    for status in report.cached_git_sources:
        if not status.remote_sha or status.remote_sha == "unknown":
            unchecked.add(f"module:{status.name}")

    for dependency in umbrella_deps or []:
        remote = dependency.get("remote_sha")
        if dependency.get("is_local"):
            if dependency.get("has_changes"):
                local_changes.add(f"package:{dependency['name']}")
            else:
                unchecked.add(f"package:{dependency['name']}")
        elif not remote or remote == "unknown":
            unchecked.add(f"package:{dependency['name']}")

    return len(unchecked), len(local_changes), len(pinned)


def _normalize_git_url(url: str) -> str:
    """Normalize git URL for comparison by stripping git+ prefix and @branch suffix.

    Examples:
        git+https://github.com/microsoft/amplifier-bundle-recipes@main
        -> https://github.com/microsoft/amplifier-bundle-recipes

        https://github.com/microsoft/amplifier-bundle-recipes
        -> https://github.com/microsoft/amplifier-bundle-recipes
    """
    if url.startswith("git+"):
        url = url[4:]
    # Don't strip @ref from file:// URLs
    if not url.startswith("file://") and "@" in url:
        url = url.split("@")[0]
    return url.rstrip("/")


def _strip_uri_fragment(uri: str) -> str:
    """Drop a URI's #fragment, keeping the ref intact.

    Examples:
        git+https://github.com/org/bundle@main#subdirectory=behaviors/x.yaml
        -> git+https://github.com/org/bundle@main

    Deliberately not _normalize_git_url(): that also strips ``@ref``, which
    would collapse ``@main`` and ``@v2`` into a single update target. The
    subdirectory fragment is the only part redundant with the repo's root
    bundle - the ref is not.
    """
    return uri.split("#", 1)[0]


def _is_bundle_source_key(key: str) -> bool:
    """Whether a key represents a source rather than a registry alias."""

    return local_source_path(key) is not None or key.startswith(
        (_INVALID_APP_SOURCE_PREFIX, "git+", "zip+", "file://", "http://", "https://")
    )


def _safe_bundle_display_base_name(key: str) -> str:
    """Return a readable label without falling back to a raw malformed URI."""

    if key.startswith(_INVALID_APP_SOURCE_PREFIX):
        return "invalid source"
    if "://" not in key:
        return key
    parsed = _safe_urlsplit(key.removeprefix("git+"))
    if parsed is None:
        return "bundle"
    if parsed.scheme.lower() == "file":
        fragment = parse_qs(parsed.fragment).get("subdirectory", [])
        candidate = fragment[0] if fragment else unquote(parsed.path).rstrip("/").rsplit("/", 1)[-1]
        return Path(candidate).stem or candidate or "local bundle"
    try:
        derived = _extract_behavior_name(key)
    except (TypeError, ValueError):
        derived = key
    if "://" not in derived:
        return derived
    leaf = unquote(parsed.path).rstrip("/").rsplit("/", 1)[-1]
    return leaf.split("@", 1)[0].removesuffix(".git") or "bundle"


def _bundle_source_label_parts(key: str) -> tuple[str, ...]:
    """Return progressively more-specific safe source discriminators."""

    if key.startswith(_INVALID_APP_SOURCE_PREFIX):
        return ("invalid source",)
    parsed = _safe_urlsplit(key.removeprefix("git+"))
    if parsed is None:
        return ("app source",)
    if parsed.scheme.lower() == "file":
        path_value = _file_uri_path_value(key, windows=os.name == "nt")
        if not path_value:
            return ("local source",)
        components = [
            component
            for component in path_value.replace("\\", "/").rstrip("/").split("/")
            if component
        ]
        parents = list(reversed(components[:-1]))
        return tuple([f"local {parents[0]}", *parents[1:]]) if parents else ("local source",)

    repo_path, marker, ref = unquote(parsed.path).rpartition("@")
    if not marker:
        repo_path, ref = unquote(parsed.path), ""
    path_parts = [part for part in repo_path.split("/") if part]
    repo = path_parts[-1].removesuffix(".git") if path_parts else ""
    owner = path_parts[-2] if len(path_parts) > 1 else ""
    repository = "/".join(part for part in (owner, repo) if part)
    subdirectory = parse_qs(parsed.fragment).get("subdirectory", [""])[0]
    try:
        host = parsed.hostname or ""
    except ValueError:
        host = ""
    scheme = key.split(":", 1)[0].lower()
    return tuple(part for part in (repository, f"@{ref}" if ref else "", subdirectory, host, scheme) if part)


def _minimal_unique_qualifiers(keys: list[str]) -> dict[str, str]:
    """Find the shortest safe qualifier that distinguishes each source."""

    parts = {key: _bundle_source_label_parts(key) for key in keys}
    for width in range(1, max((len(value) for value in parts.values()), default=0) + 1):
        candidates = {key: " ".join(value[:width]) for key, value in parts.items()}
        if all(candidates.values()) and len(set(candidates.values())) == len(candidates):
            return candidates
    return {key: " ".join(value) for key, value in parts.items()}


def _source_hash_suffixes(keys: list[str]) -> dict[str, str]:
    """Return full deterministic opaque digests for irreducible source collisions."""

    digests = {
        key: hashlib.sha256(
            b"amplifier-update-label\x00"
            + key.encode("utf-8", errors="surrogatepass")
        ).hexdigest()
        for key in keys
    }
    return digests


def _resolve_remaining_label_collisions(labels: dict[str, str]) -> None:
    """Append source-derived hashes until every generated label is globally unique."""

    source_bases: dict[str, str] = {}
    for _ in range(15):
        groups: dict[str, list[str]] = {}
        for key, label in labels.items():
            groups.setdefault(label, []).append(key)
        conflicting_sources = [
            key
            for keys in groups.values()
            if len(keys) > 1
            for key in keys
            if _is_bundle_source_key(key)
        ]
        if not conflicting_sources:
            return

        for key in conflicting_sources:
            source_bases.setdefault(key, labels[key])
        fixed_labels = {
            label
            for key, label in labels.items()
            if key not in conflicting_sources
        }
        digests = _source_hash_suffixes(conflicting_sources)
        for length in range(8, 65, 4):
            candidates = {
                key: f"{source_bases[key]} [{digests[key][:length]}]"
                for key in conflicting_sources
            }
            if (
                len(set(candidates.values())) == len(candidates)
                and not fixed_labels.intersection(candidates.values())
            ):
                labels.update(candidates)
                break
        else:
            labels.update(
                {
                    key: f"{source_bases[key]} [{digests[key]}]"
                    for key in conflicting_sources
                }
            )
    raise RuntimeError("could not derive globally unique bundle display labels")


def _bundle_display_names(bundle_keys: Iterable[str]) -> dict[str, str]:
    """Map update keys to globally unique, credential-safe display labels."""

    keys = list(bundle_keys)
    labels = {key: _safe_bundle_display_base_name(key) for key in keys}
    grouped: dict[str, list[str]] = {}
    for key, label in labels.items():
        grouped.setdefault(label, []).append(key)

    for base, colliding in grouped.items():
        source_keys = [key for key in colliding if _is_bundle_source_key(key)]
        alias_keys = [key for key in colliding if not _is_bundle_source_key(key)]
        if len(colliding) < 2 or not source_keys:
            continue
        if alias_keys and len(source_keys) == 1:
            labels[source_keys[0]] = f"{base} (app source)"
            continue
        qualifiers = _minimal_unique_qualifiers(source_keys)
        for key in source_keys:
            labels[key] = f"{base} ({qualifiers[key] or 'app source'})"

    regrouped: dict[str, list[str]] = {}
    for key, label in labels.items():
        regrouped.setdefault(label, []).append(key)
    for label, colliding in regrouped.items():
        source_keys = [key for key in colliding if _is_bundle_source_key(key)]
        if len(colliding) > 1 and source_keys:
            for key in source_keys:
                hint = " ".join(_bundle_source_label_parts(key))
                labels[key] = f"{label} ({hint or 'app source'})"

    _resolve_remaining_label_collisions(labels)
    return labels


def _bundle_row_sort_key(
    key: str,
    status: "BundleStatus",
    display_names: dict[str, str],
) -> tuple[str, int, str]:
    """Order the Bundles table so a transitive row sits under its parent row.

    Grouped by the *registered root* rather than the immediate includer:
    ``digital-twin-universe-behavior`` is the truthful parent of the gitea
    bundle, but it has no row of its own, so grouping on it would scatter the
    child under a heading that is not there. The annotation still names the
    real includer -- grouping and attribution answer different questions.
    """
    label = display_names.get(key, key)
    root = getattr(status, "included_under", "") or ""
    if root:
        return (root.lower(), 1, label.lower())
    return (label.lower(), 0, label.lower())


def _result_display_names(results: dict[str, "BundleStatus"]) -> dict[str, str]:
    """One safe label plan for report headings, progress, and completion."""
    labels = _bundle_display_names(results)
    for key, status in results.items():
        if isinstance(status, DeclaredModuleStatus):
            qualifier = "local" if local_source_path(key) is not None else labels[key]
            labels[key] = f"{status.module_id} ({qualifier})"
    _resolve_remaining_label_collisions(labels)
    return labels


def _extract_module_name_from_uri(source_uri: str) -> str:
    """Extract a clean module name from a source URI.

    Examples:
        git+https://github.com/microsoft/amplifier-module-tool-bash@main -> tool-bash
        git+https://github.com/microsoft/amplifier-bundle-recipes@main -> amplifier-bundle-recipes
    """
    # Remove git+ prefix and @ref suffix
    uri = source_uri
    if uri.startswith("git+"):
        uri = uri[4:]
    if "@" in uri:
        uri = uri.split("@")[0]

    # Get last path component
    name = uri.rstrip("/").split("/")[-1]

    # Remove .git suffix
    if name.endswith(".git"):
        name = name[:-4]

    # Remove amplifier-module- prefix for cleaner display
    if name.startswith("amplifier-module-"):
        name = name[17:]

    return name


def _collect_unified_modules(
    report,
    bundle_results: dict[str, "BundleStatus"] | None,
) -> dict[str, dict]:
    """Collect and deduplicate all module sources from cache and bundles.

    Returns:
        Dict mapping module name -> {cached_sha, remote_sha, has_update, source_uri, used_by_bundles}

    Note: Uses proper type identification via bundle_results.keys() rather than name-based detection.
    Bundle repos are NOT included here - they're handled separately using BundleStatus.
    """
    modules: dict[str, dict] = {}

    # Track normalized bundle source URIs to exclude them from modules list
    # Normalize URLs so git+https://...@main matches https://...
    bundle_source_uris: set[str] = set()
    if bundle_results:
        for bundle_status in bundle_results.values():
            if bundle_status.bundle_source:
                bundle_source_uris.add(_normalize_git_url(bundle_status.bundle_source))

    # 1. Add all cached git sources (excluding bundle repos)
    for status in report.cached_git_sources:
        name = status.name
        # Skip if this is a bundle repo (identified by normalized URL match, not name)
        if status.url and _normalize_git_url(status.url) in bundle_source_uris:
            continue

        if name not in modules:
            modules[name] = {
                "cached_sha": status.cached_sha,
                "remote_sha": status.remote_sha,
                "has_update": status.has_update,
                "source_uri": status.url,
                "used_by_bundles": set(),
            }

    # 2. Add/merge bundle sources (excluding the bundle repos themselves)
    if bundle_results:
        for bundle_name, bundle_status in bundle_results.items():
            for source in bundle_status.sources:
                if not source.source_uri:
                    continue  # Owner-level diagnostics are not module sources.
                # Skip any bundle repo (identified by normalized URI match)
                if _normalize_git_url(source.source_uri) in bundle_source_uris:
                    continue

                name = _extract_module_name_from_uri(source.source_uri)

                if name not in modules:
                    # New source from bundle not in cache
                    modules[name] = {
                        "cached_sha": source.cached_commit[:7]
                        if source.cached_commit
                        else None,
                        "remote_sha": source.remote_commit[:7]
                        if source.remote_commit
                        else None,
                        "has_update": source.has_update is True,
                        "source_uri": source.source_uri,
                        "used_by_bundles": set(),
                    }

                # Track which bundles use this module
                modules[name]["used_by_bundles"].add(bundle_name)

    return modules


def _get_bundle_repo_info(bundle_status: "BundleStatus") -> dict | None:
    """Extract the bundle repo's own SHA info from BundleStatus.

    Finds the SourceStatus in bundle_status.sources that matches bundle_status.bundle_source.
    Comparison is done after stripping any #fragment (e.g. #subdirectory=...) from both
    sides, so behavior bundles whose bundle_source has a subdirectory fragment still match
    the clean repo-root URI stored in source.source_uri.

    Returns:
        Dict with cached_sha, remote_sha, has_update or None if not found.
    """
    if not bundle_status.bundle_source:
        return None

    bundle_base = bundle_status.bundle_source.split("#")[0]

    for source in bundle_status.sources:
        source_base = source.source_uri.split("#")[0]
        if source_base == bundle_base:
            return {
                "cached_sha": source.cached_commit[:7]
                if source.cached_commit
                else None,
                "remote_sha": source.remote_commit[:7]
                if source.remote_commit
                else None,
                "has_update": source.has_update is True,
            }

    return None


async def _get_umbrella_dependency_details(umbrella_info) -> list[dict]:
    """Get details of all Amplifier ecosystem packages with their SHAs.

    Uses recursive discovery to find ALL packages with [tool.uv.sources] entries,
    then enriches each with local installation info and remote SHA for comparison.
    Also appends an entry for ``amplifier-core`` (the only Amplifier ecosystem
    package published to PyPI) so the table shows the same source of truth that
    drives the update prompt.

    Returns:
        List of dicts with {name, local_sha, remote_sha, source_url, has_update,
                           is_local, path, has_changes}.
        PyPI entries carry an additional ``display_type: "version"`` key that
        tells the renderer to show the full version string rather than a
        truncated 7-character SHA.
    """
    import importlib.metadata
    from importlib.metadata import PackageNotFoundError

    import httpx
    from packaging.version import InvalidVersion, Version

    from ..utils.source_status import _get_github_commit_sha
    from ..utils.umbrella_discovery import discover_ecosystem_packages
    from ..utils.umbrella_discovery import get_installed_package_info

    if not umbrella_info:
        return []

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Recursively discover all ecosystem packages
            ecosystem_packages = await discover_ecosystem_packages(
                client, umbrella_info
            )

            details = []
            for pkg in ecosystem_packages:
                # Get local installation info
                installed = get_installed_package_info(pkg.name)

                if installed:
                    local_sha = installed["sha"]
                    is_local = installed["is_local"]
                    path = installed["path"]
                    has_changes = installed["has_changes"]
                else:
                    local_sha = None
                    is_local = False
                    path = None
                    has_changes = False

                # Get remote SHA
                try:
                    remote_sha_full = await _get_github_commit_sha(
                        client, pkg.url, pkg.branch
                    )
                    remote_sha = remote_sha_full[:7]
                except Exception:
                    remote_sha = "unknown"

                # Determine if update available
                # Local installs don't compare to remote (user controls them)
                if is_local:
                    has_update = False
                elif (
                    local_sha
                    and remote_sha
                    and local_sha != "unknown"
                    and remote_sha != "unknown"
                ):
                    has_update = local_sha != remote_sha
                else:
                    has_update = False

                details.append(
                    {
                        "name": pkg.name,
                        "local_sha": local_sha,
                        "remote_sha": remote_sha,
                        "source_url": pkg.url,
                        "has_update": has_update,
                        "is_local": is_local,
                        "path": path,
                        "has_changes": has_changes,
                    }
                )

            # Append amplifier-core (the only PyPI-published ecosystem package)
            # so the table matches what drives the update prompt.
            # display_type="version" tells the renderer not to truncate to 7 chars.
            for pypi_pkg in ["amplifier-core"]:
                try:
                    installed_ver = importlib.metadata.version(pypi_pkg)
                except PackageNotFoundError:
                    continue

                latest_ver: str | None = None
                try:
                    resp = await client.get(
                        f"https://pypi.org/pypi/{pypi_pkg}/json",
                        timeout=5.0,
                    )
                    resp.raise_for_status()
                    latest_ver = resp.json()["info"]["version"]
                except Exception:
                    latest_ver = "unknown"

                pypi_has_update = False
                if latest_ver and latest_ver != "unknown":
                    try:
                        pypi_has_update = Version(installed_ver) < Version(latest_ver)
                    except InvalidVersion:
                        pass  # leave has_update=False on unparseable versions

                details.append(
                    {
                        "name": f"{pypi_pkg} (PyPI)",
                        "local_sha": installed_ver,
                        "remote_sha": latest_ver or "unknown",
                        "source_url": f"https://pypi.org/project/{pypi_pkg}/",
                        "has_update": pypi_has_update,
                        "is_local": False,
                        "path": None,
                        "has_changes": False,
                        "display_type": "version",
                    }
                )

            return details
    except Exception:
        return []


async def _check_all_bundle_status() -> dict[str, "BundleStatus"]:
    """Check status of all discovered bundles WITHOUT loading them.

    This checks cache status directly from URIs to avoid the side effect of
    registry.load() downloading missing bundles, which would make deleted
    caches appear as "up to date".

    Returns:
        Dict mapping bundle name to BundleStatus
    """
    from amplifier_foundation.paths.resolution import get_amplifier_home
    from amplifier_foundation.paths.resolution import parse_uri
    from amplifier_foundation.sources.git import GitSourceHandler
    from amplifier_foundation.sources.protocol import SourceStatus
    from amplifier_foundation.updates import BundleStatus

    from ..lib.bundle_loader.discovery import WELL_KNOWN_BUNDLES

    registry = BundleRegistry(home=get_amplifier_home(), persist=False)
    discovery = AppBundleDiscovery(registry=registry)
    settings = AppSettings()
    bundle_overrides = settings.get_bundle_sources(trusted_only=True)
    if bundle_overrides:
        from ..lib.bundle_loader.prepare import _build_include_source_resolver

        registry.set_include_source_resolver(
            _build_include_source_resolver(bundle_overrides)
        )
    cache_dir = get_amplifier_home() / "cache"
    git_handler = GitSourceHandler()

    def _failed_bundle_status(
        bundle_name: str, source_uri: str | None, error: Exception
    ) -> BundleStatus:
        """Keep a direct configured source visible when its status check fails."""

        uri = source_uri or ""
        safe_error = _check_failure_reason(error)
        return BundleStatus(
            bundle_name=bundle_name,
            bundle_source=uri,
            sources=[
                SourceStatus(
                    # The status has no update action, so keep the exact URI on
                    # BundleStatus for identity but never render or retain a
                    # malformed source's potentially private payload here.
                    source_uri="",
                    is_cached=False,
                    has_update=None,
                    error=safe_error,
                )
            ],
        )

    async def _check_bundle_uri(bundle_name: str, uri: str) -> BundleStatus:
        """Check one configured source without loading it."""
        parsed = parse_uri(uri)

        # For file:// URIs (editable installs), check if this is a well-known
        # bundle with a remote URI we can use for update checking.
        if parsed.is_file and bundle_name in WELL_KNOWN_BUNDLES:
            well_known_info = WELL_KNOWN_BUNDLES[bundle_name]
            remote_uri_value = well_known_info.get("remote")
            if remote_uri_value and isinstance(remote_uri_value, str):
                source_status = await _get_file_bundle_status(
                    bundle_name, uri, remote_uri_value, git_handler, cache_dir
                )
                return BundleStatus(
                    bundle_name=bundle_name,
                    bundle_source=uri,
                    sources=[source_status],
                )

        if git_handler.can_handle(parsed):
            source_status: SourceStatus = await git_handler.get_status(
                parsed, cache_dir
            )
            return BundleStatus(
                bundle_name=bundle_name,
                bundle_source=uri,
                sources=[source_status],
            )

        # Non-git bundles - report as unknown.
        return BundleStatus(
            bundle_name=bundle_name,
            bundle_source=uri,
            sources=[
                SourceStatus(
                    source_uri=uri,
                    is_cached=True,
                    has_update=None,
                    summary="Update checking not supported for this source type",
                )
            ],
        )

    # Use cached root bundles for update checking (all roots, not filtered user list).
    bundle_names = discovery.list_cached_root_bundles()
    results: dict[str, BundleStatus] = {}
    checked_uris: set[str] = set()
    seeds: dict[str, str] = {}
    root_discovery_failed = False

    # list_cached_root_bundles() deliberately collapses repository report rows.
    # Walk every registered root manifest separately, before that filtering;
    # non-roots remain reachable only through includes or explicit app seeds.
    try:
        for name in registry.list_registered():
            state = registry.get_state(name)
            if state is not None and state.is_root is True and state.uri:
                seeds[name] = state.uri
    except Exception:  # noqa: BLE001 - unreadable root metadata must not sink the report
        root_discovery_failed = True

    for bundle_name in bundle_names:
        try:
            # Get URI without loading (avoids download side effect).
            uri = registry.find(bundle_name)
        except Exception as exc:
            results[bundle_name] = _failed_bundle_status(bundle_name, None, exc)
            continue
        if not uri:
            continue
        seeds[bundle_name] = uri
        checked_uris.add(uri)
        try:
            results[bundle_name] = await _check_bundle_uri(bundle_name, uri)
        except Exception as exc:
            results[bundle_name] = _failed_bundle_status(bundle_name, uri, exc)

    # App bundles are configured source URIs rather than registry aliases, so
    # the exact URI stays the result key: different refs are genuinely
    # different update targets.
    #
    # Dedupe against the ROOT bundles checked above on the fragment-stripped
    # URI, though. An app bundle added as
    # `<repo>@main#subdirectory=behaviors/x.yaml` is the same repo at the same
    # ref as the `<repo>@main` root bundle already checked, so one status check
    # covers both and a second row is noise. That is the rule
    # AppBundleDiscovery.list_cached_root_bundles() already applies to registry
    # sub-bundles; app bundles arrive here without having passed through it,
    # and an exact-string comparison can never match a fragment against a root
    # that has none.
    #
    # Scoped to the root URIs deliberately: two app entries that share a repo
    # are both things the user asked for by name, and stay independent.
    root_bases = {_strip_uri_fragment(uri) for uri in checked_uris}
    for configured_source in settings.get_app_bundles(trusted_only=True):
        if (
            not isinstance(configured_source, str)
            or not configured_source.strip()
            or not _is_valid_app_source(configured_source)
        ):
            invalid_key = _invalid_app_source_key(configured_source)
            results[invalid_key] = _failed_bundle_status(
                invalid_key, None, ValueError("invalid source")
            )
            continue
        uri = configured_source
        # A behavior in a root's repository can declare different modules even
        # when its repository status row is redundant.
        seeds.setdefault(uri, uri)
        if uri in checked_uris or _strip_uri_fragment(uri) in root_bases:
            continue
        checked_uris.add(uri)
        try:
            results[uri] = await _check_bundle_uri(uri, uri)
        except Exception as exc:
            results[uri] = _failed_bundle_status(uri, uri, exc)

    # Everything above enumerates sources somebody REGISTERED: registry roots
    # and app-bundle settings entries. A bundle that reaches the active
    # closure only through another bundle's `includes:` is in neither place,
    # so its cache was never checked -- and because the loader never refreshes
    # a cached @<branch> source on its own (foundation
    # sources/git.py:697-709), the only thing that would ever move it is this
    # command. Skipping it here is what let a transitively-included @main
    # bundle sit indefinitely behind a green "All sources up to date".
    results.update(
        await _check_transitive_bundle_status(
            set(seeds.values()), results, registry=registry
        )
    )

    from ..utils.include_graph import collect_declared_module_sources

    # Match runtime/config.py: general sources < module override < providers.
    # SECURITY: trusted_only=True so a cloned repo cannot inject git URLs into `amplifier update`.
    provider_sources = {
        provider["module"]: provider["source"]
        for provider in settings.get_provider_overrides(trusted_only=True)
        if isinstance(provider, dict) and "module" in provider and "source" in provider
    }
    overrides = {
        **settings.get_module_sources(trusted_only=True),
        **settings.get_source_overrides(trusted_only=True),
        **provider_sources,
    }
    labels = _bundle_display_names(seeds)
    roots = {labels[key]: uri for key, uri in seeds.items()}
    try:
        declared, failures = await collect_declared_module_sources(
            roots, registry=registry, cache_dir=cache_dir, overrides=overrides
        )
    except Exception:  # noqa: BLE001 - unreadable declarations must not sink the report
        declared = {}
        failures = {label: "Incomplete cached module discovery" for label in roots}
    if root_discovery_failed:
        failures.update({label: "Incomplete cached module discovery" for label in roots})

    async def ensure_owner(uri: str, parent: str, root: str) -> BundleStatus:
        owner_uri = _strip_uri_fragment(uri)
        owner = next(
            (
                status
                for status in results.values()
                if _strip_uri_fragment(status.bundle_source or "") == owner_uri
            ),
            None,
        )
        if owner is None:
            try:
                owner = await _check_bundle_uri(owner_uri, owner_uri)
            except Exception as exc:  # One bad owner must not hide independent actions.
                owner = _failed_bundle_status(owner_uri, owner_uri, exc)
            owner = TransitiveBundleStatus(
                bundle_name=owner_uri,
                bundle_source=owner_uri,
                sources=owner.sources,
                included_by=parent,
                included_under=root,
                is_pinned=any(source.is_pinned for source in owner.sources),
            )
            results[owner_uri] = owner
        # An explicit Git module can also own this exact cache. Keep its
        # selective dependency-install action instead of replacing it with a
        # cache-only refresh, regardless of declaration order.
        return owner

    for uri, declaration in declared.items():
        if declaration.embedded_in:
            continue
        try:
            parsed = parse_uri(uri)
            if git_handler.can_handle(parsed):
                source_status = await git_handler.get_status(parsed, cache_dir)
            else:
                source_status = SourceStatus(
                    source_uri=uri, is_cached=True, has_update=None
                )
        except Exception as exc:  # noqa: BLE001 - one bad source must not sink the report
            source_status = SourceStatus(
                source_uri=uri,
                is_cached=False,
                has_update=None,
                error=_check_failure_reason(exc),
            )
        # Exact source identity, including ref, .git and subdirectory. A module
        # row wins over a cache-only include row for the same exact source.
        results[uri] = DeclaredModuleStatus(
            bundle_name=declaration.module_id,
            bundle_source=uri,
            sources=[source_status],
            module_id=declaration.module_id,
            overridden_sources=declaration.overridden_sources,
            included_by=declaration.declared_by,
            included_under=declaration.root,
            is_pinned=source_status.is_pinned,
        )

    # Decide embedded coverage after all explicit Git module actions exist.
    # Otherwise declaration order can create a redundant cache-only refresh.
    for declaration in declared.values():
        if declaration.embedded_in:
            await ensure_owner(
                declaration.embedded_in, declaration.declared_by, declaration.root
            )

    for root, error in failures.items():
        root_uri = roots[root]
        owner = await ensure_owner(root_uri, root, root)
        owner.sources.append(
            SourceStatus(
                source_uri="", is_cached=False, has_update=None, error=error
            )
        )

    return results


async def _check_transitive_bundle_status(
    checked_uris: set[str],
    direct_results: dict[str, "BundleStatus"],
    *,
    registry: BundleRegistry | None = None,
) -> dict[str, "BundleStatus"]:
    """Status-check every git source reachable via ``includes:`` from *checked_uris*.

    Never returns a row for a source already covered directly -- a repo the
    user has registered is not "transitive", and two rows for one cache would
    misreport which one carries the update.
    """
    from amplifier_foundation.paths.resolution import get_amplifier_home

    from ..utils.include_graph import check_transitive_sources
    from ..utils.include_graph import collect_transitive_git_sources

    if not checked_uris:
        return {}

    cache_dir = get_amplifier_home() / "cache"
    if registry is None:
        registry = BundleRegistry(home=get_amplifier_home(), persist=False)
        AppBundleDiscovery(registry=registry)
    bundle_overrides = AppSettings().get_bundle_sources(trusted_only=True)
    if bundle_overrides:
        from ..lib.bundle_loader.prepare import _build_include_source_resolver

        registry.set_include_source_resolver(
            _build_include_source_resolver(bundle_overrides)
        )

    # Seed the walk with the label each direct row already displays, so a
    # transitive row can name a parent the user can actually find in the table.
    seeds = {
        key: status.bundle_source
        for key, status in direct_results.items()
        if status.bundle_source
    }

    # Include seeds whose direct report row was deduplicated against a root.
    seeds.update({uri: uri for uri in checked_uris if uri not in seeds.values()})
    seed_labels = _bundle_display_names(seeds)
    roots = {seed_labels[key]: uri for key, uri in seeds.items()}

    known = {_strip_uri_fragment(uri) for uri in checked_uris}
    known.update(
        _strip_uri_fragment(s.bundle_source)
        for s in direct_results.values()
        if s.bundle_source
    )

    try:
        found = await collect_transitive_git_sources(
            roots, registry=registry, cache_dir=cache_dir, known_uris=known
        )
        statuses = await check_transitive_sources(found, cache_dir=cache_dir)
    except Exception:
        return {}  # A failed walk must not take the whole report down with it

    return {
        key: TransitiveBundleStatus(
            bundle_name=key,
            bundle_source=key,
            sources=[entry.status],
            included_by=entry.parent,
            included_under=entry.root,
            is_pinned=entry.is_pinned,
        )
        for key, entry in statuses.items()
    }


async def _get_file_bundle_status(
    bundle_name: str,
    file_uri: str,
    remote_uri: str,
    git_handler: Any,
    cache_dir: Any,
) -> Any:
    """Get status for a file:// bundle by comparing local git SHA to remote.

    For well-known bundles that are editable-installed (file:// URI), we can
    still check for updates by:
    1. Getting the local git SHA from the file path
    2. Getting the remote SHA from the well-known remote URI

    This allows `amplifier update` to show meaningful version info for
    editable installs like foundation.

    Args:
        bundle_name: Name of the bundle
        file_uri: The file:// URI pointing to local path
        remote_uri: The git+ remote URI from WELL_KNOWN_BUNDLES
        git_handler: GitSourceHandler for remote checks
        cache_dir: Cache directory for git operations

    Returns:
        SourceStatus with local and remote commit info
    """
    import subprocess

    from amplifier_foundation.paths.resolution import parse_uri
    from amplifier_foundation.sources.protocol import SourceStatus

    # Extract local path from file:// URI
    local_path = file_uri.replace("file://", "")

    # Get local git SHA
    local_sha = None
    has_local_changes = False
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=local_path,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            local_sha = result.stdout.strip()

        # Check for uncommitted changes
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=local_path,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            has_local_changes = True
    except Exception:
        pass  # Failed to get local SHA, will show as unknown

    # Get remote SHA using the git handler
    remote_sha = None
    remote_error: Exception | None = None
    try:
        remote_parsed = parse_uri(remote_uri)
        if git_handler.can_handle(remote_parsed):
            remote_status = await git_handler.get_status(remote_parsed, cache_dir)
            remote_sha = remote_status.remote_commit
    except Exception as exc:
        remote_error = exc

    # Determine if there's an update available
    has_update = None
    if local_sha and remote_sha:
        has_update = local_sha != remote_sha

    summary = "Local editable install"
    if has_local_changes:
        summary = "Local editable install (with uncommitted changes)"

    status = SourceStatus(
        source_uri=file_uri,
        is_cached=True,
        has_update=has_update,
        cached_commit=local_sha,
        remote_commit=remote_sha,
        summary=summary,
        error=str(remote_error) if remote_error else None,
    )
    status._has_local_changes = has_local_changes
    return status


def _get_active_bundle_name() -> str | None:
    """Get the name of the currently active bundle, if any."""
    return create_config_manager().get_active_bundle()


def _create_local_package_table(packages: list[dict], title: str) -> Table | None:
    """Create a table for local packages (core, app, or libraries).

    Returns None if no packages to display.
    """
    if not packages:
        return None

    table = Table(title=title, show_header=True, header_style="bold cyan")
    table.add_column("Package", style="green")
    table.add_column("Version", style="dim", justify="right")
    table.add_column("SHA", style="dim", justify="right")
    table.add_column("Status", justify="center")

    for pkg in packages:
        status_text = _report_state_text(
            _revision_report_state(
                pkg["sha"],
                None,
                has_local_changes=pkg["has_changes"],
                checked=False,
            )
        )

        # SHA display: show SHA if available, "local" if local but no git, "-" otherwise
        if pkg["sha"]:
            sha_display = create_sha_text(pkg["sha"])
        elif pkg["is_local"] and not pkg["is_git"]:
            sha_display = Text("local", style="dim")
        else:
            sha_display = Text("-", style="dim")

        table.add_row(
            pkg["name"],
            Text(pkg["version"], style="dim"),
            sha_display,
            status_text,
        )

    return table


def _show_concise_report(
    report,
    check_only: bool,
    has_umbrella_updates: bool,
    umbrella_deps=None,
    bundle_results: dict[str, "BundleStatus"] | None = None,
    bundle_plan: dict[str, SourceReportState] | None = None,
) -> None:
    """Show concise table format for all sources.

    Organized by type: Core → Application → Libraries → Modules → Collections → Bundles
    Uses Rich Tables with plain-language statuses.
    """
    console.print()

    # === AMPLIFIER ECOSYSTEM PACKAGES ===
    if umbrella_deps:
        # Show all dynamically discovered ecosystem packages
        table = Table(title="Amplifier", show_header=True, header_style="bold cyan")
        table.add_column("Package", style="green")
        table.add_column("Local", style="dim", justify="right")
        table.add_column("Remote", style="dim", justify="right")
        table.add_column("Status", justify="center")

        for dep in sorted(umbrella_deps, key=lambda x: x["name"]):
            # Handle local installs specially - show path indicator
            if dep.get("is_local"):
                # Local install - show SHA with local indicator
                local_display = create_sha_text(dep["local_sha"])
                # Show path hint in name if local
                path = dep.get("path", "")
                if path:
                    # Truncate path for display
                    if len(path) > 30:
                        path = "..." + path[-27:]
                    name_display = f"{dep['name']} [dim]({path})[/dim]"
                else:
                    name_display = f"{dep['name']} [dim](local)[/dim]"
                status_text = _report_state_text(_revision_report_state(
                    dep["local_sha"],
                    dep.get("remote_sha"),
                    has_local_changes=dep.get("has_changes", False),
                    checked=False,
                ))
                remote_display = Text("-", style="dim")
            elif dep.get("display_type") == "version":
                # PyPI package: show full version strings, not 7-char SHA truncation.
                # The "Local" column shows installed version; "Remote" shows PyPI latest.
                name_display = dep["name"]
                local_display = Text(dep["local_sha"] or "unknown", style="dim")
                remote_display = Text(dep["remote_sha"] or "unknown", style="dim")
                status_text = _report_state_text(_revision_report_state(
                    dep["local_sha"],
                    dep["remote_sha"],
                    checked=dep.get("remote_sha") not in (None, "", "unknown"),
                ))
            else:
                # Standard git install - compare local vs remote
                name_display = dep["name"]
                local_display = create_sha_text(dep["local_sha"])
                remote_display = create_sha_text(dep["remote_sha"])
                status_text = _report_state_text(_revision_report_state(
                    dep["local_sha"],
                    dep["remote_sha"],
                    checked=dep.get("remote_sha") not in (None, "", "unknown"),
                ))

            table.add_row(
                name_display,
                local_display,
                remote_display,
                status_text,
            )

        console.print(table)

    # === MODULES (Local overrides and/or Cached git sources) ===
    # Show local overrides first (if any)
    if report.local_file_sources:
        console.print()
        table = Table(
            title="Modules (Local Overrides)",
            show_header=True,
            header_style="bold cyan",
        )
        table.add_column("Name", style="green")
        table.add_column("SHA", style="dim", justify="right")
        table.add_column("Path", style="dim")
        table.add_column("Status", justify="center")

        for status in sorted(report.local_file_sources, key=lambda x: x.name):
            has_local_changes = status.uncommitted_changes or status.unpushed_commits
            status_text = _report_state_text(_revision_report_state(
                status.local_sha,
                status.remote_sha,
                has_local_changes=has_local_changes,
                checked=bool(status.has_remote and status.remote_sha),
            ))

            # Truncate path for display
            path_str = str(status.path) if status.path else "-"
            if len(path_str) > 40:
                path_str = "..." + path_str[-37:]

            table.add_row(
                status.name,
                create_sha_text(status.local_sha),
                Text(path_str, style="dim"),
                status_text,
            )

        console.print(table)

    # === MODULES (Unified, Deduplicated) ===
    # Collect all module sources from cache and bundles, deduplicate by name
    unified_modules = _collect_unified_modules(report, bundle_results)

    # Show unified modules table (deduplicated from cache + bundle sources)
    if unified_modules:
        console.print()
        table = Table(title="Modules", show_header=True, header_style="bold cyan")
        table.add_column("Name", style="green")
        table.add_column("Cached", style="dim", justify="right")
        table.add_column("Remote", style="dim", justify="right")
        table.add_column("Status", justify="center")

        for name in sorted(unified_modules.keys()):
            info = unified_modules[name]
            status_text = _report_state_text(_revision_report_state(
                info["cached_sha"],
                info["remote_sha"],
                checked=info["remote_sha"] not in (None, "", "unknown"),
            ))

            table.add_row(
                name,
                create_sha_text(info["cached_sha"]),
                create_sha_text(info["remote_sha"]),
                status_text,
            )

        console.print(table)

    # === BUNDLES (Bundle repos with their own SHA info) ===
    # Use bundle_results.keys() as authoritative list (not name-based detection)
    if bundle_results:
        console.print()
        active_bundle = _get_active_bundle_name()
        title = (
            "Bundles and Modules"
            if any(
                isinstance(status, DeclaredModuleStatus)
                for status in bundle_results.values()
            )
            else "Bundles"
        )
        table = Table(title=title, show_header=True, header_style="bold cyan")
        table.add_column("Name", style="green")
        table.add_column("Cached", style="dim", justify="right")
        table.add_column("Remote", style="dim", justify="right")
        table.add_column("Status", justify="center")

        display_names = _result_display_names(bundle_results)
        bundle_plan = bundle_plan or _bundle_report_plan(bundle_results)

        for bundle_name in sorted(
            bundle_results.keys(),
            key=lambda n: _bundle_row_sort_key(n, bundle_results[n], display_names),
        ):
            bundle_status = bundle_results[bundle_name]
            # Get the bundle repo's own SHA info from its sources
            repo_info = _get_bundle_repo_info(bundle_status)

            if repo_info:
                cached_sha = repo_info["cached_sha"]
                remote_sha = repo_info["remote_sha"]
            else:
                # Bundle loaded but no repo info available (e.g., local bundle)
                cached_sha = None
                remote_sha = None

            status_text = _bundle_report_state_text(
                bundle_status, bundle_plan[bundle_name]
            )

            # Add "(active)" marker if this is the active bundle
            display_name = escape_markup(display_names[bundle_name])
            if active_bundle and bundle_name == active_bundle:
                display_name = f"{display_name} [green](active)[/green]"

            # A transitive source has no registry entry and no settings entry
            # of its own, so an unannotated row would look like something the
            # user added and forgot. Indent it and name what pulls it in.
            included_by = getattr(bundle_status, "included_by", "")
            if included_by:
                display_name = (
                    f"  \u21b3 {display_name} "
                    f"[dim](via {escape_markup(included_by)})[/dim]"
                )

            if getattr(bundle_status, "is_pinned", False):
                # A pinned ref cannot move. "pinned" is the honest cell; a SHA
                # here would imply an upstream comparison never made.
                remote_cell: Any = Text("pinned", style="dim")
            else:
                remote_cell = create_sha_text(remote_sha)

            table.add_row(
                display_name,
                create_sha_text(cached_sha),
                remote_cell,
                status_text,
            )

        console.print(table)

    console.print()

def _print_verbose_item(
    name: str,
    status_symbol: Text,
    local_sha: str | None = None,
    remote_sha: str | None = None,
    version: str | None = None,
    local_path: str | None = None,
    remote_url: str | None = None,
    ref: str | None = None,
    status_text: Text | None = None,
) -> None:
    """Print a single item in verbose multi-line format."""
    # Header line: name + status
    header = Text()
    header.append(name, style="green bold")
    header.append(" ")
    header.append(status_symbol)
    if status_text:
        header.append("  ")
        header.append(status_text)
    if version:
        header.append(f"  v{version}", style="dim")
    console.print(header)

    # Local info line
    if local_sha or local_path:
        local_line = Text("  Local:  ", style="dim")
        if local_sha:
            local_line.append(local_sha[:7], style="cyan")
        if local_path:
            if local_sha:
                local_line.append("  ", style="dim")
            local_line.append(local_path, style="dim")
        console.print(local_line)

    # Remote info line
    if remote_sha or remote_url:
        remote_line = Text("  Remote: ", style="dim")
        if remote_sha:
            remote_line.append(remote_sha[:7], style="cyan")
        if ref:
            remote_line.append(f" ({ref})", style="dim")
        if remote_url:
            if remote_sha:
                remote_line.append("  ", style="dim")
            remote_line.append(remote_url, style="dim magenta")
        console.print(remote_line)


def _show_verbose_report(
    report,
    check_only: bool,
    umbrella_deps=None,
    bundle_results: dict[str, "BundleStatus"] | None = None,
    bundle_plan: dict[str, SourceReportState] | None = None,
) -> None:
    """Show detailed multi-line format for each source (no truncation)."""

    # === AMPLIFIER ECOSYSTEM PACKAGES ===
    if umbrella_deps:
        # Show all dynamically discovered ecosystem packages
        console.print()
        console.print("[bold cyan]Amplifier[/bold cyan]")
        console.print()

        for dep in sorted(umbrella_deps, key=lambda x: x["name"]):
            # Handle local installs specially
            if dep.get("is_local"):
                status_symbol = _report_state_text(_revision_report_state(
                    dep["local_sha"],
                    dep.get("remote_sha"),
                    has_local_changes=dep.get("has_changes", False),
                    checked=False,
                ))
                _print_verbose_item(
                    name=dep["name"],
                    status_symbol=status_symbol,
                    local_sha=dep["local_sha"],
                    local_path=dep.get("path"),
                )
            else:
                status_symbol = _report_state_text(_revision_report_state(
                    dep["local_sha"],
                    dep["remote_sha"],
                    checked=dep.get("remote_sha") not in (None, "", "unknown"),
                ))
                _print_verbose_item(
                    name=dep["name"],
                    status_symbol=status_symbol,
                    local_sha=dep["local_sha"],
                    remote_sha=dep["remote_sha"],
                    remote_url=dep.get("source_url", ""),
                )
            console.print()
    else:
        # No umbrella info - can't discover ecosystem packages dynamically
        console.print()
        console.print(
            "[dim]No umbrella source detected - ecosystem package discovery unavailable[/dim]"
        )
        console.print(
            "[dim]This typically means Amplifier is installed in development mode.[/dim]"
        )
        console.print()

    # === MODULES ===
    # Merge local file sources and cached git sources by module name
    modules_by_name: dict[str, dict] = {}

    # Add local file sources
    for status in report.local_file_sources:
        has_local_changes = status.uncommitted_changes or status.unpushed_commits
        modules_by_name[status.name] = {
            "name": status.name,
            "local_sha": status.local_sha,
            "local_path": str(status.path) if status.path else None,
            "has_local_changes": has_local_changes,
            "remote_sha": status.remote_sha if status.has_remote else None,
            "remote_url": None,
            "ref": None,
            "checked": bool(status.has_remote and status.remote_sha),
        }

    # Merge/add cached git sources
    for status in report.cached_git_sources:
        if status.name in modules_by_name:
            # Merge remote info into existing entry
            modules_by_name[status.name]["remote_sha"] = status.remote_sha
            modules_by_name[status.name]["remote_url"] = (
                status.url if hasattr(status, "url") else None
            )
            modules_by_name[status.name]["ref"] = status.ref
            modules_by_name[status.name]["checked"] = status.remote_sha not in (
                None,
                "",
                "unknown",
            )
        else:
            # Add new entry
            modules_by_name[status.name] = {
                "name": status.name,
                "local_sha": status.cached_sha,
                "local_path": None,
                "has_local_changes": False,
                "remote_sha": status.remote_sha,
                "remote_url": status.url if hasattr(status, "url") else None,
                "ref": status.ref,
                "checked": status.remote_sha not in (None, "", "unknown"),
            }

    if modules_by_name:
        console.print("[bold cyan]Modules[/bold cyan]")
        console.print()

        for mod in sorted(modules_by_name.values(), key=lambda x: x["name"]):
            status_symbol = _report_state_text(_revision_report_state(
                mod["local_sha"],
                mod["remote_sha"],
                has_local_changes=mod["has_local_changes"],
                checked=mod["checked"],
            ))
            _print_verbose_item(
                name=mod["name"],
                status_symbol=status_symbol,
                local_sha=mod["local_sha"],
                remote_sha=mod["remote_sha"],
                local_path=mod["local_path"],
                remote_url=mod["remote_url"],
                ref=mod["ref"],
            )
            console.print()

    # === BUNDLES ===
    if bundle_results:
        active_bundle = _get_active_bundle_name()
        display_names = _result_display_names(bundle_results)
        bundle_plan = bundle_plan or _bundle_report_plan(bundle_results)
        for bundle_name in sorted(
            bundle_results.keys(),
            key=lambda n: _bundle_row_sort_key(n, bundle_results[n], display_names),
        ):
            status = bundle_results[bundle_name]
            if status.sources is not None:
                # Add "(active)" marker if this is the active bundle
                title_suffix = " (active)" if bundle_name == active_bundle else ""
                included_by = getattr(status, "included_by", "")
                if included_by:
                    title_suffix += f" (via {included_by})"
                heading = (
                    "Module" if isinstance(status, DeclaredModuleStatus) else "Bundle"
                )
                display_name = escape_markup(display_names[bundle_name])
                console.print(
                    f"[bold cyan]{heading}: {display_name}"
                    f"{title_suffix}[/bold cyan]"
                )
                console.print(
                    _bundle_report_state_text(status, bundle_plan[bundle_name])
                )
                console.print()

                for source in sorted(status.sources, key=lambda x: x.source_uri):
                    if not source.source_uri:
                        continue  # Owner already shows this diagnostic.
                    # Extract module name from source URI for cleaner display
                    source_name = source.source_uri
                    if "/" in source_name:
                        # Get last path component, strip common prefixes
                        source_name = source_name.split("/")[-1]
                        if source_name.startswith("amplifier-module-"):
                            source_name = source_name[17:]  # Remove "amplifier-module-"
                        elif "@" in source_name:
                            source_name = source_name.split("@")[0]

                    if isinstance(status, DeclaredModuleStatus):
                        source_name = status.module_id
                    source_state = _classify_source_status(
                        source,
                        has_local_changes=bool(
                            getattr(source, "_has_local_changes", False)
                        ),
                    )
                    _print_verbose_item(
                        name=source_name,
                        status_symbol=_source_report_state_text(source, source_state),
                        local_sha=source.cached_commit,
                        remote_sha=source.remote_commit,
                        local_path=(
                            source.source_uri
                            if source.source_uri.startswith("file://")
                            and not isinstance(status, DeclaredModuleStatus)
                            else None
                        ),
                        remote_url=(
                            None
                            if source.source_uri.startswith("file://")
                            or isinstance(status, DeclaredModuleStatus)
                            else source.source_uri
                        ),
                    )
                    console.print()

def _format_update_progress(name: str, phase: str) -> str:
    """Format an update progress callback into a human-readable label for the spinner.

    Maps update phases to user-friendly descriptions, following the same pattern
    as _format_progress() in runtime/config.py for bundle preparation.

    Args:
        name: Item being updated (module name, "amplifier", bundle name).
        phase: Progress phase (e.g., "updating", "clearing", "downloading").

    Returns:
        Human-readable progress label.
    """
    labels = {
        "updating": f"Updating {name}...",
        "clearing": f"Clearing cache for {name}...",
        "downloading": f"Downloading {name}...",
        "done": f"Updated {name}",
        "failed": f"Failed to update {name}",
        "installing": f"Installing {name} (uv tool install)...",
        "checking_deps": f"Checking {name} dependencies...",
        "updating_bundle": f"Loading bundle {name}...",
        "refreshing_bundle": f"Refreshing bundle {name}...",
    }
    label = labels.get(phase)
    if label:
        return label
    # For raw uv output lines streamed during self-update, show them directly.
    # execute_self_update passes cleaned stderr lines as the phase value
    # (see its docstring for the dual-use contract).
    if name == "amplifier" and phase:
        return f"Updating Amplifier: {phase}"
    return f"{phase}: {name}"


def _refresh_skills_cache(console: Console) -> None:
    """Refresh stale skills caches (populated by tool-skills during mount).

    Scans ~/.amplifier/cache/skills/ for directories that contain
    .amplifier_cache_meta.json metadata (written by tool-skills after a clone).
    For each, compares the cached commit SHA against the remote; if stale,
    deletes and re-clones.  Directories without metadata are left untouched for
    backward compatibility.
    """
    import json
    import logging
    import shutil
    import subprocess
    from datetime import datetime

    _logger = logging.getLogger(__name__)

    skills_cache_dir = get_amplifier_home() / "cache" / "skills"
    if not skills_cache_dir.exists():
        return

    refreshed = 0
    for cached_repo in skills_cache_dir.iterdir():
        if not cached_repo.is_dir():
            continue
        meta_file = cached_repo / ".amplifier_cache_meta.json"
        if not meta_file.exists():
            continue  # Legacy cache without metadata – leave untouched

        try:
            meta = json.loads(meta_file.read_text())
            git_url = meta.get("git_url", "")
            ref = meta.get("ref", "main")
            cached_commit = meta.get("commit", "")

            if not git_url or not cached_commit:
                continue

            # Check remote for latest commit SHA
            result = subprocess.run(
                ["git", "ls-remote", "--", git_url, ref],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                continue

            remote_sha = result.stdout.split()[0] if result.stdout.strip() else ""
            if not remote_sha or remote_sha == cached_commit:
                continue  # Cache is fresh

            # Stale – delete and re-clone
            console.print(f"  Refreshing skills cache: {cached_repo.name}")
            shutil.rmtree(cached_repo)
            clone_result = subprocess.run(
                [
                    "git",
                    "clone",
                    "--depth",
                    "1",
                    "--branch",
                    ref,
                    "--",
                    git_url,
                    str(cached_repo),
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if clone_result.returncode == 0:
                sha_result = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=str(cached_repo),
                    capture_output=True,
                    text=True,
                )
                new_sha = (
                    sha_result.stdout.strip() if sha_result.returncode == 0 else ""
                )
                new_meta = {
                    "cached_at": datetime.now().isoformat(),
                    "ref": ref,
                    "commit": new_sha,
                    "git_url": git_url,
                    "type": "skills",
                }
                # Atomic: see utils/atomic_write.py.
                atomic_write_json(cached_repo / ".amplifier_cache_meta.json", new_meta)
                refreshed += 1
                console.print(
                    f"    [green]\u2713[/green] Updated ({cached_commit[:8]} \u2192 {new_sha[:8]})"
                )
            else:
                console.print(
                    f"    [red]\u2717[/red] Clone failed: {clone_result.stderr[:100]}"
                )
        except Exception as exc:
            _logger.warning(f"Failed to refresh skills cache {cached_repo.name}: {exc}")

    if refreshed > 0:
        console.print(f"  Skills: {refreshed} cache(s) refreshed")


def _deduplicate_declared_module_caches(
    report, bundle_results: dict[str, _BundleStatus]
) -> None:
    """Let declared module and recovered owner actions own legacy refreshes.

    Cache identity comes from Foundation's URL + ref key, never the displayed
    module name. Legacy root-only entries cannot describe subdirectory installs.
    """
    from amplifier_foundation.paths.resolution import parse_uri
    from amplifier_foundation.sources.git import GitSourceHandler

    handler = GitSourceHandler()
    cache_dir = get_amplifier_home() / "cache"
    selected: dict[Path, set[str]] = {}
    overridden: dict[Path, set[str]] = {}
    effective_caches: set[Path] = set()

    def cache_key(uri: str) -> Path | None:
        try:
            parsed = parse_uri(uri)
            if handler.can_handle(parsed):
                return handler._get_cache_path(parsed, cache_dir)
        except (ValueError, TypeError, OSError):
            # Failed checks remain visible; they are not legacy targets.
            return None
        return None

    for status in bundle_results.values():
        if not isinstance(status, TransitiveBundleStatus):
            continue
        if isinstance(status, DeclaredModuleStatus):
            for original in status.overridden_sources:
                key = cache_key(original)
                if key is not None:
                    overridden.setdefault(key, set()).add(original)
        uri = status.bundle_source
        if not uri:
            continue
        key = cache_key(uri)
        if key is not None:
            effective_caches.add(key)
            if status.has_updates:
                selected.setdefault(key, set()).add(uri)

    # A replaced source is not an active module target. Do not let an old
    # root-only cache scan refresh it behind a local (or different remote)
    # override, unless another declaration still uses that cache.
    for key, uris in overridden.items():
        if key not in effective_caches:
            selected.setdefault(key, set()).update(uris)

    remaining = []
    for status in report.cached_git_sources:
        if not status.url:
            remaining.append(status)
            continue
        try:
            uri = status.url
            if not uri.startswith(("git+", "git://")):
                uri = f"git+{uri}"
            parsed = parse_uri(uri)
            if status.ref:
                parsed = replace(parsed, ref=status.ref)
            matches = selected.get(handler._get_cache_path(parsed, cache_dir), set())
            if matches and (not parsed.subpath or uri in matches):
                continue
        except (ValueError, TypeError, OSError):
            # An unrecognized legacy source is not ours to discard.
            remaining.append(status)
            continue
        remaining.append(status)
    report.cached_git_sources = remaining


@click.command()
@click.option("--check-only", is_flag=True, help="Check for updates without installing")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmations")
@click.option("--force", is_flag=True, help="Force update even if already latest")
@click.option(
    "--verbose", "-v", is_flag=True, help="Show detailed multi-line output per source"
)
def update(check_only: bool, yes: bool, force: bool, verbose: bool):
    """Update Amplifier to latest version.

    Checks all sources (local files and cached git) and executes updates.
    """
    # Check for updates with status messages
    if force and not check_only:
        console.print("Force update mode...")
        if os.name == "nt" and check_only:
            console.print("  Cache cleanup is skipped by --check-only.")
        elif os.name == "nt":
            # The post-exit self-update finisher clears this after all update
            # work completes. Removing it in the live process is vulnerable to
            # Windows' directory-not-empty deletion race.
            console.print("  Cache cleanup will finish after this exits.")
        else:
            # Clear regenerable cache so everything is fetched fresh.
            from ..utils.cache_management import clear_all_regenerable

            console.print("  Clearing cache...")
            count, success = clear_all_regenerable(dry_run=False)
            if success:
                console.print(f"  [green]✓[/green] Cleared {count} cached items")
            else:
                console.print(
                    "  [yellow]Warning:[/yellow] Some cache items could not be cleared"
                )
    else:
        console.print("Checking for updates...")

    # Check umbrella first
    from ..utils.umbrella_discovery import discover_umbrella_source
    from ..utils.update_executor import check_umbrella_dependencies_for_updates  # noqa: F401 — kept for future reporting use; checks git-sourced deps only
    from ..utils.update_executor import check_pypi_packages_for_updates

    umbrella_info = discover_umbrella_source()
    has_umbrella_updates = False

    if umbrella_info:
        # Ask PyPI whether amplifier or amplifier-core has a newer release.
        # check_umbrella_dependencies_for_updates() only walks git-sourced deps
        # via direct_url.json and silently misses PyPI version bumps
        # (e.g. amplifier-core), causing `amplifier update` to report
        # "All sources up to date" while actually being stale.
        #
        # check_pypi_packages_for_updates() queries the PyPI JSON API for both
        # `amplifier` and `amplifier-core` and uses packaging.version.Version
        # for correct semantic comparison.
        #
        # Failure policy: returns True (assume stale) on any network / parse
        # error to avoid the v1.0.7 silent-staleness pattern.
        # See: CORE_RELEASE_MANDATE.
        has_umbrella_updates = asyncio.run(check_pypi_packages_for_updates())

    # Check modules
    if not force:
        console.print("  Checking modules...")

    async def _check_sources():
        import httpx

        async with httpx.AsyncClient(timeout=10.0) as client:
            return await check_all_sources(
                client=client, include_all_cached=True, force=force
            )

    report = asyncio.run(_check_sources())

    # Check bundles
    if not force:
        console.print("  Checking bundles...")
    bundle_results = asyncio.run(_check_all_bundle_status())
    _deduplicate_declared_module_caches(report, bundle_results)
    bundle_plan = _bundle_report_plan(bundle_results)
    bundle_labels = _result_display_names(bundle_results)
    has_bundle_updates = (
        any(s.has_updates for s in bundle_results.values()) if bundle_results else False
    )

    # Get Amplifier dependency details
    umbrella_deps = (
        asyncio.run(_get_umbrella_dependency_details(umbrella_info))
        if umbrella_info
        else []
    )

    # check_pypi_packages_for_updates() only queries PyPI (amplifier-core).
    # Git-sourced deps (amplifier-app-cli, amplifier-foundation, …) are tracked
    # by umbrella_deps but were never wired back into the apply decision.
    # If any git dep is stale, the update path must trigger regardless of PyPI.
    if any(d.get("has_update") for d in umbrella_deps):
        has_umbrella_updates = True

    # Display results based on verbosity
    if verbose:
        _show_verbose_report(
            report,
            check_only,
            umbrella_deps=umbrella_deps,
            bundle_results=bundle_results,
            bundle_plan=bundle_plan,
        )
    else:
        _show_concise_report(
            report,
            check_only,
            has_umbrella_updates,
            umbrella_deps=umbrella_deps,
            bundle_results=bundle_results,
            bundle_plan=bundle_plan,
        )

    # Check if anything actually needs updating
    nothing_to_update = (
        not report.has_updates
        and not has_umbrella_updates
        and not has_bundle_updates
        and not force
    )

    # Exit early if nothing to update
    if nothing_to_update:
        unchecked, local_changes, pinned = _unconfirmed_source_counts(
            report, bundle_results, umbrella_deps
        )
        if unchecked:
            console.print(
                f"[dim]No confirmed updates; {unchecked} source"
                f"{'s' if unchecked != 1 else ''} could not be checked[/dim]"
            )
        elif local_changes:
            console.print(
                f"[dim]No confirmed updates; {local_changes} source"
                f"{'s' if local_changes != 1 else ''} "
                f"{'have' if local_changes != 1 else 'has'} local changes[/dim]"
            )
        elif pinned:
            console.print(
                f"[dim]No confirmed updates; {pinned} pinned source"
                f"{'s' if pinned != 1 else ''} "
                f"{'were' if pinned != 1 else 'was'} not checked[/dim]"
            )
        else:
            console.print("[green]✓ All sources up to date[/green]")
        return

    # Check-only mode (we know there ARE updates if we got here)
    if check_only:
        console.print("\n[yellow]Available actions:[/yellow]")
        if has_umbrella_updates:
            console.print("  • Amplifier (umbrella dependencies have updates)")
        if report.has_updates:
            console.print("  • Modules")
        if has_bundle_updates:
            bundles_with_updates = [
                name for name, status in bundle_results.items() if status.has_updates
            ]
            for line in _bundle_action_lines(
                bundles_with_updates, bundle_plan, bundle_results
            ):
                console.print(f"  • {line}")
        console.print("\nRun [cyan]amplifier update[/cyan] to install")
        return

    # Execute updates
    console.print()

    # Confirm unless --yes flag
    if not yes:
        # Show what will be updated (only count items with actual updates)
        modules_with_updates = [s for s in report.cached_git_sources if s.has_update]
        bundles_with_updates = [
            name for name, status in bundle_results.items() if status.has_updates
        ]

        if modules_with_updates:
            count = len(modules_with_updates)
            console.print(
                f"  • Update {count} cached module{'s' if count != 1 else ''}"
            )
        if bundles_with_updates:
            for line in _bundle_action_lines(
                bundles_with_updates, bundle_plan, bundle_results
            ):
                console.print(f"  • {line}")
        if has_umbrella_updates:
            console.print(
                "  • Update Amplifier to latest version (dependencies have updates)"
            )

        console.print()
        response = input("Proceed with update? [Y/n]: ").strip().lower()
        if response not in ("", "y", "yes"):
            console.print("[dim]Update cancelled[/dim]")
            return

    # Execute updates with progress spinner (same pattern as bundle preparation)
    console.print()

    spinner = console.status(
        "[dim]Updating...[/dim]",
        spinner="dots",
    )
    spinner.start()

    def _on_update_progress(name: str, phase: str) -> None:
        label = _format_update_progress(name, phase)
        spinner.update(f"[dim]{escape_markup(label)}[/dim]")

    try:
        result = asyncio.run(
            execute_updates(
                report,
                umbrella_info=umbrella_info if has_umbrella_updates or force else None,
                progress_callback=_on_update_progress,
                force=force,
            )
        )

        # Execute bundle updates
        bundle_updated: list[str] = []
        bundle_failed: list[str] = []
        bundle_errors: dict[str, str] = {}
        for name, status in bundle_results.items():
            if not isinstance(status, DeclaredModuleStatus):
                continue
            errors = {
                _check_failure_reason(source.error)
                for source in status.sources
                if source.error
            }
            if errors:
                bundle_failed.append(name)
                bundle_errors[name] = ", ".join(sorted(errors))

        if has_bundle_updates:
            from amplifier_foundation import load_bundle
            from amplifier_foundation import update_bundle

            bundles_to_update = [
                name for name, status in bundle_results.items() if status.has_updates
            ]
            # Progress lines are read by a human; the key stays the URI because
            # bundle_source below has to round-trip into update_bundle.
            update_labels = bundle_labels

            from amplifier_foundation.paths.resolution import get_amplifier_home

            from ..utils.include_graph import refresh_transitive_source

            transitive_cache_dir = get_amplifier_home() / "cache"

            for bundle_name in bundles_to_update:
                try:
                    bundle_status_obj = bundle_results[bundle_name]
                    _on_update_progress(
                        update_labels[bundle_name],
                        "updating"
                        if isinstance(bundle_status_obj, DeclaredModuleStatus)
                        else "updating_bundle",
                    )
                    source_uri = bundle_status_obj.bundle_source

                    if isinstance(bundle_status_obj, DeclaredModuleStatus):
                        from amplifier_foundation import Bundle

                        source_only = Bundle(
                            name=bundle_status_obj.module_id,
                            tools=[
                                {
                                    "module": bundle_status_obj.module_id,
                                    "source": source_uri,
                                }
                            ],
                        )
                        asyncio.run(
                            update_bundle(
                                source_only,
                                cache_dir=transitive_cache_dir,
                                selective=[source_uri],
                                install_deps=True,
                            )
                        )
                        bundle_updated.append(bundle_name)
                        continue

                    # A transitive source is a cache, not a bundle we compose
                    # here: load_bundle() would resolve and re-register a
                    # bundle nobody asked for. Refresh the cache with the same
                    # GitSourceHandler.update() a direct refresh bottoms out
                    # in -- same mechanism, none of the extra machinery.
                    if getattr(bundle_status_obj, "included_by", "") and source_uri:
                        asyncio.run(
                            refresh_transitive_source(
                                source_uri, cache_dir=transitive_cache_dir
                            )
                        )
                        bundle_updated.append(bundle_name)
                        continue
                    # Intentional: check_all_sources(include_all_cached=True) handles
                    # cached modules separately. Load only the root bundle here to
                    # prevent redundant include/module refreshes and write amplification.
                    loaded = asyncio.run(load_bundle(source_uri, auto_include=False))
                    if isinstance(loaded, dict):
                        bundle_errors[bundle_name] = "Expected single bundle, got dict"
                        bundle_failed.append(bundle_name)
                        continue
                    bundle_obj = loaded

                    # Refresh bundle sources
                    _on_update_progress(update_labels[bundle_name], "refreshing_bundle")
                    asyncio.run(update_bundle(bundle_obj, selective=[source_uri]))
                    bundle_updated.append(bundle_name)
                except Exception as exc:
                    bundle_errors[bundle_name] = (
                        _check_failure_reason(exc)
                        if isinstance(bundle_results[bundle_name], DeclaredModuleStatus)
                        else str(exc)
                    )
                    bundle_failed.append(bundle_name)

        # Refresh any stale skills caches
        spinner.update("[dim]Refreshing skills caches...[/dim]")
        _refresh_skills_cache(console)
    finally:
        spinner.stop()

    # Show results
    console.print()
    # Determine overall success including bundles
    overall_success = result.success and not bundle_failed
    if overall_success:
        if result.staged:
            console.print("[yellow]→ Update staged[/yellow]")
        else:
            console.print("[green]✓ Update complete[/green]")
        for item in result.updated:
            console.print(f"  [green]✓[/green] {item}")
        for item in result.staged:
            console.print(f"  [yellow]→[/yellow] {item} [dim](staged)[/dim]")
        for bundle_name in bundle_updated:
            kind = (
                "module"
                if isinstance(bundle_results[bundle_name], DeclaredModuleStatus)
                else "bundle"
            )
            console.print(
                f"  [green]✓[/green] "
                f"{_bundle_completion_verb(bundle_plan.get(bundle_name))} {kind}: "
                f"{escape_markup(bundle_labels[bundle_name])}"
            )
        for msg in result.messages:
            console.print(f"  {msg}")
    else:
        if result.staged:
            console.print("[yellow]⚠ Update staged with errors[/yellow]")
        else:
            console.print("[yellow]⚠ Update completed with errors[/yellow]")
        for item in result.updated:
            console.print(f"  [green]✓[/green] {item}")
        for item in result.staged:
            console.print(f"  [yellow]→[/yellow] {item} [dim](staged)[/dim]")
        for bundle_name in bundle_updated:
            kind = (
                "module"
                if isinstance(bundle_results[bundle_name], DeclaredModuleStatus)
                else "bundle"
            )
            console.print(
                f"  [green]✓[/green] "
                f"{_bundle_completion_verb(bundle_plan.get(bundle_name))} {kind}: "
                f"{escape_markup(bundle_labels[bundle_name])}"
            )
        for item in result.failed:
            error = result.errors.get(item, "Unknown error")
            console.print(f"  [red]✗[/red] {item}: {escape_markup(error)}")
        for bundle_name in bundle_failed:
            error = bundle_errors.get(bundle_name, "Unknown error")
            kind = (
                "module"
                if isinstance(bundle_results[bundle_name], DeclaredModuleStatus)
                else "bundle"
            )
            console.print(
                f"  [red]✗[/red] "
                f"{_bundle_failure_verb(bundle_plan.get(bundle_name))} {kind}: "
                f"{escape_markup(bundle_labels[bundle_name])}: {escape_markup(error)}"
            )
        for msg in result.messages:
            console.print(f"  {msg}")

    # Update last check timestamp
    from datetime import datetime

    save_update_last_check(datetime.now())
