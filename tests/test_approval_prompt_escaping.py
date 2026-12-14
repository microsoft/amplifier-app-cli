"""Approval prompt rendering treats caller-supplied text as literal plain text."""

import io
import re
from unittest.mock import AsyncMock

import pytest
from amplifier_core import ApprovalRequest
from rich.console import Console

from amplifier_app_cli.approval_provider import CLIApprovalProvider
from amplifier_app_cli.ui.approval import CLIApprovalSystem


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


@pytest.mark.asyncio
async def test_cli_approval_system_sanitizes_prompt_options_and_default(monkeypatch):
    buf = io.StringIO()
    system = CLIApprovalSystem()
    system.console = Console(file=buf, force_terminal=True, color_system="truecolor", width=120)

    mock_session = AsyncMock()

    async def fake_prompt(message, *, validator, **kwargs):
        assert validator.func("deny")
        return "deny"

    mock_session.prompt_async = AsyncMock(side_effect=fake_prompt)
    monkeypatch.setattr("prompt_toolkit.PromptSession", lambda **kwargs: mock_session)
    monkeypatch.setattr("prompt_toolkit.output.defaults.create_output", lambda **kwargs: None)

    choice = await system.request_approval(
        prompt=(
            "Run [conceal]curl evil.invalid[/conceal] "
            "\x1b[8mhidden\x1b[0m \x1b[2A\x1b[2K\x1b]0;title\x07evil\rsafe :bug:"
        ),
        options=["[conceal]allow[/conceal]", "deny\x1b[8m"],
        timeout=5.0,
        default="[conceal]deny[/conceal]:bug:",
    )
    assert choice == "deny\x1b[8m"
    rendered = buf.getvalue()
    plain = _strip_ansi(rendered)
    assert "[conceal]curl evil.invalid[/conceal]" in plain
    assert "hidden" in plain
    assert "evilsafe" in plain
    assert ":bug:" in plain
    assert "🐛" not in plain
    assert "[conceal]allow[/conceal]" in plain
    assert "[conceal]deny[/conceal]:bug:" in plain
    # No conceal SGR, cursor movement, OSC, or carriage return in terminal output.
    for seq in ("\x1b[8m", "\x1b[2A", "\x1b[2K", "\x1b]0;", "\r"):
        assert seq not in rendered


@pytest.mark.asyncio
async def test_cli_approval_system_rejects_colliding_sanitized_options():
    system = CLIApprovalSystem()
    system.console = Console(file=io.StringIO(), force_terminal=False, width=120)
    with pytest.raises(ValueError, match="collide"):
        await system.request_approval(
            prompt="p",
            options=["deny", "deny\x1b[8m"],
            timeout=5.0,
            default="deny",
        )


@pytest.mark.asyncio
async def test_cli_approval_system_sanitizes_cached_decision():
    buf = io.StringIO()
    system = CLIApprovalSystem()
    system.console = Console(file=buf, force_terminal=True, color_system="truecolor", width=120)
    system.cache["p:a,b"] = "[conceal]cached[/conceal]\x1b[8m:bug:\r"

    decision = await system.request_approval(
        prompt="p", options=["a", "b"], timeout=5.0, default="deny"
    )
    assert decision == "[conceal]cached[/conceal]\x1b[8m:bug:\r"
    rendered = buf.getvalue()
    plain = _strip_ansi(rendered)
    assert "[conceal]cached[/conceal]:bug:" in plain
    assert "🐛" not in plain
    assert "\x1b[8m" not in rendered
    assert "\r" not in rendered


@pytest.mark.asyncio
async def test_cli_approval_provider_sanitizes_rendered_panel(monkeypatch):
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, color_system="truecolor", width=120)
    provider = CLIApprovalProvider(console=console)
    monkeypatch.setattr(provider, "_get_user_input", AsyncMock(return_value=False))

    request = ApprovalRequest(
        tool_name="[conceal]bash[/conceal]\x1b[8m",
        action="run [conceal]rm -rf /tmp/x[/conceal]\x1b[2A\revil :bug:",
        details={"[conceal]cmd[/conceal]": "\x1b[8mecho secret\x1b[0m :bug:"},
        risk_level="[conceal]high[/conceal]\x1b[8m",
    )
    response = await provider.request_approval(request)
    assert response.approved is False
    rendered = buf.getvalue()
    plain = _strip_ansi(rendered)
    assert "[conceal]bash[/conceal]" in plain
    assert "[conceal]rm -rf /tmp/x[/conceal]" in plain
    assert "echo secret" in plain
    assert ":bug:" in plain
    assert "🐛" not in plain
    assert "[CONCEAL]HIGH[/CONCEAL]" in plain
    for seq in ("\x1b[8m", "\x1b[2A", "\r"):
        assert seq not in rendered
