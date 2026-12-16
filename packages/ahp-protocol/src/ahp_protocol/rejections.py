"""Rejection reasons a host puts in `ActionEnvelope.rejectionReason`, and a client can match on.

The envelope has a reason string and no code field, so these strings are the stable
identifiers: compare with ``==``, never by substring.
"""

from __future__ import annotations

from typing import Final

__all__ = ["REJECTED_BY_POLICY", "TURN_STOPPING"]

#: The host's policy refused a client's action.
REJECTED_BY_POLICY: Final = "rejected by policy"

#: A client's `chat/turnCancelled` was not applied because the agent is finishing what it was
#: doing: the turn stays active and ends with a `chat/turnCancelled` from the host. A second
#: `chat/turnCancelled` for the same turn ends it at once, so a client must not retry on this.
TURN_STOPPING: Final = "the turn is stopping: the agent is finishing what it was doing"
