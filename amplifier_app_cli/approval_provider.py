"""CLI approval provider for interactive user approval."""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext

from amplifier_core import ApprovalRequest
from amplifier_core import ApprovalResponse
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.text import Text

from .stdin_arbiter import StdinArbiter
from .ui.approval import sanitize_terminal_text

logger = logging.getLogger(__name__)


class CLIApprovalProvider:
    """
    Provides interactive approval via Rich console.

    Implements ApprovalProvider protocol for CLI environments.
    """

    def __init__(self, console: Console, arbiter: StdinArbiter | None = None):
        """
        Initialize CLI approval provider.

        Args:
            console: Rich console for output
            arbiter: Optional stdin arbiter for coordinating with steering reader
        """
        self.console = console
        self._arbiter = arbiter

    async def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
        """
        Show approval dialog and wait for user response.

        Args:
            request: Approval request with action details

        Returns:
            Approval decision from user

        Raises:
            TimeoutError: If request.timeout expires
        """
        # Claim stdin before rendering the panel so the steering reader
        # cannot consume keystrokes meant for the approval prompt.
        async with self._arbiter.claim() if self._arbiter is not None else nullcontext():
            return await self._do_request_approval(request)

    async def _do_request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
        """Inner implementation of request_approval (wrapped by arbiter claim)."""
        # Build rich panel with request details
        risk_color = self._get_risk_color(request.risk_level)

        panel_content = self._format_request(request, risk_color)

        # Cap width at 76 to fit 80-column terminals
        max_width = min(76, self.console.width - 4) if self.console.width else 76
        # Use \u26a0 (base warning sign) without VS16 (\ufe0f) - Rich miscounts VS16 width
        self.console.print(
            Panel(
                Text.from_markup(panel_content, emoji=False),
                title="\u26a0  Approval Required",
                border_style=risk_color,
                padding=(1, 2),
                width=max_width,
            ),
            highlight=False,
            emoji=False,
        )

        # Handle timeout if specified
        try:
            if request.timeout is not None:
                # Use asyncio.wait_for with timeout
                approved = await asyncio.wait_for(
                    self._get_user_input(), timeout=request.timeout
                )
            else:
                # No timeout - wait indefinitely
                approved = await self._get_user_input()
        except TimeoutError:
            self.console.print(
                f"\n[yellow]⏱️  Approval timed out after {request.timeout}s[/yellow]"
            )
            raise TimeoutError(f"Approval timed out after {request.timeout}s")

        # Return response
        return ApprovalResponse(
            approved=approved, reason="User approved" if approved else "User denied"
        )

    def _get_risk_color(self, risk_level: str) -> str:
        """Get Rich color for risk level."""
        risk_colors = {
            "low": "green",
            "medium": "yellow",
            "high": "red",
            "critical": "bold red",
        }
        return risk_colors.get(risk_level.lower(), "white")

    def _format_request(self, request: ApprovalRequest, risk_color: str) -> str:
        """Format approval request for display."""
        lines = [
            f"[bold]Tool:[/bold] {escape(sanitize_terminal_text(request.tool_name))}",
            f"[bold]Action:[/bold] {escape(sanitize_terminal_text(request.action))}",
            f"[bold]Risk Level:[/bold] [{risk_color}]{escape(sanitize_terminal_text(request.risk_level).upper())}[/{risk_color}]",
        ]

        # Add details if present
        if request.details:
            lines.append("")
            lines.append("[bold]Details:[/bold]")
            for key, value in request.details.items():
                # Truncate long values
                value_str = sanitize_terminal_text(value)
                if len(value_str) > 100:
                    value_str = value_str[:97] + "..."
                lines.append(f"  {escape(sanitize_terminal_text(key))}: {escape(value_str)}")

        # Add timeout info if present
        if request.timeout is not None:
            lines.append("")
            lines.append(f"[dim]Timeout: {request.timeout}s[/dim]")

        return "\n".join(lines)

    async def _get_user_input(self) -> bool:
        """
        Get yes/no input from user (async).

        Returns:
            True if approved, False if denied
        """
        from prompt_toolkit import PromptSession
        from prompt_toolkit.output.defaults import create_output
        from prompt_toolkit.validation import Validator

        answer = await PromptSession(
            output=create_output(stdout=self.console.file),
        ).prompt_async(
            "Approve this action? [y/N]: ",
            validator=Validator.from_callable(
                lambda value: value.lower() in {"", "y", "yes", "n", "no"},
                error_message="Enter yes or no.",
            ),
            handle_sigint=False, set_exception_handler=False,
        )
        return answer.lower() in {"y", "yes"}
