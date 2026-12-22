"""The agent-provider extension point.

Per ADR 0003 a provider emits **neutral events describing what the agent did**,
never AHP actions. The host maps those to `chat/*` actions, assigns `serverSeq`,
applies the reducer and fans out.

That boundary is the difference between an adapter that survives a spec bump and
one that does not. The only prior-art provider kit has adapters emit
`session/delta` / `session/responsePart` / `session/turnComplete` directly --
spec 0.4.0 relocated all three to the chat channel, and every adapter written
against it is wire-dead today. Nothing about the agent runtimes changed.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, runtime_checkable

from ahp_protocol.reducers.clock import now_iso

from ahp_host.provider.changes import FileChange, OperationHandler

__all__ = [
    "HOST_CLIENT_ID",
    "AgentInfo",
    "AgentInfoChanged",
    "AgentProvider",
    "AgentSession",
    "AgentSessionContext",
    "ArchivesSessions",
    "AttachedAnnotations",
    "AttachedChat",
    "AuthChallenge",
    "BackgroundWork",
    "BackgroundsMcpServers",
    "CancelsChats",
    "Canvas",
    "ChatContext",
    "ClientRelayError",
    "ClientToolCall",
    "Completes",
    "CompletionItem",
    "CompletionRequest",
    "ConfigRequest",
    "ConfigResolution",
    "ConfigValue",
    "ConfiguresSessions",
    "ConfirmationOption",
    "DeclaresCompletionTriggers",
    "DescribesSession",
    "DisposesSessions",
    "FollowsActiveClients",
    "FollowsChatWorkingDirectories",
    "FollowsWorkingDirectories",
    "ForkedFrom",
    "GatesSteering",
    "HandlesCustomizations",
    "HostTool",
    "HostsChats",
    "IdentifiesTurn",
    "InputOutcome",
    "InputQuestion",
    "InputRequest",
    "ManagesMcpServers",
    "ModelInfo",
    "ModelResponseRequest",
    "ModelResponseSink",
    "ModelSelection",
    "NoRelayClientError",
    "OpensSessions",
    "ProviderTerminal",
    "ProvidesOperations",
    "PublishesChatActivity",
    "ReadsClientPlugins",
    "ReconfiguresChats",
    "RelaysToClients",
    "ReportsAgentMeta",
    "ResolvesInput",
    "ResumableAgentProvider",
    "ResumesOnRestore",
    "ResumesTurns",
    "ReturnsStructuredOutput",
    "RunCredential",
    "RunsModelResponses",
    "SessionDescription",
    "SessionDirectory",
    "SessionPublisher",
    "ToolConfirmation",
    "ToolConfirmationOutcome",
    "ToolResult",
    "TransfersChats",
    "TurnSink",
    "UpdatesAgentInfo",
    "UserMessage",
]

#: The `ClientToolCall.client_id` a provider uses for a :class:`HostTool` call.
#: The host's sink answers such a call itself and never publishes it to a client.
HOST_CLIENT_ID: Final = "ahp-py/host"


@dataclass(frozen=True)
class ModelInfo:
    """`SessionModelInfo`. A model in the client's picker.

    Typed rather than a bare mapping because the mapping accepted ``{"id",
    "name"}`` in silence, which is what this project shipped and what every
    adapter copied from the demo would ship too. `provider` is declared
    non-optional by the spec and was the field most often missing.

    Each optional field below has a confirmed reader in the shipping client:

    * ``provider`` -- picks the picker's section, which otherwise falls back
      to a generic vendor bucket
    * ``max_prompt_tokens`` -- ``maxInputTokens``, the "Max context" row and
      the denominator of the usage meter; without it the meter cannot render
    * ``max_output_tokens`` / ``max_context_window`` -- the rest of that row
    * ``supports_vision`` -- gates image attachments; absent means refused
    * ``policy_state`` -- ``"disabled"`` removes the model from the picker,
      which is the only way to list a model while keeping it unselectable

    ``vendor`` (1.1.0) is who the provider says serves the model -- "for
    example `Anthropic` or `Azure OpenAI`" -- and is not ``provider``, which
    names the agent provider that owns it. Leave it ``None`` unless the runtime
    actually reports one; "absent when the provider does not report a vendor".
    """

    id: str
    name: str
    #: Non-optional in the spec. Defaults to the owning agent's provider at
    #: serialisation time rather than being required here, so the common case
    #: stays a two-argument construction.
    provider: str | None = None
    max_context_window: int | None = None
    max_prompt_tokens: int | None = None
    max_output_tokens: int | None = None
    supports_vision: bool | None = None
    #: `"enabled"` | `"disabled"` | `"unconfigured"`.
    policy_state: str | None = None
    config_schema: Mapping[str, Any] | None = None
    meta: Mapping[str, Any] | None = None
    vendor: str | None = None

    def to_wire(self, provider: str) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "provider": self.provider or provider,
        }
        for key, value in (
            ("maxContextWindow", self.max_context_window),
            ("maxPromptTokens", self.max_prompt_tokens),
            ("maxOutputTokens", self.max_output_tokens),
            ("supportsVision", self.supports_vision),
            ("policyState", self.policy_state),
            ("configSchema", self.config_schema),
            ("_meta", self.meta),
            ("vendor", self.vendor),
        ):
            if value is not None:
                wire[key] = value
        return wire


@dataclass(frozen=True)
class AgentInfo:
    """What the host publishes about this provider on the root channel.

    Mirrors the protocol's ``AgentInfo``. ``protected_resources`` is left out:
    v0.1 implements no authentication, and declaring none is fully conformant --
    every discovery field is optional.
    """

    provider: str
    display_name: str
    description: str
    #: Accepts :class:`ModelInfo` or a raw mapping. A raw mapping is passed
    #: through untouched apart from having `provider` filled in when absent --
    #: an embedder that already builds wire dicts is not forced to migrate,
    #: but is also not left publishing a model the picker cannot group.
    models: Sequence[ModelInfo | Mapping[str, Any]] = field(default_factory=tuple)
    capabilities: Mapping[str, Any] = field(default_factory=dict)
    #: `AgentInfo.protectedResources` -- upstream services the AGENT talks to
    #: that need a credential. Plain wire dicts rather than
    #: `core.auth.ProtectedResource`, because `provider/` sits below `core/` in
    #: the import layering; build them with `ProtectedResource.to_wire()`.
    #:
    #: Declaring none is fully conformant. It does not mean "no auth needed" --
    #: it means this agent does not front anything that asks for one.
    protected_resources: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    #: `AgentInfo.customizations` -- the customizations the agent itself
    #: brings: the plugins it bundles and the directories it watches in any
    #: workspace (`plugin` / `directory` containers), or top-level `mcpServer`
    #: entries. Plain wire dicts, like `SessionDescription.customizations`,
    #: because a `Customization` is a deep union the host passes through
    #: untouched (invariant 4). "When a session is created with this agent,
    #: these entries are augmented ... and propagated into the session's
    #: `customizations` list" -- by the PROVIDER, through
    #: `DescribesSession` / `SessionPublisher.customizations_changed`; the
    #: host only advertises them here. Empty means the field is omitted.
    customizations: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    #: `AgentInfo.icons` (1.2.0, unreleased) -- `Icon` wire dicts (`src`,
    #: optional `contentType`, `sizes`, `theme`) for an agent picker. Empty
    #: means the field is omitted.
    icons: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    #: `AgentInfo._meta` (1.2.0, unreleased) -- implementation-defined metadata
    #: clients MAY look for well-known keys in. It "MUST NOT contain a
    #: credential": it is published to every client that sees the root channel.
    #: Empty means the field is omitted.
    meta: Mapping[str, Any] = field(default_factory=dict)

    def _model_wire(self, model: ModelInfo | Mapping[str, Any]) -> dict[str, Any]:
        if isinstance(model, ModelInfo):
            return model.to_wire(self.provider)
        # A raw mapping still gets `provider`, which the spec declares
        # non-optional and which decides the picker's section header.
        return {"provider": self.provider, **dict(model)}

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "provider": self.provider,
            "displayName": self.display_name,
            "description": self.description,
            "models": [self._model_wire(m) for m in self.models],
        }
        if self.capabilities:
            wire["capabilities"] = dict(self.capabilities)
        if self.protected_resources:
            wire["protectedResources"] = [dict(r) for r in self.protected_resources]
        if self.customizations:
            wire["customizations"] = [dict(c) for c in self.customizations]
        if self.icons:
            wire["icons"] = [dict(i) for i in self.icons]
        if self.meta:
            wire["_meta"] = dict(self.meta)
        return wire


@dataclass(frozen=True)
class ModelSelection:
    """`ModelSelection` -- the model the USER picked for this message.

    Distinct from :class:`ModelInfo`, which is a model the host OFFERS. This is
    the answer to the picker.
    """

    id: str
    #: Model-specific values from the model's own `configSchema`. JSON
    #: primitives: mostly strings, sometimes numbers or booleans, carried
    #: through as-is.
    config: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_wire(cls, value: Any) -> ModelSelection | None:
        if not isinstance(value, Mapping):
            return None
        identifier = value.get("id")
        if not isinstance(identifier, str):
            return None
        config = value.get("config")
        return cls(id=identifier, config=dict(config) if isinstance(config, Mapping) else {})


@dataclass(frozen=True)
class HostTool:
    """A tool the host offers the agent for one turn (e.g. StructuredOutput).

    Unhashable by design (the schema is a dict); compare with ``==``.
    """

    name: str
    title: str
    description: str
    input_schema: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class UserMessage:
    """One user turn request, in provider terms."""

    text: str
    raw: Mapping[str, Any] = field(default_factory=dict)
    #: The model the user picked, if any. **Carried, not obeyed.** This host is
    #: a courier: it hands the selection to the provider and never decides what
    #: to do with it. An adapter that fronts several models reads this; one
    #: that fronts a single model ignores it. Absent means "the host's default
    #: applies", which is the spec's own wording.
    #:
    #: It arrived on every turn and was dropped on the floor, surviving only as
    #: an unnamed key inside `raw` -- so changing the model in the picker
    #: appeared to work, because the state round-tripped, and did nothing.
    model: ModelSelection | None = None
    #: `AgentSelection` -- the custom agent the user picked, as a URI matching
    #: an `AgentCustomization.uri`. Same courier rule.
    agent_uri: str | None = None
    #: The chat this message was sent to. Set by the host on every turn; a
    #: session has one agent session shared by all its chats, and before this
    #: existed a provider could not tell a side chat's message from the default
    #: chat's -- every chat's turn ran in one conversation. ``None`` only for a
    #: message built outside a turn (a test, a `ToolConfirmationOutcome`'s
    #: `user_suggestion`).
    chat_uri: str | None = None
    #: The chats this message attaches (`MessageChatAttachment`), resolved.
    #: "When accepting the message, the host MUST resolve the referenced
    #: chat's retained transcript ... and supply it as model context" -- so the
    #: transcript is here, bounded by the attachment's `endTurn`, which the
    #: host pins when the client left it out. In attachment order.
    attached_chats: Sequence[AttachedChat] = ()
    #: The annotations this message attaches (`MessageAnnotationsAttachment`),
    #: resolved from the annotations channel when the turn starts. In
    #: attachment order.
    attached_annotations: Sequence[AttachedAnnotations] = ()
    #: Tools the host offers for this turn only. Set only for a
    #: :class:`ReturnsStructuredOutput` session whose ``offers_host_tools()`` is
    #: True.
    host_tools: Sequence[HostTool] = ()
    #: The host sends this message inside a turn already started -- a
    #: structured-output follow-up. The provider adds to the same turn and must
    #: not count or mark a new one.
    continues_turn: bool = False
    #: The principal of the connection that dispatched this `chat/turnStarted`
    #: (the policy's optional `principal_of`). ``None`` without that hook, and
    #: for host-started turns -- queued or steered messages, a restart's
    #: carry-on, external turns, a `createChat` with no connection -- and for a
    #: message built outside a turn.
    principal: str | None = None


@dataclass(frozen=True)
class AttachedChat:
    """One `MessageChatAttachment`, with the transcript it stands for.

    `turns` are the referenced chat's retained turns from the first through
    `end_turn` inclusive, in the host's published `Turn` shape. Empty when the
    chat had no completed turn -- "the resolved transcript is empty and hosts
    MUST NOT reject the attachment on that basis" -- or when it has since been
    pruned. Chat attachments *inside* those turns stay references: "Hosts MUST
    NOT recursively expand chat attachments found inside the referenced
    transcript."
    """

    resource: str
    end_turn: str | None = None
    label: str | None = None
    turns: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class AttachedAnnotations:
    """One `MessageAnnotationsAttachment`, with the annotations it stands for.

    `annotations` are wire `Annotation` mappings in channel order, copied as
    they were when the turn started: an edit made afterwards does not reach a
    message already sent. `missing` names requested ids the channel no longer
    holds. `available` is False when the channel is not one the host may read
    for this message -- only the annotations channel of the session owning the
    chat the message was sent to is -- and nothing is supplied then.
    """

    resource: str
    label: str | None = None
    annotations: Sequence[Mapping[str, Any]] = ()
    missing: Sequence[str] = ()
    available: bool = True


@dataclass(frozen=True)
class InputQuestion:
    """One question in an :class:`InputRequest`.

    ``kind`` is the protocol's own vocabulary -- ``text``, ``number``,
    ``integer``, ``boolean``, ``single-select``, ``multi-select`` -- because
    inventing a parallel one would only have to be mapped back. ``options`` is
    required by the two select kinds and ignored otherwise.
    """

    id: str
    kind: str
    message: str
    options: Sequence[Mapping[str, Any]] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InputRequest:
    """The agent needs a human before it can continue.

    Either ``questions``, or a ``url`` for the user to review, or both.
    """

    message: str | None = None
    url: str | None = None
    questions: Sequence[InputQuestion] = ()
    #: Your own name for this request, so you can withdraw it later with
    #: :meth:`ResolvesInput.input_resolved` -- the request id clients see is
    #: minted by the host (ADR 0005) and you never learn it. Unique within the
    #: chat while the request is open; the runtime's own question id is the
    #: natural choice. ``None`` if you will never need to withdraw it.
    key: str | None = None


@dataclass(frozen=True)
class InputOutcome:
    """How the user answered. Neutral by ADR 0003 -- not a wire action.

    ``response`` is ``"accept"``, ``"decline"`` or ``"cancel"``. ``answers`` maps
    a question id to its final answer, and is empty for anything but an accept.
    """

    response: str
    answers: Mapping[str, Any] = field(default_factory=dict)
    #: The principal of the connection that answered, from `Policy.principal_of`;
    #: ``None`` when the policy has no such hook. Never a clientId.
    answered_by: str | None = None

    @property
    def accepted(self) -> bool:
        return self.response == "accept"


@dataclass(frozen=True)
class ConfirmationOption:
    """One choice offered on a tool confirmation (`ConfirmationOption`).

    Richer than approve/deny -- "Approve in this Session", "Deny with reason".
    ``kind`` is ``"approve"`` or ``"deny"`` (non-exhaustive upstream, so
    another string passes through), and it decides which way the call goes:
    the host refuses a client's `chat/toolCallConfirmed` whose `approved`
    contradicts the kind of the option it selected. ``group`` is a number;
    clients "MAY use differing group numbers to insert dividers".
    """

    id: str
    label: str
    kind: str = "approve"
    group: int | None = None

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {"id": self.id, "label": self.label, "kind": self.kind}
        if self.group is not None:
            wire["group"] = self.group
        return wire

    @classmethod
    def from_wire(cls, value: Any) -> ConfirmationOption | None:
        """Read one back out of reduced state, or ``None`` if it is not one."""
        if not isinstance(value, Mapping):
            return None
        identifier, label, kind = value.get("id"), value.get("label"), value.get("kind")
        if not isinstance(identifier, str) or not isinstance(label, str):
            return None
        group = value.get("group")
        return cls(
            id=identifier,
            label=label,
            kind=kind if isinstance(kind, str) else "approve",
            group=group if isinstance(group, int) and not isinstance(group, bool) else None,
        )


@dataclass(frozen=True)
class ToolConfirmation:
    """The agent wants to run a tool and is asking first.

    ``invocation_message`` is what a client renders in the prompt.
    ``editable`` lets a client change ``tool_input`` before approving, in which
    case the edited input comes back on the outcome.
    """

    call_id: str
    name: str
    invocation_message: str
    display_name: str | None = None
    tool_input: Any = None
    confirmation_title: str | None = None
    editable: bool = False
    #: Choices beyond a plain approve/deny. "When present, the client SHOULD
    #: render these instead of a plain approve/deny UI." The one the user
    #: picked comes back as `ToolConfirmationOutcome.selected_option`.
    options: Sequence[ConfirmationOption] = ()
    #: What the tool will change, for a client to preview as a diff before
    #: the user decides -- published as `chat/toolCallReady.edits`. The bytes
    #: go into the session's content store and the call carries `ContentRef`s
    #: to them, served by `resourceRead`, exactly as a changeset's are.
    edits: Sequence[FileChange] = ()
    #: The tool's read-only hint when the provider knows it (an MCP
    #: `readOnlyHint`, or its own tool table); ``None`` is unknown. Advisory
    #: input for whoever answers the confirmation, never published.
    read_only: bool | None = None
    #: The provider's `ToolPolicy` returned `ask` for this call, so an
    #: automatic answer must not approve it. Advisory input for whoever answers
    #: the confirmation, never published.
    policy_asked: bool = False
    #: `read_only` is the agent's own claim about the call (ACP's `toolCall.kind`),
    #: not something the provider knows from its own tool table. An agent can
    #: label any call a read, so an automatic answerer must not approve on that
    #: hint alone unless it was told to trust the agent. Never published.
    read_only_from_agent: bool = False
    #: Paths the call names outside its input (ACP's `toolCall.locations`), for
    #: a policy that judges paths. Advisory, never published.
    locations: tuple[str, ...] = ()
    #: The provider's own `_meta` for the question (what kind of check it is, a nonce, option
    #: details), put on the `chat/toolCallReady` action so every client sees it on the
    #: pending-confirmation call. It is state, so it replays. The provider must have screened it:
    #: the host passes it through as given.
    meta: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ToolConfirmationOutcome:
    approved: bool
    #: The input the client actually approved. Identical to what was proposed
    #: unless the call was `editable` and a client changed it -- in which case
    #: running the original would execute something nobody agreed to.
    tool_input: Any = None
    #: The option the user picked, if the confirmation offered any. The host
    #: has already checked it names one of them.
    selected_option: ConfirmationOption | None = None
    #: `ChatToolCallDeniedAction.reason`: ``"denied"`` or ``"skipped"``.
    #: ``None`` for an approval.
    reason: str | None = None
    #: The user's explanation for a denial (`reasonMessage`), as text --
    #: a `{markdown}` value is unwrapped. Give it to the model: a denial
    #: without its reason is an agent that tries the same thing again.
    reason_message: str | None = None
    #: "What the user suggested doing instead" (`userSuggestion`, a whole
    #: `Message`): `text` is the suggestion, `raw` the wire message with any
    #: attachments.
    user_suggestion: UserMessage | None = None
    #: The principal of the connection that answered, from `Policy.principal_of`;
    #: ``None`` when the policy has no such hook. Never a clientId.
    answered_by: str | None = None
    #: The `_meta` the answering client put on its `chat/toolCallConfirmed` (a decision
    #: payload, say), without its ``ahp-py/`` keys; ``None`` when it sent none. Untrusted client
    #: input: a provider that hands it to an agent must opt in and screen it. Live only -- it
    #: reaches the provider once, through this outcome.
    meta: Mapping[str, Any] | None = None

    @property
    def selected_option_id(self) -> str | None:
        """`selectedOptionId` as the client sent it."""
        return self.selected_option.id if self.selected_option is not None else None


@dataclass(frozen=True)
class ClientToolCall:
    """A tool the *client* owns, which the host asks it to run.

    The agent gets the editor's own tools -- file reads, searches, whatever the
    client published on `activeClient.tools` -- with **no filesystem API on the
    host at all**. The client executes in its own process, under its own
    permissions, and reports the result.
    """

    call_id: str
    name: str
    client_id: str
    tool_input: Any = None
    display_name: str | None = None
    #: Shown while the client runs it. `chat/toolCallReady.invocationMessage`
    #: is required, so the host defaults one rather than omitting the frame.
    invocation_message: str | None = None


@dataclass(frozen=True)
class ToolResult:
    """What a client reported back, or why it did not.

    ``response`` carries ADR 0003's neutral vocabulary, like
    :class:`InputOutcome`: ``"accept"`` when the client ran the tool and
    ``value`` holds its raw wire result, ``"decline"`` when the owning client
    refused -- which the spec REQUIRES it to do "if it does not recognize the
    tool or cannot execute it" (`ChatToolCallDeniedAction`) -- and ``"cancel"``
    when the host gave up on the call because its owner left the session.

    It exists because a refusal used to arrive as ``ToolResult(value={})``,
    indistinguishable from a tool that ran and returned nothing: an agent told
    "the editor will not do that" reported an empty success and carried on.
    ``value`` is meaningful only when :attr:`accepted`; ``reason`` only when it
    is not.
    """

    value: Any = None
    response: str = "accept"
    reason: str | None = None

    @property
    def accepted(self) -> bool:
        return self.response == "accept"


@runtime_checkable
class ReturnsStructuredOutput(Protocol):
    """An agent session that can expose per-turn host tools to its agent.

    The host uses it to ask for a structured result (an ahp-py extension, see
    ``ahp_protocol.ext.structured``). When ``offers_host_tools()`` is True, for
    a message with ``host_tools`` the provider:

    * exposes each tool to its agent for that turn (name, description,
      input_schema);
    * routes each call through ``sink.run_client_tool(ClientToolCall(
      call_id=<agent's id or a fresh one>, name=tool.name,
      client_id=HOST_CLIENT_ID, tool_input=<arguments mapping>,
      display_name=tool.title))``;
    * does NOT announce the call itself -- the host publishes it;
    * lets it past its approval gate (it runs in the host and touches nothing);
    * returns a not-accepted :class:`ToolResult` to the agent as a tool error
      carrying ``reason``, and treats a ``LookupError`` from ``run_client_tool``
      as a tool error.

    A method rather than a marker so a session can decline per instance (a
    Claude mirror cannot add tools). A provider without this protocol gets the
    host's prompt-and-parse fallback.
    """

    def offers_host_tools(self) -> bool: ...


@dataclass(frozen=True)
class ForkedFrom:
    """The session this one was forked from, and the transcript it inherited.

    A provider needs this because the host publishes the copied turns as the
    new session's history: without it the agent is asked to continue a
    conversation it has never seen, and answers the next message with no
    context while the client shows a full transcript above it. State and agent
    would silently disagree.

    ``turns`` is the host's published shape, deliberately not translated into
    provider terms -- the adapter knows what its model wants; the host does not.

    Also describes a chat's source (:class:`ChatContext`), so ``chat_uri`` and
    ``turn_id`` say which chat and turn it branched at: ``turns`` then runs
    from that chat's first turn through ``turn_id`` inclusive. A
    session-level fork sets them too (the source's default chat, and the
    `fork.turnId` it named, ``None`` for "the whole chat").
    """

    session_uri: str
    turns: Sequence[Mapping[str, Any]] = ()
    chat_uri: str | None = None
    turn_id: str | None = None


@dataclass(frozen=True)
class RunCredential:
    """What an unattended session would otherwise take from a connection.

    An automation run has no peer, so no caller token or headers reach the
    provider; a host's `RunCredentials` hook supplies them here instead.
    Host-side only, never published.
    """

    token: str | None = field(default=None, repr=False)
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class AgentSessionContext:
    session_uri: str
    chat_uri: str
    provider_id: str
    #: Plural since 0.7.0; a host without the multipleWorkingDirectories
    #: capability keeps only the first entry.
    working_directories: Sequence[str] = ()
    model: str | None = None
    config: Mapping[str, Any] = field(default_factory=dict)
    resume_state: Mapping[str, Any] | None = None
    #: Out-of-turn updates -- customizations, activity, bring-up progress. The
    #: host supplies it; a provider may hold it for the life of the session.
    publisher: SessionPublisher | None = None
    #: The client that created the session, if it published itself via
    #: `createSession.activeClient`. Only a starting point: clients come and go
    #: over the life of a session, and the authoritative list is
    #: `SessionState.activeClients`.
    active_client_id: str | None = None
    #: Tools that client offered to execute on the agent's behalf. These run in
    #: the client's process, so they are the one tool surface that needs no
    #: filesystem API on the host at all.
    client_tools: Sequence[Mapping[str, Any]] = ()
    #: Set when this session was created with `createSession.fork`. The turns
    #: it carries are already published as this session's history.
    fork: ForkedFrom | None = None
    #: The principal of the connection that created the session (the policy's
    #: optional `principal_of`); restored from the store. ``None`` without the hook.
    principal: str | None = None
    #: Credentials a `RunCredentials` hook supplied for an unattended automation
    #: run, which has no connection to carry them. ``None`` for any other session.
    credentials: RunCredential | None = None
    #: The ``_meta`` of the request that brought this agent session about: the
    #: ``createSession`` request for :meth:`AgentProvider.create_session`, and for
    #: :meth:`ResumableAgentProvider.resume_session` the latest ``subscribe`` ``_meta``
    #: of a client that may drive the session. **Client-supplied, so untrusted.** The
    #: host carries it and decides nothing; a provider that hands it to an agent must be
    #: opted in by its embedder, who strips or replaces keys the agent trusts. ``None``
    #: when there was none, and always for a provider that never reads it.
    meta: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ChatContext:
    """A chat beyond the session's default one, as :class:`HostsChats` sees it.

    The default chat is `AgentSessionContext.chat_uri`; every other chat the
    agent session hosts is announced with one of these.
    """

    session_uri: str
    chat_uri: str
    #: `ChatOrigin` as published -- ``{"kind": "fork" | "sideChat" | "tool",
    #: "chat": ..., ...}`` -- or ``None`` for a chat created with no source.
    #: Kept as the wire value (invariant 4: the kind set is non-exhaustive).
    origin: Mapping[str, Any] | None = None
    #: A fork (`origin.kind == "fork"`): the source chat, the turn it branched
    #: at, and the turns copied from it -- which are ALREADY this chat's
    #: visible history, so the agent must be given them or it answers the
    #: next message with no context while the client shows a transcript.
    fork: ForkedFrom | None = None
    #: A side chat (`origin.kind == "sideChat"`): the source chat and turn,
    #: and its turns through that one, as context. Unlike a fork's they are
    #: NOT in this chat's history -- "a side chat receives the source turn as
    #: context without copying the source transcript into its own visible
    #: history". Any text selection is `origin["selection"]`.
    side_chat: ForkedFrom | None = None
    #: The chat's own working-directory subset (`ChatState.workingDirectories`).
    #: ``None`` inherits the session's whole set; an empty sequence means "no
    #: working-directory tool access at all" -- the two are different, so
    #: test with ``is None``.
    working_directories: Sequence[str] | None = None
    #: The chat existed before this agent session did -- a restored session
    #: getting its agent back after a host restart, or a session whose agent
    #: came up after the chat was created. Its history is whatever the chat
    #: already holds; the provider's own resume state is where to find the
    #: conversation behind it.
    restored: bool = False
    #: The session the chat was moved from (`moveChat`), when it arrives by a
    #: move rather than by being created.
    moved_from: str | None = None

    @property
    def origin_kind(self) -> str | None:
        """`origin.kind`, or ``None`` for a chat with no origin."""
        kind = self.origin.get("kind") if self.origin is not None else None
        return kind if isinstance(kind, str) else None


@dataclass(frozen=True)
class OriginTurn:
    """The turn a worker chat was opened under: *turn_id* on *chat*.

    For a worker chat from :meth:`SessionPublisher.open_tool_chat` this is the
    turn that was active on the parent chat when the worker was opened,
    followed up through nested workers, so it is always a turn on a chat that
    is not itself a worker: for a client's run, the client's turn.
    """

    chat: str
    turn_id: str


@runtime_checkable
class ResolvesOriginTurn(Protocol):
    """A :class:`SessionPublisher` that can say which turn a worker chat serves.

    A worker's own turns (`external-<uuid>`) are host-internal: no client
    dispatched them, so a policy that binds something to each client turn
    (a credential, a quota) never saw them. This is the way back from a worker
    to the turn it works for. The host's publisher implements it; test with
    ``isinstance``.
    """

    def origin_turn(self, chat: str | None = None) -> OriginTurn | None:
        """The turn *chat* (default: the default chat) works for.

        ``None`` for a chat that is not a worker chat, or whose parent had no
        active turn when it was opened.
        """
        ...


@runtime_checkable
class SessionPublisher(Protocol):
    """Out-of-turn updates: things true of the *session*, not of one turn.

    :class:`TurnSink` covers what an agent does while answering. This covers
    what changes when it is not: a plugin was installed, an MCP server came up,
    bring-up is still cloning a repository. A provider gets one on its
    :class:`AgentSessionContext` and may call it at any time, including before
    the first turn and after the last.
    """

    async def customizations_changed(
        self,
        customizations: Sequence[Mapping[str, Any]],
        server_tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        """Republish YOUR customization tree. Full replacement of your entries.

        Not of the session's whole list, which also holds a client's published
        plugins and an automation's captured copies, and the user's on/off
        decisions: the host keeps the entries it contributed that you do not
        name, and an entry you do name keeps the session's current
        `enablement` (plugin, MCP server) or `enabled` (anything else) unless
        your entry states that field itself -- in which case yours wins.
        """
        ...

    async def activity_changed(self, activity: str | None) -> None:
        """ "Human-readable description of what the session is currently doing."\""""
        ...

    async def changes_published(
        self, changeset: Any, changes: Sequence[Any], *, chat: str | None = None
    ) -> str:
        """Publish (or refresh) a changeset. Returns its channel URI.

        With *chat*, the changeset belongs to that chat (1.0.0): it is listed
        in `ChatState.changesets` and rolls up into the chat's
        `ChatSummary.changes`. Scope its contents to the chat's effective
        working directories. A refresh keeps the original scope.

        The provider is the only thing that knows what the agent changed, and
        until this existed it had no way to say so: `Host.publish_changeset`
        was public but reachable only by an embedder holding the Host, so the
        whole changeset feature was unreachable from inside a turn.

        `changeset` is a :class:`~ahp_host.core.changesets.Changeset`
        and `changes` are
        :class:`~ahp_host.core.changesets.FileChange`. Typed as `Any`
        here only because `provider/` sits below `core/` in the import
        layering -- the objects are the real ones.
        """
        ...

    async def mcp_server_changed(
        self, customization_id: str, state: Mapping[str, Any], channel: str | None = None
    ) -> None:
        """Report an MCP server's lifecycle.

        `state` is the protocol's discriminated union on `kind` --
        ``starting``, ``ready``, ``stopped``, ``authRequired``, ``error``.
        Full replacement of both runtime fields: omitting `channel` clears an
        existing one, which is what the reducer does with an absent value.
        """
        ...

    async def progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        """Report progress against the client's `createSession.progressToken`.

        Ephemeral and never replayed. A no-op when the client supplied no token,
        which is most of them -- so a provider can call it unconditionally.
        """
        ...

    async def title_changed(self, title: str) -> None:
        """Rename the session, for an agent whose sessions are named elsewhere."""
        ...

    async def config_changed(self, values: Mapping[str, Any], *, chat: str | None = None) -> None:
        """Change session config values, for an agent reconfigured elsewhere.

        The provider-side twin of a client's `session/configChanged`: the
        agent's own setting moved (a mode switched on another device), and
        clients should show what is actually in force. Merged, like a client's;
        saved, so a restart resumes with it. The provider is not called back
        with its own change.

        With *chat* (1.1.0), the twin of `chat/configChanged` instead: merged
        into that chat's own overlay, for a value the chat set for itself
        (`ReconfiguresChats`). A chat the session does not own is ignored.
        """
        ...

    async def background_work_set(self, work: BackgroundWork, *, chat: str | None = None) -> None:
        """Report work running in the background for a chat (1.0.0).

        Upsert by ``work.id``: call again with the same id to change the label.
        *chat* defaults to the session's default chat. The entry stays until
        :meth:`background_work_removed` -- turns ending, being cancelled or
        truncated say nothing about whether the work stopped, so the host never
        removes one on its own.
        """
        ...

    async def background_work_removed(self, work_id: str, *, chat: str | None = None) -> None:
        """The background work *work_id* finished or is no longer tracked."""
        ...

    async def canvas_set(self, canvas: Canvas, *, chat: str | None = None) -> str:
        """Expose or update a live canvas on a chat. Returns its channel URI.

        The first call for an ``instance_id`` adds an `ahp-canvas:` channel to
        the chat's `ChatState.canvases`; later calls replace its state.
        Experimental upstream ("1 - Experimental"), like the channel itself.
        """
        ...

    async def canvas_removed(self, instance_id: str, *, chat: str | None = None) -> None:
        """Withdraw a canvas: its reference leaves the chat and its channel goes."""
        ...

    async def open_terminal(
        self,
        title: str,
        *,
        chat: str | None = None,
        cwd: str | None = None,
        turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> ProviderTerminal:
        """Open a read-only terminal channel for output the agent produces.

        For a command the agent runs: point a tool result's
        ``{"type": "terminal", "resource": terminal.resource}`` content, or a
        shell's :class:`BackgroundWork` ``terminal``, at it. The terminal is
        claimed by the session and *chat* (the default chat unless named), so
        no client can type into it; *turn_id* and *tool_call_id* narrow the
        claim to the call using it.

        Retained after :meth:`ProviderTerminal.exited` and across a host
        restart, as 1.0.0 requires of a terminal a tool result references --
        until its chat or session is disposed. Not listed in the root terminal
        catalogue: that is for interactive shells a client re-attaches to.
        """
        ...

    async def open_tool_chat(
        self,
        title: str,
        *,
        tool_call_id: str,
        chat: str | None = None,
        interactivity: str = "read-only",
    ) -> ProviderChat:
        """Open a worker chat for a tool call -- a subagent's own conversation.

        The chat's origin is `{kind: "tool", chat, toolCallId}` (the default
        chat unless *chat* names another), it is read-only unless
        *interactivity* says otherwise, and it moves with its parent. Run the
        worker's turns on it with :meth:`ProviderChat.run_turn`, and reference
        it from the spawning call's result with
        ``{"type": "subagent", "resource": chat.resource, "title": ...}`` or
        from a subagent's :class:`BackgroundWork`.
        """
        ...

    async def external_turn(
        self,
        text: str,
        run: Callable[[TurnSink], Awaitable[None]],
        *,
        chat: str | None = None,
    ) -> bool:
        """Start a turn that no client asked for, on the default chat or *chat*.

        For an agent that is also driven from somewhere else -- a message typed
        on another device, a background task reporting back into the chat
        that started it -- so the conversation here does not silently skip
        the turns that happened there. The host publishes `chat/turnStarted`
        carrying `text` as the user's message, then runs `run(sink)` exactly as
        it runs `send_user_message`: a client can cancel it, and it ends as a
        client's turn does. Returns once the turn has started, not when it
        ends; ``False`` if the chat already has a turn running.

        *chat* names one of the session's own chats (a client's `createChat`).
        ``False`` for one it does not own, and for a worker chat from
        :meth:`open_tool_chat`: those carry a parent agent's prompts, so a
        turn there runs through :meth:`ProviderChat.run_turn`, never as a
        user's message.
        """
        ...


@dataclass(frozen=True)
class Canvas:
    """A live canvas a chat exposes (`CanvasState`, 1.0.0, experimental).

    ``instance_id`` is stable and yours: publish again with the same one to
    update the canvas. ``url`` is its current absolute HTTP(S) source; leave it
    ``None`` while the source is unavailable -- the spec requires clearing it
    then. It is never persisted and is redacted from wire logs.

    On the wire it is `CanvasState.uri` (renamed from `url` in 1.1.0). The spec
    now allows any absolute URI there, which a client that cannot load it reads
    with `resourceRead`; this host does not serve those reads, so it keeps
    publishing HTTP(S) sources only.
    """

    instance_id: str
    extension_id: str
    canvas_id: str
    extension_name: str | None = None
    title: str | None = None
    status: str | None = None
    url: str | None = None

    def to_wire(self) -> dict[str, Any]:
        if self.url is not None and not self.url.startswith(("https://", "http://")):
            raise ValueError("a canvas url must be an absolute HTTP(S) URL")
        wire: dict[str, Any] = {
            "instanceId": self.instance_id,
            "extensionId": self.extension_id,
            "canvasId": self.canvas_id,
        }
        for key, value in (
            ("extensionName", self.extension_name),
            ("title", self.title),
            ("status", self.status),
            ("uri", self.url),
        ):
            if value is not None:
                wire[key] = value
        return wire


class ProviderChat(Protocol):
    """A worker chat from :meth:`SessionPublisher.open_tool_chat`."""

    @property
    def resource(self) -> str:
        """The chat's channel URI."""
        ...

    async def run_turn(
        self,
        text: str,
        run: Callable[[TurnSink], Awaitable[None]],
        *,
        on_end: Callable[[], object] | None = None,
    ) -> bool:
        """Start a turn on the chat, as `external_turn` does on the default chat.

        *text* is the worker's prompt, published with origin `agent`; *run*
        gets the turn's sink, and the turn ends when it returns. ``False`` if a
        turn is already running there or the chat is gone. Cancelling it -- a
        client stopping the worker -- cancels only *run*: the session's agent
        is not interrupted, so stop the worker yourself on `CancelledError`.

        This returns once the turn has started, not when it ends. *on_end* is
        called once when the turn is over, however it ends -- including a turn
        cancelled before *run* ever started, which *run* itself cannot see. An
        exception it raises is logged and swallowed.
        """
        ...


class ProviderTerminal(Protocol):
    """The writing end of a terminal from :meth:`SessionPublisher.open_terminal`."""

    @property
    def resource(self) -> str:
        """The terminal's channel URI."""
        ...

    async def write(self, data: str) -> None:
        """Append output. Plain text; ANSI escapes pass through to clients."""
        ...

    async def exited(self, exit_code: int | None = None) -> None:
        """The command ended. Further writes are ignored."""
        ...


@dataclass(frozen=True)
class BackgroundWork:
    """One entry of `ChatState.backgroundWork` (1.0.0): unfinished work that
    outlives the turn that started it.

    ``kind`` is ``"shell"`` or ``"subagent"``, and the set is non-exhaustive,
    so another string passes through for clients to render from the common
    fields. A shell needs ``command`` and may name the ``terminal`` carrying
    its output; a subagent needs ``chat``, the subagent's own chat. Whether a
    shell is attached to the agent's lifetime, and anything else
    provider-specific, goes in ``meta``.

    ``id`` is opaque to clients and unique within the chat across kinds --
    derive it from the runtime's own task id.
    """

    id: str
    kind: str
    label: str
    #: ISO 8601. Defaults to when the value was built.
    started_at: str = field(default_factory=now_iso)
    command: str | None = None
    terminal: str | None = None
    chat: str | None = None
    meta: Mapping[str, Any] | None = None

    def to_wire(self) -> dict[str, Any]:
        """The `BackgroundWork` union member. Raises on a missing required field.

        Raised rather than published: a shell without its command or a subagent
        without its chat is a schema violation every client would receive.
        """
        if self.kind == "shell" and self.command is None:
            raise ValueError("a shell's background work needs its command")
        if self.kind == "subagent" and self.chat is None:
            raise ValueError("a subagent's background work needs its chat")
        wire: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "startedAt": self.started_at,
        }
        for key, value in (
            ("command", self.command),
            ("terminal", self.terminal),
            ("chat", self.chat),
        ):
            if value is not None:
                wire[key] = value
        if self.meta is not None:
            wire["_meta"] = dict(self.meta)
        return wire


@dataclass(frozen=True)
class AuthChallenge:
    """An upstream service refused the agent, mid-tool-call.

    `reason` is the protocol's own vocabulary -- ``unauthorized`` when there is
    no token at all, ``insufficientScope`` when there is one and it does not
    reach far enough. `required_scopes` is authoritative for the next
    authorization request: clients "MUST NOT assume any subset/superset
    relationship" to what the resource advertises.
    """

    resource: Mapping[str, Any]
    reason: str = "unauthorized"
    required_scopes: Sequence[str] = ()
    oauth_client: Mapping[str, Any] | None = None
    #: The MCP server (`McpServerCustomization.id`) the paused tool call belongs
    #: to -- what `ToolCallAuthRequiredState.contributor.customizationId` says
    #: on the wire. Not part of the challenge's own wire form. A client may
    #: answer with `authenticate.target` naming it, and the host then wakes this
    #: call from that push alone; a challenge that names no server is woken only
    #: by an untargeted push.
    customization_id: str | None = None

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {"reason": self.reason, "resource": dict(self.resource)}
        if self.required_scopes:
            wire["requiredScopes"] = list(self.required_scopes)
        if self.oauth_client is not None:
            wire["oauthClient"] = dict(self.oauth_client)
        return wire


@runtime_checkable
class ManagesMcpServers(Protocol):
    """A provider that fronts MCP servers and can start and stop them.

    **The provider owns the runtime, not the host.** Spawning a process,
    speaking stdio or HTTP, `tools/list`, restart-on-crash -- all of that lives
    in the agent harness the host wraps, and upstream's own doctrine puts it
    there ("the agent host's job is to normalize whatever the harness
    exposes"). What the host owns is the *state*: publishing the server, its
    lifecycle, and routing a client's start/stop request to whoever can honour
    it.

    That split is why this library spawns nothing. A host-side MCP client would
    be process execution smuggled in behind a customization.
    """

    async def start_mcp_server(self, customization_id: str) -> None: ...

    async def stop_mcp_server(self, customization_id: str) -> None: ...


@runtime_checkable
class BackgroundsMcpServers(Protocol):
    """A provider that can stop holding messages back on a starting MCP server.

    A provider that waits for a server's tools before it processes the next
    message publishes ``{"kind": "starting", "blocking": True}`` through
    :meth:`SessionPublisher.mcp_server_changed` (1.0.0). A client may then
    dispatch `session/mcpServerBackgroundRequested`, and the host calls this.

    Return ``True`` once the startup no longer blocks -- the server keeps
    starting in the background and later reports `ready` as usual. Return
    ``False`` to refuse; the host then republishes ``blocking: True``, which is
    the spec's way for a host to stay authoritative over the optimistic
    reducer. A provider without this protocol is treated as refusing.

    Separate from :class:`ManagesMcpServers` so a provider written before 1.0.0
    still satisfies that protocol's runtime check.
    """

    async def background_mcp_server(self, customization_id: str) -> bool: ...


@runtime_checkable
class TransfersChats(Protocol):
    """A provider that can follow a chat moving to another session (`moveChat`).

    Implemented on the **provider**, not the session: either side's agent
    session may not be running (restored sessions resume lazily). The host asks
    before it commits a cross-session move, with every chat that moves -- the
    requested chat and the side and tool chats under it -- and the source and
    destination session URIs. Return ``False`` to refuse; the move then fails
    and nothing changes.

    A provider without this cannot have its chats moved between sessions, only
    reordered within one: a turn on a moved chat runs on the destination's
    agent, and only the provider knows whether that agent can carry the
    conversation on.
    """

    async def chats_transferred(
        self, chats: Sequence[str], source_session: str, destination_session: str
    ) -> bool: ...


@runtime_checkable
class HandlesCustomizations(Protocol):
    """An agent session that reacts to a client toggling a customization.

    The reducer already applies the client's `enablement` decisions in state,
    so a toggle is visible without this. What it cannot do is make the *agent*
    stop using a disabled skill -- only the provider can, and only if it is
    told. `enabled` is the effective value the host derives from those
    decisions: the most specific one, or `True` when there are none.
    """

    async def customization_toggled(self, customization_id: str, enabled: bool) -> None: ...


@runtime_checkable
class SteersTurns(Protocol):
    """An agent session that can take a message into a turn already running.

    A client "steers" by adding a steering message to a chat's pending list
    (`chat/pendingMessageSet` with kind `steering`) while a turn is active.
    Since 1.1.0 there can be several; the host offers them here one at a time,
    in the order they were typed. Returning ``True`` means the agent took this
    one and will answer it within the current turn, and the host then removes
    it -- only it -- from the chat and notes it in the transcript. ``False``
    (not mid-turn, not possible right now) leaves it and every later one
    pending, and the host runs it as the next turn once the chat is idle.

    *message_id* is the id of the pending entry the message came from, the
    client's own id for it, so an agent that reports delivery can name the
    message the client queued. ``None`` when the entry has no string id. The
    host passes it only to an implementation that takes the keyword, so one
    written without it keeps working.
    """

    async def steer(
        self, chat_uri: str, message: UserMessage, *, message_id: str | None = None
    ) -> bool: ...


def steer_takes_message_id(steer: Callable[..., Any]) -> bool:
    """Whether a provider's `steer` accepts the `message_id` keyword."""
    try:
        parameters = inspect.signature(steer).parameters
    except (TypeError, ValueError):
        return False
    return "message_id" in parameters or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()
    )


@runtime_checkable
class RetractsSteering(Protocol):
    """An agent session that can take back a steering message it was handed.

    The host removes a steering message from the chat's pending list once
    `SteersTurns.steer` takes it, so a client's later
    `chat/pendingMessageRemoved` for it would find nothing. For an agent
    session with this method the host keeps the id of every message it handed
    over while the turn runs and, when a client removes one, asks here first.
    ``True`` means the agent dropped the message and will not act on it: the
    removal succeeds. ``False`` (already used, unknown, the agent cannot) fails
    the removal as for any message already delivered.
    """

    async def unsteer(self, chat_uri: str, message_id: str) -> bool: ...


@runtime_checkable
class GatesSteering(Protocol):
    """An agent session that can refuse a client's steering message up front.

    Asked synchronously when a client sets a steering message
    (`chat/pendingMessageSet` kind `steering`), on any chat. A string rejects
    the action with that `rejectionReason`, so the client reverts its optimistic
    entry and shows why; ``None`` lets the host's own rules decide. For a
    worker chat that is the only way to say "not this one, not now".
    """

    def steering_rejection(self, chat_uri: str) -> str | None: ...


@runtime_checkable
class ObservesSessionState(Protocol):
    """A publisher that can show the session channel's current state."""

    def session_state(self) -> Mapping[str, Any]:
        """The session channel's current reduced state, read-only; poll it, never mutate it."""
        ...


@runtime_checkable
class ObservesChatState(Protocol):
    """A publisher that can show one of the session's chats as it currently is."""

    def chat_state(self, chat: str | None = None) -> Mapping[str, Any]:
        """The chat's current reduced state, read-only; ``{}`` for a chat the session does not own.

        *chat* defaults to the session's default chat. The state is what the session store
        persists, so after a restart it holds the turns the last process recorded -- including
        each turn's ``message`` as the client sent it, which is how a provider that is handed
        only a turn id (`ResumesTurns.resume_turn`) can read what the turn asked for.
        """
        ...


@runtime_checkable
class PublishesChatActivity(Protocol):
    """A publisher that can set a chat's activity, with a ``_meta`` riding on the action."""

    async def chat_activity_changed(
        self, chat: str, activity: str | None, *, meta: Mapping[str, Any] | None = None
    ) -> None:
        """Publish ``chat/activityChanged`` on one of the session's chats.

        ``meta`` rides as the action's ``_meta`` (a namespaced extension a stock client ignores);
        a chat the session does not own is ignored.
        """
        ...


@runtime_checkable
class ReopensToolChats(Protocol):
    """A publisher that can hand back a worker chat opened earlier."""

    def worker_chat(self, resource: str) -> ProviderChat | None:
        """A worker chat this session opened with `open_tool_chat`, also after a restart.

        ``None`` for any other chat.
        """
        ...


@runtime_checkable
class ArchivesSessions(Protocol):
    """An agent session that follows a client archiving or unarchiving it.

    `session/isArchivedChanged` is a flag in state: the session stays, filed
    away. For most agents that is all it is. One whose session also lives
    somewhere else (Claude Code's on claude.ai) can file it away there too,
    and let go of what it keeps running for it; unarchiving brings it back.
    Called after the reducer has applied the change, then the session is
    saved, so `resume_state_of` can record it. Raising is logged; it does not
    undo the change.
    """

    async def archived_changed(self, is_archived: bool) -> None: ...


@runtime_checkable
class FollowsWorkingDirectories(Protocol):
    """An agent session that follows its folders changing mid-session.

    `session/workingDirectorySet`, `...Removed` and `...Replaced` are
    client-dispatchable once the agent advertises
    `multipleWorkingDirectories`, and between them they decide what the agent
    may touch. The context's `working_directories` is only the set at
    creation; without this a folder added to a running session reached state
    and every client, and never the agent. Called after the reducer has
    applied the change (and the host's capability and policy checks have
    passed), with the whole set as it now stands, then the session is saved.
    Raising is logged; it does not undo the change.
    """

    async def working_directories_changed(self, directories: Sequence[str]) -> None: ...


@runtime_checkable
class FollowsChatWorkingDirectories(Protocol):
    """An agent session that follows ONE chat's folders changing.

    `chat/workingDirectorySet` and `chat/workingDirectoryRemoved` narrow or
    widen a chat's subset of the session's folders (1.0.0); the host has
    already refused a directory the session does not have ("a host MUST
    reject a directory that is not") and an agent without
    `multipleWorkingDirectories`. Called after the reducer has applied the
    change, with the chat's whole subset as it now stands, then the session is
    saved. Also called when the host prunes a subset because the SESSION lost
    a directory in it -- a subset entry "MUST be present in the owning
    session's `workingDirectories`" -- and, for a replaced session directory,
    carries the replacement in its place.

    A chat with no subset follows the session's set, which arrives through
    :class:`FollowsWorkingDirectories`, not here. Raising is logged; it does
    not undo the change.
    """

    async def chat_working_directories_changed(
        self, chat_uri: str, directories: Sequence[str]
    ) -> None: ...


@runtime_checkable
class HostsChats(Protocol):
    """An agent session that runs a separate conversation per chat.

    A session has ONE agent session, and every chat's turns reach it through
    `send_user_message` -- whose `UserMessage.chat_uri` says which chat. That
    is enough for an agent that keeps one conversation; one that keeps a
    conversation per chat also has to know when a chat starts and stops
    existing, which is this. The default chat is never announced: it is
    `AgentSessionContext.chat_uri`, and it lives as long as the session.

    When the host calls it:

    * ``chat_opened`` -- during `createChat`, before anything is created: raise
      and the command fails (an `AhpError` keeps its code; anything else is
      `InternalError`) with no channel registered and nothing published. Then
      for every chat that already exists when this agent session comes up:
      after `resume_session` on a restored session, and after
      `create_session` for chats a client created while bring-up was still
      running -- both with ``restored=True``. And for each chat that arrives
      by a cross-session `moveChat` (``moved_from`` set), after the move has
      committed. Worker chats you open yourself (`open_tool_chat`) are not
      announced when you open them -- you already hold them -- but are
      included when an agent session comes up.
    * ``chat_closed`` -- after `disposeChat` has cancelled the chat's turn and
      before its channel is dropped, and on the SOURCE session's agent for
      each chat a `moveChat` takes away. Not at session disposal: `disposed`
      and `aclose` end every chat at once.

    Raising anywhere but `createChat` is logged and changes nothing. A
    provider still advertises `AgentCapabilities.multipleChats` itself; the
    host refuses `createChat` without it whatever this protocol says.
    """

    async def chat_opened(self, context: ChatContext) -> None: ...

    async def chat_closed(self, chat_uri: str) -> None: ...


@runtime_checkable
class CancelsChats(Protocol):
    """An agent session that can stop ONE chat's turn.

    `AgentSession.cancel` is session-scoped, so the host sends it only when
    nothing else in the session is still running -- a provider that treats it
    as "stop everything" would otherwise truncate an innocent chat's answer
    because a different chat was cancelled. With this, the host calls
    ``cancel_chat`` instead whenever a chat had a turn running to cancel (a
    client stopping it, `chat/truncated`, `disposeChat`), whatever else is
    running, and never `cancel`. The turn's task is cancelled as well, as
    always. Not called for worker chats
    you opened yourself: your `run_turn` callback gets the `CancelledError`.
    """

    async def cancel_chat(self, chat_uri: str, reason: str | None = None) -> None: ...


@runtime_checkable
class FinishesCancelledTurns(Protocol):
    """An agent session whose agent answers a stop itself, after its in-flight work.

    Some agents take a stop as a request: they finish or abort what is running,
    keep reporting it, and then end the turn as cancelled. AHP has no
    "stopping" turn state, and a client's `chat/turnCancelled` ends the turn the
    moment it is applied, so what the agent still reports would land on a turn
    every client has already closed.

    With this, the host asks :meth:`request_stop` first, when a client cancels a
    running turn. ``True`` means the agent has been asked to stop and the
    session keeps the turn running until the agent has answered (or it gives up
    waiting): the host then rejects the client's `chat/turnCancelled` (its
    `rejectionReason` says the turn is stopping), shows "Stopping" as the
    session's activity, keeps relaying updates, and ends the turn with
    `chat/turnCancelled` once `send_user_message` returns. A second cancel of
    the same turn while it is stopping stops it at once, as for any other agent.
    ``False`` means nothing was done and the host stops the turn as usual. The
    session must bound its wait.
    """

    async def request_stop(self, chat_uri: str, reason: str | None = None) -> bool: ...


@runtime_checkable
class ResumesTurns(Protocol):
    """An agent session that can pick up a turn that failed.

    With this, `TurnSink.turn_failed(..., resumable=True)` publishes an error
    part marked `resumable`, and a client may answer it with
    `chat/turnResume`. The host accepts that only when the spec's
    preconditions hold -- the turn is the chat's latest, its state is
    `error`, its final part is a resumable error -- and then calls
    ``resume_turn`` with the same turn id and a fresh sink, on the reopened
    turn: what you add appears after the error. It ends like any turn --
    return to complete it, raise or `turn_failed` to fail it again,
    cancellation to cancel it.

    Without this protocol `resumable=True` is ignored (logged), so a client is
    never offered a resume nothing would answer.
    """

    async def resume_turn(self, chat_uri: str, turn_id: str, sink: TurnSink) -> None: ...


#: Handed to an :class:`UpdatesAgentInfo` provider. Awaiting it makes the host
#: re-read every provider's `agent` and publish `root/agentsChanged` if the
#: published list differs; it returns whether it published.
AgentInfoChanged = Callable[[], Awaitable[bool]]


@runtime_checkable
class UpdatesAgentInfo(Protocol):
    """A provider whose `AgentInfo` can change after the host started.

    The host reads `provider.agent` when it builds the root channel; an agent
    that learns its models late -- start-up model discovery that failed and
    retried, models reported per session -- could otherwise never update the
    picker. The host calls ``attach_agent_updates`` once, when the root
    channel is first built, with a notifier: change what `agent` returns,
    then await the notifier. It must not block.

    The provider id must not change: it keys every session the agent serves,
    so a notifier call that finds a different id publishes nothing.
    """

    async def attach_agent_updates(self, changed: AgentInfoChanged) -> None: ...


@runtime_checkable
class ProvidesOperations(Protocol):
    """A provider that declares the changeset operations it answers.

    The host registers each one when it is built, once, so a provider served
    by any host (`ahp-node` included) has its operations; the embedder no
    longer has to call `Host.register_operation` for them. An operation id
    declared by two providers is a `ValueError` at `Host(...)`, and so is
    `register_operation` of an id a provider declared, rather than a silent
    overwrite.
    """

    def changeset_operations(self) -> Mapping[str, OperationHandler]: ...


@runtime_checkable
class ResumesOnRestore(Protocol):
    """A provider that says which restored sessions need their agent at once.

    Restored sessions get their agent lazily, on the first turn. A provider
    says here which ones need it now (state it must republish), from the
    resume state it persisted. Raising is logged and counts as ``False``.
    """

    def resume_on_restore(self, resume_state: Mapping[str, Any]) -> bool: ...


@runtime_checkable
class FollowsActiveClients(Protocol):
    """An agent session that follows which clients can run tools for it.

    The context's `active_client_id` and `client_tools` are only the creator,
    at creation: a restored session has neither, and a client that reconnects,
    joins later or republishes its tools ("re-dispatch with the full, updated
    entry") never reached the agent. An adapter that offered the creator's
    tools for the life of the session would ask a departed client to run them
    and fail every call.

    Called with the whole `SessionState.activeClients` list as it now stands
    (each entry a `SessionActiveClient`: `clientId`, `tools`, ...) after
    `session/activeClientSet`, `session/activeClientRemoved`, a client
    disconnecting, and a restored session getting its agent back. Raising is
    logged; it does not undo the change.
    """

    async def active_clients_changed(self, clients: Sequence[Mapping[str, Any]]) -> None: ...


@runtime_checkable
class ReadsClientPlugins(Protocol):
    """A `SessionPublisher` that reads plugins published into its session.

    Two kinds: a client's (`SessionState.activeClients[].customizations`), read
    from that client with server->client `resourceList` / `resourceRead`, and
    an automation run's captured copy (`plugin_copies`), read from the host.
    Only plugins published into *this* session can be read; any other URI
    raises `AhpError` -32008.

    Never call these from inside `FollowsActiveClients.active_clients_changed`
    itself: that runs in the publishing client's notification handler, and a
    read back to the same client would deadlock. Schedule a task.
    """

    def session_plugins(self) -> Sequence[Mapping[str, Any]]: ...

    async def list_plugin_resource(self, uri: str) -> Sequence[Mapping[str, Any]]: ...

    async def read_plugin_resource(self, uri: str) -> bytes: ...


class NoRelayClientError(LookupError):
    """`RelaysToClients.relay_to_client` found no client that may answer the request."""


class ClientRelayError(Exception):
    """The client answered a relayed request with a JSON-RPC error, or never answered.

    *code* and *message* are the client's own for an error response; a timeout or a
    dropped connection is `-32603` with a message saying which.
    """

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data


@runtime_checkable
class RelaysToClients(Protocol):
    """A `SessionPublisher` that forwards an agent's own request to a client of the session.

    The ahp-py client extension relay (`ahp_protocol.ext.client_ext`): for an agent
    that sends its client a request no host handler answers. The host sends it to
    one client that advertised a prefix of *method* at initialize, as the
    server->client request `ahp-py/clientExtension` with
    ``{channel, session, method, params}``, and returns that client's result.

    The client is chosen among those subscribed to the session that the policy lets
    dispatch to it and that are the session's active client or a client of its owner (a
    `view` grantee is never asked; a `drive` grantee only as the active client), preferring
    the active client, then the owner's that connected last. With none, `NoRelayClientError`;
    a client's error, a timeout (`core.client_ext.RELAY_TIMEOUT` seconds) or its connection
    dropping is `ClientRelayError`. Never call it from inside `FollowsActiveClients`
    callbacks (see `ReadsClientPlugins`).
    """

    async def relay_to_client(self, method: str, params: Mapping[str, Any]) -> Any: ...


@runtime_checkable
class DisposesSessions(Protocol):
    """An agent session that should know it is being deleted, not just closed.

    `aclose` runs both when a session is disposed and when the host shuts
    down, and a provider cannot tell which. That matters for an agent whose
    session also exists somewhere else (Claude Code's on claude.ai): a
    shutdown should leave it there to come back to, a deletion should end it.
    Called before `aclose` when the session is disposed (`disposeSession`, or
    `Host.close_session`), never at shutdown. Raising is logged; `aclose`
    still runs.
    """

    async def disposed(self) -> None: ...


@runtime_checkable
class SessionDirectory(Protocol):
    """A provider's own view of the host's session list.

    For an agent whose conversations are started somewhere else and should be
    listed here too (Claude Code sessions on claude.ai): it opens one when it
    appears there and closes it when it ends there. Every call is scoped to
    the provider that was given the directory.
    """

    async def open(
        self,
        uri: str,
        *,
        title: str,
        resume_state: Mapping[str, Any],
        working_directories: Sequence[str] = (),
    ) -> bool:
        """`Host.open_session` for this provider: the agent comes from
        `resume_session` with *resume_state*. ``False`` if it was already
        listed (its agent is then made sure to be running)."""
        ...

    async def close(self, uri: str) -> bool:
        """`Host.close_session`: dispose it, as a client deleting it would."""
        ...

    def uris(self) -> Sequence[str]:
        """This provider's sessions, including restored ones not yet running."""
        ...


@runtime_checkable
class OpensSessions(Protocol):
    """A provider that lists sessions of its own accord.

    Given its `SessionDirectory` once, after the host has restored what it
    saved - so `uris()` already includes sessions from the last run. The
    provider typically starts watching wherever its sessions live and returns;
    it must not block serving.
    """

    async def attach_directory(self, directory: SessionDirectory) -> None: ...


@runtime_checkable
class ReconfiguresSessions(Protocol):
    """An agent session that follows its config changing after creation.

    A client may change a property the provider marked ``sessionMutable``
    (`session/configChanged`); the host validates it, the reducer applies it to
    state, and then this is called with the properties that changed. Without
    it the state would say one thing and the agent do another, so a provider
    should only mark a property ``sessionMutable`` if it implements this.

    Raising is reported and logged; it does not undo the state change, so a
    provider should apply the safer half of a change first (e.g. tighten a
    permission gate before loosening anything).
    """

    async def config_changed(self, values: Mapping[str, Any]) -> None: ...


@runtime_checkable
class ReconfiguresChats(Protocol):
    """An agent session that follows each chat's own config values (1.1.0).

    A property the provider marks ``chatMutable`` in its session config schema
    may be set for a single chat (`chat/configChanged`) -- upstream's case is
    tool auto-approval, so approving in one chat stops changing every chat.

    **A chat's config does not inherit from its session** (upstream `c301d494`).
    ``ChatConfigState.values`` holds the chat's own value for each ``chatMutable``
    property; a key it leaves out takes the property's schema ``default``, never
    the session's value; and the values change only through `chat/configChanged`
    on that chat. The host sets them when it creates a chat (a new chat starts
    from the session's value at that moment, a fork or side chat from its
    source's), and on restore it materialises them once for chats saved under
    the old overlay rule, so no existing chat's behaviour changes.

    So this is called with the chat's **complete** values -- for every chat that
    has a config when the agent attaches (an empty mapping means "all defaults",
    not "follow the session"), for each new chat, and after every change to it.
    A later `ReconfiguresSessions.config_changed` of a ``chatMutable`` key is the
    session's own value and must not move any chat this was called for.

    Without it the state would say one thing and the agent do another, so a
    provider should only mark a property ``chatMutable`` if it implements this.
    Raising is reported and logged; it does not undo the state change.
    """

    async def chat_config_changed(self, chat: str, values: Mapping[str, Any]) -> None: ...


@runtime_checkable
class TruncatesHistory(Protocol):
    """An agent session that can forget part of its own conversation.

    The reducer drops the turns from the state every client can see, so
    edit-and-resend *looks* right without this. What it cannot do is make the
    agent forget them -- and an agent that still remembers a transcript the user
    was shown being rewound is the most dangerous of these gaps, because the
    user was told something untrue and will act on it.

    A provider that cannot truncate should not implement this. The host then
    leaves the state alone rather than pretending: see
    `guide/writing-a-provider.md`.
    """

    async def history_truncated(self, chat: str, turn_id: str | None) -> None:
        """Forget everything after *turn_id*, or everything if it is None."""
        ...


@runtime_checkable
class TurnSink(Protocol):
    """What a provider may report while a turn runs.

    Deliberately *not* AHP actions. The host owns ordering -- including the rule
    that a `chat/responsePart` must precede any `chat/delta` for it, which is
    pinned by conformance fixture 161 and is the easiest thing for an adapter
    author to get wrong.
    """

    async def text_delta(self, text: str) -> None: ...

    async def reasoning_delta(self, text: str) -> None: ...

    async def tool_call_started(
        self,
        call_id: str,
        name: str,
        tool_input: Any = None,
        *,
        display_name: str | None = None,
        intention: str | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        """Announce a call. *display_name* is what the user sees; it defaults
        to *name* because the wire field is required and a blank row is worse
        than a technical one.

        *tool_input* is held rather than published here: `chat/toolCallStart`
        declares no input field, so the host carries it on the
        `chat/toolCallReady` that ends the streaming phase, which is where the
        protocol puts the final input.

        *meta* is the protocol's `_meta`, where the well-known keys live -- in
        particular `ptyTerminal: {"input": ..., "output": ...}`, which is what
        makes a client render a shell command as a terminal rather than a row.
        """
        ...

    async def tool_call_delta(
        self,
        call_id: str,
        content: str | None = None,
        *,
        invocation_message: str | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        """Stream a call's parameters, or update the line under its name.

        Optional, and only interesting for a call that takes long enough to
        watch. Without it such a call is one static row and then everything at
        once.

        Call it whenever you like: the host publishes whichever action the
        call's current state accepts, because `chat/toolCallDelta` reaches a
        call that is still `streaming` and nothing else. *content* is
        parameters, so it only means anything before the call is ready;
        *invocation_message* is progress, and keeps working afterwards.
        """
        ...

    async def tool_call_output(
        self,
        call_id: str,
        content: Sequence[Mapping[str, Any]],
        *,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        """Show what a still-running call has produced so far.

        REPLACES the running call's content each time rather than appending, so
        pass everything so far. Optional, like `tool_call_delta`.

        A call that produces output is running, so the host moves it there for
        you if it has not moved already -- the state this content attaches to
        exists only from `running` onwards.
        """
        ...

    async def usage(
        self,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        model: str | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        """Report the turn's token usage.

        The client's rule is "no usage, no gauge" -- it renders nothing rather
        than a zero -- so a provider that never calls this has a context gauge
        its users cannot see at all.
        """
        ...

    async def tool_call_completed(
        self,
        call_id: str,
        result: Any = None,
        *,
        success: bool = True,
        past_tense_message: str | None = None,
        result_metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Finish a call. `success` and `pastTenseMessage` are REQUIRED by the
        protocol, so they are keyword arguments with defaults rather than
        something an adapter can forget.

        *result* is a `ToolCallResult` mapping (``{"content": [...], ...}``),
        or just the content list, which the host wraps.

        *result_metadata* (1.1.0) becomes `ToolCallResult.resultMetadata`, only when
        given: it mirrors the `_meta` of an MCP `CallToolResult`, for a host rebuilding
        an MCP App's result from state. It is not `_meta` on the call (that is the
        provider's own) and it is carried through result confirmation next to
        `structuredContent`."""
        ...

    async def file_edit(self, change: FileChange) -> Mapping[str, Any]:
        """A `fileEdit` tool-result content item for *change*, ready to place.

        Stores the before/after bytes in the session's content store -- the
        one changesets use, served by `resourceRead` to whoever may see the
        session -- and returns ``{"type": "fileEdit", "before": ..., "after":
        ..., "diff": {"added", "removed"}}`` with `ContentRef`s to them. Put it
        in `tool_call_completed`'s ``content`` (or `tool_call_output`'s) so a
        client renders the edit as a diff. Publishes nothing itself.

        The store is a bounded cache, not an archive: the oldest content is
        evicted past its budget, and it does not survive a host restart, so a
        diff from long ago may no longer open.
        """
        ...

    async def content_part(self, data: bytes, *, content_type: str) -> Mapping[str, Any]:
        """Show *data* in the transcript: an image the agent sends, say.

        Stores the bytes in the session's content store (as `file_edit` does)
        and publishes a `contentRef` response part naming them, which a client
        fetches with `resourceRead` and renders by its `contentType` (an
        `image/*` inline). Returns the part. It ends the current text segment,
        so what the agent says next starts below it.

        Raises `ValueError` for content over the store's per-item limit, which
        would otherwise be truncated -- half an image is no image. The store is
        a bounded cache that does not survive a host restart, so content shown
        long ago may no longer open. For content that already exists as a file
        a client can read, `content_ref` lasts as long as the file instead.
        """
        ...

    async def content_ref(
        self,
        uri: str,
        *,
        content_type: str,
        size_hint: int | None = None,
        nonce: str | None = None,
    ) -> Mapping[str, Any]:
        """Show content that already exists at *uri*: a file the agent made, say.

        Publishes a `contentRef` response part naming *uri* as it is; nothing
        is copied into the content store, so the part lasts as long as what it
        names and costs the session state nothing. A client fetches it with
        `resourceRead`, so *uri* must be one this host serves to whoever may
        see the session -- a file under one of its folders -- or the client
        shows the ref without its content. *nonce* tells a client that caches
        by URI that the content changed while the URI did not (a file written
        again under the same name). Returns the part, and ends the current text
        segment as `content_part` does.
        """
        ...

    async def system_notification(
        self, text: str, *, markdown: bool = False, meta: Mapping[str, Any] | None = None
    ) -> None:
        """Put a note from the agent harness in the transcript.

        A `systemNotification` response part: something both the agent and the
        user should see -- the conversation was compacted, a message was sent
        from another device, a background task finished. *markdown* renders
        the text as Markdown; *meta* is the part's `_meta`, where a
        machine-readable descriptor lets clients categorise it ("clients ...
        MUST render coherently from `content` alone"). It ends the current
        text segment, so what the agent says next starts below it.
        """
        ...

    async def turn_failed(
        self,
        message: str,
        error_type: str = "agent.turn",
        duration_ms: int = 0,
        *,
        resumable: bool = False,
    ) -> None:
        """End the turn in error. `errorType` is REQUIRED by the protocol.

        Omitting it rendered every failure as `Error: (undefined) <message>`.
        Any non-empty string renders -- the schema declares `errorType: string`
        with no enum -- so the default matches the reference host's dotted
        vocabulary rather than inventing one.

        *resumable* marks the error part `resumable`, inviting a client to
        send `chat/turnResume`. Honoured only for an agent session that is
        :class:`ResumesTurns`; otherwise it is dropped, since nothing would
        answer the resume.
        """
        ...

    async def request_input(self, request: InputRequest) -> InputOutcome:
        """Ask a human, and **wait**. See ADR 0005.

        The only method here that suspends. The answer arrives on whichever
        connection the user happened to use -- not the one that started the turn
        -- so it cannot be a return value from anything the caller controls.

        Raises ``asyncio.CancelledError`` if the turn ends first, which is the
        same way ordinary turn cancellation reaches a provider. An adapter that
        already handles cancellation needs no new code for this.

        A provider that awaits input nobody is watching will block its own turn
        until it is cancelled. That is a real failure mode; it is bounded by the
        turn, and `session/inputNeeded` makes it visible while it happens.
        """
        ...

    async def confirm_tool_call(self, call: ToolConfirmation) -> ToolConfirmationOutcome:
        """Ask before running a tool, and wait. Suspends; see ADR 0005.

        **Use the returned `tool_input`, not the one you proposed.** A client
        may edit the parameters before approving when `editable` is set, and
        running the original would execute something nobody agreed to.
        """
        ...

    async def tool_call_confirmed(
        self, call_id: str, *, approved: bool, reason_message: str | None = None
    ) -> None:
        """Report that a confirmation was answered outside this host.

        For an agent that is also driven from somewhere else: it asked both
        places, the other one answered, and it cancelled its own
        `confirm_tool_call`. This withdraws the prompt from every client and
        records the answer. A no-op if a client here answered first.
        """
        ...

    async def request_authentication(self, call_id: str, challenge: AuthChallenge) -> None:
        """Pause a running tool call until a client pushes a credential. Suspends.

        The 0.6.0 step-up flow: the agent got partway through a tool call, the
        upstream service said "not with that token", and the turn stays open
        while a human goes and gets one. Same primitive as everything else that
        waits (ADR 0005), so a cancelled turn frees it.

        Returns when the token has arrived and been recorded. The provider then
        retries whatever it was doing -- the host does not retry on its behalf,
        because only the provider knows what the call was.
        """
        ...

    async def run_client_tool(self, call: ClientToolCall) -> ToolResult:
        """Have a *client* execute one of its own tools, and wait. Suspends.

        `call.client_id` must name a client in the session's `activeClients`;
        the host refuses otherwise rather than parking a request no one will
        ever answer.
        """
        ...


@runtime_checkable
class ReportsAgentMeta(Protocol):
    """Optional on a :class:`TurnSink`: carry an agent's own `_meta` and updates to clients.

    The host's own sink implements it; a wrapper that rewrites what a provider reports (masking,
    redaction) does not unless it also screens these, so a provider checks
    ``isinstance(sink, ReportsAgentMeta)`` and, when it is not, reports nothing extra. None of it
    changes state a client reads back from a snapshot: *meta* rides on the action that carries
    the text or the call, and an update is the ahp-py ``ahp-py/chat/agentUpdate`` action, sent
    only to clients that opted in (`ahp_protocol.ext.agent_update`).

    **What the agent says here reaches every subscriber of the chat**: a client may render
    well-known `_meta` keys, so a provider passes an agent's `_meta` on only when its embedder
    opted in and can screen it.
    """

    async def text_delta(self, text: str, *, meta: Mapping[str, Any] | None = None) -> None:
        """`TurnSink.text_delta`, with *meta* as the `chat/delta` action's `_meta`."""
        ...

    async def reasoning_delta(self, text: str, *, meta: Mapping[str, Any] | None = None) -> None:
        """`TurnSink.reasoning_delta`, with *meta* as the `chat/reasoning` action's `_meta`."""
        ...

    async def tool_call_completed(
        self,
        call_id: str,
        result: Any = None,
        *,
        success: bool = True,
        past_tense_message: str | None = None,
        result_metadata: Mapping[str, Any] | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        """`TurnSink.tool_call_completed`, with *meta* as the call's `_meta`."""
        ...

    async def agent_update(self, update: Mapping[str, Any]) -> None:
        """Forward *update*, the agent's own update object, to the chat's subscribers."""
        ...

    def turn_result_meta(self, meta: Mapping[str, Any]) -> None:
        """Add *meta* to the `chat/turnComplete` action's `_meta`; a later call wins a clash."""
        ...


@runtime_checkable
class IdentifiesTurn(Protocol):
    """A sink that says which turn it publishes into.

    The host's sink always does. A separate protocol rather than a member of
    :class:`TurnSink`, so a provider's test fake that predates it still is a
    `TurnSink`: test ``isinstance(sink, IdentifiesTurn)`` and read the id.
    """

    @property
    def turn_id(self) -> str:
        """The turn's id -- `Turn.id` in the chat's state, `turnId` on its actions."""
        ...


@runtime_checkable
class ResolvesInput(Protocol):
    """A sink that can withdraw an input request answered somewhere else.

    The `request_input` twin of `TurnSink.tool_call_confirmed`: an agent driven
    from two places asks both, and when the other one answers first it stops
    waiting on its own `request_input` -- but every client here kept showing
    the question, and the session stayed `InputNeeded`, until the turn ended.
    The host's sink implements it; a separate protocol so a fake `TurnSink`
    need not (test ``isinstance(sink, ResolvesInput)``).
    """

    async def input_resolved(
        self,
        key: str,
        *,
        response: str = "accept",
        answers: Mapping[str, Any] | None = None,
    ) -> bool:
        """Record that the request opened with ``InputRequest(key=key)`` was answered.

        *response* is ``"accept"``, ``"decline"`` or ``"cancel"``; *answers*
        are by question id in the wire `ChatInputAnswer` shape (``{"state":
        "submitted", "value": {...}}``), the same shape `InputOutcome.answers`
        hands you. The host publishes `chat/inputCompleted` for it -- so the
        transcript shows how it was answered and no client can answer it
        again -- withdraws its `session/inputNeeded` entry, and, if your
        `request_input` is still waiting, returns this outcome from it.
        Returns ``False`` (publishing nothing) when there is no such open
        request: a client here answered first, or the turn ended.
        """
        ...


@runtime_checkable
class AgentSession(Protocol):
    """One live conversation with an agent runtime."""

    async def send_user_message(self, message: UserMessage, sink: TurnSink) -> None:
        """Run one turn, reporting progress through *sink*.

        Cancellation is two-level: the host cancels the asyncio task for a
        cooperative unwind, and calls :meth:`cancel` for anything the runtime
        needs told explicitly.
        """
        ...

    async def cancel(self, reason: str | None = None) -> None: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True)
class SessionDescription:
    """What a provider contributes to a session's own state, beyond its turns.

    These are session *state*, not turn events, so they do not go through the
    :class:`TurnSink` -- the host publishes them as `session/*` actions during
    bring-up and whenever the provider reports a change.

    `customizations` is the two-level tree the protocol defines: the top level
    holds only `plugin`, `directory` and `mcpServer` entries, and agents,
    skills, prompts, rules and hooks are **children** of a container.
    `server_tools` is a separate field (`SessionState.serverTools`), not a
    customization.
    """

    customizations: Sequence[Mapping[str, Any]] = ()
    server_tools: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class ConfigRequest:
    """What a client has chosen so far, while it is still setting a session up.

    Sent repeatedly as the user changes things -- pick a directory, toggle a
    property -- and each answer is the **full** current property set, not a
    delta, contextual to what has been chosen.
    """

    provider: str | None = None
    working_directory: str | None = None
    values: Mapping[str, Any] = field(default_factory=dict)
    #: Set only for a completion query: the property whose values are wanted,
    #: and what the user has typed so far.
    property: str | None = None
    query: str = ""


@dataclass(frozen=True)
class ConfigResolution:
    """The properties a session can be created with, given the current context.

    `properties` is `SessionConfigSchema.properties`. `values` is echoed back to
    the client with any server-resolved defaults applied, and is what the client
    then passes to `createSession`.
    """

    properties: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    values: Mapping[str, Any] = field(default_factory=dict)
    required: Sequence[str] = ()


@dataclass(frozen=True)
class ConfigValue:
    """One option for a property whose schema set ``enumDynamic``."""

    value: str
    label: str
    description: str | None = None


@dataclass(frozen=True)
class CompletionRequest:
    """What the user has typed, and where the cursor is.

    ``offset`` is in **UTF-16 code units**, which is the protocol's unit and not
    Python's. For anything outside the BMP -- an emoji, most CJK extension
    characters -- a Python string index is a different number, and slicing by
    the wrong one silently completes against the wrong prefix.
    :func:`text_before_cursor` does the conversion.
    """

    kind: str
    chat: str
    text: str
    offset: int

    def text_before_cursor(self) -> str:
        """The prefix the user has typed, converting the offset correctly."""
        encoded = self.text.encode("utf-16-le")
        return encoded[: max(0, self.offset) * 2].decode("utf-16-le", errors="ignore")


@dataclass(frozen=True)
class CompletionItem:
    """One suggestion. `range` is a half-open interval in the CURRENT input."""

    insert_text: str
    #: REQUIRED by the spec, not optional: "Associate the item's `attachment`
    #: with the resulting Message" is the whole point of a completion. An item
    #: without one inserts text that references nothing.
    attachment: Mapping[str, Any]
    range_start: int | None = None
    range_end: int | None = None

    def to_wire(self) -> dict[str, Any]:
        # `label` and `detail` used to be emitted here. They are NOT spec
        # fields on CompletionItem (channels-session/commands.ts:266-297) and
        # no client reads them -- the display name comes from
        # `attachment.label`, which the spec makes required on every
        # attachment (channels-chat/state.ts:679-684). Sending our own two
        # produced items that rendered blank.
        wire: dict[str, Any] = {
            "insertText": self.insert_text,
            "attachment": dict(self.attachment),
        }
        for key, value in (("rangeStart", self.range_start), ("rangeEnd", self.range_end)):
            if value is not None:
                wire[key] = value
        return wire


@runtime_checkable
class Completes(Protocol):
    """A provider that suggests attachments as the user types.

    Optional and feature-detected. A provider without it gets an empty list,
    which is what "nothing to suggest" looks like -- a refusal would make an
    empty picker indistinguishable from a broken host.
    """

    async def complete(self, request: CompletionRequest) -> Sequence[CompletionItem]: ...


@runtime_checkable
class DeclaresCompletionTriggers(Protocol):
    """A :class:`Completes` provider that names the characters opening its picker.

    `InitializeResult.completionTriggerCharacters` -- "characters that, when
    typed in a Message input, SHOULD cause the client to issue a `completions`
    request" -- is the only thing that makes a client ever call `complete`:
    it asks for no other character. It used to be settable only as
    `Host(completion_trigger_characters=...)`, so a provider could not say
    that its slash commands start with ``/``, and a host built without the
    argument (`ahp-node`) never reached any provider's completions.

    A plain attribute or a property. Read at every `initialize`, so a
    provider may decide late -- but clients cache it when they register, so
    a change reaches a client only when it reconnects from scratch.

    The merge rule: an explicit `Host(completion_trigger_characters=...)`
    wins outright, ``()`` included (advertise none). Without one, the host
    advertises the union of every `Completes` provider's declaration, in
    provider order, each character once. A provider that declares but is
    not `Completes` contributes nothing -- a trigger is a promise to answer.
    Separate from `Completes` so a provider written before this still
    satisfies that protocol's runtime check.
    """

    @property
    def completion_trigger_characters(self) -> Sequence[str]: ...


@runtime_checkable
class ConfiguresSessions(Protocol):
    """A provider that a session can be configured *before* it exists.

    Optional, and feature-detected with ``isinstance`` like the other extension
    points. A provider without it gets an empty schema, which is the honest
    answer for an agent with nothing to configure -- not a refusal, because a
    client cannot tell "no configuration" from "broken host" if it gets one.
    """

    async def resolve_config(self, request: ConfigRequest) -> ConfigResolution: ...

    async def complete_config(self, request: ConfigRequest) -> Sequence[ConfigValue]:
        """Values for a property whose schema set ``enumDynamic``.

        Only reached for such a property, so a provider that declares none never
        needs to implement it meaningfully.
        """
        ...


@runtime_checkable
class DescribesSession(Protocol):
    """An agent session that contributes customizations or tools.

    Optional, and feature-detected with ``isinstance`` rather than a capability
    flag -- the same shape as :class:`ResumableAgentProvider`.
    """

    async def describe(self) -> SessionDescription: ...


@runtime_checkable
class AgentProvider(Protocol):
    """One host, one provider. A decision, not an omission.

    `RootState.agents` is plural and this host publishes a single entry. That is
    deliberate: nothing else in the protocol is keyed by agent. `createSession.provider`
    selects one, but tools, customizations, config and capabilities all hang off
    the *session*, so a multi-provider host would have to invent a per-provider
    view of each of those and then decide what a client sees when they disagree.

    Running one host process per agent costs a process and leaves every one of
    those surfaces unambiguous. See `docs/roadmap.md` section 4a; if upstream
    later keys those surfaces by provider, this is worth revisiting.
    """

    @property
    def agent(self) -> AgentInfo: ...

    async def create_session(self, context: AgentSessionContext) -> AgentSession: ...


@runtime_checkable
class ResumableAgentProvider(AgentProvider, Protocol):
    """A provider whose sessions survive a host restart.

    Split from :class:`AgentProvider` so the host can feature-detect with
    ``isinstance`` rather than inventing a capability flag. The host persists the
    opaque resume state; only the provider interprets it.
    """

    async def resume_session(self, context: AgentSessionContext) -> AgentSession: ...

    async def resume_state_of(self, session: AgentSession) -> Mapping[str, Any] | None: ...


@dataclass(frozen=True)
class ModelResponseRequest:
    """One `x-createModelResponse` call, as a provider receives it.

    Validated by the host (`ahp_protocol.ext.model_responses.validate_create_params`)
    before the provider sees it, and the model is one the provider advertised
    with ``_meta['x-modelResponses']``. Everything is the client's: the host adds
    no system prompt, tools or context of its own.
    """

    provider: str
    channel: str
    #: The `ModelSelection` wire dict: ``id`` and optional ``config``.
    model: Mapping[str, Any]
    #: `ModelMessage` wire dicts, system first, ending in a user message.
    messages: Sequence[Mapping[str, Any]]
    #: `ToolDefinition` wire dicts. The provider never runs them: a call goes back
    #: to the client as a ``toolCall`` part.
    tools: Sequence[Mapping[str, Any]] = ()
    #: ``auto`` | ``required`` | ``none``.
    tool_mode: str = "auto"
    #: A hint; ``None`` when the client sent none.
    max_output_tokens: int | None = None
    #: What the client asserted about itself (unverified), as the wire dict.
    requester: Mapping[str, Any] | None = None
    #: The connection's principal (the policy's optional ``principal_of``).
    principal: str | None = None


@runtime_checkable
class ModelResponseSink(Protocol):
    """Where a provider writes one model response.

    Each call becomes an ``x-modelResponse/*`` action on the response's channel.
    After :meth:`complete` or :meth:`fail`, and once the client has unsubscribed,
    every call is a silent no-op, so a provider need not track either. A provider
    adds a part before it streams into it, and part ids are unique within the
    response (a reused id raises ``ValueError``).
    """

    async def part(self, part: Mapping[str, Any]) -> None:
        """Add a ``markdown`` (``id``, ``content``), ``reasoning`` or ``toolCall`` part.

        A ``toolCall`` is added whole, once its ``input`` is complete, and must
        name a tool of the request; otherwise the host fails the response with
        ``invalidToolCall``.
        """
        ...

    async def text_delta(self, part_id: str, content: str) -> None:
        """Append to the markdown part *part_id*."""
        ...

    async def reasoning_delta(
        self,
        part_id: str,
        content: str,
        *,
        started_at: str | None = None,
        duration: int | None = None,
    ) -> None:
        """Append to the reasoning part *part_id*."""
        ...

    async def complete(
        self,
        reason: str = "endTurn",
        *,
        usage: Mapping[str, Any] | None = None,
        continuation: str | None = None,
    ) -> None:
        """Finish; *reason* is a `ModelStopReason` (``endTurn``, ``toolCalls``, ...)."""
        ...

    async def fail(self, error: Mapping[str, Any]) -> None:
        """Finish with an ``ErrorInfo`` (``errorType``, ``message``, optional ``errorCode``)."""
        ...


@runtime_checkable
class RunsModelResponses(Protocol):
    """An agent that serves one-off model calls outside any chat (``ext-model-responses``).

    Agent level: there is no session. A provider that implements this may mark
    models with ``ModelInfo.meta['x-modelResponses'] = {}`` (and hide one with
    ``'x-isHidden': True``, or recommend a utility model with
    ``AgentInfo.meta['x-utilityModel']``); the host removes
    ``x-modelResponses`` from the models of a provider that does not, and
    answers ``x-createModelResponse`` with ``MethodNotFound`` when no provider
    does.

    ``run_model_response`` is called once the creating connection has subscribed.
    It streams through *sink*, and finishes with ``sink.complete`` or
    ``sink.fail``. Cancellation (the client unsubscribed or the connection
    closed) is ``asyncio.CancelledError`` raised into it: let it propagate. An
    exception the provider raises fails the response with a generic
    ``ErrorInfo``; its text never reaches the wire.

    Optionally a provider also defines ``async def validate_model_response(self,
    request: ModelResponseRequest) -> None``, which the host awaits before it
    accepts the command. It raises ``ahp_protocol.errors.AhpError`` to refuse
    with a direct error: ``invalid_params`` for a ``toolMode`` of ``required``
    it cannot enforce or an input it cannot pass on, ``AuthRequired``,
    ``ModelSourceUnavailable`` or ``PermissionDenied``.
    """

    async def run_model_response(
        self, request: ModelResponseRequest, sink: ModelResponseSink
    ) -> None: ...
