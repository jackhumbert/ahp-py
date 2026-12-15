# Upstream pin

This project implements an external specification, but it no longer vendors it.
Everything protocol-shaped — types, reducers, error codes, conformance fixtures
— lives in [`ahp-protocol`](https://github.com/jackhumbert/ahp-py/tree/main/packages/ahp-protocol),
which this package depends on, and **that repository's `UPSTREAM.md` is the
authority on the pin**. Bumping the spec is no longer a change to this
repository.

What stays here is the consequence: which protocol versions this host offers on
the wire, and which client it is tested against. The table below is asserted by
`tests/docs/test_readme_is_true.py`, so it fails when the dependency moves under
it rather than going quietly stale.

**The spec moves weekly and lands breaking changes in MINOR bumps**, which is
why the dependency is pinned with `~=` rather than `>=`: a spec break must not
be able to arrive as a patch upgrade.

## Current pin

| Field | Value |
|---|---|
| Upstream | [`microsoft/agent-host-protocol`](https://github.com/microsoft/agent-host-protocol) (MIT) |
| Spec ref | `main`, 45 first-parent commits past the `spec/v1.1.0` tag; `main` declares `1.2.0` |
| Spec commit | `18ff150af9ebb42cfa803d6df2ac948970436527` |
| Working revision read during research | `bd27d354b39c1b2090fbcc6db392d406b743280c` (2026-07-31) |
| **Protocol version negotiated on the wire** | **`1.2.0`** (we offer `1.2.0, 1.1.0, 1.0.0, 0.9.0`); the npm `1.1.0` client offers only `1.1.0` and gets it |
| Conformance corpus | with the dependency, vendored there from `main` @ `18ff150a` → `types/test-cases/` |
| Reference client for interop tests | `@microsoft/agent-host-protocol@1.1.0` (npm, published 2026-11-13) |

### The interop client negotiates the wire version again

Earlier revisions of this section recorded the interop client trailing the
preferred wire version by a MINOR, until npm caught up with `spec/v0.7.0`; the
two moving together at `1.0.0`; and then the client trailing again once
`spec/v1.1.0` was tagged and npm still had only `1.0.0`. npm published
`@microsoft/agent-host-protocol@1.1.0` on 2026-11-13. This host
prefers **`1.2.0`**, upstream's unreleased development version, and the npm
client offers `1.1.0` alone, so `tests/interop/` negotiates `1.1.0`.

That takes the driver offering what upstream's own client runtime offers,
`[PROTOCOL_VERSION]` (`clients/typescript/src/client/hosts/runtime.ts`). The
npm 1.1.0 package's `SUPPORTED_PROTOCOL_VERSIONS` is `1.0.0, 0.9.0`, the released
baselines, and a driver offering that list negotiates `1.0.0`. Upstream fixed
that on `main` (#771): the list is now `1.2.0, 1.1.0, 1.0.0, 0.9.0`, led by
`PROTOCOL_VERSION`, so a client built from `main` that offers it negotiates
`1.2.0` here. `1.2.0` leads our list for
the same reason, and because the pinned tables are the 1.2.0 ones. `0.8.0`,
`0.7.0` and `0.6.0` had their one release of grace after upstream 1.0.0 dropped
them and are no longer offered: a peer that offers only those is refused with
`-32005`. That includes the VS Code 1.131 build in
`tests/integration/test_vscode_trace.py`, which offered `0.7.0` alone.

Negotiation follows the spec's caret rule since 1.0.0: the highest offered
version inside the caret range of any offered baseline (`^1.2.0`, `^1.1.0`,
`^1.0.0`, `^0.9.0`) wins and
is returned verbatim, so a `1.4.0` client is accepted and told `1.4.0`. A
malformed entry anywhere in `protocolVersions` is answered `-32602`.

A peer that negotiates an older version still gets the pinned reducers, and
some shape changes are breaking on the wire. This host deals with the ones a
client *sends*:

- `session/customizationToggled` carries `enablement` where it carried
  `enabled` (0.8.0). An old-shape toggle, from a client that ignores the
  negotiated version, is **rejected** rather than reduced to
  a silent no-op, so the client reverts instead of showing a toggle that never
  happened.
- `createSession` lost session-level `fork` in 0.9.0. The host still honours
  it, though the 0.7.0 and 0.8.0 peers that sent it (VS Code's `/fork` among
  them) are no longer offered a version; it goes when that code is next touched.
- `chat/turnResume` (0.9.0) is rejected: the host never marks an error part
  `resumable`, so there is nothing to reopen.

Everything 1.0.0 added is additive. Where each host-side feature stands:

| 1.0.0 feature | Status |
|---|---|
| `SessionSummary.chats` / `defaultChat` | Projected from `SessionState.chats`, in catalogue order |
| `chat/isReadChanged`, `chat/isArchivedChanged` | Accepted; mirrored into `ChatSummary.status` and the compact catalogue |
| `ChangesetStatus.Recomputing` | A changeset refresh goes `recomputing` → `ready` |
| `ConfigPropertySchema.minItems` / `maxItems` | Enforced, with `items`, on every config value a client sets |
| `AuthenticateParams.expiresIn` | The token is dropped at expiry and `auth/required` goes out with reason `expired`; an empty token revokes |
| `McpServerStartingState.blocking`, `session/mcpServerBackgroundRequested` | Routed to `BackgroundsMcpServers`; a provider that refuses, or lacks it, gets `blocking: true` reasserted |
| `moveChat`, `ChatState.movable` | Reorder within a session; cross-session and `newSession` moves need `TransfersChats` from the provider |
| Chat background work | `SessionPublisher.background_work_set` / `background_work_removed`; dropped on restore. A subagent entry's chat comes from `open_tool_chat` |
| Per-chat `changes` and changesets | `publish_changeset(..., chat=)`; `ChatSummary.changes` travels in the catalogue, since no chat action carries `ChatState.changes` |
| Automation `disableConditions`, `runCount` | Validated, persisted and enforced by the scheduler |
| Historical terminal results | `SessionPublisher.open_terminal`: retained after exit and persisted with the session. A client's own `createTerminal` shells are kept in memory, not on disk |
| Canvases | `SessionPublisher.canvas_set` / `canvas_removed`; runtime-only, and the source `url` is redacted from wire logs |
| Automation `customizations` | Captured from the dispatching client at save time (`core/plugin_copies.py`), served as `ahp-plugin-copy:`, given to every run session |

What the host *publishes* is 0.9.0-shaped for everyone: errors as response
parts, terminal `lifecycle`, session claims with `chat`, and a `failed`
session lifecycle.

### 1.1.0 and what `main` adds past it

The dependency pins a commit on upstream `main` rather than a tag, because a
client built from `main` offers the newest version (`1.1.0` until its tag, `1.2.0`
since) and the caret rule has every host here
accept it. Answering "1.1.0" while reducing with 1.0.0 branches loses steering
input, so the host absorbed the version instead. Unlike 1.0.0, it is **not**
additive for the host: the pending-message drain had to change with the
reducer. The interop tests drive the npm 1.1.0 build and negotiate `1.1.0`.

| 1.1.0 feature | Status |
|---|---|
| One pending list for both kinds (`PendingMessage.kind`) | Steering is offered to the running turn entry by entry, in list order, and removed by its own id; idle, steering runs ahead of the queue, and a queued pick skips steering entries. An id already handed to the agent is refused for edit or removal, a removal must match id and kind, and an unknown kind is refused. A saved session's legacy `steeringMessage` still runs |
| `chat/configChanged`, `chatMutable` | Validated against the owning session's schema: `chatMutable` properties only, `replace` allowed (it is how a chat resets). `ReconfiguresChats.chat_config_changed` gets the chat's whole overlay, and an agent attached later is told each overlay; a provider reports its own change to one with `SessionPublisher.config_changed(chat=)`. The echo provider's `prefix` and the Claude provider's approval mode and effort are `chatMutable` |
| `CreateChatParams.title` | The chat's initial title; blank falls back to "New Chat" |
| `SessionModelInfo.vendor` | `ModelInfo.vendor`, passed through. Neither shipped provider sets it: their runtimes report none |
| Windowed delivery (`flowControl`, `channel/*`) | Not offered: a `subscribe` or `reconnect` that asks gets ordinary delivery, which the spec allows |
| TCP channel (`createTcpConnection`, `tcp/*`) | Declined: `tcpConnections` is never advertised and the command is answered `PermissionDenied` |

Past the tag, `main` (declaring `1.2.0`) changes these for the host:

| Change on `main` | Status |
|---|---|
| `CanvasState.url` renamed `uri` | Sent as `uri`. The Python field stays `Canvas.url`, still HTTP(S) only, and both keys are redacted from wire logs |
| `session/customizationToggled` reaches an MCP server's skills | Reduced by the pinned reducer; nothing host-side |
| `resourceRead` `position` / `length`, result `size` | Honoured on files and on content the host holds, with `size`; a range never splits a UTF-8 sequence. The read budget bounds the slice when the provider reads ranges (`RangedResourceProvider`, which the shipped jail is), and the whole file otherwise |
| `InitializeResult.environment.pathStyle` | Not sent; it is optional |
| Deferred turns (`fetchDeferredTurns`, `chat/turnsMaterialized`) | Never deferred, which the spec allows: every turn is sent in full. The command checks its range, then answers `{}` with nothing to materialize |
| Search channel (`createSearch`, `search/*`) | Served (`core/search.py`; see the README's Search section): `search` is advertised with the target kinds the host can serve. A search reaches only what its creator could reach otherwise: files through the `resourceRead` roots check and `Policy.may_access_resource`, sessions through `may_see_channel`, chats only if observable. Per-connection and per-search limits end a search `completed` with reason `limitReached` and `_meta.truncated` |
| Model source registry | Declined: no agent advertises `modelSourceRegistration`, so `root/modelSourceRegisterRequested` and `root/modelSourceRemoved` are rejected, and a `modelSource` authenticate target is `InvalidParams` |
| `AuthenticateParams.idToken` | Accepted and ignored: never stored, and redacted from wire logs |
| `AuthenticateParams.accountId` | Accepted; the host keeps one token per resource either way |
| Messages from a non-user origin | Nothing to change: the host never restricted input to `User` |
| Annotations resource as `ahp-annotations:/<uuid>` | Not adopted: the host keeps `<session>/annotations`, the URI VS Code reads |
| Automation `oneTime` triggers | Advertised (`automations.oneTime`) and run: once per `runAt`, with `misfirePolicy`, across updates and restarts |
| Automation run `target` | Advertised (`automations.targets`) and honoured: `previousSession` continues the previous run's session while it is usable, and `chat` queues each run's message in one chat, with `target.session` kept on the chat's owner |
| `validateAutomation` | Advertised (`automations.validate`) and answered with the create/update checks: the definition as it would be stored, and at most one `error` problem with no `path`. Nothing is saved |
| `AgentInfo.icons`, `AgentInfo._meta` | Published when the provider's `AgentInfo` sets `icons` or `meta` |

## Vendoring moved out

Nothing is vendored here — this repository has no `vendor/` directory. The
conformance corpora, the five schemas and the TypeScript codegen inputs are
vendored once, in `ahp-protocol`, and arrive as package data with the
dependency (`ahp_protocol.conformance.corpus.CORPUS_ROOT`). The
wire-schema gate in `tests/conformance/schemas.py` reads the dependency's copy
for exactly that reason: a second copy here could pin a different tag, and the
gate would then assert against a spec the reducers do not implement.

The vendored-file inventory, the pin-bump procedure and the ledger of known
upstream defects live in
[`ahp-protocol`'s `UPSTREAM.md`](https://github.com/jackhumbert/ahp-py/blob/main/packages/ahp-protocol/UPSTREAM.md)
— this file used to carry its own copies, and they went stale the first time
the sibling's moved. One defect workaround is this host's own to keep: the
TypeScript `AhpStateMirror` drops all `ahp-chat:` snapshots and actions, so
the interop tests assert on the raw action stream, never on the mirror.

What a pin bump asks of this repository is a decision, not a re-vendor:
whether the **offered wire versions** move. A version is offered only when the
dependency's vendored tables cover it, and the preferred version should have a
real, installable client to negotiate with. Record the outcome in the table
above.

## Upstream questions not yet filed

`docs/research.md` §11 lists open questions that are candidates for upstream
issues. None have been filed. Filing is a deliberate, separate decision — this
project does **not** fork or privately diverge from the spec; where something is
underspecified, the question goes upstream and the answer comes back here.
