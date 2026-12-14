"""CLI approval system implementation using rich terminal UX."""

import asyncio
import logging
import re
from contextlib import nullcontext
from typing import TYPE_CHECKING
from typing import Literal

from rich.console import Console
from rich.markup import escape

logger = logging.getLogger(__name__)

_ANSI_ESCAPE_RE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[PX^_][^\x1b]*\x1b\\"
    r"|\x1b[@-Z\\-_]"
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def sanitize_terminal_text(value: object) -> str:
    """Strip ANSI escape sequences and non-newline/tab control characters."""
    text = _ANSI_ESCAPE_RE.sub("", str(value))
    return _CONTROL_CHAR_RE.sub("", text)


# Import exception from kernel for reuse
if TYPE_CHECKING:
    from amplifier_core.approval import ApprovalTimeoutError
else:
    try:
        from amplifier_core.approval import ApprovalTimeoutError
    except ImportError:
        # Fallback for standalone usage
        class ApprovalTimeoutError(Exception):
            """Raised when user approval times out."""

            pass


class CLIApprovalSystem:
    """Terminal-based approval with Rich formatting and timeout."""

    def __init__(self, arbiter=None):
        self.console = Console()
        self.cache: dict[str, str] = {}  # Session-scoped approval cache
        self.arbiter = arbiter

    async def request_approval(
        self,
        prompt: str,
        options: list[str],
        timeout: float,
        default: Literal["allow", "deny"],
    ) -> str:
        """
        Show approval prompt in terminal with timeout.

        Args:
            prompt: Question to ask user
            options: Available choices
            timeout: Seconds to wait
            default: Action on timeout ("allow" or "deny")

        Returns:
            Selected option

        Raises:
            ApprovalTimeoutError: User didn't respond within timeout
        """
        # Check cache (for "Allow always" decisions)
        cache_key = f"{prompt}:{','.join(options)}"
        if cache_key in self.cache:
            cached_decision = self.cache[cache_key]
            self.console.print(
                f"[dim]Using cached approval decision: {escape(sanitize_terminal_text(cached_decision))}[/dim]",
                highlight=False,
                emoji=False,
            )
            return cached_decision

        try:
            async with asyncio.timeout(timeout):
                async with self.arbiter.claim() if self.arbiter is not None else nullcontext():
                    choice = await self._prompt_user(prompt, options, timeout, default)
            if choice == "Allow always":
                self.cache[cache_key] = "Allow once"
            return choice
        except TimeoutError:
            self.console.print(f"\nApproval timed out after {timeout}s; no approval was granted.")
            raise ApprovalTimeoutError(f"User approval timeout after {timeout}s")

    async def _prompt_user(self, prompt, options, timeout, default):
        # The reader is cancellable and joined in the same task. Cancelling a
        # to_thread(Prompt.ask) await leaves a live reader stealing future input.
        from prompt_toolkit import PromptSession
        from prompt_toolkit.validation import Validator
        from prompt_toolkit.output.defaults import create_output

        display_to_raw: dict[str, str] = {}
        for opt in options:
            label = sanitize_terminal_text(opt)
            if label in display_to_raw and display_to_raw[label] != opt:
                raise ValueError(f"Approval options collide after sanitization: {label!r}")
            display_to_raw[label] = opt

        self.console.print()
        self.console.print("[yellow]⚠️  Hook Approval Required[/yellow]")
        self.console.print(
            f"\n{sanitize_terminal_text(prompt)}",
            markup=False,
            highlight=False,
            emoji=False,
        )
        self.console.print(
            f"\nOptions: {', '.join(display_to_raw)}",
            markup=False,
            highlight=False,
            emoji=False,
        )
        self.console.print(
            f"[dim]Timeout in {timeout}s, defaults to: {escape(sanitize_terminal_text(default))}[/dim]",
            highlight=False,
            emoji=False,
        )
        self.console.print()

        validator = Validator.from_callable(
            lambda value: value in display_to_raw,
            error_message="Choose one of the displayed options.",
            move_cursor_to_end=True,
        )
        selected = await PromptSession(
            output=create_output(stdout=self.console.file),
        ).prompt_async(
            "Your choice: ", validator=validator, validate_while_typing=False,
            handle_sigint=False, set_exception_handler=False,
        )
        return display_to_raw[selected]
