"""An agent's `_meta` and its vendor updates reach clients, through the host to a real client."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from ahp_client import AgentUpdate, Client, Delta, Reasoning, TurnCompleted, connect
from ahp_host import Host, LoopbackSingleUserPolicy
from ahp_host.provider.base import ReportsAgentMeta, UserMessage
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.ext.agent_update import AGENT_UPDATE, AGENT_UPDATES_CAPABILITY
from ahp_protocol.transport import memory_pair

from ahp_host_acp.agent import provider_from_options
from ahp_host_acp.config import ConfigError
from ahp_host_acp.provider import AcpProvider, AgentSpec
from ahp_host_acp.roots import Roots

from .fakes import FAKE_AGENT, RecordingSink, context
from .hosting import Wire, open_session, run_turn, shut, state
from .hosting import connect as raw_connect


def _provider(tmp_path: Path, **spec: Any) -> AcpProvider:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return AcpProvider(ws, AgentSpec(FAKE_AGENT, env={}, **spec))


@asynccontextmanager
async def _client(host: Host, tmp_path: Path, **options: Any) -> AsyncIterator[tuple[Client, Any]]:
    client_side, host_side = memory_pair()
    serving = asyncio.create_task(host.serve(host_side))
    try:
        async with connect(transport=client_side, **options) as client:
            session = await client.create_session(provider="acp", cwd=str(tmp_path / "ws"))
            yield client, await session.chat()
    finally:
        serving.cancel()


async def _events(chat: Any, text: str) -> list[Any]:
    return [event async for event in chat.prompt(text)]


def _tool_call(host: Host, chat_uri: str) -> Mapping[str, Any]:
    turn = state(host, chat_uri)["turns"][-1]
    [part] = [p for p in turn["responseParts"] if p["kind"] == "toolCall"]
    return part["toolCall"]  # type: ignore[no-any-return]


async def test_the_agents_meta_reaches_clients_when_kept(tmp_path: Path) -> None:
    host = Host(_provider(tmp_path, forward_agent_meta=True), LoopbackSingleUserPolicy())
    try:
        async with _client(host, tmp_path) as (_c, chat):
            events = await _events(chat, "agentmeta")
            tool = _tool_call(host, chat.uri)
    finally:
        await host.aclose()
    [reasoning] = [e for e in events if isinstance(e, Reasoning) and e.meta]
    # The ahp-py/ key the agent sent is dropped; the rest stays.
    assert reasoning.meta == {"trace": "t-1"}
    [delta] = [e for e in events if isinstance(e, Delta)]
    assert delta.meta == {"trace": "m-1"}
    # Merged across the call's updates, and the one that changed only `_meta` was published.
    assert tool["_meta"] == {"a": 1, "trace": "t-1", "b": 2, "c": 3}
    [completed] = [e for e in events if isinstance(e, TurnCompleted)]
    assert completed.meta == {"cost": {"usd": 1}}


async def test_nothing_of_the_agents_meta_is_kept_by_default(tmp_path: Path) -> None:
    host = Host(_provider(tmp_path), LoopbackSingleUserPolicy())
    try:
        async with _client(host, tmp_path) as (_c, chat):
            events = await _events(chat, "agentmeta")
            tool = _tool_call(host, chat.uri)
    finally:
        await host.aclose()
    assert all(e.meta == {} for e in events if isinstance(e, Delta | Reasoning | TurnCompleted))
    assert "_meta" not in tool


async def test_the_filter_screens_the_agents_meta_per_method(tmp_path: Path) -> None:
    seen: list[str] = []

    def meta_filter(method: str, meta: dict[str, Any]) -> dict[str, Any]:
        seen.append(method)
        return {} if method == "session/update:agent_message_chunk" else meta

    host = Host(
        _provider(tmp_path, forward_agent_meta=True, meta_filter=meta_filter),
        LoopbackSingleUserPolicy(),
    )
    try:
        async with _client(host, tmp_path) as (_c, chat):
            events = await _events(chat, "agentmeta")
    finally:
        await host.aclose()
    [delta] = [e for e in events if isinstance(e, Delta)]
    assert delta.meta == {}
    [completed] = [e for e in events if isinstance(e, TurnCompleted)]
    assert completed.meta == {"cost": {"usd": 1}}
    assert {
        "session/update:agent_message_chunk",
        "session/update:agent_thought_chunk",
        "session/update:tool_call",
        "session/prompt:result",
    } <= set(seen)


async def test_an_update_kind_by_prefix_reaches_an_opted_in_cand_changes_no_state(
    tmp_path: Path,
) -> None:
    host = Host(
        _provider(tmp_path, forward_update_prefixes=("_acme/",)), LoopbackSingleUserPolicy()
    )
    try:
        async with _client(host, tmp_path, agent_updates=True) as (client, chat):
            events = await _events(chat, "agentmeta")
            mirrored = client.mirror.state(chat.uri)
            hosted = state(host, chat.uri)
    finally:
        await host.aclose()
    [forwarded] = [e for e in events if isinstance(e, AgentUpdate)]
    assert forwarded.kind == "_acme/progress"
    # The update's `_meta` is the agent's: it goes on only when `forward_agent_meta` is on.
    assert forwarded.update == {"sessionUpdate": "_acme/progress", "done": 3}
    assert forwarded.turn_id == hosted["turns"][-1]["id"]
    # A kind outside the prefix is dropped; nothing the update said is in the chat's state.
    assert "_other/note" not in str(hosted)
    assert "progress" not in str(hosted)
    assert mirrored == hosted


async def test_a_forwarded_updates_meta_respects_the_filter(tmp_path: Path) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def meta_filter(method: str, meta: dict[str, Any]) -> dict[str, Any]:
        seen.append((method, dict(meta)))
        return {"kept": meta["p"]} if method == "session/update:_acme/progress" else meta

    host = Host(
        _provider(
            tmp_path,
            forward_update_prefixes=("_acme/",),
            forward_agent_meta=True,
            meta_filter=meta_filter,
        ),
        LoopbackSingleUserPolicy(),
    )
    try:
        async with _client(host, tmp_path, agent_updates=True) as (_c, chat):
            events = await _events(chat, "agentmeta")
    finally:
        await host.aclose()
    [forwarded] = [e for e in events if isinstance(e, AgentUpdate)]
    assert forwarded.update["_meta"] == {"kept": 1}
    assert ("session/update:_acme/progress", {"p": 1}) in seen


class _MetaSink(RecordingSink):
    """A sink that takes a tool call's `meta` but is not a `ReportsAgentMeta` (no agent_update)."""

    def __init__(self) -> None:
        super().__init__()
        self.metas: list[Any] = []

    async def tool_call_started(self, call_id: str, name: str, *args: Any, **kwargs: Any) -> None:
        self.metas.append(("started", kwargs.get("meta")))
        await super().tool_call_started(call_id, name, *args, **kwargs)

    async def tool_call_delta(self, call_id: str, *args: Any, **kwargs: Any) -> None:
        self.metas.append(("delta", kwargs.get("meta")))
        await super().tool_call_delta(call_id, *args, **kwargs)


async def test_a_sink_without_reports_agent_meta_gets_none_of_the_agents_meta(
    tmp_path: Path,
) -> None:
    session = await _provider(tmp_path, forward_agent_meta=True).create_session(
        context(tmp_path / "ws")
    )
    sink = _MetaSink()
    try:
        await session.send_user_message(UserMessage(text="agentmeta"), sink)
    finally:
        await session.aclose()
    assert not isinstance(sink, ReportsAgentMeta)
    assert any(kind == "started" for kind, _ in sink.metas)
    assert all(meta is None for _, meta in sink.metas)
    assert sink.result_metadata.get("mc1") is None


async def test_a_cthat_did_not_opt_in_is_never_sent_an_update(tmp_path: Path) -> None:
    host = Host(
        _provider(tmp_path, forward_update_prefixes=("_acme/",)), LoopbackSingleUserPolicy()
    )
    wire, serving = await raw_connect(host)
    try:
        assert AGENT_UPDATES_CAPABILITY in wire.initialized["_meta"]  # advertised, never required
        chat = await open_session(wire, "acp:/stock", "acp")
        await run_turn(wire, chat, "t1", "agentmeta")
        assert not any(
            f.get("params", {}).get("action", {}).get("type") == AGENT_UPDATE for f in wire.frames
        )
    finally:
        await shut(host, wire, serving)


async def test_a_ccannot_dispatch_an_agent_update(tmp_path: Path) -> None:
    host = Host(_provider(tmp_path), LoopbackSingleUserPolicy())
    spoofer, serving = await raw_connect(host)
    observer_end, host_end = memory_pair()
    watching = asyncio.create_task(host.serve(host_end))
    observer = Wire(host, observer_end)
    try:
        await observer.request(
            "initialize",
            {
                "channel": ROOT_URI,
                "clientId": "observer",
                "protocolVersions": ["1.0.0"],
                "initialSubscriptions": [ROOT_URI],
                "_meta": {AGENT_UPDATES_CAPABILITY: {}},
            },
        )
        chat = await open_session(spoofer, "acp:/spoof", "acp")
        await observer.request("subscribe", {"channel": chat})
        before = state(host, chat)
        await spoofer.dispatch(
            chat,
            {"type": AGENT_UPDATE, "turnId": "t1", "update": {"sessionUpdate": "_acme/x"}},
        )
        # Echoed to those who may see it, refused and unapplied; the dispatcher's own
        # (non-opted-in) connection is never sent the unknown action type at all.
        assert await observer.until(
            lambda: any(
                "not client-dispatchable" in str(f["params"].get("rejectionReason"))
                for f in observer.frames
                if f.get("method") == "action"
            )
        )
        assert state(host, chat) == before
    finally:
        await observer.close()
        watching.cancel()
        await shut(host, spoofer, serving)


def test_the_config_keys_are_validated(tmp_path: Path) -> None:
    roots = Roots((tmp_path,))
    provider = provider_from_options(
        {
            "command": ["agent"],
            "forward_agent_meta": True,
            "forward_update_prefixes": ["_acme/", "_acme/", "x"],
        },
        roots,
        tmp_path,
    )
    assert provider.spec.forward_agent_meta is True
    assert provider.spec.forward_update_prefixes == ("_acme/", "x")
    for bad in ({"forward_agent_meta": 1}, {"forward_update_prefixes": ["_a/", ""]}):
        with pytest.raises(ConfigError):
            provider_from_options({"command": ["agent"], **bad}, roots, tmp_path)
