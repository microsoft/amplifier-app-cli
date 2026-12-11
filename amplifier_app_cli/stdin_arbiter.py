"""Coordinates exclusive stdin access between approval prompts and the
mid-turn steering reader. Approval is the priority owner: while an approval is
in flight, the steering reader suspends entirely.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager


class StdinArbiter:
    def __init__(self) -> None:
        self._approval_depth = 0
        self._lock = asyncio.Lock()
        self._owner = None
        self._readers = set()

    @property
    def approval_active(self) -> bool:
        return self._approval_depth > 0

    def track_steering(self, task: asyncio.Task) -> None:
        """Register before the newly created input task gets a chance to run."""
        self._readers.add(task)
        task.add_done_callback(self._readers.discard)
        if self.approval_active:
            task.cancel()

    def begin_approval(self) -> None:
        self._approval_depth += 1
        for task in tuple(self._readers):
            if not task.done():
                task.cancel()

    def end_approval(self) -> None:
        self._approval_depth = max(0, self._approval_depth - 1)

    @asynccontextmanager
    async def claim(self):
        """Serialize terminal prompts and await the actual steering-reader exit.

        Same-task nesting lets MCP's form/confirmation scope share the ordinary
        approval implementation without releasing ownership between prompts.
        This object coordinates input only; it carries no permission decisions.
        """
        task = asyncio.current_task()
        if self._owner is task:
            yield
            return
        async with self._lock:
            self._owner = task
            self.begin_approval()
            try:
                readers = tuple(self._readers)
                if readers:
                    await asyncio.gather(*readers, return_exceptions=True)
                yield
            finally:
                self.end_approval()
                self._owner = None
