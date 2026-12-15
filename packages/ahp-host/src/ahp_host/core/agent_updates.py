"""Host-side plumbing for agent updates (the ``ahp-py/agentUpdates`` extension).

The action and its reducer live in :mod:`ahp_protocol.ext.agent_update`; this module is the one
rule the host adds: only a connection that opted in is ever sent the action, live or in a
replay. A stock client must never receive an action it does not know.
"""

from __future__ import annotations

from ahp_protocol.ext.agent_update import AGENT_UPDATES_CAPABILITY

__all__ = ["accepts_agent_updates"]


def accepts_agent_updates(subscriber: object) -> bool:
    """Whether *subscriber* put the ``ahp-py/agentUpdates`` capability in its handshake."""
    return AGENT_UPDATES_CAPABILITY in getattr(subscriber, "extensions", frozenset())
