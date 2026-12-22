"""A host-run command's output, written to the AHP terminal that shows it.

ACP's `terminal/*` methods (:mod:`ahp_host_acp.client_methods`) keep a command's
output in a buffer the agent polls; a client of the host sees nothing of it. A
tool call that references the terminal (`{"type": "terminal", "terminalId"}` in its
content) gets an AHP terminal, and a `TerminalFeed` writes the command's output to
it: what the buffer holds when the feed starts, then what is read afterwards, in
order. The feed is attached in one synchronous step, so no byte is lost or
written twice at the join.

Publishing is never allowed to touch the agent. The reader only appends to a
bounded queue and never waits; a slow or failing publisher costs the feed's own
task time, nothing else. When the queue is full, the chunk is dropped and a line
in the terminal says that output was skipped, in the place it was skipped.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
from collections import deque
from dataclasses import dataclass
from typing import Any, Final, Protocol

from ahp_host.provider.base import ProviderTerminal

log = logging.getLogger("ahp_host_acp.terminals")

#: Chunks (each at most 64 KiB) waiting for the publisher before more are skipped.
QUEUE_LIMIT: Final = 64
#: Seconds the publisher gets to open a terminal before the call goes on without it.
OPEN_TIMEOUT: Final = 5.0
#: Seconds a feed gets to write what is left when the session closes.
CLOSE_GRACE: Final = 2.0
#: First line of a terminal whose output began before what the buffer still held.
DROPPED_LINE: Final = "[earlier output was dropped: the host keeps only the most recent output]\n"


def skipped_line(size: int) -> str:
    return f"\n[{size} bytes of output skipped: the host could not keep up]\n"


@dataclass
class _Skipped:
    """Output the queue had no room for: a gap in the stream."""

    size: int


class Process(Protocol):
    @property
    def returncode(self) -> int | None: ...

    async def wait(self) -> int: ...


class TerminalFeed:
    """Writes one command's output to a `ProviderTerminal`."""

    def __init__(
        self,
        terminal: ProviderTerminal,
        process: Process,
        *,
        buffered: bytes,
        dropped: bool,
        finished: bool,
    ) -> None:
        self.terminal = terminal
        self._process = process
        self._items: deque[bytes | _Skipped] = deque()
        self._wake = asyncio.Event()
        #: No more output will be added: the reader reached EOF or was stopped.
        self._closed = finished
        self._failed = False
        self._exited = False
        self._start = (buffered, dropped)
        self._task = asyncio.create_task(self._run())

    # -- the reader's side: synchronous, never waits -------------------------------

    def add(self, chunk: bytes) -> None:
        if self._failed or self._closed:
            return
        if len(self._items) >= QUEUE_LIMIT:
            if self._items and isinstance(self._items[-1], _Skipped):
                self._items[-1].size += len(chunk)
            else:
                self._items.append(_Skipped(len(chunk)))
        else:
            self._items.append(chunk)
        self._wake.set()

    def close(self) -> None:
        """The reader is done: finish when the queue is written."""
        self._closed = True
        self._wake.set()

    # -- the writer ------------------------------------------------------------------

    async def _run(self) -> None:
        try:
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            buffered, dropped = self._start
            if dropped:
                await self.terminal.write(DROPPED_LINE)
            if text := decoder.decode(buffered):
                await self.terminal.write(text)
            while True:
                while self._items:
                    item = self._items.popleft()
                    if isinstance(item, _Skipped):
                        # The decoder may hold half a character of what came before.
                        if text := decoder.decode(b"", final=True):
                            await self.terminal.write(text)
                        decoder.reset()
                        await self.terminal.write(skipped_line(item.size))
                    elif text := decoder.decode(item):
                        await self.terminal.write(text)
                if self._closed:
                    break
                self._wake.clear()
                if not self._items and not self._closed:
                    await self._wake.wait()
            if text := decoder.decode(b"", final=True):
                await self.terminal.write(text)
            await self._process.wait()
            await self._exit()
        except asyncio.CancelledError:
            raise
        except Exception:
            self._failed = True
            self._items.clear()
            log.exception("writing a command's output to its terminal failed")

    async def _exit(self) -> None:
        if self._exited:
            return
        self._exited = True
        code = self._process.returncode
        # A signal death has no exit code to report.
        await self.terminal.exited(code if code is not None and code >= 0 else None)

    async def aclose(self) -> None:
        """The session is closing: let the writer finish briefly, then mark the terminal exited."""
        self._closed = True
        self._wake.set()
        await asyncio.wait({self._task}, timeout=CLOSE_GRACE)
        if not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        try:
            await asyncio.wait_for(self._exit(), CLOSE_GRACE)
        except Exception:
            log.exception("marking a command's terminal exited failed")

    @property
    def exit_code(self) -> int | None:
        code = self._process.returncode
        return code if code is not None and code >= 0 else None

    @property
    def has_exited(self) -> bool:
        return self._process.returncode is not None

    def content(self, title: str) -> dict[str, Any]:
        """The tool result's `terminal` content (`ToolResultTerminalContent`)."""
        item: dict[str, Any] = {
            "type": "terminal",
            "resource": self.terminal.resource,
            "title": title,
            "isPty": False,
        }
        if self.has_exited and self.exit_code is not None:
            item["result"] = {"exitCode": self.exit_code}
        return item
