"""`_meta` crossing the host to the agent, under the embedder's control.

Client to agent (`AgentSpec.forward_meta`): a client's `_meta` is untrusted input, and an
agent may read keys out of `_meta` as instructions (a tenant, a role, a feature switch).
Forwarding is therefore off by default. When on, keys in the ``ahp-py/`` namespace are
always dropped (they are this library's own wire, never the agent's), and the embedder's
`AgentSpec.meta_filter` sees what is left, per ACP method, and may drop or replace any key.
A filter that raises forwards nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any, Final

__all__ = ["NAMESPACE", "MetaFilter", "screen"]

log = logging.getLogger(__name__)

#: This library's own `_meta` keys; never carried across the host.
NAMESPACE: Final = "ahp-py/"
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
    kept = {k: v for k, v in meta.items() if isinstance(k, str) and not k.startswith(NAMESPACE)}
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
        kept = {str(k): v for k, v in filtered.items()}
    return kept or None
