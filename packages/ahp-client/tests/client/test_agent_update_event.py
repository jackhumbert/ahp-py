"""`AgentUpdate`: the opt-in, the event and the `_meta` every event exposes."""

from __future__ import annotations

from ahp_protocol.ext.agent_update import AGENT_UPDATE, AGENT_UPDATES_CAPABILITY, agent_update
from ahp_protocol.ext.client_ext import CLIENT_EXTENSIONS_CAPABILITY

from ahp_client import AgentUpdate, Delta, TurnCompleted
from ahp_client.api.events import event_for
from ahp_client.client import ClientConfig


def _envelope(action: dict[str, object]) -> dict[str, object]:
    return {"channel": "ahp-chat:/c1", "action": action, "serverSeq": 7}


def test_the_opt_in_is_advertised_in_meta_next_to_the_others() -> None:
    assert ClientConfig().meta() is None
    config = ClientConfig(agent_updates=True, ext_prefixes=("_acme/",))
    assert config.meta() == {
        AGENT_UPDATES_CAPABILITY: {},
        CLIENT_EXTENSIONS_CAPABILITY: {"prefixes": ["_acme/"]},
    }


def test_an_agent_update_is_its_own_event_with_the_agents_object() -> None:
    update = {"sessionUpdate": "_acme/progress", "done": 2}
    event = event_for(_envelope(agent_update("t1", update)))
    assert isinstance(event, AgentUpdate)
    assert event.kind == "_acme/progress"
    assert event.update == update
    assert event.turn_id == "t1"
    assert event.action["type"] == AGENT_UPDATE


def test_a_malformed_update_reads_as_empty_rather_than_raising() -> None:
    event = event_for(_envelope({"type": AGENT_UPDATE, "turnId": "t1", "update": "x"}))
    assert isinstance(event, AgentUpdate)
    assert event.kind == ""
    assert event.update == {}


def test_every_event_exposes_the_actions_meta() -> None:
    delta = event_for(
        _envelope(
            {"type": "chat/delta", "turnId": "t", "partId": "p", "content": "x", "_meta": {"k": 1}}
        )
    )
    done = event_for(_envelope({"type": "chat/turnComplete", "turnId": "t", "_meta": {"c": 2}}))
    bare = event_for(_envelope({"type": "chat/turnComplete", "turnId": "t"}))
    assert isinstance(delta, Delta)
    assert delta.meta == {"k": 1}
    assert isinstance(done, TurnCompleted)
    assert done.meta == {"c": 2}
    assert isinstance(bare, TurnCompleted)
    assert bare.meta == {}
