"""The model-responses extension: names, reducer (upstream's test, ported), helpers, validation."""

from __future__ import annotations

import copy
import re
from typing import Any

import pytest

from ahp_protocol.ext import model_responses as mr
from ahp_protocol.ext.model_responses import (
    initial_model_response_state,
    is_hidden,
    is_model_response_uri,
    model_response_reducer,
    new_model_response_uri,
    supports_model_responses,
    utility_model,
    validate_create_params,
)
from ahp_protocol.reducers import REDUCERS

RUNNING: dict[str, Any] = {"status": "running"}


def apply(state: Any, actions: list[dict[str, Any]]) -> Any:
    for action in actions:
        state = model_response_reducer(state, action)
    return state


def md(part_id: str, content: str) -> dict[str, Any]:
    return {"kind": "markdown", "id": part_id, "content": content}


def rs(part_id: str, content: str, **extra: Any) -> dict[str, Any]:
    return {"kind": "reasoning", "id": part_id, "content": content, **extra}


def tool_call(call_id: str = "tc1", name: str = "get_weather") -> dict[str, Any]:
    return {
        "kind": "toolCall",
        "toolCall": {"toolCallId": call_id, "toolName": name, "input": {"city": "Seattle"}},
    }


# ─── names ───────────────────────────────────────────────────────────────────


def test_names() -> None:
    assert mr.MODEL_RESPONSE_CHANNEL_SCHEME == "x-model-response"
    assert mr.CREATE_MODEL_RESPONSE_METHOD == "x-createModelResponse"
    assert mr.MODEL_RESPONSES_META_KEY == "x-modelResponses"
    assert mr.MODEL_IS_HIDDEN_META_KEY == "x-isHidden"
    assert mr.AGENT_UTILITY_MODEL_META_KEY == "x-utilityModel"
    assert mr.ALL_ACTION_TYPES == (
        "x-modelResponse/part",
        "x-modelResponse/delta",
        "x-modelResponse/reasoning",
        "x-modelResponse/lifecycleChanged",
    )
    assert mr.TOOL_MODES == ("auto", "required", "none")
    assert (mr.REQUESTER_CLIENT, mr.REQUESTER_EXTENSION, mr.REQUESTER_MCP_SERVER) == (
        "client",
        "extension",
        "mcpServer",
    )
    assert (
        mr.ERROR_RATE_LIMITED,
        mr.ERROR_QUOTA_EXCEEDED,
        mr.ERROR_TIMEOUT,
        mr.ERROR_INVALID_TOOL_CALL,
    ) == (
        "rateLimited",
        "quotaExceeded",
        "timeout",
        "invalidToolCall",
    )
    assert (
        mr.STOP_END_TURN,
        mr.STOP_MAX_OUTPUT_TOKENS,
        mr.STOP_TOOL_CALLS,
        mr.STOP_CONTENT_FILTERED,
    ) == (
        "endTurn",
        "maxOutputTokens",
        "toolCalls",
        "contentFiltered",
    )


def test_every_wire_name_uses_the_reserved_x_prefix() -> None:
    names = [
        mr.MODEL_RESPONSE_CHANNEL_SCHEME,
        mr.CREATE_MODEL_RESPONSE_METHOD,
        mr.MODEL_RESPONSES_META_KEY,
        mr.MODEL_IS_HIDDEN_META_KEY,
        mr.AGENT_UTILITY_MODEL_META_KEY,
        *mr.ALL_ACTION_TYPES,
    ]
    assert all(name.startswith("x-") for name in names)


def test_the_reducer_is_not_routed_by_uri_scheme() -> None:
    assert len(REDUCERS) == 11
    assert "x-model-response" not in REDUCERS


# ─── reducer (model-responses.test.ts) ───────────────────────────────────────


def test_appends_markdown_reasoning_and_tool_call_parts_in_order() -> None:
    initial = initial_model_response_state()
    reasoning = rs("r1", "", startedAt="2026-12-03T10:00:00.000Z")
    parts = [reasoning, md("p1", "Checking"), tool_call()]
    snapshot = copy.deepcopy(initial)
    nxt = apply(initial, [{"type": "x-modelResponse/part", "part": p} for p in parts])
    assert nxt == {"parts": parts, "lifecycle": RUNNING}
    assert initial == snapshot


def test_streams_interleaved_parts_by_id_and_records_timing() -> None:
    initial = {"parts": [rs("r1", ""), md("p1", "Hel"), rs("r2", "Second")], "lifecycle": RUNNING}
    nxt = apply(
        initial,
        [
            {"type": "x-modelResponse/delta", "partId": "p1", "content": "lo"},
            {
                "type": "x-modelResponse/reasoning",
                "partId": "r1",
                "content": "Think",
                "startedAt": "2026-12-03T10:00:00.000Z",
            },
            {"type": "x-modelResponse/reasoning", "partId": "r1", "content": "ing"},
            {"type": "x-modelResponse/delta", "partId": "p1", "content": "!"},
            {"type": "x-modelResponse/reasoning", "partId": "r1", "content": "", "duration": 1200},
            {
                "type": "x-modelResponse/reasoning",
                "partId": "r2",
                "content": " pass",
                "duration": 0,
            },
        ],
    )
    assert nxt == {
        "parts": [
            rs("r1", "Thinking", startedAt="2026-12-03T10:00:00.000Z", duration=1200),
            md("p1", "Hello!"),
            rs("r2", "Second pass", duration=0),
        ],
        "lifecycle": RUNNING,
    }


def test_ignores_deltas_for_unknown_ids_or_mismatched_kinds() -> None:
    initial = {
        "parts": [md("p1", "Answer"), rs("r1", "Thought"), tool_call()],
        "lifecycle": RUNNING,
    }
    nxt = apply(
        initial,
        [
            {"type": "x-modelResponse/delta", "partId": "missing", "content": "x"},
            {"type": "x-modelResponse/delta", "partId": "r1", "content": "x"},
            {"type": "x-modelResponse/delta", "partId": "tc1", "content": "x"},
            {"type": "x-modelResponse/reasoning", "partId": "missing", "content": "x"},
            {"type": "x-modelResponse/reasoning", "partId": "p1", "content": "x", "duration": 5},
            {"type": "x-modelResponse/reasoning", "partId": "tc1", "content": "x"},
        ],
    )
    assert nxt is initial


def test_completes_with_stop_reason_usage_and_continuation() -> None:
    initial = {"parts": [tool_call()], "lifecycle": RUNNING}
    lifecycle = {
        "status": "completed",
        "reason": "toolCalls",
        "usage": {"inputTokens": 412, "outputTokens": 38, "model": "small-model"},
        "continuation": "opaque-provider-state",
    }
    nxt = model_response_reducer(
        initial, {"type": "x-modelResponse/lifecycleChanged", "lifecycle": lifecycle}
    )
    assert nxt == {"parts": initial["parts"], "lifecycle": lifecycle}
    assert initial["lifecycle"] == RUNNING


def test_ignores_streaming_actions_once_completed() -> None:
    initial = {
        "parts": [md("p1", "Done"), rs("r1", "Why")],
        "lifecycle": {"status": "completed", "reason": "endTurn"},
    }
    nxt = apply(
        initial,
        [
            {"type": "x-modelResponse/part", "part": md("p2", "Late")},
            {"type": "x-modelResponse/delta", "partId": "p1", "content": " late"},
            {
                "type": "x-modelResponse/reasoning",
                "partId": "r1",
                "content": " late",
                "duration": 10,
            },
        ],
    )
    assert nxt is initial


def test_keeps_prior_parts_on_failure_and_ignores_later_streaming() -> None:
    initial = {"parts": [md("p1", "Partial")], "lifecycle": RUNNING}
    error = {"errorType": "rateLimited", "message": "Too many requests"}
    failed = model_response_reducer(
        initial,
        {
            "type": "x-modelResponse/lifecycleChanged",
            "lifecycle": {"status": "failed", "error": error},
        },
    )
    later = apply(
        failed,
        [
            {"type": "x-modelResponse/delta", "partId": "p1", "content": " more"},
            {"type": "x-modelResponse/part", "part": md("p2", "Late")},
            {"type": "x-modelResponse/reasoning", "partId": "p1", "content": "x"},
        ],
    )
    assert later is failed
    assert failed["parts"] == initial["parts"]
    assert failed["lifecycle"] == {"status": "failed", "error": error}


def test_unknown_action_types_return_the_same_state() -> None:
    initial = {"parts": [md("p1", "Hi")], "lifecycle": RUNNING}
    assert model_response_reducer(initial, {"type": "x-modelResponse/nonExistentAction"}) is initial
    assert model_response_reducer(initial, {}) is initial


def test_reducer_never_mutates_its_input() -> None:
    initial = {"parts": [md("p1", "Hel"), rs("r1", "a")], "lifecycle": RUNNING}
    snapshot = copy.deepcopy(initial)
    apply(
        initial,
        [
            {"type": "x-modelResponse/delta", "partId": "p1", "content": "lo"},
            {"type": "x-modelResponse/reasoning", "partId": "r1", "content": "b", "duration": 3},
            {"type": "x-modelResponse/part", "part": md("p2", "x")},
        ],
    )
    assert initial == snapshot


def test_part_ids_compare_with_js_strict_equality() -> None:
    initial = {"parts": [md("1", "a")], "lifecycle": RUNNING}
    assert (
        model_response_reducer(
            initial, {"type": "x-modelResponse/delta", "partId": 1, "content": "b"}
        )
        is initial
    )


# ─── wire shapes and helpers ─────────────────────────────────────────────────

MODEL: dict[str, Any] = {
    "id": "small-model",
    "provider": "copilot",
    "name": "Small",
    "supportsVision": True,
    "_meta": {"x-modelResponses": {}, "x-isHidden": True},
}
AGENT: dict[str, Any] = {
    "provider": "copilot",
    "models": [MODEL],
    "_meta": {"x-utilityModel": {"id": "small-model", "config": {"thinkingLevel": "none"}}},
}


def test_new_uri_is_a_model_response_uri_and_unique() -> None:
    a, b = new_model_response_uri(), new_model_response_uri()
    assert a != b
    assert re.fullmatch(r"x-model-response:/[0-9a-f-]{36}", a)
    assert is_model_response_uri(a)


@pytest.mark.parametrize(
    "uri", ["session:/s1", "x-model-response", "", None, 3, "chat:/x-model-response:"]
)
def test_is_model_response_uri_rejects(uri: Any) -> None:
    assert not is_model_response_uri(uri)


def test_discovery_helpers() -> None:
    assert supports_model_responses(MODEL)
    assert is_hidden(MODEL)
    assert utility_model(AGENT) == {"id": "small-model", "config": {"thinkingLevel": "none"}}


@pytest.mark.parametrize(
    "info", [None, {}, {"_meta": None}, {"_meta": []}, {"_meta": {"x-modelResponses": None}}]
)
def test_discovery_helpers_tolerate_peer_data(info: Any) -> None:
    assert not supports_model_responses(info)
    assert not is_hidden(info)
    assert utility_model(info) is None


def test_presence_means_supported_even_for_empty_object() -> None:
    assert supports_model_responses({"_meta": {"x-modelResponses": {}}})
    assert not is_hidden({"_meta": {"x-modelResponses": {}, "x-isHidden": "true"}})
    assert utility_model({"_meta": {"x-utilityModel": {"config": {}}}}) is None


# ─── validate_create_params ──────────────────────────────────────────────────


def user(text: str = "hi") -> dict[str, Any]:
    return {"role": "user", "parts": [{"kind": "text", "text": text}]}


def valid(**over: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "channel": "x-model-response:/r1",
        "provider": "copilot",
        "model": {"id": "small-model"},
        "messages": [{"role": "system", "parts": [{"kind": "text", "text": "s"}]}, user()],
    }
    params.update(over)
    return params


def tool_round() -> list[dict[str, Any]]:
    return [
        user(),
        {"role": "assistant", "parts": [tool_call("c1"), tool_call("c2")]},
        {
            "role": "user",
            "parts": [
                {
                    "kind": "toolResult",
                    "toolCallId": "c1",
                    "content": [{"type": "text", "text": "ok"}],
                },
                {"kind": "toolResult", "toolCallId": "c2", "content": [], "isError": True},
            ],
        },
    ]


def test_valid_params() -> None:
    assert validate_create_params(valid()) == []
    full = valid(
        messages=tool_round(),
        tools=[{"name": "t", "inputSchema": {"type": "object"}}],
        toolMode="required",
        maxOutputTokens=256,
        requester={"kind": "extension", "id": "vscode.sample"},
    )
    assert validate_create_params(full) == []


@pytest.mark.parametrize("params", [None, [], "x"])
def test_params_must_be_an_object(params: Any) -> None:
    assert validate_create_params(params) == ["params must be an object"]


@pytest.mark.parametrize(
    "over",
    [
        {"messages": []},
        {"messages": "x"},
        {"messages": [{"role": "system", "parts": [{"kind": "text", "text": "s"}]}]},
        {"messages": [user(), {"role": "assistant", "parts": [md("p", "a")]}]},
        {
            "messages": [
                user(),
                {"role": "system", "parts": [{"kind": "text", "text": "s"}]},
                user(),
            ]
        },
        {"messages": [{"role": "user", "parts": []}]},
        {"messages": [{"role": "user"}]},
        {"messages": [{"role": "robot", "parts": [{}]}, user()]},
        {"messages": ["x"]},
    ],
)
def test_bad_conversation_shape(over: dict[str, Any]) -> None:
    assert validate_create_params(valid(**over))


def test_system_messages_first_is_allowed_repeatedly() -> None:
    sys = {"role": "system", "parts": [{"kind": "text", "text": "s"}]}
    assert validate_create_params(valid(messages=[sys, sys, user()])) == []


def test_tool_result_must_answer_an_earlier_assistant_call() -> None:
    orphan = {"kind": "toolResult", "toolCallId": "nope", "content": []}
    assert validate_create_params(valid(messages=[user(), {"role": "user", "parts": [orphan]}]))
    bad = tool_round()
    bad[2]["parts"][1]["toolCallId"] = "other"
    problems = validate_create_params(valid(messages=bad))
    assert any("answers no tool call" in p for p in problems)


def test_tool_result_answers_only_the_message_just_before() -> None:
    msgs = [
        *tool_round(),
        {"role": "assistant", "parts": [md("p", "done")]},
        {"role": "user", "parts": [{"kind": "toolResult", "toolCallId": "c1", "content": []}]},
    ]
    assert any("answers no tool call" in p for p in validate_create_params(valid(messages=msgs)))


def test_every_tool_call_needs_one_result() -> None:
    msgs = tool_round()
    msgs[2]["parts"].pop()
    assert any("no toolResult" in p for p in validate_create_params(valid(messages=msgs)))
    twice = tool_round()
    twice[2]["parts"].append(dict(twice[2]["parts"][0]))
    assert any("answered twice" in p for p in validate_create_params(valid(messages=twice)))


def test_a_tool_call_must_be_answered_by_the_next_message() -> None:
    msgs = [*tool_round()[:2], {"role": "assistant", "parts": [md("p", "more")]}, user()]
    assert any("no toolResult" in p for p in validate_create_params(valid(messages=msgs)))


@pytest.mark.parametrize("mode", ["auto", "required", "none"])
def test_tool_modes(mode: str) -> None:
    tools = [{"name": "t", "inputSchema": {"type": "object"}}]
    assert validate_create_params(valid(toolMode=mode, tools=tools)) == []


@pytest.mark.parametrize("mode", ["AUTO", "any", None, 1])
def test_bad_tool_mode(mode: Any) -> None:
    assert validate_create_params(valid(toolMode=mode))


def test_required_needs_a_tool() -> None:
    assert validate_create_params(valid(toolMode="required"))
    assert validate_create_params(valid(toolMode="required", tools=[]))


@pytest.mark.parametrize("value", [0, -1, 1.5, "3", True, None])
def test_bad_max_output_tokens(value: Any) -> None:
    assert validate_create_params(valid(maxOutputTokens=value))


def test_missing_envelope_fields() -> None:
    for key in ("channel", "provider", "model"):
        params = valid()
        del params[key]
        assert validate_create_params(params)
