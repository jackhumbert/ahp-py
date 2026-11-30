"""The fleet's root channel, merged from every node's.

`ahp-root://` is the one channel every node has, and the one the surface must
see exactly once. The gateway keeps each node's root state (reduced with the
protocol's own root reducer) and derives the surface's from them:

* `agents` - the union. A provider id two nodes both offer (the same agent
  running on two machines) appears once: the first node's entry (in inventory
  order), with the models every node offers - the first node's in its order,
  then any the others add. A provider id is how `createSession` picks an
  agent, so it cannot appear twice; which node a session lands on is decided
  by its working directory (see `ahp_gateway.core.uris`). Its `capabilities`
  are the ones every such node shares (:func:`common_agent_capabilities`):
  the surface cannot know which machine a session will land on when it
  decides whether to offer "new chat" or "fork", so it is told only what
  holds on all of them. `modelSourceRegistration` is never among them: a
  registration goes to the root channel, which names no node, and the gateway
  refuses it.
* `activeSessions` - the sum.
* `terminals` - the concatenation.
* `config` - never advertised at the root. It is a per-host settings schema,
  and merging two hosts' schemas into one that a `root/configChanged` could be
  dispatched against is a capability this gateway does not have (invariant 4).
  Each node's own `config` rides verbatim in its entry of the node list
  instead (`node_details`), as information about that machine, not as a
  capability of the fleet.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

__all__ = ["common_agent_capabilities", "merge_root", "node_details", "root_actions"]

#: The `AgentCapabilities` field (1.2.0, unreleased) the gateway cannot honour.
_UNSUPPORTED: Final = "modelSourceRegistration"

#: Per `AgentCapabilities` field: its options that allow, and that restrict.
_OPTIONS: Final[Mapping[str, tuple[frozenset[str], frozenset[str]]]] = {
    "multipleChats": (frozenset({"fork", "sideChat"}), frozenset()),
    "multipleWorkingDirectories": (
        frozenset({"primaryReplacement"}),
        frozenset({"immutablePrimary"}),
    ),
}


def node_details(handshake: Mapping[str, Any], root: Mapping[str, Any]) -> dict[str, Any]:
    """What one node says about itself, verbatim, for its entry in the node list.

    The merge keeps only what the fleet can honour as one host, so everything
    host-specific - `serverInfo`, the root's `_meta`, its `config` - would
    otherwise vanish behind the gateway. A client that needs one machine's
    view (a host's advertised sealing keys, its display name, its settings)
    reads it here, and the gateway implements none of it: carried, not
    interpreted, so a node's extensions never become the gateway's (invariant 3).
    """
    details: dict[str, Any] = {}
    info = handshake.get("serverInfo")
    if isinstance(info, Mapping):
        details["serverInfo"] = dict(info)
    meta = root.get("_meta")
    if isinstance(meta, Mapping) and meta:
        details["meta"] = dict(meta)
    config = root.get("config")
    if isinstance(config, Mapping):
        details["config"] = dict(config)
    return details


def merge_root(states: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    agents: list[Any] = []
    by_provider: dict[str, dict[str, Any]] = {}
    active = 0
    terminals: list[Any] = []
    for state in states:
        for agent in state.get("agents") or []:
            provider = agent.get("provider") if isinstance(agent, Mapping) else None
            if not isinstance(provider, str):
                continue
            existing = by_provider.get(provider)
            if existing is None:
                # A copy: the node's own state must not change under it.
                merged_agent = dict(agent)
                offered = agent.get("capabilities")
                if isinstance(offered, Mapping) and _UNSUPPORTED in offered:
                    merged_agent["capabilities"] = {
                        key: value for key, value in offered.items() if key != _UNSUPPORTED
                    }
                by_provider[provider] = merged_agent
                agents.append(merged_agent)
                continue
            _add_models(existing, agent.get("models"))
            _share_capabilities(existing, agent.get("capabilities"))
        count = state.get("activeSessions")
        if isinstance(count, int) and not isinstance(count, bool):
            active += count
        listed = state.get("terminals")
        if isinstance(listed, list):
            terminals.extend(listed)
    merged: dict[str, Any] = {"agents": agents, "activeSessions": active}
    if terminals:
        merged["terminals"] = terminals
    return merged


def _add_models(agent: dict[str, Any], extra: Any) -> None:
    """Append to `agent["models"]` the entries of `extra` whose id it lacks."""
    if not isinstance(extra, list):
        return
    models = list(agent.get("models") or [])
    known = {model.get("id") for model in models if isinstance(model, Mapping)}
    for model in extra:
        if isinstance(model, Mapping) and model.get("id") not in known:
            known.add(model.get("id"))
            models.append(model)
    agent["models"] = models


def _share_capabilities(agent: dict[str, Any], other: Any) -> None:
    common = common_agent_capabilities(
        agent.get("capabilities"), other if isinstance(other, Mapping) else None
    )
    if common:
        agent["capabilities"] = common
    else:
        agent.pop("capabilities", None)


def common_agent_capabilities(
    first: Mapping[str, Any] | None, second: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The `AgentCapabilities` both of two machines running one agent can keep.

    Presence is support and absence forbids the command, so a capability is
    kept only where both have it, and an option that *allows* something
    (`fork`, `sideChat`, `primaryReplacement`) only where both allow it. The
    one option that *restricts* - `immutablePrimary`, "clients MUST NOT
    remove, reorder, or replace it" - is kept where either has it. Anything
    this version does not define is kept only where both say exactly the
    same, since its direction is unknown.
    """
    if not isinstance(first, Mapping) or not isinstance(second, Mapping):
        return {}
    common: dict[str, Any] = {}
    # In the first machine's key order, so the merged entry is stable.
    for key in [key for key in first if key in second]:
        mine, theirs = first[key], second[key]
        if key in _OPTIONS and isinstance(mine, Mapping) and isinstance(theirs, Mapping):
            allows, restricts = _OPTIONS[key]
            options = {
                name: value
                for name, value in mine.items()
                if name not in allows | restricts and name in theirs and value == theirs[name]
            }
            options.update(
                {
                    name: True
                    for name in allows
                    if mine.get(name) is True and theirs.get(name) is True
                }
            )
            options.update(
                {
                    name: True
                    for name in restricts
                    if mine.get(name) is True or theirs.get(name) is True
                }
            )
            common[key] = options
        elif mine == theirs:
            common[key] = mine
    return common


def root_actions(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The root actions that take a surface's merged state from `before` to `after`.

    Full-replacement actions, one per field that moved, so the surface's own
    root reducer arrives at exactly `after`.
    """
    actions: list[dict[str, Any]] = []
    if before.get("agents") != after.get("agents"):
        actions.append({"type": "root/agentsChanged", "agents": after.get("agents", [])})
    if before.get("activeSessions") != after.get("activeSessions"):
        actions.append(
            {"type": "root/activeSessionsChanged", "activeSessions": after.get("activeSessions", 0)}
        )
    if before.get("terminals") != after.get("terminals"):
        actions.append({"type": "root/terminalsChanged", "terminals": after.get("terminals", [])})
    return actions
