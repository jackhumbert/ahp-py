"""Serve a :class:`~ahp_host.core.host.Host` over WebSocket.

Security posture, following the VS Code reference host's local endpoint:

* **loopback by default**, and binding anywhere else is a hard error unless the
  caller passes ``allow_remote=True`` -- an explicit acknowledgement that AHP
  defines no authentication and that a session is arbitrary code execution
  against a workspace;
* an optional **bearer connection token** on the upgrade, supplied as ``?tkn=``,
  rejected with **HTTP 403** exactly as VS Code does.

There is deliberately no module-level ``serve()`` convenience that binds a
socket without a :class:`~ahp_host.core.policy.Policy`.
"""

from __future__ import annotations

import ipaddress
import logging
import math
import re
import secrets
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any, Final
from urllib.parse import parse_qs, urlparse

from ahp_host.core.host import Host
from ahp_host.ws.transport import WebSocketTransport

__all__ = [
    "DEFAULT_MAX_SIZE",
    "DEFAULT_PING_INTERVAL",
    "WebSocketServer",
    "bearer_token_validator",
    "is_loopback",
    "serve_websocket",
]

_log = logging.getLogger(__name__)

#: websockets' own `serve()` default for `ping_interval`, in seconds. Passing it
#: changes nothing; it is named here so the option has a visible default.
DEFAULT_PING_INTERVAL: Final = 20.0
#: 16 MiB per incoming message, not websockets' own 1 MiB: a message carries its
#: attachments inline (`embeddedResource`, base64), so one photograph is several
#: MiB, and over the limit websockets closes the connection (1009) rather than
#: refusing the message. The same figure as ahp-client's `max_size`.
DEFAULT_MAX_SIZE: Final = 16 * 2**20


def is_loopback(bind: str) -> bool:
    """Whether `bind` names only the local machine.

    The flow CLI and this server used to disagree: the server's fixed set of
    three spellings lacked 127.0.0.2, so an address the CLI accepted as loopback
    was refused here (plan M13 item 0). One function now answers for both, and
    it asks the standard library rather than listing spellings: all of
    127.0.0.0/8 and ``::1`` are loopback. ``0.0.0.0`` and ``::`` are not -- they
    mean every interface -- and a hostname other than ``localhost`` is not
    resolved, so it is refused rather than guessed at.
    """
    if bind == "localhost":
        return True
    try:
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return False


def _token_of(path: str) -> str | None:
    """VS Code's `?tkn=` from the upgrade path."""
    return parse_qs(urlparse(path).query).get("tkn", [None])[0]


def _bearer_of(headers: Mapping[str, str] | None) -> str | None:
    """The token from an ``Authorization: Bearer <token>`` header, or ``None``."""
    for name, value in (headers or {}).items():
        if name.lower() != "authorization":
            continue
        parts = value.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1]
    return None


_TOKEN_IN_PATH: Final = re.compile(r"([?&]tkn=)[^&]*")
_REDACTED_TOKEN: Final = r"\1<redacted>"


def _safe_path(path: str) -> str:
    """The upgrade path with the connection token taken out, for logging.

    The token is a bearer credential carried in a query string, and the two
    places that logged the path logged it verbatim -- one of them at WARNING,
    which is on by default. Log files outlive the connection they describe:
    they get shipped to aggregators, tailed over a shoulder and pasted into bug
    reports. The wire log has redacted credentials since it existed; the
    server's own logging had not.

    Substituted rather than re-encoded, because the diagnostic value is in what
    is left: `tkn=<redacted>` and a path with no `tkn` at all are the two cases
    anyone reading a rejected handshake is trying to tell apart.
    """
    return _TOKEN_IN_PATH.sub(_REDACTED_TOKEN, path)


def _headers_of(request: Any) -> Mapping[str, str] | None:
    """The upgrade request's headers, lower-cased, or ``None``.

    Copied rather than aliased: the live object belongs to the websockets
    library and outlives nothing in particular. Lower-cased because HTTP header
    names are case-insensitive and an embedder should not have to remember that
    about somebody else's proxy.
    """
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    try:
        return {str(k).lower(): str(v) for k, v in headers.raw_items()}
    except AttributeError:
        try:
            return {str(k).lower(): str(v) for k, v in dict(headers).items()}
        except Exception:  # pragma: no cover - defensive against a shape change
            return None


def _same(a: str, b: str) -> bool:
    # Bytes, so a non-ASCII value cannot raise TypeError the way a str pair does.
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def bearer_token_validator(token: str) -> Callable[[str | None, Mapping[str, str]], bool]:
    """A `connection_token` callable admitting one token, by either route.

    Admits when the `?tkn=` value equals `token`, or when the `authorization`
    header is ``Bearer <token>`` (scheme matched case-insensitively, header name
    too). Anything else -- missing, wrong, another scheme, a bare ``Bearer`` --
    is refused, never raised.

    Both routes exist for the reason in :meth:`WebSocketServer._authorize`: a
    proxy logs `?tkn=` in the request URI, while a header is not logged by
    default. VS Code's own client can only send the query form.
    """
    if not isinstance(token, str) or not token:
        raise ValueError("token must be a non-empty string")

    def validate(supplied: str | None, headers: Mapping[str, str]) -> bool:
        if supplied is not None and _same(supplied, token):
            return True
        for name, value in headers.items():
            if name.lower() != "authorization":
                continue
            parts = value.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer" and _same(parts[1], token):
                return True
        return False

    return validate


class WebSocketServer:
    def __init__(
        self,
        host: Host,
        *,
        bind: str = "127.0.0.1",
        port: int = 0,
        connection_token: str | Callable[[str | None, Mapping[str, str]], bool] | None = None,
        allow_remote: bool = False,
        ping_interval: float | None = DEFAULT_PING_INTERVAL,
        max_size: int | None = DEFAULT_MAX_SIZE,
    ) -> None:
        if ping_interval is not None and (
            isinstance(ping_interval, bool)
            or not isinstance(ping_interval, (int, float))
            or not math.isfinite(ping_interval)
            or ping_interval <= 0
        ):
            raise ValueError("ping_interval must be a number > 0 or None")
        if max_size is not None and (
            isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 1
        ):
            raise ValueError("max_size must be an integer >= 1 or None")
        if not is_loopback(bind) and not allow_remote:
            raise ValueError(
                f"refusing to bind {bind!r}: AHP defines no authentication, and this "
                "library is single-trust-domain. Pass allow_remote=True only if you "
                "have read docs/research.md §8 and supplied a Policy that enforces "
                "your own access control."
            )
        self.host = host
        self.bind = bind
        self.port = port
        self.connection_token = connection_token
        #: Seconds between keepalive pings, or ``None`` for none (websockets' meaning).
        self.ping_interval = ping_interval
        #: Largest incoming message in bytes, or ``None`` for no limit.
        self.max_size = max_size
        #: The most recent handshake path, for diagnosing a refused client.
        #: Token-redacted -- see :func:`_safe_path`.
        self.last_handshake_path: str | None = None
        self._server: Any = None

    @property
    def bound_port(self) -> int:
        """The port actually bound, which differs from `port` when it was 0."""
        if self._server is None:
            raise RuntimeError("server is not running")
        sockets = getattr(self._server, "sockets", None) or []
        return int(sockets[0].getsockname()[1]) if sockets else self.port

    @property
    def url(self) -> str:
        """A full `ws://host:port/?tkn=...` URL.

        VS Code's own input parser accepts exactly this form and splits the
        token out into `connectionToken` itself (`tkn` is
        `connectionTokenQueryName` in `vs/base/common/network.ts`).
        """
        base = f"ws://{self.bind}:{self.bound_port}"
        # A validator has no single token to put in a URL, so the bare base is the
        # honest answer -- printing one peer's token would be worse than printing none.
        if not isinstance(self.connection_token, str):
            return base
        return f"{base}/?tkn={self.connection_token}"

    def _authorize(self, path: str, headers: Mapping[str, str] | None = None) -> bool:
        """Admit or refuse at the HANDSHAKE, before a socket exists.

        A validator is handed **both** the `?tkn=` value and the upgrade headers,
        because the query string is the wrong place for a credential and a host that
        can only read one is stuck with it. A query string is logged: a reverse proxy
        writes the full request URI to its access log, so `?tkn=` puts the secret in
        cleartext in a log file on every single connection. Measured on a real
        deployment -- 262 of 262 requests, token included. `Authorization: Bearer` is
        not logged by default, and a JWT does not belong in a URL at all.

        VS Code's own client can only send `?tkn=`, so both must keep working; a
        validator decides which it will accept.

        `connection_token` may be a **callable** as well as a string. A host with
        per-user tokens has more than one valid value, and the alternative is
        admitting every peer and refusing in `Policy.authorize_connection` -- which
        works, but leaves an unauthenticated peer holding an open socket and turns a
        403 at the upgrade into a connection that dies a moment later. A validator
        keeps the refusal where it belongs.

        The callable owns its own comparison, so it is the caller's job to use
        `secrets.compare_digest` (or a hash lookup) rather than `==`. Said here
        because a validator written the obvious way is timing-attackable and the
        string branch below is not.
        """
        if self.connection_token is None:
            return True
        supplied = _token_of(path)
        if callable(self.connection_token):
            return bool(self.connection_token(supplied, headers or {}))
        return supplied is not None and secrets.compare_digest(supplied, self.connection_token)

    def _accepted_token(self, path: str, headers: Mapping[str, str] | None) -> str | None:
        """The credential `_authorize` actually accepted, for `ConnectionInfo.token`.

        Either route admits, so either must reach it -- but a valid bearer
        beside a junk `?tkn=` is admitted on the bearer, and recording the
        query value would hand the policy a token nobody accepted. When both
        are valid the query one is recorded.
        """
        query, bearer = _token_of(path), _bearer_of(headers)
        if query is None or bearer is None:
            return query or bearer
        if self.connection_token is None:
            return query or bearer
        if callable(self.connection_token):
            if self.connection_token(query, {}):
                return query
            return bearer if self.connection_token(None, headers or {}) else query
        if secrets.compare_digest(query, self.connection_token):
            return query
        return bearer

    async def _handler(self, socket: Any) -> None:
        # Admission already happened in `_process_request`; by here the upgrade
        # has completed, so this only wires the transport up -- and forwards
        # what the handshake saw, which is the only chance the Policy gets to
        # see it.
        peer = str(getattr(socket, "remote_address", None) or "")
        request = getattr(socket, "request", None)
        headers = _headers_of(request)
        token = self._accepted_token(getattr(request, "path", "") or "", headers)
        await self.host.serve(
            WebSocketTransport(socket),
            peer=peer,
            headers=headers,
            token=token,
        )

    async def _process_request(self, connection: Any, request: Any) -> Any:
        """Reject a bad token during the upgrade, with 403 -- as VS Code does.

        `respond` lives on the *connection*, not the request. Getting that wrong
        raises inside the handshake, which websockets reports as a generic
        failure -- indistinguishable from a rejected token, and it aborts every
        connection including valid ones.
        """
        path = getattr(request, "path", "") or ""
        _log.debug("handshake path=%r", _safe_path(path))
        # Redacted here too: it is a public attribute, so anything an embedder
        # does with it -- print it, put it in a health endpoint -- is a second
        # copy of the credential in a place nobody was thinking about it.
        self.last_handshake_path = _safe_path(path)
        if self._authorize(path, _headers_of(request)):
            return None
        _log.warning(
            "rejecting handshake: bad or missing connection token (path=%r)", _safe_path(path)
        )
        return connection.respond(HTTPStatus.FORBIDDEN, "invalid connection token\n")

    async def start(self) -> None:
        import websockets

        self._server = await websockets.serve(
            self._handler,
            self.bind,
            self.port,
            process_request=self._process_request,
            ping_interval=self.ping_interval,
            max_size=self.max_size,
        )

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


@asynccontextmanager
async def serve_websocket(
    host: Host,
    *,
    bind: str = "127.0.0.1",
    port: int = 0,
    connection_token: str | Callable[[str | None, Mapping[str, str]], bool] | None = None,
    allow_remote: bool = False,
    ping_interval: float | None = DEFAULT_PING_INTERVAL,
    max_size: int | None = DEFAULT_MAX_SIZE,
) -> AsyncIterator[WebSocketServer]:
    server = WebSocketServer(
        host,
        bind=bind,
        port=port,
        connection_token=connection_token,
        allow_remote=allow_remote,
        ping_interval=ping_interval,
        max_size=max_size,
    )
    await server.start()
    try:
        yield server
    finally:
        await server.stop()
