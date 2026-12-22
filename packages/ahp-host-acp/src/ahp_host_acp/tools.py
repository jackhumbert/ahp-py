"""How an ACP tool call reads in a client's tool row.

ACP names no tools: a call has a free-text `title`, a `kind` from a small
fixed set (`read`, `edit`, `delete`, `move`, `search`, `execute`, `think`,
`fetch`, `switch_mode`, `other`), optional `locations`, and the agent's own
`rawInput`. The kind picks the row's name and verb; the rest fills in what it
acted on.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

_DISPLAY: Final[Mapping[str, str]] = {
    "read": "Read",
    "edit": "Edit",
    "delete": "Delete",
    "move": "Move",
    "search": "Search",
    "execute": "Run command",
    "think": "Think",
    "fetch": "Fetch",
    "switch_mode": "Switch mode",
}

#: The most base64 text one image in a tool result may be (2 MiB, about 1.5 MiB
#: of image). A result is kept in the chat's state and sent to every client, and
#: a WebSocket message tops out at 16 MiB, so a few full-size renders would not fit.
MAX_RESULT_IMAGE: Final = 2 * 1024 * 1024

_PAST: Final[Mapping[str, str]] = {
    "read": "Read",
    "edit": "Edited",
    "delete": "Deleted",
    "move": "Moved",
    "search": "Searched",
    "fetch": "Fetched",
    "think": "Thought",
    "switch_mode": "Switched mode",
}


def _guess_kind(raw_input: Any) -> str:
    """A kind for an agent that sends none (goose), from the shape of its input.

    Only the unambiguous shapes: a `command` is a shell call; a `path` with
    `content` writes a file. Anything else stays `other`.
    """
    if not isinstance(raw_input, Mapping):
        return "other"
    if isinstance(raw_input.get("command"), str):
        return "execute"
    if isinstance(raw_input.get("path"), str) and "content" in raw_input:
        return "edit"
    return "other"


def _short(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class ToolCall:
    """One call as the agent has described it so far; updates merge in."""

    call_id: str
    title: str = ""
    kind: str = "other"
    raw_input: Any = None
    #: The agent's `rawOutput`, as last sent (an update that omits it keeps it).
    raw_output: Any = None
    locations: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    content: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    status: str = "pending"
    #: Text the host adds to the result, before the agent's own content (a
    #: policy's reason for refusing the call); never replaced by an update.
    notice: str | None = None
    #: The agent's `_meta` on the call, key by key as its updates sent it (a later value wins).
    meta: dict[str, Any] = field(default_factory=dict)

    def merge(self, update: Mapping[str, Any]) -> None:
        """Fold in a `tool_call` or `tool_call_update`: absent fields keep their value."""
        if isinstance(title := update.get("title"), str) and title:
            self.title = title
        if isinstance(kind := update.get("kind"), str) and kind:
            self.kind = kind
        if "rawInput" in update and update["rawInput"] is not None:
            self.raw_input = update["rawInput"]
        if "rawOutput" in update and update["rawOutput"] is not None:
            self.raw_output = update["rawOutput"]
        if isinstance(locations := update.get("locations"), list):
            self.locations = [loc for loc in locations if isinstance(loc, Mapping)]
        if isinstance(content := update.get("content"), list):
            self.content = [item for item in content if isinstance(item, Mapping)]
        if isinstance(status := update.get("status"), str) and status:
            self.status = status
        if isinstance(meta := update.get("_meta"), Mapping):
            self.meta.update({str(key): value for key, value in meta.items()})
        if self.kind == "other":
            self.kind = _guess_kind(self.raw_input)

    def as_update(self) -> dict[str, Any]:
        """The call as merged so far, shaped as a `tool_call` update, with the kind
        guessed when the agent sent none: what the policy and the relay check judge,
        so a sparse permission request is judged on everything the agent said."""
        update: dict[str, Any] = {
            "toolCallId": self.call_id,
            "title": self.title,
            "kind": self.kind,
            "status": self.status,
            "locations": list(self.locations),
            "content": list(self.content),
        }
        if self.raw_input is not None:
            update["rawInput"] = self.raw_input
        return update

    @property
    def result_metadata(self) -> Mapping[str, Any] | None:
        """`ToolCallResult.resultMetadata`: the `_meta` of an MCP result in the raw output.

        Only when `rawOutput` is shaped like an MCP `CallToolResult` (it has `content`,
        `structuredContent` or `isError`) and its `_meta` is an object: ACP leaves
        `rawOutput` to the agent, so an object that merely has a `_meta` key is the agent's
        own data, not a tool result's metadata.
        """
        raw = self.raw_output
        if not isinstance(raw, Mapping):
            return None
        if not any(key in raw for key in ("content", "structuredContent", "isError")):
            return None
        meta = raw.get("_meta")
        return meta if isinstance(meta, Mapping) else None

    @property
    def finished(self) -> bool:
        return self.status in ("completed", "failed")

    @property
    def name(self) -> str:
        return self.kind or "other"

    @property
    def display_name(self) -> str:
        return _DISPLAY.get(self.kind) or _short(self.title or "Tool", 60)

    def _input(self, key: str) -> str | None:
        if isinstance(self.raw_input, Mapping):
            value = self.raw_input.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return None

    def _target(self) -> str:
        """What the call acts on: a file's name, a command, else the title."""
        for location in self.locations:
            path = location.get("path")
            if isinstance(path, str) and path:
                return os.path.basename(path) or path
        if path := self._input("path"):
            return os.path.basename(path) or path
        return _short(self._input("command") or self.title or self.kind, 80)

    def progress_line(self) -> str:
        """The line under a running call's name.

        Some agents put their own one-line purpose in the input (OpenClaw's
        `exec` has `title`: "Run echo hi"); that reads best. Otherwise the
        target, which for a shell command is the command itself.
        """
        return _short(self._input("description") or self._input("title") or self._target())

    def approval_line(self) -> str:
        """What the approval prompt says: for a shell command, the command itself,
        since that is what is being approved; otherwise the progress line."""
        command = self._input("command")
        if self.kind == "execute" and command:
            return _short(command, 200)
        return self.progress_line()

    def past_tense(self) -> str:
        if self.status == "failed":
            return f"Failed: {self.progress_line()}"
        if self.kind == "execute":
            command = self._input("command")
            return f"Ran `{_short(command, 80)}`" if command else f"Ran {self._target()}"
        verb = _PAST.get(self.kind)
        return f"{verb} {self._target()}" if verb else f"Done: {self.progress_line()}"


def text_of(
    content: Sequence[Mapping[str, Any]],
    *,
    shown: Collection[str] = (),
    terminals: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """ACP tool-call content as the host's tool result parts.

    `content` blocks carry their text. A `terminal` item becomes the entry of
    *terminals* (AHP's `ToolResultTerminalContent`, made by
    `ClientMethods.show`) for its `terminalId`, in the content's own order; an id
    with no entry (not one this session's agent made, or nothing to show it with)
    is left out.

    An `image` block becomes an `embeddedResource` part (AHP's
    `ToolResultEmbeddedResourceContent`: base64 `data` and a `contentType`),
    which is the one way a tool result shows a picture: clients render an
    embedded `image/*` inline and have no image syntax in a reply's markdown.
    The bytes ride in the session state and reach every client of the chat, so
    one above :data:`MAX_RESULT_IMAGE` is named in a line of text instead; an
    agent that makes large images should send a smaller preview.

    A `diff` becomes a unified-looking text summary, except for the paths in
    *shown*: those have a `fileEdit` item beside it (AHP 1.0.0's tool-result
    diff, before/after `ContentRef`s and +/- counts, made by the turn sink from
    the file itself), and a second, text-only copy of the same edit would only
    be noise. A diff whose file could not be settled (see
    :mod:`ahp_host_acp.changes`) keeps its summary, and so does a call still
    running, whose edit has not happened yet.
    """
    parts: list[dict[str, Any]] = []
    for item in content:
        kind = item.get("type")
        if kind == "content":
            block = item.get("content")
            if isinstance(block, Mapping) and block.get("type") == "text":
                parts.append({"type": "text", "text": str(block.get("text", ""))})
            elif isinstance(block, Mapping) and block.get("type") == "resource_link":
                parts.append({"type": "text", "text": str(block.get("uri", ""))})
            elif isinstance(block, Mapping) and block.get("type") == "image":
                data, mime = block.get("data"), block.get("mimeType")
                if not (isinstance(data, str) and data and isinstance(mime, str)):
                    continue
                if not mime.startswith("image/"):
                    continue
                if len(data) > MAX_RESULT_IMAGE:
                    size = len(data) * 3 // 4 // 1024
                    parts.append({"type": "text", "text": f"[{mime} image left out: {size} KiB]"})
                else:
                    parts.append({"type": "embeddedResource", "data": data, "contentType": mime})
        elif kind == "terminal":
            shown_terminal = (terminals or {}).get(str(item.get("terminalId")))
            if shown_terminal is not None:
                parts.append(dict(shown_terminal))
        elif kind == "diff":
            path = str(item.get("path", ""))
            if path in shown:
                continue
            new = str(item.get("newText", ""))
            old = item.get("oldText")
            header = f"--- {path}\n+++ {path}\n" if old is not None else f"+++ {path} (new)\n"
            parts.append({"type": "text", "text": header + new})
    return parts
