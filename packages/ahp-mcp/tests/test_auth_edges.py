"""The OAuth flow's refusals and clocks: what must not be issued, and what must lapse.

`test_auth` walks the happy path over HTTP. These pin the other side with the
real HTTP app too, and a clock the test moves, so expiry needs no sleeping.
"""

from __future__ import annotations

import json
import stat
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from ahp_mcp import Fleet
from ahp_mcp.auth import FAILURE_WINDOW, MAX_FAILURES, OwnerAuthorizationServer
from ahp_mcp.server import build_server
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
    _start,
    _tokens,
    _unused,
    served,
)


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


def _client(client_id: str = "c1", *redirects: str) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl(r) for r in (redirects or (CALLBACK,))],
        token_endpoint_auth_method="none",
    )


def _params(challenge: str = "c" * 43) -> AuthorizationParams:
    return AuthorizationParams(
        state="s",
        scopes=None,
        code_challenge=challenge,
        redirect_uri=AnyUrl(CALLBACK),
        redirect_uri_provided_explicitly=True,
    )


async def _token_post(
    client: httpx.AsyncClient, registered: dict[str, Any], code: str, **override: str
) -> httpx.Response:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CALLBACK,
        "client_id": registered["client_id"],
        **override,
    }
    return await client.post("/token", data=data)


async def _code(client: httpx.AsyncClient, registered: dict[str, Any], challenge: str) -> str:
    login = await _start(client, registered["client_id"], challenge)
    allowed = await _sign_in(client, login, PASSPHRASE)
    assert allowed.status_code == 302
    return parse_qs(urlsplit(allowed.headers["location"]).query)["code"][0]


# ─── registration and the redirect allow-list ───────────────────────────


@pytest.mark.parametrize(
    ("allowed", "uri", "accepted"),
    [
        ([CALLBACK], CALLBACK, True),
        ([CALLBACK], CALLBACK + "/extra", False),
        ([CALLBACK], "https://app.example.com/oauth/callbac", False),
        (["https://app.example.com/oauth/*"], "https://app.example.com/oauth/x/y", True),
        (["https://app.example.com/oauth/*"], "https://app.example.com/other", False),
        (["https://app.example.com/oauth/*"], "https://app.example.com.evil.net/oauth/x", False),
        (["http://localhost:*"], "http://localhost:8123/cb", True),
        (["https://a.example.com/cb", "https://b.example.com/*"], "https://b.example.com/q", True),
    ],
)
async def test_the_redirect_allowlist_matches_exactly_or_by_star_prefix(
    tmp_path: Path, allowed: list[str], uri: str, accepted: bool
) -> None:
    owner = _owner(tmp_path, allowed_redirect_uris=allowed)
    if accepted:
        await owner.register_client(_client("ok", uri))
        assert await owner.get_client("ok") is not None
    else:
        with pytest.raises(RegistrationError) as refused:
            await owner.register_client(_client("no", uri))
        assert refused.value.error == "invalid_redirect_uri"
        assert await owner.get_client("no") is None


async def test_one_bad_redirect_among_good_ones_refuses_the_registration(tmp_path: Path) -> None:
    owner = _owner(tmp_path, allowed_redirect_uris=[CALLBACK])
    with pytest.raises(RegistrationError):
        await owner.register_client(_client("mixed", CALLBACK, "https://evil.example.net/cb"))


async def test_without_an_allowlist_any_client_may_register(tmp_path: Path) -> None:
    owner = _owner(tmp_path)
    await owner.register_client(_client("open", "https://anywhere.example.org/cb"))
    assert (await owner.get_client("open")) is not None


async def test_a_client_without_an_id_cannot_register_or_authorize(tmp_path: Path) -> None:
    owner = _owner(tmp_path)
    nameless = OAuthClientInformationFull.model_construct(
        client_id=None, redirect_uris=[AnyUrl(CALLBACK)]
    )
    with pytest.raises(RegistrationError):
        await owner.register_client(nameless)
    with pytest.raises(AuthorizeError):
        await owner.authorize(nameless, _params())


async def test_an_unknown_client_cannot_start_authorization(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        response = await client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": "nobody",
                "redirect_uri": CALLBACK,
                "code_challenge": _pkce()[1],
                "code_challenge_method": "S256",
            },
        )
        assert response.status_code == 400
        assert "location" not in response.headers


async def test_an_unregistered_redirect_uri_is_not_followed(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        response = await client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": registered["client_id"],
                "redirect_uri": "https://evil.example.net/cb",
                "code_challenge": _pkce()[1],
                "code_challenge_method": "S256",
            },
        )
        assert response.status_code == 400
        assert "evil.example.net" not in response.headers.get("location", "")


async def test_authorization_without_pkce_is_refused(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        response = await client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": registered["client_id"],
                "redirect_uri": CALLBACK,
            },
        )
        # An error goes back to the app's own callback, or is shown; never a login.
        location = response.headers.get("location", "")
        assert not location.startswith(f"{PUBLIC}/login")


# ─── the sign-in page ───────────────────────────────────────────────────


async def test_the_sign_in_page_refuses_unknown_and_missing_requests(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        assert (await client.get("/login")).status_code == 400
        assert (await client.get("/login", params={"request": "nope"})).status_code == 400
        gone = await client.post("/login", data={"request": "nope", "passphrase": PASSPHRASE})
        assert gone.status_code == 400
        assert "location" not in gone.headers


async def test_an_old_sign_in_link_expires(tmp_path: Path) -> None:
    clock = Clock()
    async with served(_owner(tmp_path, clock=clock)) as client:
        registered = await _register(client)
        login = await _start(client, registered["client_id"], _pkce()[1])
        assert (await client.get(login)).status_code == 200
        clock.now += 11 * 60
        assert (await client.get(login)).status_code == 400
        assert (await _sign_in(client, login, PASSPHRASE)).status_code == 400


async def test_a_wrong_passphrase_shows_the_form_again_with_an_error(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        login = await _start(client, registered["client_id"], _pkce()[1])
        wrong = await _sign_in(client, login, "definitely not it")
        assert wrong.status_code == 401
        assert "not right" in wrong.text
        # The request survives a wrong guess: the right passphrase still works.
        assert (await _sign_in(client, login, PASSPHRASE)).status_code == 302


async def test_the_lockout_ends_with_its_window(tmp_path: Path) -> None:
    clock = Clock()
    async with served(_owner(tmp_path, clock=clock)) as client:
        registered = await _register(client)
        login = await _start(client, registered["client_id"], _pkce()[1])
        for _ in range(MAX_FAILURES):
            await _sign_in(client, login, "wrong wrong wrong")
        assert (await _sign_in(client, login, PASSPHRASE)).status_code == 429
        clock.now += FAILURE_WINDOW + 1
        login = await _start(client, registered["client_id"], _pkce()[1])
        assert (await _sign_in(client, login, PASSPHRASE)).status_code == 302


async def test_a_correct_passphrase_forgets_earlier_failures(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        for _ in range(MAX_FAILURES - 1):
            login = await _start(client, registered["client_id"], _pkce()[1])
            await _sign_in(client, login, "wrong wrong wrong")
        login = await _start(client, registered["client_id"], _pkce()[1])
        assert (await _sign_in(client, login, PASSPHRASE)).status_code == 302
        # The count started over, so a few more wrong guesses do not lock.
        login = await _start(client, registered["client_id"], _pkce()[1])
        for _ in range(MAX_FAILURES - 1):
            assert (await _sign_in(client, login, "wrong wrong wrong")).status_code == 401


async def test_denying_is_allowed_even_while_locked_out(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        login = await _start(client, registered["client_id"], _pkce()[1])
        for _ in range(MAX_FAILURES):
            await _sign_in(client, login, "wrong wrong wrong")
        denied = await client.post("/login", data={"request": _request_id(login), "action": "deny"})
        assert denied.status_code == 302
        assert parse_qs(urlsplit(denied.headers["location"]).query)["error"] == ["access_denied"]


async def test_the_app_name_on_the_sign_in_page_is_escaped(tmp_path: Path) -> None:
    owner = _owner(tmp_path)
    async with served(owner) as client:
        response = await client.post(
            "/register",
            json={"client_name": "<script>alert(1)</script>", "redirect_uris": [CALLBACK]},
        )
        assert response.status_code == 201
        login = await _start(client, response.json()["client_id"], _pkce()[1])
        page = await client.get(login)
        assert "<script>alert(1)</script>" not in page.text
        assert "&lt;script&gt;" in page.text


# ─── codes ──────────────────────────────────────────────────────────────


async def test_a_wrong_pkce_verifier_gets_no_tokens(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        verifier, challenge = _pkce()
        code = await _code(client, registered, challenge)
        wrong = await _token_post(client, registered, code, code_verifier=_pkce()[0])
        assert wrong.status_code == 400
        assert wrong.json()["error"] == "invalid_grant"
        # A failed attempt does not burn the code for the right verifier.
        right = await _token_post(client, registered, code, code_verifier=verifier)
        assert right.status_code == 200, right.text


async def test_a_code_does_not_work_for_another_redirect_uri(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        verifier, challenge = _pkce()
        code = await _code(client, registered, challenge)
        response = await _token_post(
            client,
            registered,
            code,
            code_verifier=verifier,
            redirect_uri="https://evil.example.net/cb",
        )
        assert response.status_code == 400


async def test_a_code_belongs_to_the_client_it_was_issued_to(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        first = await _register(client)
        second = await _register(client)
        verifier, challenge = _pkce()
        code = await _code(client, first, challenge)
        stolen = await _token_post(client, second, code, code_verifier=verifier)
        assert stolen.status_code == 400
        assert stolen.json()["error"] == "invalid_grant"


async def test_an_unknown_code_is_refused(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        response = await _token_post(client, registered, "made-up", code_verifier="v" * 43)
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"


async def test_a_code_expires(tmp_path: Path) -> None:
    clock = Clock()
    async with served(_owner(tmp_path, clock=clock)) as client:
        registered = await _register(client)
        verifier, challenge = _pkce()
        code = await _code(client, registered, challenge)
        clock.now += 6 * 60
        response = await _token_post(client, registered, code, code_verifier=verifier)
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"


async def test_an_unsupported_grant_is_refused(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        response = await client.post(
            "/token", data={"grant_type": "password", "client_id": registered["client_id"]}
        )
        assert response.status_code == 400
        assert "access_token" not in response.json()


async def test_no_identity_assertion_is_trusted(tmp_path: Path) -> None:
    owner = _owner(tmp_path)
    with pytest.raises(TokenError) as refused:
        await owner.exchange_identity_assertion(_client(), None)  # type: ignore[arg-type]
    assert refused.value.error == "unsupported_grant_type"


async def test_a_code_the_provider_never_issued_cannot_be_exchanged(tmp_path: Path) -> None:
    owner = _owner(tmp_path)
    client = _client()
    await owner.register_client(client)
    unknown = AuthorizationCode(
        code="abc",
        scopes=[],
        expires_at=owner._clock() + 60,
        client_id="c1",
        code_challenge="c" * 43,
        redirect_uri=AnyUrl(CALLBACK),
        redirect_uri_provided_explicitly=True,
        resource=RESOURCE,
    )
    with pytest.raises(TokenError) as refused:
        await owner.exchange_authorization_code(client, unknown)
    assert refused.value.error == "invalid_grant"


# ─── tokens ─────────────────────────────────────────────────────────────


async def test_an_access_token_lapses_and_a_refresh_token_replaces_it(tmp_path: Path) -> None:
    clock = Clock()
    async with served(_owner(tmp_path, clock=clock, access_token_ttl=60)) as client:
        registered = await _register(client)
        tokens, _ = await _tokens(client, registered)
        assert tokens["expires_in"] == 60
        assert (await _initialize(client, tokens["access_token"])).status_code == 200
        clock.now += 61
        assert (await _initialize(client, tokens["access_token"])).status_code == 401
        # Lapsing took the pair with it, so the refresh token is gone as well.
        refreshed = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": registered["client_id"],
            },
        )
        assert refreshed.status_code == 400


async def test_a_refresh_token_expires(tmp_path: Path) -> None:
    clock = Clock()
    owner = _owner(tmp_path, clock=clock, refresh_token_ttl=100)
    async with served(owner) as client:
        registered = await _register(client)
        tokens, _ = await _tokens(client, registered)
        clock.now += 101
        refreshed = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": registered["client_id"],
            },
        )
        assert refreshed.status_code == 400
        assert refreshed.json()["error"] == "invalid_grant"
        assert owner._refresh == {}


async def test_a_refresh_token_belongs_to_its_client(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        first = await _register(client)
        second = await _register(client)
        tokens, _ = await _tokens(client, first)
        stolen = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": second["client_id"],
            },
        )
        assert stolen.status_code == 400
        # The owner's own client can still use it.
        mine = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": first["client_id"],
            },
        )
        assert mine.status_code == 200


async def test_a_made_up_or_malformed_bearer_is_refused(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        for header in ["Bearer ", "Basic abc", "Bearer not.a.real.token", "bearer"]:
            response = await client.post(
                "/mcp",
                headers={"Authorization": header, "Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert response.status_code == 401, header


async def test_revoking_the_access_token_ends_the_refresh_token_too(tmp_path: Path) -> None:
    async with served(_owner(tmp_path)) as client:
        registered = await _register(client)
        tokens, _ = await _tokens(client, registered)
        revoked = await client.post(
            "/revoke",
            data={
                "token": tokens["access_token"],
                "client_id": registered["client_id"],
                "client_secret": "",
            },
        )
        assert revoked.status_code == 200, revoked.text
        assert (await _initialize(client, tokens["access_token"])).status_code == 401
        refreshed = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": registered["client_id"],
            },
        )
        assert refreshed.status_code == 400


async def test_a_token_minted_for_another_resource_is_refused(tmp_path: Path) -> None:
    owner = _owner(tmp_path)
    async with served(owner) as client:
        registered = await _register(client)
        tokens, _ = await _tokens(client, registered)
        assert (await _initialize(client, tokens["access_token"])).status_code == 200
        for record in owner._access.values():
            record["resource"] = "https://other.example.com/mcp"
        assert (await _initialize(client, tokens["access_token"])).status_code == 401


async def test_tokens_are_issued_for_the_servers_own_resource(tmp_path: Path) -> None:
    owner = _owner(tmp_path)
    async with served(owner) as client:
        registered = await _register(client)
        tokens, _ = await _tokens(client, registered)
        verified = await owner.load_access_token(tokens["access_token"])
        assert verified is not None
        assert verified.resource == RESOURCE
        assert verified.subject == "owner"
        assert verified.client_id == registered["client_id"]


# ─── persistence ────────────────────────────────────────────────────────


async def test_the_state_file_is_private_and_a_restart_drops_lapsed_tokens(tmp_path: Path) -> None:
    clock = Clock()
    async with served(_owner(tmp_path, clock=clock, access_token_ttl=60)) as client:
        registered = await _register(client)
        tokens, _ = await _tokens(client, registered)
    path = tmp_path / "oauth.json"
    if sys.platform != "win32":
        # Windows chmod only toggles read-only; mode bits always read 0o666.
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    clock.now += 61
    restarted = _owner(tmp_path, clock=clock, access_token_ttl=60)
    assert await restarted.load_access_token(tokens["access_token"]) is None
    assert await restarted.get_client(registered["client_id"]) is not None
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["clients"][0]["client_id"] == registered["client_id"]


async def test_a_missing_state_directory_is_created(tmp_path: Path) -> None:
    owner = OwnerAuthorizationServer(
        PASSPHRASE,
        issuer_url=PUBLIC + "/",
        resource=RESOURCE,
        state_path=tmp_path / "deep" / "er" / "oauth.json",
    )
    assert owner.issuer_url == PUBLIC
    await owner.register_client(_client())
    assert (tmp_path / "deep" / "er" / "oauth.json").exists()


async def test_without_a_state_path_nothing_is_written(tmp_path: Path) -> None:
    owner = OwnerAuthorizationServer(PASSPHRASE, issuer_url=PUBLIC, resource=RESOURCE)
    await owner.register_client(_client())
    assert list(tmp_path.iterdir()) == []


# ─── building the server ────────────────────────────────────────────────


def test_an_authenticated_server_needs_a_public_url(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="public_url"):
        build_server(Fleet(_unused), auth=_owner(tmp_path))


def test_a_server_without_auth_serves_no_oauth_routes() -> None:
    server = build_server(Fleet(_unused))
    paths = {getattr(route, "path", "") for route in server.streamable_http_app().routes}
    assert "/login" not in paths
    assert "/register" not in paths
