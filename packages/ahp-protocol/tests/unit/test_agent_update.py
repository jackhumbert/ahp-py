"""The agent update extension: names, the action and the reducer that ignores it."""

from __future__ import annotations

from ahp_protocol.ext.agent_update import (
    AGENT_UPDATE,
    AGENT_UPDATES_CAPABILITY,
    agent_update,
    apply_agent_update,
    is_agent_update_action,
    update_kind,
)
from ahp_protocol.reducers import REDUCERS


def test_names() -> None:
    assert AGENT_UPDATE == "ahp-py/chat/agentUpdate"
    assert AGENT_UPDATES_CAPABILITY == "ahp-py/agentUpdates"


def test_the_action_carries_the_turn_and_a_copy_of_the_update() -> None:
    update = {"sessionUpdate": "acme_progress", "done": 3}
    action = agent_update("t1", update)
    assert action == {"type": AGENT_UPDATE, "turnId": "t1", "update": update}
    update["done"] = 4
    assert action["update"]["done"] == 3
    assert is_agent_update_action(action)
    assert not is_agent_update_action({"type": "chat/delta"})
    assert not is_agent_update_action(None)
    assert update_kind(action) == "acme_progress"
    assert update_kind({"update": "x"}) == ""


def test_neither_reducer_changes_state() -> None:
    state = {"turns": [], "activeTurn": {"id": "t1", "responseParts": []}}
    action = agent_update("t1", {"sessionUpdate": "acme_progress"})
    assert apply_agent_update(state, action) is state
    assert REDUCERS["chat"](state, action) == state
