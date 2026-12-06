"""`gateway_principal`: headers are evidence only on a connection holding the token."""

from __future__ import annotations

from urllib.parse import quote

from ahp_host.core.policies import gateway_principal
from ahp_host.core.policy import ConnectionInfo
from ahp_host.ws.server import _bearer_of

TOKEN = "node-secret"


def _info(token: str | None, headers: dict[str, str] | None) -> ConnectionInfo:
    return ConnectionInfo(client_id="c", peer="gw", token=token, headers=headers)


def _encode(subject: str, groups: list[str]) -> dict[str, str]:
    # Duplicates ahp_gateway.ws.principal_headers: host tests import nothing from the gateway.
    headers = {"x-ahp-principal": quote(subject, safe="")}
    if groups:
        headers["x-ahp-groups"] = ",".join(sorted(quote(g, safe="") for g in groups))
    return headers


def test_the_right_token_is_trusted() -> None:
    gp = gateway_principal(TOKEN)
    info = _info(TOKEN, _encode("Alice", ["eng", "ops"]))
    assert gp.principal_of(info) == "Alice"
    assert gp.groups_of(info) == frozenset({"eng", "ops"})


def test_wrong_missing_or_absent_token_is_never_trusted() -> None:
    gp = gateway_principal(TOKEN)
    headers = _encode("alice", ["eng"])
    for token in ("wrong", None, ""):
        info = _info(token, headers)
        assert gp.principal_of(info) is None
        assert gp.groups_of(info) == frozenset()


def test_no_headers_or_no_groups() -> None:
    gp = gateway_principal(TOKEN)
    assert gp.principal_of(_info(TOKEN, None)) is None
    assert gp.groups_of(_info(TOKEN, _encode("alice", []))) == frozenset()


def test_decoding_round_trips_awkward_values() -> None:
    gp = gateway_principal(TOKEN)
    subject = "a,b cé\r\nx"
    groups = ["g,1", "team a", "über", "l\r\nf"]
    info = _info(TOKEN, _encode(subject, groups))
    assert gp.principal_of(info) == subject
    assert gp.groups_of(info) == frozenset(groups)


def test_custom_header_names() -> None:
    gp = gateway_principal(TOKEN, subject_header="X-Who", groups_header="X-Grp")
    info = _info(TOKEN, {"x-who": "bob", "x-grp": "a,b"})
    assert gp.principal_of(info) == "bob"
    assert gp.groups_of(info) == frozenset({"a", "b"})


def test_bearer_header_is_extracted() -> None:
    assert _bearer_of({"authorization": "Bearer abc"}) == "abc"
    assert _bearer_of({"Authorization": "bearer abc"}) == "abc"
    assert _bearer_of({"authorization": "Basic abc"}) is None
    assert _bearer_of(None) is None
