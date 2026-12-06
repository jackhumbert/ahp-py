"""The command line: what it refuses to start with, and what it builds."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from ahp_mcp.cli import _is_loopback, _secret, build, parse_args

ENDPOINT = "ws://127.0.0.1:9/ahp"
PUBLIC = "https://mcp.example.com"


def _args(tmp_path: Path, *extra: str) -> list[str]:
    return ["--endpoint", ENDPOINT, "--state", str(tmp_path / "oauth.json"), *extra]


def _refused(tmp_path: Path, *extra: str, env: pytest.MonkeyPatch | None = None) -> str:
    with pytest.raises(SystemExit) as stopped:
        build(parse_args(_args(tmp_path, *extra)))
    return str(stopped.value)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [
        "AHP_MCP_ENDPOINT",
        "AHP_MCP_ENDPOINT_TOKEN",
        "AHP_MCP_OWNER_PASSPHRASE",
        "AHP_MCP_PUBLIC_URL",
    ]:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("bind", "loopback"),
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("localhost", True),
        ("0.0.0.0", False),
        ("192.0.2.10", False),
        ("mcp.example.com", False),
    ],
)
def test_which_binds_are_loopback(bind: str, loopback: bool) -> None:
    assert _is_loopback(bind) is loopback


def test_secrets_come_from_a_file_before_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AHP_MCP_OWNER_PASSPHRASE", "from the environment")
    assert _secret("AHP_MCP_OWNER_PASSPHRASE", None) == "from the environment"
    file = tmp_path / "secret"
    file.write_text("from a file\n", encoding="utf-8")
    assert _secret("AHP_MCP_OWNER_PASSPHRASE", file) == "from a file"
    file.write_text("  \n", encoding="utf-8")
    assert _secret("AHP_MCP_OWNER_PASSPHRASE", file) is None
    monkeypatch.delenv("AHP_MCP_OWNER_PASSPHRASE")
    assert _secret("AHP_MCP_OWNER_PASSPHRASE", None) is None


def test_the_endpoint_is_required(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="--endpoint"):
        build(parse_args(["--state", str(tmp_path / "s.json")]))


def test_the_endpoint_may_come_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AHP_MCP_ENDPOINT", ENDPOINT)
    _, where = build(parse_args(["--no-auth", "--state", str(tmp_path / "s.json")]))
    assert where == "http://127.0.0.1:8765/mcp"


def test_a_non_loopback_bind_needs_allow_remote(tmp_path: Path) -> None:
    assert "--allow-remote" in _refused(tmp_path, "--bind", "0.0.0.0", "--no-auth")


def test_no_auth_is_only_for_loopback_even_when_remote_is_allowed(tmp_path: Path) -> None:
    refused = _refused(tmp_path, "--bind", "0.0.0.0", "--allow-remote", "--no-auth")
    assert "--no-auth" in refused


def test_session_config_must_be_a_json_object(tmp_path: Path) -> None:
    assert "JSON object" in _refused(tmp_path, "--session-config", "[1]", "--no-auth")


def test_serving_with_auth_needs_a_public_url_and_a_passphrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AHP_MCP_OWNER_PASSPHRASE", "a long enough passphrase")
    assert "--public-url" in _refused(tmp_path)
    monkeypatch.delenv("AHP_MCP_OWNER_PASSPHRASE")
    assert "AHP_MCP_OWNER_PASSPHRASE" in _refused(tmp_path, "--public-url", PUBLIC)


def test_a_short_passphrase_is_a_clean_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AHP_MCP_OWNER_PASSPHRASE", "short")
    assert "at least 12" in _refused(tmp_path, "--public-url", PUBLIC)


async def test_the_built_app_is_authenticated_and_names_its_connector_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AHP_MCP_OWNER_PASSPHRASE", "a long enough passphrase")
    app, where = build(
        parse_args(
            _args(
                tmp_path,
                "--public-url",
                PUBLIC + "/",
                "--allow-redirect",
                "https://app.example.com/*",
            )
        )
    )
    assert where == f"{PUBLIC}/mcp"
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=PUBLIC) as client:
            unauthorized = await client.post("/mcp", json={})
            assert unauthorized.status_code == 401
            refused = await client.post(
                "/register",
                json={"client_name": "Other", "redirect_uris": ["https://evil.example.net/cb"]},
            )
            assert refused.status_code == 400


def test_the_passphrase_may_come_from_a_file(tmp_path: Path) -> None:
    file = tmp_path / "pass"
    file.write_text("a long enough passphrase\n", encoding="utf-8")
    _, where = build(
        parse_args(_args(tmp_path, "--public-url", PUBLIC, "--passphrase-file", str(file)))
    )
    assert where == f"{PUBLIC}/mcp"


def test_the_defaults_are_loopback_and_a_state_file_under_the_users_state_dir() -> None:
    args = parse_args(["--endpoint", ENDPOINT])
    assert args.bind == "127.0.0.1"
    assert args.port == 8765
    assert args.state.name == "oauth.json"
    assert args.state.parent.name == "ahp-mcp"
    assert args.allow_redirect == []
    assert args.session_config == {}
