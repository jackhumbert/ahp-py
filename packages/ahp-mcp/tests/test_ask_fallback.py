"""When the MCP client cannot be asked, and what happens when it will not answer.

`test_ask` runs the prompts through a client that can show forms. These pin the
other half: clients that declared nothing, or only links, get no form and the
model is pointed elsewhere; a declined prompt sends nothing; an answer that
arrives after someone else's is reported, not lost.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import types
from pydantic import ValidationError

from ahp_mcp import Fleet
from ahp_mcp.ask import can_ask, forward, prompt_for
from tests.support import World, mcp_client
from tests.test_ask import MODES, User, accept
from tests.test_tools import call


@pytest.fixture
async def confirming(tmp_path: Path) -> AsyncIterator[World]:
    world = World(tmp_path, confirm_tools=True)
    try:
        yield world
    finally:
        await world.aclose()


def _ctx(
    elicitation: types.ElicitationCapability | str | None = "none",
    *,
    version: str | None = "2025-06-18",
    channel: bool = True,
) -> Any:
    if elicitation == "none":
        capabilities = None
    else:
        assert not isinstance(elicitation, str)
        capabilities = types.ClientCapabilities(elicitation=elicitation)
    return SimpleNamespace(
        client_capabilities=capabilities,
        protocol_version=version,
        session=SimpleNamespace(can_send_request=channel),
    )


@pytest.mark.parametrize(
    ("ctx", "expected"),
    [
        # Nothing declared at all: a client with no capabilities cannot be asked.
        (_ctx("none"), False),
        (_ctx(None), False),
        # Links only: this server asks forms.
        (_ctx(types.ElicitationCapability(url=types.UrlElicitationCapability())), False),
        # A bare `elicitation: {}` predates modes and means forms.
        (_ctx(types.ElicitationCapability()), True),
        (_ctx(types.ElicitationCapability(form=types.FormElicitationCapability())), True),
        (
            _ctx(
                types.ElicitationCapability(
                    form=types.FormElicitationCapability(), url=types.UrlElicitationCapability()
                )
            ),
            True,
        ),
        # Before 2026-07-28 a question needs a channel to the client.
        (_ctx(types.ElicitationCapability(), channel=False), False),
        # From then on it rides in the result, channel or not.
        (_ctx(types.ElicitationCapability(), version="2026-07-28", channel=False), True),
        (_ctx(types.ElicitationCapability(), version=None, channel=True), True),
        (_ctx(types.ElicitationCapability(), version=None, channel=False), False),
    ],
)
def test_which_clients_can_be_asked(ctx: Any, expected: bool) -> None:
    assert can_ask(ctx) is expected


@pytest.mark.parametrize("mode", MODES)
async def test_a_client_that_declined_the_prompt_leaves_the_session_waiting(
    confirming: World, mode: str
) -> None:
    user = User(types.ElicitResult(action="decline"), accept(decision="Allow"))
    async with mcp_client(
        Fleet(confirming.connect_gateway), elicitation_callback=user, mode=mode
    ) as mcp:
        started = await call(mcp, "start_session", host="node-a", prompt="ping")
        session = started["session"]
        declined = await call(mcp, "wait_for_session", session=session, timeout_seconds=10)
        assert declined["status"] == "waiting on the user"
        assert "declined to answer" in declined["next"]
        # Nothing went to the session: asking again shows the same question.
        await call(mcp, "wait_for_session", session=session, timeout_seconds=10)
        assert len(user.shown) == 2
        finished = await call(mcp, "wait_for_session", session=session, timeout_seconds=10)
        assert finished["status"] == "done"


async def test_a_client_without_elicitation_is_pointed_at_the_ahp_apps_everywhere(
    confirming: World,
) -> None:
    async with mcp_client(Fleet(confirming.connect_gateway)) as mcp:
        started = await call(mcp, "start_session", host="node-a", prompt="ping")
        session = started["session"]
        waited = await call(mcp, "wait_for_session", session=session, timeout_seconds=10)
        assert waited["status"] == "waiting on the user"
        # Waiting does not answer for the user, however often it is called.
        for _ in range(2):
            again = await call(mcp, "wait_for_session", session=session, timeout_seconds=0)
            assert again["status"] == "waiting on the user"
            assert "AHP apps" in again["next"]
        read = await call(mcp, "read_session", session=session)
        assert read["status"] == "waiting on the user"
        assert "transcript" in read
        assert "Allow" not in read["transcript"]
        await call(mcp, "cancel_session", session=session)


async def test_an_answer_that_lost_the_race_is_reported_and_sends_nothing(
    confirming: World,
) -> None:
    fleet = Fleet(confirming.connect_gateway)
    try:
        started = await fleet.start_session("node-a", "ping")
        session = started["session"]
        waited = await fleet.wait_for_session(session, 10)
        assert waited["status"] == "waiting on the user"
        (entry,) = await fleet.waiting(session)
        prompt = prompt_for({**entry, "id": "answered-elsewhere"})
        assert prompt is not None
        said = await forward(fleet, session, prompt, prompt.schema(decision="Allow"))
        assert "answered somewhere else" in said
        # The real request is still open.
        assert (await fleet.wait_for_session(session, 0))["status"] == "waiting on the user"
        await fleet.cancel_session(session)
    finally:
        await fleet.aclose()


def test_a_request_without_an_id_or_of_an_unknown_kind_is_not_a_form() -> None:
    assert prompt_for({"kind": "toolConfirmation", "toolCall": {}}) is None
    assert prompt_for({"id": "e", "kind": "somethingNew"}) is None
    assert prompt_for({"id": "e", "kind": "toolConfirmation", "toolCall": "junk"}) is None
    assert prompt_for({"id": "e", "kind": "chatInput", "request": "junk"}) is None
    assert prompt_for({"id": "e", "kind": "chatInput", "request": {"questions": []}}) is None


def test_a_question_this_server_cannot_render_is_left_for_an_ahp_app() -> None:
    def entry(*questions: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "e",
            "kind": "chatInput",
            "request": {"id": "r", "questions": list(questions)},
        }

    assert prompt_for(entry({"id": "q", "kind": "colour-picker", "message": "?"})) is None
    assert prompt_for(entry({"kind": "text", "message": "no id"})) is None
    assert prompt_for(entry({"id": "q", "kind": "single-select", "options": []})) is None
    # One unrenderable question spoils the whole form: half an answer is worse.
    fine = {"id": "a", "kind": "text", "message": "ok"}
    assert prompt_for(entry(fine, {"id": "b", "kind": "mystery"})) is None


def test_a_result_review_is_a_keep_or_discard_form() -> None:
    entry = {
        "id": "e",
        "kind": "toolConfirmation",
        "toolCall": {
            "status": "pending-result-confirmation",
            "displayName": "Bash",
            "pastTenseMessage": "Ran ls",
        },
    }
    prompt = prompt_for(entry, session_title="tidy")
    assert prompt is not None
    assert prompt.kind == "result"
    assert prompt.message.startswith("A session (tidy) wants you to review what Bash did")
    assert "Ran ls" in prompt.message
    assert prompt.schema.model_validate({"decision": "Keep the result"})
    with pytest.raises(ValidationError):
        prompt.schema.model_validate({"decision": "Maybe"})


def test_a_long_tool_input_is_cut_and_a_form_label_is_never_repeated() -> None:
    entry = {
        "id": "e",
        "kind": "toolConfirmation",
        "toolCall": {
            "toolName": "write",
            "toolInput": {"text": "x" * 2000},
            "options": [
                {"id": "one", "label": "Allow", "kind": "approve"},
                {"id": "two", "label": "Allow", "kind": "approve"},
                {"id": "three", "kind": "deny"},
                {"label": "no id, skipped"},
                "junk",
            ],
        },
    }
    prompt = prompt_for(entry)
    assert prompt is not None
    assert prompt.message.endswith("...")
    assert len(prompt.message) < 800
    assert prompt.decisions == {
        "Allow": ("one", True),
        "Allow (2)": ("two", True),
        "three": ("three", False),
    }


def test_a_small_uri_only_input_is_not_shown_but_a_json_string_is_tidied() -> None:
    base = {"id": "e", "kind": "toolConfirmation"}
    uri_only = prompt_for(
        {**base, "toolCall": {"toolName": "t", "toolInput": {"uri": "file:///x"}}}
    )
    assert uri_only is not None
    assert "file:///x" not in uri_only.message
    text = prompt_for({**base, "toolCall": {"toolName": "t", "toolInput": '{"a":1}'}})
    assert text is not None
    assert '"a": 1' in text.message
    raw = prompt_for({**base, "toolCall": {"toolName": "t", "toolInput": "ls -la"}})
    assert raw is not None
    assert raw.message.endswith("ls -la")
