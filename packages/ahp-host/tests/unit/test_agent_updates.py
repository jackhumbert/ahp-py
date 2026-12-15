"""Agent updates: delivered only to opted-in subscribers, live and in a replay, and no state."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from ahp_protocol.ext.agent_update import AGENT_UPDATE, AGENT_UPDATES_CAPABILITY

from ahp_host.core.sequencer import Sequencer
from ahp_host.core.turn import ActionTurnSink
from ahp_host.provider.base import ReportsAgentMeta

pytestmark = pytest.mark.anyio

CHAT = "chat://one"
TURN = {"id": "t1", "responseParts": []}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass(eq=False)
class FakeSubscriber:
    client_id: str
    extensions: frozenset[str] = frozenset()
    messages: list[Any] = field(default_factory=list)

    def enqueue(self, message: Any) -> None:
        self.messages.append(message)


def _types(subscriber: FakeSubscriber) -> list[str]:
    return [m["params"]["action"]["type"] for m in subscriber.messages]


async def _setup() -> tuple[Sequencer, ActionTurnSink, FakeSubscriber, FakeSubscriber]:
    sequencer = Sequencer()
    await sequencer.register_channel(CHAT, {"turns": [], "activeTurn": dict(TURN)}, "chat")
    opted = FakeSubscriber("a", frozenset({AGENT_UPDATES_CAPABILITY}))
    stock = FakeSubscriber("b")
    await sequencer.subscribe(opted, CHAT)
    await sequencer.subscribe(stock, CHAT)
    return sequencer, ActionTurnSink(sequencer, CHAT, "t1"), opted, stock


async def test_an_update_goes_only_to_an_opted_in_subscriber_and_changes_no_state() -> None:
    sequencer, sink, opted, stock = await _setup()
    before = sequencer.state_of(CHAT)
    assert isinstance(sink, ReportsAgentMeta)
    await sink.agent_update({"sessionUpdate": "_acme/progress", "done": 1})
    assert _types(opted) == [AGENT_UPDATE]
    assert opted.messages[0]["params"]["action"] == {
        "type": AGENT_UPDATE,
        "turnId": "t1",
        "update": {"sessionUpdate": "_acme/progress", "done": 1},
    }
    assert stock.messages == []
    assert sequencer.state_of(CHAT) == before


async def test_a_replay_leaves_an_update_out_for_a_stock_subscriber() -> None:
    sequencer, sink, opted, stock = await _setup()
    start = sequencer.server_seq
    await sink.agent_update({"sessionUpdate": "_acme/progress"})
    await sink.text_delta("hi")
    stock_replay = await sequencer.replay(start, [CHAT], subscriber=stock)
    opted_replay = await sequencer.replay(start, [CHAT], subscriber=opted)
    assert [e["action"]["type"] for e in stock_replay["actions"]] == [
        "chat/responsePart",
        "chat/delta",
    ]
    assert [e["action"]["type"] for e in opted_replay["actions"]] == [
        AGENT_UPDATE,
        "chat/responsePart",
        "chat/delta",
    ]


async def test_meta_rides_on_the_action_that_carries_the_text() -> None:
    sequencer, sink, opted, _stock = await _setup()
    await sink.text_delta("a", meta={"k": 1})
    await sink.text_delta("b")
    await sink.reasoning_delta("c", meta={"r": 2})
    actions = [m["params"]["action"] for m in opted.messages]
    deltas = [a for a in actions if a["type"] == "chat/delta"]
    assert deltas[0]["_meta"] == {"k": 1}
    assert "_meta" not in deltas[1]
    [reasoning] = [a for a in actions if a["type"] == "chat/reasoning" and a.get("content") == "c"]
    assert reasoning["_meta"] == {"r": 2}


async def test_turn_result_meta_merges_and_a_later_call_wins() -> None:
    _sequencer, sink, _opted, _stock = await _setup()
    sink.turn_result_meta({"a": 1, "b": 1})
    sink.turn_result_meta({"b": 2})
    assert sink.complete_meta == {"a": 1, "b": 2}
