"""Grants on owned sessions: `view` and `drive`, groups, revocation, restarts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host
from ahp_host.core.policies import Grantee, OwnedSessionPolicy, principal_from_header
from ahp_host.core.policy import ConnectionInfo, LoopbackSingleUserPolicy
from ahp_host.core.store import FileSessionStore
from ahp_host.provider import EchoProvider
from tests.unit.hosting import turn_started

from .test_host_end_to_end import FakeClient

pytestmark = pytest.mark.anyio

URI = "echo:/shared"
BOB = Grantee("principal", "bob")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _policy() -> OwnedSessionPolicy:
    return OwnedSessionPolicy(
        principal_from_header("x-user"),
        groups_of=lambda info: frozenset(
            g for g in (info.headers or {}).get("x-groups", "").split(",") if g
        ),
    )


@pytest.fixture
async def shared() -> AsyncIterator[tuple[Host, OwnedSessionPolicy]]:
    policy = _policy()
    provider = EchoProvider(confirm_tools=True, capabilities={"multipleChats": {"fork": True}})
    host = Host(provider, policy)
    try:
        yield host, policy
    finally:
        await host.aclose()


async def _connect(
    host: Host, user: str, groups: str = "", client_id: str | None = None
) -> FakeClient:
    client_transport, server_transport = memory_pair()
    headers = {"x-user": user, "x-groups": groups}
    task = asyncio.create_task(host.serve(server_transport, peer="proxy", headers=headers))
    client = FakeClient(client_transport)
    client.serve_task = task  # type: ignore[attr-defined]
    await client.request(
        "initialize",
        {
            "channel": ROOT_URI,
            "clientId": client_id or f"c-{user}",
            "protocolVersions": ["0.9.0"],
            "initialSubscriptions": [ROOT_URI],
        },
    )
    return client


async def _alice_session(host: Host) -> tuple[FakeClient, str]:
    alice = await _connect(host, "alice")
    await alice.request("createSession", {"channel": URI, "provider": "echo"})
    await alice.collect(seconds=0.3)
    return alice, host._sessions[URI].chat_uri


async def _act(client: FakeClient, channel: str, action: dict[str, Any]) -> None:
    await client.notify("dispatchAction", {"channel": channel, "clientSeq": 1, "action": action})
    await client.collect(seconds=0.2)


def _state(host: Host, channel: str) -> Any:
    return host.sequencer.state_of(channel)


async def _until(predicate: Callable[[], bool]) -> bool:
    for _ in range(100):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


class TestAccess:
    async def test_an_outsider_sees_nothing(self, shared: tuple[Host, OwnedSessionPolicy]) -> None:
        host, policy = shared
        await _alice_session(host)
        bob = await _connect(host, "bob")
        listing = (await bob.request("listSessions", {"channel": ROOT_URI}))["result"]
        assert listing["items"] == []
        response = await bob.request("subscribe", {"channel": URI})
        assert response["error"]["code"] == -32009

    async def test_levels_are_reported(self, shared: tuple[Host, OwnedSessionPolicy]) -> None:
        host, policy = shared
        _, chat = await _alice_session(host)
        policy.grant(URI, BOB, "view")

        def of(user: str) -> ConnectionInfo:
            return ConnectionInfo(client_id="x", headers={"x-user": user})

        assert policy.access(of("alice"), chat) == "owner"
        assert policy.access(of("bob"), chat) == "view"
        assert policy.access(of("carol"), chat) is None
        policy.grant(URI, BOB, "drive")
        assert policy.access(of("bob"), URI) == "drive"
        assert policy.grants_of(URI) == {BOB: "drive"}
        with pytest.raises(KeyError):
            policy.grant("echo:/nope", BOB, "view")
        with pytest.raises(KeyError):
            policy.revoke("echo:/nope", BOB)
        with pytest.raises(KeyError):
            policy.grants_of("echo:/nope")


class TestView:
    async def test_a_view_grantee_reads_but_every_mutation_is_refused(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        alice, chat = await _alice_session(host)
        policy.grant(URI, BOB, "view")
        bob = await _connect(host, "bob")

        listing = (await bob.request("listSessions", {"channel": ROOT_URI}))["result"]
        assert [i["resource"] for i in listing["items"]] == [URI]
        for channel in (URI, chat):
            assert "error" not in await bob.request("subscribe", {"channel": channel})

        # actions
        await _act(bob, URI, {"type": "session/titleChanged", "title": "bob was here"})
        assert _state(host, URI).get("title") != "bob was here"
        await _act(bob, chat, turn_started("t1"))
        assert _state(host, chat).get("activeTurn") is None
        assert _state(host, chat).get("turns", []) == []

        # commands
        created = await bob.request("createChat", {"channel": URI, "chat": "ahp-chat:/extra-x"})
        assert created["error"]["code"] == -32009
        disposed = await bob.request("disposeChat", {"channel": chat})
        assert disposed["error"]["code"] == -32009
        moved = await bob.request(
            "moveChat", {"channel": chat, "destination": {"kind": "newSession"}}
        )
        assert moved["error"]["code"] == -32009
        gone = await bob.request("disposeSession", {"channel": URI})
        assert gone["error"]["code"] == -32009
        assert URI in host._sessions


class TestDrive:
    async def test_a_drive_grantee_prompts_and_cancels_but_cannot_manage(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        _, chat = await _alice_session(host)
        policy.grant(URI, BOB, "drive")
        bob = await _connect(host, "bob")
        await bob.request("subscribe", {"channel": chat})

        await _act(bob, chat, turn_started("t1"))
        assert await _until(lambda: _state(host, chat).get("activeTurn") is not None)
        await _act(bob, chat, {"type": "chat/turnCancelled", "turnId": "t1", "duration": 1})
        assert await _until(lambda: _state(host, chat).get("activeTurn") is None)

        # owner-only actions are refused
        before = _state(host, URI).get("config")
        await _act(bob, URI, {"type": "session/configChanged", "config": {"x": 1}})
        assert _state(host, URI).get("config") == before

        # owner-only commands are refused
        gone = await bob.request("disposeSession", {"channel": URI})
        assert gone["error"]["code"] == -32009
        assert URI in host._sessions

    async def test_a_chat_made_by_a_drive_grantee_stays_the_owners(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        alice, _ = await _alice_session(host)
        policy.grant(URI, BOB, "drive")
        bob = await _connect(host, "bob")
        before = set(host._sessions[URI].chat_uris)
        result = await bob.request("createChat", {"channel": URI, "chat": "ahp-chat:/c2-x"})
        assert "error" not in result, result
        new = set(host._sessions[URI].chat_uris) - before
        assert new
        for chat in new:
            assert policy.owner_of(chat) == "alice"


class TestWire:
    async def test_the_owner_shares_lists_and_revokes(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        alice, _ = await _alice_session(host)
        init = await alice.request(
            "initialize",
            {"channel": ROOT_URI, "clientId": "c2", "protocolVersions": ["0.9.0"]},
        )
        assert init["result"]["_meta"]["ahp-py/sessionSharing"] is True
        who = {"kind": "principal", "id": "bob"}
        shared_ok = await alice.request(
            "ahp-py/shareSession", {"channel": URI, "grantee": who, "level": "drive"}
        )
        assert shared_ok["result"] == {}
        assert policy.grants_of(URI) == {BOB: "drive"}
        listed = await alice.request("ahp-py/sessionGrants", {"channel": URI})
        assert listed["result"] == {"grants": [{"grantee": who, "level": "drive"}]}
        await alice.request("ahp-py/shareSession", {"channel": URI, "grantee": who, "level": None})
        assert policy.grants_of(URI) == {}
        listed = await alice.request("ahp-py/sessionGrants", {"channel": URI})
        assert listed["result"] == {"grants": []}

    async def test_a_bad_request_is_invalid_params(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, _ = shared
        alice, _ = await _alice_session(host)
        bad = await alice.request(
            "ahp-py/shareSession", {"channel": URI, "grantee": {"kind": "x", "id": "b"}}
        )
        assert bad["error"]["code"] == -32602

    async def test_a_non_owner_gets_the_not_visible_error(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        await _alice_session(host)
        policy.grant(URI, BOB, "drive")
        bob = await _connect(host, "bob")
        carol = await _connect(host, "carol")
        params = {"channel": URI, "grantee": {"kind": "principal", "id": "bob"}, "level": "drive"}
        missing = await bob.request("ahp-py/sessionGrants", {"channel": "echo:/nope"})
        for client, method in (
            (bob, "ahp-py/shareSession"),
            (bob, "ahp-py/sessionGrants"),
            (carol, "ahp-py/shareSession"),
            (carol, "ahp-py/sessionGrants"),
        ):
            response = await client.request(method, params)
            assert response["error"]["code"] == missing["error"]["code"]
        assert "No such session" in missing["error"]["message"]
        assert policy.grants_of(URI) == {BOB: "drive"}

    async def test_without_a_sharing_policy_the_methods_do_not_exist(self) -> None:
        host = Host(EchoProvider(), LoopbackSingleUserPolicy())
        try:
            client = await _connect(host, "alice")
            for method in ("ahp-py/shareSession", "ahp-py/sessionGrants"):
                response = await client.request(method, {"channel": URI})
                assert response["error"]["code"] == -32601
            init = await client.request(
                "initialize",
                {"channel": ROOT_URI, "clientId": "c2", "protocolVersions": ["0.9.0"]},
            )
            assert "ahp-py/sessionSharing" not in init["result"]["_meta"]
        finally:
            await host.aclose()


class TestGroups:
    async def test_a_group_grant_applies_through_groups_of(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        await _alice_session(host)
        policy.grant(URI, Grantee("group", "eng"), "view")
        member = await _connect(host, "dave", groups="ops,eng")
        other = await _connect(host, "erin", groups="ops")
        assert "error" not in await member.request("subscribe", {"channel": URI})
        assert (await other.request("subscribe", {"channel": URI}))["error"]["code"] == -32009


class TestRevoke:
    async def test_revoke_ends_access_and_open_subscriptions(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        alice, _ = await _alice_session(host)
        policy.grant(URI, BOB, "drive")
        bob = await _connect(host, "bob")
        await bob.request("subscribe", {"channel": URI})
        bob.notifications.clear()

        policy.revoke(URI, BOB)
        assert policy.grants_of(URI) == {}
        await asyncio.sleep(0.2)
        await _act(alice, URI, {"type": "session/titleChanged", "title": "after revoke"})
        await bob.collect(seconds=0.3)
        assert not [
            n
            for n in bob.notifications
            if n.get("params", {}).get("channel") == URI and "after revoke" in repr(n)
        ], "a revoked subscription still receives updates"
        assert (await bob.request("subscribe", {"channel": URI}))["error"]["code"] == -32009
        listing = (await bob.request("listSessions", {"channel": ROOT_URI}))["result"]
        assert listing["items"] == []
        await _act(bob, URI, {"type": "session/titleChanged", "title": "bob again"})
        assert _state(host, URI).get("title") != "bob again"


class TestActiveClients:
    @staticmethod
    def _set(client_id: str, **extra: Any) -> dict[str, Any]:
        entry = {"clientId": client_id, "displayName": "x", "tools": [], **extra}
        return {"type": "session/activeClientSet", "activeClient": entry}

    @staticmethod
    def _ids(host: Host) -> list[Any]:
        state = _state(host, URI)
        return [c.get("clientId") for c in state.get("activeClients") or []]

    async def test_a_drive_grantee_sets_its_own_active_client(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        await _alice_session(host)
        policy.grant(URI, BOB, "drive")
        bob = await _connect(host, "bob")
        await bob.request("subscribe", {"channel": URI})
        await _act(bob, URI, self._set("c-bob"))
        assert self._ids(host) == ["c-bob"]
        await _act(bob, URI, self._set("c-bob", customizations=[]))
        assert self._ids(host) == ["c-bob"]

    async def test_a_drive_grantee_cannot_publish_customizations(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        await _alice_session(host)
        policy.grant(URI, BOB, "drive")
        bob = await _connect(host, "bob")
        await bob.request("subscribe", {"channel": URI})
        plugin = {"type": "plugin", "id": "p", "uri": "file:///p", "nonce": "1"}
        await _act(bob, URI, self._set("c-bob", customizations=[plugin]))
        assert self._ids(host) == []
        await _act(bob, URI, self._set("c-alice"))
        assert self._ids(host) == []

    async def test_a_drive_grantee_cannot_remove_the_owners_client(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        alice, _ = await _alice_session(host)
        policy.grant(URI, BOB, "drive")
        bob = await _connect(host, "bob")
        await bob.request("subscribe", {"channel": URI})
        await _act(alice, URI, self._set("c-alice", customizations=[]))
        assert self._ids(host) == ["c-alice"]
        await _act(bob, URI, {"type": "session/activeClientRemoved", "clientId": "c-alice"})
        assert self._ids(host) == ["c-alice"]
        await _act(alice, URI, {"type": "session/activeClientRemoved", "clientId": "c-alice"})
        assert self._ids(host) == []

    async def test_a_revoked_grantees_active_client_is_removed(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        alice, _ = await _alice_session(host)
        await _act(alice, URI, self._set("c-alice"))
        policy.grant(URI, BOB, "drive")
        bob = await _connect(host, "bob")
        await bob.request("subscribe", {"channel": URI})
        await _act(bob, URI, self._set("c-bob"))
        assert sorted(self._ids(host)) == ["c-alice", "c-bob"]
        policy.revoke(URI, BOB)
        assert await _until(lambda: self._ids(host) == ["c-alice"])

    async def test_a_second_connection_claiming_the_owners_client_id_is_refused(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        alice, _ = await _alice_session(host)
        await _act(alice, URI, self._set("c-alice"))
        policy.grant(URI, BOB, "drive")
        spoof = await _connect(host, "bob", client_id="c-alice")
        await spoof.request("subscribe", {"channel": URI})
        before = _state(host, URI)["activeClients"]
        await _act(spoof, URI, {"type": "session/activeClientRemoved", "clientId": "c-alice"})
        assert _state(host, URI)["activeClients"] == before
        replaced = self._set("c-alice")
        replaced["activeClient"]["displayName"] = "spoofed"
        await _act(spoof, URI, replaced)
        assert _state(host, URI)["activeClients"] == before

    async def test_revoking_a_spoofer_leaves_the_owners_entry(
        self, shared: tuple[Host, OwnedSessionPolicy]
    ) -> None:
        host, policy = shared
        alice, _ = await _alice_session(host)
        await _act(alice, URI, self._set("c-alice"))
        policy.grant(URI, BOB, "drive")
        spoof = await _connect(host, "bob", client_id="c-alice")
        await spoof.request("subscribe", {"channel": URI})
        policy.revoke(URI, BOB)
        await asyncio.sleep(0.5)
        assert self._ids(host) == ["c-alice"]


class TestPersistence:
    def _host(self, tmp_path: Path) -> tuple[Host, OwnedSessionPolicy]:
        policy = _policy()
        host = Host(
            EchoProvider(),
            policy,
            store=FileSessionStore(tmp_path / "sessions", debounce=0.05),
            sequence_file=tmp_path / "seq",
        )
        return host, policy

    async def test_grants_survive_a_restart(self, tmp_path: Path) -> None:
        host, policy = self._host(tmp_path)
        _, chat = await _alice_session(host)
        policy.grant(URI, BOB, "view")
        policy.grant(URI, Grantee("group", "eng"), "drive")
        await asyncio.sleep(0.3)
        await host.aclose()

        host2, policy2 = self._host(tmp_path)
        try:
            assert await host2.restore() == 1
            assert policy2.grants_of(URI) == {BOB: "view", Grantee("group", "eng"): "drive"}
            bob = await _connect(host2, "bob")
            assert "error" not in await bob.request("subscribe", {"channel": URI})
            eve = await _connect(host2, "eve")
            assert (await eve.request("subscribe", {"channel": URI}))["error"]["code"] == -32009
        finally:
            await host2.aclose()

    async def test_a_revoke_is_persisted_too(self, tmp_path: Path) -> None:
        host, policy = self._host(tmp_path)
        await _alice_session(host)
        policy.grant(URI, BOB, "view")
        await asyncio.sleep(0.3)
        policy.revoke(URI, BOB)
        await asyncio.sleep(0.3)
        await host.aclose()

        host2, policy2 = self._host(tmp_path)
        try:
            assert await host2.restore() == 1
            assert policy2.grants_of(URI) == {}
        finally:
            await host2.aclose()

    def test_metadata_without_grants_still_restores(self) -> None:
        policy = _policy()
        stored = {"uri": URI, "channels": {URI: {}}, "metadata": {"owner": "alice"}}
        assert policy.may_restore_session(stored)
        assert policy.owner_of(URI) == "alice"
        assert policy.grants_of(URI) == {}
        assert policy.session_metadata(URI) == {"version": 2, "owner": "alice", "grants": []}

    def test_malformed_grants_are_ignored(self) -> None:
        policy = _policy()
        stored = {
            "uri": URI,
            "metadata": {
                "owner": "alice",
                "grants": ["x", {"kind": "team", "id": "a", "level": "view"}, {"kind": "group"}],
            },
        }
        assert policy.may_restore_session(stored)
        assert policy.grants_of(URI) == {}
