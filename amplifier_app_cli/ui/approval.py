"""CLI approval system implementation using rich terminal UX."""

import asyncio
import logging
from contextlib import nullcontext
from typing import TYPE_CHECKING
from typing import Literal

from rich.console import Console
from rich.markup import escape

logger = logging.getLogger(__name__)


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
                f"[dim]Using cached approval decision: {escape(str(cached_decision))}[/dim]",
                highlight=False,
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

        self.console.print()
        self.console.print("[yellow]⚠️  Hook Approval Required[/yellow]")
        self.console.print(f"\n{prompt}", markup=False, highlight=False)
        self.console.print(f"\nOptions: {', '.join(options)}", markup=False, highlight=False)
        self.console.print(
            f"[dim]Timeout in {timeout}s, defaults to: {escape(str(default))}[/dim]",
            highlight=False,
        )
        self.console.print()

        validator = Validator.from_callable(
            lambda value: value in options,
            error_message="Choose one of the displayed options.",
            move_cursor_to_end=True,
        )
        return await PromptSession(
            output=create_output(stdout=self.console.file),
        ).prompt_async(
            "Your choice: ", validator=validator, validate_while_typing=False,
            handle_sigint=False, set_exception_handler=False,
        )
