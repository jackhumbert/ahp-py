# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/) — **independently of the
protocol's own version**, exactly as upstream's clients do. Every release states
the spec revision it targets.

## [Unreleased]
### Added — account quota extension

- Define `ahp-py/quota`, account source discovery and reads, ACP-shaped snapshot validation,
  and a VS Code metadata projection helper. Shared chat state does not publish account quota.

### Added — the `ahp-py/fonts` `InitializeResult._meta` extension

- `ext/fonts.py`: `FONTS_META_KEY` ("ahp-py/fonts"), the `FontDeclaration` shape a host puts
  in `InitializeResult._meta` so a client can download and register a font for the
  codepoint ranges it names (constructed scripts, icon fonts), plus the shared, pure
  helpers both ends use: `declaration`, `check_declaration` (authoring, raises nothing),
  `fonts_of` (reading, skips junk), `parse_ranges`/`range_of`/`range_covers`, and the
  recommended size caps. A client applies a declared font only to its declared ranges.
  `tests/unit/test_fonts_ext.py`.


### Added — a test pinning how a turn with an unparseable `startedAt` ends

- No code change: the turn completes and the chat keeps its `modifiedAt`, where the pinned reference
  throws. `tests/unit/test_reducer_hazards.py`.

### Added — `RESERVED_META_PREFIXES`

- `ahp_protocol.ext.RESERVED_META_PREFIXES` (`("ahp-py/", "ahp-gateway/")`) and
  `is_reserved_meta_key`: the `_meta` namespaces this stack writes itself, defined once for every
  screen. `x-*` and vscode keys are other parties' namespaces and are not reserved.

### Added — `ahp_protocol.rejections`

- `REJECTED_BY_POLICY` and `TURN_STOPPING`: the `rejectionReason` strings a host sends and a client
  can match. `ActionEnvelope.rejectionReason` has no code field, so these are the stable identifiers.

### Added — tests pinning `_meta` on `chat/toolCallReady` and `chat/toolCallConfirmed`

- No code change: both actions already carry an optional `_meta` that the reducer sets as the tool
  call's `_meta` (an action without one keeps the call's). A confirmation request's `_meta` is therefore
  state on the pending call, and a decision's `_meta` replaces it on the call that runs or is cancelled.
  `tests/unit/test_tool_confirmation_meta.py`.

### Added — `ahp_protocol.ext.agent_update`

- The ahp-py extension that forwards an agent's own updates to a chat's subscribers: the chat action
  `ahp-py/chat/agentUpdate` (`{turnId, update}`), the client capability
  `_meta["ahp-py/agentUpdates"] = {}` that a host requires before it sends one, and the helpers
  `agent_update`, `is_agent_update_action`, `update_kind` and `apply_agent_update`, the reducer that
  changes nothing (no upstream counterpart). `tests/unit/test_agent_update.py`.

### Added — `ahp_protocol.ext.client_ext`

- The ahp-py extension that relays an agent's extension request to a client: the server-to-client
  request `ahp-py/clientExtension` (`{channel, session, method, params}`), the client capability
  `_meta["ahp-py/clientExtensions"] = {"prefixes": [...]}` and the helpers `advertise`,
  `prefixes_of`, `matches`, `longest_match`, `request_params` and `parse_client_extension`
  (no upstream counterpart).

### Added — `ahp_protocol.ext.model_responses`

- Upstream's own repo-hosted extension `ext-model-responses` (one-off model calls outside a chat):
  the `x-createModelResponse` method, the `x-model-response:` scheme and the four `x-modelResponse/*`
  action types, the `x-modelResponses` / `x-isHidden` / `x-utilityModel` `_meta` keys, the state and
  request types, `model_response_reducer` (ported from upstream's `reducer.ts`, not in `REDUCERS`),
  `validate_create_params` and the discovery helpers.

### Changed — the spec pin moves to upstream `main` @ `47e5e833`

- Re-pinned from `18ff150a` to `47e5e833`. `types/` and `schema/` differ only by the new
  `ext-model-responses` extension, vendored under `vendor/upstream/ts/extensions/`; the corpus and
  every generated table are unchanged. See `UPSTREAM.md`.

### Added — `ahp_protocol.ext.sharing`

- The ahp-py extension methods `ahp-py/shareSession` and `ahp-py/sessionGrants`, the `ahp-py/sessionSharing` capability and param validation (no upstream counterpart).

## [0.2.0] - unreleased

### Changed — the spec pin moves to upstream `main` @ `18ff150a`

- Re-pinned from `22202f65` to `18ff150a`. Spec `1.2.0`, still unreleased. 372 reducer fixtures
  (chat 183 -> 185, session 96 -> 98), 149 round-trips and 24 negotiation cases pass; all 175
  JS-semantics cases regenerate byte-identically and 14 new ones cover the new branches. See
  `UPSTREAM.md`.
- **New branches**: `session/repositoriesChanged` and `chat/repositoriesChanged` replace
  `repositories` whole; absent or `null` clears it, `[]` keeps an empty list. Both are
  server-only.
- **`DEFAULT_SUPPORTED_VERSIONS` is `1.2.0, 1.1.0, 1.0.0, 0.9.0`**: upstream's
  `SUPPORTED_PROTOCOL_VERSIONS` now leads with its development version (#771), and ours must
  cover it. A host reports the longer list in `UnsupportedProtocolVersion`; a client built on
  this offers `1.2.0` first.
- Specs: `Repository` (an `id` with no `/`, and a `root`). `InitializeParams.capabilities`
  carries the presence-only `repositoryChangesets`. Error code `RepositoryNotFound` (`-32014`).

### Changed — the spec pin moves to upstream `main` @ `22202f65`

- Re-pinned from `5c4fd945` to `22202f65`. Both declare spec `1.2.0`, still unreleased, so
  `UPSTREAM_PROTOCOL_VERSION` and `DEFAULT_SUPPORTED_VERSIONS` are unchanged. No `reducer.ts`
  changed: the 368 reducer fixtures are the same, round-trips are 139 -> 143, and all 175
  JS-semantics cases regenerate byte-identically. See `UPSTREAM.md`.
- Specs: `ValidateAutomationParams`, `ValidateAutomationResult` and `AutomationProblem`, for
  the new side-effect-free `validateAutomation` command (advertised by
  `AutomationCapabilities.validate`). `AgentInfo.icons` and `AgentInfo._meta` are wire-only.

### Changed — the spec pin moves to upstream `main` @ `5c4fd945`

- Re-pinned from `e36b0a20` to `5c4fd945`. Both declare spec `1.2.0`, still unreleased, so
  `UPSTREAM_PROTOCOL_VERSION` and `DEFAULT_SUPPORTED_VERSIONS` are unchanged. 368 reducer
  fixtures (chat 180 -> 183, root 7 -> 14, search 7), 139 round-trips and the JS-semantics
  oracle (149 cases regenerated byte-identically, 26 new) all pass. See `UPSTREAM.md`.
- **An eleventh reducer, `search`**, with `ChannelKind.SEARCH`. `reducer_for_state` knows a
  `SearchState` by its `results`, checked before `lifecycle`.
- **New branches**: `chat/turnsMaterialized` replaces deferred turns in place,
  `chat/turnResume` ignores a deferred turn, and `root/modelSourceSet` /
  `root/modelSourceRemoved` maintain `RootState.modelSources`.
- **A host must act on this**: `root/modelSourceRegisterRequested`, `root/modelSourceRemoved`
  and `search/queryChanged` are now client-dispatchable. A host without those features has
  to reject them itself.
- Specs: `InitializeParams`, `FetchDeferredTurnsParams`, `ResourceListResult` and
  `DirectoryEntry` (`isSymlink`), `AuthenticateParams.idToken`, the `modelSource` target, and
  `InitializeResult.search`. Error code `ModelSourceUnavailable` (`-32013`).

### Changed — `DEFAULT_SUPPORTED_VERSIONS` is `1.1.0, 1.0.0, 0.9.0`

- **Breaking**: `0.8.0`, `0.7.0` and `0.6.0` are no longer offered or accepted. Upstream
  dropped them at 1.0.0 and they had one release of grace here. A peer offering only those
  now gets `UnsupportedProtocolVersion`.
- `1.1.0` leads the list: upstream tagged it and the pinned tables cover it. Upstream's own
  `UPSTREAM_SUPPORTED_PROTOCOL_VERSIONS` is still `1.0.0, 0.9.0`.
- The distribution is `0.2.0`, so `ahp-host`, `ahp-client` and `ahp-gateway` move their pins to
  `~=0.2.0`.

### Changed — the spec pin moves to upstream `main` @ `e36b0a20`, past `spec/v1.1.0`

- Re-pinned from `c301d494` to `e36b0a20`. Upstream released 1.1.0 in between and
  moved `main` to `1.2.0`, so `UPSTREAM_PROTOCOL_VERSION` is now `1.2.0`;
  `UPSTREAM_SUPPORTED_PROTOCOL_VERSIONS` is unchanged. 351 reducer fixtures (chat 178 -> 180, session 93 -> 96), 119
  round-trips and the JS-semantics oracle (142 cases regenerated byte-identically,
  7 new) all pass. See `UPSTREAM.md`.
- **New session branch**: `session/customizationToggled` reaches the skills an MCP
  server serves (`McpServerCustomization.children`), at the top level or one
  container down, after the container's direct children; a skill takes the legacy
  `enabled` flag.
- **Breaking, experimental**: the windowed-delivery limit `maximumFrameBytes` is
  `maxFrameBytes` in the `ChannelReceiveLimits` spec, matching upstream's rename.
- **Schema defects fixed upstream**: the empty `StateAction` `$ref` and the closed
  `SessionStatus` enum. Their tests now pin the fixes.

### Added — `resourceRead` ranges, host environment and `authenticate.accountId` specs (upstream `e36b0a20`)

- Runtime `Spec`s for `ResourceReadParams` (`position` and `length`, non-negative
  integers) and `ResourceReadResult` (`size`, present only when a range was
  honored), `HostEnvironment` and `InitializeResult.environment` (`pathStyle`), and
  `AuthenticateParams.accountId` (a non-empty, opaque string).

### Added — per-chat agent, reasoning timing and `resultMetadata` types (upstream `c301d494`)

- `TypedDict` views and runtime `Spec`s: `ChatMovedAction`, `ChatConfigState` (with
  `schema`), `ChatSummary`, `SessionChatSummary` and `ChatState` (each with an optional
  `provider`), `CreateChatParams.provider`, `MultipleChatProvidersCapability` and
  `InitializeResult.multipleChatProviders` (presence-only), `ReasoningResponsePart` and
  `ChatReasoningAction` (`startedAt`, and `duration` as a non-negative integer, `0`
  allowed), and `ToolCallResult` (`structuredContent`, `resultMetadata`).

### Changed — the spec pin moves to upstream `main` @ `c301d494`

- Re-pinned from `c5628cd4` to `c301d494` (still `1.1.0`, unreleased;
  `UPSTREAM_PROTOCOL_VERSION` and `DEFAULT_SUPPORTED_VERSIONS` are unchanged).
  346 reducer fixtures (chat 168 -> 178, session 92 -> 93), 104 round-trips and the
  JS-semantics oracle (124 cases regenerated byte-identically, 18 new) all pass. See
  `UPSTREAM.md`.
- **New chat branches**: `chat/moved` (sets `provider` and `config.schema` from the
  action, clearing each one it omits, keeping `config.values`); reasoning `startedAt`
  and `duration`, overwritten only when the action carries them; `resultMetadata`
  carried through `chat/toolCallResultConfirmed`. The `session` reducer drops
  `provider` from `session/chatUpdated`.
- **Behaviour change upstream, not in the reducers**: a chat's config no longer
  inherits from the session (a missing key takes the schema default). Hosts must
  materialise `config` on every chat.

### Added — `flow.continue_start` and `flow.parse_continue_start`

- A typed start `{continueRun: "<run id>"}` under `_meta["ahp-py/flow"]` asks a host to
  continue an earlier run of its own in a new turn. `continue_start` builds it (the id must
  match `RUN_ID_PATTERN`), `parse_continue_start` returns the id or `None`, and raises
  `ValueError` for a non-string id or one combined with `workflow`, `args` or `runId`. The
  descriptor schema gains `continueStart`. `parse_workflow_start` is unchanged.

### Changed — the spec pin moves to upstream `main` @ `c5628cd4`

- Re-pinned from `1ef06429` to `c5628cd4` (still `1.1.0`, unreleased;
  `UPSTREAM_PROTOCOL_VERSION` is unchanged). Three additive, optional fields
  (`AuthenticateParams.target`, changeset `nonce`, `ChangesetFile.isEditing`);
  no `reducer.ts` changed. 335 reducer fixtures (changeset 17 → 25), 97
  round-trips and the 124-case JS-semantics oracle (regenerated, unchanged) all
  pass. See `UPSTREAM.md`.

### Added — `authenticate.target` and changeset nonces (upstream `c5628cd4`)

- **`AuthenticateParams`, `AuthenticateTarget` and `McpServerAuthenticateTarget`**:
  `TypedDict` views and runtime `Spec`s. `target`, when present, must be an object
  with a string `kind`; `mcpServer` also requires string `session` and
  `customizationId`. An unknown `kind` validates as Unknown (the kind enum is
  `@nonexhaustive`) and relays verbatim; refusing it is the host's decision.
- **`ChangesetOperationTarget`** (both variants) accepts an optional string `nonce`.

### Added — review fixes

- `ahp_protocol.ext.structured.structured_result(turn, schema)`: the one reader for a
  structured turn's result, shared by `ahp-client` and `ahp-gateway`.

### Added

- **`ahp_protocol.ext.client_meta.AUTONOMOUS_AUTOMATIONS_META_KEY`** (`"vscode.autonomousAutomations"`),
  the `InitializeResult._meta` key the VS Code client requires before it uses a host's automations.

### Fixed

- **`canonical_channel(uri)`** folds a URI-equivalent spelling of the root or automation-catalogue
  channel (`ahp-automations:`, `ahp-root:/`, ...; empty or slash-only remainder) to `ROOT_URI` or
  `AUTOMATIONS_URI`. A URI library that normalises the empty authority away produces these.

## [0.1.0] - unreleased

### Added — release preparation (M18)

- `RELEASING.md`: the release procedure and the release order.

### Documentation (M16)

- The README documents `ahp_protocol.ext.usage` (`USAGE_META_KEY`, `request_usage_meta`, `is_request_scoped`) and the flow heartbeat descriptor (`flow.heartbeat`, `HEARTBEAT_KIND`), each with an executed example.

### Added — heartbeat (M16)

- **`flow.heartbeat(running=, tick=)`** and `HEARTBEAT_KIND`: the descriptor a host puts in the
  `_meta` of a `chat/activityChanged` action while a run has steps in flight; `flow.schema.json`
  gains the `heartbeat` branch.

### Added — usage scope (M16)

- **`ahp_protocol.ext.usage`** (`USAGE_META_KEY`, `REQUEST_SCOPE`, `request_usage_meta`,
  `is_request_scoped`): a `TurnSink.usage` report carrying `_meta['ahp-py/usage'] = {'scope':
  'request'}` is one model request's usage, not the turn's; a reader that does not know the key
  may treat it as an ordinary report.

### Added — waiting entries and operation params (M15)

- **`flow.step(..., waiting=[{kind, chat?}])`** adds `waiting` entries (and `awaitingInput`)
  to a step descriptor; an entry without a string `kind` raises `ValueError`.
  `DESCRIPTOR_SCHEMA` and `flow.schema.json` gain the `waiting` definition.
- **`flow.WaitingView`**, **`StepView.waiting`** and **`RunView.waiting`** list what each
  awaiting step is blocked on; a descriptor without entries yields one with `kind=None`.
- **`ahp_protocol.ext.operation`** (`OPERATION_META_KEY`, `operation_meta`,
  `operation_params`): a changeset operation's parameters under
  `InvokeChangesetOperationParams._meta['ahp-py/operation']`; reading never raises.

### Documentation

- README: typed workflow starts (`workflow_start`, `parse_workflow_start`), with an executed example.

### Added — ahp-py extension: typed workflow starts

- **`flow.workflow_start`**, **`flow.parse_workflow_start`** and **`flow.WorkflowStart`**: a
  client starts a workflow with `{workflow, args?, runId?}` under `_meta['ahp-py/flow']`;
  the builder rejects an empty name and a run id outside **`flow.RUN_ID_PATTERN`**, and
  keeps `args=None` as a value. The parser returns `None` for any other descriptor and
  raises `ValueError` for a non-string `workflow` or `runId`.
- **`flow.WorkflowInfo`** and **`flow.workflows_of`**: list the workflows among a host's
  customizations (prompts carrying the `workflow` marker, also inside container children),
  never raising on malformed input.
- **`flow.BAD_ARGS_ERROR_TYPE`** (`flow.badArgs`): the turn's `errorType` for a malformed
  start or args that fail the workflow's `argsSchema`.
- `DESCRIPTOR_SCHEMA` and `flow.schema.json` gain `workflowStart` and `workflow` (the
  customization marker) branches of the `oneOf`; both stay exclusive with the others.

### Added — ahp-py extension: verb progress

- **`flow.verb_started`**, **`flow.verb_finished`** and **`flow.verb`**: builders for the
  descriptor a host puts on a custom verb's tool call (`verbStarted` with `name`,
  `ordinal` and `phase`; `verbFinished` with `status` and an optional `error`).
  **`flow.VERB_STATUSES`** (`ok`, `error`) and **`flow.STEP_KINDS`** (`agent`, `verb`)
  name the values. `DESCRIPTOR_SCHEMA` and `flow.schema.json` gain a `verb` branch of the
  `oneOf`; it stays exclusive with `notification` and `step`.
- **`StepView.kind`** and **`StepView.name`**, **`PhaseView.verbs`** and
  **`RunView.verbs`**: `run_view` folds each verb into a `StepView` of kind `verb`
  (status `running`, `ok`, `error` or `cancelled`, no usage) in its phase's `verbs`.
  `steps` stays agent-only, so existing consumers are unchanged.

### Added — ahp-py extension: delegation session origin

- **`ahp_protocol.ext.delegation`**, a dependency-free module: `ORIGIN_META_KEY`
  (`ahp-py/origin`, the `createSession` `_meta` key), `DELEGATION_KIND`
  (`ahp-py/delegation`), `delegation_origin(session, chat, tool_call_id)` and
  `parse_delegation(value)`, for a session started on another session's behalf
  (`ahp-host` `docs/requests.md` entry 12). `parse_delegation` returns a fresh
  four-key dict, or `None` for any other kind, an empty field or a non-mapping.

### Added — ahp-py extension: workflow schedules

- **`flow.offered_schedule`**, **`flow.with_offered_schedule`** and
  **`flow.SCHEDULE_TRIGGER_ID`**: a host offers a workflow's default schedule as
  `{expression, timeZone}` under `_meta['ahp-py/flow'].schedule` on its customization;
  `offered_schedule` reads it back (`None` unless both are strings) and
  `with_offered_schedule` returns an automation definition with it added as a schedule
  trigger (id `ahp-py/flow-schedule`), unless the definition already has one. The host
  never applies it; calling it is how a client accepts the default. Any sequence of
  triggers (a list or a tuple) is extended and the result is a list; anything else
  (a string, bytes, a mapping, `None`) is replaced.

### Added — ahp-py extension: redaction after publishing

- **`ahp_protocol.ext.redaction`**, a dependency-free module: the capability and
  `_meta` key `ahp-py/redaction` (`REDACTION_CAPABILITY`, `REDACTION_META_KEY`),
  the extension actions `ahp-py/chat/partRedacted` and
  `ahp-py/chat/messageRedacted` (`PART_REDACTED`, `MESSAGE_REDACTED`, builders
  `part_redacted` / `message_redacted`), lookups (`find_turn`, `find_part`,
  `part_id_of`, `marker_of`) and the pure reducer `apply_redaction`. A markdown
  or reasoning part becomes `[redacted]` and a tool call keeps an allowlist of
  non-content fields (status unchanged); a user message becomes `[redacted]`
  keeping `origin`, `model`, `agent`. Ids and order stay stable; an unknown
  target returns the input unchanged. Only existing part kinds are used, so a
  stock client renders the result.
- **`flow.redacted_step`**: a step descriptor with its result (and error)
  replaced by `[redacted]`.
- A stock peer never receives the actions: the stock chat reducer ignores them,
  and a host sends them only to a connection that advertised the capability.

### Added — ahp-py extension: typed progress

- **`ahp_protocol.ext.flow`**, a dependency-free module: the `_meta` key
  `ahp-py/flow` (`FLOW_META_KEY`), builders for the descriptors (`run_started`,
  `phase_started`, `phase_finished`, `run_finished`, `step_started`,
  `step_finished`, `step`, `meta`, `descriptor_of`), a JSON Schema for them
  (`DESCRIPTOR_SCHEMA`, shipped in the wheel as `flow.schema.json`) and a pure
  fold, `run_view` / `run_views`, from a chat's reduced state to a `RunView`
  (phases, steps, status, result, usage, awaiting). A stock peer ignores the
  `_meta`.

### Added — ahp-py extension: structured turns

- **`ahp_protocol.ext.structured`**, a dependency-free module shared by host
  and client: `OUTPUT_SCHEMA_META_KEY` (`ahp-py/outputSchema`),
  `STRUCTURED_OUTPUT_TOOL` (`StructuredOutput`),
  `STRUCTURED_OUTPUT_TOOL_META_KEY`, `STRUCTURED_OUTPUT_ERROR_TYPE` (an
  `ErrorInfo.errorType`, not a JSON-RPC code), `WRAPPED_KEY`, and the wrap rule
  (`needs_wrapping`, `tool_input_schema`, `wrap`, `unwrap`) that puts non-object
  schemas under `{"value": ...}`. An extension ahead of the spec that a stock
  peer ignores. A new import-linter contract keeps `ahp_protocol.ext` free of I/O.

### Changed — the spec pin moves to upstream `main` @ `1ef06429` (1.1.0, unreleased)

- **The pinned upstream revision is a commit on `main`, not a tag:**
  `1ef06429`, 42 commits past `spec/v1.0.0`, where upstream's tree declares
  `PROTOCOL_VERSION = "1.1.0"`. A client built from `main` offers `1.1.0` and
  the caret rule has every host accept it, so the tables had to be there
  before the tag. `UPSTREAM_PROTOCOL_VERSION` is `1.1.0`; upstream's supported
  list stays `1.0.0, 0.9.0`. 107 actions (48 client-dispatchable), 327 reducer
  fixtures, 94 round-trips and a 124-case JS-semantics oracle — all pass.
- **Breaking, in the `chat` reducer: one pending list.** Steering and queued
  input share `queuedMessages`, each entry with an optional `kind`;
  `chat/pendingMessageRemoved` matches id **and** kind; `steeringMessage` is a
  deprecated mirror of the latest steering set. `chat/turnStarted` consumes
  either kind and now tests `queuedMessageId !== undefined`, so `""` and
  `null` consume. These branches also drop a field as JS `undefined` does,
  where the old port wrote `null`.
- **`chat/configChanged`**: a per-chat config overlay, `ChatState.config`.
- **Wire specs** for `CreateChatParams` (with `title`), `SubscribeParams`,
  `SubscribeResult`, `ReconnectParams`, `ReconnectResult`, the windowed
  `channel/frame` / `channel/credit` params and the TCP channel's params;
  `InitializeResult.tcpConnections`. Error `-32012 TcpConnectionOpenFailed`.
  `NOTIFICATION_INTRODUCED_IN` gains the six 1.1.0 notifications — the first
  the version filter withholds from a 1.0.0 connection.
- **`scripts/vendor_upstream.sh` pins a branch as well as a tag** (`SPEC_REF`;
  the archive is always cut from `SPEC_COMMIT`), and vendors the TCP channel's
  `commands.ts`. `PIN.json`'s `specTag` is now `specRef`.
- **`conformance.schemas.load` closes an upstream schema defect:** 1.1.0's
  `EmptyState` admits every object, so `Snapshot.state`'s `oneOf` rejected
  every real snapshot. It gets `maxProperties: 0`; a test pins the defect.
- `DEFAULT_SUPPORTED_VERSIONS` does not move: no release has carried the 1.0.0
  pin yet, so the one-release grace for `0.8.0`–`0.6.0` has not started.

### Changed — the spec pin moves to `spec/v1.0.0`

- **The pinned upstream revision is `spec/v1.0.0` (`5f16d81b`), up from
  `spec/v0.9.0`.** Re-vendored and regenerated: `UPSTREAM_PROTOCOL_VERSION` is
  `1.0.0` and upstream's own supported list is just `1.0.0, 0.9.0`; 106 actions
  (47 client-dispatchable), 308 reducer fixtures and 67 round-trips — all pass.
  Every reducer change in 1.0.0 is additive.
- **`DEFAULT_SUPPORTED_VERSIONS` is `("1.0.0", "0.9.0", "0.8.0", "0.7.0",
  "0.6.0")`.** The three MINORs upstream dropped stay for one release, per
  `UPSTREAM.md` step 8.
- **A tenth reducer, `canvas`** (experimental): `canvas/stateChanged` replaces
  the whole state. `classify()` knows `ahp-canvas:` and the shape classifier
  keys on `canvasId`.
- **Chat:** `chat/backgroundWorkSet` / `chat/backgroundWorkRemoved`,
  `chat/movableChanged`, `chat/changesetsChanged`, `chat/canvasesChanged`,
  `chat/isReadChanged` and `chat/isArchivedChanged`. **Session:**
  `session/chatsReordered` (an exact permutation or a no-op) and
  `session/mcpServerBackgroundRequested`.
- **Breaking: negotiation follows the spec's caret rule.** `negotiate()` picks
  the highest offered version inside `^baseline` for any supported baseline and
  returns it verbatim, so an offer *above* a baseline (`1.10.0` against
  `1.0.0`) is now accepted, where it used to be refused. A malformed entry now
  raises the new `InvalidProtocolVersionError` (a `ValueError`) instead of
  being skipped. `parse_version()` rejects leading zeros and a trailing newline,
  which the old `re.match`-with-`$` pattern let through. Gated on upstream's new
  22-case `version-negotiation.json`, vendored and loadable through
  `conformance.version_negotiation_cases()`.
- The JS-semantics oracle grows from 81 to **102** cases, covering every new
  branch; the 81 existing cases reproduce unchanged against the 1.0.0 reducers.

### Changed — the spec pin moves to `spec/v0.9.0`

- **The pinned upstream revision is `spec/v0.9.0` (`60706330`).** Re-vendored
  and regenerated: `UPSTREAM_PROTOCOL_VERSION` is `0.9.0`, 96 actions (44
  client-dispatchable), 272 reducer fixtures and 44 round-trips — all pass.
  `DEFAULT_SUPPORTED_VERSIONS` is `("0.9.0", "0.8.0", "0.7.0", "0.6.0")`.
  `channels-automation/commands.ts` joins the vendored per-channel command
  files.
- **Two new reducers, `automation` and `automationRun`** — nine in all. The
  shape classifier checks `claim` and `automation` before `lifecycle`, which
  terminal and automation-run state now carry too; `classify()` knows
  `ahp-automations://` and `ahp-automation-run:`; the schema gate maps both
  new kinds.
- **Chat: turn errors are response parts, and turns can resume.** `chat/error`
  appends its `ErrorResponsePart` to the ended turn (`Turn.error` is gone),
  `chat/responsePart` drops an error part, and `chat/turnResume` reopens the
  latest errored turn when its last part is `resumable: true`.
- **No reducer reads the clock.** `modifiedAt` is the action's `startedAt` at
  turn start and `startedAt + duration` at turn end, via the new
  `clock.add_milliseconds_to_timestamp` — a port of
  `new Date(Date.parse(t) + d).toISOString()`, verified against V8 on 19 edge
  cases. One deliberate divergence: where that expression throws (unparseable
  `startedAt`), upstream rejects the action and strands the turn; this port
  ends the turn and keeps the previous `modifiedAt`.
- **`_end_turn` is JSON-faithful:** it no longer writes `"usage": null`,
  `"activeTurn": null` or `"duration": null` where the reference emits no key
  (or `0` for a null duration) — found by the new oracle cases.
- Terminal: `terminal/exited` writes `lifecycle: {status: "exited", exitCode?}`.
  Session: the failed lifecycle is `failed`. Changeset: `contentChanged` no
  longer carries `error`. Annotations: `annotations/updated` copies `origin`,
  not `turnId`. Errors: `ContentNotFound` is removed.
- The JS-semantics oracle grows from 63 to **81** cases, covering the automation
  reducers, turn resume, error parts, derived `modifiedAt`, and the terminal
  lifecycle.

### Changed — the spec pin moves to `spec/v0.8.0`

- **The pinned upstream revision is `spec/v0.8.0` (`7153143f`), up from
  `spec/v0.7.0` (`ea6fae67`).** The vendored corpora, schemas and TypeScript
  inputs are re-vendored and `_generated.py` regenerated:
  `UPSTREAM_PROTOCOL_VERSION` is `0.8.0`, there are 86 actions (39
  client-dispatchable), and the reducer corpus grows from 247 to **256**
  fixtures — all nine new ones in `session`, and all 256 pass.
- **The session reducer ports every 0.8.0 change.** Only
  `channels-session/reducer.ts` differs between the tags; the diff was read by
  hand, per `UPSTREAM.md`:
  - `session/workingDirectoryReplaced` (new, client-dispatchable) is an atomic
    compare-and-swap on one working directory, deduplicating against the
    replacement;
  - `session/customizationToggled` now carries a complete `enablement` decision
    list that **replaces** the previous one — plugins and MCP servers store it
    verbatim, other customizations derive the legacy `enabled` flag from its
    first entry. **Breaking on the wire:** a toggle carrying only `enabled`
    (the pre-0.8.0 shape) is now a no-op. Upstream throws on it; as with
    every other throw site, this port degrades to the branch's no-op instead;
  - a `toolClientExecution` entry in `inputNeeded` no longer raises
    `SessionStatus.InputNeeded` — it is work delegated to a client, not a
    prompt, so the session stays `InProgress` while it runs.
- **`DEFAULT_SUPPORTED_VERSIONS` is `("0.8.0", "0.7.0", "0.6.0")`.** It widens
  because the vendored tables now cover 0.8.0, and does not narrow because
  upstream still declares 0.7.0 and 0.6.0 supported. The reducers are 0.8.0's
  for every negotiated version, so the `customizationToggled` shape change
  above applies to older clients too — exactly as it does against upstream's
  own reducer.
- The `Customization.plugin` wire spec takes `enablement` in place of
  `enabled`.
- The JS-semantics oracle grew from 51 to **63** cases, regenerated from the
  0.8.0 TypeScript reducers: the undefined-vs-null and `===` edges of
  `workingDirectoryReplaced`, the non-throwing malformed `enablement` shapes,
  and the client-execution exemption from `InputNeeded`. Every pre-existing
  expectation is unchanged.

### Documentation

- **The upstream watch record in `UPSTREAM.md` is re-verified as of
  2026-08-13, and its old claim retired.** `spec/v0.7.0` is still the newest
  spec tag, so the pin stands — but the recorded "the tag→HEAD `types/` diff
  is three cosmetic files" is no longer true: unreleased 0.8.0 work on
  upstream `main` now touches the session-channel reducer, state and actions,
  reshapes the `session/customization*` fixture family, and rewrites all five
  published schemas. The record now says so, and says the next bump is a full
  absorb. Also noted: `@microsoft/agent-host-protocol@0.7.0` reached npm on
  2026-08-06, built from the same tag this pin vendors.

### Changed — public on GitHub, deliberately not on PyPI

- **The distribution model is settled: these repositories are public, and the
  packages install from GitHub, not from an index.**
  `pip install "ahp-protocol @ git+https://…"`, with releases pinned by
  tag and the built wheel and sdist attached to each GitHub release. The
  `publish.yml` workflow is `release.yml` now: the same gates — tag must match
  `__version__`, the wheel is installed and run from outside the checkout, the
  CHANGELOG must describe the version — and then the GitHub release, with no
  upload after it. The trusted-publisher setup, the `pypi` environment and the
  index-driven "protocol must publish first" ordering all cease to exist; what
  remains is a documented *install* order (this package before its consumers,
  since their `~=` pins resolve against the installed environment). CI checks
  out the sibling repositories without a token, which public repositories make
  the ordinary case rather than the fallback.

### Fixed — CI and release mechanics

- **`consumers-still-build` could not install either consumer.** Three defects
  at once, none of which can fail locally: it checks out two *private*
  repositories with a `GITHUB_TOKEN` scoped to this one; the client has since
  moved its dev requirements to a PEP 735 group, so `.consumer[dev]` names an
  extra that does not exist — which the job's own comment predicted and could
  not detect; and `--group` is a pip 25.1 feature while `setup-python` installs
  whatever pip the interpreter build bundled, so `check` and
  `codegen-is-reproducible` were one runner image away from failing on "no such
  option". The consumers' installs are now spelled out per consumer in the
  matrix rather than hidden behind a `||`, so the next move breaks this file
  loudly.

- **PyPI was published to before the gates, not after.** `publish` needed only
  `build`, and `release` needed `publish` — so the CHANGELOG gate, which lives
  in `release` and exits non-zero when a version has no section of its own, ran
  *after* the upload it exists to guard. PyPI does not let a version be
  replaced, so a release nobody described would have been permanent the moment
  that gate first fired. A GitHub release for a version that then fails to
  upload is recoverable in a click, which is the direction the irreversibility
  should point.

### Added

- **`ahp_protocol.conformance.schemas`** — the vendored JSON Schemas as
  an assertion, shipped rather than kept in `tests/`. A host and a client each
  need to prove the same thing about opposite directions of the same wire, and
  two copies of that file is exactly the drift this package exists to prevent.
  `jsonschema` is imported at module scope and is deliberately NOT a dependency:
  whether a missing validator should skip a test or fail a build is the caller's
  policy, not ours.
- `SECURITY.md`, and a disclosure path. This package performs no I/O, so its
  surface is not what it can reach but what it computes for the peers that trust
  it — the reducers, and `IS_CLIENT_DISPATCHABLE`, which is the table a host
  uses to decide whether a peer may dispatch an action at all.
- A tag-triggered publish workflow using PyPI trusted publishing (OIDC), with a
  wheel that is installed and RUN from outside the checkout before it is
  released (`scripts/smoke_wheel.py`).
- A non-blocking CI job that builds and tests both consumers against this
  package's `main`. It is a floor, not a leaf: a change here that breaks the
  host or the client has broken the point of the extraction, and finding that
  out at their next release is too late.

### Removed

- `scripts/check_sibling_drift.py` and its CI job. It existed to make divergence
  visible while the host still carried its own copy of this tree — and that
  premise stopped being true when the host migrated onto this distribution.
  Packaging enforces what the script watched for: there is one copy now, and you
  cannot import upwards across a wheel. Its docstring had become the thing
  `AGENTS.md` warns about, a document asserting the absence of something that
  shipped.

### Changed

- **Renamed from `agent-host-protocol` to `ahp-protocol`** (import `agent_host_protocol` → `ahp_protocol`), and moved into the `ahp-py` monorepo as `packages/ahp-protocol`. Tags are now per package: `ahp-protocol/v<version>`.
- The version is single-sourced from `__init__.py` through hatchling's dynamic
  version. It was declared in two places, which is how the sibling host shipped
  `0.0.0` twice.

### Fixed — a three-repo conformance review against the pin

An adversarially-verified review against the vendored `spec/v0.7.0` sources,
with the js-semantics oracle regenerated from the real pinned TypeScript
reducers as the acceptance gate. Each fix is pinned by a test.

- **The `-32005` error data emitted `supportedProtocolVersions`.** The pinned
  `UnsupportedProtocolVersionErrorData` declares exactly one field,
  `supportedVersions` (`errors.ts:157`; required by `errors.schema.json`) — a
  conformant client read the one frame that explains a handshake failure as
  empty. The sibling host's local workaround is retired.
- **The chat reducer matches the reference on peer-controlled data**:
  strict-equality (`===`/`indexOf`) id lookups (`True` is not `1`, a
  structurally-equal object id matches nothing), JS-truthiness gates (`{}`
  approves, `''` contributor is ignored), and JS object-spread of non-mapping
  `chat/inputCompleted` answers (a string spreads to index keys, a number to
  nothing) where the port raised `TypeError` on peer JSON.
- **Tool-call state literals now carry JS member semantics**: a member the
  reference computes as `undefined` is absent from the produced state — as
  `JSON.stringify` emits it — where the port wrote explicit `null` for
  `toolName`, `displayName`, `intention`, `contributor`, `_meta`,
  `invocationMessage`, `toolInput` and `usage` across the whole tool-call
  machine, and `chat/usage`/`chat/toolCallContentChanged` overrides delete the
  key exactly where the reference's literal-over-spread does. The oracle
  distinguishes the two spellings verbatim; the null-normalising corpus never
  could.
- **Session and root reducer omit-vs-null fixes**:
  `session/mcpServerStateChanged` omit-to-clear for `channel`/`state`,
  `session/changesetsChanged` null clears the catalogue (pinned fixture 146)
  while `[]` sets an empty one, `creationFailed`/`customizationToggled` and
  the id reads follow `js.get`; the root reducer no longer raises `KeyError`
  on actions with missing properties and clears omitted full-replacement keys
  as the reference does.
- **`MemoryTransport.receive()` returns `None` persistently after
  end-of-stream** — previously the side whose peer closed hung forever on the
  second call.
- The schema gate covers `resourceWatch` snapshots (was `KeyError`) and
  validates `authenticate` results instead of skipping them; `now_iso` joined
  the clock module's `__all__`; the shared `Transport.receive()` contract
  documents the one-raise-per-malformed-frame rule both peers rely on.

### Added — from the same review

- **`NOTIFICATION_INTRODUCED_IN`** — the pinned `registry.ts` 8-method
  notification→version table, vendored through the generator so a pin bump
  that adds a notification cannot land without its version. Inert at this pin
  (every method predates the oldest negotiable version) and pinned as such.
- **The js-semantics oracle grew from 43 to 51 cases**, adding the chat
  reducer to its coverage — including the case that caught the tool-call
  member-spelling divergence above. One documented divergence is pinned where
  the oracle cannot be matched without leaking a sentinel into consumer state:
  a *repeated* absent-`directory` `chat/workingDirectorySet` appends a second
  null image where the reference's in-memory `undefined` dedupes; the
  reducer's comment records the trade.

Extracted from [`ahp-host`](https://github.com/jackhumbert/ahp-py/tree/main/packages/ahp-host),
where all of this code was written. See [ADR 0002](docs/decisions/0002-extraction.md).

### Added

- Wire types, `TypedDict` views, `TypeSpec` validation and the generated
  upstream data tables (`types/`).
- All seven state reducers, the injectable clock and `js.py` (`reducers/`).
- Protocol-version negotiation (`versions.py`), the error taxonomy
  (`errors.py`), channel URIs (`channels.py`) and the transport abstraction with
  an in-process pair (`transport/`).
- `errors.from_json()` — the receiving half of the error taxonomy, which a host
  never needed. Accepts **any** integer code: upstream's own
  `errors.schema.json` omits `-32011 Conflict`, and third-party hosts ship their
  own maps, so rejecting an unrecognised code would turn someone else's
  extension into a crash.
- `channels.reducer_for_state()` — a state **shape** classifier, verified
  against all 247 upstream fixtures' declared reducers with no unclassifiable
  case (root 7, session 70, chat 123, terminal 19, changeset 16, resourceWatch
  2, annotations 10).
- The vendored conformance corpora ship **inside the wheel**, so a downstream
  implementation can run the same gate. `tests/unit/test_packaging.py` builds a
  real wheel and asserts they are in it.
- `scripts/check_sibling_drift.py` — reports divergence from the sibling host's
  still-unmigrated copy of this tree.
- `tests/docs/test_readme_is_true.py` — executes every fenced `python` block in
  the README and derives its counts and version lists from the code.

### Removed

- `channels.reducer_name_for(uri)`. It was dead code that picked a reducer from
  a URI **scheme**, which is the exact failure the sibling's own invariant 15
  forbids: VS Code mints `<provider>:/<uuid>` for sessions and three
  `agenthost-terminal:` forms for terminals, so scheme routing binds no reducer
  at all and state freezes silently while actions keep arriving. Use
  `reducer_for_state()`, or bind the reducer when you register the channel.

### Fixed

- `conformance.corpus.CORPUS_ROOT` resolved to a `vendor/` directory outside the
  package, so an installed wheel carried a fixture loader and no fixtures. It
  now prefers the packaged tree and falls back to the source checkout.

### Notes

- Targets spec `spec/v0.7.0` (`ea6fae670c4012721fdc02d587b3a46ecdc871c0`).
  `DEFAULT_SUPPORTED_VERSIONS` is `0.7.0, 0.6.0`.
- `ahp-host` has since been migrated onto this package (the
  `check_sibling_drift.py` removal above records the moment the premise
  changed); both consumers now import the one copy.
