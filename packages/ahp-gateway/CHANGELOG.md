# Changelog

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning is [SemVer](https://semver.org/), independent of the protocol's.
Every release states the protocol versions it speaks.

## [Unreleased]

### Added — the nodes' display fonts (`ahp-py/fonts`)

- The fonts any connected node declares reach the surface in `InitializeResult._meta["ahp-py/fonts"]`,
  each `uri` rewritten like any other file URI of its node, so the surface's `resourceRead` goes to the
  node holding the file. Inventory order decides which font wins a codepoint two nodes claim; a font
  two nodes both declare is listed once. A malformed declaration is dropped, and so is one whose `uri`
  is not a `file:///` one: a node can only offer a file of its own.
- The same list is in the root snapshot's `_meta`, because a `reconnect` result has no `_meta` of its own:
  a surface learns there of a node that was down when it initialized. `tests/test_fonts.py`.

### Added — account quota routing

- Forward authorized account sources separately through connection-scoped opaque IDs; mark a
  source list incomplete when a node cannot supply its list. Each source names its node in
  `_meta["ahp-gateway/node"]`.

### Added — relaying an agent's extension requests (`ahp-py/clientExtension`)

- A node's `ahp-py/clientExtension` request reaches the surface connection that holds the session, and
  its result or error goes back to the node (and on to the agent) unchanged; the agent's params and the
  surface's result are opaque, so no file URI in them is rewritten. The surface's extension prefixes
  (`_meta["ahp-py/clientExtensions"]` at `initialize` and at `reconnect`) are passed on in that surface's
  own node link handshake (`open_node_link(ext_prefixes=)`), so the node's choice of which client answers
  sees them, and a reconnect replaces what an earlier connection advertised.
- Security-relevant: the node is not trusted to choose. The gateway asks the surface only when the session
  is one of that node's, the surface holds a subscription to it through that node, the method is under a
  prefix that surface advertised, and the session is not another principal's run (`_check_run_access`; whether the caller may drive
  or only view the session is enforced on the node); a refusal is `-32009`, handed to the agent as
  the client's error, malformed params are `invalid_params`, and no answer in time is
  `internal_error`. The validated params are what is forwarded, and a `channel` that differs from
  `session` is refused. A node that drops or a surface that
  disconnects fails the request, as for any node-to-surface request, and `request_timeout` bounds it.
  `tests/test_client_extension_relay.py`.

### Changed - `multipleChatProviders` is advertised when any node has it

- One node without it no longer disables it fleet-wide. A `createChat` with a `provider` on a session whose node lacks it is refused by the gateway (`InvalidParams` naming the node, as a bare host answers) before forwarding or claiming the chat URI.

### Changed — a node that is not connected answers `NotFound`

- "No node is connected", "node X is not connected" and a node's unavailability now answer `-32008` (`NotFound`) instead of `-32603`; the read-only node list uses the shared `_REFUSED` constant (`-32009`).

### Added — dropped-notification guard

- `tests/test_notification_methods.py` fails when the vendored upstream spec adds a server-to-client notification the node client neither forwards nor lists as deliberately not forwarded.

### Fixed — node-to-surface requests no longer wait forever

- A request a node makes of the surface now fails with a JSON-RPC error when that node drops, and after `Gateway(request_timeout=120.0)` seconds with "surface did not answer in time"; a late surface reply is ignored.

### Fixed — the per-surface outbox is bounded

- A surface connection's outbound queue is capped by `Gateway(outbox_limit=2048)`. A surface that stops reading is disconnected with a warning naming the connection and the limit instead of growing gateway memory; other surfaces are unaffected.

### Fixed — terminals and resource watches on a fleet

- `createTerminal` claims its client-chosen channel for the node that takes it, so the pipelined `subscribe` routes there without asking every node; one that names no node goes to the default node instead of being refused with "cannot tell which node". A client-named non-root `createResourceWatch` channel is claimed the same way.
- `resourceMove` and `resourceCopy` route by `source` and `destination`; one across two nodes is refused with `-32602` naming both nodes, rather than misrouting.

### Fixed — a `dispatchAction` for a node that is down is rejected

- A surface's `dispatchAction` on a channel whose node is known but not connected was dropped silently, leaving the surface's optimistic prediction applied. It is now echoed back with a `rejectionReason` naming the node. An action on a channel no node owns is still ignored without an echo, as the spec requires.

### Added — the gateway serves the search channel (`createSearch`, protocol 1.2.0)

- `createSearch` is no longer refused. The gateway keeps the `ahp-search:` channel itself (client-chosen, `AlreadyExists` on reuse, private to the creating connection) and splits the query over the nodes: each file root goes to the node it names (flat places aware), `sessions` to every node that offers it, `chatMessages` to each chat's owner. A kind a node does not advertise is never sent to it. Every chat must pass the read access check first (`PermissionDenied`, the same answer for an unknown chat), and a session result the connection may not see is dropped.
- Results come back in the surface's spelling and merge into one list. The lifecycle completes when every node has finished; it fails only if every node failed; with some failed it completes with `_meta["ahp-gateway/failedNodes"]`, and a node's `limitReached` and `_meta.truncated` are carried. `maxResults` goes to each node and holds on the merged total. A node that disconnects mid-search counts as failed.
- `search/queryChanged` restarts the search: a node still named keeps its search and is sent the new query, one that drops out is unsubscribed and one that comes in is opened. The last `unsubscribe` (or the surface closing) releases the search on every node.
- `InitializeResult.search.targets` is the union of the kinds the connected nodes advertise, omitted when none does.
- `Gateway(max_searches=8)`: concurrent searches per connection; one more is `PermissionDenied` naming the limit.
- A search lives and dies with its surface connection (a `reconnect` is a new connection with fresh node links), so there is no grace period to resume in; a search nobody subscribes to is released after 60 seconds, as ahp-host does.

### Added — `x-createModelResponse` (`ext-model-responses`) is routed

- The command and its private `x-model-response:` channel pass through like any other command and channel. The client-chosen `channel` is claimed for the node that takes the command, so the pipelined `subscribe` routes there on a fleet. Every surface dials its own link to a node, so the node's "only the creating connection" rule keeps the channel private to the creating surface; a test proves a second surface can neither subscribe to it nor take its URI.

### Changed — orchestrator sessions are owned

- An orchestrator session and the sessions it started are now refused to every principal but the one who started them, as flow runs already were. Before, any principal admitted to the node could read or drive them.

### Added — session sharing is routed

- `ahp-py/shareSession` and `ahp-py/sessionGrants` route to the session's node, and `_meta["ahp-py/sessionSharing"]` is advertised only when every node does.

### Added — `principal_headers`

- `ahp_gateway.ws.principal_headers(token, ...)` is a `CredentialSource` that presents the admitted principal to a node as percent-encoded `X-AHP-Principal` / `X-AHP-Groups` headers beside a token, for `ahp_host.core.policies.gateway_principal` to trust.

### Added — `validateAutomation` is routed (upstream `main` @ `22202f65`)

- A new definition goes to the node its create would: the template's folder, else the node
  offering its provider, else the first that hosts automations. A folder on a node without
  automations is refused with `-32009`. An existing `automation` goes to its owner, and an
  unknown one is `NotFound`. It counts as a read for the run access check.
- `automations.validate` is advertised when every node that hosts automations advertises it.

### Fixed — `oneTime`, `targets` and `customizations` reach the surface

- `automations.oneTime` and `automations.customizations` are advertised when every node that
  hosts automations advertises them, as `validate` is. They were dropped before.
- `automations.targets` is advertised when every such node advertises it, holding only the run
  targets (`previousSession`, `chat`) that all of them offer.

### Changed — search and model sources are refused (upstream `main` @ `5c4fd945`)

- `createSearch` was refused with `-32009` before routing (it is served now; see above): a lone
  node would otherwise have searched sessions and chats the gateway's access check was never
  asked about.
- `modelSourceRegistration` is dropped from every merged agent, and a model source action on
  the root channel is echoed with a `rejectionReason` rather than dropped.
- `fetchDeferredTurns` counts as a read for the run access check, like `fetchTurns`.

### Changed — `ahp-protocol ~= 0.2.0`: protocol 1.2.0 and 1.1.0 offered, 0.8.0 and older refused

- The pin moves to `ahp-protocol ~= 0.2.0`, whose `DEFAULT_SUPPORTED_VERSIONS` is `1.2.0, 1.1.0,
  1.0.0, 0.9.0`. A client or host that offers only `0.8.0`, `0.7.0` or `0.6.0` is refused with `-32005`.

### Added — per-chat agents (upstream `c301d494`)

- `InitializeResult.multipleChatProviders` is advertised to surfaces only when every connected
  node advertises it (`_agreed_handshake_fields`, beside `completionTriggerCharacters`).
  `createChat.provider` reaches the session's node untouched; a provider that node does not
  serve is its `InvalidParams`, which the gateway passes through (pinned by tests against real
  hosts).

### Added — `authenticate.target`

- A targeted `authenticate` (`target`: one MCP server in one session) is routed only to the
  node that owns `target.session`, with the target unchanged, instead of being offered to
  every node: a token scoped to one server never reaches machines that have no such server.
  A target naming an unowned or disconnected session, or no session (including an unknown
  `kind`), is refused with `InvalidParams` before any node is called. It is a write into its
  session, so another principal's flow run is refused as for any other write there.
  Untargeted pushes are unchanged.

### Fixed — review fixes (security)

- Flow-run isolation is checked on every path to a run's channels: `subscribe`,
  `initialize.initialSubscriptions`, `reconnect.subscriptions`, every routed request
  (`disposeSession`, `fetchTurns`, `createChat`, ...) and every client action
  (`chat/pendingMessageSet`, `chat/turnResume`, ...), not only `subscribe` and
  `chat/turnStarted`. Any chat of a child is covered, and a flow session and its chats are
  readable only by their owner.
- Node admission is asked on every orchestrator link use, so a principal who loses a group
  is refused on its next flow.
- On a `passthrough_node` connection, a `file:` URI bound for another node is refused
  instead of being read as that node's path.
- `client_files = "refuse"` matches the scheme case-insensitively, covers
  `vscode-agent-host:` too, and applies to the session-config methods before routing.

### Fixed — review fixes

- Flat places gives a node without named roots one URI spelling both ways.
- An unreachable flow child's node is redialled with a backoff (5 s doubling to 60 s), not
  on every poll.
- A flow child running a client tool reports `working`, not `waiting`.
- Any local-file spelling (`FILE:`, `vscode-agent-host:`) routes to the passthrough node.

### Changed — review fixes

- Listing `ahp-file:///` asks every node for its roots at once.

### Added

- **`_meta["vscode.autonomousAutomations"]: true`** in the handshake when every node that hosts
  automations advertises it, so VS Code accepts the merged catalogue.

- **`Gateway(passthrough_node=...)`.** Opt-in, per connection: a node id, or a callable taking
  the authenticated `Principal` and returning one or `None`. That node's `file:` URIs cross
  the gateway verbatim in both directions, so the client sees real absolute paths; the root
  `defaultDirectory` is the node's own; `client_files="refuse"` does not apply. `ahp-file`
  URIs still route (other nodes are reachable only by them: the `file:///<node>/...` client
  alias is not read on such a connection). An id the principal is not admitted to is ignored. Default `None`: no change.
- **`Gateway(flat_places=<callable>)`.** `flat_places` also accepts a callable taking the
  authenticated `Principal` and returning a bool, resolved once per connection after
  authentication. A bool behaves exactly as before.
- **`Gateway(client_files="refuse")`.** Opt-in (default `"passthrough"`, unchanged). A new
  session's folder (`workingDirectories`, `workingDirectory`, `uri`, `root`, `cwd`) that is
  still a `file:` URI after the `file:///<node>/...` alias - a mistyped or unconnected node
  id, or a bare `file:///` - is refused with InvalidParams "no node 'X' is available to this
  connection", instead of falling through to provider routing and opening the session at
  another node's default root. Applies to `createSession`, the `resolveSessionConfig` /
  `sessionConfigCompletions` default-node fallback, and a new automation's session template.
  `tests/test_gateway.py`.

### Fixed

- A surface that spells the catalogue or root channel without the empty authority
  (`ahp-automations:`, `ahp-root:`) gets the merged snapshot from `subscribe`, `initialize` and
  `reconnect`, and its `unsubscribe` and `dispatchAction` are treated as the merged channel, never
  routed to a node. The snapshot's `resource` echoes the surface's spelling.

## [0.1.0] - unreleased

### Added — release preparation (M18)

- `scripts/smoke_wheel.py` checks an installed wheel from outside the checkout (CI's wheels job and release.yml run it).
- `RELEASING.md`: the release procedure and the release order.

### Changed — release preparation (M18)

- The version is 0.1.0 (was 0.1.0.dev0).
- The ahp-client pin is back to `~=0.1.0`.

Under construction. `docs/plan.md` is the design and its §7 is the build order.

### Added

- **Per-principal running cap (M16).** `OrchestratorConfig.max_running_per_principal`
  (default none, `>= 1` when set): a flow `start_session` also waits until the sessions
  the principal still has running across all its flow sessions are under the cap, and
  gives up after `slot_wait` with "N sessions of yours are still running across your
  runs after waiting Ns" ("1 session of yours is ...", and "1 of your sessions is ..."
  for the per-session cap). The principal's count is taken and a slot reserved under a
  per-principal lock (`Orchestrator._principal_gates`, dropped when idle), but no start
  waits inside it: a flow session waiting for its own `max_running` slot does not hold
  back the principal's other flow sessions. The model-facing orchestrator start path is
  unchanged. `tests/test_quota_gateway.py`.
- **`activity` on flow `wait_for_sessions` rows (M16).** Each row of a session the
  gateway could open carries `activity`, an opaque fingerprint of the session's chat (its
  turn count and active turn) that changes with every delta, reasoning or tool call, so
  an engine's idle watchdog can tell a busy session from a silent one between status
  changes. `tests/test_fleetgw_wait.py`.
- **Delegation origin on flow-started sessions.** The flow `start_session` tool takes
  optional `originChat` and `originToolCall`; with both, the node session is created
  with a delegation `origin` naming the flow session, that chat and that tool call
  (`createSession` `_meta["ahp-py/origin"]`, plain AHP to the node).
- **Fleet tools for flow sessions.** Sessions of the agents in
  `OrchestratorConfig.flow_agents` (default `["flow"]`) are joined by the
  gateway as an active client offering `start_session`, `wait_for_sessions`,
  `read_session` and `stop_session`, for a workflow engine rather than a model.
  Sessions are started as the principal who started the run, only on nodes the
  registry admits them to, and a run can only drive sessions it started. The
  requested config is never looser than `child_config`. Flow sessions and what
  they started are kept in `state_path` and rejoined after a restart.

- **Waiting and reading for flow sessions.** `wait_for_sessions` and
  `read_session` return each session's status, final text, validated
  structured result and usage. A flow `start_session` waits for a free slot
  under `max_running` (up to `slot_wait`) instead of refusing, and the gateway
  refuses a `chat/turnStarted` from any user other than the one the flow
  session runs as.
- **What a run started is its principal's.** A subscribe or dispatch from
  another principal on a session a flow run started, or on its chat, is
  refused (`-32009`, or the action echoed back rejected); such sessions are
  still listed. Each flow child's chat is recorded for this, in `state_path`
  too.
- **`max_running` across a gateway restart.** It is counted per flow session
  from the nodes: a restarted gateway opens each recorded child it has not
  seen finish and asks, instead of counting only the sessions it happened to
  have open, which let a run start `max_running` more beside the ones still
  running. Children seen finished are recorded as such in `state_path`.
- Docs: README "Fleet tools: the orchestrator and flow sessions" and
  `docs/plan.md` §10 "Fleet tools for flow sessions" (the principal rule,
  config, effort dropped under a `child_config` effort, `max_running` per flow
  session, restarts and limits).

### Fixed

- The orchestrator's `start_session` and `list_folder` no longer fail on a
  Windows folder path (`C:\...`) under Python 3.14, where `PurePath.as_uri()`
  is deprecated (an error under warnings-as-errors). The `file:` URI is spelled
  by hand, identical to the stdlib's.

### Changed — AHP 1.1.0 (upstream `main`, unreleased)

- **A surface's `flowControl` is not passed to a node.** Windowed delivery is
  a credit loop per hop that the frame router does not run, so the gateway
  declines the offer and the surface gets ordinary delivery.

### Changed

- **Speaks AHP 1.0.0** through `ahp-protocol`'s `spec/v1.0.0` pin. A malformed
  entry in `protocolVersions` is refused `-32602` instead of being skipped.
- **Renamed from `agent-host-broker` to `ahp-gateway`** (import `agent_host_broker` → `ahp_gateway`), and moved into the `ahp-py` monorepo as `packages/ahp-gateway`. "Broker" is "gateway" throughout, including the root-state `_meta` key: `agent-host-broker/nodes` → `ahp-gateway/nodes`. Tags are now per package: `ahp-gateway/v<version>`.
- **File URIs reach the surfaces as `ahp-file`, not `file`.** `ahp-file:///<node>/<rel>`
  is a path under the node's root (its `defaultDirectory`), and
  `ahp-file://<node>/<path>` anything outside it. `file:` is left to mean the
  client's own machine. Replaces `file://<node>/<path>`.
- A shared provider id across nodes is one agent offering every node's models;
  the working directory picks the node.
- **A shared agent's `capabilities` are what every machine running it can
  keep**, not the first machine's. `multipleChats`, `fork`, `sideChat` and
  `primaryReplacement` are offered only where all have them; `immutablePrimary`
  wherever any has it. A surface no longer offers "new chat" on a fleet where
  one machine would refuse it.
- **`subscribe` passes the surface's `view` and `delivery` to the node**, and
  `listSessions` everything but its page window; both were dropped.
- **The surface's `locale` reaches every node**, so a node localises the
  confirmation option labels it shows that surface. Its `capabilities` are
  deliberately not passed on (`docs/plan.md` §9).

### Added

- **Telemetry.** The gateway advertises `InitializeResult.telemetry` - its own
  `ahp-otlp://logs`, `ahp-otlp://traces` and `ahp-otlp://metrics`, each when
  any connected node emits that signal - and a subscription to one subscribes
  to the signal on every such node, relaying their OTLP batches verbatim onto
  the gateway's channel, and only while the surface holds it. Previously the
  field was never advertised, so no surface could ask. Logs are offered as
  `ahp-otlp://logs{?level}` when every logging node filters by level, and the
  level is expanded into each node's own template. Not resumed by a
  `reconnect`; the client re-subscribes. See `docs/plan.md` §9.
- **Content refs route to the machine that minted them.** A `resourceRead` or
  `resourceResolve` of a `ContentRef` URI - a diff's before and after under
  the host's private `ahp-changeset-content:` scheme, a large tool result -
  goes to the node whose payload named it, and is never rerouted if that node
  is gone. One this connection never saw is asked of each node in inventory
  order. Previously any such read was refused as ambiguous once more than one
  node was connected. Variable-free changeset `uriTemplate`s now route
  directly instead of by asking every node.
- **`moveChat` into a session on another machine is refused** (`-32602`)
  before any node sees it; a move between sessions on the chat's own machine
  is relayed. A `createChat`'s new chat URI routes before any payload names it.

- **The orchestrator** (`Gateway(orchestrator=OrchestratorConfig(...))`,
  `Gateway.start()` / `aclose()`). An `orchestrator` agent in the merged list
  whose sessions run a real agent with fleet tools: list machines and folders,
  start sessions, then message, read, wait for and stop the sessions it
  started. The gateway runs the tools over supervised links of its own, one
  per (principal, node), and rejoins after a restart or a dropped link.
  Workers run with a fixed config (default `permissionMode: auto`). Nothing
  answers their approvals, the orchestrator can only drive sessions it
  started, and `max_running` caps how many run at once. See `docs/plan.md`
  §10.
- **Automations across machines.** The gateway merges every node's
  `ahp-automations://` catalogue into one and advertises `automations` when
  any node hosts them. A new automation goes to the machine its folder names
  (else one running its agent, else the first that hosts automations); edits,
  runs, history paging, run channels and cancellation follow the automation's
  owner. See `docs/plan.md` §9.
- **Each machine's own view, in its node-list entry.** A connected node's
  entry under `ahp-gateway/nodes` now also carries its `serverInfo`,
  its root `_meta` (as `meta`) and its root `config`, verbatim. The merge
  keeps none of these - `config` is still never advertised at the root
  (invariant 4) - so a host's extensions (a copilotd's per-process sealing
  keys in `_meta.copilot.encryptionKeys`, its host name and projects in
  `config.values.copilot`) previously vanished behind the gateway. Carried,
  not interpreted.
- **Jitter on node redial.** `Gateway(redial_jitter=0.25)` spreads each redial
  delay across +/- that fraction, so one node's recovery does not bounce
  every surface into reconnecting against every node at the same instant.
- **The machines behind the gateway, in `RootState._meta`.** Under
  `ahp-gateway/nodes`, one entry per admitted node: `id`, `label` (the
  record's `metadata["label"]`, else the id), `folder` (`ahp-file:///<id>/`),
  `connected`, and the provider ids of the `agents` it runs. AHP has no notion
  of a machine, and a stock client needs none - an agent offered on several
  machines is one agent and the folder picks the machine - but a client can
  now say "Claude on studio", group by machine, and offer only the agents a
  folder's machine runs. Sent in the root snapshot only (there is no root
  action for `_meta`); the list is fixed for a connection's life.

### Fixed

- **A folder on another machine is refused out loud.** A `dispatchAction`
  naming another node's file (say a `session/workingDirectorySet` of a folder
  on node B, on a session owned by node A) is still not relayed, but is now
  echoed back to the dispatching surface with a `rejectionReason` and its
  `origin`, stamped from the gateway's `serverSeq`. It used to be dropped
  silently, leaving the surface's optimistic prediction applied.
- **A machine that is off no longer costs every connection 10 seconds.** The
  handshake waits for its slowest node, and a node that never answers held
  every `initialize` and `reconnect` for the whole `connect_timeout`. The
  gateway now remembers which nodes failed their last dial, from any
  connection, and gives those only `Gateway(known_down_timeout=1.0)` at the
  handshake. The background redial still allows the full timeout, and a node
  that answers is no longer marked down. Measured on the deployed gateway with
  one machine off: every handshake took 10.07 s. The log line for a failed
  dial now names the error (`TimeoutError()`), where it printed nothing.
- **`authenticate` works with more than one node.** It names only a resource,
  so the gateway refused it ("cannot tell which node authenticate is for"),
  leaving an agent that signs in through it (VS Code's Copilot) unusable in a
  fleet. It now goes to every node whose agents advertise that resource, or to
  every node when none does, and succeeds if any accepts.
  `docs/plan.md` §9 still listed it as refused; it now describes the fan-out.

### Added

- **The multiplexer** (`ahp_gateway.core.Gateway`): one AHP endpoint for
  the surfaces, one `AhpClient` link per admitted node. It routes requests by
  channel owner, file-URI authority or provider; merges `listSessions` and the
  root channel across nodes; restamps actions onto one `serverSeq`; and relays
  host-initiated requests back to the surface. File URIs are shown to the
  surfaces as `file://<node>/path`. Speaks AHP 0.7.0 and 0.6.0.
- **The registry**: `NodeRecord`, `Principal`, and a declarative
  `StaticInventory` with group-based admission (closed by default).
- **WebSocket edges**: `WebSocketNodeConnector` dials nodes with the client
  sibling's transport, and `serve_gateway` serves the surfaces with the server
  sibling's WebSocket server.

- **Reconnect**: answered with the snapshot arm from fresh node reads, so a
  surface can reconnect to any gateway instance. Channels are found by asking
  the nodes when no node has named them yet.
- **Node recovery**: a lost or initially unreachable node is redialed with
  backoff, and the surface is bounced once it answers, so it resyncs from
  fresh snapshots. A lost node's channels are refused, never rerouted.

### Changed

- `ahp-client` is pinned `>=0.1.0.dev0,<0.2` until it releases 0.1.0.
- CI checks out and installs the server and client siblings as well as the
  protocol.

- **Scaffold.** Packaging (hatchling, single-sourced `__version__`), the
  layer skeleton (`core` / `registry` / `ws` / `relay`), `mypy --strict`,
  ruff, two import-linter contracts, and the family's CI shape (sibling
  checkouts supplying the GitHub-distributed dependencies).
- **The design**, in `docs/plan.md`: two planes (AHP data plane unmodified,
  control plane beside it), the reachability split (dial-in vs. dial-out
  relay), the trust model (per-user node accounts; identity gates the session,
  the OS gates the filesystem), and the build order.
- VS Code's spelling of the tree, `file:///<node>/...` (it browses a host as
  `file:` from the path of its `defaultDirectory`), is accepted inbound as
  that node's `ahp-file` URI; `file:///` is the list of nodes for resource
  commands.
- `ahp-file:///`, answered by the gateway: one directory per connected node, and
  the surfaces' `defaultDirectory` when more than one is connected.
- Plain chats and pre-folder session settings go to the first connected node
  offering the agent, instead of being refused as ambiguous.
