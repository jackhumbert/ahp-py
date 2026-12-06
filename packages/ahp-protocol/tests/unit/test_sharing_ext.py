"""The session-sharing extension: names, param validation and result parsing."""

from __future__ import annotations

from typing import Any

import pytest

from ahp_protocol.errors import AhpError
from ahp_protocol.ext.sharing import (
    SESSION_GRANTS_METHOD,
    SESSION_SHARING_CAPABILITY,
    SHARE_SESSION_METHOD,
    grant_to_wire,
    parse_grants,
    parse_session_grants,
    parse_share_session,
)

CH = "session:/s1"
GRANTEE = {"kind": "principal", "id": "bob"}


def test_names() -> None:
    assert SHARE_SESSION_METHOD == "ahp-py/shareSession"
    assert SESSION_GRANTS_METHOD == "ahp-py/sessionGrants"
    assert SESSION_SHARING_CAPABILITY == "ahp-py/sessionSharing"


@pytest.mark.parametrize("level", ["view", "drive", None])
def test_share_ok(level: str | None) -> None:
    parsed = parse_share_session({"channel": CH, "grantee": GRANTEE, "level": level})
    assert (parsed.channel, parsed.kind, parsed.grantee_id, parsed.level) == (
        CH,
        "principal",
        "bob",
        level,
    )


@pytest.mark.parametrize(
    "params",
    [
        {"grantee": GRANTEE, "level": "view"},
        {"channel": 1, "grantee": GRANTEE, "level": "view"},
        {"channel": CH, "level": "view"},
        {"channel": CH, "grantee": "bob", "level": "view"},
        {"channel": CH, "grantee": {"kind": "team", "id": "x"}, "level": "view"},
        {"channel": CH, "grantee": {"kind": "group", "id": ""}, "level": "view"},
        {"channel": CH, "grantee": GRANTEE},
        {"channel": CH, "grantee": GRANTEE, "level": "owner"},
    ],
)
def test_share_invalid(params: dict[str, Any]) -> None:
    with pytest.raises(AhpError) as err:
        parse_share_session(params)
    assert err.value.code == -32602


def test_session_grants_params() -> None:
    assert parse_session_grants({"channel": CH}) == CH
    with pytest.raises(AhpError):
        parse_session_grants({})


def test_grants_result() -> None:
    wire = grant_to_wire("group", "eng", "drive")
    assert parse_grants({"grants": [wire]}) == [wire]
    with pytest.raises(AhpError):
        parse_grants({"grants": "x"})
    with pytest.raises(AhpError):
        parse_grants({"grants": [{"grantee": GRANTEE, "level": "owner"}]})
