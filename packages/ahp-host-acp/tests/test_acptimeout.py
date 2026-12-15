"""`AgentSpec.turn_timeout`: a turn that runs too long is cancelled, and the session lives on."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ahp_host.provider.base import UserMessage

from ahp_host_acp.agent import provider_from_options
from ahp_host_acp.config import ConfigError
from ahp_host_acp.provider import AcpProvider, AcpSession, AgentSpec
from ahp_host_acp.roots import Roots

from .fakes import FAKE_AGENT, RecordingSink, context


async def _session(tmp_path: Path, timeout: float | None, log: Path) -> AcpSession:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    spec = AgentSpec(FAKE_AGENT, env={"FAKE_ACP_LOG": str(log)}, turn_timeout=timeout)
    return await AcpProvider(ws, spec).create_session(context(ws))


async def _turn(session: AcpSession, words: str) -> RecordingSink:
    sink = RecordingSink()
    await session.send_user_message(UserMessage(text=words), sink)
    return sink


def _methods(log: Path) -> list[str]:
    return [json.loads(line)["method"] for line in log.read_text().splitlines()]


async def test_a_slow_turn_is_cancelled_and_says_why(tmp_path: Path) -> None:
    log = tmp_path / "log"
    session = await _session(tmp_path, 0.5, log)
    try:
        sink = await _turn(session, "slow")
    finally:
        await session.aclose()
    failed = [e for e in sink.events if e[0] == "failed"]
    assert failed == [
        (
            "failed",
            "The turn took longer than 0.5 seconds and was cancelled (turn_timeout).",
            "acp.turnTimeout",
        )
    ]
    assert "session/cancel" in _methods(log)


async def test_the_session_takes_the_next_turn_after_a_timeout(tmp_path: Path) -> None:
    session = await _session(tmp_path, 0.5, tmp_path / "log")
    try:
        first = await _turn(session, "slow")
        second = await _turn(session, "hello")
    finally:
        await session.aclose()
    assert [e for e in first.events if e[0] == "failed"]
    assert not [e for e in second.events if e[0] == "failed"]
    assert "".join(str(e[1]) for e in second.events if e[0] == "text")


async def test_a_turn_inside_the_deadline_is_untouched(tmp_path: Path) -> None:
    log = tmp_path / "log"
    session = await _session(tmp_path, 30, log)
    try:
        sink = await _turn(session, "hello")
    finally:
        await session.aclose()
    assert not [e for e in sink.events if e[0] == "failed"]
    assert "session/cancel" not in _methods(log)


async def test_no_timeout_by_default(tmp_path: Path) -> None:
    assert AgentSpec(FAKE_AGENT).turn_timeout is None


def test_turn_timeout_option_is_validated(tmp_path: Path) -> None:
    roots = Roots((tmp_path,))
    provider = provider_from_options({"command": ["agent"], "turn_timeout": 12}, roots, tmp_path)
    assert isinstance(provider, AcpProvider)
    assert provider.spec.turn_timeout == 12.0
    for bad in (0, -1, True, "5"):
        with pytest.raises(ConfigError):
            provider_from_options({"command": ["agent"], "turn_timeout": bad}, roots, tmp_path)


def test_turn_timeout_is_a_config_file_key(tmp_path: Path) -> None:
    from ahp_host_acp.agent import from_config

    config = tmp_path / "agent.toml"
    config.write_text('command = ["agent"]\nturn_timeout = 90\n')
    provider = from_config(config, roots=[tmp_path], state_dir=tmp_path / "state")
    assert provider.spec.turn_timeout == 90.0
