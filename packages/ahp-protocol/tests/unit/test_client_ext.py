"""The client extension relay: names, the advertisement and param validation."""

from __future__ import annotations

import pytest

from ahp_protocol.errors import AhpError
from ahp_protocol.ext.client_ext import (
    CLIENT_EXTENSION_METHOD,
    CLIENT_EXTENSIONS_CAPABILITY,
    advertise,
    longest_match,
    matches,
    parse_client_extension,
    prefixes_of,
    request_params,
)


def test_names() -> None:
    assert CLIENT_EXTENSION_METHOD == "ahp-py/clientExtension"
    assert CLIENT_EXTENSIONS_CAPABILITY == "ahp-py/clientExtensions"


def test_advertise_round_trips_through_prefixes_of() -> None:
    meta = {"_meta": {CLIENT_EXTENSIONS_CAPABILITY: advertise(["_acme/", "_acme/", "_x/"])}}
    assert prefixes_of(meta) == ("_acme/", "_x/")


@pytest.mark.parametrize("bad", ["acme/", "", "_"])
def test_advertise_refuses_a_prefix_outside_the_extension_namespace(bad: str) -> None:
    with pytest.raises(ValueError, match="must start with"):
        advertise([bad])


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"_meta": "x"},
        {"_meta": {CLIENT_EXTENSIONS_CAPABILITY: True}},
        {"_meta": {CLIENT_EXTENSIONS_CAPABILITY: {"prefixes": "_acme/"}}},
    ],
)
def test_prefixes_of_reads_nothing_from_a_malformed_advertisement(
    params: dict[str, object],
) -> None:
    assert prefixes_of(params) == ()


def test_prefixes_of_drops_invalid_entries() -> None:
    value = {"prefixes": ["_ok/", "fs/", 3, "", "_"]}
    assert prefixes_of({"_meta": {CLIENT_EXTENSIONS_CAPABILITY: value}}) == ("_ok/",)


def test_matching_is_by_prefix_and_longest_wins() -> None:
    assert matches(["_a/"], "_a/b")
    assert not matches(["_a/"], "_ab")
    assert longest_match(["_a/", "_a/b"], "_a/b/c") == "_a/b"
    assert longest_match(["_a/"], "_z/c") is None


def test_request_params_name_the_session_twice() -> None:
    assert request_params("s:/1", "_a/x", {"k": 1}) == {
        "channel": "s:/1",
        "session": "s:/1",
        "method": "_a/x",
        "params": {"k": 1},
    }


def test_parse_client_extension_validates() -> None:
    assert parse_client_extension({"session": "s:/1", "method": "_a/x"})["params"] == {}
    for bad in (
        {"method": "_a/x"},
        {"session": "s:/1"},
        {"session": "s:/1", "method": "_a/x", "params": []},
    ):
        with pytest.raises(AhpError) as caught:
            parse_client_extension(bad)
        assert caught.value.code == -32602
