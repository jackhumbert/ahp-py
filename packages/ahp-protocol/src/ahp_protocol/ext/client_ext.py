"""Client extension relay: a host forwards an agent's extension request to a client.

An agent that speaks a vendor protocol (an ACP agent's ``_vendor/method`` requests, say)
sometimes needs something only a client can do or know. This is an ahp-py extension; the AHP
spec has no such request, so it lives in the ``ahp-py/`` namespace and a stock peer never meets
it. One server-to-client request carries it:

* :data:`CLIENT_EXTENSION_METHOD` -- params ``{channel, session, method, params}``: the
  session the agent runs in (``channel`` and ``session`` name the same URI, ``channel`` being
  the convention of every session-scoped request), the agent's own method name and its
  params. The client's result goes back to the agent unchanged; its error code and message
  too.

A client opts in when it initializes (or reconnects), by advertising the method prefixes it
answers in ``_meta``::

    {"_meta": {"ahp-py/clientExtensions": {"prefixes": ["_acme/"]}}}

Only a client that advertised a prefix matching the method is ever sent the request, and a
host with no such client answers the agent as if it had no handler. Prefixes are the agent's
extension namespace, so each starts with ``_``.

Everything here is pure and stdlib-only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final, TypedDict

from ahp_protocol.errors import invalid_params

__all__ = [
    "CLIENT_EXTENSIONS_CAPABILITY",
    "CLIENT_EXTENSION_METHOD",
    "ClientExtensionParams",
    "advertise",
    "longest_match",
    "matches",
    "parse_client_extension",
    "prefixes_of",
    "request_params",
]

#: Key in a client's ``initialize`` / ``reconnect`` ``_meta``; the value is ``{"prefixes": [...]}``.
CLIENT_EXTENSIONS_CAPABILITY: Final = "ahp-py/clientExtensions"
#: Host to client: answer one extension request of the session's agent.
CLIENT_EXTENSION_METHOD: Final = "ahp-py/clientExtension"


class ClientExtensionParams(TypedDict):
    channel: str
    session: str
    method: str
    params: dict[str, Any]


def _valid(prefix: object) -> bool:
    return isinstance(prefix, str) and prefix.startswith("_") and len(prefix) > 1


def advertise(prefixes: Iterable[str]) -> dict[str, Any]:
    """The ``_meta`` value a client sends to say which prefixes it answers."""
    chosen = list(dict.fromkeys(prefixes))
    for prefix in chosen:
        if not _valid(prefix):
            raise ValueError(f"extension prefix {prefix!r} must start with '_' and name something")
    return {"prefixes": chosen}


def prefixes_of(params: Mapping[str, Any]) -> tuple[str, ...]:
    """The prefixes a peer advertised in ``params["_meta"]``; nothing for anything malformed."""
    meta = params.get("_meta")
    value = meta.get(CLIENT_EXTENSIONS_CAPABILITY) if isinstance(meta, Mapping) else None
    listed = value.get("prefixes") if isinstance(value, Mapping) else None
    if not isinstance(listed, list):
        return ()
    return tuple(dict.fromkeys(p for p in listed if _valid(p)))


def matches(prefixes: Iterable[str], method: str) -> bool:
    """Whether *method* is under one of *prefixes*."""
    return any(method.startswith(prefix) for prefix in prefixes)


def longest_match(prefixes: Iterable[str], method: str) -> str | None:
    """The longest of *prefixes* that *method* starts with, if any."""
    found = [prefix for prefix in prefixes if method.startswith(prefix)]
    return max(found, key=len) if found else None


def request_params(session: str, method: str, params: Mapping[str, Any]) -> ClientExtensionParams:
    """The params of :data:`CLIENT_EXTENSION_METHOD` for one agent request."""
    return {"channel": session, "session": session, "method": method, "params": dict(params)}


def parse_client_extension(params: Mapping[str, Any]) -> ClientExtensionParams:
    """Validate :data:`CLIENT_EXTENSION_METHOD` params, raising ``invalid_params``."""
    session = params.get("session")
    method = params.get("method")
    inner = params.get("params", {})
    if not isinstance(session, str) or not session:
        raise invalid_params("session is required")
    if not isinstance(method, str) or not method:
        raise invalid_params("method is required")
    if not isinstance(inner, Mapping):
        raise invalid_params("params must be an object")
    return {"channel": session, "session": session, "method": method, "params": dict(inner)}
