"""`_meta` crossing the host, in both directions, under the embedder's control.

Client to agent (`AgentSpec.forward_meta`): a client's `_meta` is untrusted input, and an
agent may read keys out of `_meta` as instructions (a tenant, a role, a feature switch).
Forwarding is therefore off by default. When on, keys in a reserved namespace
(`RESERVED_META_PREFIXES`: ``ahp-py/``, ``ahp-gateway/``) are always dropped, before and after the
filter (they are this stack's own wire, never the agent's), and the embedder's
`AgentSpec.meta_filter` sees what is left, per ACP method, and may drop or replace any key.
A filter that raises forwards nothing.

Agent to client (`AgentSpec.forward_agent_meta`): an agent's `_meta` reaches every client of the
chat, whose renderers read well-known keys out of `_meta` (a tool call's terminal, say), so a
hostile agent could drive them. Also off by default; ``ahp-py/`` keys are dropped here too, so an
agent cannot counterfeit this library's markers, and the same filter sees the rest, named
``session/update:<kind>`` for an update and ``session/prompt:result`` for a prompt's result.

A permission request carries `_meta` both ways. The agent's (``session/request_permission``) goes
to clients as the confirmation's `_meta` under `forward_agent_meta`, and what the answering client
sent with its decision (``session/request_permission:result``) goes into the response's `_meta`
under `forward_meta`; the same screening and filter apply to each.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any, Final

from ahp_protocol.ext import RESERVED_META_PREFIXES, is_reserved_meta_key

__all__ = [
    "NAMESPACE",
    "PERMISSION_REQUEST",
    "PERMISSION_RESULT",
    "PROMPT_RESULT",
    "UPDATE_PREFIX",
    "MetaFilter",
    "screen",
]

log = logging.getLogger(__name__)

#: This library's own `_meta` keys; never carried across the host. Kept for callers; the
#: screen drops every `RESERVED_META_PREFIXES` namespace (this one and the gateway's).
NAMESPACE: Final = RESERVED_META_PREFIXES[0]
#: The method name the filter sees for an agent's `session/update` is this plus the update kind.
UPDATE_PREFIX: Final = "session/update:"
#: The method name the filter sees for the `_meta` of a `session/prompt` result.
PROMPT_RESULT: Final = "session/prompt:result"
#: The method name the filter sees for the `_meta` of an agent's `session/request_permission`.
PERMISSION_REQUEST: Final = "session/request_permission"
#: The method name the filter sees for the `_meta` a client sent with its decision, on its way
#: into the `session/request_permission` response.
PERMISSION_RESULT: Final = "session/request_permission:result"
#: ``(method, meta) -> meta``. Return the keys to pass on, or an empty mapping to pass none.
MetaFilter = Callable[[str, dict[str, Any]], Mapping[str, Any] | None]


def screen(
    method: str, meta: Any, enabled: bool, meta_filter: MetaFilter | None
) -> dict[str, Any] | None:
    """The `_meta` to pass on for *method*, or ``None`` for none.

    Not enabled, not an object, empty after dropping the ``ahp-py/`` keys, or a filter that
    raised or returned nothing: ``None``.
    """
    if not enabled or not isinstance(meta, Mapping):
        return None
    kept = {k: v for k, v in meta.items() if isinstance(k, str) and not is_reserved_meta_key(k)}
    if not kept:
        return None
    if meta_filter is not None:
        try:
            filtered = meta_filter(method, kept)
        except Exception:
            log.warning(
                "meta_filter failed for %s; its _meta is not passed on", method, exc_info=True
            )
            return None
        if not isinstance(filtered, Mapping):
            return None
        # The filter is the embedder's code, but a reserved key it returns or adds must not
        # get through either.
        kept = {str(k): v for k, v in filtered.items() if not is_reserved_meta_key(str(k))}
    return kept or None
