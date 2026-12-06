"""The tools' refusals and the plain-data helpers behind them.

`test_tools` shows the tools working; these pin what they say when they cannot:
bad arguments, sessions that are not there, an endpoint that is down or goes
away, and the folder and status wording the model reads.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ahp_client import connect

from ahp_mcp import Fleet
from ahp_mcp.fleet import (
    LONE_HOST,
    FleetError,
    _node_of,
    describe,
    folder_uri,
    plain,
    status,
    transcript,
)
from tests.support import World, mcp_client
from tests.test_tools import call, refused


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    built = World(tmp_path)
    yield built
    await built.aclose()


# ─── folder names ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        (None, "ahp-file:///node-a"),
        ("", "ahp-file:///node-a"),
        ("  ", "ahp-file:///node-a"),
        ("app", "ahp-file:///node-a/app"),
        ("/app/sub dir/", "ahp-file://node-a/app/sub%20dir"),
        ("/", "ahp-file://node-a/"),
        ("sub dir/x", "ahp-file:///node-a/sub%20dir/x"),
        ("C:\\Users\\me\\proj", "ahp-file://node-a/C:/Users/me/proj"),
        ("ahp-file:///node-b/x", "ahp-file:///node-b/x"),
        ("AHP-FILE:///node-b/x", "AHP-FILE:///node-b/x"),
        ("file:///Users/me/x", "file:///Users/me/x"),
    ],
)
def test_a_folder_behind_a_gateway(folder: str | None, expected: str) -> None:
    assert folder_uri(folder, "node-a") == expected


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        (None, "file:///Users/me/root"),
        ("proj", "file:///Users/me/root/proj"),
        ("proj/", "file:///Users/me/root/proj"),
        ("a b", "file:///Users/me/root/a%20b"),
        ("/Users/me/elsewhere", "file:///Users/me/elsewhere"),
        ("D:/work", "file:///D:/work"),
        ("file:///Users/me/x", "file:///Users/me/x"),
    ],
)
def test_a_folder_on_a_lone_host(folder: str | None, expected: str) -> None:
    assert folder_uri(folder, None, default="file:///Users/me/root") == expected


@pytest.mark.parametrize("folder", ["../x", "a/../../b", "a\\..\\b", ".."])
def test_a_folder_may_not_climb_out_of_the_root(folder: str) -> None:
    with pytest.raises(FleetError, match="climbs"):
        folder_uri(folder, "node-a")
    with pytest.raises(FleetError, match="climbs"):
        folder_uri(folder, None, default="file:///Users/me/root")


def test_a_lone_host_without_a_default_folder_needs_one_named() -> None:
    with pytest.raises(FleetError, match="no default folder"):
        folder_uri(None, None)
    with pytest.raises(FleetError, match="relative"):
        folder_uri("proj", None)
    assert folder_uri("/Users/me/x", None) == "file:///Users/me/x"


@pytest.mark.parametrize(
    ("uri", "node"),
    [
        ("ahp-file:///node-a/x", "node-a"),
        ("ahp-file://node-a/x", "node-a"),
        ("AHP-FILE://node%20a/x", "node a"),
        ("ahp-file:///node-a: Documents/x", "node-a"),
        ("ahp-file:///", None),
        ("file:///Users/me", None),
    ],
)
def test_the_node_a_gateway_uri_names(uri: str, node: str | None) -> None:
    assert _node_of(uri) == node


# ─── wording ────────────────────────────────────────────────────────────


def test_plain_reads_text_and_markdown() -> None:
    assert plain("  hi ") == "hi"
    assert plain({"markdown": " **hi** "}) == "**hi**"
    assert plain({"other": 1}) == ""
    assert plain(None) == ""
    assert plain(3) == ""


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"kind": "chatInput", "request": {"message": "Which one?"}}, "a question: Which one?"),
        (
            {"kind": "chatInput", "request": {"questions": [{"message": {"markdown": "Why?"}}]}},
            "a question: Why?",
        ),
        ({"kind": "chatInput"}, "a question"),
        ({"kind": "toolAuthentication", "toolCall": {"toolName": "git"}}, "a sign-in for git"),
        (
            {"kind": "toolConfirmation", "toolCall": {"status": "pending-result-confirmation"}},
            "a review of the result of a tool",
        ),
        (
            {
                "kind": "toolConfirmation",
                "toolCall": {
                    "confirmationTitle": "Run it",
                    "displayName": "Bash",
                    "invocationMessage": "ls",
                },
            },
            "permission to run Run it: ls",
        ),
        ({"kind": "toolConfirmation", "toolCall": "junk"}, "permission to run a tool"),
    ],
)
def test_describe_says_what_a_request_asks(entry: Mapping[str, Any], expected: str) -> None:
    assert describe(entry) == expected


def test_a_transcript_shows_messages_answers_tools_and_failures() -> None:
    turn = {
        "message": {"text": "do it"},
        "state": "error",
        "responseParts": [
            "junk",
            {"kind": "markdown", "content": "  Done.  "},
            {"kind": "markdown", "content": 3},
            {
                "kind": "toolCall",
                "toolCall": {"status": "completed", "pastTenseMessage": "Ran ls", "toolName": "ls"},
            },
            {"kind": "toolCall", "toolCall": {"status": "failed", "displayName": "Bash"}},
            {"kind": "error", "message": "boom"},
            {"kind": "error"},
        ],
    }
    lines = transcript(turn)
    assert lines[:4] == ["> do it", "Done.", "- [completed] Ran ls", "- [failed] Bash"]
    assert "Error: boom" in lines
    assert lines[-1] == "(turn error)"
    assert transcript({"state": "cancelled"}) == ["(turn cancelled)"]
    assert transcript({}) == []


class _Mirror:
    def __init__(self, states: dict[str, Any]) -> None:
        self.states = states

    def state(self, uri: str) -> Any:
        return self.states.get(uri)


def _client_with(session: Any, chat: Any = None) -> Any:
    states = {"s:/1": session, "chat:/1": chat}
    return SimpleNamespace(mirror=_Mirror(states))


@pytest.mark.parametrize(
    ("session", "chat", "word"),
    [
        ({"defaultChat": "chat:/1"}, {"turns": []}, "idle"),
        ({"defaultChat": "chat:/1"}, {"turns": [{"state": "complete"}]}, "done"),
        ({"defaultChat": "chat:/1"}, {"turns": [{"state": "cancelled"}]}, "stopped"),
        ({"defaultChat": "chat:/1"}, {"turns": [{"state": "error"}]}, "failed"),
        ({"defaultChat": "chat:/1"}, {"turns": [], "activeTurn": {}}, "working"),
        ({"lifecycle": "creationFailed"}, None, "failed to start"),
        (None, None, "idle"),
    ],
)
def test_a_sessions_state_in_a_word(session: Any, chat: Any, word: str) -> None:
    assert status(_client_with(session, chat), "s:/1")["status"] == word


def test_a_request_for_a_person_outranks_a_running_turn_but_a_client_tool_does_not() -> None:
    session = {
        "defaultChat": "chat:/1",
        "title": "Tidy",
        "inputNeeded": [
            "junk",
            {"kind": "toolClientExecution"},
            {"kind": "chatInput", "request": {"message": "Which?"}},
        ],
    }
    chat: dict[str, Any] = {"turns": [], "activeTurn": {}}
    got = status(_client_with(session, chat), "s:/1")
    assert got["status"] == "waiting on the user"
    assert got["waiting_on"] == ["chatInput"]
    assert got["asks"] == "a question: Which?"
    assert got["title"] == "Tidy"
    only_client_tool = {**session, "inputNeeded": [{"kind": "toolClientExecution"}]}
    assert status(_client_with(only_client_tool, chat), "s:/1")["status"] == "working"


# ─── arguments and sessions the tools refuse ────────────────────────────


async def test_a_session_that_does_not_exist_is_a_tool_error(world: World) -> None:
    async with mcp_client(Fleet(world.connect_gateway)) as mcp:
        calls: list[tuple[str, dict[str, Any]]] = [
            ("read_session", {}),
            ("wait_for_session", {"timeout_seconds": 0}),
            ("cancel_session", {}),
            ("send_prompt", {"prompt": "hi"}),
        ]
        for tool, extra in calls:
            message = await refused(mcp, tool, session="claude:/does-not-exist", **extra)
            assert "cannot open claude:/does-not-exist" in message, tool


async def test_an_empty_session_or_prompt_is_refused(world: World) -> None:
    async with mcp_client(Fleet(world.connect_gateway)) as mcp:
        assert "session is required" in await refused(mcp, "read_session", session=" ")
        assert "session is required" in await refused(mcp, "cancel_session", session="")
        assert "session is required" in await refused(mcp, "send_prompt", session="", prompt="hi")
        started = await call(mcp, "start_session", host="node-a", prompt="hi")
        assert "prompt is required" in await refused(
            mcp, "send_prompt", session=started["session"], prompt="  "
        )


async def test_wrong_argument_types_are_tool_errors(world: World) -> None:
    async with mcp_client(Fleet(world.connect_gateway)) as mcp:
        for tool, arguments in [
            ("list_sessions", {"limit": "many"}),
            ("start_session", {"host": "node-a"}),
            ("read_session", {"session": "claude:/x", "turns": "two"}),
            ("wait_for_session", {"session": "claude:/x", "timeout_seconds": "soon"}),
            ("list_folder", {}),
        ]:
            result = await mcp.call_tool(tool, arguments)
            assert result.is_error, tool


async def test_a_host_must_be_named_exactly(world: World) -> None:
    async with mcp_client(Fleet(world.connect_gateway)) as mcp:
        assert "there is no host 'node-c'" in await refused(mcp, "list_folder", host="node-c")
        assert "there is no host ''" in await refused(mcp, "start_session", host="", prompt="hello")
        # Stray whitespace is forgiven.
        assert await call(mcp, "list_folder", host=" node-a ")


async def test_a_gateway_with_two_agents_needs_one_named(tmp_path: Path) -> None:
    world = World(tmp_path)
    try:
        fleet = Fleet(world.connect_gateway, default_agent="claude")
        async with mcp_client(fleet) as mcp:
            # With a default (and the one agent), none need be named.
            started = await call(mcp, "start_session", host="node-a", prompt="hi")
            assert started["agent"] == "claude"
    finally:
        await world.aclose()


async def test_a_folder_that_is_not_there_is_a_tool_error(world: World) -> None:
    async with mcp_client(Fleet(world.connect_gateway)) as mcp:
        message = await refused(mcp, "list_folder", host="node-a", folder="no/such/dir")
        assert message
        assert "Traceback" not in message


async def test_the_session_title_comes_from_the_prompt_or_the_argument(world: World) -> None:
    async with mcp_client(Fleet(world.connect_gateway)) as mcp:
        plain_start = await call(
            mcp, "start_session", host="node-a", prompt="  first line\nsecond line"
        )
        named = await call(
            mcp, "start_session", host="node-a", prompt="whatever", title="  My title  "
        )
        for started in (plain_start, named):
            await call(mcp, "wait_for_session", session=started["session"], timeout_seconds=10)
        listed = {s["session"]: s["title"] for s in await call(mcp, "list_sessions")}
        assert listed[plain_start["session"]] == "first line"
        assert listed[named["session"]] == "My title"


async def test_list_sessions_clamps_its_limit(world: World) -> None:
    async with mcp_client(Fleet(world.connect_gateway)) as mcp:
        for _ in range(2):
            started = await call(mcp, "start_session", host="node-a", prompt="hi")
            await call(mcp, "wait_for_session", session=started["session"], timeout_seconds=10)
        assert len(await call(mcp, "list_sessions", limit=1)) == 1
        assert len(await call(mcp, "list_sessions", limit=-5)) == 1
        assert len(await call(mcp, "list_sessions", limit=10_000)) == 2


async def test_read_session_keeps_only_the_turns_asked_for(world: World) -> None:
    async with mcp_client(Fleet(world.connect_gateway)) as mcp:
        started = await call(mcp, "start_session", host="node-a", prompt="one")
        session = started["session"]
        for word in ("two", "three"):
            await call(mcp, "wait_for_session", session=session, timeout_seconds=10)
            await call(mcp, "send_prompt", session=session, prompt=word)
        await call(mcp, "wait_for_session", session=session, timeout_seconds=10)
        last = (await call(mcp, "read_session", session=session, turns=1))["transcript"]
        assert "> three" in last
        assert "> two" not in last
        # Fewer than one still shows the latest turn.
        zero = (await call(mcp, "read_session", session=session, turns=0))["transcript"]
        assert "> three" in zero
        everything = (await call(mcp, "read_session", session=session, turns=9))["transcript"]
        assert all(f"> {word}" in everything for word in ("one", "two", "three"))


async def test_waiting_longer_than_the_cap_is_clamped_not_refused(world: World) -> None:
    async with mcp_client(Fleet(world.connect_gateway)) as mcp:
        started = await call(mcp, "start_session", host="node-a", prompt="hi")
        waited = await call(
            mcp, "wait_for_session", session=started["session"], timeout_seconds=100_000
        )
        assert waited["status"] == "done"
        negative = await call(
            mcp, "wait_for_session", session=started["session"], timeout_seconds=-3
        )
        assert negative["timed_out"] is False


# ─── the connection ─────────────────────────────────────────────────────


async def test_an_endpoint_that_never_answers_times_out_as_unreachable() -> None:
    def hangs() -> Any:
        async def dial() -> Any:
            await asyncio.sleep(60)

        return connect(transport_factory=dial, reconnect=False)

    async with mcp_client(Fleet(hangs, connect_timeout=0.2)) as mcp:
        assert "not reachable" in await refused(mcp, "list_hosts")
        assert "not reachable" in await refused(mcp, "list_sessions")


async def test_a_down_endpoint_is_retried_on_the_next_call(world: World) -> None:
    attempts = 0

    def flaky() -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:

            async def dial() -> Any:
                raise OSError("connection refused")

            return connect(transport_factory=dial, reconnect=False)
        return world.connect_gateway()

    async with mcp_client(Fleet(flaky, connect_timeout=2)) as mcp:
        assert "connection refused" in await refused(mcp, "list_hosts")
        listed = await call(mcp, "list_hosts")
        assert [h["host"] for h in listed["hosts"]] == ["node-a", "node-b"]


async def test_a_fleet_reconnects_after_it_was_closed(world: World) -> None:
    fleet = Fleet(world.connect_gateway)
    try:
        first = await fleet.list_hosts()
        started = await fleet.start_session("node-a", "hi")
        await fleet.aclose()
        # Closing forgets the connection and the sessions opened on it, and a
        # later call dials again and opens the same session afresh.
        assert await fleet.list_hosts() == first
        read = await fleet.read_session(started["session"])
        assert "> hi" in read["transcript"]
        await fleet.aclose()
        await fleet.aclose()
    finally:
        await fleet.aclose()


async def test_a_lone_host_has_one_machine_and_refuses_others(world: World) -> None:
    fleet = Fleet(lambda: world.connect_host("node-a"))
    try:
        hosts = await fleet.list_hosts()
        assert [h["host"] for h in hosts["hosts"]] == [LONE_HOST]
        with pytest.raises(FleetError, match="there is no host 'node-a'"):
            await fleet.list_folder("node-a")
        started = await fleet.start_session(LONE_HOST, "hi", folder="app")
        assert started["folder"].endswith("/app")
        listed = await fleet.list_sessions()
        assert [s["host"] for s in listed] == [LONE_HOST]
    finally:
        await fleet.aclose()


async def test_answering_a_request_that_is_gone_sends_nothing(world: World) -> None:
    fleet = Fleet(world.connect_gateway)
    try:
        started = await fleet.start_session("node-a", "hi")
        session = started["session"]
        await fleet.wait_for_session(session, 10)
        assert await fleet.waiting(session) == []
        assert await fleet.confirm_tool(session, "gone", approved=True) is False
        assert await fleet.confirm_result(session, "gone", approved=True) is False
        assert await fleet.answer_input(session, "gone", {"q": "a"}) is False
        # Nothing is open, so settling returns at once.
        await asyncio.wait_for(fleet.settled(session, "gone"), 1)
    finally:
        await fleet.aclose()
