"""Agent updates: an agent's own updates, forwarded to a chat's subscribers as-is.

An agent protocol such as ACP can carry updates this ecosystem has no state for (a vendor's
progress, a new update kind not modelled yet). This is an ahp-py extension; the AHP spec has no
such action, so it lives in the ``ahp-py/`` namespace and a stock peer never meets it. One
action on the chat channel carries it:

* :data:`AGENT_UPDATE` -- ``{turnId, update}``: the turn the update arrived in and the agent's
  update object, unmodified.

It changes no state. The stock chat reducer ignores it (invariant 3), and so does
:func:`apply_agent_update`, which is the reducer semantics host and client share and returns the
same state object. An observer sees it live, as an event, and nobody can read it back from a
snapshot.

A host sends it ONLY to a connection that put :data:`AGENT_UPDATES_CAPABILITY` in
``InitializeParams._meta`` (or ``ReconnectParams._meta``): a stock client must never receive an
action it does not know. It is also not client-dispatchable: only a host publishes it, so one
client cannot make an update look like the agent's to the others.

Everything here is pure and stdlib-only. Nothing raises on peer data.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

__all__ = [
    "AGENT_UPDATE",
    "AGENT_UPDATES_CAPABILITY",
    "agent_update",
    "apply_agent_update",
    "is_agent_update_action",
    "update_kind",
]

#: Key in ``InitializeParams._meta`` / ``ReconnectParams._meta`` (value ``{}``, a presence flag
#: like ``ClientCapabilities``); also the key the host puts in ``InitializeResult._meta``.
AGENT_UPDATES_CAPABILITY: Final = "ahp-py/agentUpdates"
#: The extension action carrying one agent update.
AGENT_UPDATE: Final = "ahp-py/chat/agentUpdate"


def agent_update(turn_id: str, update: Mapping[str, Any]) -> dict[str, Any]:
    """The :data:`AGENT_UPDATE` action for *update* (the agent's object, copied)."""
    return {"type": AGENT_UPDATE, "turnId": turn_id, "update": dict(update)}


def is_agent_update_action(action: Any) -> bool:
    """Whether *action* is an :data:`AGENT_UPDATE`."""
    return isinstance(action, Mapping) and action.get("type") == AGENT_UPDATE


def apply_agent_update(state: Any, action: Mapping[str, Any]) -> Any:
    """The reducer: an agent update changes nothing, so the very same *state* comes back."""
    return state


def update_kind(action: Mapping[str, Any]) -> str:
    """The agent's own kind name (``sessionUpdate``) of an :data:`AGENT_UPDATE`, or ``""``."""
    update = action.get("update")
    kind = update.get("sessionUpdate") if isinstance(update, Mapping) else None
    return kind if isinstance(kind, str) else ""
