# ahp-client

[![CI](https://github.com/jackhumbert/ahp-py/actions/workflows/ci.yml/badge.svg)](https://github.com/jackhumbert/ahp-py/actions/workflows/ci.yml)

A Python **client** for the [Agent Host Protocol][ahp] (AHP) — Microsoft's
protocol for synchronized multi-client state over AI agent sessions.

> **"AHP" here means the Agent Host Protocol, not the Analytic Hierarchy
> Process.** The PyPI names `ahp` and `pyahp` belong to packages for the latter,
> which is why this one is spelled out.

> ### ⚠️ Status: working, pre-alpha.
>
> M1–M8 of [`docs/plan.md`](docs/plan.md) §12 are done: the client core, all 32
> commands, the state mirror with write-ahead reconciliation, the front door,
> the per-host supervisor, the reverse direction, wire logs and `doctor`. A full
> turn runs against the sibling Python host. Distributed from this repository —
> deliberately not on PyPI — and the API is not stable.

`AhpClient.list_quota_sources()` and `AhpClient.read_quota(source)` use the
optional account quota extension when the host authorizes it. IDs from a
gateway are connection-scoped; see [the host contract](../ahp-host/README.md#account-quota).

## Install

From GitHub, protocol package first — its `~=` pin resolves against what is
already installed, and no index carries these names, so on its own the second
line fails with `No matching distribution found for ahp-protocol`:

```bash
pip install "ahp-protocol @ git+https://github.com/jackhumbert/ahp-py#subdirectory=packages/ahp-protocol"
pip install "ahp-client[ws] @ git+https://github.com/jackhumbert/ahp-py#subdirectory=packages/ahp-client"
```

No release is tagged yet — **`ahp-client/v0.1.0` is pending** — so these lines install
`main`. Once the first tag lands, pin it by appending the tag
(`…ahp-client@v0.1.0`), and each
[GitHub release](https://github.com/jackhumbert/ahp-py/releases)
will carry the built wheel and sdist. `[ws]` is the WebSocket transport —
leave it off where a `Transport` comes from somewhere else, such as a notebook
reading a wire log.

```python
import asyncio
from ahp_client import connect, Delta, ToolCallReady, TurnCompleted


async def main() -> None:
    async with connect("ws://localhost:4321") as client:
        async with await client.create_session(provider="echo", cwd=".") as session:
            async for event in session.prompt("Summarise README.md"):
                match event:
                    case Delta(text=text):
                        print(text, end="", flush=True)
                    case ToolCallReady() as call:
                        call.approve()
                    case TurnCompleted():
                        print()


asyncio.run(main())
```

Or, if you do not care about streaming:

```python
result = await session.prompt("Summarise README.md", approvals="reads")
print(result.text)
```

Attachments go with the prompt: `attachments=[...]` takes the protocol's `MessageAttachment`
objects, and `embedded_resource_attachment(png_bytes, "image/png", "shot.png")` builds an inline one.

```python
from ahp_client import embedded_resource_attachment

shot = embedded_resource_attachment(png_bytes, "image/png", "shot.png")
result = await session.prompt("What is in this picture?", attachments=[shot])
```

### Starting a session on another's behalf

`create_session(origin=delegation_origin(session, chat, tool_call_id))`
(`ahp_protocol.ext.delegation`) names the session, chat and tool call the new
session is started for. It is an ahp-py extension ahead of the spec, sent in
`createSession` `_meta["ahp-py/origin"]`; an `ahp-py` host puts it in the
session's `origin`, and a stock host ignores it. Anything that is not a
delegation origin is a `ValueError`, before any request.

### An agent's own updates and `_meta` (ahp-py extension)

A host may forward what its agent sends beyond the standard events. `connect(url, agent_updates=True)`
opts in: the stream then yields `AgentUpdate` (`event.kind`, the agent's own name for it, and
`event.update`, its object as it came) for the update kinds the host was set to forward. These
are live only, are in no snapshot and change nothing in `client.mirror`. Every event has `.meta`, the
action's `_meta`; on `Delta`, `Reasoning`, tool call events and `TurnCompleted` it is the agent's
`_meta` when the host was set to pass it on. It is the agent's word, not the host's: do not act on
a key in it without knowing the agent.

### Passing `_meta` with a session

`create_session(meta={...})` and `open_session(uri, meta={...})` send the mapping as the request's
`_meta` (`createSession`, `subscribe`); `chat.prompt(text, meta={...})` already does for a message. A
host decides what to do with it: `ahp-host-acp` hands it to the agent only when its embedder set
`forward_meta`. It is not a channel for secrets, and the host may drop any of it.

### `_meta` on a confirmation

`ToolCallReady.meta` is the request's `_meta` (what the agent attached to its question).
`approve(meta={...})` and `deny(meta={...})` put a mapping on the answer's `_meta`; a host hands it
to the agent's provider, and `ahp-host-acp` passes it to the agent only when its embedder set
`forward_meta`. The host merges it into the call's `_meta` in state (the agent's keys win a clash, `ahp-py/` keys are dropped), so every client sees it.

### Structured results

A turn can ask for a result that conforms to a JSON Schema. This is an ahp-py
extension ahead of the spec: the schema rides in `Message._meta`, and a stock
host ignores it, so the turn then completes with `.structured is None`.

```python
result = await session.prompt(
    "How many files changed?",
    output_schema={"type": "object", "properties": {"count": {"type": "integer"}}},
)
print(result.structured)  # {"count": 3}, already validated by the host
```

For a chat driven by an ahp-host-flow workflow, `chat.flow_view()` and
`session.flow_view()` fold its typed progress descriptors into a run view
(phases, steps, status, results, usage).

`session.workflows()` lists the workflows a flow host offers (name, description,
args schema, source), and `session.start_workflow(name, args, run_id=None)` starts
one with a typed `_meta` start beside the usual `/name {json}` text. The run id is
known before the first event.

### Redaction (ahp-py extension)

A host can redact a response part or a turn's user message after publishing it.
That is an ahp-py extension, so a client opts in:

```python
async with connect(url, redaction=True) as client:
    ...
```

The opt-in rides in `initialize`'s `_meta` (and `reconnect`'s), never in
`capabilities`. The mirror then applies `ahp-py/chat/partRedacted` and
`ahp-py/chat/messageRedacted` with `ahp_protocol.ext.redaction.apply_redaction`,
replacing the content with a `[redacted]` marker, and the event stream yields
`PartRedacted` or `MessageRedacted`. Without the opt-in the host never sends the
action: the client sees the redacted state on its next snapshot (resubscribe or
reconnect), and until then still shows what it already had.

### Answering an agent's extension requests (ahp-py extension)

An agent that speaks a vendor protocol (an ACP agent's `_acme/...` requests) may need something only
a client can do. A host configured to relay such requests forwards them to a client of the session
as the server-to-client request `ahp-py/clientExtension`. The client opts in by naming the method
prefixes it answers, a mapping of prefix (starting with `_`) to an async handler:

```python
from ahp_client.serve import ClientExtensionRequest


async def acme(request: ClientExtensionRequest) -> dict:
    return {"workspace": "/home/me/project", "asked": request.method}


async with connect(url, extensions={"_acme/": acme}) as client:
    ...
```

The prefixes ride in `initialize`'s `_meta` (and `reconnect`'s) as `ahp-py/clientExtensions`, never in
`capabilities`, and `ClientConfig.ext_prefixes` is what puts them there. A request carries the
session (`request.session`), the agent's `method` and `params`; the handler's return value is the
agent's result. It raises `RpcError` for an error whose code and message the agent gets, and any
other exception is answered `-32603`. The longest matching prefix answers. `ClientExtensions`
(`register`, `on`, `unregister`, `prefixes`) is the same table, for a client wired by hand through
`AhpClient.set_server_request_handler(extensions.server_request_handler())`. The host picks one client
of the session per request: among those that advertised a matching prefix and may drive the session,
the active client, else the most recently connected client of the session's owner (a `drive`
grantee is asked only as the active client). The prefixes are advertised when the client connects
or reconnects, so `ClientExtensions.register` after that changes what is answered but not what the
host knows to ask. Because the request carries what the agent was doing, advertise only prefixes
you mean to answer. A handler's `RpcError` keeps its code and message; any other exception is
answered with a generic `-32603` message and its detail is logged on the client.

### Model responses (`ext-model-responses`)

One-off model calls outside any chat. `create_model_response` returns a handle you
can iterate, await, or both; leaving early sends `unsubscribe`, which cancels the call.

```python
async with await client.create_model_response(
    provider="echo",
    model="echo-1",
    messages=[{"role": "user", "parts": [{"kind": "text", "text": "hi"}]}],
) as response:
    async for state in response:  # latest-wins reduced states
        print(state["parts"])
    final = await response.result()  # ModelResponseFailed if the call failed
```

A host without the extension answers `MethodNotFound`. For a model picker use
`client.model_response_models()`, which skips models marked `x-isHidden` (pass
`include_hidden=True` to see them); `client.utility_model(provider)` returns the
agent's recommended `x-utilityModel`.

### Terminals

A terminal is the one channel whose state is *contested*: the claim decides who
may type, and the host can refuse to hand it over. The object says who holds it,
and refuses input it knows would be dropped rather than letting keystrokes
vanish into a notification nobody reads.

```python
async with await client.create_terminal(name="build", cwd="file:///work") as term:
    term.write("make -j4\n")  # TerminalNotHeld if we lost the claim
    async for event in term.events():
        match event:
            case TerminalOutput(data=chunk):
                print(chunk, end="")
            case TerminalCommandFinished() as c:
                print(f"exit {c.exit_code}")
            case TerminalRefused(mine=True) as r:
                print(f"refused: {r.reason}")
            case TerminalExited():
                break
```

`client.terminal_command("!ls")` answers the other half: whether the host will
run a chat message as a shell command instead of sending it to the agent. It
follows the prefix the *host* advertised — absence means no shorthand, so a
client that hardcodes `!` offers it to hosts that never claimed it. It is a
heuristic calibrated against the reference host, not a protocol guarantee; the
prefix itself is on `client.terminal_command_prefix`.

### More than one chat, and per-chat agents

`session.create_chat()` opens another chat in a session, gated on the agent's
`multipleChats` advertisement (`{}` advertises it: test `is not None`, never
truthiness). `provider="other-agent"` backs the new chat with a *different* agent
from the session's. It needs the host's `multipleChatProviders` handshake
capability (`client.multiple_chat_providers`) and is refused locally without it,
and the `multipleChats` / `fork` / `sideChat` checks then read **that agent's**
capabilities. `chat.provider` is the agent behind a chat, and a `chat/moved`
event (`ChatMoved`) reports the new session, provider and config schema after a
cross-session move. A host may refuse that move for a chat on another agent than its
session's (`ahp-host` does, as `PermissionDenied`); reordering within the session works.

A chat's config does **not** inherit from the session: `chat.effective_config()`
is the chat's own values for the `chatMutable` properties (a missing key takes the
schema default), the session's values for the rest, and nothing from the session
when the chat carries its own `config.schema`. `Reasoning` events carry the
producer's `started_at` and `duration` (`None` when absent; `0` is a recorded
value, and a client must not derive it from its own clock), and tool-result
events carry `result_metadata`.

### Changesets

What the agent changed, and what you may do about it. Read-mostly: one of the
eight `changeset/*` actions is client-dispatchable and the rest is server push.
The bytes are **not** on disk — they live behind a `ContentRef` in a store the
host owns, which is why a changeset renders on a host that exposes no filesystem
and why a diff's `before` is readable at all.

```python
entry = session.changesets()[0]  # the catalogue, no subscription needed
changeset = await session.open_changeset(entry)
await changeset.wait_until_ready()  # an empty `files` while computing is not "no changes"

for file in changeset.files():
    print(f"{file.change:9} +{file.added}/-{file.removed}  {file.id}")
    print(await changeset.read_text(file.after))  # the ContentRef, not the file URI

if entry.reviewable:  # capabilities.review, re-read every call
    changeset.mark_reviewed([f.id for f in changeset.files()])

for op in changeset.operations():
    if op.destructive:  # a `confirmation` is a client MUST
        print(f"{op.label}: {op.confirmation_text}")
        await changeset.invoke(op.id, resource=file.id, confirmed=user_said_yes)
```

A denial can say why and what to do instead: `call.deny(reason_message="use b",
user_suggestion={"text": "edit b"})` (the same two keywords exist on
`responder.confirm_tool`, and are ignored on an approval).

`session.waiting()` lists what is blocking a person -- `WaitingEntry(id, kind,
chat, turn_id)` -- without the `toolClientExecution` entries that only ask a
client to run a tool; `session.waiting(chat)` narrows it to one chat.

`session.invoke_operation(changeset, op_id, params={"message": "m"})` sends the
parameters in `_meta["ahp-py/operation"]`; a stock host ignores them, and nothing
is checked against the declared operations (`Changeset.invoke` does that).

`invoke()` checks `operationId` and `target.kind` against what *this* changeset
declared right now — the list is recomputed by the host and "Commit" is simply
absent while nothing is staged — and refuses an operation carrying a
`confirmation` until you pass `confirmed=True`.

## Why

Upstream publishes AHP clients for Rust, TypeScript, Kotlin, Swift and Go. There
is no Python client. There is a Python **host** — [`ahp-host`][server]
— and the two are meant to meet.

```
                ahp-protocol
                  ▲             ▲
                  │             │
        ahp-host   ahp-client   ← this repo
```

Python is where a large share of agent infrastructure already lives — harnesses,
orchestrators, eval platforms, internal agent services. A conformant client lets
those systems *drive* an agent session that something else is hosting, and lets a
test harness, a CLI or a TUI attach to one over a standard protocol instead of a
bespoke stream per front-end.

## What "fully featured" means here

Not "the TypeScript client, in Python." The reference clients leave real ground
uncovered, and matching them exactly would inherit their gaps:

| Surface | Reference state | Here |
|---|---|---|
| Reducers in the state mirror | TS covers 4 of 7 and **silently ignores every `ahp-chat:` snapshot** | all 7 |
| Channel → reducer binding | TS routes on URI **scheme**; VS Code session URIs are `<provider>:/<uuid>`, so nothing binds | bound at registration |
| Write-ahead reconciliation | specified upstream; **implemented by no reference client** | implemented |
| Server→client requests | TS ships a typed registry with zero implementations; `ahpx` does 2 of 10, read-only | 10 of 10 routed, 9 served — `createResourceWatch` is declined on purpose ([parity](docs/parity.md)) |
| `initialize` payload | TS helper cannot send `clientInfo` or `capabilities` | both |
| Version negotiation | client accepts a version it never offered | verified |
| Server notifications | TS handles 5 of 9; the rest reach neither subscriptions nor `events()` | 9 of 9 |
| Sequence gaps | detected by nobody | detected, reported, never fatal |

Every divergence from a reference client is an ADR in
[`docs/decisions/`](docs/decisions/). Divergence is a decision, not an accident.

## Development

The same install-order rule as above, from editable sibling checkouts:

```bash
python -m venv .venv
.venv/bin/pip install -e ../ahp-protocol
.venv/bin/pip install -e '.[ws]' && .venv/bin/pip install --group dev
.venv/bin/python -m pytest
```

The suite runs offline: no model, no credentials, no network. Modules that
drive the sibling host guard themselves with `pytest.importorskip`, and the
skip is module-wide — without the host installed, `test_m8.py` and
`test_changesets.py` sit out entirely, their pure unit tests included. Install
it (`pip install -e ../ahp-host`) to run everything.

[`CONTRIBUTING.md`](CONTRIBUTING.md) has the rest — the full gate, what a
finished change includes, and the one rule that surprises people (protocol
questions go upstream). Releases are documented in
[`RELEASING.md`](RELEASING.md).

## On conformance evidence, honestly

Driving the sibling Python host is cheap, offline and high-coverage — and it is
**not independent evidence**. Both peers share the same reducers from
`ahp-protocol` and were written from the same reading of the same spec,
so a wrong-but-symmetric reducer passes both suites. It proves that our framing,
handshake, subscriptions and reconciliation interoperate with a real host rather
than only with a fake we also wrote. It proves nothing about whether our reading
of the spec is right.

It has already earned that much: the interop run is what discovered
`AgentInfo.provider` is not `AgentInfo.id`, which the in-repo fake and every
test agreeing with it had happily asserted.

The one mechanism here that yields genuinely independent data is
`ahp_client.doctor` — a conformance probe you point at somebody else's
host. Each check names the MUST or SHOULD it comes from, so a failure is a bug
report rather than an opinion.

## Relationship to upstream

This project targets an external specification. Protocol changes come from
upstream, not from contributors' preferences — a PR that changes a wire type, an
action shape, a state field or an error code to anything other than what the pin
says is declined however sensible it is.

Licensed **MIT**, matching upstream.

[ahp]: https://microsoft.github.io/ahp-protocol/
[protocol]: https://github.com/jackhumbert/ahp-py/tree/main/packages/ahp-protocol
[server]: https://github.com/jackhumbert/ahp-py/tree/main/packages/ahp-host
