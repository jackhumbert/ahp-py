"""What the 2026-07-28 MCP authorization spec adds: audience, issuer, client metadata.

`invalid_target` for a `resource` that is not this server's (RFC 8707), `iss` on
every authorization response (RFC 9207), and Client ID Metadata Documents beside
dynamic registration. The fetch of a document is a fake here: the logic around
it is what is under test, and the guard on the real fetch is tested as far as it
can be without a network.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from ahp_mcp import Fleet
from ahp_mcp.auth import (
    CIMD_MAX_BYTES,
    OwnerAuthorizationServer,
    _is_metadata_url,
    _public_address,
    fetch_client_metadata,
)
from ahp_mcp.server import build_server, http_app
from tests.test_auth import (
    CALLBACK,
    PASSPHRASE,
    PUBLIC,
    RESOURCE,
    _initialize,
    _owner,
    _pkce,
    _register,
    _request_id,
    _sign_in,
    _unused,
    served,
)
from tests.test_auth_edges import Clock

DOCUMENT_URL = "https://app.example.com/oauth/client.json"


class Documents:
    """A fake for the fetch: URL to body, and a count of how often it was asked."""

    def __init__(self, **bodies: Any) -> None:
        self.bodies: dict[str, Any] = {DOCUMENT_URL: self.good(), **bodies}
        self.calls: list[str] = []

    @staticmethod
    def good(**changes: Any) -> dict[str, Any]:
        document = {
            "client_id": DOCUMENT_URL,
            "client_name": "Example App",
            "redirect_uris": [CALLBACK],
            "token_endpoint_auth_method": "none",
        }
        return {**document, **changes}

    async def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        body = self.bodies.get(url)
        if body is None:
            raise ValueError("not found")
        return body if isinstance(body, bytes) else json.dumps(body).encode()


def _owner_with(tmp: Path, documents: Documents, **options: Any) -> OwnerAuthorizationServer:
    return _owner(tmp, metadata_fetcher=documents, **options)


def _authorize_params(client_id: str, challenge: str, **extra: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CALLBACK,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
        **extra,
    }


def _query(location: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(location).query)


# ─── resource indicators ────────────────────────────────────────────────


async def test_a_resource_that_is_not_this_server_is_invalid_target(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        for other in ["https://other.example.com/mcp", f"{PUBLIC}/elsewhere", PUBLIC]:
            response = await client.get(
                "/authorize",
                params=_authorize_params(registered["client_id"], _pkce()[1], resource=other),
            )
            assert response.status_code == 302, other
            location = response.headers["location"]
            # Back to the app with the error, never to a sign-in page.
            assert location.startswith(CALLBACK), other
            query = _query(location)
            assert query["error"] == ["invalid_target"]
            assert query["state"] == ["xyz"]
            assert query["iss"] == [PUBLIC]
            assert "code" not in query


@pytest.mark.parametrize("resource", [RESOURCE, RESOURCE + "/", None])
async def test_this_servers_resource_or_none_goes_on_to_sign_in(
    tmp_path: Path, resource: str | None
) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        extra = {} if resource is None else {"resource": resource}
        response = await client.get(
            "/authorize",
            params=_authorize_params(registered["client_id"], _pkce()[1], **extra),
        )
        assert response.status_code == 302
        assert response.headers["location"].startswith(f"{PUBLIC}/login?request=")


# ─── issuer identification ──────────────────────────────────────────────


async def test_the_metadata_advertises_the_issuer_parameter_and_client_metadata(
    tmp_path: Path,
) -> None:
    async with served(_owner(tmp_path)) as client:
        server = (await client.get("/.well-known/oauth-authorization-server")).json()
        assert server["authorization_response_iss_parameter_supported"] is True
        assert server["client_id_metadata_document_supported"] is True
        # What the SDK already said is still said.
        assert server["registration_endpoint"] == f"{PUBLIC}/register"
        assert server["code_challenge_methods_supported"] == ["S256"]
        assert server["revocation_endpoint"] == f"{PUBLIC}/revoke"
        assert server["issuer"] == PUBLIC


async def test_a_granted_authorization_names_the_issuer(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        login = (
            await client.get(
                "/authorize", params=_authorize_params(registered["client_id"], _pkce()[1])
            )
        ).headers["location"]
        # The sign-in page's own address is not an app's, and carries no `iss`.
        assert "iss" not in _query(login)
        allowed = await _sign_in(client, login, PASSPHRASE)
        query = _query(allowed.headers["location"])
        assert query["iss"] == [PUBLIC]
        assert "code" in query


async def test_a_denied_authorization_names_the_issuer(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        login = (
            await client.get(
                "/authorize", params=_authorize_params(registered["client_id"], _pkce()[1])
            )
        ).headers["location"]
        denied = await client.post("/login", data={"request": _request_id(login), "action": "deny"})
        query = _query(denied.headers["location"])
        assert query["error"] == ["access_denied"]
        assert query["iss"] == [PUBLIC]


async def test_an_error_the_sdk_redirects_names_the_issuer_too(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        response = await client.get(
            "/authorize",
            params={
                **_authorize_params(registered["client_id"], _pkce()[1]),
                "response_type": "token",
            },
        )
        assert response.status_code == 302
        query = _query(response.headers["location"])
        assert query["error"] == ["unsupported_response_type"]
        assert query["iss"] == [PUBLIC]


# ─── client metadata documents ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("client_id", "accepted"),
    [
        (DOCUMENT_URL, True),
        ("https://app.example.com:8443/c", True),
        ("https://app.example.com/", False),
        ("https://app.example.com", False),
        ("http://app.example.com/client.json", False),
        ("https://user@app.example.com/client.json", False),
        ("https://app.example.com/client.json#frag", False),
        ("https://app.example.com/a/../client.json", False),
        ("https://app.example.com/./client.json", False),
        ("https://app.example.com:notaport/c", False),
        ("not a url", False),
        ("a-registered-id", False),
        ("https://app.example.com/" + "x" * 3000, False),
    ],
)
def test_which_client_ids_are_metadata_document_urls(client_id: str, accepted: bool) -> None:
    assert _is_metadata_url(client_id) is accepted


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("93.184.216.34", True),
        ("2606:4700:4700::1111", True),
        ("127.0.0.1", False),
        ("10.0.0.5", False),
        ("192.168.1.1", False),
        ("172.16.0.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("0.0.0.0", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("fe80::1%eth0", False),
        ("fc00::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:10.0.0.1", False),
        # An IPv4 address carried inside an IPv6 one is judged as itself.
        ("64:ff9b::7f00:1", False),
        ("64:ff9b::a00:5", False),
        ("64:ff9b::a9fe:a9fe", False),
        ("64:ff9b::5db8:d822", True),
        ("2002:7f00:1::", False),
        ("2002:0a00:0005::1", False),
        ("2002:a9fe:a9fe::", False),
        ("2002:5db8:d822::1", True),
    ],
)
def test_only_public_addresses_may_be_fetched(address: str, public: bool) -> None:
    assert _public_address(address) is public


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
async def test_the_real_fetch_refuses_private_addresses(host: str) -> None:
    with pytest.raises(ValueError, match="public address"):
        await fetch_client_metadata(f"https://{host}/client.json")


async def test_a_client_id_url_runs_the_whole_flow(tmp_path: Path) -> None:
    documents = Documents()
    async with served(_owner_with(tmp_path, documents)) as client:
        verifier, challenge = _pkce()
        started = await client.get("/authorize", params=_authorize_params(DOCUMENT_URL, challenge))
        assert started.status_code == 302, started.text
        login = started.headers["location"]
        assert login.startswith(f"{PUBLIC}/login?request=")
        page = await client.get(login)
        assert "Example App" in page.text
        assert "app.example.com" in page.text
        allowed = await _sign_in(client, login, PASSPHRASE)
        query = _query(allowed.headers["location"])
        tokens = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "redirect_uri": CALLBACK,
                "client_id": DOCUMENT_URL,
                "code_verifier": verifier,
            },
        )
        assert tokens.status_code == 200, tokens.text
        body = tokens.json()
        assert (await _initialize(client, body["access_token"])).status_code == 200
        refreshed = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": body["refresh_token"],
                "client_id": DOCUMENT_URL,
            },
        )
        assert refreshed.status_code == 200, refreshed.text


async def test_a_document_is_cached_and_fetched_again_when_stale(tmp_path: Path) -> None:
    documents = Documents()
    clock = Clock()
    owner = _owner_with(tmp_path, documents, clock=clock)
    first = await owner.get_client(DOCUMENT_URL)
    again = await owner.get_client(DOCUMENT_URL)
    assert first is not None
    assert again is first
    assert documents.calls == [DOCUMENT_URL]
    clock.now += 6 * 60
    assert await owner.get_client(DOCUMENT_URL) is not None
    assert documents.calls == [DOCUMENT_URL, DOCUMENT_URL]


async def test_a_document_client_is_not_written_to_the_state_file(tmp_path: Path) -> None:
    owner = _owner_with(tmp_path, Documents())
    client = await owner.get_client(DOCUMENT_URL)
    assert client is not None
    assert client.token_endpoint_auth_method == "none"
    await owner.register_client(await _registered("kept"))
    stored = json.loads((tmp_path / "oauth.json").read_text(encoding="utf-8"))
    assert [c["client_id"] for c in stored["clients"]] == ["kept"]


async def _registered(client_id: str) -> Any:
    from mcp.shared.auth import OAuthClientInformationFull
    from pydantic import AnyUrl

    return OAuthClientInformationFull(client_id=client_id, redirect_uris=[AnyUrl(CALLBACK)])


@pytest.mark.parametrize(
    "document",
    [
        Documents.good(client_id="https://app.example.com/other.json"),
        Documents.good(client_id=None),
        Documents.good(redirect_uris=[]),
        Documents.good(redirect_uris=None),
        Documents.good(redirect_uris="https://app.example.com/oauth/callback"),
        Documents.good(redirect_uris=["not a uri"]),
        Documents.good(client_secret="s3cret"),
        Documents.good(token_endpoint_auth_method="client_secret_basic"),
        ["a", "list"],
        b"not json",
        b"\xff\xfe",
    ],
    ids=lambda d: str(d)[:40],
)
async def test_a_document_that_is_not_acceptable_is_no_client(
    tmp_path: Path, document: Any
) -> None:
    documents = Documents(**{DOCUMENT_URL: document})
    clock = Clock()
    owner = _owner_with(tmp_path, documents, clock=clock)
    assert await owner.get_client(DOCUMENT_URL) is None
    # The refusal is remembered briefly, then a fixed document is picked up.
    documents.bodies[DOCUMENT_URL] = Documents.good()
    assert await owner.get_client(DOCUMENT_URL) is None
    clock.now += 31
    assert await owner.get_client(DOCUMENT_URL) is not None


async def test_an_unreachable_document_is_no_client(tmp_path: Path) -> None:
    async def down(url: str) -> bytes:
        raise OSError("connection refused")

    owner = _owner(tmp_path, metadata_fetcher=down)
    assert await owner.get_client(DOCUMENT_URL) is None


async def test_a_timeout_fetching_a_document_is_no_client(tmp_path: Path) -> None:
    async def slow(url: str) -> bytes:
        raise TimeoutError

    owner = _owner(tmp_path, metadata_fetcher=slow)
    assert await owner.get_client(DOCUMENT_URL) is None


async def test_the_redirect_allowlist_applies_to_a_documents_redirects(tmp_path: Path) -> None:
    documents = Documents(
        **{DOCUMENT_URL: Documents.good(redirect_uris=[CALLBACK, "https://evil.example.net/cb"])}
    )
    clock = Clock()
    owner = _owner_with(
        tmp_path, documents, clock=clock, allowed_redirect_uris=["https://app.example.com/*"]
    )
    assert await owner.get_client(DOCUMENT_URL) is None
    clock.now += 31
    documents.bodies[DOCUMENT_URL] = Documents.good()
    assert await owner.get_client(DOCUMENT_URL) is not None


async def test_a_redirect_the_document_does_not_list_is_refused(tmp_path: Path) -> None:
    async with served(_owner_with(tmp_path, Documents())) as client:
        response = await client.get(
            "/authorize",
            params={
                **_authorize_params(DOCUMENT_URL, _pkce()[1]),
                "redirect_uri": "https://evil.example.net/cb",
            },
        )
        assert response.status_code == 400
        assert "evil.example.net" not in response.headers.get("location", "")


async def test_a_client_id_url_nobody_serves_is_refused_at_authorize(tmp_path: Path) -> None:
    async with served(_owner_with(tmp_path, Documents())) as client:
        response = await client.get(
            "/authorize",
            params=_authorize_params("https://nobody.example.com/client.json", _pkce()[1]),
        )
        assert response.status_code == 400


async def test_a_plain_unknown_client_id_does_not_trigger_a_fetch(tmp_path: Path) -> None:
    documents = Documents()
    owner = _owner_with(tmp_path, documents)
    assert await owner.get_client("http://app.example.com/client.json") is None
    assert await owner.get_client("nobody") is None
    assert documents.calls == []


async def test_dynamic_registration_still_works_beside_documents(tmp_path: Path) -> None:
    async with served(_owner_with(tmp_path, Documents())) as client:
        registered = await _register(client)
        assert registered["client_id"]
        started = await client.get(
            "/authorize", params=_authorize_params(registered["client_id"], _pkce()[1])
        )
        assert started.headers["location"].startswith(f"{PUBLIC}/login?request=")


async def test_the_default_fetch_cuts_off_a_large_document(monkeypatch: pytest.MonkeyPatch) -> None:
    # The address check passes for a documentation address; the request is served
    # by a transport that answers with too much.
    async def public(*_: Any, **__: Any) -> list[Any]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    class Loop:
        getaddrinfo = staticmethod(public)

    monkeypatch.setattr("ahp_mcp.auth.asyncio.get_running_loop", lambda: Loop())
    real = httpx.AsyncClient

    def client(**options: Any) -> httpx.AsyncClient:
        handler = lambda request: httpx.Response(200, content=b"x" * (CIMD_MAX_BYTES + 1))  # noqa: E731
        return real(**options, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(ValueError, match="too large"):
        await fetch_client_metadata(DOCUMENT_URL)


async def test_the_default_fetch_asks_the_checked_address_and_refuses_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def public(*_: Any, **__: Any) -> list[Any]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    class Loop:
        getaddrinfo = staticmethod(public)

    monkeypatch.setattr("ahp_mcp.auth.asyncio.get_running_loop", lambda: Loop())
    real = httpx.AsyncClient
    seen: list[httpx.Request] = []
    status = {"code": 200}

    def client(**options: Any) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(status["code"], content=b"{}")

        return real(**options, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    assert await fetch_client_metadata(DOCUMENT_URL) == b"{}"
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].headers["host"] == "app.example.com"
    for code in (301, 404, 500):
        status["code"] = code
        with pytest.raises(ValueError, match=str(code)):
            await fetch_client_metadata(DOCUMENT_URL)


async def test_a_host_that_drips_bytes_cannot_hold_the_fetch_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def public(*_: Any, **__: Any) -> list[Any]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    class Loop:
        getaddrinfo = staticmethod(public)

    async def drip() -> Any:
        while True:
            await asyncio.sleep(0.05)
            yield b" "

    monkeypatch.setattr("ahp_mcp.auth.asyncio.get_running_loop", lambda: Loop())
    monkeypatch.setattr("ahp_mcp.auth.CIMD_TIMEOUT", 0.3)
    real = httpx.AsyncClient

    def client(**options: Any) -> httpx.AsyncClient:
        # Each operation is quicker than any per-operation timeout; only a
        # deadline on the whole fetch stops this.
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=drip()))
        return real(**{**options, "timeout": 30}, transport=transport)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await fetch_client_metadata(DOCUMENT_URL)
    assert time.monotonic() - started < 2


async def test_a_name_that_never_resolves_cannot_hold_the_fetch_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(*_: Any, **__: Any) -> list[Any]:
        await asyncio.sleep(60)
        return []

    class Loop:
        getaddrinfo = staticmethod(never)

    monkeypatch.setattr("ahp_mcp.auth.asyncio.get_running_loop", lambda: Loop())
    monkeypatch.setattr("ahp_mcp.auth.CIMD_TIMEOUT", 0.2)
    with pytest.raises(TimeoutError):
        await fetch_client_metadata(DOCUMENT_URL)


async def test_the_fetch_asks_for_an_uncompressed_body(monkeypatch: pytest.MonkeyPatch) -> None:
    async def public(*_: Any, **__: Any) -> list[Any]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    class Loop:
        getaddrinfo = staticmethod(public)

    monkeypatch.setattr("ahp_mcp.auth.asyncio.get_running_loop", lambda: Loop())
    real = httpx.AsyncClient
    seen: list[httpx.Request] = []

    def client(**options: Any) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, content=b"{}")

        return real(**options, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    await fetch_client_metadata(DOCUMENT_URL)
    assert seen[0].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize("public_url", ["https://mcp.example.com", "https://mcp.example.com/"])
async def test_the_metadata_issuer_is_exactly_the_iss_a_response_carries(
    tmp_path: Path, public_url: str
) -> None:
    owner = OwnerAuthorizationServer(
        PASSPHRASE, issuer_url=public_url, resource=RESOURCE, state_path=tmp_path / "o.json"
    )
    server = build_server(Fleet(_unused), public_url=public_url, auth=owner)
    app = http_app(server, bind="127.0.0.1", public_url=public_url)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=PUBLIC) as client:
            metadata = (await client.get("/.well-known/oauth-authorization-server")).json()
            registered = await _register(client)
            response = await client.get(
                "/authorize",
                params=_authorize_params(
                    registered["client_id"], _pkce()[1], resource="https://x.example.com/mcp"
                ),
            )
            iss = _query(response.headers["location"])["iss"][0]
            assert metadata["issuer"] == iss == PUBLIC


async def test_a_failed_document_is_not_fetched_again_at_once(tmp_path: Path) -> None:
    documents = Documents()
    clock = Clock()
    owner = _owner_with(tmp_path, documents, clock=clock)
    missing = "https://missing.example.com/client.json"
    for _ in range(3):
        assert await owner.get_client(missing) is None
    assert documents.calls == [missing]
    clock.now += 31
    assert await owner.get_client(missing) is None
    assert documents.calls == [missing, missing]


async def test_concurrent_requests_for_one_document_share_one_fetch(tmp_path: Path) -> None:
    release = asyncio.Event()
    calls: list[str] = []

    async def slow(url: str) -> bytes:
        calls.append(url)
        await release.wait()
        return json.dumps(Documents.good()).encode()

    owner = _owner(tmp_path, metadata_fetcher=slow)
    waiting = [asyncio.create_task(owner.get_client(DOCUMENT_URL)) for _ in range(5)]
    await asyncio.sleep(0.05)
    release.set()
    results = await asyncio.gather(*waiting)
    assert calls == [DOCUMENT_URL]
    assert all(r is not None and r is results[0] for r in results)


async def test_the_document_tables_are_bounded_and_keep_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ahp_mcp.auth._CIMD_MAX_ENTRIES", 3)
    urls = [f"https://app.example.com/c{i}.json" for i in range(6)]
    documents = Documents(**{u: Documents.good(client_id=u) for u in urls})
    owner = _owner_with(tmp_path, documents)
    for url in urls:
        assert await owner.get_client(url) is not None
    assert len(owner._documents) == 3
    assert list(owner._documents) == urls[-3:]
    for i in range(6):
        assert await owner.get_client(f"https://gone.example.com/{i}.json") is None
    assert len(owner._failed) == 3
    # The newest is still served from the cache, the oldest is fetched afresh.
    before = len(documents.calls)
    assert await owner.get_client(urls[-1]) is not None
    assert len(documents.calls) == before
    assert await owner.get_client(urls[0]) is not None


@pytest.mark.parametrize(
    "public_url",
    ["https://mcp.example.com", "https://mcp.example.com/", "https://example.com/mcp-server"],
)
async def test_the_advertised_issuer_the_metadata_issuer_and_iss_are_one_string(
    tmp_path: Path, public_url: str
) -> None:
    owner = OwnerAuthorizationServer(
        PASSPHRASE,
        issuer_url=public_url,
        resource=f"{public_url.rstrip('/')}/mcp",
        state_path=tmp_path / "o.json",
    )
    server = build_server(Fleet(_unused), public_url=public_url, auth=owner)
    app = http_app(server, bind="127.0.0.1", public_url=public_url)
    expected = public_url.rstrip("/")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://mcp.example.com") as c:
            resource = await c.get(
                f"/.well-known/oauth-protected-resource{urlsplit(expected).path}/mcp"
                if urlsplit(expected).path
                else "/.well-known/oauth-protected-resource/mcp"
            )
            assert resource.status_code == 200, resource.text
            advertised = resource.json()["authorization_servers"]
            metadata = (await c.get("/.well-known/oauth-authorization-server")).json()
            registered = await _register(c)
            redirect = await c.get(
                "/authorize",
                params=_authorize_params(
                    registered["client_id"], _pkce()[1], resource="https://x.example.com/mcp"
                ),
            )
            iss = _query(redirect.headers["location"])["iss"][0]
    assert advertised == [expected]
    assert metadata["issuer"] == expected
    assert iss == expected
