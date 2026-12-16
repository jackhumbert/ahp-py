# Security

## Reporting a vulnerability

Report privately through [GitHub's advisory
form](https://github.com/jackhumbert/ahp-py/security/advisories/new), as the
[root policy](../../SECURITY.md) describes. Please do not open a public issue
for a vulnerability. Include which component (surface edge, node edge,
registry, orchestrator), what you did, what happened and what you expected.

`ahp-gateway` is pre-alpha; only the latest release gets fixes.

## What the gateway is, in security terms

The gateway is a frame router between two kinds of peer, and it is the only
component that is both an AHP host (to surfaces) and an AHP client (to nodes).
It decides two things itself: **who the peer is** (an `Authenticator` you
supply) and **which nodes that identity may start sessions on** (a
`NodeDirectory`). Everything else is the node's: the agent loop, the
filesystem and the terminal run on the node, under the node's OS account.

```
surface (client) --AHP--> gateway --AHP--> node (host, as a developer's OS user)
   authenticated here        admission here      files / shell gated by the OS
```

The gateway does not parse most of what it relays. Channel URIs, content refs
and client actions pass through, so a bug in what a node or surface may do
with them is usually the sibling package's. Wire types and reducers are
`ahp-protocol`'s, and its [policy](../ahp-protocol/SECURITY.md) covers parsing
untrusted frames.

## Who connects

- **Surfaces** (web, Windows, CLI, VS Code) dial the gateway. Nothing is
  trusted about them until the handshake: the `clientId` a surface asserts is
  an identifier, never a credential (`core/gateway.py`, `_admit`).
- **Nodes** are dialed by the gateway, one link per surface connection, using
  `NodeRecord.url`. Nodes are listed by the operator in the registry; a node
  cannot add itself. The dial-out relay for NAT'd nodes is a stub (`relay/`):
  no registration or heartbeat handshake exists yet, so there is nothing for a
  node to authenticate to.

## Requests a node makes of a surface

A node may send a surface a request (a resource read, an elicitation, and an agent's extension request,
`ahp-py/clientExtension`). The last carries what an agent was doing and its answer steers that agent, so the
gateway does not take the node's choice of surface on trust: it forwards one only when the session is that
node's, this surface holds a subscription to it through that node, the method is under a prefix this
surface advertised, and the session is not another principal's run (run ownership only: view versus drive is enforced
on the node); otherwise `-32009` (malformed params are `invalid_params`, no answer in time
`internal_error`). The validated envelope is what is forwarded, a `channel` differing from `session`
is refused, and the agent's own `params` and the surface's result are relayed unchanged
(`_check_client_extension`).

On the node's host, the extension request is offered to a connection only if it is the session's active
client as its own principal published it (a `clientId` is asserted and readable in `activeClients`, so it
alone proves nothing) or a client of the session's owner.

## Reserved `_meta`

`ahp-py/` and `ahp-gateway/` (`RESERVED_META_PREFIXES` in `ahp_protocol.ext`) are keys this stack writes
(`ahp-gateway/spawnedBy`, `ahp-gateway/failedNodes`). The host drops them from a client's `_meta` on every
tool-call action (`chat/toolCallConfirmed`, `...Complete`, `...ResultConfirmed`, `...ContentChanged`) and
never lets a client's null wipe the call's own; the ACP adapter drops them from client and agent `_meta`,
before and after a configured filter. No reader trusts `ahp-gateway/spawnedBy` from a call, delta or
message. `x-*` and vscode keys are other parties' namespaces and pass.

## Authentication

`Gateway(authenticate=...)` is required. It receives a `ConnectionInfo`
(peer, token, upgrade headers) and returns a `Principal` (`subject`, `groups`)
or `None`, which refuses the connection (`-32009`, "Connection refused by
policy"). The gateway has no identity provider of its own.

- It runs on **every** `initialize` and every `reconnect`, from scratch
  (`_admit`). A reconnect inherits nothing from the connection it replaces.
- `ws.serve_gateway` serves the surface edge with `ahp-host`'s WebSocket
  server: loopback bind by default, refusal to bind elsewhere without
  `allow_remote=True`, and an optional `connection_token` checked at the HTTP
  upgrade. With `connection_token=None` the upgrade admits anyone who can
  reach the socket; the `Authenticator` is then the only gate.
- A principal read from a header (the usual reverse-proxy SSO arrangement) is
  evidence only if the socket is reachable solely through that proxy. That is
  the embedder's guarantee; the gateway cannot check it.

## Authorization: admission before AHP

`NodeRecord.groups` are the identity groups admitted to a node;
`NodeRecord.admits` is true when they intersect the principal's groups. An
empty set admits nobody (`registry/inventory.py`). At admission the gateway
asks `directory.nodes_for(principal)` and dials **only** those nodes. A node
the principal is not admitted to is never contacted, never appears in the
merged root, and a file URI naming it is refused as unknown. A
`passthrough_node` the principal is not admitted to is ignored.

Node ids are lowercase DNS labels (and not `localhost`) because they become
URI authorities; two ids differing only by case would otherwise route to the
same place.

The node edge presents credentials from `WebSocketNodeConnector`'s
`CredentialSource(record, principal)`. The default presents none. Whatever it
returns is what the node authenticates, so per-principal credentials there are
what make the node's own checks per-principal.
`ahp_gateway.ws.principal_headers(token)` is a ready-made source: it sends the token plus the
principal's subject and groups as percent-encoded `X-AHP-Principal` / `X-AHP-Groups` headers (groups
omitted when empty). A node trusts them only through `ahp_host.core.policies.gateway_principal`, which
requires the same token.

## What the gateway trusts nodes for

The gateway trusts a node to:

- gate files and shell by the OS account the node runs as. Admission decides
  only whether a session may start on the node at all (plan section 4).
- name the channels it owns. The gateway learns channel and content-ref
  ownership from the node's own payloads (`_learn`) and routes by it. A node
  can therefore claim a channel URI, but only within the connections admitted
  to that node; when two nodes name the same channel the first wins
  (`_probe_owner`).
- send honest root state, models, capabilities and automations. These are
  merged into what every surface sees. Capabilities are advertised only where
  every node running the provider shares them.
- honour the surface's `clientInfo` and locale. A node's requests to the
  surface are relayed with its file URIs rewritten into the gateway's
  namespace (`_node_request`); the surface's own policy answers them.

## Isolation, per principal

- **Connections.** Each connection has its own principal, node links, channel
  ownership, sequence counter and subscriptions. Nothing is shared between
  connections except the cache of nodes known to be down and, with an
  orchestrator configured, its sessions and `state_path`.
- **Routing.** A request routes by channel owner, then `ahp-file` URI, then
  provider, then the only node. A channel owned by a node that is gone is
  refused as not connected, never rerouted (`_route`), and a node's content ref
  is read only from the node that named it. Ambiguous requests are refused
  rather than guessed.
- **Files.** `file:` URIs from a surface are client-local paths. By default a
  `file:` folder naming no connected node falls through to provider routing
  and opens at the first node's default root; `client_files="refuse"` turns
  that into InvalidParams. `..` in `ahp-file:///<node>/<rel>` is refused.
- **Passthrough.** `passthrough_node` makes `file:` URIs to and from one node
  cross verbatim on that connection. It never widens admission, and a
  `file:` request or action bound for another node is refused.
- **Orchestrator and flow sessions.** An orchestrator session, a flow session
  (`ahp-host-flow` runs), every session either started and every chat of any of
  them belong to the principal who started them.
  `_check_run_access` refuses another principal on every subscribe, request
  and client action, for both reading and driving, and it also covers a
  targeted `authenticate`. These sessions act with their principal's fleet
  access, so they cannot be shared. Their tools start sessions only on nodes the
  registry still admits that principal to, asked on every call
  (`orchestrator._client`), so a lost group takes effect without a restart.
  A flow session's children get `child_config`; a requested
  `permissionMode` may only be stricter, and no other keys are accepted.
- **Ordinary sessions.** The gateway does not scope them; the node does. A node
  admitting several principals should run `ahp_host`'s `OwnedSessionPolicy`
  with `gateway_principal(token)` and be dialed with
  `ahp_gateway.ws.principal_headers(token)`: each session then belongs to its
  creator, and its owner may share it with a principal or a group at `view`
  (see, subscribe, read) or `drive` (also prompt, steer, answer, cancel, edit
  chats) through `ahp-py/shareSession`, which the gateway routes to the
  session's node and stores nothing for. Grants persist on the node. Only the
  owner can grant, revoke, list grants, dispose or change config.
- **Automations.** Routed to the node that owns them, learned from the node's
  catalogue. Routing is by owner, not by principal (see limitations).
- **`authenticate`.** A token carrying `target` goes only to the node owning
  `target.session` and is never broadcast. Without a target, a token goes to
  the nodes whose agents list the resource in `protectedResources`, or, if none
  does, to every connected node the principal is admitted to.

## What it does not defend against

- **A malicious or compromised node.** It can send any state to every
  connection admitted to it, claim channels, and see every token routed to it.
- **A forged principal.** If the `Authenticator` trusts a header, whoever can
  reach the socket without the proxy can forge it.
- **A permitted principal misusing a node.** Once admitted, the node's own OS
  account bounds the damage. The gateway adds no sandbox.
- **Resource exhaustion by an admitted peer.** Frame size and ping limits are
  `ahp-host`'s WebSocket server's; the gateway adds no rate limit, per-principal
  connection cap or request quota (the orchestrator's `max_running` limits are
  the only caps, and they bound running sessions, not requests).
- **Transport security.** TLS is the deployment's (reverse proxy for surfaces,
  `ssl` on the connector for nodes).
- **A hostile local user** reading the gateway's process memory or its
  `state_path` file.

## Known limitations

- Ordinary sessions, chats and automations are separated between principals
  only where the node enforces it (`OwnedSessionPolicy`, see above). On a node
  with another policy, every admitted principal sees its sessions in the merged
  list and can subscribe to or drive them, and manage its automations. The
  gateway does not check this. Automations stay owner-only and cannot be shared.
- `Authenticator` and `NodeDirectory` are caller-supplied. The shipped
  `StaticInventory` is a static list: no revocation of an open connection when
  a principal's groups change, because groups are read at handshake. (The
  orchestrator re-checks admission on every tool call.)
- A node link carries the surface's `clientId`, `clientInfo` and locale
  verbatim to nodes the principal is admitted to.
- Without `connection_token`, and with a permissive `Authenticator`, nothing
  gates the socket. There is no built-in authenticator, and no default-deny
  fallback if one is written carelessly.
- A token sent to `authenticate` without a `target`, for a resource no agent
  lists, is offered to every connected node of that connection.
- `OrchestratorConfig.state_path` is written with the process's default
  permissions (`write_text`, then rename); the gateway sets none. It holds
  subjects, groups and session URIs, not tokens.
- Relay/NAT'd node support is not built; `relay/` is a docstring.
- `serve_gateway` casts the gateway to `ahp_host.Host` to reuse its WebSocket
  server (a typing gap, not a behaviour one).
