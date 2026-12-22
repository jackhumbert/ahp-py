"""Attached annotations as plain text, for the adapters that give them to a model.

`MessageAnnotationsAttachment` names annotations on a session's annotations
channel; the host resolves them (`UserMessage.attached_annotations`) and an
adapter hands the agent text. One renderer keeps what every agent is told the
same: per annotation the file, the range if any (lines counted from one, as
people read them), whether it is resolved, and every entry's text, oldest
first.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any, Final

from ahp_host.provider.base import AttachedAnnotations

__all__ = ["LIMIT", "render_annotations"]

log = logging.getLogger(__name__)

#: Characters of annotation text handed over for one attachment, like a pasted
#: text attachment.
LIMIT: Final = 200_000


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping) and isinstance(value.get("markdown"), str):
        return str(value["markdown"])
    return ""


def _position(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, Mapping):
        return None
    line, character = value.get("line"), value.get("character")
    if not isinstance(line, int) or isinstance(line, bool):
        return None
    if not isinstance(character, int) or isinstance(character, bool):
        return None
    # The protocol counts from zero; people read lines and columns from one.
    return line + 1, character + 1


def _range(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    start, end = _position(value.get("start")), _position(value.get("end"))
    if start is None or end is None:
        return ""
    if start[0] == end[0]:
        return f"line {start[0]}, columns {start[1]}-{end[1]}"
    return f"line {start[0]} column {start[1]} to line {end[0]} column {end[1]}"


def _annotation(
    index: int, annotation: Mapping[str, Any], display: Callable[[str], str | None] | None
) -> str:
    resource = annotation.get("resource")
    shown = (display(resource) if display is not None and isinstance(resource, str) else None) or (
        resource if isinstance(resource, str) else "an unknown file"
    )
    place = _range(annotation.get("range"))
    state = "resolved" if annotation.get("resolved") is True else "open"
    ident = annotation.get("id")
    head = f"Annotation {index}"
    if isinstance(ident, str):
        head += f" (id {ident})"
    parts = [shown, place if place else "whole file", state]
    lines = [f"{head}: " + ", ".join(parts)]
    entries = annotation.get("entries")
    for entry in entries if isinstance(entries, list) else []:
        body = _text(entry.get("text")) if isinstance(entry, Mapping) else ""
        if body:
            lines.append("- " + body.replace("\n", "\n  "))
    return "\n".join(lines)


def render_annotations(
    attached: AttachedAnnotations,
    *,
    display: Callable[[str], str | None] | None = None,
    limit: int = LIMIT,
) -> str:
    """The attachment as text.

    *display* turns a file URI into what the agent can open (a local path), or
    ``None`` to keep the URI. Past *limit* characters the rest is left out and
    the text says how much, and the host logs it.
    """
    label = attached.label or "annotations"
    if not attached.available:
        return f"[Attached annotations {label}: they were not available]"
    head = f"[Attached annotations {label}:]"
    lines: list[str] = []
    if not attached.annotations:
        lines.append("No annotations were attached.")
    used = 0
    total = len(attached.annotations)
    for number, annotation in enumerate(attached.annotations, 1):
        block = _annotation(number, annotation, display)
        if used + len(block) > limit:
            room = max(limit - used, 0)
            if room:
                lines.append(block[:room])
            after = total - number
            log.info("annotations %s cut at %d characters", attached.resource, limit)
            lines.append(
                f"[Text limit of {limit} characters reached: annotation {number} "
                f"{'was cut here' if room else 'and the ones after it were left out'}"
                f"{f'; {after} more left out' if room and after else ''}]"
            )
            break
        lines.append(block)
        used += len(block)
    if attached.missing:
        lines.append("Not found (since removed): " + ", ".join(attached.missing))
    return head + "\n" + "\n\n".join(lines)
