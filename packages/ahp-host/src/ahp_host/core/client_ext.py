"""Host-side plumbing for the client extension relay (``ahp-py/clientExtension``).

The wire shapes live in :mod:`ahp_protocol.ext.client_ext`; this module is the rule for which
client is asked. It is a pure function over the connections the host passes in, so the rule is
testable without a socket.

Who is asked, for an agent request *method* in one session:

1. Only a connection that advertised a prefix of *method* when it initialized or reconnected.
   A client that did not opt in is never sent the request, whatever it is subscribed to.
2. Only one the policy lets dispatch to the session, and that is either the session's active
   client (``SessionState.activeClients``) or a client of the session's owner (the same
   principal that created it; with no principals, any). The host checks both before it calls
   :func:`choose_client`. A viewer cannot answer, and a drive grantee only when it is the
   active client: an answer steers the owner's agent, and the request carries what that
   agent was doing.
3. Of those, the active client (the last one listed when there are several), else the owner's
   connection that joined most recently.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Final

from ahp_protocol.ext.client_ext import matches

from ahp_host.core.connection import Connection

__all__ = ["RELAY_TIMEOUT", "choose_client"]

#: Seconds a relayed request waits for the client. Longer than the host's default for a
#: machine-answered request, since a client may ask its user.
RELAY_TIMEOUT: Final = 120.0


def choose_client(
    candidates: Iterable[Connection], method: str, active_ids: Sequence[str]
) -> Connection | None:
    """The one connection asked to answer *method*, or ``None``; see the module docstring."""
    qualifying = [c for c in candidates if c.initialized and matches(c.ext_prefixes, method)]
    if not qualifying:
        return None

    def rank(connection: Connection) -> tuple[int, int, int]:
        position = (
            active_ids.index(connection.client_id) if connection.client_id in active_ids else -1
        )
        return (1 if position >= 0 else 0, position, connection.joined)

    return max(qualifying, key=rank)
