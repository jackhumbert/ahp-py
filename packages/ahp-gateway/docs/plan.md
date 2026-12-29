# Plan

The design of the gateway, captured from a design conversation about running
agent fleets across many machines.

## 1. What this is

A Python implementation of the one new component in a federated AHP fleet:
the **gateway**. It implements **both** AHP edges:

- an AHP **host** facing the surfaces (web, Windows, CLI), so every surface
  speaks plain AHP to one endpoint behind one login, and
- an AHP **client** facing each node, because AHP is strictly
  client-dials-host and the agent loop, filesystem and terminal are all
  host-side.

Nodes implement the AHP server only. Surfaces implement the AHP client only.
The gateway implements both, and is the only thing in the family that does.

```
web / windows / cli  ──AHP client──▶  ahp-gateway  ──AHP client──▶  dial-in node (server room / VM)
                                        │  SSO auth                      ──AHP client──▶  another reachable node
                                        │  node registry + per-node authz
                                        │  session→node routing / aggregation
                                        └──relay──◀──outbound registrar──  laptop / roaming VM node
```

## 2. Two planes

Keep AHP as the unmodified **data plane** so any stock AHP client (VS Code)
still works against a bare node with no fleet in sight. All fleet logic lives
in this **control plane**:

| Layer | Concern | New protocol? |
| --- | --- | --- |
| Below AHP (transport) | relay / reverse-tunnel for NAT'd nodes | No - a tunnel carrying AHP frames verbatim (yamux / HTTP-CONNECT / `ssh -R` / wireguard) |
| AHP itself (data plane) | turns, approvals, resources, terminal | **Unchanged** - gateway↔node is just AHP |
| Beside AHP (control plane) | registry, SSO authz, health, routing/aggregation | Not a wire protocol - a directory + REST the gateway owns |

The only new wire contract this project owns is the **dial-out node's
registration + heartbeat handshake** ("I'm `<node>`, here's my
identity/roots, keep this tunnel alive"). Everything session-level rides AHP
untouched.

Federation stays **out of the AHP packages** even though the family is owned
by the same people: a lone node must stay speakable by a stock AHP client,
and coupling "talk to one host" to "talk to the fleet" would force every
client to carry the extensions.

## 3. Reachability splits the nodes

- **Datacenter / VM nodes** - dial-in. The gateway connects to them as a
  client over the network, behind a reverse proxy; a PKI wildcard certificate
  covers the fleet's domain. Server-only on the node.
- **Laptops / roaming VMs** - NAT'd, cannot be dialed. The node reaches
  *out*: an outbound registrar dials the gateway and the gateway tunnels the
  AHP WS back through that pipe. The only place a node runs client-shaped
  code, and it is the relay, not AHP.

Open fork (§6): relay-everything vs. direct-for-reachable. Starting lean:
relay-everything for uniformity, direct-connect as an optimization once
latency/load justifies it.

## 4. Trust model

Run each node's AHP host **as the signed-in developer's own OS account**,
not a shared service user. Then filesystem + terminal reach is that user's
real OS permissions, which sidesteps the reason a shared-service deployment
must ship read-only stubs: running as a service account and rooting the
provider at a shared directory would leak that directory's secrets to every
session.

Division of authz: **the OS** gates files/shell on a node; **the gateway's
identity check** gates whether you may start a session on that node at all.
This also retires a static bearer token as the fleet's gate: per-node authz
keys on identity-provider groups/app-roles, the same mechanism that gates
the surfaces.

## 5. Package layout

```
src/ahp_gateway/
  core/       interfaces: node connection, session route, aggregated namespace
  registry/   node records + per-node admission (stays offline)
  ws/         concrete WebSocket transports for both edges
  relay/      dial-out registrar endpoint + tunnel
```

Layering is enforced by import-linter (see pyproject.toml): `core` is the
floor its edges plug into; `registry` answers "may user X start on node Y"
without ever importing a transport.

## 6. Open forks (decide with evidence, not in advance)

1. **Relay-everything vs. direct-for-reachable** (§3). Lean: relay-first.
2. **Transparent per-node proxy vs. single aggregated AHP namespace.** The
   aggregated namespace is what gives the "one flat session list" UX; it
   needs the node encoded in session URIs (or the working-directory
   authority) and a merged `listSessions`. Lean: aggregated namespace.
3. **Web client: JS AHP client vs. a thinner normalized WS/HTTP API behind
   the gateway.** Not this repo's decision alone - the JS client is its own
   deliverable.

## 7. Build order (candidate)

Each unit below is independently shippable:

1. `ahp-gateway` multiplexer - host edge + client edge + routing.
2. Node registry + per-node authz backed by the identity provider (a
   declarative node inventory).
3. Real resource/terminal backends + per-user host launch on a node.
4. Dial-out registrar + relay - the only new wire contract.
5. Web AHP client (the Python client covers the CLI; VS Code ships its own).

This repo is (1), with (2)'s interfaces stubbed in `core/` and `registry/`.

## 8. What a milestone must prove

- A stock AHP client can still speak to a bare node; nothing in this repo
  leaks into the AHP packages.
- The surfaces never learn federation exists: one endpoint, one login, one
  flat session list.
- Gateway↔node traffic is indistinguishable from any AHP client against any
  AHP host - conformance evidence comes from the sibling suites, not from
  new fixtures.

## 9. Milestone 1: the multiplexer (as built)

`ahp_gateway.core.Gateway` is §7 unit (1). What it does, and the
decisions it rests on:

**The host edge is a frame router.** `ahp-host`'s `Host` owns
sessions, turns, terminals and resources itself, and its only plug-in point
is the agent loop. A gateway built on it would re-host every session and
bridge the node's approvals, terminals and resources through that one seam.
So `Gateway.serve(transport, ...)` is its own AHP endpoint that relays JSON-RPC
frames. It keeps `Host.serve`'s signature, so `ahp-host`'s WebSocket
server can serve it (`ahp_gateway.ws.serve_gateway`).

**One node link per surface connection.** At `initialize`, the gateway
authenticates the peer, asks the registry which nodes admit the principal,
and opens one `AhpClient` link to each. The handshake uses the surface's own
`clientId` and the protocol version negotiated with the surface. Nodes the
principal is not admitted to are never dialed. A node that cannot be reached
is left out; the connection still succeeds.

**Routing (fork 2 settled: aggregated namespace).** Channel URIs are opaque
and client-chosen, so they are never rewritten. The gateway learns which node
owns each one from the node's own payloads. File URIs are each node's own path
space, so the surfaces never see them as `file:` at all - `file:` would promise
a file on the client's machine, and a client's genuine `file:` URI (a local
attachment) must never be mistaken for a node's. They see the gateway's own
scheme instead, translated back to the node's `file:///` on the way in:

- `ahp-file:///<node>/<rel>` - under the node's root, the `defaultDirectory`
  it advertised. `ahp-file:///` is a directory the gateway answers itself, one
  entry per connected node, and `ahp-file:///<node>` is that node's root, so a
  folder picker walks from "which machine" straight into its projects. It is
  the surfaces' `defaultDirectory` whenever more than one node is connected
  (with one, it is that node's root). `..` is refused.
- `ahp-file://<node>/<absolute path>` - anything on the node outside its root.
- VS Code keeps only the *path* of a host's `defaultDirectory` and browses it
  as `file:`, so it sends the tree as `file:///<node>/<rel>` (and `file:///` for
  the list of nodes). Inbound, a `file:` URI whose first segment is a node id
  is read as that node's `ahp-file` URI. A client's genuine local path that
  starts with `/<node id>/` would be misread; node ids make that unlikely.

A request routes by, in order:

1. a channel the gateway knows the owner of;
2. the node an `ahp-file` URI names (`workingDirectories`, `workingDirectory`,
   `uri`, `root`, `cwd`);
3. the one node offering the named provider;
4. the only node, if there is one.

`Gateway(client_files="refuse")` (default `"passthrough"`) tightens step 2 for a
new session: a folder still a `file:` URI after the alias above names no
connected node (a mistyped or unconnected node id, or bare `file:///`), and
passthrough would let step 3 pick a node that opens the session at its own
default root. A `vscode-agent-host:` folder counts as `file:` (it is the other
scheme a host serves its own files under), and either scheme matches in any
case. With `"refuse"` the request is answered InvalidParams "no node
'X' is available to this connection", as for an `ahp-file` URI naming an
unknown node. It covers `createSession`, the session-config commands (checked
before routing, so a one-node fleet refuses too), and an automation's session
template; resource reads already refuse when several nodes could answer.

A changeset's channel is learned from the variable-free `uriTemplate` a
session or chat advertises it by; one with a variable is expanded by the client
and found by asking each node, as on `reconnect` (below).

**Content refs** (`ContentRef.uri`: a diff's before and after, a large tool
result) are host-minted and opaque - the sibling host's
`ahp-changeset-content:` is its private scheme - so, like channels, they pass
verbatim and the gateway learns which node named each one. They cannot be
rewritten as file URIs are, because a `uri` key also carries URIs the client
published (an attachment), which must come back as sent. A `resourceRead` or
`resourceResolve` of one goes to the node that named it, and only to it: a
gone node's content is refused as not connected, never asked of another, which
may mint the same string for different bytes. One no payload named on this
connection is asked of each node in inventory order, and the first that has it
answers; that is safe only because both commands read.

Where several nodes run the same agent (the same provider id on two
machines), the surface sees one agent - the first node's entry with every
node's models and only the capabilities they all share (below) - and the
folder picks the machine. A request that names no
folder yet - a plain chat's `createSession`, or the `resolveSessionConfig` /
`sessionConfigCompletions` a client asks before a folder is chosen - goes to
the first connected node offering it, in inventory (node id) order. Anything
else is refused as ambiguous rather than guessed.

A session lives on one node, so a `dispatchAction` naming another node's
folder (a `session/workingDirectorySet` of `ahp-file:///<other>/...` on a
session owned elsewhere) is refused, not relayed: the gateway echoes the action
back to that surface with a `rejectionReason`, stamped from its own
`serverSeq`, so the surface reverts its optimistic prediction. The same echo answers a `dispatchAction` whose channel's node is known but not connected (`node <id> ... is not connected`); one on a channel no node owns is ignored without an echo, as the spec requires for a channel that does not exist. Moving a session
between nodes is a separate feature, not built; for the same reason a
`moveChat` into a session on another node is refused (`-32602`) before any node
sees it, while one between two sessions on the chat's own node is relayed. A
`createChat`'s client-chosen `chat` URI is claimed for its session's node
before the request goes out, as a new session's is.

`x-createModelResponse` (`ext-model-responses`) is forwarded the same way: its
client-chosen `channel` is claimed for the node that takes the command, so the
`subscribe` pipelined behind it routes there. Each surface connection dials its
own link to every node, so the node's creator-only rule for an `x-model-response:`
channel is a rule about one surface, not about the gateway; no sharing grant
reaches it, as it is not a session.

`createTerminal` claims its client-chosen terminal `channel` for the node that takes
it, before the request goes out, so the pipelined `subscribe` routes there with no
asking of every node. The node is the one its `cwd` names; with none named it goes to
the default node (`_default_node`), as the session-config questions do, rather than
being refused. `createResourceWatch` routes by the node its `uri` names (its own
`channel` is `ahp-root://`, which is merged and never routed by); the watch channel
the node assigns is learned from the result, and a client-named non-root `channel` is
claimed like a terminal's. `source` and `destination` count as file URIs for routing,
so `resourceMove` and `resourceCopy` go to the node both name, and one whose ends are
on two nodes is refused (`-32602`, "request names files on more than one node"): no
node can reach the other's files.

`createChat`, `disposeChat`, `moveChat`, `invokeChangesetOperation` and every
client action (`chat/turnResume`, `chat/toolCallConfirmed` with its
`selectedOptionId`, `reasonMessage` and `userSuggestion`) route generically by
their channel and pass through whole: nothing on that path lists fields. The
same holds where the gateway does build the request: `subscribe` passes the
surface's `view` and `delivery` on, and `listSessions` everything but the page
window it owns. The handshake passes the surface's `clientInfo` and `locale`
(nodes localise confirmation option labels by it) but not its `capabilities`:
`mcpApps` would ask a node to route MCP App traffic through a link whose
server-to-client `mcp://` notifications `AhpClient` does not model (below).

**One `serverSeq`.** Every node action is restamped from the gateway's own
counter, and every snapshot's `fromSeq` is translated to the stamp of that
link's last action at or before it. Actions that reach the gateway for a
channel before its snapshot are held, and are released after the reply.

**The root channel is merged**, not relayed: agents are the union (the first
node wins a shared provider id), `activeSessions` is the sum, and `terminals`
is the concatenation. `config` is never advertised. A node's `root/*` action
(`root/agentsChanged` when its models change at runtime) updates that node's
copy, and the surface is sent the merged result's change, never the node's
action itself. A shared provider's `capabilities` are those every node running
it shares: a capability, or an option that allows something (`fork`,
`sideChat`, `primaryReplacement`), only where all have it, and the one that
restricts (`immutablePrimary`) where any has it - the surface decides whether
to offer "new chat" before it knows which machine a session lands on. The
handshake extras `completionTriggerCharacters` and `terminalCommandPrefix` are
advertised only when every node agrees on them (invariant 4). `multipleChatProviders` (AHP
1.1.0, a chat on an agent other than its session's) is advertised when **any** node
advertises it, so one older node does not disable it fleet-wide. `createChat` goes to the
session's node and `provider` passes through untouched, except that the gateway refuses it
(`InvalidParams` naming the node, as a bare host answers, and before any routing state is
recorded) when that node did not advertise the capability. The
merged `agents` is a union, so a provider one node serves and another does not can be named
for a session on the wrong node: that node answers `InvalidParams`, which is
correct, and the gateway does not second-guess it.

**Display fonts are the union.** Each connected node's `ahp-py/fonts` declarations (handshake
`_meta`) are listed together in inventory order, their file URIs qualified like any other, so one
node with a font is enough. A client applies the first declaration that covers a codepoint, to all
text rather than per session, so inventory order is the precedence. The list is sent in the
handshake's `_meta` and again in the root snapshot's: a `reconnect` result has no `_meta`, and the
bounce that brings a node back is a `reconnect`.

**Telemetry is the gateway's own.** `InitializeResult.telemetry` is the host's
alone - the client offers nothing, and agrees to a signal by subscribing to its
channel - but it names one channel per signal, and nodes may name different
ones. So the gateway advertises `ahp-otlp://logs`, `ahp-otlp://traces` and
`ahp-otlp://metrics`, each when any connected node emits that signal, and a
subscription to one subscribes to the signal on every such node. Their batches
are relayed verbatim onto the gateway's channel, interleaved as a collector
fans them in (each payload's resource attributes still name its host), and
only while the surface holds that subscription; a node that refuses costs only
its own batches. Logs are advertised as `ahp-otlp://logs{?level}` only when
every node emitting them advertises a `{level}` template, which the gateway
then expands per node; otherwise as a literal URI, though a level a surface
sends anyway still reaches the nodes that take one. The URIs are fixed, so the
ones a client learnt at `initialize` hold after a `reconnect`, which leaves
telemetry out of its snapshots: stateless channels are re-subscribed, not
resumed.

**The automation catalogue is merged too.** Each node hosts its own
automations (AHP 0.9.0 `ahp-automations://`), and the gateway subscribes to
every node's at the handshake, next to root. The surface's catalogue is the
union of their entries (first node wins a shared resource), and each node's
`automation/set` / `automation/removed` is relayed as the same change to the
union; a node that drops has its entries retracted. The `automations`
capability is advertised when *any* connected node hosts them - unlike the
fields above, nothing is promised that the fleet cannot keep, since a new
automation only ever goes to a node that hosts them - with the options all of
those nodes share. `automation/createRequested` routes like `createSession`:
the node its template's working directories name, else one offering its
provider, else the first hosting node in inventory order; a folder on a node
without automations is refused out loud. Everything after - update, remove,
`runAutomation` and `fetchAutomationRuns` (by their `automation` param), the
run channels and `automationRun/cancelRequested` - follows the owner, learned
from the node's catalogue. Schedules run on the node, so a machine that is
off does not fire them; its `misfirePolicy` decides what happens when it
comes back.

**`listSessions`** fans out and merges newest-first. The cursor records each
node's own cursor and offset, so it is stateless and exact across page
boundaries, including when a node returns short pages.

**Search is the gateway's own channel.** `createSearch` is split over the nodes
instead of routed to one (a lone node's search would cover sessions and chats
`_check_run_access` was never asked about, and its roots are in its own path
space). `core/search.py` keeps the surface's `ahp-search:` channel (served with the
search reducer and the gateway's `serverSeq`, private to the connection), opens a
sub-search per node with work on a gateway-minted channel over the existing link,
rewrites result URIs to the surface's spelling, drops sessions and chats the
connection may not see, and merges the lifecycle: `completed` when every node has
finished, `failed` only if all failed, `_meta` naming the failed nodes, `maxResults`
enforced on the merged total. `search.targets` is the union of what the nodes
advertise. A search lives as long as its surface connection (no grace to resume
in: `reconnect` is a new connection with new node links); `Gateway(max_searches=)`
bounds them per connection. Each surface's outbox is bounded by `Gateway(outbox_limit=2048)`; on overflow the connection is closed with a warning (never a silent drop), the others keep working. Scores pass through, assuming nodes score alike.

**Reconnect: always the snapshot arm.** The gateway keeps no replay log and
needs none. A `reconnect` is authenticated and admitted exactly like an
`initialize`, links are opened to every admitted node, and every channel in
`subscriptions` is re-read from its node. A channel no node has is left out,
which is how the snapshot arm reports it gone. The new connection's counter
starts at the surface's `lastSeenServerSeq`, because the reply carries no
`serverSeq` of its own. A reconnecting connection has never seen which node
owns which channel, so a channel no node has named yet is found by asking
each node for it: a node that does not have a channel answers `subscribe`
with no snapshot, which is plain AHP. The gateway process therefore keeps no
state, and a surface can reconnect to a different gateway instance.

**A node known to be down gets a short dial.** Every handshake waits for
its slowest node, so the gateway remembers, across connections, which nodes
failed their last dial. At the handshake those get only
`Gateway(known_down_timeout=...)` (1 s), not the full `connect_timeout`. The
background redial still allows the full timeout, and any successful dial
clears the mark. This is a cache about machines, not about any surface, so
the statement above holds: a surface can still reconnect to any instance,
which at worst waits the full timeout once.

**Node recovery: redial, then bounce.** A node whose link drops, or that was
unreachable at the handshake, is redialed in the background with doubling
backoff (`Gateway(redial_backoff=(first, ceiling))`), each delay spread by
+/-25% (`redial_jitter`) so one recovery does not line up every surface's
reconnect against the whole fleet at once. While it is gone its
agents leave the merged root and requests for its channels are refused as
"not connected", never rerouted to another node. When it answers again, the
gateway closes the surface's connection on purpose. The surface's own
reconnect then re-reads every channel, that node's included, from fresh
snapshots. AHP has no server-pushed re-snapshot, so this is the only way to
repair a surface's state without inventing wire semantics. The cost is a
reconnect on every node for that surface, and any request in flight at that
moment fails. A request a node has made of the surface (approval, file read)
fails with a JSON-RPC error the moment that node drops, and after
`Gateway(request_timeout=120.0)` seconds without a surface reply; a late reply
is ignored. The stock client prunes any subscription a snapshot reply
leaves out, which is why the bounce waits for the node to come back instead
of happening at the moment of loss.

**`authenticate`** names only a resource, so nothing in it picks a node. It goes
to every node whose agents list that resource among their `protectedResources`;
when none does (a challenge raised live, by an MCP server or a tool call), to
every connected node, since the one that raised it takes the token and the rest
refuse it. It succeeds if any node accepts, and fails with the first refusal if
none does.

A token carrying a **`target`** (one MCP server in one session) is the exception:
it goes only to the node that owns `target.session`, with the target unchanged,
and is never broadcast. It is a write into that session, so the flow-run check
applies (another principal's run is refused). A target naming no owned or
connected session, or no session at all (an unknown `kind`, say), is refused
`InvalidParams` without calling any node; a `kind` the gateway does not know
that does name a session goes to that session's node, which decides.

**Not yet:**

- The other root-level commands when more than one node could answer them and
  nothing in the request names one: refused as ambiguous.
- Per-machine agent capabilities. A shared provider shows only what every
  machine running it shares, so a fleet where one machine lacks
  `multipleChats` hides it for all of them; the node list in `RootState._meta`
  names each machine's providers, not their capabilities.
- Content one node minted, read by another: a session can attach a content ref
  from a different machine's diff, but its node can only `resourceRead` it from
  the surface, which does not hold it either.
- Clients that never send `reconnect` (a surface that only ever
  `initialize`s) resync after a bounce through `initialize` instead; nothing
  is lost, but that client re-subscribes on its own.

**Gaps that belong in the siblings:**

- `AhpClient` forwards only the notification methods it models, so a new
  upstream method would be dropped at the node edge. `tests/test_notification_methods.py`
  enumerates every server-to-client method in the vendored `messages.ts` and
  fails unless each is forwarded or in the client's `WINDOWED_METHODS` (never
  offered, so never received), so a spec bump that adds one is caught. The `mcp://` channel's
  server-to-client MCP notifications are such methods today, which is why the
  surface's `mcpApps` capability is not passed on.
- `AhpClient`'s `events()` tap is bounded. A drop closes the link rather than
  leave a surface on a silently wrong mirror.
- `WebSocketServer` is typed to take a concrete `Host`. `serve_gateway` casts
  around it; typing that parameter as a protocol with a `serve` method would
  remove the cast.

## 10. The orchestrator (as built)

An agent that runs sessions on the fleet's machines. It is on when the
gateway is given an `OrchestratorConfig` (`Gateway(orchestrator=...)`), and
the embedder calls `Gateway.start()` and `Gateway.aclose()` around serving.
`ahp_gateway.core.orchestrator` has the details.

- **What a surface sees.** One more agent in the merged list,
  `orchestrator`. Its entry copies the agent it runs on
  (`OrchestratorConfig.provider`, normally Claude), and it is listed only when
  an admitted node runs that agent. A session of it is an ordinary session of
  that agent on one node: the node its folder names, else `config.node`, else
  the default.
- **Fleet tools.** The gateway joins that session as an active client that
  offers `list_machines`, `list_folder`, `start_session`, `send_message`,
  `read_session`, `wait_for_sessions`, `stop_session` and `list_sessions`. The
  agent calls them as it calls any client tool, and the gateway runs them.
- **Its own links.** A surface's node links close with the surface, and an
  orchestrator has to keep working after the phone that started it sleeps. So
  the orchestrator holds one supervised `ahp_client` connection per
  (principal, node). It dials with the gateway's connector and credentials,
  only to nodes the registry admits that principal to, with a client id of its
  own. It creates the orchestrator session itself, on the surface's URI, so
  the surface subscribes to it as it would to any session it created.
- **Limits, which the agent cannot change.**
  - Workers run with `child_config`, by default `permissionMode: auto`, so
    the node's own approval policy gates every action they take.
  - No tool answers an approval, so a prompt waits for a person.
  - Only sessions this orchestrator started can be driven.
  - At most `max_running` of them run a turn at once.
  - Workers get no fleet tools, so a worker cannot start more workers.
- **Restarts.** Orchestrators and their workers are kept in
  `config.state_path`. `start()` joins each orchestrator again in the
  background, retrying until its node answers. A link that drops rejoins with
  its tools too, because the node forgot them when the link went.

**Not yet:** marking workers as children of their orchestrator for a surface
to nest them (`ChatOrigin` `kind: tool` on the worker's chat). `start_session`
already returns `ToolResultSubagentContent` naming the worker's chat, which is
the parent's side of that link.

### Fleet tools for flow sessions

A workflow engine on a node (`ahp-host-flow`, its plan §2) runs each `agent()`
call as a session on some node. Its run is a session of a **flow agent**: one
of `OrchestratorConfig.flow_agents` (default `("flow",)`; an id cannot be both
the orchestrator and a flow agent). The gateway creates it on the agent asked
for, unrewritten, and joins it as an active client offering four tools for an
engine, not a model, each taking and returning plain data
(`FLOW_TOOLS`): `start_session` (node, agent, prompt, folder, model, config,
output schema, title), `wait_for_sessions` (sessions, timeout: each one's
status and whether it is done, and `timed_out`), `read_session` (final text,
validated structured result, usage, status, error) and `stop_session`.

- **The principal rule.** The flow session records the principal who created
  it, and every session its tools start is started as that principal, over the
  orchestrator's own (principal, node) links, only on nodes the registry admits
  them to. A run can only wait on, read or stop the sessions it started. The
  flow session, every session its run started, and every chat of either
  (`Orchestrator.run_owner`, which finds a chat other than the default in the
  owner's mirror) are listed in the flat session list like any other, but
  readable and drivable only by the run's principal (`ahp-host-flow` plan §9,
  "Fleet identity"). One check, `_check_run_access`, refuses any other
  principal on every path: a subscribe (`initialize.initialSubscriptions` and
  `reconnect.subscriptions` included, where the channel is simply absent from
  the snapshots), any request naming such a channel (its routing keys, and
  `fork.session`, `source.chat`, `destination.session`), and any client action
  dispatched on one, which is echoed back rejected.
- **Config.** `child_config` is the base. `permissionMode` may be asked
  stricter only (`plan` < `default` < `acceptEdits` < `auto` <
  `bypassPermissions`; a looser one fails the call, and with no
  `permissionMode` in `child_config` only `plan` and `default` pass).
  `effort` (`low`..`max`) is passed on when `child_config` has none; when it
  sets one, a requested effort is **dropped** and `child_config`'s applies.
  Any other key fails the call. `ahp-host-flow` reports a refused approval mode
  as such, naming the provider and the setting to change.
- **`max_running`.** Per flow session, all its runs together, as it is per
  orchestrator session: it bounds a run alongside the engine's own concurrency
  cap. Not per principal: one principal's runs are independent, and a
  principal-wide count would let one run starve another. An engine is calling,
  so a `start_session` over the limit waits for a slot (up to `slot_wait`,
  default 600 s) instead of failing at once. Running children are read from
  the nodes, not from what this process has open: a restarted gateway opens
  each recorded child not yet seen finished and asks; one seen finished is
  remembered in `state_path` and never opened again; one whose node does not
  answer within 5 s, or that is gone, is not counted, and a node that did not
  answer is not dialed again for that child for a backoff (5 s, doubling to
  60 s), so a start waiting for a slot does not pay a dial on every poll.
- **Restarts.** Flow sessions and their children (with each child's chat and
  whether it finished) are kept in `state_path` and rejoined like
  orchestrators. A run that was waiting when the gateway went retries its call
  once on the rejoined gateway (`ahp-host-flow`).
- **Limits.** No tool answers an approval or a question: a started session
  that asks waits for a person, in any client, and `wait_for_sessions` reports
  it `waiting`, not done. Started sessions get no fleet tools.
