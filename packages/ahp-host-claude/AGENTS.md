# Agent guide

An `ahp-host` provider adapter, living in its own distribution as the
server's AGENTS.md requires ("Adding a provider adapter").

- `provider.py` translates the Claude Agent SDK's message stream into the
  host's neutral `TurnSink` events. Never emit AHP actions directly; the host
  owns ordering and the wire.
- `permissions.py` is the approval policy. Changing what runs without asking is
  a security decision: say so in the commit, and test it.
- The rest, each with the evidence for its choices in its docstring:
  `questions.py` (`AskUserQuestion` <-> input requests), `usage.py` (per-turn
  `UsageInfo`), `models.py` (picker limits: probed at start-up, learned from
  results), `customizations.py` (the customization tree), `completions.py`
  (`/` and `@`), `history.py` (turn marks, edit-and-resend cuts, fork points),
  `edits.py` (edit previews, per-call diffs, changesets), `transcripts.py`
  (another chat's turns as text), `background.py` (tasks and subagent worker
  chats), `client_tools.py`, `plugins.py` (plugins a client publishes, loaded from an
  allowlist: what reaches disk is a security decision, tested in
  `tests/test_plugins.py`), `remote_control.py` (control requests the SDK
  does not wrap), `claude_ai.py` (claude.ai mirrors), `model_responses.py` (`ext-model-responses`:
  one-off model calls, each one SDK query with Claude Code's own system
  prompt, tools and settings switched off; the docstring records what the CLI
  still adds to the request). `LocalClaudeSession` in
  `provider.py` is a session this host runs, and also each of its other chats
  (`_parent` set, held in the default chat's `_chats`); a mirror is a plain
  `ClaudeSession`, which lacks what only a local Claude Code can do (truncate,
  MCP start/stop, customization toggles, more chats, resuming).
- Security decisions recorded in the code, each tested: the question tool
  always reaches the approval callback; Claude Code's permission suggestions
  are offered only as explicit choices, narrowed to the session, never a
  bypass mode or a directory (`permissions.choices`); a chat narrowed away
  from the session's folder runs its gate in Ask (`ClaudeSession._gate`); the
  permission mode Claude Code reports at init is put back to the session's; a
  chat's approval mode (AHP 1.1.0) is its own and moves only that chat's gate:
  it never follows the session's, a key its values leave out is Ask (the
  default), and a mode Claude Code moves itself stays in the chat it happened
  in (`LocalClaudeSession.chat_config_changed`, `_effective`, `_follow_mode`;
  tested in `tests/test_chat_config_host.py`); host tools
  (`mcp__host__...`, the per-turn `StructuredOutput`) pass the approval gate
  like client tools, since they run in the host and touch nothing on this
  machine (`ClaudeSession._pre_tool_use`, `client_tools.is_host_tool`); the
  host `ToolPolicy` is consulted first in `_pre_tool_use` (before the
  client/host tool allow) and in `_can_use_tool`; a deny is binding in every
  mode, and an ask still does the call's bookkeeping; `permissions.POLICY_TOOLS`
  and `POLICY_GLOBS` are pinned by a test. A confirmation's `read_only` hint is
  `permissions.read_only_hint` (True only for the reads `POLICY_TOOLS` files, None
  for a tool it does not list) and `policy_asked` is the policy's ask; an
  automatic answerer (ahp-host-flow's approval rules) may approve on them, so
  both are security decisions (`tests/test_claudehints.py`).
- `agent.py` is the `claude` agent type for `ahp-node` and `from_config`, a
  synchronous factory (`load = "ahp_host_claude:from_config"`) that shares
  `parse_agent_options` and `config.read_config_file` with it. It builds
  `ClaudeProvider(lazy_discovery=True)`: nothing connects at construction, and
  `_ensure_discovered` asks Claude Code once, on the first `create_session` or
  `resume_session` (`agent` never does). A new per-agent key goes in
  `AGENT_OPTIONS`; a new server-only file key in `config.SERVER_ONLY_KEYS`, which
  `from_config` ignores in the file and refuses as a keyword (like any unknown option).
- SDK behaviour not documented by the SDK was read from the CLI it bundles
  (`claude_agent_sdk/_bundled/claude`): `strings` it and search for the
  control request or message schema (`subtype:R("...")`).
- Tests use a fake SDK client (`tests/fakes.py`); no network, no subprocess.
  The one exception is `tests/test_model_responses.py`'s `test_cli_*`: they run
  the CLI the SDK bundles against a local fake Messages API
  (`tests/fake_anthropic.py`, loopback only) and assert on the request body it
  sent, because what the model is given is the extension's contract. They skip
  with a reason when the bundled CLI is absent.
- Conventional commits; `CHANGELOG.md` under `[Unreleased]`.

## Keep it generic

This repository is public. It is a library for anyone to embed or run against
their own deployment, so nothing tracked may name or depend on one particular
setup: no hostnames, machine names, domains, home-directory paths, IP
addresses, tokens, employers or internal projects. Use placeholders
(`example.com`, `my-mac-mini`, `/Users/me`) in code, tests, docs *and* commit
messages — a commit message is as public as the code.

Deployment glue (service files, reverse-proxy config, one fleet's layout)
belongs in the deployment, not here. A feature one setup needs is generalised
into an option or left out.

Anything an agent needs to know about the local setup lives in
`AGENTS.local.md`, gitignored by `*.local.*`. Read it if it exists; never copy
from it into a tracked file.
