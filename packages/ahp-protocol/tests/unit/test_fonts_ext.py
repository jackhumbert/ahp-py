"""The fonts ``InitializeResult._meta`` extension, exactly."""

from __future__ import annotations

import pytest

from ahp_protocol.ext.fonts import (
    FONTS_META_KEY,
    check_declaration,
    declaration,
    fonts_of,
    parse_range,
    parse_ranges,
)

DECLARATION = declaration(
    family="nasin nanpa",
    uri="file:///fonts/nasin-nanpa.otf",
    content_type="font/otf",
    size=178796,
    sha256="a" * 64,
    ranges=["U+F1900-U+F19BF"],
)


def test_key_and_shape() -> None:
    assert FONTS_META_KEY == "ahp-py/fonts"
    assert DECLARATION == {
        "family": "nasin nanpa",
        "uri": "file:///fonts/nasin-nanpa.otf",
        "contentType": "font/otf",
        "size": 178796,
        "sha256": "a" * 64,
        "ranges": ["U+F1900-U+F19BF"],
    }


def test_optional_keys_are_omitted_when_absent() -> None:
    assert "sha256" not in declaration(family="f", uri="u", content_type="font/ttf", size=1)
    assert "ranges" not in declaration(family="f", uri="u", content_type="font/ttf", size=1)


def test_ranges_parse() -> None:
    assert parse_range("U+F1900-U+F19BF") == (0xF1900, 0xF19BF)
    assert parse_range("u+f1900") == (0xF1900, 0xF1900)
    assert parse_ranges(["U+F1900-U+F19BF", "U+231A"]) == ((0xF1900, 0xF19BF), (0x231A, 0x231A))
    assert parse_ranges(None) == ()


@pytest.mark.parametrize(
    "value",
    ["U+F1", "x-F1900", "U+F19BF-U+F1900", "U+F1900-", "", None, 5, "U+F1900 U+F19BF"],
)
def test_malformed_ranges_raise(value: object) -> None:
    with pytest.raises(ValueError, match="range"):
        parse_range(value)


def test_check_declaration_reports_each_problem() -> None:
    errors = check_declaration(
        {
            "family": "",
            "uri": "u",
            "contentType": "font/woff2",
            "size": -1,
            "sha256": "zz",
            "ranges": ["nope"],
        }
    )
    assert any("family" in e for e in errors)
    assert any("contentType" in e for e in errors)
    assert any("size" in e for e in errors)
    assert any("sha256" in e for e in errors)
    assert any("ranges" in e for e in errors)
    assert check_declaration(DECLARATION) == []
    assert check_declaration("nope") == ["a font declaration must be a table"]


def test_fonts_of_skips_what_it_cannot_trust() -> None:
    meta = {FONTS_META_KEY: [DECLARATION, {"family": "broken"}, "junk", 7]}
    assert fonts_of(meta) == [DECLARATION]
    assert fonts_of(None) == []
    assert fonts_of({FONTS_META_KEY: "x"}) == []
    assert fonts_of({"other": 1}) == []
