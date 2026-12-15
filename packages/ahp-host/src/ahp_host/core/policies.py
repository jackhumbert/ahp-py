"""A worked `Policy` for a multi-user deployment. An example, not a core concept.

:class:`~ahp_host.core.policy.LoopbackSingleUserPolicy` permits
everything, which is right for what it is named after and useless as a starting
point for anything else. An embedder partitioning sessions between users
otherwise starts from a blank file with seven hooks and no map of which paths
consult which.

**Partitioning is not one check.** The obvious guess -- add an ownership test to
`may_create_session` -- protects nothing, because creation is not how a peer
reaches somebody else's session. It is spread across three hooks, and the
`may_see_channel` docstring says why:

> `subscribe` is the only major command the spec gives no `PermissionDenied`
> path for, and `listSessions` has no filter parameter -- so if sessions must be
> partitioned, it happens here.

So `may_see_channel` does the work for both catalogue visibility *and* channel
access, `may_dispatch` decides who may act on a session they can see, and
`may_create_session` only records the owner.

**The identity comes from the embedder.** `principal_of` is handed a
:class:`ConnectionInfo` and returns whatever the deployment calls a user. For a
host behind an identity-aware proxy that is a forwarded header; for a host with
per-user connection tokens it is the token. This module has no opinion, because
a library that guessed would be wrong for everyone -- and a forwarded header is
evidence only if the socket cannot be reached except through the proxy that set
it, which is the embedder's problem to guarantee.

**`clientId` is not an identity.** It is client-asserted, validated nowhere, and
`reconnect` resumes on it alone with no credential. A policy that partitions on
it partitions on nothing.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import unquote

from ahp_protocol.channels import AUTOMATIONS_URI, canonical_channel

from ahp_host.core.policy import ConnectionInfo

__all__ = [
    "GatewayPrincipal",
    "Grantee",
    "Level",
    "OwnedSessionPolicy",
    "SharingPolicy",
    "gateway_principal",
    "principal_from_header",
]

#: What a grant lets its holder do. `view` reads; `drive` also acts on the
#: session and its chats. Neither manages the session: that is the owner's.
Level = Literal["view", "drive"]
Access = Literal["owner", "drive", "view"]

#: Metadata shape written by `OwnedSessionPolicy.session_metadata`. Version 1 was
#: `{"owner": ...}` with no marker; it is still read.
_METADATA_VERSION = 2

#: Client-dispatchable actions only the owner may send. They change how the
#: session runs or what the host exposes to it (config, folders, customizations,
#: MCP servers), not what is said in it. Every other client action is a
#: conversation edit, allowed to `drive`.
OWNER_ONLY_ACTIONS: frozenset[str] = frozenset(
    {
        "session/configChanged",
        "chat/configChanged",
        "session/workingDirectorySet",
        "session/workingDirectoryReplaced",
        "session/workingDirectoryRemoved",
        "chat/workingDirectorySet",
        "chat/workingDirectoryRemoved",
        "session/customizationToggled",
        "session/mcpServerStartRequested",
        "session/mcpServerStopRequested",
        "session/mcpServerBackgroundRequested",
    }
)


def _active_client_action_allowed(info: ConnectionInfo, action: Mapping[str, Any]) -> bool:
    """A drive grantee may only publish or retire ITS OWN active client, tool-only.

    `activeClientSet` customizations are expanded into the session and its
    client tools are offered to the agent; `activeClientRemoved` takes a
    caller-chosen id and fails that client's tool calls. Either, on someone
    else's entry or with plugins, reaches past conversation edits.
    """
    kind = action.get("type")
    if kind == "session/activeClientRemoved":
        return action.get("clientId") == info.client_id
    if kind == "session/activeClientSet":
        entry = action.get("activeClient")
        if not isinstance(entry, Mapping) or entry.get("clientId") != info.client_id:
            return False
        return not entry.get("customizations")
    return True


@dataclass(frozen=True)
class Grantee:
    """Who a grant is for: one principal, or every member of a group."""

    kind: Literal["principal", "group"]
    id: str


@runtime_checkable
class SharingPolicy(Protocol):
    """A policy that lets a session's owner share it (`ahp-py/shareSession`).

    Feature-detected by the host, never required: a policy without these
    methods leaves both sharing methods at `method_not_found` and the
    `ahp-py/sessionSharing` capability unadvertised. `OwnedSessionPolicy`
    implements it. `grant` / `revoke` / `grants_of` raise `KeyError` for a
    session the policy does not know.
    """

    def grant(self, session: str, grantee: Grantee, level: Level) -> None: ...

    def revoke(self, session: str, grantee: Grantee) -> None: ...

    def grants_of(self, session: str) -> Mapping[Grantee, Level]: ...

    def add_grants_listener(self, listener: Callable[[str], None]) -> None: ...


def principal_from_header(header: str) -> Callable[[ConnectionInfo], str | None]:
    """Read a principal out of one forwarded request header.

    The header name is the embedder's to choose, and trusting it is the
    embedder's to justify: this returns whatever the proxy said. If the socket
    is reachable without traversing that proxy, a peer sets the header itself.
    """
    wanted = header.lower()

    def read(info: ConnectionInfo) -> str | None:
        if info.headers is None:
            return None
        value = info.headers.get(wanted)
        return value or None

    return read


@dataclass(frozen=True)
class GatewayPrincipal:
    """Identity as asserted by an ahp-gateway, trusted only with its token."""

    token: str
    subject_header: str = "X-AHP-Principal"
    groups_header: str = "X-AHP-Groups"

    def _trusted(self, info: ConnectionInfo) -> bool:
        if info.token is None or info.headers is None:
            return False
        return hmac.compare_digest(info.token.encode("utf-8"), self.token.encode("utf-8"))

    def principal_of(self, info: ConnectionInfo) -> str | None:
        if not self._trusted(info):
            return None
        assert info.headers is not None
        value = info.headers.get(self.subject_header.lower())
        return unquote(value) if value else None

    def groups_of(self, info: ConnectionInfo) -> frozenset[str]:
        if not self._trusted(info):
            return frozenset()
        assert info.headers is not None
        value = info.headers.get(self.groups_header.lower())
        if not value:
            return frozenset()
        return frozenset(unquote(g) for g in value.split(",") if g)


def gateway_principal(
    token: str,
    *,
    subject_header: str = "X-AHP-Principal",
    groups_header: str = "X-AHP-Groups",
) -> GatewayPrincipal:
    """Read the principal an ahp-gateway forwards, only from a connection that proves it.

    Unlike `principal_from_header`, headers are trusted only when
    `ConnectionInfo.token` equals `token` (constant-time compare), so a peer
    that sends the headers without the token is never trusted, even when the
    embedder did not set `connection_token` on the socket.

    The subject is NOT lower-cased, unlike `principal_from_header`: it is
    already canonical, coming from the gateway's authenticator, and folding case
    could merge two distinct principals. Values are percent-decoded, matching
    `ahp_gateway.ws.principal_headers`.
    """
    return GatewayPrincipal(token, subject_header, groups_header)


class OwnedSessionPolicy:
    """Every session belongs to the principal that created it.

    Sessions, their chats, their annotations and their changesets are visible
    and writable only to their owner. The root channel is visible to everyone --
    it carries the agent list and the session *count*, not session identities --
    and `listSessions` is filtered by `may_see_channel`, which is the only place
    it can be.

    Automations are owned the same way: the catalogue channel is open to any
    admitted peer but shows each one only its own automations, and an
    automation's run channels (and the sessions a run starts) belong to the
    automation's owner. The host registers them with `claim`.

    **Sharing.** The owner may `grant` a session to a principal or a group at
    `view` or `drive`; `access` reports the highest level a connection holds.
    Who may do what, by level (the host asks `may_modify_channel` and
    `may_manage_channel` where the policy answers, `may_see_channel` otherwise):

    ===================================================  =====  =====  =====
    Operation                                             view   drive  owner
    ===================================================  =====  =====  =====
    listSessions, subscribe, fetchTurns, completions,     yes    yes    yes
    fork source (reads)
    dispatchAction: prompts, steering, approvals,         no     yes    yes
    questions, cancel, pending messages, annotations,
    changeset review, title, archived/read flags
    createChat, disposeChat, moveChat                     no     yes    yes
    invokeChangesetOperation                              no     yes    yes
    disposeSession                                        no     no     yes
    dispatchAction in `OWNER_ONLY_ACTIONS` (session and   no     no     yes
    chat config, working directories, customizations,
    MCP servers)
    working-directory grants                              no     no     yes
    ahp-py/shareSession, ahp-py/sessionGrants and the     no     no     yes
    policy API (grant / revoke / grants_of)
    automations                                           no     no     yes
    session/activeClientSet and activeClientRemoved       no     own    yes
    (drive: only the connection's own clientId, and
    no customizations)
    ===================================================  =====  =====  =====

    A refused write is "rejected by policy" for an action and PermissionDenied
    for a command, the same as a stranger gets.

    Resources and root config are refused outright. A multi-user host has no
    single filesystem to expose and no user who owns the host-wide settings; an
    embedder that means to allow either should say so explicitly rather than
    inherit it.
    """

    def __init__(
        self,
        principal_of: Callable[[ConnectionInfo], str | None],
        *,
        allow_resources: bool = False,
        groups_of: Callable[[ConnectionInfo], frozenset[str]] | None = None,
    ) -> None:
        self.principal_of = principal_of
        self.groups_of = groups_of
        self.allow_resources = allow_resources
        #: Channel URI -> owning principal. Every channel a session owns is
        #: registered here, not just the session URI, because a peer reaches a
        #: chat by naming the chat.
        self._owners: dict[str, str] = {}
        #: Channel URI -> the session it belongs to, for channels the host said
        #: belong to one (a chat URI contains its session's, it is not its child).
        self._session_of: dict[str, str] = {}
        #: Session URI -> who it is shared with.
        self._grants: dict[str, dict[Grantee, Level]] = {}
        self._grant_listeners: list[Callable[[str], None]] = []

    # ─── sharing ─────────────────────────────────────────────────────────

    def add_grants_listener(self, listener: Callable[[str], None]) -> None:
        """Call `listener(session)` after every grant or revoke that changed something.

        The host uses it to re-persist the session and to drop subscriptions the
        change no longer allows.
        """
        self._grant_listeners.append(listener)

    def _changed(self, session: str) -> None:
        for listener in list(self._grant_listeners):
            listener(session)

    def grant(self, session: str, grantee: Grantee, level: Level) -> None:
        """Share *session* with *grantee* at *level*, replacing any earlier level.

        Raises `KeyError` for a session this policy does not know.
        """
        if session not in self._owners:
            raise KeyError(session)
        if level not in ("view", "drive"):
            raise ValueError(f"unknown level {level!r}")
        grants = self._grants.setdefault(session, {})
        if grants.get(grantee) == level:
            return
        grants[grantee] = level
        self._changed(session)

    def revoke(self, session: str, grantee: Grantee) -> None:
        """Withdraw *grantee*'s grant. Raises `KeyError` for an unknown session."""
        if session not in self._owners:
            raise KeyError(session)
        grants = self._grants.get(session)
        if grants is None or grantee not in grants:
            return
        del grants[grantee]
        if not grants:
            del self._grants[session]
        self._changed(session)

    def grants_of(self, session: str) -> Mapping[Grantee, Level]:
        """A copy of the session's grants. Raises `KeyError` for an unknown session."""
        if session not in self._owners:
            raise KeyError(session)
        return dict(self._grants.get(session, {}))

    def _session_for(self, channel: str) -> str | None:
        session = self._session_of.get(channel)
        if session is not None:
            return session
        if channel in self._owners:
            return channel
        for owned in self._owners:
            if channel.startswith(f"{owned}/"):
                return owned
        return None

    def access(self, info: ConnectionInfo, channel: str) -> Access | None:
        """The highest level *info* holds on the session *channel* belongs to."""
        channel = canonical_channel(channel)
        owner = self.owner_of(channel)
        if owner is None:
            return None
        principal = self.principal_of(info)
        if principal is None:
            return None
        if owner == principal:
            return "owner"
        session = self._session_for(channel)
        grants = self._grants.get(session, {}) if session is not None else {}
        if not grants:
            return None
        groups = self.groups_of(info) if self.groups_of is not None else frozenset()
        best: Access | None = None
        for grantee, level in grants.items():
            if (grantee.kind == "principal" and grantee.id == principal) or (
                grantee.kind == "group" and grantee.id in groups
            ):
                if level == "drive":
                    return "drive"
                best = "view"
        return best

    # ─── ownership bookkeeping ───────────────────────────────────────────

    def claim(self, principal: str, *channels: str) -> None:
        """Record that `principal` owns these channels."""
        for channel in channels:
            self._owners[channel] = principal

    def release(self, *channels: str) -> None:
        for channel in channels:
            self._owners.pop(channel, None)
            self._session_of.pop(channel, None)
            self._grants.pop(channel, None)

    def owner_of(self, channel: str) -> str | None:
        """The owner of a channel, or of the session it belongs to.

        The prefix walk is over channels this policy was *told about*, never a
        parse of the URI -- session and chat URIs are client-chosen and opaque,
        and a derived one would be a second, unchecked way to name a session.
        """
        owner = self._owners.get(channel)
        if owner is not None:
            return owner
        for owned, principal in self._owners.items():
            if channel.startswith(f"{owned}/"):
                return principal
        return None

    # ─── the host tells us what exists ───────────────────────────────────

    def channel_created(
        self, info: ConnectionInfo | None, channel: str, *, session: str | None
    ) -> None:
        """Claim a channel for whoever caused it.

        This is what makes the class usable. Before it existed, `claim()` had
        no caller in the library -- its only call site was a test that built
        sessions in-process and read `session.chat_uri` off the object it had
        just constructed. A deployment driven by clients never holds that
        object, so every channel stayed unowned and `may_see_channel` refused
        the peer its own chat.

        Two sources of principal, in order:

        * the CONNECTION that caused it, for anything a peer asked for;
        * failing that, the SESSION it belongs to -- a changeset is published
          by the provider out of band, with no connection in scope, and it
          belongs to whoever owns the session.

        Neither parses a URI (invariant 15).
        """
        # A channel of a session belongs to the session's owner, not to whoever
        # caused it: a `drive` grantee creating a chat must not end up owning it.
        principal = self._owners.get(session) if session is not None else None
        if principal is None:
            principal = self.principal_of(info) if info is not None else None
        if principal is not None:
            self._owners[channel] = principal
            if session is not None:
                self._session_of[channel] = session

    def channel_dropped(self, channel: str) -> None:
        self._owners.pop(channel, None)
        self._session_of.pop(channel, None)
        self._grants.pop(channel, None)

    def session_metadata(self, session: str) -> dict[str, Any] | None:
        """Persist the owner and the grants, so a restored session keeps both."""
        owner = self._owners.get(session)
        if owner is None:
            return None
        grants = [
            {"kind": g.kind, "id": g.id, "level": level}
            for g, level in self._grants.get(session, {}).items()
        ]
        return {"version": _METADATA_VERSION, "owner": owner, "grants": grants}

    def may_restore_session(self, stored: Mapping[str, Any]) -> bool:
        """Re-claim what this session owned, and allow the restore.

        The default in this module refuses, and its docstring was right about
        why: a restored session with no owner is one `may_see_channel` refuses
        to everybody. That was a correct answer to a MISSING CAPABILITY. With
        the owner travelling on `metadata`, the answer changes -- and the
        re-claim happens here because this is the one hook handed the whole
        stored record, channels included.
        """
        metadata = stored.get("metadata")
        owner = metadata.get("owner") if isinstance(metadata, Mapping) else None
        if not isinstance(owner, str):
            # Still refused: a session whose owner we cannot establish is one
            # nobody can reach, and silently restoring it would leave a ghost
            # in every session list.
            return False
        channels = stored.get("channels")
        uri = stored.get("uri")
        if isinstance(channels, Mapping):
            for channel in channels:
                if isinstance(channel, str):
                    self._owners[channel] = owner
                    if isinstance(uri, str) and channel != uri:
                        self._session_of[channel] = uri
        if isinstance(uri, str):
            self._owners[uri] = owner
            restored: dict[Grantee, Level] = {}
            raw = metadata.get("grants") if isinstance(metadata, Mapping) else None
            for entry in raw if isinstance(raw, list) else []:
                if not isinstance(entry, Mapping):
                    continue
                kind, ident, level = entry.get("kind"), entry.get("id"), entry.get("level")
                if (
                    kind in ("principal", "group")
                    and isinstance(ident, str)
                    and level in ("view", "drive")
                ):
                    restored[Grantee(kind, ident)] = level
            if restored:
                self._grants[uri] = restored
        return True

    # ─── the hooks ───────────────────────────────────────────────────────

    def authorize_connection(self, info: ConnectionInfo) -> bool:
        """No principal, no connection. An anonymous peer is not a user."""
        return self.principal_of(info) is not None

    def may_manage_automation(self, info: ConnectionInfo, uri: str, owner: str | None) -> bool:
        """An automation, and its runs, belong to the principal that created it.

        One made with no recorded owner (before owners existed) is everyone's.
        """
        return owner is None or owner == self.principal_of(info)

    def may_see_channel(self, info: ConnectionInfo, channel: str) -> bool:
        channel = canonical_channel(channel)
        if channel == "ahp-root://":
            return True
        if channel == AUTOMATIONS_URI:
            # Like the root channel it is one shared URI, so it cannot be owned.
            # What is IN it is filtered per subscriber by the host, from the
            # owner each automation records.
            return True
        # An unowned channel is one nobody claimed. Refused rather than
        # shared: the failure mode of the other choice is a leak.
        return self.access(info, channel) is not None

    def may_modify_channel(self, info: ConnectionInfo, channel: str) -> bool:
        """Owner or `drive`: the gate for commands that edit a session or its chats."""
        return self.access(info, channel) in ("owner", "drive")

    def may_manage_channel(self, info: ConnectionInfo, channel: str) -> bool:
        """Owner only: disposing a session, and the rest of the owner-only list."""
        return self.access(info, channel) == "owner"

    def may_dispatch(self, info: ConnectionInfo, channel: str, action: Mapping[str, Any]) -> bool:
        channel = canonical_channel(channel)
        if channel == "ahp-root://" or channel == AUTOMATIONS_URI:
            return True
        level = self.access(info, channel)
        if level == "owner":
            return True
        if level != "drive" or action.get("type") in OWNER_ONLY_ACTIONS:
            return False
        return _active_client_action_allowed(info, action)

    def may_create_session(self, info: ConnectionInfo, params: Mapping[str, Any]) -> bool:
        return self.principal_of(info) is not None

    def may_create_model_response(self, info: ConnectionInfo, params: Mapping[str, Any]) -> bool:
        """A model call runs any prompt with the host's credentials, so it needs an identity."""
        return self.principal_of(info) is not None

    def may_access_resource(self, info: ConnectionInfo, operation: str, uri: str) -> bool:
        return self.allow_resources and operation != "write"

    def may_create_terminal(self, info: ConnectionInfo, params: Mapping[str, Any]) -> bool:
        """Refused. A terminal is arbitrary command execution and this policy
        exists for hosts serving people who do not trust each other."""
        return False

    def may_push_token(self, info: ConnectionInfo, resource: str) -> bool:
        """Refused. The token store is host-global, so a token one user pushes
        is used on every user's behalf -- a deployment that partitions users
        partitions token stores, and one shared store cannot."""
        return False

    def may_invoke_operation(self, info: ConnectionInfo, changeset: str, operation: str) -> bool:
        return self.may_modify_channel(info, changeset)

    def may_set_root_config(self, info: ConnectionInfo, key: str, value: Any) -> bool:
        """Refused. Nobody owns a shared host's settings."""
        return False

    def may_grant_working_directory(
        self, info: ConnectionInfo, session: str, directory: str
    ) -> bool:
        return self.allow_resources and self.may_manage_channel(info, session)

    def may_grant_working_directory_for(
        self, principal: str | None, session: str, directory: str
    ) -> bool:
        """The same question for an automation run, asked for its owner.

        The run's session is being created FOR *principal*, so the ownership
        half of the connection answer holds by construction; what is left is
        whether this policy grants folders at all. A run with no owner (an
        automation saved before owners were recorded) gets none: nobody can
        be asked about it.
        """
        return self.allow_resources and principal is not None
