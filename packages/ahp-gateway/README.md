# ahp-gateway

A federated gateway for the [Agent Host Protocol](https://github.com/jackhumbert/ahp-py/tree/main/packages/ahp-protocol)
(AHP): one endpoint and one login behind which a developer sees a single flat
"my sessions everywhere" view across every box that runs an agent for them.

It is an AHP **host** facing the surfaces (web, Windows, CLI) and an AHP
**client** facing each node. Nodes implement the AHP server only; surfaces
implement the AHP client only; the gateway implements both, and is the only
component that does. The data plane is AHP, unmodified - a stock AHP client
still works against a bare node with no fleet in sight.

It is the newest member of the family:

```
                ahp-protocol              ← the shared layer
                  ▲        ▲         ▲
                  │        │         │
        ahp-host │ ahp-client
                  ▲       │       ▲        ← the gateway is BOTH
                  └───────┴───────┘
                    ahp-gateway       ← this repo
```

Status: pre-alpha. The multiplexer (build-order unit 1) works end to end:
stock clients through the gateway to stock hosts, in-process and over
WebSocket. A surface sees one session list, one agent list (a shared agent
offering only what every machine running it can do), one automation catalogue
and one telemetry stream per OTel signal, and every node's files, chats and
diff content route back to the machine they live on.
[`docs/plan.md`](docs/plan.md) is the design; §9 records what is built and
what is not.

Account quota sources from admitted nodes stay separate even if their local
IDs match. The gateway issues connection-scoped opaque IDs and forwards reads
to the originating node, which independently authorizes them. Each source's
`_meta["ahp-gateway/node"]` is its node's id in the root state's
`_meta["ahp-gateway/nodes"]`, since nodes often share a label. A partial list
is marked `incomplete`; see [the host contract](../ahp-host/README.md#account-quota).

## Refusing client-local folders

By default a new session whose folder is a `file:` URI naming no connected node
(`file:///typo/srv/repo`, bare `file:///`) is passed through as a client-local
path and routed by provider, so it opens at the default root of the first node
offering the agent. `Gateway(client_files="refuse")` answers InvalidParams
"no node 'typo' is available to this connection" instead, the same refusal as
for an `ahp-file` URI naming an unknown node. A `vscode-agent-host:` folder is
treated as `file:`, and both schemes match in any case (`FILE:///`). The
session-config commands are checked too, before routing, so even a one-node
fleet refuses. A folder naming a connected node (`file:///<node>/...` or
`ahp-file:///<node>/...`) routes as before.

## Flat places

An editor labels a folder, in a working-directory chip or a folder picker, by the
last segment of its URI and ignores host-provided display names. With the default
nested layout (`ahp-file:///<node>/<root>/...`) picking node `node-a` then root
`proj` shows just `proj`. Pass `Gateway(..., flat_places=True)` (default off) to
fold the node into that segment: `file:///<root>/<rest>` on node `node-a` is
`ahp-file:///node-a: proj/<rest>`, and the top of the tree lists one
`node-a: proj` entry per root each node serves (read from the node's own
top-level listing). A node with no named roots stays a bare `ahp-file:///<node>`,
and its files keep the nested `ahp-file:///<node>/<rest>` spelling both ways
(whether it serves named roots is read once, when the node is dialed).
Inbound, a first segment without `": "` keeps its nested meaning, so older URIs
still route. Node ids never contain `": "`: a `NodeRecord` id is lowercase DNS labels.

`flat_places` may also be a callable taking the authenticated `Principal` and
returning a bool. It is resolved once per connection, right after authentication,
so an embedder can choose per person: a connection narrowed to a single node has
no need to fold the node into the folder name, and can get plain root names.

## Search

`createSearch` (protocol 1.2.0, experimental) is served by the gateway itself. The surface names an
`ahp-search:` channel, subscribes, and reads one merged `SearchState`; behind it the gateway runs a
search of its own on each node that has work, over the link it already holds. A lone node could not
serve it directly: its search would cover sessions and chats the gateway's run-access check was never
asked about, and its file roots are in its own path space.

- **Capability.** `InitializeResult.search.targets` lists every kind at least one connected node
  advertises, and is omitted when none does. A kind goes only to a node that advertises it.
- **Splitting.** A `fileNames` / `fileText` root names its node as any `ahp-file` URI does (`file:///<node>/...`
  as VS Code browses it, and flat places, are read too); a root naming no connected node, or the
  list of nodes, is InvalidParams. `sessions` goes to every node, and a result for a session the
  connection may not see is dropped. A `chatMessages` chat goes to its owner node, after the read access
  check; a forbidden chat and an unknown one are the same PermissionDenied.
- **Merging.** The lifecycle is `running` until every node has stopped, then `completed`; `failed` only
  if every node failed. When some did, it completes with `_meta["ahp-gateway/failedNodes"]` naming
  them; a node's `limitReached` and `_meta.truncated` are carried over. `maxResults` is passed to each
  node and also holds on the merged total (reaching it is `completed` / `limitReached`). A node that
  disconnects mid-search counts as failed. Scores pass through unchanged, on the assumption that nodes
  score alike.
- **Lifecycle.** `search/queryChanged` restarts the search: nodes still named get the new query, others
  are closed or opened. The last `unsubscribe`, or the connection closing, releases the search on every
  node; a search is not kept across a `reconnect` (that is a new connection), and one nobody subscribes to
  is released after 60 seconds.
- **Limit.** `Gateway(max_searches=8)` bounds concurrent searches per connection; one more is
  PermissionDenied naming the limit.

## Agent extension requests

A surface that answers an agent's extension requests (`ahp_client`'s `connect(extensions={"_acme/":
handler})`, advertised as `_meta["ahp-py/clientExtensions"]` at `initialize` or `reconnect`) gets the
requests its session's node relays as `ahp-py/clientExtension`. The gateway passes the surface's prefixes
to the node on that surface's own node link, so the node's rule for which client answers sees them, and
forwards the request, the surface's result or error, unchanged. It asks a surface only for a session of
that node which the surface holds a subscription to, under a prefix it advertised, and which it may drive;
anything else is refused with `-32009`. A request in flight fails when the node or the surface drops, and
after `request_timeout`.

## Display fonts

A node can declare fonts for scripts its clients have no font for (`ahp-host`'s `[[fonts]]`). The gateway
passes on every connected node's as one list, in `InitializeResult._meta["ahp-py/fonts"]` and in the root
snapshot's `_meta` (which a `reconnect` returns too, where the handshake's `_meta` does not). Each `uri` is
the gateway's spelling of the node's file, so a client downloads it with `resourceRead` as from a lone host.
When two nodes declare fonts for the same codepoints, the node first in the inventory wins.

## Slow surfaces

Each surface connection queues at most `Gateway(outbox_limit=2048)` frames for its socket. A surface
that stops reading and overflows the queue is disconnected, with a warning naming the connection and
the limit, rather than having frames dropped silently; it reconnects and resubscribes. Other surfaces
are unaffected. (The close carries no websocket close code or reason: the transport interface has none.)

A request a node makes of the surface (an approval, a file read) fails with a JSON-RPC error if the
node drops or if the surface does not answer within `Gateway(request_timeout=120.0)` seconds.

## Passthrough

When an embedder narrows a connection to one file-serving node, translating that
node's paths into the aggregated namespace is pointless. Pass
`Gateway(..., passthrough_node="node-a")` (or a callable taking the authenticated
`Principal` and returning a node id or `None`; default `None`) and on that
connection `file:` URIs to and from that node cross the gateway verbatim: the
client sees the node's real absolute paths, the root `defaultDirectory` is the
node's own, and `client_files="refuse"` does not apply (every `file:` URI is that
node's). `ahp-file` URIs still route as before, so an older client URI keeps
working, and other nodes on the connection are reachable only by explicit `ahp-file`
URIs (the client's `file:///<node>/...` alias is not read there: a plain `file:` path is
always the passthrough node's, so a request or action carrying one that is bound
for another node is refused: InvalidParams, or the action echoed rejected). It is
resolved once per connection after authentication; an id the principal is not
admitted to is ignored. `flat_places` does not affect the passthrough node.

## Fleet tools: the orchestrator and flow sessions

With an `OrchestratorConfig` (`Gateway(orchestrator=...)`), the gateway joins
two kinds of session as an active client offering **fleet tools**, and runs
them over supervised links of its own, one per (principal, node), so they keep
working after the surface that started the session goes away
([`docs/plan.md`](docs/plan.md) §10):

- **Orchestrator sessions** (the `orchestrator` agent it adds to the merged
  list) get tools for a model: list machines and folders, start, message, read,
  wait for and stop sessions.
- **Flow sessions** (agents named in `flow_agents`, default `["flow"]`, such as
  `ahp-host-flow`'s workflow runs) get four tools for a workflow engine rather
  than a model: `start_session`, `wait_for_sessions`, `read_session` and
  `stop_session`, each taking and returning plain data.

What holds for a flow session, whatever the engine asks:

- **The principal who started it.** Every session its tools start is started
  as that principal, only on nodes the registry admits them to. A run can only
  wait on, read or stop the sessions it started. Another principal can neither
  read nor drive (prompt, queue, resume, cancel, answer, dispose) the flow
  session, a session its run started, or any chat of either: they are listed
  like any session, and refused on every path (a subscribe, `initialize` or
  `reconnect` subscriptions, a request naming one, a client action on one).
- **Delegation.** `start_session` takes optional `originChat` and
  `originToolCall`; with both, the node session is created with a delegation
  `origin` (`{kind: "ahp-py/delegation", session: <the flow session>, chat,
  toolCallId}`, plain AHP `_meta` on `createSession`), so a client can nest it
  under the call that started it.
- **Config.** A started session gets `child_config` (by default
  `{"permissionMode": "auto"}`). A requested `permissionMode` may only be
  stricter (`plan` < `default` < `acceptEdits` < `auto` < `bypassPermissions`);
  a looser one fails the call. With `child_config` holding no `permissionMode`,
  only `plan` and `default` pass. A requested `effort` (`low` to `max`) is
  passed on unless `child_config` sets `effort`, in which case the request is
  dropped silently and `child_config`'s applies. No other key is accepted.
- **Limits.** At most `max_running` of one flow session's sessions run at
  once, counted per flow session (all its runs), as an orchestrator session's
  are, not per principal. A `start_session` over the limit waits for a slot, up
  to `slot_wait` seconds (default 600), then fails. The count is read from the
  nodes, so it holds across a gateway restart. `OrchestratorConfig.
  max_running_per_principal` (default none) also bounds what one principal runs
  across all its flow sessions: a flow `start_session` waits, up to `slot_wait`,
  until both counts are under their limits, then fails with "N sessions of yours
  are still running across your runs"; one principal's starts are serialised, so
  two of its flow sessions cannot both pass. The orchestrator's own start path is
  unchanged. Nothing answers an approval: a
  prompt raised in a started session waits for a person, in any client.
- **Restarts.** Flow sessions and what they started are kept in `state_path`;
  a restarted gateway rejoins each flow session with its tools, and a link that
  drops rejoins too.

## Multi-user nodes

A node (one AHP host on one machine) can admit several people through the
gateway. Make the node enforce ownership, and have the gateway say who is
asking:

```python
from ahp_host.core.policies import OwnedSessionPolicy, gateway_principal
from ahp_gateway.ws import WebSocketNodeConnector, principal_headers

# on the node: trust the principal headers only from a connection with the token
gp = gateway_principal("node-secret")
policy = OwnedSessionPolicy(principal_of=gp.principal_of, groups_of=gp.groups_of)

# in the gateway: send the admitted principal beside the token
connector = WebSocketNodeConnector(credentials=principal_headers("node-secret"))
```

Each session then belongs to its creator. The owner shares it with a principal
or a group through `ahp-py/shareSession` (`level` is `"view"`, `"drive"` or
`null` to revoke) and lists grants with `ahp-py/sessionGrants`. `view` lets
someone see, subscribe to and read the session; `drive` adds prompting,
steering, answering approvals and cancelling. Grants survive a node restart.
Orchestrator and flow sessions are their principal's alone and cannot be
shared. See [SECURITY.md](SECURITY.md) for what this does and does not defend.

## Install

The family is distributed from GitHub, not from an index. The protocol package
is the floor and installs first:

```bash
pip install "ahp-protocol @ git+https://github.com/jackhumbert/ahp-py#subdirectory=packages/ahp-protocol"
pip install "ahp-host @ git+https://github.com/jackhumbert/ahp-py#subdirectory=packages/ahp-host"
pip install "ahp-client @ git+https://github.com/jackhumbert/ahp-py#subdirectory=packages/ahp-client"
pip install "ahp-gateway @ git+https://github.com/jackhumbert/ahp-py#subdirectory=packages/ahp-gateway"
```

## Development

```bash
pip install -e '.[ws]'
pip install --group dev
pytest
mypy
ruff check . && ruff format --check .
lint-imports
```

## Security

The threat model and how to report a vulnerability are in [SECURITY.md](SECURITY.md).

## License

MIT - see [LICENSE](LICENSE).
