"""`_meta` on `chat/toolCallReady` and `chat/toolCallConfirmed`.

Both actions carry an optional `_meta` that the reducer sets as the tool call's own `_meta`, so
a confirmation request's `_meta` is on the pending call (and in any snapshot of it), and a
decision's `_meta` replaces it on the call that runs or is cancelled.
"""

from __future__ import annotations

from typing import Any

from ahp_protocol.reducers import chat_reducer
from ahp_protocol.reducers.clock import frozen_clock


def _chat(call: dict[str, Any]) -> dict[str, Any]:
    return {
        "resource": "ahp-chat:/c1",
        "title": "Chat",
        "status": 1,
        "modifiedAt": "1970-01-01T00:00:01.000Z",
        "turns": [],
        "activeTurn": {
            "id": "t1",
            "startedAt": "x",
            "message": {},
            "responseParts": [{"kind": "toolCall", "toolCall": call}],
        },
    }


def _call(state: Any) -> dict[str, Any]:
    call: dict[str, Any] = state["activeTurn"]["responseParts"][0]["toolCall"]
    return call


def _ready(**extra: Any) -> dict[str, Any]:
    return {
        "type": "chat/toolCallReady",
        "turnId": "t1",
        "toolCallId": "tc1",
        "invocationMessage": "run?",
        **extra,
    }


def _confirmed(approved: bool, **extra: Any) -> dict[str, Any]:
    action: dict[str, Any] = {
        "type": "chat/toolCallConfirmed",
        "turnId": "t1",
        "toolCallId": "tc1",
        "approved": approved,
        **({"confirmed": "user-action"} if approved else {"reason": "denied"}),
    }
    return {**action, **extra}


def test_the_requests_meta_is_on_the_pending_call() -> None:
    state = _chat({"toolCallId": "tc1", "status": "streaming", "toolName": "t"})
    with frozen_clock():
        out = chat_reducer(state, _ready(_meta={"check": "fs", "nonce": "n"}))
    call = _call(out)
    assert call["status"] == "pending-confirmation"
    assert call["_meta"] == {"check": "fs", "nonce": "n"}


def test_a_request_without_meta_keeps_the_calls_own() -> None:
    state = _chat({"toolCallId": "tc1", "status": "streaming", "toolName": "t", "_meta": {"a": 1}})
    with frozen_clock():
        out = chat_reducer(state, _ready())
    assert _call(out)["_meta"] == {"a": 1}


def test_a_decisions_meta_is_on_the_call_it_resolves() -> None:
    pending = {
        "toolCallId": "tc1",
        "status": "pending-confirmation",
        "toolInput": "{}",
        "_meta": {"check": "fs"},
    }
    with frozen_clock():
        approved = _call(chat_reducer(_chat(pending), _confirmed(True, _meta={"choice": "once"})))
        denied = _call(chat_reducer(_chat(pending), _confirmed(False, _meta={"choice": "no"})))
        silent = _call(chat_reducer(_chat(pending), _confirmed(True)))
    assert approved["status"] == "running"
    assert approved["_meta"] == {"choice": "once"}
    assert denied["status"] == "cancelled"
    assert denied["_meta"] == {"choice": "no"}
    assert silent["_meta"] == {"check": "fs"}
