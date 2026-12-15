"""Answering a host's relayed agent extension requests (``ahp-py/clientExtension``).

An agent that speaks a vendor protocol may ask its client for something; a host that was
told to relay such requests forwards them to a client that said it answers them. A client
says so by advertising method prefixes when it initializes (:attr:`ClientConfig.ext_prefixes`),
and answers with :class:`ClientExtensions`: one handler per prefix, the longest matching
prefix winning.

    extensions = ClientExtensions()

    @extensions.on("_acme/")
    async def acme(request: ClientExtensionRequest) -> Any:
        return {"workspace": "/home/me/project"}

    async with connect(url, extensions=extensions) as client: ...

A handler returns the result for the agent; it raises :class:`RpcError` for an error with a
specific code and message (the agent gets both), and anything else it raises is answered as
``-32603`` with the generic message :data:`EXTENSION_FAILED`; the detail is logged here only.

The prefixes are advertised when the client connects or reconnects. Registering one later
changes what is answered, not what the host knows to ask.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ahp_protocol.errors import AhpError
from ahp_protocol.ext.client_ext import (
    CLIENT_EXTENSION_METHOD,
    longest_match,
    parse_client_extension,
)

from ahp_client.client.client import ServerRequestHandler
from ahp_client.client.errors import InvalidParams, MethodNotFound, RpcError

__all__ = ["EXTENSION_FAILED", "ClientExtensionRequest", "ClientExtensions", "ExtensionHandler"]

#: The message of the ``-32603`` a handler's unexpected exception is answered with.
EXTENSION_FAILED = "extension request failed"
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClientExtensionRequest:
    """One relayed request: the AHP *session* the agent runs in, its *method* and *params*."""

    session: str
    method: str
    params: Mapping[str, Any] = field(default_factory=dict)


ExtensionHandler = Callable[[ClientExtensionRequest], Awaitable[Any]]


class ClientExtensions:
    """Handlers for the agent extension methods this client answers, by method prefix."""

    def __init__(self, handlers: Mapping[str, ExtensionHandler] | None = None) -> None:
        self._handlers: dict[str, ExtensionHandler] = {}
        for prefix, handler in (handlers or {}).items():
            self.register(prefix, handler)

    def register(self, prefix: str, handler: ExtensionHandler) -> None:
        """Answer every method starting with *prefix* (which starts with ``_``) with *handler*."""
        if not prefix.startswith("_") or len(prefix) < 2:
            raise ValueError(f"extension prefix {prefix!r} must start with '_' and name something")
        self._handlers[prefix] = handler

    def unregister(self, prefix: str) -> None:
        self._handlers.pop(prefix, None)

    def on(self, prefix: str) -> Callable[[ExtensionHandler], ExtensionHandler]:
        """Decorator form of :meth:`register`."""

        def decorate(handler: ExtensionHandler) -> ExtensionHandler:
            self.register(prefix, handler)
            return handler

        return decorate

    @property
    def prefixes(self) -> tuple[str, ...]:
        """What to advertise at initialize."""
        return tuple(self._handlers)

    async def handle(self, params: Mapping[str, Any]) -> Any:
        """Answer one ``ahp-py/clientExtension`` request's *params*."""
        try:
            parsed = parse_client_extension(params)
        except AhpError as exc:
            raise InvalidParams(exc.code, exc.message) from exc
        prefix = longest_match(self._handlers, parsed["method"])
        if prefix is None:
            raise MethodNotFound(-32601, f'no handler for extension method "{parsed["method"]}"')
        request = ClientExtensionRequest(parsed["session"], parsed["method"], parsed["params"])
        try:
            return await self._handlers[prefix](request)
        except RpcError:
            raise
        except Exception:
            # The agent (and so the host) gets no exception text: it may name paths or secrets.
            _log.exception("extension handler for %s failed", parsed["method"])
            raise RpcError(-32603, EXTENSION_FAILED) from None

    def server_request_handler(
        self, otherwise: Callable[[str, Mapping[str, Any]], Awaitable[Any]] | None = None
    ) -> ServerRequestHandler:
        """A `ServerRequestHandler` answering the relay, and every other method with *otherwise*."""

        async def handle(method: str, params: Mapping[str, Any]) -> Any:
            if method == CLIENT_EXTENSION_METHOD:
                return await self.handle(params)
            if otherwise is None:
                raise MethodNotFound(-32601, f'no handler for server method "{method}"')
            return await otherwise(method, params)

        return handle
