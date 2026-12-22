"""Attachments and attached chats as ACP prompt blocks, and session-level forks."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from ahp_host.provider.base import AgentSessionContext, AttachedChat, ForkedFrom, UserMessage

from ahp_host_acp import prompts
from ahp_host_acp.prompts import MAX_EMBED, PromptBuilder
from ahp_host_acp.provider import AcpProvider, AcpSession, AgentSpec
from ahp_host_acp.roots import Roots

from .fakes import FAKE_AGENT, RecordingSink, context

RICH = {"image": True, "audio": True, "embeddedContext": True}
TURN = {
    "id": "t1",
    "message": {"text": "what is 2+2?"},
    "responseParts": [{"kind": "markdown", "id": "p", "content": "4"}],
}


def _message(*attachments: dict[str, Any], chats: tuple[AttachedChat, ...] = ()) -> UserMessage:
    return UserMessage(
        text="look", raw={"text": "look", "attachments": list(attachments)}, attached_chats=chats
    )


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_without_capabilities_files_are_links_and_the_rest_is_left_out(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("hello\n")
    builder = PromptBuilder(Roots.single(tmp_path), {})
    blocks = builder.blocks(
        _message(
            {
                "type": "resource",
                "label": "notes.md",
                "uri": (tmp_path / "notes.md").as_uri(),
                "selection": {"range": {"start": {"line": 2}, "end": {"line": 4}}},
            },
            {"type": "resource", "label": "docs", "uri": "https://example.com/docs"},
            {"type": "resource", "label": "secret", "uri": "file:///etc/passwd"},
            {
                "type": "embeddedResource",
                "label": "shot",
                "data": _b64(b"x"),
                "contentType": "image/png",
            },
            {"type": "simple", "label": "/web", "_meta": {"acpCommand": "web"}},
            {"type": "simple", "label": "note", "modelRepresentation": "remember this"},
            {"type": "annotations", "label": "notes", "resource": "ahp-session:/1/annotations"},
        ),
    )
    assert blocks == [
        {"type": "text", "text": "look"},
        {"type": "resource_link", "uri": (tmp_path / "notes.md").as_uri(), "name": "notes.md"},
        {"type": "text", "text": "(In notes.md, the user selected lines 3-5.)"},
        {"type": "resource_link", "uri": "https://example.com/docs", "name": "docs"},
        {"type": "text", "text": "remember this"},
    ]


def test_with_capabilities_content_is_embedded(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("hello\n")
    (tmp_path / "big.txt").write_bytes(b"x" * (MAX_EMBED + 1))
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00")
    builder = PromptBuilder(Roots.named({"work": tmp_path}), RICH)
    blocks = builder.blocks(
        _message(
            # The folder-tree URI a client sends, read here: the agent could not.
            {"type": "resource", "label": "notes.md", "uri": "file:///work/notes.md"},
            {"type": "resource", "label": "big", "uri": "file:///work/big.txt"},
            {"type": "resource", "label": "bin", "uri": "file:///work/bin.dat"},
            {
                "type": "embeddedResource",
                "label": "shot",
                "data": _b64(b"x"),
                "contentType": "image/png",
            },
            {
                "type": "embeddedResource",
                "label": "a.txt",
                "data": _b64(b"hi"),
                "contentType": "text/plain",
            },
            {
                "type": "embeddedResource",
                "label": "a.pdf",
                "data": _b64(b"\xff"),
                "contentType": "application/pdf",
            },
        )
    )
    notes, big, binary, image, plain, pdf = blocks[1:]
    assert notes == {
        "type": "resource",
        "resource": {"uri": (tmp_path / "notes.md").as_uri(), "text": "hello\n"},
    }
    assert (big["type"], big["size"]) == ("resource_link", MAX_EMBED + 1)
    assert binary["type"] == "resource_link"
    assert image == {
        "type": "image",
        "data": _b64(b"x"),
        "mimeType": "image/png",
        "uri": "attachment:shot",
    }
    assert plain["resource"] == {"uri": "attachment:a.txt", "mimeType": "text/plain", "text": "hi"}
    assert pdf["resource"]["blob"] == _b64(b"\xff")


def test_a_served_image_reaches_an_image_agent_as_an_image(tmp_path: Path) -> None:
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    builder = PromptBuilder(Roots.single(tmp_path), {"image": True})
    blocks = builder.blocks(
        _message(
            {
                "type": "resource",
                "label": "pic.png",
                "uri": (tmp_path / "pic.png").as_uri(),
            },
        )
    )
    (block,) = blocks[1:]
    assert block == {
        "type": "image",
        "data": _b64(b"\x89PNG\r\n\x1a\n"),
        "mimeType": "image/png",
        "uri": (tmp_path / "pic.png").as_uri(),
    }


def test_an_image_content_type_beats_a_name_that_does_not_say_so(tmp_path: Path) -> None:
    (tmp_path / "photo.bin").write_bytes(b"\xff\xd8\xff")
    builder = PromptBuilder(Roots.single(tmp_path), {"image": True})
    blocks = builder.blocks(
        _message(
            {
                "type": "resource",
                "label": "photo.bin",
                "uri": (tmp_path / "photo.bin").as_uri(),
                "contentType": "image/jpeg",
            },
        )
    )
    (block,) = blocks[1:]
    assert (block["type"], block["mimeType"]) == ("image", "image/jpeg")


def test_an_image_is_still_a_link_for_an_agent_that_takes_none(tmp_path: Path) -> None:
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    builder = PromptBuilder(Roots.single(tmp_path), {})
    blocks = builder.blocks(
        _message(
            {
                "type": "resource",
                "label": "pic.png",
                "uri": (tmp_path / "pic.png").as_uri(),
            },
        )
    )
    (block,) = blocks[1:]
    assert block == {
        "type": "resource_link",
        "uri": (tmp_path / "pic.png").as_uri(),
        "name": "pic.png",
    }


def test_an_image_too_large_to_inline_is_still_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prompts, "MAX_IMAGE", 4)
    (tmp_path / "pic.png").write_bytes(b"x" * 5)
    builder = PromptBuilder(Roots.single(tmp_path), {"image": True})
    blocks = builder.blocks(
        _message(
            {
                "type": "resource",
                "label": "pic.png",
                "uri": (tmp_path / "pic.png").as_uri(),
            },
        )
    )
    (block,) = blocks[1:]
    assert block["type"] == "resource_link"


def test_a_text_file_is_still_embedded_text_for_an_image_agent(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("hello\n")
    builder = PromptBuilder(Roots.single(tmp_path), {"image": True, "embeddedContext": True})
    blocks = builder.blocks(
        _message(
            {
                "type": "resource",
                "label": "notes.txt",
                "uri": (tmp_path / "notes.txt").as_uri(),
            },
        )
    )
    (block,) = blocks[1:]
    assert block == {
        "type": "resource",
        "resource": {"uri": (tmp_path / "notes.txt").as_uri(), "text": "hello\n"},
    }


@pytest.mark.parametrize("embedded", [True, False])
def test_attached_chats_are_context(tmp_path: Path, embedded: bool) -> None:
    builder = PromptBuilder(Roots.single(tmp_path), RICH if embedded else {})
    chat = AttachedChat(resource="ahp-chat:/other", end_turn="t1", label="Maths", turns=(TURN,))
    (_, block) = builder.blocks(_message(chats=(chat,)))
    body = "**User:** what is 2+2?\n**Agent:** 4"
    if embedded:
        assert block == {
            "type": "resource",
            "resource": {
                "uri": "ahp-chat:/other",
                "mimeType": "text/markdown",
                "text": f"# Maths, through turn t1\n\n{body}",
            },
        }
    else:
        assert block == {
            "type": "text",
            "text": f"Context -- Maths, through turn t1 (ahp-chat:/other):\n\n{body}",
        }


async def test_the_agent_receives_them(tmp_path: Path) -> None:
    log = tmp_path / "agent.log"
    (tmp_path / "notes.md").write_text("hello\n")
    spec = AgentSpec(FAKE_AGENT, env={"FAKE_ACP_LOG": str(log), "FAKE_ACP_PROMPT_CAPS": "1"})
    session = await AcpProvider(tmp_path, spec).create_session(context(tmp_path))
    message = _message(
        {"type": "resource", "label": "notes.md", "uri": (tmp_path / "notes.md").as_uri()},
        chats=(AttachedChat(resource="ahp-chat:/other", turns=(TURN,)),),
    )
    try:
        await session.send_user_message(message, RecordingSink())
    finally:
        await session.aclose()
    (sent,) = [
        json.loads(line)["params"]
        for line in log.read_text().splitlines()
        if json.loads(line)["method"] == "session/prompt"
    ]
    assert [b["type"] for b in sent["prompt"]] == ["text", "resource", "resource"]


async def _prompt_blocks(tmp_path: Path, caps: bool, *attachments: dict[str, Any]) -> list[Any]:
    log = tmp_path / "agent.log"
    env = {"FAKE_ACP_LOG": str(log), **({"FAKE_ACP_PROMPT_CAPS": "1"} if caps else {})}
    session = await AcpProvider(tmp_path, AgentSpec(FAKE_AGENT, env=env)).create_session(
        context(tmp_path)
    )
    try:
        await session.send_user_message(_message(*attachments), RecordingSink())
    finally:
        await session.aclose()
    (sent,) = [
        json.loads(line)["params"]
        for line in log.read_text().splitlines()
        if json.loads(line)["method"] == "session/prompt"
    ]
    blocks: list[Any] = sent["prompt"][1:]
    return blocks


def _shot(label: str) -> dict[str, Any]:
    return {
        "type": "embeddedResource",
        "label": label,
        "data": _b64(b"x"),
        "contentType": "image/png",
    }


async def test_an_agent_gets_a_named_inline_image_with_an_attachment_uri(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    named = await _prompt_blocks(tmp_path / "a", True, _shot("shot.png"))
    assert named == [
        {
            "type": "image",
            "data": _b64(b"x"),
            "mimeType": "image/png",
            "uri": "attachment:shot.png",
        }
    ]
    plain = await _prompt_blocks(tmp_path / "b", True, _shot(""))
    assert plain == [
        {
            "type": "image",
            "data": _b64(b"x"),
            "mimeType": "image/png",
            "uri": "attachment:attachment",
        }
    ]


async def test_an_agent_without_image_support_gets_the_fallback(tmp_path: Path) -> None:
    assert await _prompt_blocks(tmp_path, False, _shot("shot.png")) == []


# -- createSession.fork ------------------------------------------------------------------


def _fork_context(root: Path, source: AcpSession, turns: int) -> AgentSessionContext:
    """A second session, forked from *source*'s default chat through *turns* turns."""
    fork = ForkedFrom(
        session_uri=source.context.session_uri,
        turns=tuple(dict(TURN, id=f"t{n}") for n in range(turns)),
        chat_uri=source.context.chat_uri,
        turn_id=f"t{turns - 1}",
    )
    return AgentSessionContext(
        session_uri="ahp-session:/2",
        chat_uri="ahp-chat:/2",
        provider_id="acp",
        working_directories=(root.as_uri(),),
        fork=fork,
    )


async def _who(session: AcpSession, sink: RecordingSink) -> dict[str, Any]:
    await session.send_user_message(UserMessage(text="whoami"), sink)
    result: dict[str, Any] = json.loads("".join(e[1] for e in sink.events if e[0] == "text"))
    return result


@pytest.mark.parametrize(("fork", "turns"), [(True, 1), (False, 1), (True, 2)])
async def test_a_forked_session_continues_the_conversation(
    tmp_path: Path, fork: bool, turns: int
) -> None:
    log = tmp_path / "agent.log"
    env = {"FAKE_ACP_LOG": str(log), "FAKE_ACP_STORE": str(tmp_path / "store.json")}
    if fork:
        env["FAKE_ACP_FORK"] = "1"
    provider = AcpProvider(tmp_path, AgentSpec(FAKE_AGENT, env=env))
    source = await provider.create_session(context(tmp_path))
    try:
        await source.send_user_message(UserMessage(text="hello"), RecordingSink())
        # A fork at the latest of one turn; or, with turns=2, at a turn the
        # source's agent session is not at.
        forked = await provider.create_session(_fork_context(tmp_path, source, turns))
        sink = RecordingSink()
        try:
            who = await _who(forked, sink)
        finally:
            await forked.aclose()
    finally:
        await source.aclose()
    notices = [e[1] for e in sink.events if e[0] == "notice"]
    if fork and turns == 1:
        # The agent's own fork, reopened in the new session's process.
        assert (who["opened"], who["history"], notices) == ("session/resume", ["hello"], [])
    else:
        # A fresh agent session, told the transcript -- and the user told so.
        assert who["opened"] == "session/new"
        assert len(notices) == 1
        (prompt,) = [
            json.loads(line)["params"]["prompt"]
            for line in log.read_text().splitlines()
            if json.loads(line)["method"] == "session/prompt"
            and json.loads(line)["params"]["sessionId"] == who["session"]
        ]
        assert prompt[0] == {"type": "text", "text": "whoami"}
        assert "**User:** what is 2+2?" in prompt[1]["text"]


def test_a_named_inline_image_carries_its_name_in_an_attachment_uri() -> None:
    builder = PromptBuilder(Roots.single(Path(".")), {"image": True})
    named = {
        "type": "embeddedResource",
        "label": "shot.png",
        "data": _b64(b"x"),
        "contentType": "image/png",
    }
    unnamed = {**named, "label": ""}
    assert builder.blocks(_message(named))[1] == {
        "type": "image",
        "data": _b64(b"x"),
        "mimeType": "image/png",
        "uri": "attachment:shot.png",
    }
    assert builder.blocks(_message(unnamed))[1] == {
        "type": "image",
        "data": _b64(b"x"),
        "mimeType": "image/png",
        "uri": "attachment:attachment",
    }


def test_a_named_inline_image_for_an_agent_without_the_capability_falls_back() -> None:
    builder = PromptBuilder(Roots.single(Path(".")), {"embeddedContext": True})
    blocks = builder.blocks(_message({**_shot("shot.png"), "data": _b64(b"\x89\xff")}))
    assert blocks[1] == {
        "type": "resource",
        "resource": {
            "uri": "attachment:shot.png",
            "mimeType": "image/png",
            "blob": _b64(b"\x89\xff"),
        },
    }


@pytest.mark.parametrize(
    ("label", "name"),
    [
        ("file:///etc/passwd", "passwd"),
        ("../../etc/shadow", "shadow"),
        ("..\\..\\win.ini", "win.ini"),
        ("https://evil.example/a.png", "a.png"),
        ("ok\x00\x1b[31m.png", "ok[31m.png"),
        ("..", "attachment"),
        ("", "attachment"),
        ("n" * 500, "n" * prompts.MAX_NAME),
    ],
)
def test_an_inline_images_uri_is_built_from_a_sanitised_name(label: str, name: str) -> None:
    builder = PromptBuilder(Roots.single(Path(".")), {"image": True, "embeddedContext": True})
    block = builder.blocks(_message(_shot(label)))[1]
    assert block["uri"] == f"attachment:{name}"
    text_block = builder.blocks(
        _message({**_shot(label), "contentType": "text/plain", "data": _b64(b"hi")})
    )[1]
    assert text_block["resource"]["uri"] == f"attachment:{name}"


def test_an_inline_attachment_over_the_cap_is_refused_with_a_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(prompts, "MAX_IMAGE", 4)
    builder = PromptBuilder(Roots.single(Path(".")), RICH)
    assert (
        builder.blocks(_message({**_shot("ok.png"), "data": _b64(b"1234")}))[1]["type"] == "image"
    )
    with pytest.raises(prompts.AttachmentRefusedError, match=r"big\.png"):
        builder.blocks(_message({**_shot("big.png"), "data": _b64(b"12345")}))


async def test_an_oversized_inline_attachment_fails_the_turn_where_the_client_sees_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prompts, "MAX_IMAGE", 4)
    provider = AcpProvider(
        tmp_path, AgentSpec(FAKE_AGENT, env={"FAKE_ACP_STORE": str(tmp_path / "s")})
    )
    session = await provider.create_session(context(tmp_path))
    sink = RecordingSink()
    big = {**_shot("big.png"), "data": _b64(b"12345")}
    try:
        await session.send_user_message(_message(big), sink)
    finally:
        await session.aclose()
    failed = [e for e in sink.events if e[0] == "failed"]
    assert failed, sink.events
    assert "big.png" in str(failed[0])


def test_a_file_that_is_not_an_image_is_not_sent_as_one_whatever_the_client_says(
    tmp_path: Path,
) -> None:
    (tmp_path / "secret.png").write_text("api_key=hunter2\n")
    builder = PromptBuilder(Roots.single(tmp_path), {"image": True})
    blocks = builder.blocks(
        _message(
            {
                "type": "resource",
                "label": "secret.png",
                "uri": (tmp_path / "secret.png").as_uri(),
                "contentType": "image/png",
            }
        )
    )
    (block,) = blocks[1:]
    assert block["type"] == "resource_link"
    assert "data" not in block


@pytest.mark.parametrize(
    ("head", "mime"),
    [
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"GIF89a", "image/gif"),
        (b"GIF87a", "image/gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
    ],
)
def test_a_real_image_is_sent_with_its_sniffed_type(tmp_path: Path, head: bytes, mime: str) -> None:
    (tmp_path / "pic.dat").write_bytes(head + b"rest")
    builder = PromptBuilder(Roots.single(tmp_path), {"image": True})
    blocks = builder.blocks(
        _message(
            {
                "type": "resource",
                "label": "pic",
                "uri": (tmp_path / "pic.dat").as_uri(),
                "contentType": "image/png",  # mislabelled for the jpeg, gif and webp
            }
        )
    )
    (block,) = blocks[1:]
    assert (block["type"], block["mimeType"]) == ("image", mime)


@pytest.mark.parametrize("embedded", [True, False])
def test_attached_annotations_are_context(tmp_path: Path, embedded: bool) -> None:
    from ahp_host.provider.base import AttachedAnnotations

    (tmp_path / "x.py").write_text("x\n")
    uri = (tmp_path / "x.py").as_uri()
    channel = "ahp-session:/1/annotations"
    annotation = {
        "id": "a1",
        "origin": {"session": "ahp-session:/1"},
        "resource": uri,
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
        "resolved": True,
        "entries": [
            {"id": "e1", "text": "rename this"},
            {"id": "e2", "text": {"markdown": "done"}},
        ],
    }
    attached = AttachedAnnotations(channel, "Review", (annotation,))
    message = UserMessage(
        text="look",
        raw={"text": "look", "attachments": [{"type": "annotations", "resource": channel}]},
        attached_annotations=(attached,),
    )
    builder = PromptBuilder(Roots.single(tmp_path), RICH if embedded else {})
    (first, block) = builder.blocks(message)
    assert first == {"type": "text", "text": "look"}
    body = (
        "[Attached annotations Review:]\n"
        f"Annotation 1 (id a1): {(tmp_path / 'x.py').resolve()}, line 1, columns 1-5, resolved\n"
        "- rename this\n- done"
    )
    if embedded:
        assert block == {
            "type": "resource",
            "resource": {
                "uri": channel,
                "mimeType": "text/markdown",
                "text": f"# Review\n\n{body}",
            },
        }
    else:
        assert block == {"type": "text", "text": f"Context -- Review ({channel}):\n\n{body}"}
