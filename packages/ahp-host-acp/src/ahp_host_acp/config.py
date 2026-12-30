"""Settings: a TOML config file, with command-line flags taking precedence.

    # ~/.config/ahp/openclaw.toml
    agent_name = "OpenClaw"
    provider_id = "openclaw"
    port = 4322
    token_file = "~/.config/ahp/openclaw.token"
    command = ["openclaw", "acp"]
    model_command = "/model {model} -s"
    # Run the agent in a container; {cwd}, {uid} and {gid} are filled in per session.
    # launcher = ["docker", "run", "-i", "--rm", "-v", "{cwd}:{cwd}", "-w", "{cwd}", "img"]
    # Pass the agent only these host variables (names or globs); unset passes all.
    # env_allow = ["PATH", "HOME", "LANG"]
    # relay_command = ["python3", "-m", "ahp_host_acp.relay"]
    # relay_host = "172.17.0.1"
    # Ask the agent for its options before each new session (starts it; see the README).
    # refresh_options = true
    # Cancel a turn that runs longer than this many seconds and end it with an error.
    # turn_timeout = 600
    # The agent's own method for steering a running turn; unset queues a follow-up instead.
    # steer_method = "_vendor/steer"
    # The agent's method for taking back a steering message a client removes; see the README.
    # retract_method = "_vendor/retract"
    # Wait up to this many seconds for the agent to answer a stop; unset ends the turn at once.
    # cancel_grace_s = 30
    # Relay the agent's requests under these prefixes to a connected client (see the README).
    # client_ext_prefixes = ["_vendor/"]
    # Pass a client's _meta to the agent (a security decision; see the README).
    # forward_meta = true
    # Keep the agent's _meta for its clients, and forward update kinds it has no use for.
    # forward_agent_meta = true
    # forward_update_prefixes = ["_vendor/"]

    [policy]                      # advisory tool policy; host_tools serves fs/* and terminal/*
    # host_tools = true
    # deny_paths = ["**/.env"]

    [env]
    OPENCLAW_HIDE_BANNER = "1"

    [config_options]              # ACP session config options, fixed on each session
    thought_level = "low"

    [[mcp_servers]]               # MCP servers the agent connects to, per session
    name = "files"
    command = ["mcp-server-filesystem", "/Users/me/projects"]

    [[models]]
    id = "ollama/glm-5.3-flash:cloud"
    name = "GLM 5.3 Flash"
    context_window = 1048576

    [roots]
    llm = 'G:\\llm'

The first model is each new session's default. Use single-quoted (literal)
TOML strings for Windows paths so backslashes are kept as written. `~` is
expanded everywhere a path is expected.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from ahp_host.provider.base import ModelInfo
from ahp_host.provider.policy import PolicyError, ToolPolicy, policy_from_table

from ahp_host_acp.mcp import TRANSPORTS, McpServer
from ahp_host_acp.roots import Roots, parse_root_arg

DEFAULT_STATE = Path.home() / ".local/state/ahp-host-acp"
DEFAULT_PORT = 4322
DEFAULT_BIND = "127.0.0.1"
DEFAULT_AGENT_NAME = "ACP agent"
DEFAULT_PROVIDER_ID = "acp"

_KEYS = frozenset(
    {
        "root",
        "roots",
        "port",
        "bind",
        "token_file",
        "state_dir",
        "agent_name",
        "provider_id",
        "description",
        "command",
        "launcher",
        "env_allow",
        "relay_command",
        "relay_host",
        "policy",
        "decline_feedback",
        "refresh_options",
        "quota_source",
        "turn_timeout",
        "steer_method",
        "retract_method",
        "cancel_grace_s",
        "client_ext_prefixes",
        "forward_meta",
        "forward_agent_meta",
        "forward_update_prefixes",
        "env",
        "models",
        "model_command",
        "config_options",
        "mcp_servers",
        "verbose",
    }
)
# File keys that belong to the server, which `agent.from_config` ignores silently.
SERVER_ONLY_KEYS: Final = frozenset({"port", "bind", "token_file", "verbose"})
_MODEL_KEYS = frozenset({"id", "name", "context_window", "vision"})
_MCP_KEYS = frozenset({"name", "type", "command", "env", "url", "headers"})


class ConfigError(ValueError):
    """A config file or flag the host cannot start with."""


@dataclass(frozen=True)
class Settings:
    roots: Roots
    command: tuple[str, ...]
    port: int = DEFAULT_PORT
    bind: str = DEFAULT_BIND
    token_file: Path | None = None
    state_dir: Path = DEFAULT_STATE
    agent_name: str = DEFAULT_AGENT_NAME
    provider_id: str = DEFAULT_PROVIDER_ID
    description: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    models: tuple[ModelInfo, ...] = ()
    model_command: str | None = None
    config_options: Mapping[str, str | bool] = field(default_factory=dict)
    mcp_servers: tuple[McpServer, ...] = ()
    launcher: tuple[str, ...] = ()
    env_allow: tuple[str, ...] | None = None
    relay_command: tuple[str, ...] | None = None
    relay_host: str | None = None
    policy: ToolPolicy | None = None
    client_methods: bool = False
    decline_feedback: bool = True
    refresh_options: bool = False
    quota_source: str | None = None
    turn_timeout: float | None = None
    steer_method: str | None = None
    retract_method: str | None = None
    cancel_grace_s: float | None = None
    client_ext_prefixes: tuple[str, ...] = ()
    forward_meta: bool = False
    forward_agent_meta: bool = False
    forward_update_prefixes: tuple[str, ...] = ()
    verbose: bool = False


def _path(value: Any, key: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{key} must be a path string")
    return Path(value).expanduser()


def _roots_from_flags(values: list[str]) -> Roots:
    parsed = [parse_root_arg(value) for value in values]
    named = [(name, path) for name, path in parsed if name is not None]
    if not named:
        if len(parsed) > 1:
            raise ConfigError("several --root flags need names: --root NAME=PATH")
        return Roots.single(parsed[0][1].expanduser())
    if len(named) != len(parsed):
        raise ConfigError("mix of named and unnamed --root flags: name them all")
    return _named(dict(named))


def _named(roots: Mapping[str, Path]) -> Roots:
    try:
        return Roots.named({name: path.expanduser() for name, path in roots.items()})
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def _roots_from_file(data: Mapping[str, Any]) -> Roots | None:
    if "root" in data and "roots" in data:
        raise ConfigError("use either root or [roots], not both")
    if "root" in data:
        return Roots.single(_path(data["root"], "root"))
    if "roots" in data:
        table = data["roots"]
        if not isinstance(table, Mapping) or not table:
            raise ConfigError("[roots] must be a table of name = path")
        return _named({name: _path(path, f"roots.{name}") for name, path in table.items()})
    return None


def _command(flag: str | None, data: Mapping[str, Any]) -> tuple[str, ...]:
    command: Any = shlex.split(flag) if flag is not None else data.get("command")
    if isinstance(command, str):
        command = shlex.split(command)
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) and part for part in command)
    ):
        raise ConfigError('no agent to run: give --command, or command = ["prog", "arg"]')
    return tuple(command)


def _launcher(data: Mapping[str, Any]) -> tuple[str, ...]:
    if "launcher" not in data:
        return ()
    launcher = data["launcher"]
    if (
        not isinstance(launcher, list)
        or not launcher
        or not all(isinstance(part, str) and part for part in launcher)
    ):
        raise ConfigError("launcher must be a list of non-empty strings")
    if sys.platform == "win32" and any("{uid}" in part or "{gid}" in part for part in launcher):
        raise ConfigError("launcher: {uid} and {gid} need a POSIX host")
    return tuple(launcher)


def _env_allow(data: Mapping[str, Any]) -> tuple[str, ...] | None:
    if "env_allow" not in data:
        return None
    allow = data["env_allow"]
    if not isinstance(allow, list) or not all(isinstance(name, str) and name for name in allow):
        raise ConfigError("env_allow must be a list of variable names or glob patterns")
    return tuple(allow)


def _decline_feedback(data: Mapping[str, Any]) -> bool:
    value = data.get("decline_feedback", True)
    if not isinstance(value, bool):
        raise ConfigError("decline_feedback must be true or false")
    return value


def _refresh_options(data: Mapping[str, Any]) -> bool:
    value = data.get("refresh_options", False)
    if not isinstance(value, bool):
        raise ConfigError("refresh_options must be true or false")
    return value


def _quota_source(data: Mapping[str, Any]) -> str | None:
    value = data.get("quota_source")
    if value is not None and value not in ("acp", "ollama", "copilot", "agy"):
        raise ConfigError("quota_source must be 'acp', 'ollama', 'copilot', or 'agy'")
    return value


def _forward_meta(data: Mapping[str, Any]) -> bool:
    value = data.get("forward_meta", False)
    if not isinstance(value, bool):
        raise ConfigError("forward_meta must be true or false")
    return value


def _forward_agent_meta(data: Mapping[str, Any]) -> bool:
    value = data.get("forward_agent_meta", False)
    if not isinstance(value, bool):
        raise ConfigError("forward_agent_meta must be true or false")
    return value


def _forward_update_prefixes(data: Mapping[str, Any]) -> tuple[str, ...]:
    value = data.get("forward_update_prefixes", [])
    if not isinstance(value, list | tuple) or not all(isinstance(p, str) and p for p in value):
        raise ConfigError(
            "forward_update_prefixes must be a list of non-empty sessionUpdate kind prefixes"
        )
    return tuple(dict.fromkeys(value))


def _turn_timeout(data: Mapping[str, Any]) -> float | None:
    value = data.get("turn_timeout")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not value > 0:
        raise ConfigError("turn_timeout must be a number of seconds greater than 0")
    return float(value)


def _steer_method(data: Mapping[str, Any]) -> str | None:
    value = data.get("steer_method")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("steer_method must be a method name, such as _vendor/steer")
    return value


def _cancel_grace_s(data: Mapping[str, Any]) -> float | None:
    value = data.get("cancel_grace_s")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not value > 0:
        raise ConfigError("cancel_grace_s must be a number of seconds greater than 0")
    return float(value)


def _retract_method(data: Mapping[str, Any]) -> str | None:
    value = data.get("retract_method")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("retract_method must be a method name, such as _vendor/retract")
    return value


def _client_ext_prefixes(data: Mapping[str, Any]) -> tuple[str, ...]:
    value = data.get("client_ext_prefixes", [])
    if not isinstance(value, list | tuple) or not all(
        isinstance(p, str) and p.startswith("_") and len(p) > 1 for p in value
    ):
        raise ConfigError(
            "client_ext_prefixes must be a list of method prefixes starting with '_',"
            " such as _vendor/"
        )
    return tuple(dict.fromkeys(value))


def _relay_command(data: Mapping[str, Any]) -> tuple[str, ...] | None:
    if "relay_command" not in data:
        return None
    command = data["relay_command"]
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) and part for part in command)
    ):
        raise ConfigError("relay_command must be a list of non-empty strings")
    return tuple(command)


def _relay_host(data: Mapping[str, Any]) -> str | None:
    if "relay_host" not in data:
        return None
    host = data["relay_host"]
    if not isinstance(host, str) or not host:
        raise ConfigError("relay_host must be a non-empty string")
    return host


def _policy(data: Mapping[str, Any]) -> tuple[ToolPolicy | None, bool]:
    """`[policy]`: the tool policy, and whether `host_tools` serves fs and terminal."""
    if "policy" not in data:
        return None, False
    table = data["policy"]
    if not isinstance(table, Mapping):
        raise ConfigError("[policy] must be a table")
    host_tools = table.get("host_tools", False)
    if not isinstance(host_tools, bool):
        raise ConfigError("[policy] host_tools must be true or false")
    try:
        return policy_from_table(table, extra={"host_tools"}), host_tools
    except PolicyError as exc:
        raise ConfigError(str(exc)) from exc


def _strings(data: Mapping[str, Any], key: str) -> dict[str, str]:
    table = data.get(key, {})
    if not isinstance(table, Mapping) or not all(isinstance(v, str) for v in table.values()):
        raise ConfigError(f'[{key}] must be a table of name = "value" strings')
    return dict(table)


def _option_values(data: Mapping[str, Any], key: str = "config_options") -> dict[str, str | bool]:
    """`[config_options]`: a select's value id, or true/false for a boolean option."""
    table = data.get(key, {})
    if not isinstance(table, Mapping) or not all(isinstance(v, str | bool) for v in table.values()):
        raise ConfigError(f'[{key}] must be a table of name = "value" (or true/false)')
    return dict(table)


def _mcp_servers(data: Mapping[str, Any]) -> tuple[McpServer, ...]:
    entries = data.get("mcp_servers", [])
    if not isinstance(entries, list):
        raise ConfigError("mcp_servers must be an array of tables: [[mcp_servers]]")
    servers = []
    for index, entry in enumerate(entries):
        where = f"mcp_servers[{index}]"
        if not isinstance(entry, Mapping):
            raise ConfigError(f"{where} must be a table")
        unknown = sorted(set(entry) - _MCP_KEYS)
        if unknown:
            raise ConfigError(f"{where}: unknown setting(s): {', '.join(unknown)}")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigError(f"{where} needs a name")
        transport = entry.get("type", "stdio")
        if transport not in TRANSPORTS:
            raise ConfigError(f"{where}.type must be one of {', '.join(TRANSPORTS)}")
        if transport == "stdio":
            if "url" in entry or "headers" in entry:
                raise ConfigError(f"{where}: url and headers are for http and sse servers")
            try:
                command = _command(None, entry)
            except ConfigError:
                raise ConfigError(f"{where} needs a command") from None
            servers.append(McpServer(name, command=command, env=_strings(entry, "env")))
        else:
            if "command" in entry or "env" in entry:
                raise ConfigError(f"{where}: command and env are for stdio servers")
            url = entry.get("url")
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                raise ConfigError(f"{where} needs an http(s) url")
            servers.append(
                McpServer(name, transport=transport, url=url, headers=_strings(entry, "headers"))
            )
    names = [server.name for server in servers]
    if len(set(names)) != len(names):
        raise ConfigError("mcp_servers: duplicate names")
    return tuple(servers)


def _models(flags: list[str] | None, data: Mapping[str, Any]) -> tuple[ModelInfo, ...]:
    if flags:
        return tuple(ModelInfo(id=model, name=model) for model in flags)
    entries = data.get("models", [])
    if not isinstance(entries, list):
        raise ConfigError("models must be an array of tables: [[models]]")
    models = []
    for index, entry in enumerate(entries):
        where = f"models[{index}]"
        if not isinstance(entry, Mapping):
            raise ConfigError(f"{where} must be a table")
        unknown = sorted(set(entry) - _MODEL_KEYS)
        if unknown:
            raise ConfigError(f"{where}: unknown setting(s): {', '.join(unknown)}")
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id:
            raise ConfigError(f"{where} needs an id")
        window = entry.get("context_window")
        if window is not None and (not isinstance(window, int) or isinstance(window, bool)):
            raise ConfigError(f"{where}.context_window must be a number")
        vision = entry.get("vision")
        if vision is not None and not isinstance(vision, bool):
            raise ConfigError(f"{where}.vision must be true or false")
        models.append(
            ModelInfo(
                id=model_id,
                name=str(entry.get("name", model_id)),
                max_context_window=window,
                max_prompt_tokens=window,
                supports_vision=vision,
            )
        )
    ids = [model.id for model in models]
    if len(set(ids)) != len(ids):
        raise ConfigError("models: duplicate ids")
    return tuple(models)


def read_config_file(path: Path) -> dict[str, Any]:
    """A config file's top-level table; unknown settings are refused."""
    try:
        # utf-8-sig: Notepad and Windows PowerShell write a byte-order mark.
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ConfigError(f"no config file at {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    unknown = sorted(set(data) - _KEYS)
    if unknown:
        raise ConfigError(f"{path}: unknown setting(s): {', '.join(unknown)}")
    return data


def roots_option(value: object) -> Roots:
    """Roots given from Python: a `Roots`, a path, a list of paths or a name -> path table."""
    if isinstance(value, Roots):
        return value
    if isinstance(value, str | os.PathLike):
        return Roots.single(Path(value).expanduser())
    if isinstance(value, Mapping):
        if value and all(isinstance(v, str | os.PathLike) for v in value.values()):
            return _named({str(k): Path(v).expanduser() for k, v in value.items()})
        if value:
            raise ConfigError("roots must map names to paths")
    elif (
        isinstance(value, Sequence)
        and value
        and all(isinstance(p, str | os.PathLike) for p in value)
    ):
        if len(value) == 1:
            return Roots.single(Path(value[0]).expanduser())
        # Unnamed: each real path is its own URI, and `contains` checks them all.
        return Roots(tuple(Path(p).expanduser().resolve() for p in value))
    raise ConfigError("roots must be a path, a list of paths or a table of name = path")


def load(args: argparse.Namespace) -> Settings:
    """Merge the config file (if any) and the flags; flags win."""
    data: dict[str, Any] = {}
    if args.config is not None:
        data = read_config_file(Path(args.config).expanduser())

    roots = _roots_from_flags(args.root) if args.root else _roots_from_file(data)
    if roots is None:
        raise ConfigError("no folder to serve: give --root, or root / [roots] in a config file")
    for path in roots.paths:
        if not path.is_dir():
            raise ConfigError(f"{path} is not a directory")

    def pick(flag: Any, key: str, default: Any) -> Any:
        return flag if flag is not None else data.get(key, default)

    token_file = args.token_file or (
        _path(data["token_file"], "token_file") if "token_file" in data else None
    )
    state_dir = args.state_dir or (
        _path(data["state_dir"], "state_dir") if "state_dir" in data else DEFAULT_STATE
    )
    port = pick(args.port, "port", DEFAULT_PORT)
    if not isinstance(port, int) or isinstance(port, bool):
        raise ConfigError("port must be a number")
    model_command = pick(args.model_command, "model_command", None)
    if model_command is not None and (
        not isinstance(model_command, str) or "{model}" not in model_command
    ):
        raise ConfigError("model_command must be a string containing {model}")
    description = pick(None, "description", None)
    policy, client_methods = _policy(data)
    return Settings(
        roots=roots,
        command=_command(args.command, data),
        port=port,
        bind=str(pick(args.bind, "bind", DEFAULT_BIND)),
        token_file=token_file,
        state_dir=state_dir.expanduser(),
        agent_name=str(pick(args.agent_name, "agent_name", DEFAULT_AGENT_NAME)),
        provider_id=str(pick(args.provider_id, "provider_id", DEFAULT_PROVIDER_ID)),
        description=str(description) if description is not None else None,
        launcher=_launcher(data),
        env_allow=_env_allow(data),
        relay_command=_relay_command(data),
        relay_host=_relay_host(data),
        policy=policy,
        client_methods=client_methods,
        decline_feedback=_decline_feedback(data),
        refresh_options=_refresh_options(data),
        quota_source=_quota_source(data),
        turn_timeout=_turn_timeout(data),
        steer_method=_steer_method(data),
        retract_method=_retract_method(data),
        cancel_grace_s=_cancel_grace_s(data),
        client_ext_prefixes=_client_ext_prefixes(data),
        forward_meta=_forward_meta(data),
        forward_agent_meta=_forward_agent_meta(data),
        forward_update_prefixes=_forward_update_prefixes(data),
        env=_strings(data, "env"),
        config_options=_option_values(data),
        mcp_servers=_mcp_servers(data),
        models=_models(args.model, data),
        model_command=model_command,
        verbose=bool(args.verbose or data.get("verbose", False)),
    )
