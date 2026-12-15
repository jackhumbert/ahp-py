"""Router internals the end-to-end tests cannot pin down: races and faults.

These drive `_SurfaceConnection` against a scripted node link, because the
interleavings under test (two subscribes of one channel, a frame landing
mid-handshake, a node that fails to close) cannot be produced on demand by a
real host.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from typing import Any

import pytest
from ahp_protocol import AhpError, memory_pair

from ahp_gateway.core.gateway import Gateway, _Node, _SurfaceConnection
from ahp_gateway.core.node import NodeRequestHandler
from ahp_gateway.core.paging import has_more, merge_pages
from ahp_gateway.core.sequence import LinkSequence
from ahp_gateway.registry import StaticInventory


class ScriptedLink:
    """A node link whose `subscribe` replies only when the test says so."""

    def __init__(self, node_id: str = "n", fail_close: bool = False) -> None:
        self._node_id = node_id
        self.replies: asyncio.Queue[asyncio.Future[Any]] = asyncio.Queue()
        self.fail_close = fail_close
        self.closed = False
        self.notified: list[tuple[str, Mapping[str, Any]]] = []

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def handshake(self) -> Mapping[str, Any]:
        return {}

    async def request(self, method: str, params: Mapping[str, Any]) -> Any:
        reply: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        await self.replies.put(reply)
        return await reply

    def notify(self, method: str, params: Mapping[str, Any]) -> None:
        self.notified.append((method, dict(params)))

    async def frames(self) -> AsyncIterator[dict[str, Any]]:
        return
        yield {}

    def set_request_handler(self, handler: NodeRequestHandler | None) -> None:
        pass

    async def aclose(self) -> None:
        self.closed = True
        if self.fail_close:
            raise OSError("socket already gone")


class Unused:
    async def connect(self, record: Any, principal: Any) -> Any:
        raise AssertionError("not dialed in these tests")


def connection() -> _SurfaceConnection:
    gateway = Gateway(StaticInventory([]), Unused(), lambda info: None)
    _, gateway_end = memory_pair()
    conn = _SurfaceConnection(gateway, gateway_end, peer=None, headers=None, token=None)
    conn.initialized = True
    return conn


def attach(conn: _SurfaceConnection, link: ScriptedLink, channels: set[str]) -> _Node:
    node = _Node(link=link, sequence=LinkSequence(conn.clock, 0), root={})
    conn.nodes[link.node_id] = node
    conn.owners.claim(link.node_id, channels)
    return node


def action(channel: str, seq: int) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": "action",
        "params": {"channel": channel, "action": {"type": "x"}, "serverSeq": seq},
    }


def drain(conn: _SurfaceConnection) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []
    while not conn.outbox.empty():
        message = conn.outbox.get_nowait()
        assert message is not None
        sent.append(message)
    return sent


def snapshot(channel: str, from_seq: int) -> dict[str, Any]:
    return {"snapshot": {"resource": channel, "state": {"turns": []}, "fromSeq": from_seq}}


async def test_overlapping_subscribes_of_one_channel_lose_and_repeat_nothing() -> None:
    conn = connection()
    link = ScriptedLink()
    node = attach(conn, link, {"ch"})
    after_1: list[dict[str, Any]] = []
    after_2: list[dict[str, Any]] = []
    first = asyncio.create_task(conn._subscribe_channel("ch", after_1))
    reply_1 = await link.replies.get()
    second = asyncio.create_task(conn._subscribe_channel("ch", after_2))
    reply_2 = await link.replies.get()

    conn._relay(node, action("ch", 1))
    assert drain(conn) == [], "nothing may go live while a subscribe is in flight"

    reply_1.set_result(snapshot("ch", 0))
    await first
    conn._relay(node, action("ch", 2))
    assert drain(conn) == [], "the second subscribe is still in flight"

    reply_2.set_result(snapshot("ch", 0))
    await second
    assert [f["params"]["serverSeq"] for f in after_1] == [1]
    # Seq 1 was already released behind the first reply: only seq 2 is new.
    assert [f["params"]["serverSeq"] for f in after_2] == [2]

    conn._relay(node, action("ch", 3))
    assert [f["params"]["serverSeq"] for f in drain(conn)] == [3]


async def test_frames_sent_during_initialize_follow_its_reply() -> None:
    conn = connection()
    conn.initialized = False

    async def dispatch(method: str, params: Any, after: list[dict[str, Any]]) -> Any:
        conn._send({"jsonrpc": "2.0", "method": "action", "params": {"serverSeq": 9}})
        return {"serverSeq": 9}

    conn._dispatch = dispatch  # type: ignore[method-assign]
    await conn._handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    sent = drain(conn)
    assert sent[0]["id"] == 1
    assert sent[1]["method"] == "action"
    assert conn.held is None


async def test_a_channel_whose_node_left_is_refused_not_rerouted() -> None:
    conn = connection()
    attach(conn, ScriptedLink("still-here"), set())
    conn.owners.claim("gone", {"gone:/session"})
    with pytest.raises(AhpError, match="not connected"):
        conn._route({"channel": "gone:/session"})


async def test_one_node_failing_to_close_does_not_skip_the_rest() -> None:
    surface_end, gateway_end = memory_pair()
    gateway = Gateway(StaticInventory([]), Unused(), lambda info: None)
    conn = _SurfaceConnection(gateway, gateway_end, peer=None, headers=None, token=None)
    bad, good = ScriptedLink("bad", fail_close=True), ScriptedLink("good")
    attach(conn, bad, set())
    attach(conn, good, set())
    await surface_end.close()
    await conn.run()
    assert bad.closed
    assert good.closed


async def test_a_node_repeating_an_empty_cursor_ends_its_own_listing() -> None:
    async def fetch(node: str, cursor: str | None, limit: int) -> Mapping[str, Any]:
        if node == "stuck":
            return {"items": [], "nextCursor": "same"}
        return {"items": [{"resource": "ok:/1", "modifiedAt": "1"}]}

    page, positions = await merge_pages(["stuck", "ok"], {}, 10, fetch)
    assert [item["resource"] for item in page] == ["ok:/1"]
    assert not has_more(positions)


async def test_what_the_owner_streams_while_being_probed_is_not_lost() -> None:
    # A reconnect's subscribe for a channel no node has named yet: the gateway
    # asks each node in turn. An action the owner streams while the probe is
    # still asking must reach the surface behind the snapshot, not vanish.
    conn = connection()
    owner, other = ScriptedLink("a"), ScriptedLink("b")
    node_a = attach(conn, owner, set())
    attach(conn, other, set())
    after: list[dict[str, Any]] = []
    probing = asyncio.create_task(conn._subscribe_channel("ch", after))

    reply_a = await owner.replies.get()
    reply_a.set_result(snapshot("ch", 0))
    reply_b = await other.replies.get()
    # The owner's subscription is live now, and it streams before the probe
    # has heard from every node.
    conn._relay(node_a, action("ch", 1))
    assert drain(conn) == [], "held until the reply, not sent ahead of it"
    reply_b.set_result({})
    result = await probing

    assert result is not None
    assert result["resource"] == "ch"
    assert [f["params"]["serverSeq"] for f in after] == [1]
    assert conn.owners.owner_of("ch") == "a"
    # Only the node that does not have the channel is unsubscribed.
    assert owner.notified == []
    assert other.notified == [("unsubscribe", {"channel": "ch"})]


class AnsweringLink(ScriptedLink):
    """A node link that answers `authenticate` at once, taking only `accepts`."""

    def __init__(self, node_id: str, accepts: str | None = None) -> None:
        super().__init__(node_id)
        self.accepts = accepts
        self.asked: list[str] = []
        self.params: list[Mapping[str, Any]] = []

    async def request(self, method: str, params: Mapping[str, Any]) -> Any:
        self.asked.append(method)
        self.params.append(params)
        if params.get("resource") != self.accepts:
            raise AhpError(-32602, f"{self.node_id} does not protect {params.get('resource')}")
        return {}


def protecting(resource: str) -> dict[str, Any]:
    return {"agents": [{"provider": "copilot", "protectedResources": [{"resource": resource}]}]}


class SearchingLink(AnsweringLink):
    """A node that offers every kind of search."""

    @property
    def handshake(self) -> Mapping[str, Any]:
        return {"search": {"targets": ["fileNames", "fileText", "sessions", "chatMessages"]}}


async def test_a_search_of_a_chat_nobody_may_search_never_reaches_even_a_lone_node() -> None:
    """The gateway judges every chat first (it used to refuse every search for this)."""
    conn = connection()
    only = SearchingLink("mac")
    attach(conn, only, set())
    params = {
        "channel": "ahp-search:/s1",
        "query": {"text": "a", "targets": [{"kind": "chatMessages", "chats": ["ahp-chat:/c"]}]},
    }
    with pytest.raises(AhpError) as refused:
        await conn._dispatch("createSearch", params, [])
    assert refused.value.code == -32009
    assert only.asked == []


async def test_a_token_goes_only_to_the_nodes_whose_agents_ask_for_it() -> None:
    conn = connection()
    wants, other = AnsweringLink("vscode", accepts="https://api.github.com"), AnsweringLink("mac")
    attach(conn, wants, set()).root = protecting("https://api.github.com")
    attach(conn, other, set())
    params = {"channel": "ahp-root://", "resource": "https://api.github.com", "token": "t"}
    assert await conn._dispatch("authenticate", params, []) == {}
    assert wants.asked == ["authenticate"]
    assert other.asked == [], "a node that never asked for the token must not be handed it"


async def test_a_token_no_agent_advertises_is_offered_to_every_node() -> None:
    # A challenge raised live (an MCP server, a tool call) is not in any
    # agent's advertised resources; only the node that raised it takes it.
    conn = connection()
    raised, other = AnsweringLink("a", accepts="mcp:server"), AnsweringLink("b")
    attach(conn, raised, set())
    attach(conn, other, set())
    params = {"channel": "ahp-root://", "resource": "mcp:server", "token": "t"}
    assert await conn._dispatch("authenticate", params, []) == {}
    assert raised.asked == ["authenticate"]
    assert other.asked == ["authenticate"]


async def test_a_token_every_node_refuses_is_refused() -> None:
    conn = connection()
    attach(conn, AnsweringLink("a"), set())
    attach(conn, AnsweringLink("b"), set())
    params = {"channel": "ahp-root://", "resource": "nobody", "token": "t"}
    with pytest.raises(AhpError, match="does not protect"):
        await conn._dispatch("authenticate", params, [])


def targeted(session: Any, kind: str = "mcpServer") -> dict[str, Any]:
    target: dict[str, Any] = {"kind": kind, "customizationId": "mcp-1"}
    if session is not None:
        target["session"] = session
    return {"channel": "ahp-root://", "resource": "mcp:server", "token": "t", "target": target}


async def test_a_targeted_token_goes_only_to_the_node_that_owns_the_session() -> None:
    # Both nodes would take the resource; the target names one session, and a
    # token for one session's server must not be offered to the other node.
    conn = connection()
    one, two = AnsweringLink("a", accepts="mcp:server"), AnsweringLink("b", accepts="mcp:server")
    attach(conn, one, {"copilot:/s1"}).root = protecting("mcp:server")
    attach(conn, two, {"copilot:/s2"}).root = protecting("mcp:server")
    params = targeted("copilot:/s2")
    assert await conn._dispatch("authenticate", params, []) == {}
    assert one.asked == [], "a targeted token must never be broadcast"
    assert two.asked == ["authenticate"]
    assert two.params == [params], "the target reaches the node unchanged"


async def test_a_targeted_token_for_a_session_no_node_owns_is_refused_unsent() -> None:
    conn = connection()
    one, two = AnsweringLink("a", accepts="mcp:server"), AnsweringLink("b", accepts="mcp:server")
    attach(conn, one, {"copilot:/s1"})
    attach(conn, two, set())
    with pytest.raises(AhpError) as refused:
        await conn._dispatch("authenticate", targeted("copilot:/nobody"), [])
    assert refused.value.code == -32602
    assert [one.asked, two.asked] == [[], []]


async def test_a_targeted_token_for_a_session_whose_node_is_gone_is_refused_unsent() -> None:
    conn = connection()
    other = AnsweringLink("b", accepts="mcp:server")
    attach(conn, other, set())
    conn.owners.claim("departed", {"copilot:/s1"})
    with pytest.raises(AhpError) as refused:
        await conn._dispatch("authenticate", targeted("copilot:/s1"), [])
    assert refused.value.code == -32602
    assert other.asked == []


@pytest.mark.parametrize("session", [None, 7, ""])
async def test_a_target_of_an_unknown_kind_naming_no_session_is_refused_unsent(
    session: Any,
) -> None:
    conn = connection()
    one, two = AnsweringLink("a", accepts="mcp:server"), AnsweringLink("b", accepts="mcp:server")
    attach(conn, one, set())
    attach(conn, two, set())
    params = targeted(session, kind="somethingNew")
    with pytest.raises(AhpError) as refused:
        await conn._dispatch("authenticate", params, [])
    assert refused.value.code == -32602
    assert [one.asked, two.asked] == [[], []]


# None included: an explicit `target: null` is a present target, refused like the rest
# rather than broadcast as if no target were meant.
@pytest.mark.parametrize("target", ["copilot:/s1", ["copilot:/s1"], 1, None])
async def test_a_target_that_is_not_an_object_is_refused_unsent(target: Any) -> None:
    conn = connection()
    one = AnsweringLink("a", accepts="mcp:server")
    attach(conn, one, {"copilot:/s1"})
    with pytest.raises(AhpError) as refused:
        await conn._dispatch("authenticate", {**targeted("copilot:/s1"), "target": target}, [])
    assert refused.value.code == -32602
    assert one.asked == []


async def test_a_target_of_another_kind_naming_a_session_goes_to_that_sessions_node() -> None:
    # The node decides what to make of a kind the gateway does not know.
    conn = connection()
    one, two = AnsweringLink("a", accepts="mcp:server"), AnsweringLink("b", accepts="mcp:server")
    attach(conn, one, {"copilot:/s1"})
    attach(conn, two, {"copilot:/s2"})
    params = targeted("copilot:/s1", kind="somethingNew")
    assert await conn._dispatch("authenticate", params, []) == {}
    assert one.asked == ["authenticate"]
    assert two.asked == []


async def test_an_untargeted_token_still_goes_to_every_advertising_node() -> None:
    conn = connection()
    one, two = AnsweringLink("a", accepts="mcp:server"), AnsweringLink("b", accepts="mcp:server")
    attach(conn, one, {"copilot:/s1"}).root = protecting("mcp:server")
    attach(conn, two, {"copilot:/s2"}).root = protecting("mcp:server")
    params = {"channel": "ahp-root://", "resource": "mcp:server", "token": "t"}
    assert await conn._dispatch("authenticate", params, []) == {}
    assert one.asked == ["authenticate"]
    assert two.asked == ["authenticate"]


async def test_outbox_overflow_closes_that_connection_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gateway = Gateway(StaticInventory([]), Unused(), lambda info: None, outbox_limit=2)
    _, end = memory_pair()
    conn = _SurfaceConnection(gateway, end, peer=None, headers=None, token=None)
    other = _SurfaceConnection(gateway, memory_pair()[1], peer=None, headers=None, token=None)
    with caplog.at_level("WARNING"):
        for number in range(3):
            conn._send(action("c", number))
        other._send(action("c", 0))
    assert conn.overflowed
    assert "outbox full (2 frames)" in caplog.text
    assert conn.outbox.qsize() == 2
    assert conn.outbox.get_nowait() is not None
    assert conn.outbox.get_nowait() is None
    assert not other.overflowed
    assert other.outbox.qsize() == 1
    assert conn._overflow_close is not None
    await conn._overflow_close


async def test_normal_traffic_is_unaffected_by_the_bound() -> None:
    conn = connection()
    for number in range(100):
        conn._send(action("c", number))
    assert not conn.overflowed
    assert len(drain(conn)) == 100


def test_outbox_limit_must_be_positive() -> None:
    with pytest.raises(ValueError, match="outbox_limit"):
        Gateway(StaticInventory([]), Unused(), lambda info: None, outbox_limit=0)
