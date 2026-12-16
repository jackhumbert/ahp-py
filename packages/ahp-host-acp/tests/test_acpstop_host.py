"""A client's stop through a real host: unchanged by default, a grace period only when set."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ahp_host import TURN_STOPPING, Host, LoopbackSingleUserPolicy

from ahp_host_acp.provider import AcpProvider, AgentSpec

from .fakes import FAKE_AGENT
from .hosting import Wire, connect, open_session, shut, state


def _provider(tmp_path: Path, grace: float | None) -> AcpProvider:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return AcpProvider(ws, AgentSpec(FAKE_AGENT, cancel_grace_s=grace))


def _action_types(wire: Wire, chat: str) -> list[str]:
    return [
        str(f["params"]["action"]["type"])
        for f in wire.frames
        if f.get("method") == "action" and f["params"].get("channel") == chat
    ]


async def _start_and_cancel(wire: Wire, chat: str) -> None:
    await wire.dispatch(
        chat,
        {
            "type": "chat/turnStarted",
            "turnId": "t1",
            "startedAt": "1970-01-01T00:00:01.000Z",
            "message": {"text": "stopworking", "origin": {"kind": "user"}},
        },
    )

    def ready() -> bool:
        parts = (state(wire.host, chat).get("activeTurn") or {}).get("responseParts", [])
        return "ready" in "".join(str(p.get("content", "")) for p in parts)

    assert await wire.until(ready)
    await wire.dispatch(chat, {"type": "chat/turnCancelled", "turnId": "t1", "duration": 1})


def _rejections(wire: Wire) -> list[Any]:
    return [
        f["params"].get("rejectionReason")
        for f in wire.frames
        if f.get("method") == "action"
        and f["params"]["action"]["type"] == "chat/turnCancelled"
        and f["params"].get("rejectionReason")
    ]


async def test_by_default_a_client_stop_is_accepted_and_ends_the_turn(tmp_path: Path) -> None:
    host = Host(_provider(tmp_path, None), LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        chat = await open_session(wire, "acp:/s", "acp")
        await _start_and_cancel(wire, chat)
        assert await wire.until(lambda: state(host, chat).get("activeTurn") is None)
        [turn] = state(host, chat)["turns"]
        assert turn["state"] == "cancelled"
        assert _rejections(wire) == []
        types = _action_types(wire, chat)
        assert types.count("chat/turnCancelled") == 1  # the client's own, applied
        assert "chat/turnComplete" not in types
        activity = (state(host, "acp:/s") or {}).get("activity")
        assert activity != "Stopping"
    finally:
        await shut(host, wire, serving)


async def test_with_cancel_grace_s_the_stop_is_rejected_then_the_host_cancels(
    tmp_path: Path,
) -> None:
    host = Host(_provider(tmp_path, 30.0), LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        chat = await open_session(wire, "acp:/s", "acp")
        await _start_and_cancel(wire, chat)
        assert await wire.until(lambda: bool(_rejections(wire)))
        assert _rejections(wire) == [TURN_STOPPING]
        assert await wire.until(lambda: state(host, chat).get("activeTurn") is None, timeout=15)
        [turn] = state(host, chat)["turns"]
        assert turn["state"] == "cancelled"
        completed = [
            p
            for p in turn["responseParts"]
            if p.get("kind") == "toolCall" and p["toolCall"].get("status") == "completed"
        ]
        assert completed  # the tool call that was running when the stop came finished
    finally:
        await shut(host, wire, serving)
