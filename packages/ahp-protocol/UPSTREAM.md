# Upstream pin

This package implements an external specification. Everything protocol-shaped
here — types, reducers, error codes, conformance fixtures — is derived from a
single pinned upstream revision. **The spec moves weekly and lands breaking
changes in MINOR bumps, so an unpinned implementation is unmaintainable.**

This repository owns the pin for the whole Python AHP ecosystem. A peer that
depends on `ahp-protocol` does not vendor anything, does not run
`vendor_upstream.sh`, and does not maintain its own copy of this document — it
pins a version of this distribution and asserts
`ahp_protocol.UPSTREAM_PROTOCOL_VERSION` in its own `tests/docs/`
suite, so a dependency bump that moves the spec under it fails loudly.

## Current pin

| Field | Value |
|---|---|
| Upstream | [`microsoft/agent-host-protocol`](https://github.com/microsoft/agent-host-protocol) (MIT) |
| Spec ref | `main` — past `spec/v1.1.0`; upstream's tree declares `1.2.0`, unreleased |
| Spec commit | `47e5e83367002182b13cbd5acb6587790edda77a` |
| Conformance corpus vendored from | `main` @ `47e5e833` (corpus unchanged since `18ff150a`) → `types/test-cases/` |
| `UPSTREAM_PROTOCOL_VERSION` | `1.2.0` — upstream's development version at that commit |
| `UPSTREAM_SUPPORTED_PROTOCOL_VERSIONS` | `1.2.0, 1.1.0, 1.0.0, 0.9.0` — what *upstream* declares; led by its development version since #771 |
| `DEFAULT_SUPPORTED_VERSIONS` | `1.2.0, 1.1.0, 1.0.0, 0.9.0` — what a peer built on this pin can honestly speak |

**Those last two rows are different constants and must stay different**, even
at this pin, where they hold the same list. Upstream's
constant is a fact about upstream; ours is a claim about what this package's
vendored action and state tables actually cover. Offering a version whose tables
you have not vendored means negotiating a protocol you cannot reduce — you pass
your own compatibility check and then apply the wrong reducer branches. Any peer
defaulting its offered list to the upstream constant has this bug; a test should
assert the offered list is a subset of what the pin covers.

Since 1.0.0 upstream calls its list "released compatibility baselines,
independent of the current development `PROTOCOL_VERSION`", and it dropped
`0.8.0` through `0.5.1` from it. Ours is wider by `0.8.0, 0.7.0, 0.6.0` for one
release (step 8 below). No release of this package has carried the 1.0.0 pin
yet — the newest tag is still `ahp-protocol/spec-0.7.0` — so that one release
has not happened, and this bump keeps them.

### Why a commit on `main`, not a tag

The pin is normally a `spec/vX.Y.Z` tag. This one is not, because waiting was
the larger risk. Upstream's TypeScript client, built from `main`, offers
`[PROTOCOL_VERSION]` — `1.1.0` — and negotiation is a caret rule, so every host
here accepts that offer under the `1.0.0` baseline. On 1.0.0 tables a host
would answer "1.1.0" and then reduce with 1.0.0 branches: a client that queues
two steering messages keeps both, the host keeps only the latest, and the
earlier one sits in the client's pending list for good.

`scripts/vendor_upstream.sh` takes a branch as well as a tag for this. A tag
must still resolve to the pinned commit; a branch moves, so the commit only has
to be on it. Either way the archive is cut from the **commit**.

`spec/v1.1.0` was tagged on 2026-11-12 (`a501ea48`), and the very next commit
moved `main` to `1.2.0`. The reasoning above holds one version up: upstream's
TypeScript client built from `main` now offers `1.2.0`, so this pin stays on
`main`, which contains the whole of `spec/v1.1.0` (every `reducer.ts` was
diffed from `c301d494` through the tag to `5c4fd945`, none changed from there to `22202f65`, and
two gained one branch each by `18ff150a`). The automations work in
#603 and #604 is on `main` only.

For the record, as of **2026-12-10**: `spec/v1.1.0` is still the newest spec tag,
and the pinned commit is upstream `main`'s head (2026-12-10), 45 first-parent
commits past it. The change notes since the tag are in `docs/.changes/`.

The `main` @ `18ff150a` → `main` @ `47e5e833` absorb: `types/` and `schema/` differ only by
the new repo-hosted extension `types/extensions/ext-model-responses` (seven added files). No core
file, fixture or schema changed, so the tables regenerate byte-identically apart from the commit
in the `_generated.py` header. The extension is vendored under `vendor/upstream/ts/extensions/` and
ported by `ahp_protocol.ext.model_responses`.

The `main` @ `22202f65` → `main` @ `18ff150a` absorb (2026-12-10). Seven
first-parent commits; three touch the spec. Two `reducer.ts` files changed
(`chat` and `session`, one branch each, diffed by hand); the other nine are
byte-identical. Reducer fixtures 368 → 372 (chat 183 → 185, session 96 → 98),
round-trips 143 → 149, negotiation cases 22 → 24. All 175 pre-existing
JS-semantics cases regenerate byte-identically and 14 new ones cover the branches
below. `UPSTREAM_PROTOCOL_VERSION` stays `1.2.0`; `DEFAULT_SUPPORTED_VERSIONS`
widens to lead with it (step 8). The distribution stays `0.2.0` (step 9): that
version is not tagged yet, so this absorb is part of it.

- **Repository-scoped changesets** (#755). `Repository` is `{id, root}`: `id`
  is opaque, stable across restarts and worktree moves, never reused within a
  session, and MUST NOT contain `/`; `root` is the current root and MUST NOT be
  used as an identity. `SessionState.repositories` and `ChatState.repositories`
  (a subset of the session's, same ids, first entry the default selection) are
  replaced whole by `session/repositoriesChanged` and `chat/repositoriesChanged`,
  both server-only. Their reducer branches are the `changesetsChanged` shape —
  destructure, re-add on JS truthiness — so absent and `null` clear the list
  ("not reported") and `[]` keeps an empty one ("none"). A client declaring the
  presence-only `ClientCapabilities.repositoryChangesets` gets `branch` and
  `uncommitted` once each with a required `{repositoryId}` template variable;
  a host MUST NOT advertise that variable to any other client, which keeps the
  static changesets. An expanded id the session or chat no longer lists puts the
  changeset in `status: error` with `errorType: "repositoryNotFound"` and error
  code `-32014 RepositoryNotFound`, and the subscription stays open. No peer
  here reports repositories or declares the capability yet.
- **`SUPPORTED_PROTOCOL_VERSIONS` leads with `PROTOCOL_VERSION`** (#771, fixing
  #756): `1.2.0, 1.1.0, 1.0.0, 0.9.0`, where it was the released baselines
  `1.0.0, 0.9.0`. A client offering upstream's list now negotiates `1.2.0`
  (two new negotiation cases). `DEFAULT_SUPPORTED_VERSIONS` follows, because a
  narrower list than upstream's would refuse its clients
  (`tests/unit/test_versions.py`), and the vendored tables are the 1.2.0 ones.
  Hosts here already *accepted* a `1.2.0` offer under `^1.1.0`; the change is
  what they report in `UnsupportedProtocolVersion` and what `ahp-client`
  offers.
- **Snapshots decoded by resource scheme** (#595, Kotlin, .NET and Go only).
  Round-trips 126 (a terminal snapshot whose state also has `lifecycle`) and
  127 (an `x-ext:` state with `content`, `lifecycle` and `entries`) pass
  unchanged: wire values are plain dicts. `reducer_for_state` classifies 126 as
  `terminal` (`claim` is checked before `lifecycle`) and would call 127 a
  session — it is a shape fallback, and invariant 9 forbids the scheme routing
  upstream's typed clients adopted. A peer that subscribed knows the kind.

The `main` @ `5c4fd945` → `main` @ `22202f65` absorb (2026-12-05). Twenty
first-parent commits, most of them Rust, Go, TypeScript, Swift and .NET client
fixes that touch nothing here. **No `reducer.ts` changed**, so the 368 reducer
fixtures are unchanged and all 175 JS-semantics cases regenerate byte-identically.
Round-trips 139 → 143 (upstream numbered two of them `119`).
`UPSTREAM_PROTOCOL_VERSION` and `DEFAULT_SUPPORTED_VERSIONS` do not move.

- **`validateAutomation`** (#577, #748): a side-effect-free check of a whole
  prospective `AutomationDefinition` on `ahp-automations://`, with an optional
  `automation` naming the entry being edited (`NotFound` if it does not exist).
  The result is the definition as the host would store it plus `problems`, each
  a `StringOrMarkdown` message, a `@nonexhaustive` severity (`error` |
  `warning`) and an optional RFC 6901 `path` into the *returned* definition.
  Hosts SHOULD run the checks they run for `automation/createRequested` and
  `automation/updateRequested`. Advertised by `AutomationCapabilities.validate`
  (`{}`).
- **`AgentInfo.icons` and `AgentInfo._meta`** (#636): wire only.
  `root/agentsChanged` replaces the agent list whole, so the reducer keeps them.
  `_meta` MUST NOT carry a credential.
- **`isClientDispatchable` and `softAssertNever`** (spec reducer-helpers guards):
  an own-property check, and no throw on a circular payload. Neither is ported:
  `IS_CLIENT_DISPATCHABLE` is a dict, which has no inherited keys, and every gate
  here checks that the action type is a string before the lookup.


The `main` @ `e36b0a20` → `main` @ `5c4fd945` absorb (2026-11-30). Eight
first-parent commits. Two existing `reducer.ts` files changed (`chat` and `root`)
and `search` is new, all diffed by hand; the other eight are byte-identical.
**Eleven reducers now.** Reducer fixtures 351 → 368 (chat 180 → 183, root 7 → 14,
search 7), round-trips 119 → 139, and no existing fixture changed; all 149
pre-existing JS-semantics cases regenerate byte-identically and 26 new ones cover
the branches below. `UPSTREAM_PROTOCOL_VERSION` (`1.2.0`) and
`DEFAULT_SUPPORTED_VERSIONS` (step 8) do not move: 1.2.0 is still unreleased. The
distribution stays `0.2.0` (step 9): that version is not tagged yet, so this
absorb is part of it.

- **Deferred turns** (#620): `Turn` is `MaterializedTurn | DeferredTurn`, and a
  deferred one has `isDeferred: true` and no `responseParts`. A host may send one
  only to a client that declares `ClientCapabilities.deferredTurns`.
  `fetchDeferredTurns` makes the host dispatch `chat/turnsMaterialized`, which
  replaces deferred turns in place by id (the last duplicate wins) and leaves full
  ones alone. `chat/turnResume` is a no-op on a deferred turn. Tail-window paging
  (`SubscribeView.turns`, `turnsNextCursor`, `fetchTurns`, `chat/turnsLoaded`) is
  deprecated but still supported. No peer here declares the capability or defers.
- **`search`** (#629, experimental): `createSearch` opens an `ahp-search:` channel,
  gated by `InitializeResult.search`. `search/queryChanged` keeps the old results
  and sets `pending`; `search/resultsChanged` appends, or with `replace` swaps and
  moves `pending` to `running`; `search/lifecycleChanged` replaces the lifecycle.
  `SearchState` has a `lifecycle`, so `reducer_for_state` checks `results` first.
- **Model sources** (#543, #622, #627): `RootState.modelSources`,
  `SessionModelInfo.modelSourceId`, `AgentCapabilities.modelSourceRegistration`,
  the `modelSource` authenticate target, `ErrorInfo.errorCode` and error `-32013
  ModelSourceUnavailable`. `root/modelSourceSet` upserts by id and
  `root/modelSourceRemoved` removes; `root/modelSourceRegisterRequested` changes
  nothing.
- **Three more client-dispatchable actions**: `root/modelSourceRegisterRequested`,
  `root/modelSourceRemoved` and `search/queryChanged`. A host that gates on
  `IS_CLIENT_DISPATCHABLE` alone starts accepting them with this pin. A host that
  advertises no `modelSourceRegistration` MUST reject the first.
- **wire, no reducer**: `AuthenticateParams.idToken` (#631, a credential, never
  empty) and `DirectoryEntry.isSymlink` (#628): a link's `type` is its target's
  only when access policy permits, and otherwise `file`.

For the record, as of **2026-11-24**: `spec/v1.1.0` was the newest spec tag,
and the pinned commit was upstream `main`'s head, 10 first-parent commits past
it. Upstream's `CHANGELOG.md` has an empty `[1.2.0] — Unreleased` heading; the
two change notes since the tag are in `docs/.changes/20261113-*.json`.

The `main` @ `c301d494` → `main` @ `e36b0a20` absorb (2026-11-24). Sixty-seven
upstream commits, across the `spec/v1.1.0` release; most are Rust, Swift, Go,
.NET, Kotlin, CI and dependency changes that touch nothing here. One
`reducer.ts` changed (`session`, diffed by hand); the other nine are
byte-identical. Reducer fixtures 346 → 351 (chat 178 → 180, session 93 → 96),
round-trips 104 → 119; all 142 pre-existing JS-semantics cases regenerate
byte-identically and 7 new ones cover the branch below.
`UPSTREAM_PROTOCOL_VERSION` moves to `1.2.0`. `DEFAULT_SUPPORTED_VERSIONS`
(step 8) widens to lead with `1.1.0`, which is tagged and which these tables
cover, and narrows by `0.8.0`, `0.7.0` and `0.6.0`, whose one release of grace
after upstream 1.0.0 dropped them is over. The distribution moves to `0.2.0`
(step 9).

- **`session/customizationToggled` reaches MCP-served skills** (#562, SEP-2640).
  `McpServerCustomization.children` lists the skills a server serves. After the
  top-level search, a toggle now looks inside an MCP server (top level) or an
  MCP-server child of a container, after that container's direct children: a
  direct child with the id wins over a skill with the same id, and the first
  server serving the id wins. A skill takes the legacy `enabled` flag,
  `enablement[0]?.enabled ?? true`, whatever its own `type` — it does not go
  through `applyCustomizationEnablement`. Fixtures 327–329.
- **Breaking renames in experimental types** (#596, "tidy 1.1.0 naming"):
  `maximumFrameBytes` → `maxFrameBytes` on windowed-delivery limits,
  `CanvasState.url` → `uri` (an absolute content URI, typically HTTP(S), that a
  client which cannot load it reads with `resourceRead`), and
  `ChangesetFile.isEditing` → `status`, a `ChangesetFileStatus` bitset
  (`Editing = 1`). `createTcpConnection` returns `{}` rather than `null`, and a
  changeset nonce mismatch MAY (no longer MUST) fail with `Conflict`.
- **Non-user input through existing chat actions** (#551): the User-only
  restriction on client-submitted messages in `chat/turnStarted` and
  `chat/pendingMessageSet` is gone. No reducer branch changed; fixtures 324 and
  325 pin that the reducer preserves non-user origins, and pass unchanged.
- **Automations, `main` only** (#603, #604): one-time triggers
  (`AutomationOneTimeTrigger`, `kind: "oneTime"`, `runAt`, advertised by
  `AutomationCapabilities.oneTime`), and `AutomationDefinition.target`
  (`newSession` | `previousSession` | `chat`, `@nonexhaustive`, gated by
  `AutomationCapabilities.targets.previousSession` / `.chat`). No reducer
  changed: `automation/set` and the patch actions replace these objects whole.
  Patch objects are `@preserveUnknownMembers`, which plain dicts satisfy.
- **wire, no reducer** — `ResourceReadParams.position` / `length` and
  `ResourceReadResult.size` (#554, a byte range a receiver may ignore),
  `InitializeResult.environment.pathStyle` (#476), `AuthenticateParams.accountId`
  (#583, opaque), and `ahp-annotations:/<uuid>` as the documented annotations
  channel URI (#593; clients are told to read `AnnotationsSummary.resource`
  rather than derive it).
- **Schema fixes** (#580, #581): `actions.schema.json` no longer ships the empty
  `StateAction` `$ref`, and `SessionStatus` is an unsigned 32-bit integer
  instead of a closed enum. See the defects table.

For the record, as of **2026-11-03**: `spec/v1.0.0` (2026-10-02) is still the
newest spec tag, and the pinned commit is upstream `main`'s head, 72 commits
past it. Upstream's `CHANGELOG.md` has only an empty `[1.1.0] — Unreleased`
heading; the change notes live in `docs/.changes/*.json` until release.

The `main` @ `c5628cd4` → `main` @ `c301d494` absorb (2026-11-03). Sixteen
upstream commits, four of them spec changes; two `reducer.ts` files changed
(`chat` and `session`, diffed by hand) and the other eight are byte-identical.
Reducer fixtures 335 → 346, round-trips 97 → 104 (079–085 are new); all 124
pre-existing JS-semantics cases regenerate byte-identically and 18 new ones cover
the branches below. `DEFAULT_SUPPORTED_VERSIONS` and `UPSTREAM_PROTOCOL_VERSION`
(`1.1.0`) do not move.

- **`chat/moved`** (new action, `1.1.0`, not client-dispatchable): the chat's new
  `session`, `provider?` and `schema?` after a cross-session `moveChat`. The reducer
  sets `provider` and `config.schema` from the action and clears each one it leaves
  out, keeps `config.values`, and creates `config: {schema, values: {}}` when there
  was no config and the action carries a schema. An explicit `null` is not
  `undefined` and is written through.
- **per-chat agent**: `CreateChatParams.provider`, `provider` on `ChatState`,
  `ChatSummary` and `SessionChatSummary`, `ChatConfigState.schema`, and the
  `InitializeResult.multipleChatProviders` capability. `provider` is an identity
  field: the `session` reducer now drops it from `session/chatUpdated`.changes, as
  it already did `resource`.
- **`ToolCallResult.resultMetadata`** (MCP `_meta`): carried through
  `chat/toolCallResultConfirmed` next to `structuredContent`.
- **reasoning timing**: `startedAt` and `duration` on `ReasoningResponsePart` and
  `chat/reasoning`, overwritten only when the action carries them
  (`!== undefined`), so `duration: 0` and an explicit `null` are both written.
- **Behaviour change: chat config no longer inherits from the session.** This is a
  doc change with no reducer change, and the one thing here that breaks a reading
  we shipped. A chat's `config.values` hold its `chatMutable` properties; a missing
  key takes the schema `default`, not the session's value; non-`chatMutable`
  properties are session-wide; a chat with its own `config.schema` does not use the
  session's config at all. The host sets `config` on every chat, the default chat
  included, whenever the session has one. Fixtures 291 and 292 were renamed and
  317–319 added to pin `config.schema` surviving `chat/configChanged`.
- **Version gating of `chat/moved`.** `ACTION_INTRODUCED_IN` dates it `1.1.0`, but
  nothing in this repository gates sending an action on the negotiated version
  (see the `0.9.0` row of the defects table: such a gate would be wrong), so
  `chat/moved` is **not** withheld from a pre-1.1.0 connection. A `1.0.0` peer's
  chat reducer ignores an action it does not know (invariant 3), so sending is
  harmless.

The `main` @ `1ef06429` → `main` @ `c5628cd4` absorb (2026-10-25). **No
`reducer.ts` changed** (diffed by hand, as step 6 requires), and all 124
JS-semantics cases regenerate byte-identically against the new reducers. Three
additive, optional wire fields, and eleven new fixtures (reducers 308–315,
round-trips 076–078) that pass unchanged:

- **`authenticate` — `target`** (security). `AuthenticateParams.target` is
  `{kind: "mcpServer", session, customizationId}` (`AuthenticateTargetKind` is
  `@nonexhaustive`). When present, the host MUST apply the token to that one MCP
  server in that session only, `resource` must still equal the server's
  advertised one, and an unknown session, unknown customization or a
  customization that is not an MCP server is `InvalidParams`. Without `target`
  nothing changes. Wire only here; the enforcement belongs to the host.
- **changesets — nonces.** `ChangesetFile.nonce` and
  `ChangesetOperationTarget.nonce` (both the resource and range variants); when
  both are present a mismatch must fail with `Conflict`. No host here publishes
  nonces, so that rule cannot trigger yet.
- **changesets — `ChangesetFile.isEditing`**, advisory only.

The `spec/v1.0.0` → `main` @ `1ef06429` absorb, reducer by reducer (every
`reducer.ts` diff read by hand). **Only `chat` changed, and not additively** —
the first behaviour change to an existing branch since 0.9.0. Every one of the
102 pre-existing JS-semantics cases still reproduces unchanged; 22 new ones
cover the branches below.

- **`chat` — one pending list.** Steering and queued input share
  `queuedMessages`, each entry carrying an optional `kind` (absent means
  `queued`). `chat/pendingMessageSet` appends a new id and replaces a known one
  in place, kind and all; `chat/pendingMessageRemoved` removes the first entry
  whose id **and** effective kind match. `steeringMessage` is deprecated and
  kept only as a mirror of the latest steering set, for 1.0.0 clients: a
  matching steering removal, a matching `chat/turnStarted`, or re-setting the
  same id as queued clears it, and nothing back-fills it. The old fixture 040
  (one steering slot, replaced) is gone, 052 is renamed, and 039, 041–043 and
  045–047 are rewritten.
- **`chat` — `chat/turnStarted`** consumes a pending message of either kind,
  and tests `queuedMessageId !== undefined` where it tested truthiness — so
  `""` and an explicit `null` consume now (fixture 303).
- **`chat` — `chat/configChanged`** (client-dispatchable): a per-chat overlay,
  `ChatState.config.values`, over the session's config. Merged, or replaced when
  `replace` is set or there is no overlay yet. Only properties marked
  `chatMutable` in the session's schema may be set; the reducer does not check
  that, the host must.
- **wire, no reducer** — `CreateChatParams.title`, `SessionModelInfo.vendor`,
  `SessionConfigPropertySchema.chatMutable`, and `EmptyState` (`{}`) as a
  `Snapshot.state`, which a server may omit under ordinary delivery and a
  client must tolerate, as it must any state it does not recognise.
- **experimental, opt-in** — windowed delivery (`subscribe.flowControl`,
  `reconnect.windows`, `channel/frame`, `channel/credit`, `channel/snapshot`)
  and the TCP channel (`createTcpConnection`, `tcp/data`, `tcp/eof`,
  `tcp/reset`, error `-32012 TcpConnectionOpenFailed`). A host that returns no
  `flowControl` has chosen ordinary delivery, which is conformant; no peer here
  offers or accepts either yet. Their six notifications are the first that
  `NOTIFICATION_INTRODUCED_IN` withholds from a 1.0.0 connection.

The `spec/v0.9.0` → `spec/v1.0.0` absorb, reducer by reducer (every
`reducer.ts` diff read by hand). Every change is **additive** — no existing
branch changed behaviour, and all 81 pre-existing JS-semantics cases reproduce
unchanged against the 1.0.0 reducers:

- **new: `canvas`** (experimental) — one live canvas on an `ahp-canvas:`
  channel; `canvas/stateChanged` replaces the whole state. Ten reducers now.
- **`chat`** — `chat/backgroundWorkSet` / `chat/backgroundWorkRemoved` (upsert
  and remove by `id`), `chat/movableChanged`, `chat/changesetsChanged` and
  `chat/canvasesChanged` (destructure and re-add on truthiness, like
  `session/changesetsChanged`), and `chat/isReadChanged` /
  `chat/isArchivedChanged`, which flip the same status bits a session's do.
- **`session`** — `session/chatsReordered`, an authoritative full order that is
  a no-op unless it is an exact permutation of the current catalogue, and the
  client-dispatchable `session/mcpServerBackgroundRequested`, which clears
  `blocking` on a `starting` MCP server.
- **negotiation** — normative now, with its own corpus
  (`types/test-cases/version-negotiation.json`, 22 cases): the highest offered
  version inside the caret range of any baseline, returned verbatim, and a
  malformed offer is an error rather than skipped. `versions.py` reversed its
  old "offered may not exceed ours" rule to match.
- **commands** — one new command, `moveChat` (`commands-chat.ts`): an atomic
  transfer of a chat to another session under a stable URI. Nothing here
  dispatches commands, so it reaches only the peers' parity gates.

The `spec/v0.8.0` → `spec/v0.9.0` absorb added the `automation` and
`automationRun` reducers, moved a turn's error into an `ErrorResponsePart`,
made every reducer clock-free, gave `terminal/exited` a `lifecycle`, renamed
the session's `creationFailed` lifecycle to `failed`, and retired
`ContentNotFound` (`-32006` stays reserved). The `spec/v0.7.0` → `spec/v0.8.0`
absorb changed exactly one reducer, `channels-session/reducer.ts`.

npm carries `@microsoft/agent-host-protocol@1.1.0` (2026-11-13), built from
`spec/v1.1.0`, which this pin contains.

## What is vendored, and from where

Written by `scripts/vendor_upstream.sh` into `vendor/upstream/`, committed, and
mapped into the wheel at `ahp_protocol/conformance/_upstream/` by hatch's
`force-include`. There is exactly one copy under version control.

| Vendored | Source | Why not fetched at runtime |
|---|---|---|
| `types/test-cases/reducers/**` (372 fixtures) | git repository only | not published as a release asset |
| `types/test-cases/round-trips/**` (149 fixtures) | git repository only | same |
| `types/test-cases/version-negotiation.json` (24 cases) | git repository only | same |
| `schema/*.schema.json` (5 files) | release asset **or** git repository | asset exists, but must match the pinned commit |
| `ts/` — `registry.ts`, `action-origin.generated.ts`, `actions.ts`, `errors.ts`, `session-state.ts` | git repository only | the codegen inputs for `_generated.py` |
| `ts/` — `messages.ts`, `commands.ts`, and `commands-{root,session,chat,terminal,changeset,resource-watch,automation,tcp,search}.ts` | git repository only | the command/notification maps and per-channel params the peers' parity and scoping gates read |
| `ts/extensions/ext-model-responses/` — the extension's seven files (state, actions, commands, reducer, index, its test, README) | git repository only | upstream's own repo-hosted extension (`x-` names, outside the schemas); the source `ahp_protocol.ext.model_responses` is ported from. Kept in its own directory because its file names collide with the core ones; not in the table rows above for that reason |

The conformance corpora exist **only in the git repository**, never as release
assets. Vendored files are committed and never fetched during a test run; the
suite must pass offline.

## Procedure for bumping the pin

1. Read the upstream `CHANGELOG.md` between the old and new tag. Enumerate every
   entry under **Removed** and **Changed** — the changelog states outright that
   breaking changes land in MINOR bumps. Pinning a commit on `main` instead,
   read `docs/.changes/*.json`: the changelog gets those entries only at
   release.
2. Update the table above, in the same commit as the vendored files.
3. Set `SPEC_REF` and `SPEC_COMMIT` in `scripts/vendor_upstream.sh` and run it
   (it hard-fails if a tag has moved off the pinned commit, or the commit is
   not on the pinned branch).
4. Run `python scripts/generate_tables.py`; CI re-runs it and `git diff
   --exit-code`s, so a stale `_generated.py` is a failing test.
5. Run the conformance suite. New fixtures that fail identify the reducer
   branches to port.
6. **Diff `types/channels-*/reducer.ts` between the two tags by hand.** Do not
   rely on new fixtures existing for new branches: upstream's own
   `--branches 100` reducer coverage gate has been vacuous since commit
   `ad3f9b96`, because it still globs `types/reducers.ts`, which is now a
   re-export shim with zero branches.
7. Check out the pinned commit in `.research/agent-host-protocol` and re-run
   `scripts/regenerate_js_semantics.sh` (needs Node) so the JS-semantics oracle
   reflects the new reducers. The script runs that checkout's **working tree**,
   not the pin: left on the old tag, it regenerates the old reducers' answers.
8. Decide separately whether `DEFAULT_SUPPORTED_VERSIONS` moves. It widens only
   when the vendored tables cover the added version, and narrows one release
   after upstream drops a version from its own supported set.
9. Record the bump in `CHANGELOG.md` under a `Changed` entry naming both the old
   and new spec version, and bump this distribution's MINOR.

Because both peers pin `ahp-protocol ~= 0.1.0`, a MINOR bump here is a
deliberate, visible upgrade on each of them rather than something that arrives
silently.

## Known upstream defects this pin works around

Tracked so they can be removed when fixed upstream.

| Defect | Effect here |
|---|---|
| Published `spec/v0.6.0` schemas mark `T \| undefined` properties as `required` (`ActionEnvelope.origin`, `Turn.usage`, `ActiveTurn.usage`, …). Fixed at 0.7.0. | Do not generate types from the 0.6.0 schemas. |
| `errors.schema.json` omits `-32011 Conflict` — the generator hardcodes the enum. | Error codes are taken from `types/common/errors.ts`, not the schema. `errors.from_json` accepts any integer code for the same reason. |
| `actions.schema.json` ships a malformed `{"$ref": "#/$defs/"}` as `StateAction.oneOf[0]` — present in **every** tag from `spec/v0.5.0` to `v1.0.0`. **Fixed at 1.1.0 (#580).** Causes `RecursionError` in `datamodel-code-generator` and `PointerToNowhere` in Python's `jsonschema`. | Validation is **per-definition** (`conformance/schemas.py` resolves one `#/$defs/<name>` at a time), which never touches the broken ref — but `validate_against('actions', 'StateAction', …)` or `'ActionEnvelope'` still hits `PointerToNowhere`, so those two definitions were unvalidatable. No generation from schema. `tests/unit/test_generated_tables.py` now pins the fix, so a regression is noticed; validation stays per-definition. |
| `SessionStatus` is a bitset emitted as a closed `enum: [1,2,8,24,32,64]`, which rejects `33, 40, 56, 65, 72, 2147483720` — values present in upstream's own conformance corpora. **Fixed at 1.1.0 (#581)**: an integer in `[0, 2**32 - 1]`. | Pinned by a test, as above. |
| `chatReducer` read the wall clock in six places, so reducers were not pure. **Fixed at 0.9.0.** | The injectable clock stays for peers stamping `startedAt`; the harness still pins it to `9999`, which no 0.9.0 reducer reads. |
| No unknown-action fixture exists for the `chat` reducer. | Covered by a local unit test instead. |
| `ACTION_INTRODUCED_IN` (1.0.0) dates every new chat and session action `0.9.0`, though none is in the `spec/v0.9.0` tag, and dates `chat/canvasesChanged` and `canvas/stateChanged` `0.10.0`, a version that was never released. | Copied verbatim into `_generated.py`. Do not gate sending one of these on the negotiated version: a `0.9.0` peer would be told it has actions its reducers lack. Its reducer ignores them (invariant 3), so sending is harmless; withholding on these dates would be wrong. |
| `ACTION_INTRODUCED_IN` dates `chat/turnsMaterialized` `1.1.0`, but it is not in the `spec/v1.1.0` tag. | Copied verbatim, as above. Do not gate on it. |
| `canvasReducer` returns `undefined` as the next state for a `canvas/stateChanged` without `canvas`. | We return the state unchanged instead (invariant 3). |
| The reducer corpus's comparator drops `null`-valued keys on both sides, so it cannot express absent-vs-explicit-`null`. | A second corpus (`tests/conformance/fixtures/js-semantics.json`) is generated by running adversarial cases through the real pinned TypeScript reducers and frozen verbatim. Compared byte-for-byte. |
| JS signed-int32 bitwise on `SessionStatus` diverges from the u32 used by every runtime client. | We mask to u32, matching four of five clients. |

## Relationship to the spec

This project targets an external specification. Protocol changes come from
upstream, not from contributors' preferences. A PR that changes a wire type, an
action shape, a state field or an error code to anything other than what the
pinned upstream says is declined however sensible the change is. Where something
is underspecified, the question goes upstream — this project does not fork the
spec or diverge privately.
