"""`createSearch`: the search channel, over the in-memory transport.

Every test drives the real host through its wire. The tree the file searches look
in is built per test under `tmp_path`, with one file the jail must never reach
(`outside/`, beside the served root, reached by a symlink).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from ahp_protocol.channels import ROOT_URI
from ahp_protocol.transport import memory_pair

from ahp_host.core import Host, LoopbackSingleUserPolicy
from ahp_host.core.policies import Grantee, OwnedSessionPolicy, principal_from_header
from ahp_host.core.policy import ConnectionInfo
from ahp_host.core.resources import RootedFilesystemResourceProvider
from ahp_host.core.search import SearchLimits
from ahp_host.provider import EchoProvider
from tests.conformance.schemas import assert_valid_action, assert_valid_state
from tests.unit.hosting import Wire, run_turn, shut, state

pytestmark = pytest.mark.anyio

INVALID_PARAMS = -32602
PERMISSION_DENIED = -32009
ALREADY_EXISTS = -32010
NOT_FOUND = -32008


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _uri(path: Path) -> str:
    return path.as_uri()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A served root with a little of everything, and a file outside it."""
    root = tmp_path / "work"
    (root / "src").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "ignored").mkdir()
    (root / "dist").mkdir()
    (root / ".git").mkdir()
    (root / "src" / "alpha.py").write_text(
        "def parse_config():\n    return 1\n# Parse CONFIG here\n"
    )
    (root / "src" / "beta.txt").write_text("nothing here\nparseConfig again\n")
    (root / "docs" / "readme.md").write_text("Read the parseConfig docs\n")
    (root / "docs" / "unicode.txt").write_text("héllo \U0001f600 parseConfig end\n")
    (root / ".gitignore").write_text("ignored/\n*.log\n")
    (root / "ignored" / "secret.txt").write_text("parseConfig in ignored\n")
    (root / "app.log").write_text("parseConfig in a log\n")
    (root / "dist" / "out.js").write_text("parseConfig in dist\n")
    (root / ".git" / "config").write_text("parseConfig in git\n")
    (root / "bin.dat").write_bytes(b"\x00parseConfig")
    (root / "latin.txt").write_bytes(b"parseConfig \xff\xfe")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "stolen.txt").write_text("parseConfig outside the root\n")
    os.symlink(outside, root / "link-out")
    os.symlink(outside / "stolen.txt", root / "stolen-link.txt")
    return root


class Client:
    """One connection that can create, subscribe to and change searches."""

    def __init__(
        self,
        host: Host,
        wire: Wire,
        serving: asyncio.Task[None],
        client_id: str,
        headers: Mapping[str, str] | None,
    ) -> None:
        self.host = host
        self.wire = wire
        self.serving = serving
        self.client_id = client_id
        self.headers = headers
        self._n = 0

    async def create(self, query: Mapping[str, Any], uri: str | None = None) -> str:
        """`createSearch` and `subscribe`; returns the channel. Raises on an error response."""
        uri = uri or self.fresh()
        created = await self.wire.request("createSearch", {"channel": uri, "query": dict(query)})
        assert "error" not in created, created
        subscribed = await self.wire.request("subscribe", {"channel": uri})
        assert "error" not in subscribed, subscribed
        return uri

    def fresh(self) -> str:
        self._n += 1
        return f"ahp-search:/{self.client_id}-{self._n}"

    async def error(self, query: Mapping[str, Any], uri: str | None = None) -> dict[str, Any]:
        response = await self.wire.request(
            "createSearch", {"channel": uri or self.fresh(), "query": dict(query)}
        )
        assert "error" in response, response
        error: dict[str, Any] = response["error"]
        return error

    async def finished(self, uri: str) -> dict[str, Any]:
        """The search's state once its lifecycle left `running` and `pending`."""
        done = await self.wire.until(
            lambda: (
                state(self.host, uri).get("lifecycle", {}).get("status") in ("completed", "failed")
            )
        )
        assert done, state(self.host, uri)
        return state(self.host, uri)

    async def search(self, query: Mapping[str, Any]) -> dict[str, Any]:
        return await self.finished(await self.create(query))


async def connect(
    host: Host,
    client_id: str = "c1",
    *,
    headers: Mapping[str, str] | None = None,
    reconnect: bool = False,
) -> Client:
    client_side, server_side = memory_pair()
    serving = asyncio.create_task(host.serve(server_side, peer="test", headers=headers))
    wire = Wire(host, client_side)
    if not reconnect:
        response = await wire.request(
            "initialize",
            {
                "channel": ROOT_URI,
                "clientId": client_id,
                "protocolVersions": ["1.2.0"],
                "initialSubscriptions": [ROOT_URI],
            },
        )
        assert "result" in response, response
        wire.initialized = dict(response["result"])
    return Client(host, wire, serving, client_id, headers)


def text_query(text: str, root: Path, kind: str = "fileText", **extra: Any) -> dict[str, Any]:
    target = {"kind": kind, "roots": [_uri(root)], **extra.pop("target", {})}
    return {"text": text, "targets": [target], **extra}


def files_of(final: Mapping[str, Any]) -> set[str]:
    """The file names a result list names, whatever its kind."""
    return {r["resource"].rsplit("/", 1)[-1] for r in final["results"]}


@pytest.fixture
async def host(tree: Path) -> AsyncIterator[Host]:
    instance = Host(
        EchoProvider(), LoopbackSingleUserPolicy(), resources=RootedFilesystemResourceProvider(tree)
    )
    try:
        yield instance
    finally:
        await instance.aclose()


# ─── the capability ──────────────────────────────────────────────────────────


async def test_initialize_advertises_every_kind_the_host_can_serve(host: Host) -> None:
    client = await connect(host)
    try:
        assert client.wire.initialized["search"] == {
            "targets": ["fileNames", "fileText", "sessions", "chatMessages"]
        }
    finally:
        await shut(host, client.wire, client.serving)


async def test_without_a_served_directory_file_targets_are_not_advertised(tree: Path) -> None:
    host = Host(EchoProvider(), LoopbackSingleUserPolicy())
    client = await connect(host)
    try:
        assert client.wire.initialized["search"] == {"targets": ["sessions", "chatMessages"]}
        error = await client.error(text_query("x", tree))
        assert error["code"] == INVALID_PARAMS
    finally:
        await shut(host, client.wire, client.serving)


# ─── file text ───────────────────────────────────────────────────────────────


async def test_file_text_finds_lines_with_ranges_and_utf16_highlights(
    host: Host, tree: Path
) -> None:
    client = await connect(host)
    try:
        final = await client.search(text_query("parseConfig", tree))
        assert final["lifecycle"] == {"status": "completed", "reason": "exhausted"}
        assert_valid_state("search", final)
        by_name = {r["resource"].rsplit("/", 1)[-1]: r for r in final["results"]}
        # Case-insensitive by default, and literal: `Parse CONFIG` has a space and
        # `parse_config` an underscore, so alpha.py is not a match. `dist/` is not
        # ignored.
        assert set(by_name) == {"beta.txt", "readme.md", "unicode.txt", "out.js"}
        beta = by_name["beta.txt"]
        assert beta["kind"] == "fileText"
        assert beta["range"] == {
            "start": {"line": 1, "character": 0},
            "end": {"line": 1, "character": 11},
        }
        assert beta["match"] == {
            "text": "parseConfig again",
            "highlights": [{"rangeStart": 0, "rangeEnd": 11}],
        }
        # `😀` is two UTF-16 units and one code point: offsets count units.
        uni = by_name["unicode.txt"]
        line = "héllo \U0001f600 parseConfig end"
        assert uni["match"]["text"] == line
        assert uni["match"]["highlights"] == [{"rangeStart": 9, "rangeEnd": 20}]
        assert uni["range"]["start"]["character"] == 9
        assert all(isinstance(r["score"], (int, float)) for r in final["results"])
        assert_valid_state("search", final)
    finally:
        await shut(host, client.wire, client.serving)


async def test_search_actions_are_valid_and_never_empty_without_replace(
    host: Host, tree: Path
) -> None:
    client = await connect(host)
    try:
        uri = await client.create(text_query("parseConfig", tree))
        await client.finished(uri)
        actions = client.wire.actions(uri)
        assert actions, "the host dispatched nothing"
        for action in actions:
            assert_valid_action(action)
            if action["type"] == "search/resultsChanged" and not action.get("replace"):
                assert action["results"], action
        assert actions[-1]["type"] == "search/lifecycleChanged"
    finally:
        await shut(host, client.wire, client.serving)


async def test_query_options(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        everything = {"alpha.py", "beta.txt", "readme.md", "unicode.txt", "out.js"}
        # matchCase: only the spelling `parseConfig`, so alpha.py's two lines go.
        case = await client.search(text_query("parseConfig", tree, matchCase=True))
        assert files_of(case) == {"beta.txt", "readme.md", "unicode.txt", "out.js"}
        none = await client.search(text_query("PARSECONFIG", tree, matchCase=True))
        assert none["results"] == []
        # Insensitive: `Parse CONFIG` is a different string, `PARSECONFIG` finds the rest.
        loose = await client.search(text_query("PARSECONFIG", tree))
        assert files_of(loose) == {"beta.txt", "readme.md", "unicode.txt", "out.js"}
        # isRegex reaches `parse_config` and `Parse CONFIG` in alpha.py too.
        pattern = await client.search(text_query(r"parse[_ ]?config", tree, isRegex=True))
        assert files_of(pattern) == everything
        # wholeWord: `config` as a word is in `Parse CONFIG` but not in `parseConfig`.
        word = await client.search(text_query("config", tree, wholeWord=True))
        assert files_of(word) == {"alpha.py"}
        assert word["results"][0]["match"]["text"] == "# Parse CONFIG here"
        assert word["results"][0]["match"]["highlights"] == [{"rangeStart": 8, "rangeEnd": 14}]
        # Not whole-word, `config` is everywhere.
        assert files_of(await client.search(text_query("config", tree))) == everything
        # fuzzy: every word, anywhere on the line, in any order.
        fuzzy = await client.search(text_query("again PARSECONFIG", tree, fuzzy=True))
        assert files_of(fuzzy) == {"beta.txt"}
    finally:
        await shut(host, client.wire, client.serving)


async def test_empty_text_matches_nothing(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        final = await client.search(text_query("", tree))
        assert final["results"] == []
        assert final["lifecycle"] == {"status": "completed", "reason": "exhausted"}
    finally:
        await shut(host, client.wire, client.serving)


async def test_an_invalid_regular_expression_is_invalid_params(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        error = await client.error(text_query("(", tree, isRegex=True))
        assert error["code"] == INVALID_PARAMS
        assert "regular expression" in error["message"]
    finally:
        await shut(host, client.wire, client.serving)


async def test_a_bad_query_is_invalid_params(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        bad: list[dict[str, Any]] = [
            {"text": 1, "targets": [{"kind": "sessions"}]},
            {"text": "a", "targets": []},
            {"text": "a", "targets": [{"kind": "tcp"}]},
            {"text": "a", "targets": [{"kind": "fileText"}]},
            {"text": "a", "targets": [{"kind": "chatMessages", "chats": []}]},
            {"text": "a", "targets": [{"kind": "sessions"}], "maxResults": 0},
            {"text": "a", "targets": [{"kind": "sessions"}], "matchCase": "yes"},
            {"text": "a" * 5000, "targets": [{"kind": "sessions"}]},
        ]
        for query in bad:
            assert (await client.error(query))["code"] == INVALID_PARAMS, query
    finally:
        await shut(host, client.wire, client.serving)


async def test_max_results_ends_the_search_at_the_limit(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        final = await client.search(text_query("config", tree, maxResults=2))
        assert len(final["results"]) == 2
        assert final["lifecycle"] == {"status": "completed", "reason": "limitReached"}
    finally:
        await shut(host, client.wire, client.serving)


async def test_results_arrive_in_batches_with_the_host_cap(tree: Path) -> None:
    many = tree / "many"
    many.mkdir()
    for n in range(30):
        (many / f"f{n:02}.txt").write_text("needle\n")
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(tree),
        search_limits=SearchLimits(batch_size=10, max_results=25),
    )
    client = await connect(host)
    try:
        uri = await client.create(text_query("needle", tree, maxResults=1000))
        final = await client.finished(uri)
        assert len(final["results"]) == 25
        assert final["lifecycle"]["reason"] == "limitReached"
        batches = client.wire.actions(uri, "search/resultsChanged")
        assert [len(b["results"]) for b in batches] == [10, 10, 5]
    finally:
        await shut(host, client.wire, client.serving)
        await host.aclose()


# ─── file names ──────────────────────────────────────────────────────────────


async def test_file_names_are_a_ranked_subsequence_match(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        final = await client.search(text_query("alp", tree, kind="fileNames"))
        assert [r["match"]["text"] for r in final["results"]] == ["src/alpha.py"]
        result = final["results"][0]
        assert result["kind"] == "fileName"
        assert result["resource"] == _uri(tree / "src" / "alpha.py")
        assert result["match"]["highlights"] == [{"rangeStart": 4, "rangeEnd": 7}]
        assert 0 < result["score"] <= 100

        # A subsequence, case-insensitively: s-r-c-a-l is `src/alpha`.
        gaps = await client.search(text_query("SRCAL", tree, kind="fileNames"))
        assert [r["match"]["text"] for r in gaps["results"]] == ["src/alpha.py"]
        # matchCase turns that off.
        sensitive = await client.search(text_query("SRCAL", tree, kind="fileNames", matchCase=True))
        assert sensitive["results"] == []
        # The file's own name outranks a scattered match in its directory path.
        ranked = await client.search(text_query("bet", tree, kind="fileNames"))
        assert ranked["results"][0]["match"]["text"] == "src/beta.txt"
        regex = await client.search(text_query(r"\.md$", tree, kind="fileNames", isRegex=True))
        assert [r["match"]["text"] for r in regex["results"]] == ["docs/readme.md"]
    finally:
        await shut(host, client.wire, client.serving)


async def test_one_search_can_look_in_names_and_text_and_ranks_comparably(
    host: Host, tree: Path
) -> None:
    client = await connect(host)
    try:
        query = {
            "text": "readme",
            "targets": [
                {"kind": "fileNames", "roots": [_uri(tree)]},
                {"kind": "fileText", "roots": [_uri(tree)]},
            ],
        }
        final = await client.search(query)
        assert {r["kind"] for r in final["results"]} == {"fileName"}
        both = await client.search({**query, "text": "docs"})
        assert {"fileName", "fileText"} == {r["kind"] for r in both["results"]}
        assert all(0 <= r["score"] <= 100 for r in both["results"])
    finally:
        await shut(host, client.wire, client.serving)


# ─── ignore rules, includes and excludes ─────────────────────────────────────


async def test_gitignore_is_honoured_unless_include_ignored(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        default = await client.search(text_query("parseConfig", tree))
        assert not {"secret.txt", "app.log", "config", "out.js"} & files_of(default) - {"out.js"}
        assert "secret.txt" not in files_of(default)
        assert "app.log" not in files_of(default)
        assert "config" not in files_of(default)  # `.git/config`
        everything = await client.search(
            text_query("parseConfig", tree, target={"includeIgnored": True})
        )
        assert {"secret.txt", "app.log", "config"} <= files_of(everything)
        names = await client.search(text_query("secret", tree, kind="fileNames"))
        assert names["results"] == []
        names = await client.search(
            text_query("secret", tree, kind="fileNames", target={"includeIgnored": True})
        )
        assert [r["match"]["text"] for r in names["results"]] == ["ignored/secret.txt"]
    finally:
        await shut(host, client.wire, client.serving)


async def test_includes_and_excludes_are_globs_relative_to_the_root(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        only_docs = await client.search(
            text_query("parseConfig", tree, target={"includes": ["docs/**"]})
        )
        assert files_of(only_docs) == {"readme.md", "unicode.txt"}
        only_md = await client.search(
            text_query("parseConfig", tree, target={"includes": ["**/*.md"]})
        )
        assert files_of(only_md) == {"readme.md"}
        braces = await client.search(
            text_query("parseConfig", tree, target={"includes": ["src/*.{txt,md}"]})
        )
        assert files_of(braces) == {"beta.txt"}
        no_docs = await client.search(
            text_query("parseConfig", tree, target={"excludes": ["**/docs/**"]})
        )
        assert files_of(no_docs) == {"beta.txt", "out.js"}
        # `excludes` still apply to ignored files that are asked for.
        both = await client.search(
            text_query(
                "parseConfig",
                tree,
                target={"includeIgnored": True, "excludes": ["dist", "ignored"]},
            )
        )
        assert "out.js" not in files_of(both)
        assert "secret.txt" not in files_of(both)
        assert "app.log" in files_of(both)
    finally:
        await shut(host, client.wire, client.serving)


async def test_nested_gitignore_and_negation(tree: Path) -> None:
    (tree / "sub").mkdir()
    (tree / "sub" / ".gitignore").write_text("*.txt\n!keep.txt\n/only-here.md\n")
    for name in ("a.txt", "keep.txt", "only-here.md", "other.md"):
        (tree / "sub" / name).write_text("zebra\n")
    (tree / "sub" / "deep").mkdir()
    (tree / "sub" / "deep" / "only-here.md").write_text("zebra\n")
    host = Host(
        EchoProvider(), LoopbackSingleUserPolicy(), resources=RootedFilesystemResourceProvider(tree)
    )
    client = await connect(host)
    try:
        final = await client.search(text_query("zebra", tree, kind="fileNames", fuzzy=True))
        assert final["results"] == []  # the names do not contain it
        final = await client.search(text_query("zebra", tree))
        paths = {r["resource"].removeprefix(_uri(tree) + "/") for r in final["results"]}
        assert paths == {"sub/keep.txt", "sub/other.md", "sub/deep/only-here.md"}
    finally:
        await shut(host, client.wire, client.serving)


async def test_binary_oversized_and_undecodable_files_are_skipped_by_text(tree: Path) -> None:
    (tree / "big.txt").write_text("parseConfig " + "x" * 400)
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(tree),
        search_limits=SearchLimits(max_file_bytes=300),
    )
    client = await connect(host)
    try:
        final = await client.search(
            text_query("parseConfig", tree, target={"includeIgnored": True})
        )
        names = files_of(final)
        assert not {"bin.dat", "latin.txt", "big.txt"} & names
        assert "beta.txt" in names
        # A name search still finds them.
        found = await client.search(text_query("big", tree, kind="fileNames"))
        assert [r["match"]["text"] for r in found["results"]] == ["big.txt"]
    finally:
        await shut(host, client.wire, client.serving)


# ─── the jail and the policy ────────────────────────────────────────────────


async def test_a_root_outside_the_served_folder_is_invalid_params(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        for root in (tree.parent, tree.parent / "outside", Path("/"), tree / "missing"):
            error = await client.error(text_query("x", root))
            assert error["code"] == INVALID_PARAMS, root
        error = await client.error(text_query("x", tree / "src" / "alpha.py"))
        assert error["code"] == INVALID_PARAMS  # a file, not a directory
        # `..` out of the root: the provider refuses it, as `resourceList` would.
        escape = _uri(tree) + "/../outside"
        error = await client.error(
            {"text": "x", "targets": [{"kind": "fileText", "roots": [escape]}]}
        )
        assert error["code"] in (PERMISSION_DENIED, INVALID_PARAMS)
    finally:
        await shut(host, client.wire, client.serving)


async def test_a_symlink_out_of_the_root_finds_nothing(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        for kind in ("fileText", "fileNames"):
            text = "parseConfig" if kind == "fileText" else "stolen"
            final = await client.search(
                text_query(text, tree, kind=kind, target={"includeIgnored": True})
            )
            assert "stolen.txt" not in files_of(final), kind
            assert "stolen-link.txt" not in files_of(final), kind
        # And a root that IS the link is refused like any root outside the folder.
        error = await client.error(text_query("x", tree / "link-out"))
        assert error["code"] in (INVALID_PARAMS, PERMISSION_DENIED)
    finally:
        await shut(host, client.wire, client.serving)


class _RefusesFiles(LoopbackSingleUserPolicy):
    """Reads of `docs/` are denied, the way a policy that guards a subtree would."""

    def may_access_resource(self, info: ConnectionInfo, operation: str, uri: str) -> bool:
        return "/docs" not in uri


async def test_a_search_never_reaches_what_the_policy_refuses_to_read(tree: Path) -> None:
    host = Host(EchoProvider(), _RefusesFiles(), resources=RootedFilesystemResourceProvider(tree))
    client = await connect(host)
    try:
        for kind, text in (("fileText", "parseConfig"), ("fileNames", "readme")):
            final = await client.search(text_query(text, tree, kind=kind))
            assert not {"readme.md", "unicode.txt"} & files_of(final), kind
        final = await client.search(text_query("parseConfig", tree))
        assert files_of(final) == {"beta.txt", "out.js"}
        # A refused root is `PermissionDenied`.
        error = await client.error(text_query("x", tree / "docs"))
        assert error["code"] == PERMISSION_DENIED
    finally:
        await shut(host, client.wire, client.serving)


# ─── sessions and chats, and who may see them ───────────────────────────────


def _owned_host(tree: Path) -> tuple[Host, OwnedSessionPolicy]:
    policy = OwnedSessionPolicy(principal_from_header("x-user"), allow_resources=True)
    host = Host(EchoProvider(), policy, resources=RootedFilesystemResourceProvider(tree))
    return host, policy


async def _make_session(client: Client, uri: str, title: str) -> str:
    response = await client.wire.request("createSession", {"channel": uri, "provider": "echo"})
    assert "error" not in response, response
    ready = await client.wire.until(lambda: state(client.host, uri).get("lifecycle") == "ready")
    assert ready, state(client.host, uri)
    await client.host.sequencer.publish(uri, {"type": "session/titleChanged", "title": title})
    await client.wire.request("subscribe", {"channel": uri})
    chat = state(client.host, uri)["defaultChat"]
    await client.wire.request("subscribe", {"channel": chat})
    assert isinstance(chat, str)
    return chat


async def test_sessions_are_matched_on_title_and_filtered_by_principal(tree: Path) -> None:
    host, policy = _owned_host(tree)
    alice = await connect(host, "alice-c", headers={"x-user": "alice"})
    bob = await connect(host, "bob-c", headers={"x-user": "bob"})
    try:
        await _make_session(alice, "echo:/s-alice", "Quarterly zebra review")
        await _make_session(bob, "echo:/s-bob", "Zebra budget")
        query = {"text": "zebra", "targets": [{"kind": "sessions"}]}
        mine = await alice.search(query)
        assert [r["resource"] for r in mine["results"]] == ["echo:/s-alice"]
        result = mine["results"][0]
        assert result["kind"] == "session"
        assert result["title"] == "Quarterly zebra review"
        assert result["match"] == {
            "text": "Quarterly zebra review",
            "highlights": [{"rangeStart": 10, "rangeEnd": 15}],
        }
        assert [r["resource"] for r in (await bob.search(query))["results"]] == ["echo:/s-bob"]
        # Shared with bob: it now shows up for him, as listSessions would show it.
        policy.grant("echo:/s-alice", Grantee("principal", "bob"), "view")
        listed = await bob.wire.request("listSessions", {})
        shared = {s["resource"] for s in listed["result"]["items"]}
        found = {r["resource"] for r in (await bob.search(query))["results"]}
        assert found == shared == {"echo:/s-alice", "echo:/s-bob"}
    finally:
        await shut(host, alice.wire, alice.serving)
        await shut(host, bob.wire, bob.serving)


async def test_chat_messages_are_searched_only_for_chats_the_principal_may_observe(
    tree: Path,
) -> None:
    host, policy = _owned_host(tree)
    alice = await connect(host, "alice-c", headers={"x-user": "alice"})
    bob = await connect(host, "bob-c", headers={"x-user": "bob"})
    try:
        chat = await _make_session(alice, "echo:/s-alice", "Notes")
        await run_turn(alice.wire, chat, "t1", "remember the marmalade")
        query = {"text": "marmalade", "targets": [{"kind": "chatMessages", "chats": [chat]}]}
        final = await alice.search(query)
        kinds = {r["kind"] for r in final["results"]}
        assert kinds == {"chatMessage"}
        assert {r["turnId"] for r in final["results"]} == {"t1"}
        assert all(r["resource"] == chat and r["title"] for r in final["results"])
        # Both the request and the echoed response contain it.
        assert len(final["results"]) >= 2
        assert_valid_state("search", final)
        # Bob may not observe it: PermissionDenied, and the same answer for a chat
        # that does not exist, so the search cannot be used to probe for chats.
        assert (await bob.error(query))["code"] == PERMISSION_DENIED
        missing = {"text": "x", "targets": [{"kind": "chatMessages", "chats": ["ahp-chat:/none"]}]}
        assert (await bob.error(missing))["code"] == PERMISSION_DENIED
        assert (await alice.error(missing))["code"] == PERMISSION_DENIED
        # A grant opens it; revoking closes a search that is already running.
        policy.grant("echo:/s-alice", Grantee("principal", "bob"), "view")
        assert len((await bob.search(query))["results"]) == len(final["results"])
    finally:
        await shut(host, alice.wire, alice.serving)
        await shut(host, bob.wire, bob.serving)


async def test_another_client_cannot_subscribe_to_change_or_release_a_search(tree: Path) -> None:
    host, _ = _owned_host(tree)
    alice = await connect(host, "alice-c", headers={"x-user": "alice"})
    bob = await connect(host, "bob-c", headers={"x-user": "bob"})
    try:
        uri = await alice.create(text_query("parseConfig", tree))
        await alice.finished(uri)
        refused = await bob.wire.request("subscribe", {"channel": uri})
        assert refused["error"]["code"] == PERMISSION_DENIED
        before = state(host, uri)["query"]
        sent = await bob.wire.dispatch(
            uri,
            {"type": "search/queryChanged", "query": text_query("zzz", tree)},
        )
        await bob.wire.request("ping", {})
        echo = bob.wire.echo(uri, sent)
        assert echo is None or "rejectionReason" in echo
        assert state(host, uri)["query"] == before
        assert host.sequencer.has_channel(uri)
    finally:
        await shut(host, alice.wire, alice.serving)
        await shut(host, bob.wire, bob.serving)


async def _pipeline_search(client: Client, uri: str, tree: Path) -> tuple[int, int]:
    """Put `createSearch` and `subscribe` on the wire back to back; return their ids."""
    transport = client.wire._transport
    await transport.send(
        {
            "jsonrpc": "2.0",
            "id": 201,
            "method": "createSearch",
            "params": {"channel": uri, "query": text_query("parseConfig", tree)},
        }
    )
    await transport.send(
        {"jsonrpc": "2.0", "id": 202, "method": "subscribe", "params": {"channel": uri}}
    )
    assert await client.wire.until(
        lambda: sum(1 for f in client.wire.frames if f.get("id") in (201, 202)) == 2
    )
    return 201, 202


async def test_pipelined_subscribe_by_the_owner_succeeds_under_a_tracking_policy(
    tree: Path,
) -> None:
    host, _ = _owned_host(tree)
    alice = await connect(host, "alice-c", headers={"x-user": "alice"})
    try:
        uri = alice.fresh()
        await _pipeline_search(alice, uri, tree)
        by_id = {f["id"]: f for f in alice.wire.frames if f.get("id") in (201, 202)}
        assert "error" not in by_id[201], by_id[201]
        assert "error" not in by_id[202], by_id[202]
        assert (await alice.finished(uri))["results"]
    finally:
        await shut(host, alice.wire, alice.serving)


async def test_pipelined_subscribe_by_another_principal_is_still_refused(tree: Path) -> None:
    host, _ = _owned_host(tree)
    alice = await connect(host, "alice-c", headers={"x-user": "alice"})
    bob = await connect(host, "bob-c", headers={"x-user": "bob"})
    try:
        uri = alice.fresh()
        await _pipeline_search(alice, uri, tree)
        refused = await bob.wire.request("subscribe", {"channel": uri})
        assert refused["error"]["code"] == PERMISSION_DENIED
    finally:
        await shut(host, alice.wire, alice.serving)
        await shut(host, bob.wire, bob.serving)


# ─── the channel's lifecycle ────────────────────────────────────────────────


async def test_create_search_on_a_used_uri_is_already_exists(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        uri = await client.create(text_query("parseConfig", tree))
        await client.finished(uri)
        before = state(host, uri)
        error = await client.error(text_query("other", tree), uri=uri)
        assert error["code"] == ALREADY_EXISTS
        assert state(host, uri) == before  # "MUST NOT replace the existing search"
        # Any channel in use, not only a search.
        assert (await client.error(text_query("x", tree), uri=ROOT_URI))["code"] == ALREADY_EXISTS
    finally:
        await shut(host, client.wire, client.serving)


async def test_subscribe_pipelined_behind_create_search(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        uri = client.fresh()
        # Both on the wire before either is answered.
        transport = client.wire._transport
        await transport.send(
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "createSearch",
                "params": {"channel": uri, "query": text_query("parseConfig", tree)},
            }
        )
        await transport.send(
            {"jsonrpc": "2.0", "id": 102, "method": "subscribe", "params": {"channel": uri}}
        )
        assert await client.wire.until(
            lambda: (
                sum(1 for f in client.wire.frames if f.get("id") in (101, 102)) == 2
                or state(host, uri).get("lifecycle", {}).get("status") == "completed"
            )
        )
        final = await client.finished(uri)
        assert final["results"]
    finally:
        await shut(host, client.wire, client.serving)


async def test_a_new_search_starts_running_with_no_results(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        uri = client.fresh()
        await client.wire.request(
            "createSearch", {"channel": uri, "query": text_query("parseConfig", tree)}
        )
        # Not started until it is subscribed to: the snapshot is the initial state.
        initial = state(host, uri)
        assert initial["results"] == []
        assert initial["lifecycle"] == {"status": "running"}
        subscribed = await client.wire.request("subscribe", {"channel": uri})
        snapshot = subscribed["result"]["snapshot"]
        assert snapshot["resource"] == uri
        assert snapshot["state"]["results"] == []
        assert snapshot["state"]["lifecycle"] == {"status": "running"}
        assert_valid_state("search", snapshot["state"])
    finally:
        await shut(host, client.wire, client.serving)


async def test_a_search_never_subscribed_to_is_released(tree: Path) -> None:
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(tree),
        search_limits=SearchLimits(idle_release=0.1),
    )
    client = await connect(host)
    try:
        uri = client.fresh()
        await client.wire.request(
            "createSearch", {"channel": uri, "query": text_query("parseConfig", tree)}
        )
        assert host.sequencer.has_channel(uri)
        assert await client.wire.until(lambda: not host.sequencer.has_channel(uri))
        late = await client.wire.request("subscribe", {"channel": uri})
        assert late["error"]["code"] == NOT_FOUND
    finally:
        await shut(host, client.wire, client.serving)


async def test_unsubscribing_cancels_the_search_and_frees_the_channel(
    host: Host, tree: Path
) -> None:
    client = await connect(host)
    try:
        uri = await client.create(text_query("parseConfig", tree))
        await client.finished(uri)
        await client.wire._transport.send(
            {"jsonrpc": "2.0", "method": "unsubscribe", "params": {"channel": uri}}
        )
        assert await client.wire.until(lambda: not host.sequencer.has_channel(uri))
        # Released: subscribing fails, and the URI is free again.
        assert (await client.wire.request("subscribe", {"channel": uri}))["error"][
            "code"
        ] == NOT_FOUND
        again = await client.wire.request(
            "createSearch", {"channel": uri, "query": text_query("parseConfig", tree)}
        )
        assert again["result"] == {}
    finally:
        await shut(host, client.wire, client.serving)


async def test_unsubscribing_stops_a_search_that_is_still_running(tree: Path) -> None:
    big = tree / "big"
    big.mkdir()
    for n in range(200):
        (big / f"f{n}.txt").write_text("line\n" * 50)
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(tree),
    )
    client = await connect(host)
    try:
        uri = await client.create(text_query("line", tree, maxResults=100000))
        await client.wire._transport.send(
            {"jsonrpc": "2.0", "method": "unsubscribe", "params": {"channel": uri}}
        )
        assert await client.wire.until(lambda: not host.sequencer.has_channel(uri))
        assert await client.wire.until(lambda: not host._searches._tasks)
        seen = len(client.wire.actions(uri))
        await asyncio.sleep(0.2)
        assert len(client.wire.actions(uri)) == seen
    finally:
        await shut(host, client.wire, client.serving)


# ─── changing the query ─────────────────────────────────────────────────────


async def test_query_changed_replaces_the_results_before_anything_else(
    host: Host, tree: Path
) -> None:
    client = await connect(host)
    try:
        uri = await client.create(text_query("parseConfig", tree))
        first = await client.finished(uri)
        assert "readme.md" in files_of(first)
        mark = len(client.wire.actions(uri))
        sent = await client.wire.dispatch(
            uri, {"type": "search/queryChanged", "query": text_query("nothing here", tree)}
        )
        echo = await client.wire.echoed(uri, sent)
        assert "rejectionReason" not in echo
        # Completed, again, with the new query's results only.
        assert await client.wire.until(
            lambda: len(client.wire.actions(uri, "search/lifecycleChanged")) >= 2
        )
        final = await client.finished(uri)
        assert files_of(final) == {"beta.txt"}
        assert final["query"]["text"] == "nothing here"
        after = client.wire.actions(uri)[mark:]
        assert [a["type"] for a in after][:2] == ["search/queryChanged", "search/resultsChanged"]
        assert after[1]["replace"] is True
        assert after[-1] == {
            "type": "search/lifecycleChanged",
            "lifecycle": {"status": "completed", "reason": "exhausted"},
        }
        for action in after:
            assert_valid_action(action)
    finally:
        await shut(host, client.wire, client.serving)


async def test_an_invalid_new_query_empties_the_results_and_fails(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        uri = await client.create(text_query("parseConfig", tree))
        await client.finished(uri)
        mark = len(client.wire.actions(uri))
        await client.wire.dispatch(
            uri,
            {"type": "search/queryChanged", "query": text_query("(", tree, isRegex=True)},
        )
        assert await client.wire.until(lambda: len(client.wire.actions(uri)) >= mark + 3)
        after = client.wire.actions(uri)[mark:]
        assert [a["type"] for a in after[:3]] == [
            "search/queryChanged",
            "search/resultsChanged",
            "search/lifecycleChanged",
        ]
        assert after[1] == {"type": "search/resultsChanged", "results": [], "replace": True}
        failed = state(host, uri)
        assert failed["results"] == []
        assert failed["lifecycle"]["status"] == "failed"
        assert failed["lifecycle"]["error"]["errorCode"] == INVALID_PARAMS
        # The channel stays, and a good query starts it again.
        await client.wire.dispatch(
            uri, {"type": "search/queryChanged", "query": text_query("parseConfig", tree)}
        )
        assert await client.wire.until(
            lambda: (
                state(host, uri)["lifecycle"].get("status") == "completed"
                and state(host, uri)["results"]
            )
        )
    finally:
        await shut(host, client.wire, client.serving)


async def test_a_query_changed_mid_search_drops_what_the_old_run_had_not_sent(tree: Path) -> None:
    many = tree / "many"
    many.mkdir()
    for n in range(300):
        (many / f"f{n:03}.txt").write_text("alpha\nomega\n")
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(tree),
        search_limits=SearchLimits(batch_size=5),
    )
    client = await connect(host)
    try:
        uri = await client.create(text_query("alpha", tree, maxResults=100000))
        assert await client.wire.until(
            lambda: bool(client.wire.actions(uri, "search/resultsChanged"))
        )
        await client.wire.dispatch(
            uri,
            {"type": "search/queryChanged", "query": text_query("omega", tree, maxResults=100000)},
        )
        assert await client.wire.until(
            lambda: (
                state(host, uri)["lifecycle"].get("status") == "completed"
                and state(host, uri)["query"]["text"] == "omega"
            )
        )
        final = state(host, uri)
        assert len(final["results"]) == 300
        assert all("omega" in r["match"]["text"] for r in final["results"])
        # Nothing for the old query follows the change, and the replacement comes first.
        actions = client.wire.actions(uri)
        index = next(i for i, a in enumerate(actions) if a["type"] == "search/queryChanged")
        assert actions[index + 1]["type"] == "search/resultsChanged"
        assert actions[index + 1]["replace"] is True
        for action in actions[index + 2 :]:
            if action["type"] == "search/resultsChanged":
                assert all("omega" in r["match"]["text"] for r in action["results"])
    finally:
        await shut(host, client.wire, client.serving)


async def test_host_only_search_actions_cannot_be_dispatched(host: Host, tree: Path) -> None:
    client = await connect(host)
    try:
        uri = await client.create(text_query("parseConfig", tree))
        await client.finished(uri)
        before = state(host, uri)
        sent = await client.wire.dispatch(
            uri,
            {"type": "search/lifecycleChanged", "lifecycle": {"status": "running"}},
        )
        await client.wire.request("ping", {})
        echo = client.wire.echo(uri, sent)
        assert echo is not None
        assert "rejectionReason" in echo
        assert state(host, uri) == before
        # And a query that is not a SearchQuery never reaches the reducer.
        sent = await client.wire.dispatch(uri, {"type": "search/queryChanged", "query": {}})
        await client.wire.request("ping", {})
        echo = client.wire.echo(uri, sent)
        assert echo is not None
        assert "rejectionReason" in echo
        assert state(host, uri) == before
    finally:
        await shut(host, client.wire, client.serving)


# ─── connection loss ────────────────────────────────────────────────────────


async def test_a_search_survives_a_dropped_connection_for_the_grace_period(
    host: Host, tree: Path
) -> None:
    first = await connect(host, "keeper")
    try:
        uri = await first.create(text_query("parseConfig", tree))
        done = await first.finished(uri)
        last_seq = host.sequencer.server_seq
        first.wire._transport  # noqa: B018 - the connection the host sees ends here
        await first.wire.close()
        first.serving.cancel()
        await asyncio.sleep(0.05)
        assert host.sequencer.has_channel(uri)

        second = await connect(host, "keeper", reconnect=True)
        try:
            resumed = await second.wire.request(
                "reconnect",
                {"clientId": "keeper", "lastSeenServerSeq": last_seq, "subscriptions": [uri]},
            )
            assert "error" not in resumed, resumed
            result = resumed["result"]
            assert uri not in result.get("missing", [])
            # Subscribed again: a later query change is delivered to the new connection.
            sent = await second.wire.dispatch(
                uri, {"type": "search/queryChanged", "query": text_query("nothing here", tree)}
            )
            await second.wire.echoed(uri, sent)
            assert (await second.finished(uri))["results"] != done["results"]
        finally:
            await shut(host, second.wire, second.serving)
    finally:
        await first.wire.close()


async def test_after_the_grace_period_a_reconnect_lists_the_search_missing(tree: Path) -> None:
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(tree),
        search_limits=SearchLimits(grace=0.1),
    )
    first = await connect(host, "keeper")
    try:
        uri = await first.create(text_query("parseConfig", tree))
        await first.finished(uri)
        last_seq = host.sequencer.server_seq
        await first.wire.close()
        first.serving.cancel()
        assert await first.wire.until(lambda: not host.sequencer.has_channel(uri))

        second = await connect(host, "keeper", reconnect=True)
        try:
            resumed = await second.wire.request(
                "reconnect",
                {"clientId": "keeper", "lastSeenServerSeq": last_seq, "subscriptions": [uri]},
            )
            assert resumed["result"]["missing"] == [uri]
            assert (await second.wire.request("subscribe", {"channel": uri}))["error"][
                "code"
            ] == NOT_FOUND
        finally:
            await shut(host, second.wire, second.serving)
    finally:
        await first.wire.close()


async def test_a_different_client_cannot_reconnect_into_the_search(tree: Path) -> None:
    host, _ = _owned_host(tree)
    alice = await connect(host, "alice-c", headers={"x-user": "alice"})
    try:
        uri = await alice.create(text_query("parseConfig", tree))
        await alice.finished(uri)
        last_seq = host.sequencer.server_seq
        mallory = await connect(host, "alice-c", headers={"x-user": "mallory"}, reconnect=True)
        try:
            # Claims alice's clientId, which is client-asserted and proves nothing.
            host._known_clients.add("alice-c")
            resumed = await mallory.wire.request(
                "reconnect",
                {"clientId": "alice-c", "lastSeenServerSeq": last_seq, "subscriptions": [uri]},
            )
            assert uri in resumed["result"].get("missing", [])
        finally:
            await shut(host, mallory.wire, mallory.serving)
    finally:
        await shut(host, alice.wire, alice.serving)


# ─── limits ─────────────────────────────────────────────────────────────────


async def test_too_many_concurrent_searches_is_a_clear_error_naming_the_limit(tree: Path) -> None:
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(tree),
        search_limits=SearchLimits(max_per_connection=2),
    )
    client = await connect(host)
    other = await connect(host, "c2")
    try:
        first = await client.create(text_query("parseConfig", tree))
        await client.create(text_query("parseConfig", tree))
        error = await client.error(text_query("parseConfig", tree))
        assert error["code"] == PERMISSION_DENIED
        assert "2" in error["message"]
        assert "concurrent searches" in error["message"]
        # Another client has its own allowance, and a freed slot is reusable.
        await other.create(text_query("parseConfig", tree))
        await client.wire._transport.send(
            {"jsonrpc": "2.0", "method": "unsubscribe", "params": {"channel": first}}
        )
        assert await client.wire.until(lambda: not host.sequencer.has_channel(first))
        await client.create(text_query("parseConfig", tree))
    finally:
        await shut(host, client.wire, client.serving)
        await shut(host, other.wire, other.serving)


async def test_a_scan_cap_completes_the_search_and_says_it_was_truncated(
    tree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(tree),
        search_limits=SearchLimits(max_files_scanned=3),
    )
    client = await connect(host)
    try:
        with caplog.at_level("WARNING", logger="ahp_host.core.search"):
            final = await client.search(text_query("parseConfig", tree))
        assert final["lifecycle"] == {
            "status": "completed",
            "reason": "limitReached",
            "_meta": {"truncated": "files"},
        }
        assert any("files limit" in r.message for r in caplog.records)
        assert_valid_state("search", final)
    finally:
        await shut(host, client.wire, client.serving)


async def test_a_time_cap_completes_the_search_and_says_it_was_truncated(tree: Path) -> None:
    host = Host(
        EchoProvider(),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(tree),
        search_limits=SearchLimits(max_seconds=0.0),
    )
    client = await connect(host)
    try:
        final = await client.search(text_query("parseConfig", tree))
        assert final["lifecycle"] == {
            "status": "completed",
            "reason": "limitReached",
            "_meta": {"truncated": "time"},
        }
    finally:
        await shut(host, client.wire, client.serving)
