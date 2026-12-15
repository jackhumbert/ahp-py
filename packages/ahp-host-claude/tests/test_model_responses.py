"""One-off model calls (`ext-model-responses`) through Claude Code.

Two kinds of test. The mapping tests feed scripted SDK messages to the sink and
need nothing installed. The CLI-backed ones run the real Claude Code CLI that
the Agent SDK bundles against a local fake Messages API (`fake_anthropic.py`)
and assert on the request body the CLI actually sent: what the model is given
is the whole point of the extension, so that is the artifact checked. They
skip, with the reason, when the CLI binary is not there.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import claude_agent_sdk
import pytest
from ahp_host.provider.base import ModelInfo, ModelResponseRequest
from ahp_protocol.errors import AhpError
from ahp_protocol.ext.model_responses import (
    AGENT_UTILITY_MODEL_META_KEY,
    MODEL_IS_HIDDEN_META_KEY,
    MODEL_RESPONSES_META_KEY,
)
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock
from claude_agent_sdk import StreamEvent as SdkStreamEvent

from ahp_host_claude import model_responses
from ahp_host_claude.provider import ClaudeProvider
from ahp_host_claude.sessions import ClaudeCodeSessions
from tests.fake_anthropic import Failure, FakeAnthropic, Text, ToolUse

BUNDLED_CLI = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
needs_cli = pytest.mark.skipif(
    not BUNDLED_CLI.is_file(),
    reason=f"the Claude Code CLI bundled with claude-agent-sdk is not at {BUNDLED_CLI}",
)
MODEL = "claude-haiku-4-5"
WEATHER = {
    "name": "get_weather",
    "description": "Current weather for a city.",
    "inputSchema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


class RecordingSink:
    """A `ModelResponseSink` that writes down each call."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def part(self, part: Mapping[str, Any]) -> None:
        self.calls.append(("part", dict(part)))

    async def text_delta(self, part_id: str, content: str) -> None:
        self.calls.append(("text", part_id, content))

    async def reasoning_delta(
        self,
        part_id: str,
        content: str,
        *,
        started_at: str | None = None,
        duration: int | None = None,
    ) -> None:
        self.calls.append(("reasoning", part_id, content))

    async def complete(
        self,
        reason: str = "endTurn",
        *,
        usage: Mapping[str, Any] | None = None,
        continuation: str | None = None,
    ) -> None:
        self.calls.append(("complete", reason, usage, continuation))

    async def fail(self, error: Mapping[str, Any]) -> None:
        self.calls.append(("fail", dict(error)))

    @property
    def last(self) -> tuple[Any, ...]:
        return self.calls[-1]

    def parts(self, kind: str) -> list[dict[str, Any]]:
        return [c[1] for c in self.calls if c[0] == "part" and c[1]["kind"] == kind]


def user(*texts: str) -> dict[str, Any]:
    return {"role": "user", "parts": [{"kind": "text", "text": t} for t in texts]}


def system(text: str) -> dict[str, Any]:
    return {"role": "system", "parts": [{"kind": "text", "text": text}]}


def assistant(text: str, continuation: str | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "parts": [{"kind": "markdown", "id": "a", "content": text}],
    }
    if continuation is not None:
        message["continuation"] = continuation
    return message


def request(
    messages: Sequence[Mapping[str, Any]],
    *,
    tools: Sequence[Mapping[str, Any]] = (),
    tool_mode: str = "auto",
    max_output_tokens: int | None = None,
) -> ModelResponseRequest:
    return ModelResponseRequest(
        provider="claude",
        channel="x-model-response:/1",
        model={"id": MODEL},
        messages=list(messages),
        tools=list(tools),
        tool_mode=tool_mode,
        max_output_tokens=max_output_tokens,
    )


# --- mapping: SDK messages -> sink calls (no CLI) --------------------------------------------


def stream(*events: dict[str, Any]) -> list[Any]:
    return [SdkStreamEvent(uuid=f"e{i}", session_id="s", event=e) for i, e in enumerate(events)]


def scripted(messages: Sequence[Any], seen: list[Any] | None = None) -> Any:
    def fake_query(*, prompt: Any, options: Any) -> AsyncIterator[Any]:
        if seen is not None:
            seen.append(options)

        async def go() -> AsyncIterator[Any]:
            for message in messages:
                yield message

        return go()

    return fake_query


def result(**fields: Any) -> ResultMessage:
    defaults: dict[str, Any] = {
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": "11111111-1111-1111-1111-111111111111",
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 4, "cache_read_input_tokens": 2},
    }
    return ResultMessage(**{**defaults, **fields})


async def run_scripted(
    req: ModelResponseRequest,
    messages: Sequence[Any],
    tmp_path: Path,
    seen: list[Any] | None = None,
) -> RecordingSink:
    sink = RecordingSink()
    await model_responses.run(
        req, sink, state_dir=tmp_path / "state", query_fn=scripted(messages, seen)
    )
    return sink


async def test_streaming_maps_to_parts_deltas_reasoning_and_completion(tmp_path: Path) -> None:
    messages = [
        *stream(
            {"type": "message_start", "message": {"id": "m1"}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "hmm"},
            },
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text"}},
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "Hel"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "lo"},
            },
            {"type": "content_block_stop", "index": 1},
        ),
        AssistantMessage(
            content=[TextBlock(text="Hello")],
            model=MODEL,
            message_id="m1",
            uuid="66666666-6666-6666-6666-666666666666",
        ),
        result(),
    ]
    sink = await run_scripted(request([user("hi")]), messages, tmp_path)
    assert sink.calls[:3] == [
        ("part", {"kind": "reasoning", "id": "reasoning-1", "content": ""}),
        ("reasoning", "reasoning-1", "hmm"),
        ("reasoning", "reasoning-1", ""),
    ]
    assert sink.calls[3:6] == [
        ("part", {"kind": "markdown", "id": "text-2", "content": ""}),
        ("text", "text-2", "Hel"),
        ("text", "text-2", "lo"),
    ]
    kind, reason, usage, continuation = sink.last
    assert (kind, reason) == ("complete", "endTurn")
    assert usage == {"inputTokens": 12, "outputTokens": 4, "cacheReadTokens": 2}
    assert model_responses.decode_continuation(continuation) == (
        "11111111-1111-1111-1111-111111111111",
        "66666666-6666-6666-6666-666666666666",
    )


async def test_a_message_that_was_not_streamed_becomes_whole_parts(tmp_path: Path) -> None:
    messages = [AssistantMessage(content=[TextBlock(text="Whole")], model=MODEL), result()]
    sink = await run_scripted(request([user("hi")]), messages, tmp_path)
    assert sink.parts("markdown") == [{"kind": "markdown", "id": "text-1", "content": "Whole"}]
    assert sink.last[:2] == ("complete", "endTurn")


async def test_a_tool_call_is_reported_under_the_clients_name_and_never_run(tmp_path: Path) -> None:
    call = ToolUseBlock(id="toolu_1", name="mcp__client__get_weather", input={"city": "Oslo"})
    seen: list[Any] = []
    sink = await run_scripted(
        request([user("weather?")], tools=[WEATHER]),
        [AssistantMessage(content=[call], model=MODEL), result(stop_reason="tool_use")],
        tmp_path,
        seen,
    )
    assert sink.parts("toolCall") == [
        {
            "kind": "toolCall",
            "toolCall": {
                "toolCallId": "toolu_1",
                "toolName": "get_weather",
                "input": {"city": "Oslo"},
            },
        }
    ]
    assert sink.last[:2] == ("complete", "toolCalls")
    options = seen[0]
    denied = await options.can_use_tool("mcp__client__get_weather", {"city": "Oslo"}, None)
    assert denied.behavior == "deny"
    assert denied.interrupt is True


async def test_a_call_to_a_tool_that_was_not_offered_fails(tmp_path: Path) -> None:
    call = ToolUseBlock(id="toolu_1", name="Bash", input={})
    sink = await run_scripted(
        request([user("x")], tools=[WEATHER]),
        [AssistantMessage(content=[call], model=MODEL), result()],
        tmp_path,
    )
    assert sink.last[0] == "fail"
    assert sink.last[1]["errorType"] == "invalidToolCall"


@pytest.mark.parametrize(
    ("assistant_error", "status", "expected"),
    [
        ("rate_limit", 429, "rateLimited"),
        ("billing_error", None, "quotaExceeded"),
        ("authentication_failed", 401, "authFailed"),
        ("server_error", 529, "providerUnavailable"),
        (None, None, "providerError"),
    ],
)
async def test_errors_use_the_well_known_types(
    tmp_path: Path, assistant_error: Any, status: int | None, expected: str
) -> None:
    messages: list[Any] = []
    if assistant_error:
        messages.append(
            AssistantMessage(
                content=[TextBlock(text="API Error")], model=MODEL, error=assistant_error
            )
        )
    messages.append(result(is_error=True, result="API Error", api_error_status=status))
    sink = await run_scripted(request([user("hi")]), messages, tmp_path)
    assert sink.parts("markdown") == []
    assert sink.last[0] == "fail"
    assert sink.last[1]["errorType"] == expected


@pytest.mark.parametrize(
    ("claude_stop", "expected"),
    [("max_tokens", "maxOutputTokens"), ("refusal", "contentFiltered"), ("end_turn", "endTurn")],
)
async def test_stop_reasons(tmp_path: Path, claude_stop: str, expected: str) -> None:
    sink = await run_scripted(request([user("hi")]), [result(stop_reason=claude_stop)], tmp_path)
    assert sink.last[:2] == ("complete", expected)


async def test_the_query_is_started_with_everything_of_claude_codes_off(tmp_path: Path) -> None:
    seen: list[Any] = []
    await run_scripted(
        request([system("A"), system("B"), user("hi")], max_output_tokens=300),
        [result()],
        tmp_path,
        seen,
    )
    options = seen[0]
    assert options.system_prompt == "A\n\nB"
    assert options.tools == []
    assert options.setting_sources == []
    assert options.strict_mcp_config is True
    assert options.mcp_servers == {}
    assert options.max_turns == 1
    assert options.model == MODEL
    assert options.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "300"
    assert options.thinking == {"type": "disabled"}
    assert (tmp_path / "state" / model_responses.WORKDIR_NAME).samefile(options.cwd)


async def test_no_system_message_is_an_empty_prompt_not_the_default(tmp_path: Path) -> None:
    seen: list[Any] = []
    await run_scripted(request([user("hi")]), [result()], tmp_path, seen)
    assert seen[0].system_prompt == ""


async def test_tool_mode_none_offers_no_tools(tmp_path: Path) -> None:
    seen: list[Any] = []
    await run_scripted(
        request([user("hi")], tools=[WEATHER], tool_mode="none"), [result()], tmp_path, seen
    )
    assert seen[0].mcp_servers == {}


# --- validation and discovery ------------------------------------------------------------------


def test_tool_mode_required_is_refused() -> None:
    with pytest.raises(AhpError) as refused:
        model_responses.validate(request([user("hi")], tools=[WEATHER], tool_mode="required"), ())
    assert refused.value.code == -32602


def test_colliding_tool_names_are_refused() -> None:
    tools = [{"name": "a b"}, {"name": "a_b"}]
    with pytest.raises(AhpError):
        model_responses.validate(request([user("hi")], tools=tools), ())


def test_an_unusable_image_is_refused() -> None:
    data = {"role": "user", "parts": [{"kind": "data", "data": "AA==", "contentType": "audio/wav"}]}
    with pytest.raises(AhpError):
        model_responses.validate(request([data]), ())


def test_history_with_an_unanswered_tool_call_is_refused() -> None:
    call = {
        "role": "assistant",
        "parts": [
            {
                "kind": "toolCall",
                "toolCall": {"toolCallId": "t1", "toolName": "get_weather", "input": {}},
            }
        ],
    }
    with pytest.raises(AhpError):
        model_responses.validate(request([user("a"), call, user("again")], tools=[WEATHER]), ())


def test_continuation_tokens_round_trip() -> None:
    sid = "22222222-2222-2222-2222-222222222222"
    at = "33333333-3333-3333-3333-333333333333"
    assert model_responses.decode_continuation(model_responses.encode_continuation(sid, at)) == (
        sid,
        at,
    )
    assert model_responses.decode_continuation(model_responses.encode_continuation(sid, None)) == (
        sid,
        None,
    )
    assert model_responses.decode_continuation("garbage") is None
    assert model_responses.decode_continuation(None) is None


def test_the_plan_resumes_a_continuation_and_sends_only_the_new_message() -> None:
    token = model_responses.encode_continuation(
        "22222222-2222-2222-2222-222222222222", "33333333-3333-3333-3333-333333333333"
    )
    plan = model_responses.build_plan(
        request([system("S"), user("one"), assistant("two", token), user("three")])
    )
    assert plan.resume == "22222222-2222-2222-2222-222222222222"
    assert plan.resume_at == "33333333-3333-3333-3333-333333333333"
    assert plan.content == [{"type": "text", "text": "three"}]
    assert plan.history == ()


def test_the_plan_replays_a_history_without_a_continuation() -> None:
    plan = model_responses.build_plan(request([user("one"), assistant("two"), user("three")]))
    assert plan.resume is None
    assert len(plan.history) == 2


def models_of(agent: Any) -> list[ModelInfo]:
    return [m for m in agent.models if isinstance(m, ModelInfo)]


def test_models_are_advertised_without_hiding_any_and_the_utility_model_is_haiku() -> None:
    models = (
        ModelInfo(id="default", name="Default"),
        ModelInfo(id="opus", name="Opus"),
        ModelInfo(id="haiku", name="Haiku", meta={"resolvedModel": MODEL}),
    )
    provider = ClaudeProvider(Path.cwd(), models=models)
    agent = provider.agent
    metas = [m.meta or {} for m in models_of(agent)]
    assert all(MODEL_RESPONSES_META_KEY in meta for meta in metas)
    assert not any(MODEL_IS_HIDDEN_META_KEY in meta for meta in metas)
    assert (agent.meta or {})[AGENT_UTILITY_MODEL_META_KEY] == {"id": "haiku"}
    assert AGENT_UTILITY_MODEL_META_KEY not in (
        ClaudeProvider(Path.cwd(), models=models[:2]).agent.meta or {}
    )


async def test_the_provider_refuses_tool_mode_required_before_starting(tmp_path: Path) -> None:
    provider = ClaudeProvider(tmp_path, state_dir=tmp_path / "state")
    with pytest.raises(AhpError):
        await provider.validate_model_response(request([user("hi")], tool_mode="required"))


async def test_conversations_stored_for_model_responses_are_not_listed(tmp_path: Path) -> None:
    from claude_agent_sdk import SDKSessionInfo

    def info(sid: str, cwd: str) -> SDKSessionInfo:
        return SDKSessionInfo(session_id=sid, summary="s", last_modified=1, cwd=cwd)

    hidden = tmp_path / model_responses.WORKDIR_NAME
    sessions = ClaudeCodeSessions(
        tmp_path, list_fn=lambda: [info("a", str(tmp_path)), info("b", str(hidden))]
    )
    assert [i.session_id for i in await sessions.recent()] == ["a"]


# --- the real CLI, against a fake Messages API ----------------------------------------------------


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAnthropic]:
    if not BUNDLED_CLI.is_file():
        pytest.skip(f"the Claude Code CLI bundled with claude-agent-sdk is not at {BUNDLED_CLI}")
    server = FakeAnthropic().start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-key")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    try:
        yield server
    finally:
        server.stop()


async def call(req: ModelResponseRequest, tmp_path: Path) -> RecordingSink:
    sink = RecordingSink()
    await model_responses.run(req, sink, state_dir=tmp_path / "state")
    return sink


def texts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    return [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]


@needs_cli
async def test_cli_the_model_sees_the_clients_system_tools_and_messages(
    api: FakeAnthropic, tmp_path: Path
) -> None:
    api.script = [Text("It is sunny.", thinking="checking")]
    sink = await call(
        request(
            [system("Be brief."), user("What is the weather in Oslo?")],
            tools=[WEATHER],
            max_output_tokens=4000,
        ),
        tmp_path,
    )
    assert len(api.requests) == 1
    body = api.requests[0]
    print("RECORDED system:", json.dumps(body["system"]))
    print("RECORDED tools:", json.dumps(body["tools"]))
    print("RECORDED messages:", json.dumps(body["messages"]))
    print("RECORDED max_tokens:", body["max_tokens"])
    # The CLI always puts its one-line prefix ahead of the client's text; nothing else.
    assert [b["text"] for b in body["system"]] == [
        "You are a Claude agent, built on Anthropic's Claude Agent SDK.",
        "Be brief.",
    ]
    assert [
        (
            t["name"],
            t["description"],
            {k: v for k, v in t["input_schema"].items() if k != "$schema"},
        )
        for t in body["tools"]
    ] == [
        (
            "mcp__client__get_weather",
            WEATHER["description"],
            WEATHER["inputSchema"],
        )
    ]
    assert body["max_tokens"] == 4000
    (only,) = body["messages"]
    assert only["role"] == "user"
    blocks = texts(only["content"])
    assert blocks[-1] == "What is the weather in Oslo?"
    # What the CLI adds ahead of it: system-reminders only (environment, model, tokens, date).
    assert all(b.startswith("<system-reminder>") for b in blocks[:-1])
    assert sink.parts("reasoning")
    assert "".join(c[2] for c in sink.calls if c[0] == "text") == "It is sunny."
    assert sink.last[:2] == ("complete", "endTurn")


@needs_cli
async def test_cli_no_system_message_sends_no_system_text_of_ours(
    api: FakeAnthropic, tmp_path: Path
) -> None:
    sink = await call(request([user("hi")]), tmp_path)
    (body,) = api.requests
    print("RECORDED system (none given):", json.dumps(body["system"]))
    assert [b["text"] for b in body["system"]] == [
        "You are a Claude agent, built on Anthropic's Claude Agent SDK."
    ]
    assert body["tools"] == []
    assert sink.last[:2] == ("complete", "endTurn")


@needs_cli
async def test_cli_tool_mode_none_sends_no_tools(api: FakeAnthropic, tmp_path: Path) -> None:
    await call(request([user("hi")], tools=[WEATHER], tool_mode="none"), tmp_path)
    assert api.requests[0]["tools"] == []


@needs_cli
async def test_cli_a_tool_call_is_captured_and_not_executed(
    api: FakeAnthropic, tmp_path: Path
) -> None:
    api.script = [
        ToolUse("toolu_abc", "mcp__client__get_weather", {"city": "Oslo"}, text="Looking.")
    ]
    sink = await call(request([user("weather in Oslo?")], tools=[WEATHER]), tmp_path)
    assert sink.parts("toolCall") == [
        {
            "kind": "toolCall",
            "toolCall": {
                "toolCallId": "toolu_abc",
                "toolName": "get_weather",
                "input": {"city": "Oslo"},
            },
        }
    ]
    assert sink.last[:2] == ("complete", "toolCalls")
    # The turn ended at the call: the model was not asked again with a result.
    assert len(api.requests) == 1


@needs_cli
async def test_cli_a_continuation_resumes_and_sends_only_the_new_message(
    api: FakeAnthropic, tmp_path: Path
) -> None:
    api.script = [Text("Nice to meet you, Ada.")]
    first = await call(request([system("Be brief."), user("My name is Ada.")]), tmp_path)
    token = first.last[3]
    assert model_responses.decode_continuation(token) is not None
    api.script = [Text("Your name is Ada.")]
    second = await call(
        request(
            [
                system("Be brief."),
                user("My name is Ada."),
                assistant("Nice to meet you, Ada.", token),
                user("What is my name?"),
            ]
        ),
        tmp_path,
    )
    assert second.last[:2] == ("complete", "endTurn")
    body = api.requests[-1]
    print("RECORDED resumed messages:", json.dumps(body["messages"]))
    assert [b["text"] for b in body["system"]][-1] == "Be brief."
    flat = [(m["role"], texts(m["content"])[-1]) for m in body["messages"]]
    assert flat == [
        ("user", "My name is Ada."),
        ("assistant", "Nice to meet you, Ada."),
        ("user", "What is my name?"),
    ]
    # A fork: the continuation names a new conversation, not the first one.
    assert second.last[3] != token


@needs_cli
async def test_cli_a_tool_result_continues_a_tool_call_turn(
    api: FakeAnthropic, tmp_path: Path
) -> None:
    api.script = [ToolUse("toolu_abc", "mcp__client__get_weather", {"city": "Oslo"})]
    first = await call(request([user("weather in Oslo?")], tools=[WEATHER]), tmp_path)
    token = first.last[3]
    api.script = [Text("Sunny, 20C.")]
    answered = {
        "role": "user",
        "parts": [
            {
                "kind": "toolResult",
                "toolCallId": "toolu_abc",
                "content": [{"type": "text", "text": "20C and sunny"}],
            }
        ],
    }
    call_message = {
        "role": "assistant",
        "continuation": token,
        "parts": [
            {
                "kind": "toolCall",
                "toolCall": {
                    "toolCallId": "toolu_abc",
                    "toolName": "get_weather",
                    "input": {"city": "Oslo"},
                },
            }
        ],
    }
    second = await call(
        request([user("weather in Oslo?"), call_message, answered], tools=[WEATHER]), tmp_path
    )
    assert second.last[:2] == ("complete", "endTurn")
    messages = api.requests[-1]["messages"]
    print("RECORDED tool result messages:", json.dumps(messages))
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    result_block = messages[2]["content"][0]
    assert result_block["type"] == "tool_result"
    assert result_block["tool_use_id"] == "toolu_abc"
    assert messages[1]["content"][-1]["name"] == "mcp__client__get_weather"


@needs_cli
async def test_cli_history_without_a_continuation_is_replayed_as_a_transcript(
    api: FakeAnthropic, tmp_path: Path
) -> None:
    api.script = [Text("Your name is Ada.")]
    sink = await call(
        request(
            [
                system("Be brief."),
                user("My name is Ada."),
                assistant("Nice to meet you, Ada."),
                user("What is my name?"),
            ]
        ),
        tmp_path,
    )
    assert sink.last[:2] == ("complete", "endTurn")
    messages = api.requests[-1]["messages"]
    print("RECORDED replayed messages:", json.dumps(messages))
    flat = [(m["role"], texts(m["content"])[-1]) for m in messages]
    assert flat == [
        ("user", "My name is Ada."),
        ("assistant", "Nice to meet you, Ada."),
        ("user", "What is my name?"),
    ]
    # The file written for the replay is gone; only the fork's conversation is kept.
    stored = list(
        model_responses.project_dir(tmp_path / "state" / model_responses.WORKDIR_NAME).glob(
            "*.jsonl"
        )
    )
    assert len(stored) == 1
    assert model_responses.decode_continuation(sink.last[3]) is not None
    assert stored[0].stem == model_responses.decode_continuation(sink.last[3])[0]  # type: ignore[index]


@needs_cli
async def test_cli_a_pruned_continuation_falls_back_to_the_clients_history(
    api: FakeAnthropic, tmp_path: Path
) -> None:
    token = model_responses.encode_continuation(
        "44444444-4444-4444-4444-444444444444", "55555555-5555-5555-5555-555555555555"
    )
    sink = await call(request([user("one"), assistant("two", token), user("three")]), tmp_path)
    assert sink.last[:2] == ("complete", "endTurn")
    flat = [(m["role"], texts(m["content"])[-1]) for m in api.requests[-1]["messages"]]
    assert flat == [("user", "one"), ("assistant", "two"), ("user", "three")]


@needs_cli
async def test_cli_the_stored_conversation_is_not_a_session(
    api: FakeAnthropic, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await call(request([user("hi")]), tmp_path)
    found = claude_agent_sdk.list_sessions()
    assert found, "the call should have stored a conversation (so the filter has work to do)"
    sessions = ClaudeCodeSessions(tmp_path)
    assert await sessions.recent() == []
    assert all(model_responses.WORKDIR_NAME in (info.cwd or "") for info in found)


@needs_cli
async def test_cli_an_api_error_fails_with_a_typed_error(
    api: FakeAnthropic, tmp_path: Path
) -> None:
    api.script = [Failure(400, "invalid_request_error", "bad things")]
    sink = await call(request([user("hi")]), tmp_path)
    assert sink.last[0] == "fail"
    print("RECORDED error:", sink.last[1])
    assert sink.last[1]["errorType"] == "invalidRequest"
    assert sink.last[1]["errorCode"] == "400"
