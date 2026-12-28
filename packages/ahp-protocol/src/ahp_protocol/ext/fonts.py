"""Fonts a host offers its clients for displaying the text it serves.

This is an ahp-py extension ahead of the spec. A host that serves text in a
script its clients have no font for (a constructed language's logograms, an
icon set, a companion symbol font) declares the font file in
``InitializeResult._meta`` under :data:`FONTS_META_KEY`; a client that knows
the key downloads the file through ``resourceRead``, registers it for display
and applies it to the codepoint ranges the declaration names. A stock client
ignores the key, per the ``InitializeResult._meta`` rules
(see ``ahp_protocol.ext.client_meta``).

A declaration is a *display offer*, never a rendering instruction for chat
text: a client applies a declared font only to the ranges it names, so a
malicious or broken font cannot restyle ordinary text.

Everything here is pure and stdlib-only. Nothing raises on peer data in the
reading direction (:func:`fonts_of`); the raising parser :func:`parse_range`
is for the authoring direction, where a host turns its own bad config into an
error of its own.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Final, NotRequired, TypedDict

__all__ = [
    "FONTS_META_KEY",
    "FONT_CONTENT_TYPES",
    "MAX_FONT_BYTES",
    "MAX_TOTAL_FONT_BYTES",
    "FontDeclaration",
    "check_declaration",
    "declaration",
    "fonts_of",
    "parse_range",
    "parse_ranges",
    "range_covers",
    "range_of",
]

#: Key in ``InitializeResult._meta``. The value is a list of
#: :data:`FontDeclaration`s; a client that renders one downloads the file at
#: ``uri``.
FONTS_META_KEY: Final = "ahp-py/fonts"

#: ``FontDeclaration.contentType`` values a client may expect. CoreText can
#: register all three; everything else (woff2 among them) is deliberately
#: absent. The host derives the type from the file's extension.
FONT_CONTENT_TYPES: Final = {
    ".otf": "font/otf",
    ".ttf": "font/ttf",
    ".ttc": "font/collection",
}

#: Largest font file a host should declare and a client should still fetch.
#: A font is untrusted input to the client's font parser; the caps bound the
#: download while leaving the known community scripts (a few megabytes each)
#: comfortable room.
MAX_FONT_BYTES: Final = 4 * 1024 * 1024
MAX_TOTAL_FONT_BYTES: Final = 16 * 1024 * 1024


class FontDeclaration(TypedDict):
    family: str
    uri: str
    contentType: str
    size: int
    sha256: NotRequired[str]
    ranges: NotRequired[list[str]]


def declaration(
    *,
    family: str,
    uri: str,
    content_type: str,
    size: int,
    sha256: str | None = None,
    ranges: Iterable[str] | None = None,
) -> dict[str, Any]:
    """One :data:`FontDeclaration`, omitting the optional keys when absent."""
    out: dict[str, Any] = {
        "family": family,
        "uri": uri,
        "contentType": content_type,
        "size": size,
    }
    if sha256:
        out["sha256"] = sha256
    if ranges:
        out["ranges"] = [range_of(value) for value in ranges]
    return out


_HEX: Final = re.compile(r"[0-9a-f]{64}")
_RANGE: Final = re.compile(r"U\+[0-9A-Fa-f]{4,6}(-U\+[0-9A-Fa-f]{4,6})?")


def range_of(value: str) -> str:
    """One ``ranges`` entry normalised to upper case: ``u+f1900`` -> ``U+F1900``."""
    parse_range(value)
    return value.strip().upper()


def parse_range(value: Any) -> tuple[int, int]:
    """``"U+F1900-U+F19BF"`` -> ``(0xF1900, 0xF19BF)``; a single ``"U+231A"`` -> one point.

    Any letter case is accepted and normalised away (``u+f1900``, ``U+f19bf``).
    """
    if not isinstance(value, str):
        raise ValueError(f"range {value!r} must look like 'U+F1900-U+F19BF' or 'U+231A'")
    text = value.strip().upper()
    if not (hit := _RANGE.fullmatch(text)):
        raise ValueError(f"range {value!r} must look like 'U+F1900-U+F19BF' or 'U+231A'")
    first, _, last = hit.group(0).partition("-U+")
    start = int(first.removeprefix("U+"), 16)
    end = int(last.removeprefix("U+"), 16) if last else start
    if end < start:
        raise ValueError(f"range {value!r} ends before it starts")
    return start, end


def parse_ranges(values: Any) -> tuple[tuple[int, int], ...]:
    """A ``ranges`` list as (start, end) pairs, in the given order. Absent -> empty."""
    if values is None:
        return ()
    if not isinstance(values, list) or any(not isinstance(each, str) for each in values):
        raise ValueError("ranges must be a list of strings like 'U+F1900-U+F19BF'")
    return tuple(parse_range(each) for each in values)


def range_covers(ranges: Iterable[tuple[int, int]], codepoint: int) -> bool:
    """Whether any range covers the codepoint, in the order given."""
    return any(start <= codepoint <= end for start, end in ranges)


def check_declaration(value: Any) -> list[str]:
    """Every problem with *value* as a :data:`FontDeclaration`; empty means good.

    The authoring-side check: a host config turns a non-empty result into its
    own error. Reading-side code should use :func:`fonts_of`, which never
    raises and simply skips what it cannot trust.
    """
    errors: list[str] = []
    if not isinstance(value, Mapping):
        return ["a font declaration must be a table"]
    for field in ("family", "uri"):
        if not isinstance(value.get(field), str) or not value.get(field):
            errors.append(f"{field} must be a non-empty string")
    if value.get("contentType") not in FONT_CONTENT_TYPES.values():
        expected = ", ".join(sorted(FONT_CONTENT_TYPES.values()))
        errors.append(f"contentType must be one of {expected}")
    size = value.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        errors.append("size must be a positive number of bytes")
    elif size > MAX_FONT_BYTES:
        errors.append(f"size exceeds {MAX_FONT_BYTES} bytes")
    sha = value.get("sha256")
    if "sha256" in value and (not isinstance(sha, str) or not _HEX.fullmatch(sha)):
        errors.append("sha256 must be 64 lowercase hex digits")
    try:
        parse_ranges(value.get("ranges"))
    except ValueError as exc:
        errors.append(f"ranges: {exc}")
    return errors


def fonts_of(meta: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The declarations in an ``InitializeResult._meta``, skipping whatever
    fails :func:`check_declaration`. A client's reading face: never raises,
    never returns junk."""
    if not isinstance(meta, Mapping):
        return []
    value: Any = meta.get(FONTS_META_KEY)
    if not isinstance(value, list):
        return []
    return [entry for entry in value if not check_declaration(entry)]
