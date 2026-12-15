"""The search channel (`createSearch`, AHP 1.2.0, experimental).

A client names an ``ahp-search:`` channel in ``createSearch``, subscribes to it,
and reads the results as the host streams them into the channel's state. One
search can look in file names, file contents, session titles and chat messages at
once, and the client changes the query by dispatching ``search/queryChanged``.

The host keeps these promises, each of which a search would break by accident:

* **A search reaches only what the same peer could reach by other means.** Files
  go through the host's own :class:`~ahp_host.core.resources.ResourceProvider`
  (so its jail applies) after the host's ``serves`` check and
  ``Policy.may_access_resource`` for each directory and file; sessions go through
  ``Policy.may_see_channel`` exactly as ``listSessions`` does; a chat is searched
  only if the peer could subscribe to it. The search runs *as the connection that
  created it*, not as whoever subscribes.
* **One owner.** Only the creating client (same ``clientId`` and principal) may
  subscribe to, change or reconnect to a search.
* **Ordered admission.** ``createSearch`` reserves its URI synchronously, in the
  order requests arrived, before any other work; a ``subscribe`` pipelined behind
  it waits for the command's result.
* **Query changes are strictly ordered.** ``search/queryChanged`` bumps a
  generation counter *before* it is applied, so anything the old run had not yet
  dispatched is dropped, and the new run's first action is
  ``search/resultsChanged`` with ``replace: true``.
* **Never silent about limits.** See :class:`SearchLimits`.

The routing is by the registry in this module, not by the URI's scheme
(invariant 15), and the reducer is bound when the channel is registered.

Matching is plain Python (``re`` and string search): no dependency, no index.
Python's regular expression dialect is not JavaScript's; a pattern that means
something else in a browser is the client's to avoid, and a pattern the host
cannot compile is ``InvalidParams``.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import re
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any, Final, Literal, Protocol
from urllib.parse import quote

from ahp_protocol import errors
from ahp_protocol.types import AHP_ERROR_CODES

from ahp_host.core.policy import ConnectionInfo
from ahp_host.core.resources import ResourceProvider
from ahp_host.core.sequencer import Sequencer

__all__ = [
    "ChatDoc",
    "SearchLimits",
    "SearchOwner",
    "SearchSources",
    "Searches",
    "SessionDoc",
    "glob_regex",
    "parse_gitignore",
]

_log = logging.getLogger(__name__)

#: What `Sequencer.reducer_of` reports for a search channel. The reducer is
#: `ahp_protocol.reducers.REDUCERS["search"]`, bound when the channel is registered.
REDUCER_NAME: Final = "search"

KIND_FILE_NAMES: Final = "fileNames"
KIND_FILE_TEXT: Final = "fileText"
KIND_SESSIONS: Final = "sessions"
KIND_CHAT_MESSAGES: Final = "chatMessages"

#: Seconds a refused command's reservation is remembered, for a pipelined subscribe.
_REFUSAL_GRACE: Final = 1.0
#: Released searches remembered so a late `subscribe` fails, not answers `{}`.
_TOMBSTONES: Final = 1024
_MAX_TEXT: Final = 1000
_MAX_LINE: Final = 240
_BINARY_PROBE: Final = 8192
_MAX_IGNORE_FILE: Final = 256 * 1024

_NOT_FOUND: Final = AHP_ERROR_CODES["NotFound"]
_PERMISSION_DENIED: Final = AHP_ERROR_CODES["PermissionDenied"]
_ALREADY_EXISTS: Final = AHP_ERROR_CODES["AlreadyExists"]
_INVALID_PARAMS: Final = -32602


# ─── the embedder's knobs ────────────────────────────────────────────────────


@dataclass(frozen=True)
class SearchLimits:
    """What bounds a search. The spec says a host SHOULD limit both; none is silent.

    * ``max_per_connection``: concurrent searches per client. One more is refused
      at ``createSearch`` with ``PermissionDenied`` naming the limit.
    * ``max_files_scanned`` and ``max_seconds``: work per search run. Hitting
      either ends the search ``completed`` with reason ``limitReached`` (the only
      "stopped early" reason the lifecycle has) and ``_meta.truncated`` naming
      which limit (``"files"`` or ``"time"``); the host also logs it.
    * ``max_results``: results per search, whatever the query's ``maxResults``.
      Reaching it (or the query's own) is ``completed`` / ``limitReached``.
    * ``max_file_bytes``: a larger file is skipped by ``fileText`` (it is still
      found by ``fileNames``).
    * ``idle_release``: seconds a created search may go unsubscribed.
    * ``grace``: seconds a search outlives its connection, so a ``reconnect`` or
      ``subscribe`` can resume it. After that it is released and ``reconnect``
      lists it as missing.
    """

    max_per_connection: int = 8
    max_files_scanned: int = 100_000
    max_seconds: float = 30.0
    max_results: int = 1000
    max_file_bytes: int = 1024 * 1024
    batch_size: int = 50
    flush_interval: float = 0.1
    idle_release: float = 60.0
    grace: float = 30.0


@dataclass(frozen=True)
class SearchOwner:
    """Who a search belongs to, and the identity it runs as."""

    client_id: str
    principal: str | None
    info: ConnectionInfo

    @property
    def key(self) -> tuple[str, str | None]:
        return (self.client_id, self.principal)


@dataclass(frozen=True)
class SessionDoc:
    uri: str
    title: str
    activity: str | None = None


@dataclass(frozen=True)
class ChatDoc:
    uri: str
    title: str
    #: ``(turn id, visible text)`` for every request and every markdown response part.
    messages: tuple[tuple[str, str], ...]


class SearchSources(Protocol):
    """What a search reads, supplied by the host so this module imports no host."""

    def file_provider(self) -> ResourceProvider | None:
        """The provider files are read through, or ``None`` when none is served."""
        ...

    def inside_jail(self, uri: str) -> bool: ...

    def may_access(self, info: ConnectionInfo, operation: str, uri: str) -> bool: ...

    def sessions(self, info: ConnectionInfo) -> Sequence[SessionDoc]:
        """The sessions ``listSessions`` would return for this peer."""
        ...

    def chat(self, info: ConnectionInfo, uri: str) -> ChatDoc | None:
        """The chat, or ``None`` if it does not exist or the peer may not observe it."""
        ...


# ─── globs and ignore files ─────────────────────────────────────────────────


def _translate(pattern: str, *, braces: bool) -> str:
    """A glob as the body of a regular expression over ``/``-separated paths."""
    out: list[str] = []
    i, n, depth = 0, len(pattern), 0
    while i < n:
        c = pattern[i]
        if c == "*":
            j = i
            while j < n and pattern[j] == "*":
                j += 1
            if j - i >= 2:
                at_start = i == 0 or pattern[i - 1] == "/"
                if at_start and j < n and pattern[j] == "/":
                    out.append("(?:.*/)?")
                    i = j + 1
                    continue
                out.append(".*")
            else:
                out.append("[^/]*")
            i = j
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "/" and pattern.startswith("/**", i) and i + 3 == n:
            out.append("(?:/.*)?")
            i = n
        elif c == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(c))
                i += 1
            else:
                body = pattern[i + 1 : j]
                negate = body[:1] in ("!", "^")
                if negate:
                    body = body[1:]
                out.append("[" + ("^" if negate else "") + body.replace("\\", "\\\\") + "]")
                i = j + 1
        elif c == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
        elif braces and c == "{":
            out.append("(?:")
            depth += 1
            i += 1
        elif braces and c == "}" and depth:
            out.append(")")
            depth -= 1
            i += 1
        elif braces and c == "," and depth:
            out.append("|")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    out.extend(")" * depth)
    return "".join(out)


def glob_regex(pattern: str) -> re.Pattern[str]:
    """A search glob (``**``, ``*``, ``?``, ``[...]``, ``{a,b}``) anchored to a whole path."""
    try:
        return re.compile("^(?:" + _translate(pattern, braces=True) + ")$")
    except re.error as exc:
        raise errors.invalid_params(f"invalid glob {pattern!r}: {exc}") from None


def _prefixes(relative: str) -> list[str]:
    parts = relative.split("/")
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


@dataclass(frozen=True)
class _IgnoreRule:
    regex: re.Pattern[str]
    negated: bool
    directory_only: bool


def parse_gitignore(text: str) -> tuple[_IgnoreRule, ...]:
    """The rules of one ``.gitignore`` file, in order.

    Supports comments, blank lines, ``!`` negation, a trailing ``/`` (directories
    only), a leading or inner ``/`` (anchored to the file's directory), ``*``,
    ``?``, ``[...]``, ``**`` and backslash escapes. A rule without a slash matches
    at any depth. Not supported: ``core.excludesFile``, ``.git/info/exclude``, and
    ignore files above the searched root.
    """
    rules: list[_IgnoreRule] = []
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        # Trailing spaces are dropped unless escaped.
        stripped = re.sub(r"(?<!\\)[ \t]+$", "", line)
        if not stripped or stripped.startswith("#"):
            continue
        negated = stripped.startswith("!")
        if negated or stripped.startswith(("\\#", "\\!")):
            stripped = stripped[1:]
        directory_only = stripped.endswith("/")
        stripped = stripped.rstrip("/")
        if not stripped:
            continue
        anchored = "/" in stripped
        stripped = stripped.lstrip("/")
        if not stripped:
            continue
        try:
            body = _translate(stripped, braces=False)
            regex = re.compile(("^" if anchored else "^(?:.*/)?") + body + "$")
        except re.error:
            continue
        rules.append(_IgnoreRule(regex, negated, directory_only))
    return tuple(rules)


# ─── the query ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _FileTarget:
    kind: str
    roots: tuple[str, ...]
    includes: tuple[re.Pattern[str], ...]
    excludes: tuple[re.Pattern[str], ...]
    include_ignored: bool


@dataclass(frozen=True)
class _SessionsTarget:
    pass


@dataclass(frozen=True)
class _ChatTarget:
    chats: tuple[str, ...]


_Target = _FileTarget | _SessionsTarget | _ChatTarget


@dataclass(frozen=True)
class CompiledQuery:
    text: str
    match_case: bool
    whole_word: bool
    is_regex: bool
    fuzzy: bool
    limit: int | None
    targets: tuple[_Target, ...]
    #: Line matcher (``None`` for an empty text, and for ``fuzzy``).
    regex: re.Pattern[str] | None = None
    #: Path matcher for ``isRegex`` file names: ``wholeWord`` does not apply to a path.
    name_regex: re.Pattern[str] | None = None
    tokens: tuple[str, ...] = ()


def _flag(raw: Mapping[str, Any], key: str) -> bool:
    value = raw.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise errors.invalid_params(f"{key} must be a boolean")
    return value


def _strings(raw: Mapping[str, Any], key: str, *, required: bool) -> tuple[str, ...]:
    value = raw.get(key)
    if value is None and not required:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise errors.invalid_params(f"{key} must be an array of strings")
    if required and not value:
        raise errors.invalid_params(f"{key} must name at least one entry")
    return tuple(value)


def parse_query(raw: Any, kinds: Collection[str]) -> CompiledQuery:
    """Validate a ``SearchQuery`` and compile its matcher. ``InvalidParams`` on any fault."""
    if not isinstance(raw, Mapping):
        raise errors.invalid_params("query must be an object")
    text = raw.get("text")
    if not isinstance(text, str):
        raise errors.invalid_params("query.text must be a string")
    if len(text) > _MAX_TEXT:
        raise errors.invalid_params(f"query.text is longer than {_MAX_TEXT} characters")
    match_case, whole_word = _flag(raw, "matchCase"), _flag(raw, "wholeWord")
    is_regex, fuzzy = _flag(raw, "isRegex"), _flag(raw, "fuzzy")
    limit = raw.get("maxResults")
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int | float) or limit < 1
    ):
        raise errors.invalid_params("maxResults must be a positive number")
    raw_targets = raw.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise errors.invalid_params("query.targets must name at least one target")
    targets: list[_Target] = []
    for target in raw_targets:
        if not isinstance(target, Mapping):
            raise errors.invalid_params("a target must be an object")
        kind = target.get("kind")
        if kind not in kinds:
            raise errors.invalid_params(f"this host does not search {kind!r}")
        if kind in (KIND_FILE_NAMES, KIND_FILE_TEXT):
            targets.append(
                _FileTarget(
                    kind=str(kind),
                    roots=_strings(target, "roots", required=True),
                    includes=tuple(
                        glob_regex(p) for p in _strings(target, "includes", required=False)
                    ),
                    excludes=tuple(
                        glob_regex(p) for p in _strings(target, "excludes", required=False)
                    ),
                    include_ignored=_flag(target, "includeIgnored"),
                )
            )
        elif kind == KIND_CHAT_MESSAGES:
            targets.append(_ChatTarget(chats=_strings(target, "chats", required=True)))
        else:
            targets.append(_SessionsTarget())

    regex: re.Pattern[str] | None = None
    name_regex: re.Pattern[str] | None = None
    tokens: tuple[str, ...] = ()
    if text and fuzzy:
        tokens = tuple(dict.fromkeys(text.split()))
    elif text:
        flags = 0 if match_case else re.IGNORECASE
        body = text if is_regex else re.escape(text)
        try:
            if is_regex:
                name_regex = re.compile(body, flags)
            regex = re.compile(rf"(?<!\w)(?:{body})(?!\w)" if whole_word else body, flags)
        except re.error as exc:
            raise errors.invalid_params(f"invalid regular expression: {exc}") from None
    return CompiledQuery(
        text=text,
        match_case=match_case,
        whole_word=whole_word,
        is_regex=is_regex,
        fuzzy=fuzzy,
        limit=int(limit) if limit is not None else None,
        targets=tuple(targets),
        regex=regex,
        name_regex=name_regex,
        tokens=tokens,
    )


def _find(query: CompiledQuery, line: str) -> list[tuple[int, int]]:
    """Matched spans of *line* as ``str`` offsets (empty: no match)."""
    if query.fuzzy:
        if not query.tokens:
            return []
        lowered = line.lower()
        spans: list[tuple[int, int]] = []
        for token in query.tokens:
            at = lowered.find(token.lower())
            if at < 0:
                return []
            spans.append((at, at + len(token)))
        return sorted(spans)
    if query.regex is None:
        return []
    return [m.span() for m in query.regex.finditer(line) if m.end() > m.start()]


def _utf16(text: str, index: int) -> int:
    """The UTF-16 code unit offset of *index* in *text* (the protocol's unit)."""
    if text.isascii():
        return index
    return len(text[:index].encode("utf-16-le", "surrogatepass")) // 2


def _highlights(text: str, spans: Sequence[tuple[int, int]]) -> list[dict[str, int]]:
    return [{"rangeStart": _utf16(text, s), "rangeEnd": _utf16(text, e)} for s, e in spans]


def _window(line: str, spans: Sequence[tuple[int, int]]) -> tuple[str, list[tuple[int, int]]]:
    """At most `_MAX_LINE` characters of *line* around its first match."""
    if len(line) <= _MAX_LINE:
        return line, list(spans)
    start = max(0, spans[0][0] - 80)
    end = min(len(line), start + _MAX_LINE)
    clipped = [
        (max(s, start) - start, min(e, end) - start) for s, e in spans if s < end and e > start
    ]
    return line[start:end], clipped


def _score(base: float, spans: Sequence[tuple[int, int]], line: str, query: CompiledQuery) -> float:
    """A 0-100 heuristic shared by every kind, so one list can rank them together."""
    covered = sum(e - s for s, e in spans)
    coverage = min(1.0, covered / max(len(line), 1))
    first_start, first_end = spans[0]
    bounded = (first_start == 0 or not line[first_start - 1].isalnum()) and (
        first_end >= len(line) or not line[first_end].isalnum()
    )
    exact = query.match_case or line[first_start:first_end] == query.text
    return round(min(100.0, base + 30 * coverage + (15 if bounded else 0) + (5 if exact else 0)), 3)


def _subsequence(haystack: str, needle: str, start: int) -> list[int] | None:
    positions: list[int] = []
    at = start
    for char in needle:
        at = haystack.find(char, at)
        if at < 0:
            return None
        positions.append(at)
        at += 1
    return positions


def _spans_of(positions: Sequence[int]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for p in positions:
        if spans and spans[-1][1] == p:
            spans[-1] = (spans[-1][0], p + 1)
        else:
            spans.append((p, p + 1))
    return spans


def match_name(query: CompiledQuery, relative: str) -> tuple[float, list[tuple[int, int]]] | None:
    """Score a path against the query, or ``None``.

    A regular expression (``isRegex``) searches the path. Anything else is a
    subsequence match, case-insensitive unless ``matchCase``: the query's
    characters, in order, anywhere in the path, preferring a match inside the
    file's own name. ``wholeWord`` does not apply to a path.
    """
    if not query.text:
        return None
    if query.name_regex is not None and not query.fuzzy:
        found = query.name_regex.search(relative)
        if found is None or found.end() == found.start():
            return None
        span = found.span()
        return (round(30 + 70 * (span[1] - span[0]) / len(relative), 3), [span])
    needle = "".join(query.text.split())
    if not needle:
        return None
    hay, key = (relative, needle) if query.match_case else (relative.lower(), needle.lower())
    base_start = relative.rfind("/") + 1
    positions = _subsequence(hay, key, base_start)
    in_name = positions is not None
    if positions is None:
        positions = _subsequence(hay, key, 0)
    if positions is None:
        return None
    adjacent = sum(1 for a, b in pairwise(positions) if b == a + 1)
    boundary = sum(1 for p in positions if p == 0 or relative[p - 1] in "/._- ")
    quality = (len(key) + adjacent) / (2 * len(key))
    score = 20 + 60 * quality + 10 * boundary / len(key) + (10 if in_name else 0)
    return (round(min(score, 100.0), 3), _spans_of(positions))


def _split_lines(text: str) -> list[str]:
    return re.split(r"\r\n|\r|\n", text)


def _scan_lines(
    query: CompiledQuery, text: str, cap: int
) -> list[tuple[int, str, list[tuple[int, int]], tuple[int, int]]]:
    """Matching lines of *text*: ``(line number, line, spans, first match as (start, end))``."""
    hits: list[tuple[int, str, list[tuple[int, int]], tuple[int, int]]] = []
    for number, line in enumerate(_split_lines(text)):
        spans = _find(query, line)
        if spans:
            hits.append((number, line, spans, spans[0]))
            if len(hits) >= cap:
                break
    return hits


# ─── the run ─────────────────────────────────────────────────────────────────


class _SupersededError(Exception):
    """The run was replaced by a newer query or the search was released."""


class _LimitReachedError(Exception):
    def __init__(self, truncated: Literal["files", "time"] | None) -> None:
        super().__init__(truncated)
        self.truncated = truncated


class _Budget:
    def __init__(self, limits: SearchLimits, search: _Search, generation: int) -> None:
        self.limits = limits
        self.search = search
        self.generation = generation
        self.scanned = 0
        self.deadline = time.monotonic() + limits.max_seconds

    def tick(self) -> None:
        if self.search.released or self.search.generation != self.generation:
            raise _SupersededError
        if self.scanned > self.limits.max_files_scanned:
            raise _LimitReachedError("files")
        if time.monotonic() > self.deadline:
            raise _LimitReachedError("time")


class _Sink:
    """Batches results into `search/resultsChanged` actions."""

    def __init__(
        self,
        owner: Searches,
        search: _Search,
        generation: int,
        limit: int,
    ) -> None:
        self._owner = owner
        self._search = search
        self._generation = generation
        self.limit = limit
        self.count = 0
        self._buffer: list[dict[str, Any]] = []
        self._last = time.monotonic()

    async def add(self, result: dict[str, Any]) -> None:
        self._buffer.append(result)
        self.count += 1
        if self.count >= self.limit:
            await self.flush()
            raise _LimitReachedError(None)
        limits = self._owner.limits
        if (
            len(self._buffer) >= limits.batch_size
            or time.monotonic() - self._last >= limits.flush_interval
        ):
            await self.flush()

    async def flush(self) -> None:
        # Never an empty list: "The host MUST NOT dispatch an empty `results`
        # list unless `replace` is `true`."
        if self._buffer:
            batch, self._buffer = self._buffer, []
            await self._owner._emit(
                self._search,
                self._generation,
                {"type": "search/resultsChanged", "results": batch},
            )
        self._last = time.monotonic()


@dataclass
class _Search:
    uri: str
    owner: SearchOwner
    #: Set once the command finished validating (or failed: see `error`).
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    error: errors.AhpError | None = None
    started: bool = False
    released: bool = False
    #: Bumped before a query change is applied; a run whose number is stale stops.
    generation: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task[None] | None = None
    idle: asyncio.TimerHandle | None = None
    grace: asyncio.TimerHandle | None = None


class Searches:
    """The registry of live searches, and the one task each runs on."""

    def __init__(
        self,
        sequencer: Sequencer,
        sources: SearchSources,
        *,
        limits: SearchLimits | None = None,
        on_release: Callable[[str], None] | None = None,
    ) -> None:
        self.sequencer = sequencer
        self.sources = sources
        self.limits = limits or SearchLimits()
        self._on_release = on_release
        self._searches: dict[str, _Search] = {}
        self._gone: OrderedDict[str, None] = OrderedDict()
        self._tasks: set[asyncio.Task[Any]] = set()

    def __len__(self) -> int:
        return sum(1 for s in self._searches.values() if s.error is None and not s.released)

    def knows(self, uri: str) -> bool:
        """Whether *uri* is, or recently was, a search (so a late subscribe fails by name)."""
        return uri in self._searches or uri in self._gone

    def targets(self) -> list[str]:
        """The target kinds this host can serve, as advertised in ``InitializeResult.search``."""
        kinds = [KIND_FILE_NAMES, KIND_FILE_TEXT] if self.sources.file_provider() else []
        return [*kinds, KIND_SESSIONS, KIND_CHAT_MESSAGES]

    # ─── the command ─────────────────────────────────────────────────────

    def reserve(self, owner: SearchOwner, uri: str) -> _Search:
        """Take *uri* for *owner*. Synchronous: this is what orders admission."""
        existing = self._searches.get(uri)
        if (existing is not None and existing.error is None) or self.sequencer.has_channel(uri):
            raise errors.AhpError(_ALREADY_EXISTS, f"Channel already in use: {uri}")
        live = sum(
            1
            for s in self._searches.values()
            if s.owner.key == owner.key and s.error is None and not s.released
        )
        if live >= self.limits.max_per_connection:
            raise errors.AhpError(
                _PERMISSION_DENIED,
                f"Too many concurrent searches (this host allows {self.limits.max_per_connection}"
                " per client); unsubscribe from one first",
            )
        self._gone.pop(uri, None)
        search = _Search(uri, owner)
        self._searches[uri] = search
        return search

    async def open(self, search: _Search, initial_query: Mapping[str, Any]) -> None:
        """Validate the query, admit its roots and chats, and register the channel.

        Any failure releases the reservation and is re-raised; a ``subscribe``
        that was waiting on it fails with the same error.
        """
        try:
            query = parse_query(initial_query, self.targets())
            await self._admit(search.owner.info, query)
            await self.sequencer.register_channel(
                search.uri,
                {
                    "query": dict(initial_query),
                    "results": [],
                    "lifecycle": {"status": "running"},
                },
                REDUCER_NAME,
            )
        except BaseException as exc:
            search.error = (
                exc
                if isinstance(exc, errors.AhpError)
                else errors.AhpError(-32603, "The search could not be created")
            )
            self._forget(search, refused=True)
            raise
        finally:
            search.ready.set()
        if search.released:
            await self.sequencer.drop_channel(search.uri)
            return
        loop = asyncio.get_running_loop()
        search.idle = loop.call_later(self.limits.idle_release, self._idle_expired, search)

    def fail_reservation(self, search: _Search, error: errors.AhpError) -> None:
        search.error = error
        self._forget(search, refused=True)
        search.ready.set()

    async def _admit(self, info: ConnectionInfo, query: CompiledQuery) -> CompiledQuery:
        """Check every root and chat against the same rules the equivalent command uses."""
        admitted: list[_Target] = []
        for target in query.targets:
            if isinstance(target, _FileTarget):
                admitted.append(
                    dataclasses.replace(target, roots=await self._admit_roots(info, target.roots))
                )
            elif isinstance(target, _ChatTarget):
                for chat in target.chats:
                    # One answer for "no such chat" and "not yours", so a search
                    # cannot be used to learn which chats exist.
                    if self.sources.chat(info, chat) is None:
                        raise errors.AhpError(
                            _PERMISSION_DENIED, f"Not permitted to search chat {chat}"
                        )
                admitted.append(target)
            else:
                admitted.append(target)
        return dataclasses.replace(query, targets=tuple(admitted))

    async def _admit_roots(self, info: ConnectionInfo, roots: Sequence[str]) -> tuple[str, ...]:
        provider = self.sources.file_provider()
        assert provider is not None
        canonical: dict[str, None] = {}
        for root in roots:
            if not self.sources.inside_jail(root):
                raise errors.invalid_params(f"{root} is outside the folders this host serves")
            try:
                resolved = await provider.resolve(root)
            except errors.AhpError as exc:
                if exc.code == _NOT_FOUND:
                    raise errors.invalid_params(f"{root} does not exist") from None
                raise
            if resolved.type != "directory":
                raise errors.invalid_params(f"{root} is not a directory")
            if not self.sources.inside_jail(resolved.uri):
                raise errors.invalid_params(f"{root} is outside the folders this host serves")
            if not self.sources.may_access(info, "list", resolved.uri):
                raise errors.AhpError(_PERMISSION_DENIED, f"Not permitted to search {root}")
            canonical[resolved.uri] = None
        return tuple(canonical)

    # ─── subscribe / release ─────────────────────────────────────────────

    async def subscribe(self, connection: Any, owner: SearchOwner, uri: str) -> dict[str, Any]:
        """Subscribe the owner; start the search on the first subscription."""
        search = self._searches.get(uri)
        if search is None:
            raise errors.AhpError(_NOT_FOUND, f"No such search: {uri}")
        if search.owner.key != owner.key:
            raise errors.AhpError(_PERMISSION_DENIED, f"Not permitted to observe {uri}")
        await search.ready.wait()
        if search.error is not None:
            raise search.error
        snapshot = await self.sequencer.subscribe(connection, uri)
        if snapshot is None or search.released:
            raise errors.AhpError(_NOT_FOUND, f"No such search: {uri}")
        for timer in (search.idle, search.grace):
            if timer is not None:
                timer.cancel()
        search.idle = search.grace = None
        if not search.started:
            search.started = True
            # Created here but first run after the caller has queued the
            # subscribe response, so no action can precede the snapshot.
            search.task = asyncio.create_task(self._run(search, search.generation))
        return snapshot

    def may_observe(self, owner: SearchOwner, uri: str) -> bool:
        search = self._searches.get(uri)
        return search is not None and search.owner.key == owner.key

    async def unsubscribed(self, owner: SearchOwner, uri: str) -> None:
        """The last unsubscribe stops the search and frees the channel."""
        search = self._searches.get(uri)
        if search is None or search.owner.key != owner.key:
            return
        if self.sequencer.subscriber_count(uri) == 0:
            await self.release(uri)

    def connection_lost(self, owner: SearchOwner) -> None:
        """Keep *owner*'s unsubscribed searches for `limits.grace` seconds."""
        loop = asyncio.get_running_loop()
        for search in self._searches.values():
            if (
                search.owner.key == owner.key
                and search.started
                and not search.released
                and search.grace is None
                and self.sequencer.subscriber_count(search.uri) == 0
            ):
                search.grace = loop.call_later(self.limits.grace, self._grace_expired, search)

    def _grace_expired(self, search: _Search) -> None:
        search.grace = None
        if self.sequencer.subscriber_count(search.uri) == 0:
            _log.info("search %s released: its client did not come back", search.uri)
            self._spawn(self.release(search.uri))

    def _idle_expired(self, search: _Search) -> None:
        search.idle = None
        if not search.started:
            _log.info("search %s released: never subscribed", search.uri)
            self._spawn(self.release(search.uri))

    def _spawn(self, coroutine: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def release(self, uri: str) -> None:
        """Stop and forget a search."""
        search = self._searches.get(uri)
        if search is None:
            return
        self._forget(search)
        await self.sequencer.drop_channel(uri)
        if self._on_release is not None:
            self._on_release(uri)

    async def aclose(self) -> None:
        for uri in list(self._searches):
            await self.release(uri)
        for task in list(self._tasks):
            task.cancel()

    def _forget(self, search: _Search, *, refused: bool = False) -> None:
        search.released = True
        if self._searches.get(search.uri) is search:
            if refused:
                asyncio.get_running_loop().call_later(_REFUSAL_GRACE, self._expire, search)
            else:
                del self._searches[search.uri]
                self._gone[search.uri] = None
                while len(self._gone) > _TOMBSTONES:
                    self._gone.popitem(last=False)
        for timer in (search.idle, search.grace):
            if timer is not None:
                timer.cancel()
        search.idle = search.grace = None
        if search.task is not None and not search.task.done():
            search.task.cancel()

    def _expire(self, search: _Search) -> None:
        if self._searches.get(search.uri) is search:
            del self._searches[search.uri]

    # ─── changing the query ──────────────────────────────────────────────

    def dispatch_rejection(
        self, owner: SearchOwner, channel: str, action: Mapping[str, Any]
    ) -> str | None:
        """Why a client's ``search/*`` action is refused, or ``None``."""
        search = self._searches.get(channel)
        if search is None or search.released:
            return "that channel does not hold a live search"
        if search.owner.key != owner.key:
            return "only the client that created a search may change it"
        if action.get("type") != "search/queryChanged":
            return f"{action.get('type')} is dispatched by the host"
        query = action.get("query")
        if not isinstance(query, Mapping) or not isinstance(query.get("text"), str):
            return "query is not a valid SearchQuery"
        if not isinstance(query.get("targets"), list):
            return "query is not a valid SearchQuery"
        return None

    async def change_query(self, uri: str, publish: Callable[[], Awaitable[None]]) -> None:
        """Apply a client's ``search/queryChanged`` and restart the search.

        The generation moves *before* the action is applied, so a result the old
        run had not dispatched yet is dropped, and the old run can never put a
        result between the change and the replacement.
        """
        search = self._searches.get(uri)
        if search is None:
            await publish()
            return
        search.generation += 1
        await publish()
        if search.started and not search.released:
            search.task = asyncio.create_task(self._run(search, search.generation))

    # ─── the run ─────────────────────────────────────────────────────────

    async def _emit(self, search: _Search, generation: int, action: Mapping[str, Any]) -> None:
        async with search.lock:
            if search.released or search.generation != generation:
                raise _SupersededError
            await self.sequencer.publish(search.uri, action)

    async def _run(self, search: _Search, generation: int) -> None:
        try:
            await self._execute(search, generation)
        except (_SupersededError, asyncio.CancelledError):
            return
        except Exception:
            # Logged here, never sent: an exception's text can name paths.
            _log.exception("search %s failed", search.uri)
            with contextlib.suppress(_SupersededError):
                await self._fail(search, generation, "searchFailed", None, "The search failed.")

    async def _fail(
        self, search: _Search, generation: int, kind: str, code: int | None, message: str
    ) -> None:
        error: dict[str, Any] = {"errorType": kind, "message": message}
        if code is not None:
            error["errorCode"] = code
        await self._emit(
            search,
            generation,
            {"type": "search/lifecycleChanged", "lifecycle": {"status": "failed", "error": error}},
        )

    def _lifecycle(self, search: _Search) -> str | None:
        state = self.sequencer.state_of(search.uri)
        lifecycle = state.get("lifecycle") if isinstance(state, Mapping) else None
        status = lifecycle.get("status") if isinstance(lifecycle, Mapping) else None
        return status if isinstance(status, str) else None

    async def _execute(self, search: _Search, generation: int) -> None:
        state = self.sequencer.state_of(search.uri)
        raw = state.get("query") if isinstance(state, Mapping) else None
        pending = self._lifecycle(search) == "pending"
        try:
            query = await self._admit(search.owner.info, parse_query(raw, self.targets()))
        except errors.AhpError as exc:
            # "The host accepts the action, replaces the results with an empty
            # list, and then changes the lifecycle to `failed`."
            if pending:
                await self._emit(
                    search,
                    generation,
                    {"type": "search/resultsChanged", "results": [], "replace": True},
                )
            kind = "invalidQuery" if exc.code == _INVALID_PARAMS else "permissionDenied"
            await self._fail(search, generation, kind, exc.code, exc.message)
            return
        if pending:
            await self._emit(
                search,
                generation,
                {"type": "search/resultsChanged", "results": [], "replace": True},
            )
        reason, truncated = "exhausted", None
        if query.text:
            limit = min(query.limit or self.limits.max_results, self.limits.max_results)
            sink = _Sink(self, search, generation, limit)
            budget = _Budget(self.limits, search, generation)
            try:
                await self._scan(search, query, sink, budget)
                await sink.flush()
            except _LimitReachedError as reached:
                await sink.flush()
                reason, truncated = "limitReached", reached.truncated
        lifecycle: dict[str, Any] = {"status": "completed", "reason": reason}
        if truncated is not None:
            # `SearchLifecycleState` has no field for "stopped by a work limit",
            # so say which one in `_meta` (a client that does not know it ignores
            # it) and where an operator reads it.
            lifecycle["_meta"] = {"truncated": truncated}
            _log.warning("search %s stopped at its %s limit", search.uri, truncated)
        await self._emit(
            search, generation, {"type": "search/lifecycleChanged", "lifecycle": lifecycle}
        )

    async def _scan(
        self, search: _Search, query: CompiledQuery, sink: _Sink, budget: _Budget
    ) -> None:
        info = search.owner.info
        for target in query.targets:
            if isinstance(target, _FileTarget):
                if target.kind == KIND_FILE_NAMES:
                    await self._scan_names(info, query, target, sink, budget)
                else:
                    await self._scan_text(info, query, target, sink, budget)
            elif isinstance(target, _SessionsTarget):
                await self._scan_sessions(info, query, sink, budget)
            else:
                await self._scan_chats(info, query, target, sink, budget)

    # ─── files ───────────────────────────────────────────────────────────

    async def _walk(
        self, info: ConnectionInfo, target: _FileTarget, budget: _Budget
    ) -> AsyncIterator[tuple[str, str, bool]]:
        """Files under the target's roots: ``(relative path, URI, is a symlink)``.

        Every directory goes through `ResourceProvider.list_dir`, so the
        provider's jail applies, and through `Policy.may_access_resource`, so the
        policy's does. A symlinked directory is not entered (no cycles, and no
        reaching a place `resourceList` of its name would not show).
        """
        provider = self.sources.file_provider()
        assert provider is not None
        for root in target.roots:
            stack: list[tuple[str, tuple[tuple[str, tuple[_IgnoreRule, ...]], ...]]] = [("", ())]
            while stack:
                directory, chain = stack.pop()
                budget.tick()
                directory_uri = _join(root, directory)
                if not self.sources.may_access(info, "list", directory_uri):
                    continue
                try:
                    entries = await provider.list_dir(directory_uri)
                except errors.AhpError:
                    continue
                if not target.include_ignored:
                    for entry in entries:
                        if entry.name == ".gitignore" and entry.type == "file":
                            rules = await self._read_ignore(
                                info, provider, _join(root, _rel(directory, entry.name))
                            )
                            if rules:
                                chain = (*chain, (directory, rules))
                subdirectories: list[str] = []
                for entry in sorted(entries, key=lambda e: e.name):
                    budget.scanned += 1
                    budget.tick()
                    relative = _rel(directory, entry.name)
                    is_directory = entry.type == "directory"
                    if any(
                        rx.match(prefix) for rx in target.excludes for prefix in _prefixes(relative)
                    ):
                        continue
                    if not target.include_ignored and (
                        (is_directory and entry.name == ".git")
                        or _ignored(chain, relative, is_directory)
                    ):
                        continue
                    if is_directory:
                        if not entry.is_symlink:
                            subdirectories.append(relative)
                        continue
                    if target.includes and not any(
                        rx.match(prefix) for rx in target.includes for prefix in _prefixes(relative)
                    ):
                        continue
                    yield relative, _join(root, relative), entry.is_symlink
                stack.extend((d, chain) for d in reversed(subdirectories))
                await asyncio.sleep(0)

    async def _read_ignore(
        self, info: ConnectionInfo, provider: ResourceProvider, uri: str
    ) -> tuple[_IgnoreRule, ...]:
        if not self.sources.may_access(info, "read", uri):
            return ()
        try:
            resolved = await provider.resolve(uri)
            if resolved.size is not None and resolved.size > _MAX_IGNORE_FILE:
                return ()
            content = await provider.read(resolved.uri)
        except errors.AhpError:
            return ()
        if len(content.data) > _MAX_IGNORE_FILE:
            return ()
        return parse_gitignore(content.data.decode("utf-8", "replace"))

    async def _canonical(
        self, info: ConnectionInfo, provider: ResourceProvider, uri: str, symlink: bool
    ) -> str | None:
        """The URI the policy is asked about, or ``None`` if the file is off limits."""
        if symlink:
            try:
                resolved = await provider.resolve(uri)
            except errors.AhpError:
                return None
            if resolved.type != "file":
                return None
            uri = resolved.uri
        return uri if self.sources.may_access(info, "read", uri) else None

    async def _scan_names(
        self,
        info: ConnectionInfo,
        query: CompiledQuery,
        target: _FileTarget,
        sink: _Sink,
        budget: _Budget,
    ) -> None:
        provider = self.sources.file_provider()
        assert provider is not None
        async for relative, uri, symlink in self._walk(info, target, budget):
            hit = match_name(query, relative)
            if hit is None:
                continue
            allowed = await self._canonical(info, provider, uri, symlink)
            if allowed is None:
                continue
            score, spans = hit
            await sink.add(
                {
                    "kind": "fileName",
                    "resource": allowed,
                    "match": {"text": relative, "highlights": _highlights(relative, spans)},
                    "score": score,
                }
            )

    async def _scan_text(
        self,
        info: ConnectionInfo,
        query: CompiledQuery,
        target: _FileTarget,
        sink: _Sink,
        budget: _Budget,
    ) -> None:
        provider = self.sources.file_provider()
        assert provider is not None
        cap = self.limits.max_file_bytes
        async for _relative, uri, _symlink in self._walk(info, target, budget):
            try:
                resolved = await provider.resolve(uri)
                if resolved.type != "file" or (resolved.size is not None and resolved.size > cap):
                    continue
                if not self.sources.may_access(info, "read", resolved.uri):
                    continue
                content = await provider.read(resolved.uri)
            except errors.AhpError:
                continue
            data = content.data
            if len(data) > cap or b"\x00" in data[:_BINARY_PROBE]:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            remaining = sink.limit - sink.count
            hits = await asyncio.to_thread(_scan_lines, query, text, max(remaining, 1))
            for number, line, spans, first in hits:
                shown, clipped = _window(line, spans)
                start = _utf16(line, first[0])
                end = _utf16(line, first[1])
                await sink.add(
                    {
                        "kind": "fileText",
                        "resource": resolved.uri,
                        "range": {
                            "start": {"line": number, "character": start},
                            "end": {"line": number, "character": end},
                        },
                        "match": {"text": shown, "highlights": _highlights(shown, clipped)},
                        "score": _score(40, spans, line, query),
                    }
                )

    # ─── sessions and chats ──────────────────────────────────────────────

    async def _scan_sessions(
        self, info: ConnectionInfo, query: CompiledQuery, sink: _Sink, budget: _Budget
    ) -> None:
        for session in self.sources.sessions(info):
            budget.tick()
            for text, base in ((session.title, 55), (session.activity, 40)):
                if not text:
                    continue
                spans = _find(query, text)
                if spans:
                    shown, clipped = _window(text, spans)
                    await sink.add(
                        {
                            "kind": "session",
                            "resource": session.uri,
                            "title": session.title,
                            "match": {"text": shown, "highlights": _highlights(shown, clipped)},
                            "score": _score(base, spans, text, query),
                        }
                    )
                    break
            await asyncio.sleep(0)

    async def _scan_chats(
        self,
        info: ConnectionInfo,
        query: CompiledQuery,
        target: _ChatTarget,
        sink: _Sink,
        budget: _Budget,
    ) -> None:
        for uri in target.chats:
            budget.tick()
            # Looked up again at run time: a grant may have been revoked since
            # the command, and a chat may be gone. Skipped, not an error.
            chat = self.sources.chat(info, uri)
            if chat is None:
                continue
            for turn_id, text in chat.messages:
                for line in _split_lines(text):
                    spans = _find(query, line)
                    if not spans:
                        continue
                    shown, clipped = _window(line, spans)
                    await sink.add(
                        {
                            "kind": "chatMessage",
                            "resource": chat.uri,
                            "title": chat.title,
                            "turnId": turn_id,
                            "match": {"text": shown, "highlights": _highlights(shown, clipped)},
                            "score": _score(40, spans, line, query),
                        }
                    )
                budget.tick()
            await asyncio.sleep(0)


def _rel(directory: str, name: str) -> str:
    return f"{directory}/{name}" if directory else name


def _join(root: str, relative: str) -> str:
    return root.rstrip("/") + ("/" + quote(relative, safe="/") if relative else "")


def _ignored(
    chain: Sequence[tuple[str, tuple[_IgnoreRule, ...]]], relative: str, is_directory: bool
) -> bool:
    """Whether the ignore files above *relative* ignore it (the last matching rule wins)."""
    result = False
    for base, rules in chain:
        sub = relative[len(base) + 1 :] if base else relative
        for rule in rules:
            if rule.directory_only and not is_directory:
                continue
            if rule.regex.match(sub):
                result = not rule.negated
    return result
