"""Plugins a client published into the session, loaded for Claude Code.

A client can publish plugins into a session (`SessionState.activeClients[].
customizations`), and an automation run carries captured copies of them. The
host reads them (`ReadsClientPlugins`); this module turns them into plugin
directories on this machine for ``ClaudeAgentOptions.plugins``.

**Security.** Client content must not run on this machine outside the approval
gate (`permissions.py`, `ClaudeSession._pre_tool_use`). Claude Code runs a
good deal of what a plugin carries on its own authority - hooks, MCP and LSP
servers, background monitors, a ``bin`` directory on the path, settings, and
the shell commands embedded in a skill or command body (the ``!`command```
form and fenced ``!`` blocks, run while the body is expanded) - so what is
loaded is an allowlist, never a blocklist:

* ``skills/<name>/SKILL.md`` with that skill's supporting files,
  ``commands/**/*.md`` and ``agents/**/*.md``. Nothing else is read, and the
  client's own manifest is not either: ``.claude-plugin/plugin.json`` is
  written here, holding a sanitised name and a fixed description.
* A markdown file's frontmatter is parsed strictly (`parse_frontmatter`: this
  package has no YAML library, and anything but simple scalars and, for an
  agent's ``tools``, a list is refused rather than guessed at) and only
  `ALLOWED_FIELDS` are written back, re-quoted. ``hooks``, ``allowed-tools``,
  ``mcpServers``, ``permissionMode`` and every other key never reach disk.
  An agent's ``tools`` is kept: the SDK documents it as the "array of allowed
  tool names" the agent may use, inheriting all of the parent's when omitted,
  so it can only narrow what the agent has, and a tool it names still goes
  through the gate. Only bare tool names are kept; a file with anything else
  in it is skipped, as dropping the list would widen the agent.
* A file containing an embedded shell command, detected conservatively
  (`has_embedded_shell`), is skipped.
* Supporting files are written as plain files (mode 0600, never executable);
  running one still goes through the gated Bash tool. A nested ``SKILL.md`` or
  a hidden directory among them is skipped: Claude Code may act on either.
* Every name taken from the client is a single plain path component
  (`name_problem`): no separator, ``..``, drive, space, non-ASCII character or
  Windows-reserved form. Files are created exclusively (never through an
  existing file or a symlink) inside a directory made for the purpose, and the
  client's own paths are only ever used as resource URIs to read from it.
* File count, file size, total size, depth and the number of plugins are
  bounded. Anything skipped for any reason is logged and named in the plugin's
  ``degraded`` load state; a plugin with nothing loadable is ``error``.

**Materialising.** A plugin is written to a temporary sibling and swapped into
place as ``<state>/plugins/<session>/<name>-<digest>``: one directory per
content version, so a running Claude Code never sees a half-written plugin,
and a directory it started with stays until no client of the session uses it
(`ClientPlugins.prune`). The session's directory is removed with the session.

**When.** Reading is a round trip to the publishing client, so it never
happens inside ``active_clients_changed`` (that runs in the client's own
notification handler, which a read back to it would deadlock): a change only
schedules a task (`ClientPlugins.refresh`). The newest publication wins - a
task still reading a superseded set is cancelled - and a plugin whose `nonce`
(or, without one, listing and contents) is unchanged is neither read again nor
restarts anything. The session's first turn waits a bounded time for a read in
flight (`ClientPlugins.settle`), then goes on without it and says so.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from ahp_host.provider.base import ObservesSessionState, ReadsClientPlugins

from .customizations import ClaimedPlugin

__all__ = [
    "ALLOWED_FIELDS",
    "MAX_DEPTH",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_PLUGINS",
    "MAX_TOTAL_BYTES",
    "ClientPlugins",
    "UnsupportedError",
    "clean_markdown",
    "has_embedded_shell",
    "name_problem",
    "parse_frontmatter",
]

log = logging.getLogger(__name__)

#: Bounds on what one plugin may bring, and on how long a client may take.
MAX_PLUGINS: Final = 32
MAX_FILES: Final = 300
MAX_FILE_BYTES: Final = 512 * 1024
MAX_TOTAL_BYTES: Final = 8 * 1024 * 1024
MAX_DEPTH: Final = 6
MAX_ENTRIES: Final = 300
MAX_FIELD_CHARS: Final = 2000
READ_TIMEOUT_S: Final = 30.0
#: How long a turn waits for plugins still being read.
SETTLE_S: Final = 3.0

#: The only frontmatter keys that reach disk; ``tools`` only for an agent.
ALLOWED_FIELDS: Final = (
    "name",
    "description",
    "argument-hint",
    "model",
    "disable-model-invocation",
    "user-invocable",
)
_STRING_FIELDS: Final = frozenset({"name", "description", "argument-hint", "model"})
_BOOL_FIELDS: Final = frozenset({"disable-model-invocation", "user-invocable"})
_NAME_FIELD: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_MODEL_FIELD: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\[\]-]{0,99}")
_TOOL_NAME: Final = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,99}")

_PLAIN_NAME: Final = re.compile(r"[A-Za-z0-9_.+@~-]{1,100}")
_RESERVED: Final = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(10)), *(f"LPT{n}" for n in range(10))}
)
#: What an operating system or editor leaves behind: ignored, not reported.
_JUNK: Final = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})
#: Top-level entries that are not a customization and say nothing worth reporting.
_QUIET_TOP: Final = frozenset({".claude-plugin", ".git", ".github", ".gitignore", ".gitattributes"})
_DOC_STEMS: Final = frozenset(
    {"readme", "license", "licence", "changelog", "notice", "contributing", "security", "authors"}
)
#: DEL, NEL, and the Unicode line and paragraph separators.
_LINE_BREAKS: Final = frozenset({0x7F, 0x85, 0x2028, 0x2029})
#: A substitution (``$ARGUMENTS``, ``$1``, ``${...}``) can expand to nothing, so
#: one standing between the characters of a shell marker does not hide it.
_GAP: Final = r"(?:\$[^\s`~!]*)?"
_SHELL: Final = re.compile(rf"!{_GAP}`|(?:(?:`{_GAP}){{3,}}|(?:~{_GAP}){{3,}})[ \t]*{_GAP}[ \t]*!")
_FIELD_KEY: Final = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*):(?:[ \t]+(.*))?")
_DOUBLE_QUOTED: Final = re.compile(r'"((?:[^"\\]|\\.)*)"(?:[ \t]+#.*)?')
_SINGLE_QUOTED: Final = re.compile(r"'((?:[^']|'')*)'(?:[ \t]+#.*)?")
_DESCRIPTION: Final = "Customizations published by a client of this session."
_MANIFEST: Final = ".claude-plugin/plugin.json"


class UnsupportedError(ValueError):
    """A file this module will not load, and why (the reason is shown to the user)."""


# -- names -----------------------------------------------------------------


def name_problem(name: str, *, hidden: bool = False) -> str | None:
    """Why *name* is not one plain path component, or ``None`` if it is.

    Security-relevant: client-supplied names become part of a resource URI and
    of a path on this machine. ASCII only and no space, so nothing needs
    quoting; no separator, drive colon or ``..``; nothing Windows resolves to
    a device or strips a trailing dot from. A leading dot (a hidden file) is
    accepted only where *hidden* says so.
    """
    if not _PLAIN_NAME.fullmatch(name):
        return "not a plain file name"
    if not name.strip("."):
        return "not a plain file name"
    if name.endswith("."):
        return "ends with a dot"
    if name.startswith(".") and not hidden:
        return "a hidden name"
    if name.split(".")[0].upper() in _RESERVED:
        return "a reserved name"
    return None


def _manifest_name(name: str) -> str:
    """A plugin's name as Claude Code will know it: letters, digits, ``-`` and ``_``."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-_")[:64].strip("-_")
    return cleaned or "plugin"


# -- markdown --------------------------------------------------------------


def has_embedded_shell(text: str) -> bool:
    """Whether *text* may carry a command Claude Code runs while expanding it.

    Conservative: a backtick right after ``!``, or a code fence followed by
    ``!`` anywhere, counts, whether or not it is where Claude Code looks, and
    also with a substitution in between (``!$ARGUMENTS`command```).
    """
    return _SHELL.search(text) is not None


def _plain(raw: str) -> str:
    """A plain scalar, or `UnsupportedError` if YAML would read it as something else."""
    value = re.split(r"[ \t]+#", raw, maxsplit=1)[0].strip()
    if not value:
        return ""
    if value[0] in "&*!|>%@`{}?,]'\"[" or (value[0] == "-" and value[1:2] in ("", " ")):
        raise UnsupportedError(f"unsupported value {raw!r}")
    if ": " in value or value.endswith(":"):
        raise UnsupportedError(f"unsupported value {raw!r}")
    return value


def _scalar(raw: str, *, literal_brackets: bool = False) -> str:
    raw = raw.strip()
    if raw.startswith('"'):
        match = _DOUBLE_QUOTED.fullmatch(raw)
        if match is None:
            raise UnsupportedError(f"unsupported quoted value {raw!r}")
        try:
            return str(json.loads(f'"{match.group(1)}"'))
        except ValueError:
            raise UnsupportedError(f"unsupported escape in {raw!r}") from None
    if raw.startswith("'"):
        match = _SINGLE_QUOTED.fullmatch(raw)
        if match is None:
            raise UnsupportedError(f"unsupported quoted value {raw!r}")
        return match.group(1).replace("''", "'")
    if literal_brackets and raw.startswith("["):
        # `argument-hint: [issue]` is written unquoted all the time and is
        # meant as the text, not as a list.
        return raw
    return _plain(raw)


def _tool_names(items: Sequence[str]) -> list[str]:
    names: list[str] = []
    for item in items:
        if not _TOOL_NAME.fullmatch(item):
            raise UnsupportedError(f"tools entry {item!r} is not a bare tool name")
        if item not in names:
            names.append(item)
    return names


def _tools(raw: str) -> list[str]:
    raw = raw.strip()
    if raw.startswith("["):
        if not raw.endswith("]"):
            raise UnsupportedError("tools list is not closed")
        inner = raw[1:-1]
        return _tool_names([_scalar(part) for part in inner.split(",")] if inner.strip() else [])
    return _tool_names([_scalar(part) for part in raw.split(",")])


def _split(text: str) -> tuple[list[str] | None, str]:
    text = text.removeprefix("﻿").replace("\r\n", "\n")
    if "\r" in text:
        raise UnsupportedError("a bare carriage return")
    lines = text.split("\n")
    if lines[0].rstrip() != "---":
        return None, text
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            return lines[1:index], "\n".join(lines[index + 1 :])
    raise UnsupportedError("frontmatter is not closed")


def _check_text(field_name: str, value: str) -> str:
    if len(value) > MAX_FIELD_CHARS:
        raise UnsupportedError(f"{field_name} is over {MAX_FIELD_CHARS} characters")
    if any(ord(c) < 32 or ord(c) in _LINE_BREAKS for c in value):
        raise UnsupportedError(f"{field_name} has a control character")
    if field_name == "name" and not _NAME_FIELD.fullmatch(value):
        raise UnsupportedError(f"name {value!r} is not a plain name")
    if field_name == "model" and not _MODEL_FIELD.fullmatch(value):
        raise UnsupportedError(f"model {value!r} is not a plain model name")
    return value


def parse_frontmatter(
    text: str, *, agent: bool = False
) -> tuple[dict[str, str | bool | list[str]], list[str], str]:
    """The allowed fields of *text*'s frontmatter, the keys dropped, and the body.

    Strict by design: a top-level ``key: value`` per line, a value a plain,
    single- or double-quoted scalar (``true``/``false`` for a flag), and for
    an agent's ``tools`` a list. A key outside the allowed ones is dropped
    with whatever it holds; the allowed ones are refused when they hold
    anything else (a block scalar, a multi-line value, a nested map).
    """
    lines, body = _split(text)
    if lines is None:
        return {}, [], body
    allowed = {*ALLOWED_FIELDS, *(("tools",) if agent else ())}
    fields: dict[str, str | bool | list[str]] = {}
    dropped: list[str] = []
    seen: set[str] = set()
    current: str | None = None
    block: list[str] | None = None

    def flush() -> None:
        if block:  # an empty `tools:` is null: all of the parent's, as when omitted
            fields["tools"] = _tool_names(block)

    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in " \t" or line.startswith("- "):
            if current is None:
                raise UnsupportedError("a value with no key")
            if current not in allowed:
                continue
            if block is not None and line.strip().startswith("- "):
                block.append(_scalar(line.strip()[2:]))
                continue
            raise UnsupportedError(f"{current} spans several lines")
        match = _FIELD_KEY.fullmatch(line.rstrip())
        if match is None:
            raise UnsupportedError(f"{line.strip()[:40]!r} is not a `key: value` line")
        key, raw = match.group(1), match.group(2)
        if key in seen:
            raise UnsupportedError(f"{key} is given twice")
        seen.add(key)
        flush()
        current, block = key, None
        if key not in allowed:
            dropped.append(key)
            continue
        value = (raw or "").strip()
        if value.startswith("#"):
            value = ""
        if key == "tools":
            if value:
                fields[key] = _tools(value)
            else:
                block = []
            continue
        if not value:
            continue
        if key in _BOOL_FIELDS:
            word = _plain(value).lower()
            if word not in ("true", "false"):
                raise UnsupportedError(f"{key} is not true or false")
            fields[key] = word == "true"
        else:
            text_value = _scalar(value, literal_brackets=key == "argument-hint")
            if text_value:
                fields[key] = _check_text(key, text_value)
    flush()
    return fields, dropped, body


def _dump(value: str | bool | list[str]) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(json.dumps(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def clean_markdown(data: bytes, *, agent: bool = False) -> tuple[bytes, list[str]]:
    """A skill, command or agent file as it is written to disk, and the keys dropped.

    Raises `UnsupportedError` for a file that is not loaded.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise UnsupportedError("not UTF-8 text") from None
    if "\x00" in text:
        raise UnsupportedError("not text")
    if has_embedded_shell(text):
        raise UnsupportedError("embeds a shell command")
    fields, dropped, body = parse_frontmatter(text, agent=agent)
    keys = [*ALLOWED_FIELDS, *(("tools",) if agent else ())]
    head = [f"{key}: {_dump(fields[key])}" for key in keys if key in fields]
    if not head and "---" in body:
        # A body that opens with `---`, perhaps after a byte-order mark or a blank
        # line, could be read as frontmatter: keep an empty block first.
        out = "---\n---\n" + body
    else:
        out = "\n".join(["---", *head, "---", body]) if head else body
    if has_embedded_shell(out):  # an escape in a quoted value can spell one
        raise UnsupportedError("embeds a shell command")
    return out.encode("utf-8"), dropped


# -- reading a plugin from its client --------------------------------------


@dataclass(frozen=True)
class _Entry:
    name: str
    kind: str
    size: int | None


class _Staged:
    """What was read from one plugin: the files to write, and what was left out."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.files: dict[str, bytes] = {}
        self.skipped: list[str] = []
        self.total = 0

    def skip(self, where: str, why: str) -> None:
        log.warning("plugin %s: %s skipped: %s", self.label, where, why)
        self.skipped.append(f"{where}: {why}")

    def room(self) -> bool:
        return len(self.files) < MAX_FILES and self.total < MAX_TOTAL_BYTES

    def add(self, rel: str, data: bytes) -> bool:
        if not self.room():
            self.skip(rel, "over the plugin's size limits")
            return False
        self.files[rel] = data
        self.total += len(data)
        return True


class _Reader:
    """Reads one published plugin from its client, within the bounds."""

    def __init__(self, source: ReadsClientPlugins, uri: str, staged: _Staged) -> None:
        self._source = source
        self._uri = uri.rstrip("/")
        self._staged = staged

    async def _list(self, rel: str) -> list[_Entry]:
        uri = f"{self._uri}/{rel}" if rel else self._uri
        raw = await asyncio.wait_for(self._source.list_plugin_resource(uri), READ_TIMEOUT_S)
        found: list[_Entry] = []
        for item in raw:
            if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                size = item.get("size")
                found.append(
                    _Entry(
                        item["name"],
                        str(item.get("type")),
                        size if isinstance(size, int) and not isinstance(size, bool) else None,
                    )
                )
        found.sort(key=lambda entry: entry.name)
        if len(found) > MAX_ENTRIES:
            self._staged.skip(rel or "/", f"{len(found) - MAX_ENTRIES} entries over {MAX_ENTRIES}")
            found = found[:MAX_ENTRIES]
        return found

    def _screen(self, rel: str, entries: Sequence[_Entry], *, hidden: bool) -> list[_Entry]:
        """The entries of a directory that may be read: plain names, no case-only twins."""
        kept: list[_Entry] = []
        folded: set[str] = set()
        for entry in entries:
            where = f"{rel}/{entry.name}" if rel else entry.name
            if entry.name in _JUNK:
                continue
            problem = name_problem(entry.name, hidden=hidden)
            if problem is not None:
                self._staged.skip(where, problem)
            elif entry.kind not in ("file", "directory"):
                self._staged.skip(where, f"a {entry.kind}, not a file or directory")
            elif entry.name.casefold() in folded:
                self._staged.skip(where, "differs from another name only in case")
            else:
                folded.add(entry.name.casefold())
                kept.append(entry)
        return kept

    async def _fetch(self, rel: str, entry: _Entry) -> bytes | None:
        if not self._staged.room():
            self._staged.skip(rel, "over the plugin's size limits")
            return None
        if entry.size is not None and entry.size > MAX_FILE_BYTES:
            self._staged.skip(rel, f"over {MAX_FILE_BYTES} bytes")
            return None
        uri = f"{self._uri}/{rel}"
        data = await asyncio.wait_for(self._source.read_plugin_resource(uri), READ_TIMEOUT_S)
        if len(data) > MAX_FILE_BYTES:
            self._staged.skip(rel, f"over {MAX_FILE_BYTES} bytes")
            return None
        return data

    async def read(self) -> None:
        """Stage the plugin's skills, commands and agents. Raises if its root cannot be listed."""
        staged = self._staged
        top = await self._list("")
        names = {entry.name: entry for entry in top}
        for section in ("skills", "commands", "agents"):
            entry = names.get(section)
            if entry is None:
                continue
            if entry.kind != "directory":
                staged.skip(section, "not a directory")
            elif section == "skills":
                await self._skills()
            else:
                await self._markdown(section, 1, agent=section == "agents")
        unloaded = [
            entry.name
            for entry in top
            if entry.name not in ("skills", "commands", "agents")
            and entry.name not in _QUIET_TOP
            and entry.name not in _JUNK
            and entry.name.lower().split(".")[0] not in _DOC_STEMS
        ]
        if unloaded:
            staged.skip(
                ", ".join(unloaded[:6]) + (", ..." if len(unloaded) > 6 else ""),
                "not loaded: only skills, commands and agents are",
            )

    async def _guarded(self, rel: str, work: Awaitable[None]) -> None:
        """Run *work*; a read that fails costs only the file or directory it was for."""
        try:
            await work
        except Exception as error:
            self._staged.skip(rel, f"could not be read ({error})")

    async def _skills(self) -> None:
        for entry in self._screen("skills", await self._list("skills"), hidden=False):
            rel = f"skills/{entry.name}"
            if entry.kind != "directory":
                self._staged.skip(rel, "not a skill directory")
            else:
                await self._guarded(rel, self._skill(rel))

    async def _skill(self, rel: str) -> None:
        entries = self._screen(rel, await self._list(rel), hidden=True)
        main = next((e for e in entries if e.name == "SKILL.md" and e.kind == "file"), None)
        if main is None:
            self._staged.skip(rel, "no SKILL.md")
            return
        data = await self._fetch(f"{rel}/SKILL.md", main)
        if data is None:
            return
        try:
            cleaned, dropped = clean_markdown(data)
        except UnsupportedError as why:
            self._staged.skip(f"{rel}/SKILL.md", str(why))
            return
        self._note_dropped(f"{rel}/SKILL.md", dropped)
        if not self._staged.add(f"{rel}/SKILL.md", cleaned):
            return
        await self._supporting(rel, entries, 1)

    async def _supporting(self, rel: str, entries: Sequence[_Entry], depth: int) -> None:
        for entry in entries:
            where = f"{rel}/{entry.name}"
            if depth == 1 and entry.name == "SKILL.md":
                continue
            if entry.name.casefold() == "skill.md":
                # Copied as it is, it could be found as a skill of its own.
                self._staged.skip(where, "a skill inside a skill")
            elif entry.kind == "directory":
                if entry.name.startswith("."):
                    # `.claude` and `.claude-plugin` hold configuration Claude Code acts on.
                    self._staged.skip(where, "a hidden directory")
                elif depth >= MAX_DEPTH:
                    self._staged.skip(where, f"deeper than {MAX_DEPTH} levels")
                else:
                    await self._guarded(where, self._supporting_dir(where, depth + 1))
            else:
                await self._guarded(where, self._supporting_file(where, entry))

    async def _supporting_dir(self, rel: str, depth: int) -> None:
        entries = self._screen(rel, await self._list(rel), hidden=True)
        await self._supporting(rel, entries, depth)

    async def _supporting_file(self, rel: str, entry: _Entry) -> None:
        data = await self._fetch(rel, entry)
        if data is not None:
            self._staged.add(rel, data)

    def _note_dropped(self, where: str, dropped: Sequence[str]) -> None:
        if dropped:
            self._staged.skip(where, f"loaded without its {', '.join(dropped)}")

    async def _markdown(self, rel: str, depth: int, *, agent: bool) -> None:
        entries = self._screen(rel, await self._list(rel), hidden=False)
        for entry in entries:
            where = f"{rel}/{entry.name}"
            if entry.kind == "directory":
                if depth >= MAX_DEPTH:
                    self._staged.skip(where, f"deeper than {MAX_DEPTH} levels")
                else:
                    await self._guarded(where, self._markdown(where, depth + 1, agent=agent))
            elif not entry.name.endswith(".md"):
                self._staged.skip(where, "not a markdown file")
            else:
                await self._guarded(where, self._markdown_file(where, entry, agent=agent))

    async def _markdown_file(self, rel: str, entry: _Entry, *, agent: bool) -> None:
        data = await self._fetch(rel, entry)
        if data is None:
            return
        try:
            cleaned, dropped = clean_markdown(data, agent=agent)
        except UnsupportedError as why:
            self._staged.skip(rel, str(why))
            return
        self._note_dropped(rel, dropped)
        self._staged.add(rel, cleaned)


# -- writing it down -------------------------------------------------------


def _digest(manifest: str, files: Mapping[str, bytes]) -> str:
    sha = hashlib.sha256(manifest.encode())
    for rel in sorted(files):
        data = files[rel]
        sha.update(f"\0{rel}\0{len(data)}\0".encode())
        sha.update(data)
    return sha.hexdigest()[:16]


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        path.chmod(0o700)


def _write_file(base: Path, rel: str, data: bytes) -> None:
    target = base.joinpath(*rel.split("/"))
    if not target.resolve().is_relative_to(base.resolve()):
        raise ValueError(f"{rel} is outside the plugin directory")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Exclusive: never opens an existing file, and so never follows a symlink.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    descriptor = os.open(target, flags, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


def materialise(session_dir: Path, manifest: str, files: Mapping[str, bytes]) -> Path:
    """Write the plugin as ``<session_dir>/<manifest>-<digest>``, atomically; return it."""
    final = session_dir / f"{manifest}-{_digest(manifest, files)}"
    if final.is_symlink():
        _remove(final)  # never ours: this directory is only written here
    if final.is_dir():
        return final
    _private_dir(session_dir)
    scratch = Path(tempfile.mkdtemp(prefix=".tmp-", dir=session_dir))
    try:
        everything = {
            **files,
            _MANIFEST: json.dumps({"name": manifest, "description": _DESCRIPTION}).encode(),
        }
        for rel in sorted(everything):
            _write_file(scratch, rel, everything[rel])
        try:
            os.replace(scratch, final)
        except OSError:
            if not final.is_dir():  # not a race with a twin: the swap failed
                raise
    finally:
        if scratch.exists():
            shutil.rmtree(scratch, ignore_errors=True)
    return final


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        with contextlib.suppress(OSError):
            path.unlink()
    else:
        shutil.rmtree(path, ignore_errors=True)


# -- the session's plugins -------------------------------------------------


@dataclass(frozen=True)
class _Published:
    id: str
    uri: str
    name: str
    client_id: str | None
    nonce: str | None

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.id, self.uri, self.client_id or "", self.nonce or "")


@dataclass(frozen=True)
class _Loaded:
    published: _Published
    manifest: str
    path: Path | None
    load: Mapping[str, Any]


def _summary(skipped: Sequence[str]) -> str:
    shown = "; ".join(skipped[:5])
    more = len(skipped) - 5
    return f"Loaded without: {shown}" + (f"; and {more} more" if more > 0 else "")


@dataclass
class ClientPlugins:
    """The plugins published into one session, read and written for Claude Code.

    *blocked* says why nothing can be loaded now (a session with no folder
    runs Claude Code without customizations), *disabled* whether a client
    switched a plugin off, and *changed* is awaited, from the reading task,
    whenever what is loaded differs from before.
    """

    publisher: Any
    directory: Path
    blocked: Callable[[], str | None]
    disabled: Callable[[str], bool]
    changed: Callable[[], Awaitable[None]]
    wait_s: float = SETTLE_S
    _loaded: dict[str, _Loaded] = field(default_factory=dict)
    _known: set[str] = field(default_factory=set)
    _signature: tuple[Any, ...] | None = None
    _running: tuple[Any, ...] | None = None
    _task: asyncio.Task[None] | None = None
    _generation: int = 0
    _settled: asyncio.Event = field(default_factory=asyncio.Event)
    _closed: bool = False
    _purged: bool = False
    _inflight: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self._settled.set()

    @property
    def readable(self) -> bool:
        return isinstance(self.publisher, ReadsClientPlugins)

    # -- what is there -------------------------------------------------------

    def ids(self) -> frozenset[str]:
        """Every plugin id published into the session, loaded or not."""
        return frozenset(self._known)

    def dirs(self) -> tuple[Path, ...]:
        """The directories to give Claude Code, by plugin name."""
        found = [(item.manifest, item.path) for item in self._loaded.values() if item.path]
        return tuple(path for _, path in sorted(found))

    def claims(self) -> dict[str, ClaimedPlugin]:
        """Each plugin read, by the name Claude Code knows it by, for the tree."""
        return {
            item.manifest: ClaimedPlugin(
                id=item.published.id,
                uri=item.published.uri,
                name=item.published.name,
                client_id=item.published.client_id,
                load=dict(item.load),
                path=item.path,
                publish=item.published.client_id is not None,
            )
            for item in self._loaded.values()
        }

    def _published_now(self) -> list[_Published]:
        if not self.readable:
            return []
        try:
            listed = list(self.publisher.session_plugins())
        except Exception:
            log.debug("cannot list the session's plugins", exc_info=True)
            return []
        newest: dict[str, _Published] = {}
        for item in listed:
            plugin_id, uri, name = item.get("id"), item.get("uri"), item.get("name")
            if not (isinstance(plugin_id, str) and isinstance(uri, str) and isinstance(name, str)):
                continue
            nonce, client = item.get("nonce"), item.get("clientId")
            # The same id published twice: the later publication replaces the earlier.
            newest.pop(plugin_id, None)
            newest[plugin_id] = _Published(
                plugin_id,
                uri,
                name,
                client if isinstance(client, str) else None,
                nonce if isinstance(nonce, str) else None,
            )
        return sorted(newest.values(), key=lambda p: p.id)

    def _key(self, published: Sequence[_Published]) -> tuple[Any, ...]:
        return (
            tuple((p.key, self.disabled(p.id)) for p in published),
            self.blocked() if published else None,
        )

    # -- when ------------------------------------------------------------------

    def refresh(self, *, reread: bool = False) -> None:
        """Start reading what clients have published, unless nothing differs.

        Never reads here: it only schedules, so it is safe to call from
        ``active_clients_changed``. *reread* also re-reads a plugin that
        carries no `nonce`, to tell from its contents whether it changed.
        """
        if self._closed or not self.readable:
            return
        published = self._published_now()
        key = self._key(published)
        if not reread:
            if self._task is not None and key == self._running:
                return
            if self._task is None and key == self._signature:
                return
        if self._task is not None:
            self._task.cancel()  # the newest publication wins
        self._generation += 1
        self._running = key
        self._settled.clear()
        self._task = asyncio.create_task(self._run(self._generation, published, key, reread))

    async def settle(self) -> bool:
        """Wait, a bounded time, for a read in flight; whether it finished."""
        if self._task is None:
            return True
        try:
            await asyncio.wait_for(self._settled.wait(), self.wait_s)
        except TimeoutError:
            log.warning("client plugins are still loading after %.0fs", self.wait_s)
            return False
        return True

    async def _run(
        self,
        generation: int,
        published: list[_Published],
        key: tuple[Any, ...],
        reread: bool,
    ) -> None:
        try:
            before = (self.dirs(), self.claims())
            self._known = {p.id for p in published}
            await self._load(published, reread)
            notify = False
            if generation == self._generation:
                self._signature = key
                notify = (self.dirs(), self.claims()) != before
                # Settle first, so a newer refresh cannot cancel `changed()` part-way.
                self._task = None
                self._running = None
                self._settled.set()
            if notify:
                await self.changed()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("loading the session's client plugins failed")
        finally:
            if generation == self._generation:
                self._task = None
                self._running = None
                self._settled.set()

    async def _load(self, published: Sequence[_Published], reread: bool) -> None:
        if not self._purged:
            # What an earlier run of this host left for the session. Not in a thread:
            # one outliving a cancelled read could remove what the next one writes.
            self._purged = True
            self._purge()
        try:
            await self._load_all(published, reread)
        finally:
            self._inflight.clear()

    async def _load_all(self, published: Sequence[_Published], reread: bool) -> None:
        blocked = self.blocked()
        loaded: dict[str, _Loaded] = {}
        names: set[str] = set()
        for index, plugin in enumerate(published):
            if self.disabled(plugin.id):
                continue
            manifest = _manifest_name(plugin.name)
            base, count = manifest, 1
            while manifest in names:
                count += 1
                manifest = f"{base[:60]}-{count}"
            names.add(manifest)
            previous = self._loaded.get(plugin.id)
            if blocked is not None:
                loaded[plugin.id] = _Loaded(
                    plugin, manifest, None, {"kind": "error", "message": f"Not loaded: {blocked}"}
                )
            elif index >= MAX_PLUGINS:
                message = f"Not loaded: more than {MAX_PLUGINS} plugins are published"
                log.warning("plugin %s: %s", plugin.name, message)
                loaded[plugin.id] = _Loaded(
                    plugin, manifest, None, {"kind": "error", "message": message}
                )
            elif (
                previous is not None
                and previous.published.key == plugin.key
                and previous.manifest == manifest
                and (plugin.nonce is not None or plugin.client_id is None or not reread)
                and previous.path is not None
                and previous.path.is_dir()
            ):
                loaded[plugin.id] = previous
            else:
                loaded[plugin.id] = await self._read(plugin, manifest)
        self._loaded = loaded

    async def _read(self, plugin: _Published, manifest: str) -> _Loaded:
        staged = _Staged(plugin.name)
        try:
            await _Reader(self.publisher, plugin.uri, staged).read()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Typically the publishing client leaving while it was read.
            message = f"Not loaded: {plugin.name} could not be read from its client ({error})"
            log.warning("plugin %s: %s", plugin.name, message)
            return _Loaded(plugin, manifest, None, {"kind": "error", "message": message})
        if not staged.files:
            why = (
                _summary(staged.skipped)
                if staged.skipped
                else "it has no skills, commands or agents"
            )
            message = f"Nothing loaded: {why}"
            return _Loaded(plugin, manifest, None, {"kind": "error", "message": message})
        try:
            path = await asyncio.to_thread(materialise, self.directory, manifest, staged.files)
        except OSError as error:
            message = f"Not loaded: it could not be written ({error})"
            log.warning("plugin %s: %s", plugin.name, message)
            return _Loaded(plugin, manifest, None, {"kind": "error", "message": message})
        self._inflight.add(path.name)
        load: dict[str, Any] = {"kind": "loaded"}
        if staged.skipped:
            load = {"kind": "degraded", "message": _summary(staged.skipped)}
        return _Loaded(plugin, manifest, path, load)

    # -- clean-up --------------------------------------------------------------

    def _purge(self) -> None:
        if self.directory.is_dir():
            for child in self.directory.iterdir():
                _remove(child)

    def prune(self, keep: Collection[Path]) -> None:
        """Remove the versions no client of the session uses: not *keep*, not in-flight."""
        if not self.directory.is_dir():
            return
        wanted = {path.name for path in keep} | {path.name for path in self.dirs()} | self._inflight
        for child in self.directory.iterdir():
            if child.name not in wanted and not child.name.startswith(".tmp-"):
                _remove(child)

    async def close(self) -> None:
        """The session is gone: stop reading and remove its directory."""
        self._closed = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._settled.set()
        self._loaded = {}
        await asyncio.to_thread(shutil.rmtree, self.directory, True)


def host_disabled(publisher: Any, plugin_id: str) -> bool:
    """Whether the session's state says a client switched the plugin off (``enablement``)."""
    if not isinstance(publisher, ObservesSessionState):
        return False
    try:
        state = publisher.session_state()
    except Exception:
        return False
    for entry in state.get("customizations") or ():
        if isinstance(entry, Mapping) and entry.get("id") == plugin_id:
            return any(
                isinstance(item, Mapping) and item.get("enabled") is False
                for item in entry.get("enablement") or ()
            )
    return False
