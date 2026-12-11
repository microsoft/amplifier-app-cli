"""
Session persistence management for Amplifier.

Manages session state persistence to filesystem with atomic writes,
backup mechanism, and corruption recovery.

Uses amplifier_foundation utilities for:
- sanitize_message, sanitize_for_json: JSON sanitization for LLM responses
- SessionHistoryStore: CLI-compatible transcript/metadata I/O and CI event reads
- write_with_backup: Config snapshot writes with backup pattern
"""

import logging
import shutil
from collections.abc import Callable
from datetime import UTC
from datetime import datetime
from pathlib import Path

from amplifier_core.utils.truncate import redact_secrets
from amplifier_foundation import sanitize_message
from amplifier_foundation import write_with_backup
from amplifier_foundation.session.history import SessionHistoryStore
from amplifier_foundation.session.metadata import SessionMetadataStore

from amplifier_app_cli.catalog_notices import announce_saved_session
from amplifier_app_cli.project_utils import get_project_slug
from amplifier_foundation.paths.resolution import get_amplifier_home

logger = logging.getLogger(__name__)

# Prefix used to identify bundle-based sessions in metadata
BUNDLE_PREFIX = "bundle:"


def is_top_level_session(session_id: str) -> bool:
    """Check if a session ID is a top-level (main) session.

    Spawned sub-sessions have IDs in the format: {parent_id}_{agent_name}
    Top-level sessions are just UUIDs without underscores.

    Args:
        session_id: Session ID to check

    Returns:
        True if this is a top-level session, False if spawned
    """
    return "_" not in session_id


def extract_session_mode(metadata: dict) -> tuple[str | None, None]:
    """Extract bundle name from session metadata.

    Sessions are created with a bundle (e.g., "foundation").
    This function extracts the bundle name for session resumption.

    Args:
        metadata: Session metadata dict containing "bundle" key

    Returns:
        (bundle_name, None) tuple. Returns (None, None) if no bundle found,
        allowing caller to fall back to configured default bundle.

    Example:
        >>> extract_session_mode({"bundle": "bundle:foundation"})
        ("foundation", None)
        >>> extract_session_mode({"bundle": "foundation"})
        ("foundation", None)
        >>> extract_session_mode({})
        (None, None)
    """
    bundle_value = metadata.get("bundle")
    if bundle_value and bundle_value != "unknown":
        if bundle_value.startswith(BUNDLE_PREFIX):
            return (bundle_value[len(BUNDLE_PREFIX) :], None)
        return (bundle_value, None)

    return (None, None)


class SessionStore:
    """
    Manages session persistence to filesystem.

    Contract:
    - Inputs: session_id (str), transcript (list), metadata (dict)
    - Outputs: Saved files or loaded data tuples
    - Side Effects: Filesystem writes to ~/.amplifier/projects/<project-slug>/sessions/<session-id>/
    - Errors: FileNotFoundError for missing sessions, IOError for disk issues
    - Files created: transcript.jsonl, metadata.json, config.md
    """

    def __init__(self, base_dir: Path | None = None):
        """Initialize with base directory for sessions.

        Args:
            base_dir: Base directory for session storage.
                     Defaults to ~/.amplifier/projects/<project-slug>/sessions/
        """
        if base_dir is None:
            project_slug = get_project_slug()
            base_dir = get_amplifier_home() / "projects" / project_slug / "sessions"
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def save(self, session_id: str, transcript: list, metadata: dict) -> None:
        """Save session state atomically with backup.

        Args:
            session_id: Unique session identifier
            transcript: List of message objects for the session
            metadata: Session metadata dictionary

        Raises:
            ValueError: If session_id is empty or invalid
            IOError: If unable to write files after retries
        """
        if not session_id or not session_id.strip():
            raise ValueError("session_id cannot be empty")

        # Sanitize session_id to prevent path traversal
        if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            raise ValueError(f"Invalid session_id: {session_id}")

        session_dir = self.base_dir / session_id
        session_dir.mkdir(parents=True, exist_ok=True)

        # Foundation validates both payloads before writing either native file.
        SessionHistoryStore(session_dir).save(
            transcript, redact_secrets(metadata), sanitizer=sanitize_message, merge_metadata=True
        )

        announce_saved_session(session_dir)
        logger.debug(f"Session {session_id} saved successfully")

    def reserve_session(self, session_id: str) -> Path:
        """Atomically reserve a new native session directory.

        Forks use this before delegating transcript construction so a custom
        target can never replace an existing independent conversation.
        """

        if not session_id or not session_id.strip():
            raise ValueError("session_id cannot be empty")
        if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            raise ValueError(f"Invalid session_id: {session_id}")
        session_dir = self.base_dir / session_id
        session_dir.mkdir(parents=True, exist_ok=False)
        return session_dir

    def _mcp_state_path(self, session_id: str) -> Path:
        if not session_id or session_id in (".", "..") or "/" in session_id or "\\" in session_id:
            raise ValueError("Invalid session identity for MCP state")
        directory = self.base_dir / session_id
        path = directory / "mcp-state.json"
        if directory.is_symlink() or path.is_symlink():
            raise ValueError("MCP state cannot use symbolic links")
        return path

    def load_mcp_state(self, session_id: str) -> dict:
        """Read host-only state, never transcript/model metadata or a backup grant."""
        import json

        path = self._mcp_state_path(session_id)
        if not path.exists():
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("version") != 1:
            raise ValueError("Invalid private MCP session state")
        return value

    def save_mcp_state(self, session_id: str, changes: dict) -> None:
        """Atomic private state update; a failed grant write must propagate."""
        import json
        import os
        import tempfile
        from filelock import FileLock

        path = self._mcp_state_path(session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(path) + ".lock"):
            value = self.load_mcp_state(session_id)
            value.update(changes)
            value["version"] = 1
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
            descriptor, temporary = tempfile.mkstemp(prefix=".mcp-state-", dir=path.parent)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)

    def save_new(self, session_id: str, transcript: list, metadata: dict) -> None:
        """Save a new session without allowing an existing directory to change."""

        session_dir = self.reserve_session(session_id)
        try:
            if "forked_from_turn" in metadata and metadata.get("parent_id"):
                state = self.load_mcp_state(metadata["parent_id"])
                if state.get("policy"):
                    # Preserve context origins, not a stale independent family's grants.
                    self.save_mcp_state(session_id, {
                        "policy": state["policy"], "inherited_context": True,
                    })
            SessionHistoryStore(session_dir).save(
                transcript, redact_secrets(metadata), sanitizer=sanitize_message, merge_metadata=True
            )
        except BaseException:
            # We created this directory exclusively, so removing a partial
            # write cannot delete another session's data.
            shutil.rmtree(session_dir, ignore_errors=True)
            raise
        announce_saved_session(session_dir)
        logger.debug(f"New session {session_id} saved successfully")

    def _save_transcript(self, session_dir: Path, transcript: list) -> None:
        """Save transcript with atomic write and backup.

        Args:
            session_dir: Directory for this session
            transcript: List of message objects
        """
        SessionHistoryStore(session_dir).save_messages(
            transcript, sanitizer=sanitize_message
        )
        announce_saved_session(session_dir)

    def _save_metadata(self, session_dir: Path, metadata: dict) -> None:
        """Save native metadata with the CLI's existing credential redaction."""
        SessionHistoryStore(session_dir).save_metadata(redact_secrets(metadata), merge_metadata=True)
        announce_saved_session(session_dir)

    def load(self, session_id: str) -> tuple[list, dict]:
        """Load session state with corruption recovery.

        Args:
            session_id: Session identifier to load

        Returns:
            Tuple of (transcript, metadata)

        Raises:
            FileNotFoundError: If session does not exist
            ValueError: If session_id is invalid
            IOError: If unable to read files after recovery attempts
        """
        if not session_id or not session_id.strip():
            raise ValueError("session_id cannot be empty")

        # Sanitize session_id
        if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            raise ValueError(f"Invalid session_id: {session_id}")

        session_dir = self.base_dir / session_id
        if not session_dir.exists():
            raise FileNotFoundError(f"Session '{session_id}' not found")

        # Load transcript with recovery
        transcript = self._load_transcript(session_dir)

        # Load metadata with recovery
        metadata = self._load_metadata(session_dir)

        logger.debug(f"Session {session_id} loaded successfully")
        return transcript, metadata

    def _load_transcript(self, session_dir: Path) -> list:
        """Load canonical messages, recovering backups without hiding corruption."""
        return SessionHistoryStore(session_dir).load_messages()

    def _load_metadata(self, session_dir: Path) -> dict:
        """Load native metadata through the same shared recovery mechanism."""
        return SessionHistoryStore(session_dir).load_metadata()

    def has_transcript(self, session_id: str) -> bool:
        """Distinguish a native history (including backup) from log-only folders."""
        if not self.exists(session_id):
            return False
        session_dir = self.base_dir / session_id
        return any(
            (session_dir / name).exists()
            for name in ("transcript.jsonl", "transcript.jsonl.backup")
        )

    def update_metadata(self, session_id: str, updates: dict) -> dict:
        """Update specific fields in session metadata.

        Args:
            session_id: Session identifier
            updates: Dictionary of fields to update

        Returns:
            Updated metadata dictionary

        Raises:
            FileNotFoundError: If session does not exist
            ValueError: If session_id is invalid
        """
        if not session_id or not session_id.strip():
            raise ValueError("session_id cannot be empty")

        # Sanitize session_id
        if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            raise ValueError(f"Invalid session_id: {session_id}")

        session_dir = self.base_dir / session_id
        if not session_dir.exists():
            raise FileNotFoundError(f"Session '{session_id}' not found")

        metadata = SessionMetadataStore(session_dir).update(redact_secrets(updates))

        announce_saved_session(session_dir)
        logger.debug(f"Session {session_id} metadata updated: {list(updates.keys())}")
        return metadata

    def rename(self, session_id: str, name: str) -> dict:
        """Rename through Foundation without replacing transcript/runtime state."""
        self.get_metadata(session_id)  # Keep strict identity/existence validation.
        metadata = SessionMetadataStore(self.base_dir / session_id).set_name(name)
        announce_saved_session(self.base_dir / session_id)
        return metadata

    def get_metadata(self, session_id: str) -> dict:
        """Get session metadata without loading transcript.

        Args:
            session_id: Session identifier

        Returns:
            Metadata dictionary

        Raises:
            FileNotFoundError: If session does not exist
            ValueError: If session_id is invalid
        """
        if not session_id or not session_id.strip():
            raise ValueError("session_id cannot be empty")

        # Sanitize session_id
        if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            raise ValueError(f"Invalid session_id: {session_id}")

        session_dir = self.base_dir / session_id
        if not session_dir.exists():
            raise FileNotFoundError(f"Session '{session_id}' not found")

        return self._load_metadata(session_dir)

    def get_metadata_if_exists(self, session_id: str) -> dict:
        """Return existing metadata, or an empty dict for a new session.

        Save paths use this to preserve metadata written by an earlier hook
        without treating the first save of a new session as a failed lookup.
        ``get_metadata()`` remains strict for callers that require a saved
        session to exist.
        """
        if not session_id or not session_id.strip():
            raise ValueError("session_id cannot be empty")
        if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            raise ValueError(f"Invalid session_id: {session_id}")
        if not self.exists(session_id):
            return {}
        return self.get_metadata(session_id)

    def exists(self, session_id: str) -> bool:
        """Check if session exists.

        Args:
            session_id: Session identifier to check

        Returns:
            True if session exists, False otherwise
        """
        if not session_id or not session_id.strip():
            return False

        # Sanitize session_id
        if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            return False

        session_dir = self.base_dir / session_id
        return session_dir.exists() and session_dir.is_dir()

    def find_session(self, partial_id: str, *, top_level_only: bool = True) -> str:
        """Find session by partial ID prefix.

        Args:
            partial_id: Partial session ID (prefix match)
            top_level_only: If True (default), only match top-level sessions,
                           excluding spawned sub-sessions. Set to False to include all.

        Returns:
            Full session ID if exactly one match

        Raises:
            FileNotFoundError: If no sessions match
            ValueError: If multiple sessions match (ambiguous)
        """
        if not partial_id or not partial_id.strip():
            raise ValueError("Session ID cannot be empty")

        partial_id = partial_id.strip()

        # Check for exact match first (respecting top_level_only filter)
        if self.exists(partial_id):
            if not top_level_only or is_top_level_session(partial_id):
                return partial_id

        # Find prefix matches among filtered sessions
        matches = [
            sid
            for sid in self.list_sessions(top_level_only=top_level_only)
            if sid.startswith(partial_id)
        ]

        if not matches:
            raise FileNotFoundError(f"No session found matching '{partial_id}'")
        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous session ID '{partial_id}' matches {len(matches)} sessions: "
                f"{', '.join(m[:12] + '...' for m in matches[:3])}"
                + (f" and {len(matches) - 3} more" if len(matches) > 3 else "")
            )
        return matches[0]

    def list_sessions(self, *, top_level_only: bool = True) -> list[str]:
        """List saved session IDs, excluding log-only startup/cleanup directories.

        Args:
            top_level_only: If True (default), return only top-level sessions,
                           excluding spawned sub-sessions. Set to False to include all.

        Returns:
            List of session identifiers, sorted by modification time (newest first)
        """
        if not self.base_dir.exists():
            return []

        sessions = []
        for session_dir in self.base_dir.iterdir():
            if session_dir.is_dir() and not session_dir.name.startswith("."):
                session_name = session_dir.name

                # Filter to top-level sessions if requested
                if top_level_only and not is_top_level_session(session_name):
                    continue

                # Logging can create a directory before any conversation is saved.
                # Keep those diagnostics on disk, but do not offer them as resumable
                # sessions. An empty saved transcript is still a valid session.
                if not self.has_transcript(session_name):
                    continue

                # Include session with its modification time for sorting
                try:
                    mtime = session_dir.stat().st_mtime
                    sessions.append((session_name, mtime))
                except Exception:
                    # If we can't get mtime, include with 0
                    sessions.append((session_name, 0))

        # Sort by modification time (newest first) and return just the names
        sessions.sort(key=lambda x: x[1], reverse=True)
        return [name for name, _ in sessions]

    def save_config_snapshot(self, session_id: str, config: dict) -> None:
        """Save config snapshot used for session.

        Args:
            session_id: Session identifier
            config: Bundle configuration dictionary

        Raises:
            ValueError: If session_id is invalid
            IOError: If unable to write config
        """
        if not session_id or not session_id.strip():
            raise ValueError("session_id cannot be empty")

        # Sanitize session_id
        if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            raise ValueError(f"Invalid session_id: {session_id}")

        session_dir = self.base_dir / session_id
        session_dir.mkdir(parents=True, exist_ok=True)

        config_file = session_dir / "config.md"

        # Convert config dict to Markdown+YAML frontmatter
        import yaml

        yaml_content = yaml.dump(config, default_flow_style=False, sort_keys=False)
        content = (
            f"---\n{yaml_content}---\n\nConfig snapshot for session {session_id}\n"
        )
        write_with_backup(config_file, content)

        logger.debug(f"Config saved for session {session_id}")

    def cleanup_old_sessions(
        self,
        days: int = 30,
        *,
        protected_ids: set[str] | None = None,
        remove_session: Callable[[Path], bool] | None = None,
    ) -> int:
        """Remove sessions older than specified days.

        Args:
            days: Number of days to keep sessions (default 30)

        Returns:
            Number of sessions removed
        """
        if days < 0:
            raise ValueError("days must be non-negative")

        if not self.base_dir.exists():
            return 0

        protected_ids = protected_ids or set()
        from datetime import timedelta

        cutoff_time = datetime.now(UTC) - timedelta(days=days)
        cutoff_timestamp = cutoff_time.timestamp()

        removed = 0
        for session_dir in self.base_dir.iterdir():
            if not session_dir.is_dir() or session_dir.name.startswith("."):
                continue
            if session_dir.name in protected_ids:
                continue

            try:
                # Check modification time.
                mtime = session_dir.stat().st_mtime
            except Exception as e:
                logger.error(f"Failed to inspect session {session_dir.name}: {e}")
                continue
            if mtime < cutoff_timestamp:
                # A policy-owned remover can retain an external lock through
                # deletion. Its failures must reach the command boundary,
                # never turn into a native fallback.
                if remove_session is not None:
                    deleted = remove_session(session_dir)
                    if deleted:
                        logger.info(f"Removed old session: {session_dir.name}")
                        removed += 1
                    continue
                try:
                    if remove_session is None:
                        shutil.rmtree(session_dir)
                    logger.info(f"Removed old session: {session_dir.name}")
                    removed += 1
                except Exception as e:
                    logger.error(f"Failed to remove session {session_dir.name}: {e}")

        if removed > 0:
            logger.info(f"Cleaned up {removed} old sessions")

        return removed
