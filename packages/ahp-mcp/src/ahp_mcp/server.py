"""The MCP half: the tools, and the HTTP app that serves them.

The tools are thin. Each one calls a `Fleet` method and turns its answer into
text for the model, and its refusal (`FleetError`, or an AHP error) into a
tool error the model can read and act on. Anything else stays on the server.

The descriptions are the model's only manual, so they say what each tool is
for and what it will not do, not how it works.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Annotated, Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ahp_client import AhpClientError
from ahp_protocol import AhpError
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.routes import (
    build_metadata,
    build_resource_metadata_url,
    cors_middleware,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import (
    AcceptedElicitation,
    Context,
    Elicit,
    ElicitationResult,
    MCPServer,
    Resolve,
)
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import ProtectedResourceMetadata
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ahp_mcp.ask import can_ask, forward, prompt_for
from ahp_mcp.auth import LOGIN_PATH, OwnerAuthorizationServer
from ahp_mcp.fleet import Fleet, FleetError, _reason

__all__ = ["MCP_PATH", "build_server", "http_app"]

#: Where the MCP endpoint is served. A connector is added with `<public url>/mcp`.
MCP_PATH: Final = "/mcp"

INSTRUCTIONS: Final = (
    "These tools drive coding agent sessions on the user's own machines through the Agent "
    "Host Protocol. Start with list_hosts. A session runs on its own once started; check on "
    "it with wait_for_session or read_session. When a session waits on the user (permission "
    "to run a tool, or a question), call wait_for_session: if this app can show the user a "
    "form, they are asked there and their answer goes back to the session. You cannot answer "
    "for them, and no tool takes an answer from you. Otherwise they answer in an AHP app."
)

#: What to tell the model about a session that waits on the user.
_ASK_HERE: Final = "Call wait_for_session to ask the user here."
_ASK_ELSEWHERE: Final = "The user can answer it in one of their AHP apps."

_READ: Final = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_WRITE: Final = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
_STOP: Final = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True)
#: Waiting can pass the user's answer to the session, so it is not read-only.
_WAIT: Final = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)


async def _run(operation: Awaitable[Any]) -> str:
    try:
        result = await operation
    except FleetError as exc:
        raise ToolError(str(exc)) from exc
    except (AhpError, AhpClientError) as exc:
        raise ToolError(_reason(exc)) from exc
    return result if isinstance(result, str) else json.dumps(result, indent=2)


class _Stopped:
    """What the wait resolver hands the tool when there is nothing to ask."""

    def __init__(self, result: dict[str, Any], next_step: str | None = None) -> None:
        self.result = result
        self.next_step = next_step


def _waiting(result: Mapping[str, Any]) -> bool:
    return result.get("status") == "waiting on the user"


def build_server(
    fleet: Fleet,
    *,
    public_url: str | None = None,
    auth: OwnerAuthorizationServer | None = None,
    token_verifier: TokenVerifier | None = None,
) -> MCPServer[Any]:
    """An `MCPServer` whose tools drive *fleet*.

    With *auth*, the server is its own OAuth authorization server, and
    *public_url* (the origin the connector reaches, `https://mcp.example.com`)
    is its issuer. With *token_verifier*, tokens come from an authorization
    server elsewhere, and *public_url* names that issuer's resource. With
    neither, there is no authentication: only for a loopback bind.
    """
    settings: AuthSettings | None = None
    if auth is not None or token_verifier is not None:
        if public_url is None:
            raise ValueError("an authenticated server needs its public_url")
        base = public_url.rstrip("/")
        settings = AuthSettings(
            issuer_url=AnyHttpUrl(auth.issuer_url if auth is not None else base),
            resource_server_url=AnyHttpUrl(f"{base}{MCP_PATH}"),
            # Every token the built-in server issues names this resource, so
            # one minted for another resource is refused at the door.
            validate_token_resource=auth is not None,
            client_registration_options=ClientRegistrationOptions(enabled=True)
            if auth is not None
            else None,
            revocation_options=RevocationOptions(enabled=True) if auth is not None else None,
        )

    @contextlib.asynccontextmanager
    async def lifespan(_: MCPServer[Any]) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await fleet.aclose()

    server: MCPServer[Any] = MCPServer(
        name="ahp-mcp",
        title="Agent Host Protocol",
        instructions=INSTRUCTIONS,
        auth_server_provider=auth,
        token_verifier=token_verifier,
        auth=settings,
        lifespan=lifespan,
    )
    if auth is not None:
        for route in auth.routes():
            server.custom_route(route.path, methods=sorted(route.methods or ()))(route.endpoint)
    _register(server, fleet)
    return server


def _register(server: MCPServer[Any], fleet: Fleet) -> None:
    @server.tool(title="List hosts", annotations=_READ)
    async def list_hosts() -> str:
        """List the machines sessions can run on, and the agents they can be started with.

        Each host has an id (use it as `host` in the other tools) and its root folder.
        """
        return await _run(fleet.list_hosts())

    @server.tool(title="List folder", annotations=_READ)
    async def list_folder(host: str, folder: str = "") -> str:
        """List what is in a folder on a host.

        `folder` is a path relative to the host's root, an absolute path, or a `uri`
        from an earlier listing; leave it empty for the host's root.
        """
        return await _run(fleet.list_folder(host, folder or None))

    @server.tool(title="List sessions", annotations=_READ)
    async def list_sessions(limit: int = 50) -> str:
        """List the user's sessions on every host, most recent first."""
        return await _run(fleet.list_sessions(limit))

    @server.tool(title="Start session", annotations=_WRITE)
    async def start_session(
        host: str, prompt: str, folder: str = "", agent: str = "", title: str = ""
    ) -> str:
        """Start a coding session on a host and send it its first message.

        `folder` is where it works (as for list_folder; empty is the host's root).
        `agent` is one from list_hosts, needed when there is more than one.
        The session runs on its own; follow it with wait_for_session, which also asks
        the user when it needs their permission or an answer. Returns the session id.
        """
        return await _run(
            fleet.start_session(
                host, prompt, folder=folder or None, agent=agent or None, title=title or None
            )
        )

    @server.tool(title="Send prompt", annotations=_WRITE)
    async def send_prompt(session: str, prompt: str) -> str:
        """Send another message to a session. It must not be running a turn."""
        return await _run(fleet.send_prompt(session, prompt))

    @server.tool(title="Read session", annotations=_READ)
    async def read_session(session: str, ctx: Context[Any, Any], turns: int = 2) -> str:
        """Read a session: its status, what it is waiting on, and its last turns
        (each message, the agent's answer and a line per tool it used)."""
        result = json.loads(await _run(fleet.read_session(session, turns)))
        if _waiting(result):
            result["next"] = _ASK_HERE if can_ask(ctx) else _ASK_ELSEWHERE
        return json.dumps(result, indent=2)

    async def stop_point(
        session: str, timeout_seconds: float, ctx: Context[Any, Any]
    ) -> Elicit[Any] | _Stopped:
        """Wait for the session to stop; if it stopped to ask the user, ask them here.

        A resolver, so the question reaches the client whichever way its protocol
        revision carries one, and the tool's own arguments never carry an answer.
        """
        try:
            result = await fleet.wait_for_session(session, timeout_seconds)
            if not _waiting(result):
                return _Stopped(result)
            if not can_ask(ctx):
                return _Stopped(result, _ASK_ELSEWHERE)
            for entry in await fleet.waiting(session):
                prompt = prompt_for(entry, session_title=str(result.get("title") or ""))
                if prompt is not None:
                    return Elicit(prompt.message, prompt.schema)
            return _Stopped(result, _ASK_ELSEWHERE)
        except FleetError as exc:
            raise ToolError(str(exc)) from exc
        except (AhpError, AhpClientError) as exc:
            raise ToolError(_reason(exc)) from exc

    async def wait_for_session(
        session: str,
        asked: ElicitationResult[Any],
        timeout_seconds: float = 60,
    ) -> str:
        """Wait until a session stops working: done, failed, stopped, or waiting on the user.

        When it waits on the user and this app can show them a form, they are asked
        here, and their answer goes back to the session; call this again to follow it.
        Returns the status, with `timed_out` true if it was still working at the
        timeout (at most 300 seconds). Read it afterwards for what it said.
        """
        if not isinstance(asked, AcceptedElicitation):
            # The user dismissed the prompt; nothing was sent.
            result = await _run(fleet.wait_for_session(session, 0))
            note = (
                "The user declined to answer here."
                if asked.action == "decline"
                else "The user closed the prompt without answering."
            )
            return _with(result, f"{note} The session still waits on them.")
        if isinstance(asked.data, _Stopped):
            stopped = asked.data
            text = json.dumps(stopped.result, indent=2)
            return _with(text, stopped.next_step) if stopped.next_step else text
        prompt = getattr(type(asked.data), "prompt", None)
        if prompt is None:
            raise ToolError("the answer form was not recognised")
        try:
            said = await forward(fleet, session, prompt, asked.data)
        except FleetError as exc:
            raise ToolError(str(exc)) from exc
        except (AhpError, AhpClientError) as exc:
            raise ToolError(_reason(exc)) from exc
        result = await _run(fleet.wait_for_session(session, 0))
        return _with(result, f"{said} Call wait_for_session again to follow the session.")

    # The marker names a resolver local to this server, which a string annotation
    # (this module defers them) cannot reach; so it is set as an object.
    wait_for_session.__annotations__["asked"] = Annotated[
        ElicitationResult[Any], Resolve(stop_point)
    ]
    server.tool(title="Wait for session", annotations=_WAIT)(wait_for_session)

    @server.tool(title="Cancel session", annotations=_STOP)
    async def cancel_session(session: str) -> str:
        """Stop the turn a session is running. The session stays and can be prompted again."""
        return await _run(fleet.cancel_session(session))

    @server.tool(title="Share session", annotations=_WRITE)
    async def share_session(session: str, grantee: str, level: str) -> str:
        """Let someone else see or drive one of the user's sessions. Only its owner can.

        *grantee* is "user:<id>" for a person or "group:<name>" for a group. The id
        must match the principal exactly as the host sees it, case included.
        *level* is "view" (see the session and read it) or "drive" (also prompt
        it, steer it and answer its questions). Sharing again changes the level.
        Fails if the host does not support sharing.
        """
        return await _run(fleet.share_session(session, grantee, level))

    @server.tool(title="Unshare session", annotations=_STOP)
    async def unshare_session(session: str, grantee: str) -> str:
        """Take back access: *grantee* ("user:<id>" or "group:<name>") loses it."""
        return await _run(fleet.unshare_session(session, grantee))

    @server.tool(title="Session access", annotations=_READ)
    async def session_access(session: str) -> str:
        """Who a session is shared with, and at what level (view or drive). Owner only."""
        return await _run(fleet.session_access(session))


def _with(result_json: str, next_step: str | None) -> str:
    """A status, with a line for the model on what happened or what to do next."""
    result = json.loads(result_json)
    if next_step:
        result["next"] = next_step
    return json.dumps(result, indent=2)


def http_app(
    server: MCPServer[Any],
    *,
    bind: str,
    public_url: str | None = None,
    allowed_origins: list[str] | None = None,
) -> Starlette:
    """The streamable HTTP app, with the Host check widened to *public_url*.

    The SDK checks `Host` against loopback names when bound to loopback, which
    is right for a local server and refuses every request a reverse proxy
    forwards for the public name. So the public name is allowed too. A request
    with no `Origin` (a server-side client) passes; one from a browser passes
    only from the public origin or one in *allowed_origins*.
    """
    security: TransportSecuritySettings | None = None
    if public_url is not None:
        public = urlsplit(public_url)
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[public.netloc, "127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=[f"{public.scheme}://{public.netloc}", *(allowed_origins or ())],
        )
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        host=bind,
        transport_security=security,
    )
    settings = server.settings.auth
    if settings is not None and settings.client_registration_options is not None:
        # The built-in authorization server (the only one that registers clients).
        _advertise_issuer_and_metadata_documents(app, str(settings.issuer_url).rstrip("/"), server)
    return app


def _advertise_issuer_and_metadata_documents(
    app: Starlette, issuer: str, server: MCPServer[Any]
) -> None:
    """Say in the metadata what the built-in server does beyond what the SDK states.

    The SDK builds the authorization server metadata and the `/authorize`
    redirects without these, so its metadata route is answered first by one that
    adds them, and `/authorize` is wrapped to put `iss` (RFC 9207) on the
    redirects the SDK itself makes (an invalid scope, say), beside the ones the
    provider makes.
    """
    settings = server.settings.auth
    assert settings is not None
    assert settings.client_registration_options is not None
    metadata = build_metadata(
        settings.issuer_url,
        settings.service_documentation_url,
        settings.client_registration_options,
        settings.revocation_options or RevocationOptions(),
    )
    metadata.authorization_response_iss_parameter_supported = True
    metadata.client_id_metadata_document_supported = True
    # RFC 8414 compares the issuer a client was pointed at with the one it gets
    # back, and RFC 9207 compares `iss` to it: all three are one string, which a
    # parsed URL would spell with a trailing slash for a host-only issuer.
    # `exclude_none` is as the SDK's own response; the issuer is set by hand.
    as_document = metadata.model_dump(mode="json", exclude_none=True)
    as_document["issuer"] = issuer
    routes = [
        Route(
            "/.well-known/oauth-authorization-server",
            endpoint=cors_middleware(_json_handler(as_document), ["GET", "OPTIONS"]),
            methods=["GET", "OPTIONS"],
        )
    ]
    if settings.resource_server_url is not None:
        resource = ProtectedResourceMetadata(
            resource=settings.resource_server_url,
            authorization_servers=[settings.issuer_url],
            scopes_supported=settings.required_scopes,
        )
        resource_document = resource.model_dump(mode="json", exclude_none=True)
        resource_document["authorization_servers"] = [issuer]
        path = urlsplit(str(build_resource_metadata_url(settings.resource_server_url))).path
        routes.append(
            Route(
                path,
                endpoint=cors_middleware(_json_handler(resource_document), ["GET", "OPTIONS"]),
                methods=["GET", "OPTIONS"],
            )
        )
    app.router.routes[0:0] = routes
    for route in app.router.routes:
        if isinstance(route, Route) and route.path == "/authorize":
            route.app = _WithIssuer(route.app, issuer)


def _json_handler(document: dict[str, Any]) -> Callable[[Request], Response]:
    def handle(request: Request) -> Response:
        return JSONResponse(document, headers={"Cache-Control": "public, max-age=3600"})

    return handle


class _WithIssuer:
    """Adds `iss` to a redirect back to an app, unless it is already there.

    The redirect to the sign-in page is the server's own and is left alone.
    """

    def __init__(self, app: ASGIApp, issuer: str) -> None:
        self.app = app
        self.issuer = issuer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def tagged(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (name, self._tag(value)) if name.lower() == b"location" else (name, value)
                    for name, value in message.get("headers", [])
                ]
            await send(message)

        await self.app(scope, receive, tagged)

    def _tag(self, location: bytes) -> bytes:
        url = location.decode("latin-1")
        if url.startswith(f"{self.issuer}{LOGIN_PATH}"):
            return location
        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        if any(key == "iss" for key, _ in query):
            return location
        query.append(("iss", self.issuer))
        return urlunsplit(parts._replace(query=urlencode(query))).encode("latin-1")
