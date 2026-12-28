"""A node's settings: one TOML file for the machine, with an `[[agents]]` list.

    # ~/.config/ahp/node.toml
    token_file = "~/.config/ahp/node.token"
    port = 4321
    log_file = "~/.local/state/ahp-node/node.log"   # rotated; default stderr
    # kept running beside the node by `ahp-node supervise` (optional)
    tunnel = ["ssh", "-N", "-R", "127.0.0.1:4402:127.0.0.1:4321", "ahp-tunnel@gateway.example"]
    # how long a stop or restart waits for running turns to finish, in seconds (default 300)
    drain_timeout = 300

    roots_layout = "tree"         # top-level, before [roots]; or "real" for real paths

    [roots]                       # named folders: file:///llm/..., file:///projects/...
    llm = 'G:\\llm'
    projects = 'C:\\Users\\me\\projects'
    # or, instead of [roots], one unnamed folder served as itself:
    # root = "~/Github"

    [[agents]]
    type = "claude"               # which installed agent package serves it
    [[agents]]
    type = "acp"
    provider_id = "opencode"
    command = ["opencode", "acp"]

    [[fonts]]                     # a file clients may download and use to render
    family = "nasin nanpa"        #   the text this node serves (optional; see
    uri = "file:///src/fonts/nasin-nanpa.otf"  # ahp_protocol.ext.fonts)
    ranges = ["U+F1900-U+F19BF"]  # the codepoint ranges it is for; empty is fine

Everything in an `[[agents]]` table except `type` is that agent's own, handed
to its package as given; the node checks only that `provider_id`s differ.
The first agent is the default: it serves a new session that names no agent, and a
restored session whose agent has since been renamed.

Each `[[fonts]]` entry names a font file under a served root: the node sizes,
hashes and re-declares it in `InitializeResult._meta["ahp-py/fonts"]` (shape
and rules in `ahp_protocol.ext.fonts`). An optional `sha256` of your own is
checked against the file, so a config cannot describe a stale copy. Clients
that do not read the key ignore it; clients that do apply a font only to the
ranges it names.

Use single-quoted (literal) TOML strings for Windows paths so backslashes are
kept as written. `~` is expanded everywhere a path is expected.
"""

from __future__ import annotations

import argparse
import hashlib
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ahp_protocol.ext.fonts import (
    FONT_CONTENT_TYPES,
    MAX_FONT_BYTES,
    MAX_TOTAL_FONT_BYTES,
    check_declaration,
    declaration,
    parse_ranges,
)

from ahp_host.node.roots import Roots, layout_of, parse_root_arg

DEFAULT_STATE = Path.home() / ".local/state/ahp-node"
DEFAULT_PORT = 4321
DEFAULT_BIND = "127.0.0.1"
#: Seconds a stop or restart lets running turns finish before cutting them off.
DEFAULT_DRAIN_TIMEOUT = 300.0

_KEYS = frozenset(
    {
        "root",
        "roots",
        "roots_layout",
        "port",
        "bind",
        "token_file",
        "state_dir",
        "log_file",
        "tunnel",
        "verbose",
        "drain_timeout",
        "agents",
        "fonts",
    }
)


class ConfigError(ValueError):
    """A config file or flag the node cannot start with."""


@dataclass(frozen=True)
class AgentSpec:
    """One `[[agents]]` table: the package that serves it, and its options."""

    type: str
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FontSpec:
    """One `[[fonts]]` table: a font file the node offers its clients for display.

    `uri` is the `file://<root>/<path>` spelling the clients fetch through
    `resourceRead`; `sha256` and `size` are of the file itself, so a client can
    cache by content and skip fonts it already has. The wire shape it becomes
    is `ahp_protocol.ext.fonts.FontDeclaration`.
    """

    family: str
    uri: str
    ranges: tuple[tuple[int, int], ...]
    content_type: str
    size: int
    sha256: str

    def wire(self) -> dict[str, Any]:
        """The `FontDeclaration` this spec becomes."""
        return declaration(
            family=self.family,
            uri=self.uri,
            content_type=self.content_type,
            size=self.size,
            sha256=self.sha256,
            ranges=[
                f"U+{start:04X}-U+{end:04X}" if start != end else f"U+{start:04X}"
                for start, end in self.ranges
            ],
        )


@dataclass(frozen=True)
class NodeSettings:
    roots: Roots
    agents: tuple[AgentSpec, ...]
    port: int = DEFAULT_PORT
    bind: str = DEFAULT_BIND
    token_file: Path | None = None
    state_dir: Path = DEFAULT_STATE
    #: Where the node logs, rotated; None logs to stderr.
    log_file: Path | None = None
    #: A command `supervise` keeps running beside the node (an `ssh -N -R` to
    #: a gateway, say); empty for none.
    tunnel: tuple[str, ...] = ()
    verbose: bool = False
    #: How long SIGTERM / `restart` waits for running turns before the node
    #: closes anyway. A turn cut off at the deadline is resumable after the
    #: restart (for agents that can resume), so this bounds downtime, not work.
    drain_timeout: float = DEFAULT_DRAIN_TIMEOUT
    #: Fonts the node offers its clients for display (`[[fonts]]` tables), in
    #: config order. Empty tuple declares none.
    fonts: tuple[FontSpec, ...] = ()


def _path(value: Any, key: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{key} must be a path string")
    return Path(value).expanduser()


def _named(roots: Mapping[str, Path], layout: str = "tree") -> Roots:
    try:
        return Roots.named({name: path.expanduser() for name, path in roots.items()}, layout)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def roots_from_flags(values: list[str], layout: str = "tree") -> Roots:
    parsed = [parse_root_arg(value) for value in values]
    named = [(name, path) for name, path in parsed if name is not None]
    if not named:
        if len(parsed) > 1:
            raise ConfigError("several --root flags need names: --root NAME=PATH")
        return Roots.single(parsed[0][1].expanduser())
    if len(named) != len(parsed):
        raise ConfigError("mix of named and unnamed --root flags: name them all")
    return _named(dict(named), layout)


def roots_from_file(data: Mapping[str, Any], layout: str = "tree") -> Roots | None:
    if "root" in data and "roots" in data:
        raise ConfigError("use either root or [roots], not both")
    if "root" in data:
        return Roots.single(_path(data["root"], "root"))
    if "roots" in data:
        table = data["roots"]
        if not isinstance(table, Mapping) or not table:
            raise ConfigError("[roots] must be a table of name = path")
        return _named({name: _path(path, f"roots.{name}") for name, path in table.items()}, layout)
    return None


def read_toml(path: Path) -> dict[str, Any]:
    config_path = path.expanduser()
    try:
        # utf-8-sig: Notepad and Windows PowerShell write a byte-order mark.
        return tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ConfigError(f"no config file at {config_path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{config_path}: {exc}") from exc


def _agents(data: Mapping[str, Any]) -> tuple[AgentSpec, ...]:
    tables = data.get("agents")
    if not isinstance(tables, list) or not tables:
        raise ConfigError("no agents: add at least one [[agents]] table with a type")
    specs: list[AgentSpec] = []
    seen: set[str] = set()
    for index, table in enumerate(tables):
        if not isinstance(table, Mapping):
            raise ConfigError(f"agents[{index}] must be a table")
        kind = table.get("type")
        if not isinstance(kind, str) or not kind:
            raise ConfigError(f"agents[{index}] needs a type (the agent package, e.g. 'claude')")
        options = {key: value for key, value in table.items() if key != "type"}
        provider_id = options.get("provider_id", kind)
        if provider_id in seen:
            raise ConfigError(f"two agents share the provider_id {provider_id!r}")
        seen.add(str(provider_id))
        specs.append(AgentSpec(kind, options))
    return tuple(specs)


def _fonts(data: Mapping[str, Any], roots: Roots) -> tuple[FontSpec, ...]:
    """The `[[fonts]]` tables as validated specs, sized and hashed on the spot.

    A font must live under a served root (a client fetches it through the
    same jail everything else is read through) and stay in the size caps the
    extension defines; the file's own bytes decide `size` and `sha256`, and
    the extension decides `contentType` from the file's extension.
    """
    tables = data.get("fonts")
    if tables is None:
        return ()
    if not isinstance(tables, list) or not tables:
        raise ConfigError("fonts must be at least one [[fonts]] table")
    specs: list[FontSpec] = []
    total = 0
    for index, table in enumerate(tables):
        if not isinstance(table, Mapping):
            raise ConfigError(f"fonts[{index}] must be a table")
        unknown = sorted(set(table) - {"family", "uri", "ranges", "sha256"})
        if unknown:
            raise ConfigError(f"fonts[{index}]: unknown setting(s): {', '.join(unknown)}")
        family = table.get("family")
        if not isinstance(family, str) or not family.strip():
            raise ConfigError(f"fonts[{index}] needs a family (how clients name the font)")
        uri = table.get("uri")
        if not isinstance(uri, str) or not uri:
            raise ConfigError(f"fonts[{index}.family] needs a uri under a served root")
        real = roots.real_path(uri)
        if real is None or not real.is_file():
            raise ConfigError(f"fonts[{index}]: {uri} is not a file under a served root")
        content_type = FONT_CONTENT_TYPES.get(real.suffix.lower())
        if content_type is None:
            supported = ", ".join(sorted(FONT_CONTENT_TYPES))
            raise ConfigError(
                f"fonts[{index}]: {real.name}: suffix {real.suffix!r} is not a font ({supported})"
            )
        size = real.stat().st_size
        if size > MAX_FONT_BYTES:
            raise ConfigError(
                f"fonts[{index}]: {real.name} is {size} bytes, over the {MAX_FONT_BYTES} cap"
            )
        total += size
        if total > MAX_TOTAL_FONT_BYTES:
            raise ConfigError(
                f"the [[fonts]] files weigh {total} bytes in total,"
                f" over the {MAX_TOTAL_FONT_BYTES} cap"
            )
        errors = check_declaration(
            declaration(
                family=family,
                uri=uri,
                content_type=content_type,
                size=size,
                sha256="0" * 64,
            )
        )
        if errors:  # pragma: no cover - the checks above already rule these out
            raise ConfigError(f"fonts[{index}]: {'; '.join(errors)}")
        ranges = () if "ranges" not in table else _ranges(table["ranges"], f"fonts[{index}].ranges")
        sha256 = hashlib.sha256(real.read_bytes()).hexdigest()
        declared = table.get("sha256")
        if declared is not None and (
            not isinstance(declared, str) or declared.strip().lower() != sha256
        ):
            raise ConfigError(
                f"fonts[{index}]: {real.name}'s sha256 is {sha256}, not what the config says"
            )
        spec = FontSpec(
            family=family,
            uri=uri,
            ranges=ranges,
            content_type=content_type,
            size=size,
            sha256=sha256,
        )
        try:
            errors = check_declaration(spec.wire())
        except ValueError as exc:
            raise ConfigError(f"fonts[{index}]: {exc}") from exc
        if errors:  # pragma: no cover - the checks above already rule these out
            raise ConfigError(f"fonts[{index}]: {'; '.join(errors)}")
        specs.append(spec)
    return tuple(specs)


def _ranges(value: Any, key: str) -> tuple[tuple[int, int], ...]:
    try:
        return parse_ranges(value)
    except ValueError as exc:
        raise ConfigError(f"{key}: {exc}") from exc


def load(args: argparse.Namespace) -> NodeSettings:
    """Merge the config file and the flags; flags win."""
    data = read_toml(Path(args.config))
    unknown = sorted(set(data) - _KEYS)
    if unknown:
        raise ConfigError(f"{args.config}: unknown setting(s): {', '.join(unknown)}")

    try:
        layout = layout_of(getattr(args, "roots_layout", None), data.get("roots_layout", "tree"))
    except ValueError as exc:
        raise ConfigError(f"{args.config}: {exc}") from exc
    roots = roots_from_flags(args.root, layout) if args.root else roots_from_file(data, layout)
    if roots is None:
        raise ConfigError("no folder to serve: give --root, or root / [roots] in the config")
    for path in roots.paths:
        if not path.is_dir():
            raise ConfigError(f"{path} is not a directory")

    token_file = args.token_file or (
        _path(data["token_file"], "token_file") if "token_file" in data else None
    )
    state_dir = args.state_dir or (
        _path(data["state_dir"], "state_dir") if "state_dir" in data else DEFAULT_STATE
    )
    log_file = getattr(args, "log_file", None) or (
        _path(data["log_file"], "log_file") if "log_file" in data else None
    )
    tunnel = data.get("tunnel", [])
    if not isinstance(tunnel, list) or not all(isinstance(part, str) for part in tunnel):
        raise ConfigError("tunnel must be a command: a list of strings")
    port = args.port if args.port is not None else data.get("port", DEFAULT_PORT)
    if not isinstance(port, int) or isinstance(port, bool):
        raise ConfigError("port must be a number")
    drain_timeout = data.get("drain_timeout", DEFAULT_DRAIN_TIMEOUT)
    if (
        not isinstance(drain_timeout, int | float)
        or isinstance(drain_timeout, bool)
        or drain_timeout < 0
    ):
        raise ConfigError("drain_timeout must be a number of seconds, 0 or more")
    return NodeSettings(
        roots=roots,
        agents=_agents(data),
        fonts=_fonts(data, roots),
        port=port,
        bind=str(args.bind if args.bind is not None else data.get("bind", DEFAULT_BIND)),
        token_file=token_file,
        state_dir=state_dir.expanduser(),
        log_file=log_file.expanduser() if log_file else None,
        tunnel=tuple(tunnel),
        verbose=bool(args.verbose or data.get("verbose", False)),
        drain_timeout=float(drain_timeout),
    )
