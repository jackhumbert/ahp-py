"""`elicitation/create` forms -> the host's `request_input`, and the answers back."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ahp_host.provider.base import InputOutcome, InputRequest, UserMessage

from ahp_host_acp import elicitation
from ahp_host_acp.provider import AcpProvider, AcpSession, AgentSpec

from .fakes import FAKE_AGENT, RecordingSink, context

FORM: dict[str, Any] = {
    "mode": "form",
    "message": "A few things first",
    "requestedSchema": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "title": "Name",
                "description": "What to call you",
                "maxLength": 40,
            },
            "tone": {
                "type": "string",
                "oneOf": [
                    {"const": "warm", "title": "Warm", "description": "Friendly"},
                    {"const": "dry", "title": "Dry"},
                ],
            },
            "size": {"type": "string", "enum": ["s", "m"]},
            "count": {"type": "integer", "minimum": 1, "maximum": 4, "default": 2},
            "ratio": {"type": "number"},
            "ok": {"type": "boolean", "default": True},
            "tags": {
                "type": "array",
                "items": {"type": "string", "enum": ["a", "b", "c"]},
                "maxItems": 2,
            },
        },
        "required": ["name", "tone"],
    },
}


def _submitted(kind: str, value: Any) -> dict[str, Any]:
    return {"state": "submitted", "value": {"kind": kind, "value": value}}


def test_elicitation_form_becomes_one_question_per_field() -> None:
    request = elicitation.input_request(FORM, key="k")
    assert request is not None
    assert (request.message, request.key) == ("A few things first", "k")
    by_id = {q.id: q for q in request.questions}
    assert list(by_id) == ["name", "tone", "size", "count", "ratio", "ok", "tags"]
    name = by_id["name"]
    assert (name.kind, name.message) == ("text", "What to call you")
    assert dict(name.extra) == {"title": "Name", "required": True, "max": 40}
    tone = by_id["tone"]
    assert tone.kind == "single-select"
    assert list(tone.options) == [
        {"id": "warm", "label": "Warm", "description": "Friendly"},
        {"id": "dry", "label": "Dry"},
    ]
    assert dict(tone.extra) == {"required": True, "allowFreeformInput": False}
    assert list(by_id["size"].options) == [{"id": "s", "label": "s"}, {"id": "m", "label": "m"}]
    assert by_id["size"].message == "size"  # no title or description: the field's name
    assert (by_id["count"].kind, dict(by_id["count"].extra)) == (
        "integer",
        {"min": 1, "max": 4, "defaultValue": 2},
    )
    assert by_id["ratio"].kind == "number"
    assert (by_id["ok"].kind, dict(by_id["ok"].extra)) == ("boolean", {"defaultValue": True})
    tags = by_id["tags"]
    assert (tags.kind, len(tags.options), dict(tags.extra)) == (
        "multi-select",
        3,
        {"max": 2, "allowFreeformInput": False},
    )


def test_elicitation_not_shown_unless_whole_form_is_known() -> None:
    assert elicitation.input_request({"mode": "url", "url": "https://example.com"}) is None
    assert (
        elicitation.input_request({"mode": "form", "requestedSchema": {"properties": {}}}) is None
    )
    odd = {
        "mode": "form",
        "requestedSchema": {"properties": {"a": {"type": "string"}, "b": {"type": "_x"}}},
    }
    assert elicitation.input_request(odd) is None
    free = {
        "mode": "form",
        "requestedSchema": {"properties": {"t": {"type": "array", "items": {"type": "string"}}}},
    }
    assert elicitation.input_request(free) is None  # a multi-select with no choices


def test_elicitation_answers_become_content() -> None:
    outcome = InputOutcome(
        "accept",
        {
            "name": _submitted("text", "Sam"),
            "tone": _submitted("selected", "dry"),
            "count": _submitted("number", 3.0),
            "ratio": _submitted("number", 0.5),
            "ok": _submitted("boolean", False),
            "tags": _submitted("selected-many", ["a", "c"]),
            "size": {"state": "skipped"},
        },
    )
    assert elicitation.response(FORM, outcome) == {
        "action": "accept",
        "content": {
            "name": "Sam",
            "tone": "dry",
            "count": 3,
            "ratio": 0.5,
            "ok": False,
            "tags": ["a", "c"],
        },
    }
    half = InputOutcome("accept", {"count": _submitted("number", 2.5)})
    assert elicitation.response(FORM, half) == {"action": "accept", "content": {}}  # not an integer
    assert elicitation.response(FORM, InputOutcome("decline")) == {"action": "decline"}
    assert elicitation.response(FORM, InputOutcome("cancel")) == {"action": "cancel"}


class _AnsweringSink(RecordingSink):
    def __init__(self, outcome: InputOutcome | None) -> None:
        super().__init__()
        self.outcome = outcome
        self.asked: list[InputRequest] = []

    async def request_input(self, request: InputRequest) -> InputOutcome:
        self.asked.append(request)
        if self.outcome is None:
            raise asyncio.CancelledError  # the turn ended with the form open
        return self.outcome


async def _session(root: Path) -> AcpSession:
    spec = AgentSpec(FAKE_AGENT, env={"FAKE_ACP_LOG": str(root / "agent.log")})
    return await AcpProvider(root, spec).create_session(context(root))


async def _elicit(session: AcpSession, form: dict[str, Any], sink: RecordingSink) -> Any:
    await session.send_user_message(UserMessage(text="elicit " + json.dumps(form)), sink)
    return json.loads("".join(str(e[1]) for e in sink.events if e[0] == "text"))


async def test_elicitation_round_trip_through_the_agent(tmp_path: Path) -> None:
    session = await _session(tmp_path)
    try:
        caps = RecordingSink()
        await session.send_user_message(UserMessage(text="caps"), caps)
        sent = json.loads("".join(str(e[1]) for e in caps.events if e[0] == "text"))
        assert sent["elicitation"] == {"form": {}}  # forms only, no URL mode

        sink = _AnsweringSink(InputOutcome("accept", {"name": _submitted("text", "Sam")}))
        assert await _elicit(session, FORM, sink) == {
            "action": "accept",
            "content": {"name": "Sam"},
        }
        assert [q.id for q in sink.asked[0].questions][:2] == ["name", "tone"]

        assert await _elicit(session, FORM, _AnsweringSink(InputOutcome("decline"))) == {
            "action": "decline"
        }
        assert await _elicit(session, FORM, _AnsweringSink(None)) == {"action": "cancel"}

        unknown = _AnsweringSink(InputOutcome("accept"))
        assert await _elicit(session, {"mode": "url", "url": "https://example.com"}, unknown) == {
            "action": "cancel"
        }
        assert unknown.asked == []  # never shown
    finally:
        await session.aclose()
