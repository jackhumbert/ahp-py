"""`MessageAnnotationsAttachment`: resolving the annotations for the provider.

The attachment names a channel and, optionally, annotation ids. The host
supplies the annotations as they were when the turn started
(`UserMessage.attached_annotations`), and reads only the annotations channel of
the session that owns the chat the message was sent to: any other URI would let
a message pull in a session its sender may not see.
"""

from __future__ import annotations

from typing import Any

import pytest

from ahp_host.core import Host, LoopbackSingleUserPolicy
from ahp_host.provider import EchoProvider, EchoSession
from ahp_host.provider.base import AgentSessionContext, TurnSink, UserMessage

from .hosting import Wire, connect, finished, open_session, shut, state, turn_started

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Recording(EchoSession):
    def __init__(self, context: AgentSessionContext, delay: float = 0.0) -> None:
        super().__init__(context, delay=delay)
        self.messages: list[UserMessage] = []

    async def send_user_message(self, message: UserMessage, sink: TurnSink) -> None:
        self.messages.append(message)
        await super().send_user_message(message, sink)


class RecordingProvider(EchoProvider):
    def __init__(self, delay: float = 0.0) -> None:
        super().__init__()
        self.sessions: list[Recording] = []
        self._delay = delay

    async def create_session(self, context: AgentSessionContext) -> Recording:
        session = Recording(context, delay=self._delay)
        self.sessions.append(session)
        return session


def _attaching(channel: str, **extra: Any) -> dict[str, Any]:
    return {"type": "annotations", "resource": channel, "label": "Review", **extra}


async def _annotate(wire: Wire, uri: str, *ids: str) -> str:
    """Give the session's annotations channel one annotation per id; return its URI."""
    channel = f"{uri}/annotations"
    await wire.request("subscribe", {"channel": channel})
    for ident in ids:
        await wire.dispatch(
            channel,
            {
                "type": "annotations/set",
                "annotation": {
                    "id": ident,
                    "origin": {"session": uri},
                    "resource": "file:///src/x.py",
                    "resolved": False,
                    "entries": [{"id": "e1", "text": f"note {ident}"}],
                },
            },
        )
    ready = await wire.until(lambda: len(state(wire.host, channel)["annotations"]) == len(ids))
    assert ready, state(wire.host, channel)
    return channel


async def _send(wire: Wire, host: Host, chat: str, turn: str, **message: Any) -> None:
    await wire.dispatch(chat, turn_started(turn, "see review", **message))
    assert await wire.until(lambda: finished(host, chat, turn))


async def test_every_annotation_when_no_ids_are_named() -> None:
    provider = RecordingProvider()
    host = Host(provider, LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        uri = "echo:/ann-att-1"
        chat = await open_session(wire, uri)
        channel = await _annotate(wire, uri, "a1", "a2")
        await _send(wire, host, chat, "t1", attachments=[_attaching(channel)])
        [attached] = provider.sessions[0].messages[-1].attached_annotations
        assert (attached.resource, attached.label, attached.available) == (
            channel,
            "Review",
            True,
        )
        assert [a["id"] for a in attached.annotations] == ["a1", "a2"]
        assert attached.annotations[0]["entries"] == [{"id": "e1", "text": "note a1"}]
        assert attached.missing == ()
    finally:
        await shut(host, wire, serving)


async def test_named_ids_select_and_removed_ones_are_missing() -> None:
    provider = RecordingProvider()
    host = Host(provider, LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        uri = "echo:/ann-att-2"
        chat = await open_session(wire, uri)
        channel = await _annotate(wire, uri, "a1", "a2", "a3")
        await _send(
            wire, host, chat, "t1", attachments=[_attaching(channel, annotationIds=["a3", "gone"])]
        )
        [attached] = provider.sessions[0].messages[-1].attached_annotations
        assert [a["id"] for a in attached.annotations] == ["a3"]
        assert attached.missing == ("gone",)
        assert attached.available
    finally:
        await shut(host, wire, serving)


async def test_an_empty_id_list_means_none() -> None:
    provider = RecordingProvider()
    host = Host(provider, LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        uri = "echo:/ann-att-3"
        chat = await open_session(wire, uri)
        channel = await _annotate(wire, uri, "a1")
        await _send(wire, host, chat, "t1", attachments=[_attaching(channel, annotationIds=[])])
        [attached] = provider.sessions[0].messages[-1].attached_annotations
        assert attached.annotations == ()
        assert attached.missing == ()
        assert attached.available
    finally:
        await shut(host, wire, serving)


async def test_another_sessions_channel_gives_nothing() -> None:
    provider = RecordingProvider()
    host = Host(provider, LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        mine = "echo:/ann-att-4"
        theirs = "echo:/ann-att-5"
        chat = await open_session(wire, mine)
        await open_session(wire, theirs)
        other = await _annotate(wire, theirs, "secret")
        assert state(host, other)["annotations"]
        await _send(wire, host, chat, "t1", attachments=[_attaching(other)])
        [attached] = provider.sessions[0].messages[-1].attached_annotations
        assert attached.resource == other
        assert attached.available is False
        assert attached.annotations == ()
        # Not rejected: the turn ran.
        assert finished(host, chat, "t1")
    finally:
        await shut(host, wire, serving)


@pytest.mark.parametrize("target", ["ahp-chat:/not-an-annotations-channel", "ahp-annotations:/x"])
async def test_a_channel_of_another_kind_or_unknown_gives_nothing(target: str) -> None:
    provider = RecordingProvider()
    host = Host(provider, LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        chat = await open_session(wire, "echo:/ann-att-6")
        await _send(wire, host, chat, "t1", attachments=[_attaching(target)])
        [attached] = provider.sessions[0].messages[-1].attached_annotations
        assert (attached.available, attached.annotations) == (False, ())
    finally:
        await shut(host, wire, serving)


async def test_later_edits_do_not_change_what_was_resolved() -> None:
    provider = RecordingProvider()
    host = Host(provider, LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        uri = "echo:/ann-att-7"
        chat = await open_session(wire, uri)
        channel = await _annotate(wire, uri, "a1")
        await _send(wire, host, chat, "t1", attachments=[_attaching(channel)])
        [attached] = provider.sessions[0].messages[-1].attached_annotations
        await wire.dispatch(
            channel,
            {
                "type": "annotations/entrySet",
                "annotationId": "a1",
                "entry": {"id": "e2", "text": "later"},
            },
        )
        assert await wire.until(lambda: len(state(host, channel)["annotations"][0]["entries"]) == 2)
        assert [e["id"] for e in attached.annotations[0]["entries"]] == ["e1"]
    finally:
        await shut(host, wire, serving)


async def test_a_queued_message_is_resolved_when_it_runs() -> None:
    provider = RecordingProvider(delay=0.3)
    host = Host(provider, LoopbackSingleUserPolicy())
    wire, serving = await connect(host)
    try:
        uri = "echo:/ann-att-8"
        chat = await open_session(wire, uri)
        channel = await _annotate(wire, uri, "a1")
        await wire.dispatch(chat, turn_started("t1", "busy"))
        assert await wire.until(lambda: state(host, chat).get("activeTurn") is not None)
        await wire.dispatch(
            chat,
            {
                "type": "chat/pendingMessageSet",
                "kind": "queued",
                "id": "q1",
                "message": {
                    "text": "then this",
                    "origin": {"kind": "user"},
                    "attachments": [_attaching(channel)],
                },
            },
        )
        assert await wire.until(lambda: len(state(host, chat).get("turns", [])) == 2, timeout=10)
        [attached] = provider.sessions[0].messages[-1].attached_annotations
        assert [a["id"] for a in attached.annotations] == ["a1"]
        assert provider.sessions[0].messages[-1].text == "then this"
    finally:
        await shut(host, wire, serving)
