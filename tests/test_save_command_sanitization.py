"""Test /save command handles ThinkingBlock serialization properly."""

import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest


class MockThinkingBlock:
    """Mock ThinkingBlock that can't be JSON serialized."""

    def __init__(self, text):
        self.text = text
        self.thinking = text


class MockSession:
    """Mock session for testing."""

    def __init__(self, session_id: str = "test-session-123"):
        self.session_id = session_id
        self.config = {"test": "config"}
        self.coordinator = MagicMock()
        self.coordinator.session_id = session_id


@pytest.mark.asyncio
async def test_save_transcript_with_thinking_blocks():
    """Test that /save command properly sanitizes ThinkingBlock objects."""
    from amplifier_app_cli.main import CommandProcessor

    # Create mock session with context containing thinking blocks
    mock_session = MockSession()

    # Create mock context with messages containing ThinkingBlock
    mock_context = MagicMock()
    messages_with_thinking = [
        {"role": "user", "content": "Hello"},
        {
            "role": "assistant",
            "content": "I'll help you.",
            "thinking_block": MockThinkingBlock("This is my thinking"),  # Non-serializable!
            "content_blocks": [MockThinkingBlock("block1"), MockThinkingBlock("block2")],  # Also non-serializable!
        },
    ]
    mock_context.get_messages = AsyncMock(return_value=messages_with_thinking)
    mock_session.coordinator.get = MagicMock(return_value=mock_context)

    processor = CommandProcessor(mock_session)  # type: ignore[arg-type]

    # Use temp directory for SessionStore base_dir
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        # Patch SessionStore to use temp directory
        with patch("amplifier_app_cli.session_store.SessionStore") as mock_store_class:
            mock_store = MagicMock()
            mock_store.base_dir = temp_path
            mock_store_class.return_value = mock_store

            # Call _save_transcript - should NOT crash
            result = await processor._save_transcript("test_save.json")

            # Verify file was created in session subdirectory
            assert "test_save.json" in result
            saved_file = Path(result)
            assert saved_file.exists()

            # Load and verify sanitization worked
            with open(saved_file, encoding="utf-8") as f:
                data = json.load(f)

            # Check structure
            assert "timestamp" in data
            assert "messages" in data
            assert len(data["messages"]) == 2

            # Check thinking_block was removed/sanitized
            assert data["messages"][0] == {"role": "user", "content": "Hello"}
            assert data["messages"][1]["role"] == "assistant"
            assert data["messages"][1]["content"] == "I'll help you."

            # ThinkingBlock should be removed (not serializable)
            assert "thinking_block" not in data["messages"][1]
            assert "content_blocks" not in data["messages"][1]

            # If thinking text was extracted, it should be preserved
            if "thinking_text" in data["messages"][1]:
                assert data["messages"][1]["thinking_text"] == "This is my thinking"


@pytest.mark.asyncio
async def test_save_transcript_without_thinking():
    """Test that /save works normally without thinking blocks."""
    from amplifier_app_cli.main import CommandProcessor

    mock_session = MockSession()
    mock_context = MagicMock()
    normal_messages = [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi there!"},
    ]
    mock_context.get_messages = AsyncMock(return_value=normal_messages)
    mock_session.coordinator.get = MagicMock(return_value=mock_context)

    processor = CommandProcessor(mock_session)  # type: ignore[arg-type]

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        with patch("amplifier_app_cli.session_store.SessionStore") as mock_store_class:
            mock_store = MagicMock()
            mock_store.base_dir = temp_path
            mock_store_class.return_value = mock_store

            result = await processor._save_transcript("test_normal.json")

            assert "test_normal.json" in result
            saved_file = Path(result)
            assert saved_file.exists()

            with open(saved_file, encoding="utf-8") as f:
                data = json.load(f)

            # All messages should be preserved exactly
            assert data["messages"] == normal_messages


@pytest.mark.asyncio
async def test_save_redacts_config_without_changing_live_or_native_state(tmp_path):
    """Export redaction leaves session credentials and native resume files intact."""
    from copy import deepcopy

    from amplifier_app_cli.main import CommandProcessor

    session = MockSession()
    session.config = {
        "providers": [
            {
                "module": "provider-example",
                "config": {
                    "api_key": "api-sentinel",
                    "nested": {"password": "password-sentinel", "region": "test"},
                },
            }
        ],
        "token": "token-sentinel",
        "temperature": 0.5,
        "max_tokens": 4096,
        "env": {"CUSTOM_CREDENTIAL_NAME": "custom-value-not-classified"},
    }
    original_config = deepcopy(session.config)
    messages = [{"role": "user", "content": "Keep exported message text unchanged"}]
    context = MagicMock()
    context.get_messages = AsyncMock(return_value=messages)
    session.coordinator.get.return_value = context
    session_dir = tmp_path / session.session_id
    session_dir.mkdir()
    native = {
        "transcript.jsonl": b'{"role":"user","content":"native"}\n',
        "metadata.json": b'{"session_id":"native"}\n',
        "config.md": b"# Native configuration\n",
    }
    for name, content in native.items():
        (session_dir / name).write_bytes(content)

    with patch("amplifier_app_cli.session_store.SessionStore") as store_class:
        store_class.return_value.base_dir = tmp_path
        result = await CommandProcessor(session)._save_transcript("export.json")

    exported_text = Path(result).read_text(encoding="utf-8")
    exported = json.loads(exported_text)
    assert set(exported) == {"timestamp", "messages", "config"}
    assert exported["messages"] == messages
    assert session.config == original_config
    assert exported["config"]["providers"][0]["config"] == {
        "api_key": "[REDACTED]",
        "nested": {"password": "[REDACTED]", "region": "test"},
    }
    assert exported["config"]["token"] == "[REDACTED]"
    assert exported["config"]["temperature"] == 0.5
    assert exported["config"]["max_tokens"] == 4096
    # This reuses the existing key-name policy, not arbitrary secret discovery.
    assert exported["config"]["env"] == {
        "CUSTOM_CREDENTIAL_NAME": "custom-value-not-classified"
    }
    for secret in ("api-sentinel", "password-sentinel", "token-sentinel"):
        assert secret not in exported_text
    for name, content in native.items():
        assert (session_dir / name).read_bytes() == content
