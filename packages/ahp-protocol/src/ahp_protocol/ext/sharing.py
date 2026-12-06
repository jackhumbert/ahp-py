"""Session sharing: who besides its owner may see or drive a session.

This is an ahp-py extension; the AHP spec has no ownership or sharing concept
(see ``research/ahp-session-sharing.md``), so it lives in the ``ahp-py/``
namespace and a stock peer never meets it. Two methods carry it:

* :data:`SHARE_SESSION_METHOD` -- the owner grants a principal or a group a
  :data:`SHARE_LEVELS` level on a session, or revokes with a ``null`` level.
* :data:`SESSION_GRANTS_METHOD` -- the owner lists the session's grants.

The session is named by the ``channel`` param, like every session-scoped
request, so a gateway routes both to the node that owns it with no special case.
A host that supports sharing advertises it as ``_meta[SESSION_SHARING_CAPABILITY]
= True`` in its initialize result; a host that does not answers both methods
``method_not_found``.

Everything here is pure and stdlib-only. The ``parse_*`` helpers raise
:func:`ahp_protocol.errors.invalid_params` for a malformed request, which is the
error a host sends back unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, TypedDict

from ahp_protocol.errors import invalid_params

__all__ = [
    "GRANTEE_KINDS",
    "SESSION_GRANTS_METHOD",
    "SESSION_SHARING_CAPABILITY",
    "SHARE_LEVELS",
    "SHARE_SESSION_METHOD",
    "Grant",
    "GranteeParams",
    "SessionGrantsParams",
    "SessionGrantsResult",
    "ShareSessionParams",
    "grant_to_wire",
    "parse_grants",
    "parse_session_grants",
    "parse_share_session",
]

#: Key in the host's ``InitializeResult._meta``; the value is ``True``.
SESSION_SHARING_CAPABILITY: Final = "ahp-py/sessionSharing"
#: Owner-only: grant or revoke one grantee's access to a session.
SHARE_SESSION_METHOD: Final = "ahp-py/shareSession"
#: Owner-only: list a session's grants.
SESSION_GRANTS_METHOD: Final = "ahp-py/sessionGrants"
#: What a grantee is: one principal, or every member of a group.
GRANTEE_KINDS: Final = ("principal", "group")
#: ``view`` reads; ``drive`` also prompts, steers and answers.
SHARE_LEVELS: Final = ("view", "drive")


class GranteeParams(TypedDict):
    kind: Literal["principal", "group"]
    id: str


class ShareSessionParams(TypedDict):
    channel: str
    grantee: GranteeParams
    #: ``None`` (JSON ``null``) revokes.
    level: Literal["view", "drive"] | None


class SessionGrantsParams(TypedDict):
    channel: str


class Grant(TypedDict):
    grantee: GranteeParams
    level: Literal["view", "drive"]


class SessionGrantsResult(TypedDict):
    grants: list[Grant]


@dataclass(frozen=True)
class ParsedShare:
    channel: str
    kind: Literal["principal", "group"]
    grantee_id: str
    level: Literal["view", "drive"] | None


def _channel(params: Mapping[str, Any]) -> str:
    channel = params.get("channel")
    if not isinstance(channel, str) or not channel:
        raise invalid_params("channel is required")
    return channel


def _grantee(value: Any) -> GranteeParams:
    if not isinstance(value, Mapping):
        raise invalid_params("grantee must be an object")
    kind = value.get("kind")
    if kind not in GRANTEE_KINDS:
        raise invalid_params(f"grantee.kind must be one of {', '.join(GRANTEE_KINDS)}")
    ident = value.get("id")
    if not isinstance(ident, str) or not ident:
        raise invalid_params("grantee.id must be a non-empty string")
    return {"kind": kind, "id": ident}


def parse_share_session(params: Mapping[str, Any]) -> ParsedShare:
    """Validate ``ahp-py/shareSession`` params. ``level`` must be present (``null`` revokes)."""
    channel = _channel(params)
    grantee = _grantee(params.get("grantee"))
    if "level" not in params:
        raise invalid_params("level is required (null revokes)")
    level = params["level"]
    if level is not None and level not in SHARE_LEVELS:
        raise invalid_params(f"level must be one of {', '.join(SHARE_LEVELS)} or null")
    return ParsedShare(channel, grantee["kind"], grantee["id"], level)


def parse_session_grants(params: Mapping[str, Any]) -> str:
    """Validate ``ahp-py/sessionGrants`` params; returns the session channel."""
    return _channel(params)


def grant_to_wire(kind: str, grantee_id: str, level: str) -> Grant:
    return {"grantee": {"kind": kind, "id": grantee_id}, "level": level}  # type: ignore[typeddict-item]


def parse_grants(result: Mapping[str, Any]) -> list[Grant]:
    """Read ``ahp-py/sessionGrants``'s result, raising ``invalid_params`` on a bad one."""
    grants = result.get("grants")
    if not isinstance(grants, Sequence) or isinstance(grants, str):
        raise invalid_params("grants must be an array")
    out: list[Grant] = []
    for entry in grants:
        if not isinstance(entry, Mapping):
            raise invalid_params("each grant must be an object")
        level = entry.get("level")
        if level not in SHARE_LEVELS:
            raise invalid_params(f"level must be one of {', '.join(SHARE_LEVELS)}")
        out.append({"grantee": _grantee(entry.get("grantee")), "level": level})
    return out
