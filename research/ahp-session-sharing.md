---
kind: research-note
topic: ahp-session-sharing
title: Session ownership and sharing in the Agent Host Protocol (watch note), and what ahp-py's local grants must stay compatible with
reviewed: 2026-12-06
covers-through: 2026-12-06
refs: refs/ahp-session-sharing.yml
related: [mcp-auth]
---

# Session ownership and sharing in the Agent Host Protocol

Scope: a watch note on any issue, PR, spec text or changelog entry in `microsoft/agent-host-protocol` about who owns a
session and who else may view or drive it, plus prior art in MCP and ACP only where it bears on AHP. Nobody is
proposing anything upstream; the point is to notice if upstream starts. `ahp-py` is about to add owner-by-default
sessions with view and drive grants as a local extension. Read on 2026-12-06 against upstream commit `22202f6`
(spec changelog 1.1.0 released 2026-11-12, 1.2.0 unreleased).

## Summary

- Finding: no upstream issue, PR, spec section or changelog entry proposes session ownership, sharing, or view/drive
  grants. [@ahp2026changelog; @ahp2026transport]
- AHP's model today is every connected client is trusted equally: any client may resolve a tool confirmation (first wins),
  cancel a turn, or start one; the host only serializes. [@ahp2026acpguide; @ahp2026modelsource]
- Access control is declared out of scope: access to the endpoint is a transport-layer concern. [@ahp2026transport]
- The nearest upstream text is a "principal" concept (the user or account a host has verified a client acts for) inside the
  Model Source Registry proposal; hosts MAY restrict by principal, and AHP defines no way to verify one. [@ahp2026modelsource]
- A read-only notion exists only per chat (`ChatInteractivity` "read-only"), not per client. [@ahp2026changelog]
- An open PR lets a host stamp per-connection facts such as participant role or read-only status in `_meta` on the active
  client; it defines only the carrier. [@ahp2026activeclientmeta]
- An issue records that per-client isolation assumed by the auth model does not hold, since all clients share one host
  process. [@ahp2026hostauth]
- MCP closed its multi-user question by leaving isolation to server developers (OAuth plus session ID). [@mcp2025isolation]
- ACP searches found nothing on sharing.

## Key results

### No upstream design for ownership or sharing {#no-upstream-design}

Searches of the repository's issues and PRs (terms in the Changelog) returned no item whose subject is session
ownership, sharing or per-user access, and the spec text and changelog contain none. GitHub Discussions are disabled on
the repository, so there is no discussion forum to watch; issue 537 is the general ideas thread. [@ahp2026community; @ahp2026changelog]

### Trust model: all clients equal, host arbitrates {#trust-model}

The guide describes AHP as a mutex over ACP: one running turn per chat, any client can resolve a tool call (first wins)
or cancel. The model-source proposal states that AHP does not verify which client is which, so every connected client is
trusted equally. Endpoint access is left to the transport. [@ahp2026acpguide; @ahp2026modelsource; @ahp2026transport]

### Closest hooks: principal, read-only, `_meta` {#closest-hooks}

Three partial hooks exist. The model-source proposal defines a principal and lets a host reject actions across
principals, without a verification mechanism. `ChatInteractivity` marks a chat read-only for the user. The open
`SessionActiveClient._meta` PR carries host-stamped per-connection role or read-only status. A single-process host
being shared by all clients is an acknowledged gap in issue 153. [@ahp2026modelsource; @ahp2026changelog;
@ahp2026activeclientmeta; @ahp2026hostauth]

### Prior art: MCP and ACP {#prior-art}

MCP issue 1087 (closed) concluded that isolation is the server developer's job, via OAuth and the session ID or `_meta`;
SEP-1299 (closed) proposed server-side authorization bound to a client session. Neither defines sharing. ACP has one
client per session; the AHP guide frames multi-client coordination as AHP's own addition. Issue 282 states the same.
[@mcp2025isolation; @mcp2025sessionbinding; @ahp2026acp; @ahp2026acpguide]

## Practice

- Servers and hosts in MCP isolate per user with OAuth identities and key state by session. [@mcp2025isolation]
- AHP hosts that need restriction apply it by principal as host policy, outside the wire protocol. [@ahp2026modelsource]

## Open questions

- Whether upstream will ever add an ownership concept; no signal found. Test: repeat the searches below at each pass.
- Whether the `_meta` role carrier (open PR) merges and what keys it recommends; a grant extension would reuse it.
- How a principal would be verified; the model-source proposal lists it as out of scope.
- ACP and MCP discussions were searched only through GitHub issue search; none found. (uncited: absence is not a source)

## Project evidence

- ahp-py implements owner-by-default sessions with `view` and `drive` grants to principals and groups, persisted with the
  session, as a local `ahp-py/` extension: `OwnedSessionPolicy` in ahp-host (the session-sharing commit of
  2026-12-06), routed by ahp-gateway, with orchestrator sessions owned too. Tests:
  `packages/ahp-host/tests/integration/test_session_sharing.py` and
  `packages/ahp-gateway/tests/test_session_sharing_e2e.py` (alice, bob in group "team", carol over real sockets: view,
  drive, revoke, restart).

## Implications

- Build the local extension behind `_meta` and host policy, never new wire members, so it stays valid if upstream adds
  something ([#closest-hooks](#closest-hooks)).
- An upstream design would need to be compatible with: grants at two levels (view and drive); grantees that are a
  principal or a group; grants persisted with the session; owner-by-default; and arbitration that keeps the one-turn,
  first-confirmation-wins behavior ([#trust-model](#trust-model)).
- Reuse the word "principal" as the model-source proposal defines it, to ease later alignment.
- A view grant maps to read-only interactivity per client; no such per-client state exists upstream today, so expect to
  stamp it via `_meta` ([#closest-hooks](#closest-hooks)).
- Re-check on the next pass: issues 418, 153, 537 and the model-source proposal.

## Changelog

- 2026-12-06: first pass (covers through 2026-12-06; searched microsoft/agent-host-protocol issues and PRs via the GitHub
  search API for share, owner, multi-user, principal, collaborat, permission, grant, session access, viewer; read the
  spec docs, guide, proposals and CHANGELOG.md in a checkout at 22202f6 with grep for multi-user, principal, owner,
  sharing, read-only, observer; Discussions are disabled; searched modelcontextprotocol/modelcontextprotocol and
  agentclientprotocol/agent-client-protocol issues for multi-user, session sharing, ownership, collaboration).
