"""Search channel reducer (1.2.0, unreleased, experimental).

Ported from ``types/channels-search/reducer.ts``. One search, on the
``ahp-search:`` channel a client named in ``createSearch``.

``search/queryChanged`` keeps the previous results and only marks the search
``pending``; the first ``search/resultsChanged`` with ``replace`` swaps them out
and moves it to ``running``. Any other lifecycle is left alone by a replace, so
a host may re-rank the results of a search that has already completed.

Where upstream would throw (a spread of a missing list, ``.status`` of a nullish
``lifecycle``) this port returns the state unchanged (invariant 3).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from ahp_protocol.reducers.js import UNDEFINED, assign, get, strict_equal, truthy

__all__ = ["search_reducer"]

_PENDING: Final = "pending"
_RUNNING: Final = "running"


def search_reducer(state: Any, action: Mapping[str, Any]) -> Any:
    action_type = action.get("type")

    if action_type == "search/queryChanged":
        # Client-dispatchable. An absent `query` is written as `undefined`.
        return assign(
            {**state, "lifecycle": {"status": _PENDING}},
            "query",
            get(action, "query"),
        )

    if action_type == "search/resultsChanged":
        results = get(action, "results")
        if not truthy(get(action, "replace")):
            existing = get(state, "results")
            if not isinstance(existing, list | tuple) or not isinstance(results, list | tuple):
                return state
            return {**state, "results": [*existing, *results]}
        lifecycle = get(state, "lifecycle")
        if lifecycle is UNDEFINED or lifecycle is None:
            return state
        next_state = assign({**state}, "results", results)
        if strict_equal(get(lifecycle, "status"), _PENDING):
            next_state["lifecycle"] = {"status": _RUNNING}
        return next_state

    if action_type == "search/lifecycleChanged":
        return assign({**state}, "lifecycle", get(action, "lifecycle"))

    # Unknown action: return the state unchanged. Never raise (softAssertNever).
    return state
