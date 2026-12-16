# Changelog

## [Unreleased]

### Changed — `message_id` is forwarded on a steered worker chat

- `steer` takes ahp-host's optional `message_id` keyword and hands it to the worker's session when
  that session's `steer` takes it.

### Added — `content_ref` passes through the sink wrappers

- `MaskingSink` and `TurnTee` forward ahp-host's new `TurnSink.content_ref` after flushing
  buffered text, as they do `content_part`, so a shown file never lands above text sent before it.

### Fixed — the opening mark no longer leaks into spawned tasks

- `opening_worker()` marks the task that opened the chat, not a boolean the context copies: a task
  created inside the window no longer keeps the mark for life. `FlowSession.chat_config_changed`
  also honours a delivery for a chat it already holds (`seeds_chat`); only the new chat's seed
  is ignored.

### Fixed — the host's seed for a worker chat is not an overlay

- The host now tells an agent a worker chat's values from inside `open_tool_chat` (ahp-host
  fails closed when it cannot). Those are the baseline the worker's inner session was built
  from, not a client's change, so `FlowSession.chat_config_changed` ignores a delivery that
  arrives inside `opening_worker()` (a context variable around every `open_tool_chat` call);
  otherwise the seed would reach the inner session as an overlay and override the per-call effort
  or approval mode the flow had decided.

### Added — `resultMetadata` through the sink wrappers (upstream `c301d494`)

- The masking sink wrappers in `bridge.py` forward `result_metadata` to the outer sink, masked like
  the rest of a result.

### Changed — a chat's Approvals and effort no longer follow the session (upstream `c301d494`)

- A run resolves its calls' modes from its main chat's values alone once the host has given
  it any (`FlowSession._run_values`): a key they leave out is unset (flow.toml decides), never
  the session's value. A chat the host has not described still follows the session.
- The session's Approvals change no longer reaches the running workers of a run whose main
  chat has values; "approve all for this run" is `chat/configChanged` on the run's main chat.

### Added — `[workflows] forward_x`

- Lists `opts.x` keys of an `agent()` call to copy into an in-process worker's message
  `_meta["ahp-py/flow-x"]` as `{key: value}`. Empty by default (nothing forwarded). Non-JSON
  values are skipped with a log line. The values are already in the replay key through `opts`.

### Added — a client can continue an ended run in a new turn

- `_meta["ahp-py/flow"]` = `{continueRun: "<run id>"}` on a turn continues an earlier run of
  the host from its journal, from any chat or session: finished `agent()` calls replay, the
  rest run live, under a new run id (`resumedFrom`), with a fresh `runStarted`. Cancel stays
  cancel; nothing continues by itself.
- The journal header records the run's principal (optional `principal`, `JOURNAL_VERSION`
  stays 1; older journals read as none; the optional `model` is recorded too and a continue
  reuses it). Ownership is checked before any other refusal, so a stranger gets one answer for
  unknown, live, restart-pending, corrupt and masked runs. A continue is refused unless the caller's principal
  equals it, and the continued run records the same one. `RunOptions.principal` sets it.
- Refused with a `flow.run` failure and no dispatch: unknown id or another principal's (one
  answer for both), a live run, an unreadable journal, a masked one. `[resume] continue =
  false` switches the client path off (default `true`). Needs `ahp-protocol` with
  `flow.parse_continue_start`.

### Fixed — review fixes (security)

- The JS runner's host hooks (`hostCall`, `hostNotify`, `hostStart`) parse the script's
  JSON without letting a host-realm `SyntaxError` reach the script. Before, a script that
  replaced `JSON.stringify` before `log()`, `phase()`, `canvas()`, a gate or `workflow()`
  could reach the host `Function` and `process`.
- The Node and Python script runners start with an allowlisted environment (PATH, locale,
  TZ, temp dir, and the variables Windows needs), so a script cannot read the host's API
  keys or tokens. `HOME`, `LD_LIBRARY_PATH` and version-manager variables are no longer
  passed; a `node` that only starts through such a shim needs `AHP_FLOW_NODE` set to the real
  binary.
- A script error's stack keeps only the script's own frames, without host install paths.
- Host-initiated git uses literal pathspecs (an agent's `*.txt` file no longer commits the
  user's own edits) and runs no hooks. Non-UTF-8 file names are kept.
- `ask()` choice ids, enum values and property names are masked like labels.
- `redact_step` redacts every attempt of a retried or fallen-back call, and on a named chat
  only that call's own turn.
- Workers reach only the client tools they were offered, and never the client that offers
  the fleet tools.
- Approvals changes reach named chats and a run's live workers.

### Fixed — review fixes

- An `agent()` call cancelled from outside still charges the tokens it reported to the
  budget and quota.
- An ACP turn charges its summed usage from `_meta.turnTokenTotals`, not only its latest
  model call.
- A fleet call that fails after starting stops its node session. A failed reattach probe no
  longer starts a second node session.
- A named chat stays usable after one of its calls times out, and a failed first call no
  longer pins it to its provider.
- A worker's client tool call pauses the idle watchdog.
- A worker whose setup fails after its session exists is cleaned up.
- Restored in-flight records that a continued run cannot resume are dropped.
- Each attempt of a worktree call gets its own worktree.
- Changeset operations run once under concurrency and recover from partial failures. An
  applied or committed changeset is resolved even if its worktree cannot be removed (the
  leftover is logged).
- A worker whose approver cannot be built, or whose resumed session's setup fails, closes
  that session.
- `nan`/`inf` seconds, an unreadable `flow.toml`, and a `changesets.branch` without
  `{runId}`/`{ordinal}` are config errors.
- One failing redaction request no longer blocks the spool.
- An inline script ends at its last fence, and `NaN`/`Infinity` args are refused.
- `library.run` releases the journal when its setup fails.

### Changed — review fixes

- `dispatch.py` is split: `RoutingDispatcher` lives in `router`, `RemoteWorkerChats` in
  `remotechats` (both re-exported from `dispatch`).
- One shared number check for the engine's usage counters and for `flow.toml`.

## [0.1.0] - unreleased

### Fixed — cancellation on Python 3.11

- A remote worker's relayed request waits for `approval_timeout` under `asyncio.timeout`,
  not `wait_for`, so a skip landing as the answer arrives is not lost on Python 3.11
  (with ahp-client's matching fix, a skipped per-call step now always stops).

### Added — release preparation (M18)

- `scripts/smoke_wheel.py` checks an installed wheel from outside the checkout (CI's wheels job and release.yml run it).
- `RELEASING.md`: the release procedure and the release order.
- `tests/docs/test_compatmd.py` checks the root `COMPATIBILITY.md`.
- `tests/docs/test_releasing.py` checks that each package's CHANGELOG has one `## [<__version__>] - unreleased` (or dated) section and that `release.yml`'s extractor finds it non-empty, by a Python port of its awk and by running the awk itself where there is one.

### Changed — release preparation (M18)

- The version is 0.1.0 (was 0.1.0.dev0).
- Sibling pins are `~=0.1.0` (ahp-client, ahp-host-claude, ahp-host-acp; ahp-gateway for tests); the root `[tool.uv.sources]` lists ahp-host-flow.

### Added — the support matrix check (M18)

- `tests/docs/support_matrix.py` renders the root README's support matrix from the provider classes (`issubclass` against the `ahp_host.provider.base` protocols for the detected columns, stated cells for the rest) and `tests/docs/test_supportmatrix.py` fails when the README table, the classes or the "ACP agents known to work" section drift; the detected cells are also pinned by hand (`test_supportmatrix_detected_columns_match_the_pinned_table`), and the ACP rows' Session resume cells say whether the agent's own conversation survives (host-side only for the reference agent). Test code only: `src/` still imports no provider statically.

### Added — the reference agent (M18)

- `engine.errorkinds.classify` reads an ACP agent's rate limit: an `acp.<code>` failure whose message says `rate limit` or `too many requests`, or has `429` next to an HTTP status word (`HTTP 429`, `status code: 429`; a bare 429 elsewhere, such as a line number, does not count), is `rate_limited` and transient, so `fallback` and `on_busy` apply to the reference agent's HTTP 429. `ERROR_TABLE` gains the row `acp.* (rate-limit text)`. `tests/unit/test_errkind_table.py`.
- `tests/integration/test_refflow.py`: a phase routed to the reference agent (against ahp-host-acp's stub server) answers the call, a 429 is journalled as `rate_limited`, and the README's "An OpenAI-compatible endpoint" block parses.

### Added — secrets out of the run log (M17)

- With `RunOptions.redact` set and `keep_source` left False (new, default), the journal header stores the script and its args masked, and each child `workflow` record its source masked. The header carries `sourceSha` and `argsSha` and a workflow record `sourceSha`, always the sha256 of the real text (`engine.text_sha`; args by the canonical JSON); old readers ignore them (`JOURNAL_VERSION` stays 1). `engine.source_masked`/`args_masked` tell a masked header apart. Resuming such a run needs the real script (a different one is refused) and the same args (`has_args`); a masked child workflow is resolved from the registry again and refused if its sha256 changed, as a failing `workflow()` call. `keep_source=True` keeps the raw text. `tests/unit/test_maskjournal.py`.
- A masked journal never loses a run. After a restart `FlowSession.resume_turn` gets the real script by re-resolving the run's workflow, named by the turn's own message read back from the stored chat (ahp-host's new `ObservesChatState`), and the real args by re-parsing that message with the same parser as a new turn (`FlowSession._parse_start`); both are checked against `sourceSha`/`argsSha`, and a mismatch fails the turn with "the workflow changed since the run started" (or "the args changed ..."), never runs something else. `tests/integration/test_maskresume.py` (drain and crash over `FileSessionStore`, a secret in the script and the args, neither in either journal).
- `RunOptions.resume_source` and `resume_args` (kept out of repr and equality; `engine.NO_RESUME_ARGS` when unset; need `resume_from`): a library caller's real script and args for a masked journal, checked by sha256; on an unmasked journal `resume_args` must match. `tests/unit/test_maskjournal.py`.
- `[journal] keep_source` in flow.toml (`config.JournalConfig`, default `false`) is the provider's `RunOptions.keep_source`. `tests/unit/test_journalcfg.py`, `tests/integration/test_maskwire.py`.
- `flow run` masks with the builtin credential shapes: its journal (script and args with their sha256), `log()` lines and errors. `--args` is allowed with `--resume` (checked against the journal's sha256; `--budget` still is not), `--keep-source` keeps the text (with `--config`, it overrides `[journal] keep_source`), and `--wire-log PATH` (with `--config`) writes the in-process host's frames. `tests/unit/test_cli_mask.py`, `tests/unit/test_cli.py`.
- The sandbox masks a script's `log()` lines and its error (message, stderr, stack) with `RunOptions.redact`, and `library.FlowRun.log` masks too, so the library, the CLI and the provider all get them masked. `tests/unit/test_maskjournal.py`.
- Wire logs the flow host builds are masked by the run's `Redactor`: `python -m ahp_host_flow --wire-log PATH` (`build_host(wire_log=)`) and `flow run --config --wire-log PATH` pass it as ahp-host's `Host(wire_log_mask=)`. The proving test: a secret in the args and in the script text appears in neither the journal nor the wire log of a hosted run. `tests/integration/test_maskwire.py`.

### Added — durable worker chats (M17)

- Named chats (`opts.x.chat`) are persisted in the flow resume state and rebuilt after a restart: `dispatch.DurableWorkers` (`named`, `inflight`, `restored_named`, `restored_inflight`; `to_json`) is shared by the run's `RunEntry.durable` and its `ProviderDispatcher(durable=...)`. At the end of each turn the dispatcher records the chat's provider, worker chat, title, config, folder and, on a `ResumableAgentProvider`, the inner session's resume state (`namedChats`, camelCase keys, all optional; `RESUME_STATE_VERSION` stays 1). After a restart the first call naming the chat resumes its session in the same worker chat (log: `... resumed its session on provider ... after the restart`); otherwise the chat is recreated with a log line (`... was recreated after the restart; ...`), as before. A `resume_session` failure logs and recreates. `_parse_runs` reads `namedChats` and `inflight` and drops malformed items with a warning, keeping the run; a second restart before the call is reached keeps the record. `tests/unit/test_durnamed_state.py`, `tests/integration/test_durnamed.py`, with `ResumableHoldProvider` (`tests/flow_fakes.py`).

- A cut-off unnamed call on a provider that resumes sessions and turns is resumed in place: `ProviderDispatcher` records `{provider, turnId, innerState}` in `DurableWorkers.inflight` when the turn starts (schema-less, no worktree, `ResumableAgentProvider`; dropped when the call ends) and, after a restart, resumes the session on the old worker chat and calls `resume_turn` instead of sending the prompt again (log: `... resumed the turn the restart cut off on provider ... in place (...)`). A session that cannot resume turns is sent the prompt as a new turn, and a failed `resume_session` falls back to a new worker chat; schema and worktree calls are dispatched again as before. `tests/integration/test_durinflight.py`.
- `engine.DispatchHandle.worker_chat` (and `StartRecord.worker_chat`, the journal `started` handle's `workerChat`): an in-process call's resumable worker chat, in a field of its own instead of `session`; the in-process dispatcher reads only it and the fleet and remote dispatchers only `session` (`fleet.reattach_session`). `tests/unit/test_handle_kinds.py`.
- A worker turn is kept in `inflight` only when a host shutdown cut it off: an abort (`ProviderDispatcher(aborted=)`, the run's `AbortSignal`), a skip, the idle watchdog or a stop the run made (budget, quota, wall time, call timeout: `stop_cause`) drops it. `tests/integration/test_durinflight.py`.
- A named chat that is recreated after a restart says why: it ran on another provider, the provider cannot resume sessions, it recorded no session state, or its worker chat is gone. `tests/integration/test_durnamed.py`.
- `tests/flow_fakes.py`: `ResumableHoldSession` resumes turns (answering `RESUMED_IN_PLACE`), `TurnlessHoldSession` does not, and `ResumableHoldProvider`'s `resumes_turns`, `records_state` and `fail_resume` flags make the negative cases (no state recorded, no `resume_turn`, `resume_session` failing), each tested in `tests/integration/test_durinflight.py`.

### Added — per-call sandboxed hosts (M17)

- `providers.<name>.launch` ('module:function', an async factory) and `per_call` (`ProviderConfig.launch`, `.per_call`): a remote provider whose host is started by your own code instead of dialed at a `url`. `launch` is exclusive with `load`, `via` and `url`, and refuses `token_file`; `per_call = true` needs `launch`. `engine.remote` has `LaunchRequest` and the `Launcher` type (request -> transport and teardown), and `RemoteSpec.launch`/`per_call`; `loading.load_launcher` imports the factory. `tests/unit/test_launchcfg.py`.
- `ClientDispatcher` launches, dials, runs and tears down a host per call: with `launch` alone the host is started on first use and closed by `aclose`; with `per_call` every call gets its own, launched with the call's folder (`opts.x.cwd`) and the client tools and torn down after it on every path (done, failed, skipped, aborted), a launch or dial failure being `unavailable` (transient). A call a restart cut off is run again on a new host (logged), not reattached. `provider.remote_for` loads the launcher (a bad import is `unavailable`). `tests/launch_fakes.py`, `tests/unit/test_percall_engine.py`, `tests/integration/test_percall.py`.
- A per-call host is torn down when the call is skipped or aborted while its client still connects, or while that client closes (one shielded teardown); both used to leak the launched host now and then.
- The README's launcher publishes the container's port on `127.0.0.1` and starts `python -m ahp_host_acp --bind 0.0.0.0 --token-file ...` inside it (ahp-host-acp's new off-loopback bind), not `--network host`; it says a shared (non-`per_call`) launch gets no folder or client tools. `tests/docs/test_sandboxhost_readme.py` runs the launcher's imports and checks every ACP-host flag it passes against that CLI's parser.

### Added — client tools in workers (M17)

- `[workflows] client_tools` (`WorkflowsConfig.client_tools`): `true` (default), `false`, or an array of tool names (order kept, no duplicates) offered to workers. New top-level module `clienttools.py`: `ClientTools` keeps the session's `activeClients` and filters their tools by that setting (the gateway's fleet tools are never offered): `clients()`, `first()`, `definitions()` (deduplicated by name, first client wins) and `owner(name)`. `tests/unit/test_ctoolcfg.py`.
- In-process workers get the session's client tools: `FlowSession` keeps a `ClientTools` and forwards each `active_clients_changed` to the live worker sessions that follow active clients (`FollowsActiveClients`); `ProviderDispatcher(client_tools=...)` creates a worker's session with the first client's tools and refreshes the session (a named chat's too) with the full list before each turn. Tool inputs and results are not masked. `tests/integration/test_workerctool.py`, with `ClientToolProvider` (`tests/flow_fakes.py`) and `join_tool_client` (`tests/clienttool_fakes.py`).

- Remote workers advertise the run's client tools: `engine.remote` has `OffersClientTools` (`tools()`, `run_tool()`) and `RemoteToolError`; `ClientDispatcher` creates the remote session with a `ClientToolHost` for the tools a worker `RemoteOut` offers, and a remote call of one runs through `_WorkerOut.run_tool` on the worker chat (`run_client_tool` to the owning client). `RemoteWorkerChats(client_tools=...)`; fleet workers are unchanged. `tests/integration/test_remotectool.py`.

### Fixed — M16 review

- `Scheduler()` no longer needs a running event loop: the loop is taken lazily, and only with a `wall_budget`, at the first check inside the loop (the wall clock and its timer start there). The synchronous `tests/unit/test_scheduler.py` tests pass again.
- A fleet call the run itself stops (a live stop on budget, wall time or quota, or `call_timeout`/`opts.x.timeout`) now stops its node session instead of leaving it running as if the host were stopping. The Scheduler sets the call's `StopCause` (`engine.StopCause`, `engine.stop_cause()`) before it cancels, and `StepDispatcher.run_agent` puts its timeout scope on it; only a cancellation with no abort and no stop cause detaches. `tests/integration/test_fleet_stopcause.py`.
- A live-stopped call's main-chat `agent` tool call is completed as an error step (`stopped: <reason>`, "agent() stopped") instead of staying `running`. `tests/integration/test_livestop_hosted.py`.
- The usage of a failed attempt is counted: each dispatch attempt reports into a usage slot of its own (`engine.begin_usage_attempt`/`end_usage_attempt`, used by `RoutingDispatcher`), the Scheduler sums the slots, and a finished call takes per counter the larger of its result and that sum. An exhausted `retry_empty` and a primary that failed before its fallback now reach the budget, the journal record and the quota. `ProviderDispatcher` and the fleet dispatcher report a failed attempt's final usage. `tests/unit/test_attempt_usage.py`, `tests/integration/test_retryempty.py`, `tests/integration/test_fallchain_dispatch.py`.
- `concurrency = "probe"`: callers that arrive while the probe runs wait for it (they used to go through with no limit), and a first caller cancelled mid-probe leaves the probe to the next caller instead of losing it. `tests/unit/test_provslots.py`, `tests/integration/test_provslots_probe_hosted.py` (end to end through flow.toml).
- ACP: an input that ahp-host-acp marks as its context gauge (`acpUsage.inputGauge`) counts 0 input tokens, and `acpUsage.cost`, the ACP session's running total, is taken as a delta per call, so later calls on a reused session (a named chat) count only what they add. `tests/unit/test_budgetctr_usage.py`, `tests/integration/test_flowlimits_hosted.py`.
- A live check with nothing in flight neither logs nor marks a stop (no more "stopping 0 agent() call(s) in flight"). Schema failures and non-JSON results are journaled with kind `failed`. `tests/unit/test_quota_ledger.py`, `tests/unit/test_errkind_journal.py`, `tests/unit/test_errkind_table.py` (every `ERROR_TABLE` row classifies as listed).
- An in-process call's `AgentResult.usage` carries `cache_read_tokens` beside `input_tokens` and `output_tokens` (for the input and cache budgets); `tests/integration/test_provider_dispatcher.py` expects the new key.
- `idle_timeout` is accepted on fleet providers (it used to be an unknown key there); `tests/unit/test_flow_toml.py` now checks its value instead.

### Documentation (M17)

- README `Running on sandboxed hosts`: a `launch`/`per_call` flow.toml and a container launcher (`LaunchRequest` to transport and teardown), with what crosses the boundary and what does not (worktrees, named chats and `attach`, restart), and a reminder to set the ACP host's `env_allow`. `tests/docs/test_sandboxhost_readme.py` parses both examples.

### Documentation (M16)

- Plan status and the M16 result (the proving tests and the known limits); `test_format_doc_m16_result` checks that every test path it names exists. README and `docs/format.md` state the `reserve` default; AGENTS.md lists the M16 invariants.

### Added — fallback chain (M16)

- `providers.<name>.fallback` (`ProviderConfig.fallback`, all kinds) and `routing.rules[].fallback` (`RoutingRule.fallback`): providers tried in order when a call fails as `unavailable`, `rate_limited`, `timeout`, `empty` or transient `failed`. Validated at load (unknown names, a provider listing itself, `fallback cycle: a -> b -> a`). `routing.fallback_chain` expands the chain; `RoutingDispatcher.run_agent` walks it, logging `agent() #n: fell back from a to b (kind)`, skipping fleet and remote candidates for `opts.x.chat`/`attach` calls, and attempt-numbering tool call ids across fallbacks and `retry_empty`. Resume keys keep the routed provider. A later dispatch report writes another `started` record whenever it names another place than the recorded one (a fallback's provider, or a retry attempt's chat or node session on the same provider), so a reattach after a cut-off attempt points at the live one; `load_journal` keeps the last. Before, a single report was written per call; `tests/unit/test_scheduler_journal.py` now expects one record per distinct handle. `tests/unit/test_fallchain_config.py`, `tests/integration/test_fallchain_dispatch.py`.

### Added — provider concurrency (M16)

- `providers.<name>.concurrency` (`ProviderConfig.concurrency`): an integer >= 1 for any kind, or `"probe"` for an in-process provider. New top-level module `limits.py`: `ProviderSlots` (a semaphore with a changeable limit, shared across runs; `on_busy` halves a non-explicit limit, never below 1), `probe` (two minimal turns in parallel on two fresh sessions; single slot when the second's first event comes after at least `PROBE_RATIO` = 0.8 of the first turn's length) and `ProviderSlotsRegistry` (`FlowProvider.provider_slots`, one entry per provider name, probed once at first use). `RoutingDispatcher(slots=)` holds the slot around each dispatch attempt, inside the run's own Scheduler slot; a `rate_limited` error, or a transient `unavailable` one, calls `on_busy`. `tests/limits_fakes.py` (`SingleSlotProvider`, `ParallelProvider`), `tests/unit/test_provslots.py`, `tests/integration/test_provslots_probe.py`.

### Added — heartbeat (M16)

- `[limits] heartbeat` (seconds > 0, default 30; `LimitsConfig.heartbeat`): while at least one `agent()` step is in flight, a session publisher that is a `PublishesChatActivity` gets a `chat/activityChanged` on the run's main chat every `heartbeat` seconds ("Running 2 steps") with `_meta['ahp-py/flow'] = {'heartbeat': {'running', 'tick'}}` (ticks count from 1). The activity is cleared when the run ends. This keeps `ahp-client`'s default 300 s `idle_timeout` from firing on a silent step; the README no longer advises `idle_timeout=None`. `tests/integration/test_heartbeat_run.py`.

### Added — idle watchdog and retry_empty (M16)

- `idle_timeout` is allowed on in-process and fleet providers too (remote keeps its 600 s default; the others have no watchdog unless set). `bridge.Watchdog` (`start`, `touch`, `pause`, `resume`, `stop`) fires once after that many silent seconds; `TurnTee(watchdog=)` touches it on every forwarded event (text, reasoning, tool calls, notifications, usage, failure) and pauses it while a confirmation or input request is open. `ProviderDispatcher` cancels the turn (inner cancel reason `idle timeout`, not a skip) and the call fails with kind `timeout`; the fleet wait loop samples the node session at least twice per `idle_timeout` and treats a changed row status, or a changed `activity` (ahp-gateway's fingerprint of the node session's chat, on every `wait_for_sessions` row), as activity, `waiting` as a pause, and stops the node session on expiry (`tests/integration/test_fleet_idlewatch.py`). `ProviderConfig.retry_empty` (all kinds, default 0): `RoutingDispatcher` dispatches again while the reply is empty (no text, or no value for a schema), summing usage and cost into one `AgentResult`; a retry's main-chat tool call is `agent-<n>-a<k>`; still empty fails with kind `empty`. `tests/integration/test_idlewatch.py`, `tests/integration/test_retryempty.py`.

### Added — per-user quotas (M16)

- `flow.toml` `[quotas]` (`QuotaLimits`, `FlowConfig.quotas`): `tokens_per_day`, `tokens_per_run`, `cost_per_day`, `cost_per_run`. `engine/quota.py`: `QuotaLedger` keeps each principal's day totals in `<state_dir>/quotas.json` (written atomically, a missing or corrupt file starts empty, a stale day counts as 0) and `RunQuota` is one run's view, passed as `RunOptions.quota`. The Scheduler refuses a call at a reached limit (`quota tokens_per_run reached: 120 of 100`, logged as `...; agent() #n refused`, `agent()` throws), stops calls in flight that pass one live (kind `budget`), and charges each call once when it settles. The provider builds one ledger when `[quotas]` is set and charges the turn's principal; runs with none share the '' bucket. `tests/unit/test_quota_ledger.py`, `tests/integration/test_quota_hosted.py`.

### Added — [limits] and call timeouts (M16)

- `flow.toml` `[limits]` (`LimitsConfig`, `FlowConfig.limits`): `budget`, `input_budget`, `cost_budget`, `wall_budget`, `timeout`, `concurrency`, `reserve` (a count or `"mean"`) and `count_cache`, handed to `RunOptions` by the provider path (and so by `flow run --config`). `ProviderConfig.call_timeout`, allowed for all three provider kinds, and `opts.x.timeout` limit one `agent()` call: on expiry the worker turn is stopped and the call fails with kind `timeout` (transient); a bad `opts.x.timeout` raises before anything is published. `tests/unit/test_flowlimits_config.py`, `tests/integration/test_flowlimits_hosted.py`, `tests/integration/test_calltimeout.py`.

### Added — live-stop overshoot bound (M16)

- The README's "Limits" paragraph states how far a live stop can overshoot, per provider: one model request for Claude with `usage_per_message = true`, one turn for Claude without it, ACP, fleet and remote, nothing beyond the cancel latency for `wall_budget`.

### Added — hard budget cap (M16)

- `RunOptions.reserve` (default `None`: the mean output tokens of the run's finished live calls, else 0; `reserve=0` turns reservations off): with `budget_total` set, `admit` reserves it per live call and refuses a call once spent plus the other calls' reservations reaches the budget, so parallel calls cannot overshoot. A sequential script is unaffected, since admission counts only other in-flight calls' reservations (`tests/unit/test_reservemean_default.py`). `engine.usage_reporter()` gives a dispatcher the hook through which a running call reports its cumulative usage (the Scheduler binds it around `create_task`, like the dispatch report); `TurnTee(on_usage=)` feeds it from usage reports, counting request-scoped readings until a turn report covers them, and `ProviderDispatcher` reports through it. When a counter, live usage included, passes its limit, or the wall budget runs out, the Scheduler stops every call in flight: each is journaled as an error of kind `budget` with the output it had used, and its `agent()` throws like a refused call. A `budget` record is not replayed on resume, so the call runs live. `tests/unit/test_livestop_reserve.py`, `tests/unit/test_livestop_engine.py`, `tests/integration/test_livestop_hosted.py`.

### Added — budget counters (M16)

- `RunOptions.input_budget`, `cost_budget`, `count_cache` (default true: cache reads count as input) and `wall_budget` (seconds; unlike `timeout` it kills nothing: later steps stop in-flight calls and refuse new ones) beside `budget_total`. `Budget` keeps named counters (`COUNTERS`: output, input, cost, wall) and `refusal()` names the first exhausted one; the output-token message is unchanged. `AgentResult.cost_usd` and a `cache_read_tokens` usage key feed them. `engine/usage.read_usage` reads a turn report properly (Claude's `turnTotals`, cache reads apart from input, `costUsd` or ACP's USD `acpUsage.cost`), and `TurnTee` uses it: a request-scoped report (`ahp_protocol.ext.usage`) is forwarded but not summed. None of the new options are journaled (a resume uses the resuming run's values), and a cached replay adds only its output tokens (known limit). `tests/unit/test_budgetctr.py`, `tests/unit/test_budgetctr_usage.py`.

### Added — error kinds (M16)

- `DispatchError(kind, transient, message)` and `ErrorKind`/`ERROR_KINDS`; `FlowAgentError` and `RemoteAgentError` subclass it (default kind `failed`). `engine/errorkinds.classify` maps a failed turn's errorType to `(kind, transient)`. An error agent record in the journal carries `kind` (ok and null records and pre-M16 records are unchanged; old readers ignore it). `tests/unit/test_errkind_table.py`, `tests/unit/test_errkind_journal.py`. Every dispatcher raises a `DispatchError`: `ProviderDispatcher` classifies a failed worker turn from the `TurnTee`, which keeps the turn's `error_type` and `resumable`, and a provider that fails to load is `unavailable`; `RemoteWorkerChats` and the fleet dispatcher carry the kind of the error they store; `ClientDispatcher` classifies a remote `TurnFailed`, an idle timeout, an `approval_timeout` and a host it cannot dial; a lost fleet gateway is `unavailable` (transient). `tests/limits_fakes.py`, `tests/integration/test_errkind_dispatch.py`.

### Added — approve() detail (M15)

- `approve(summary, {x: {detail: true}})` (Python: `x={'detail': True}`) resolves to `{approved, reason, answeredBy}`; a plain `approve()` still returns a bool and its gate key and journal record are unchanged. `ConfirmOutcome` gains `reason`, and `MainChatGates.approve_outcome` fills it from a denial's `reasonMessage`. Conformance script `approve_detail`; `tests/unit/test_approvedetail.py`, `tests/integration/test_approvedetail_hosted.py`.

### Documentation (M15)

- Plan status and the M15 result (the proving tests and the known limits); `test_format_doc_m15_result` checks that every test path it names exists. README, `docs/format.md` and AGENTS.md document `opts.x.detail`.

### Added — Commit and Discard reasons (M15)

- A worktree changeset has a Commit operation (`COMMIT_OPERATION`): it commits the agent's changes on a new branch and removes the worktree, or with `params.apply` commits just those paths on the working tree. `params.message` sets the message (default: the call's label, else the prompt's first line up to 72 characters, else `flow: run <runId> step <ordinal>`, masked). A rename or delete committed with `params.apply` is committed whole (`--no-renames`), and the user's own staged changes stay out of the commit. The `Flow-Principal:` value has CR, LF and control characters removed. Never pushes. `[changesets]` in flow.toml sets `branch` (default `flow/{runId}-{ordinal}`) and `trailer` (a `Flow-Principal:` line).
- Discard takes an optional `params.reason` (also on a changeset that survived a restart): it is masked, logged, shown in the changeset's description, posted as a notification turn on the worker chat and queued (`WorktreeChangesets.take_notes`) as a `[discarded: ...]` line before the named chat's next prompt.

### Added — approval rules and flow policy (M15)

- `[policy]` (the `ahp-host` `ToolPolicy` table) and `[[approvals.rules]]` (`tool`, `read_only`, `provider`, `phase`, `persons`, `action`) in flow.toml answer an in-process worker's tool confirmations (`approvals.Approver`, wired through `TurnTee(approver=)` and `ProviderDispatcher(principal=)`). Security decision: the policy is checked first and always wins; a rule can never allow what the policy denies or asks, or a call the inner provider's policy asked about. Remote relays are always prompted.
- Security decision: the flow `[policy]` is also handed to an in-process provider whose factory takes a named `policy` keyword (`ahp_host_claude:from_config`, `ahp_host_acp:from_config`), folded into the provider table's own `policy` as a check (a deny from either wins), so an approve-all that stops a worker asking does not switch it off. A provider configured by a file path is given it too and combines it with its file's `[policy]` (`from_config`). Fleet and remote workers never get it (documented).
- Security decision: a `read_only` rule ignores a hint the agent supplied itself (ACP's `kind`, `read_only_from_agent`) unless it sets `trust_agent_hints = true`. A call filed as a read or write whose path cannot be read (an ACP read with only `locations`, now read too) is judged as one with no path, which asks when there are path rules.

### Added — remote approvals (M15)

- A remote call's approvals and questions are relayed to its worker chat (`RemoteOut.confirm` and `ask`, with `RemoteConfirmation`, `RemoteDecision`, `RemoteQuestion` and `RemoteAnswer`): the answer, a denial's reason and suggestion included, goes back to the remote session. An open request pauses `idle_timeout` (a late answer still lands); a remote turn that goes silent still times out. A remote provider's optional `approval_timeout` bounds a relayed request: an unanswered one fails the call, naming the provider and the setting, and stops the remote turn. The relayed copies are masked. A bare dispatcher still cannot answer and times out as before.

### Changed — Approvals reaches running workers (M15)

- `FlowSession.config_changed` forwards a new Approvals (`permissionMode`) value to every live worker as a chat overlay, so "approve all for this run" applies at once; the latest change wins, and one worker failing never stops the others. Effort is not fanned out.

### Changed — awaitingInput from inputNeeded (M15)

- A step's `awaitingInput` and its new `waiting` entries (`{kind, chat}`) are read from the session's `inputNeeded`, filtered to the worker chat (`StepDispatcher._watch_loop`, polled every `WAIT_POLL`), so they also cover requests the worker's turn never confirms itself, such as an MCP server's authentication. `TurnTee.on_waiting` remains the fallback when the publisher cannot show the session state.

### Documentation (M14)

- Plan status and the M14 result (the proving tests of the three groups and the known limits); `test_format_doc_m14_result` checks that every test path it names exists.

### Added — origin turn for worker chats, and an embedder's own policy

- `ScopedPublisher.origin_turn(chat=None)` (`ahp_host.provider.base.ResolvesOriginTurn`) passes the host's answer to an inner provider: the client turn a run's worker chat works for, so an embedder's `Policy` that binds a credential per client turn can reach the workers. Per run (each run's main chat has its own turn) and a resumed run resolves to the resuming turn. Foreign chats get `None`.
- `build_host(policy=, session_store=)` and `run_in_process(policy=)` take an embedder's `Policy` (and session store) instead of the hard-coded loopback policy; the defaults are unchanged.

### Documentation (M13)

- README: `--ping-interval`, `--max-size`, a non-loopback bind with a token, a proxy section, typed workflow starts and the `approve(person)` example; `docs/format.md` covers `meta.x.args` and typed starts; AGENTS.md invariants; plan status and the M13 result.

### Added — opts.x.cwd (M14)

- `opts.x.cwd` runs an in-process call in the named folder, which must lie inside the run's working directories. A worktree is cut from that folder, and a named chat keeps the folder of its first call. An unknown `isolation` value logs one line and is ignored.
- Fleet calls pass it as `folder` to `start_session`; remote calls pass it as the session's `workingDirectories` (`engine.remote.folder_uri`). Both need an absolute path or a `file:` URI: a relative one fails the call with a log line (`fleet.fleet_folder`). Fleet and remote log that `isolation: 'worktree'` is not applied. Conformance script `extensions/callcwd`.

### Added — typed workflow calls (M13)

- `meta.x.args` (a JSON Schema literal) is checked at catalog time and published as `_meta["ahp-py/flow"].argsSchema`; a non-object or invalid schema is a catalog warning, and a bad schema never fails discovery. `engine.args_schema_error` and `engine.args_error` are the checks.
- A typed start (`_meta["ahp-py/flow"]` `{workflow, args, runId?}`) wins over the message text. Args are validated against `argsSchema` for typed and text starts; a failure is `errorType` `flow.badArgs` and nothing is dispatched. A free client-chosen `runId` is used; a taken or invalid one is replaced with a fresh id and logged.

### Added — the principal (M13)

- The run's principal (the turn's own; `None` for a queued, steered or host-started turn, never the session creator's) is on `RunEntry` and in the resume state (written only when set, so existing states are unchanged), and reaches custom verbs as `VerbContext.principal`.

### Changed — verb context answers (M13)

- **Breaking for custom verbs:** `VerbContext.ask` now returns `AskOutcome(value, answered_by)`, not the bare value (use `.value`; `None` is still a declined question's `value`), and `confirm` returns `ConfirmOutcome(approved, answered_by)` (truthy as `approved`), so a handler can implement `approve(person)`. `MainChatGates.ask_outcome` and `approve_outcome` carry them; `ask` and `approve` are unchanged.

### Changed

- `python -m ahp_host_flow --max-size` defaults to 16 MiB, matching ahp-client.

### Fixed — serving off loopback and behind a proxy (M13)

- `--bind` off loopback with `--token-file` works: `allow_remote` is now passed to the server, so every non-loopback bind no longer fails.
- The loopback check is ahp-host's `is_loopback` (127.0.0.2 counts); `_is_loopback` is gone.
- The token is accepted as `Authorization: Bearer` as well as `?tkn=`, so a reverse proxy can forward it in a header.
- `--ping-interval` (seconds, default 20, 0 for none) and `--max-size` (bytes, 0 for no limit) reach the server; a negative value exits.
- `_serve` takes `stop=` (the caller owns shutdown, so no signal handlers) and `on_ready=` (called with the bound port).

### Added — the resume-key hook (M12)

- `RunOptions.key_extra` (a callable taking an `AgentCall`) and `key_mode` (its name in the journal): the hook's JSON value joins each `agent()` call's key as an `extra` field, so a cached call replays only for the same value. With no hook every key is byte-identical to before (`call_key(call, extra=...)`; an extra of `None` still adds `"extra": null`). `key_mode_name()` is `default`, the given `key_mode`, or the hook's `module:qualname`; the options reject a mode without a hook and `default` with one.
- The key is taken at issue time, before dispatch and before the ordinal, so a hook that raises or returns non-JSON makes that `agent()` throw `resume key hook failed for agent() #<n>: ...` and takes no ordinal. `Scheduler.admit(call, key=None)`, `Replay.lookup` and `Replay.reattach` take the key.
- The journal header records `options.keyMode` (`RunHeader.key_mode`; a journal without it reads as `default`). A resume whose mode differs from the old run's logs one line and replays no `agent()` call (gate and verb replays still apply).
- `library.run(key_extra=fn)` sets the hook; `FlowRun.agent` turns a failing hook into a failed future.
- `flow.toml` gains `[resume] key` (`ResumeConfig`): `"default"` (the old keys), `"model"` (each call's key gains `{provider, model}`) or `'module:function'` (called with the `AgentCall` and that route; its value is the extra). A bad value is a config error.
- `routing.resolved_route(config, call, run_model)` is the route from the config alone, known before dispatch: the pinned or routed provider, and the model as `opts.model` (a `models` alias expands, an unknown one passes through), else the run's model when the provider lists it, else None. `loading.resume_key_hook` builds the hook and its journal mode; `FlowProvider` sets it on each run, and a continued run uses the model of the run it continues. A path that cannot be imported fails the turn (`resume.key: cannot import ...`).
- README sections `Custom verbs` and `Resume keys`, the expanded `Custom verbs` and new `[resume] keys` parts of `docs/format.md`, plan status and M12 result, and the AGENTS.md invariants.

### Added — custom verbs in the sandbox (M12)

- A new `verb` request {name, args} -> {value} on the wire, with `VERB_ERROR` (-32008) for a failed handler; `run` takes `verbs?: [str]`, and both runners define one global per name after the built-ins (so `ask`, `approve` and `canvas` may be replaced), children included. The host takes the verb ordinal when the line arrives and re-checks the name: an undeclared name or a malformed request gets `INVALID_PARAMS`.
- `Sandbox.run` and `run_script` take `verb_host=`; `RunState` carries a `VerbRunner`, which the library API builds too. Python workflows also get `ahp_host_flow.verbs.verb(name, *args)`; `ask()`, `approve()` and `canvas()` from that module say so when the run replaced them.
- Conformance script `extensions/verbs` (JavaScript and Python twins) and a `Custom verbs` section in `docs/format.md`.

### Added — custom verb runner (M12)

- `engine.VerbRunner` runs a run's custom verbs: its own ordinal counter, call ids stable across a resume, an `open`/`done`/`error` journal record per call, masked arguments, results and errors, abort that cancels a running handler (leaving only the `open` record, so a resume calls it again), and replay of finished calls without calling the handler. Verbs take no agent cap, budget or concurrency slot. A handler gets a `VerbCall` with a `VerbContext` (`ask` and `confirm` raise `GateUnavailableError` when no client can answer); a `VerbHost` supplies the context and shows progress.
- `RunOptions.verbs` maps verb names to handlers. Names match `[A-Za-z][A-Za-z0-9_]*` and may not be one of `RESERVED_VERBS`, a JavaScript or Python reserved word, a JavaScript standard global (`Object`, `JSON`, `console`, ...), a name the sandbox keeps absent (`require`, `process`, `fetch`, ...) or a Python builtin; `ask`, `approve` and `canvas` (`REPLACEABLE_VERBS`) may be replaced. `verb_name_error` explains a refusal.

### Added — custom verbs (M12)

- The journal gains `verb` records (`VerbRecord`: ordinal, key, name, call id, `open`/`done`/`error`, masked value or error); a finished record wins over an open one on load, `LoadedJournal.verbs` and `open_verbs` expose them, and `JOURNAL_VERSION` stays 1. `verb_key` (sha256 of the canonical JSON of name and args) and `verb_call_id` (`verb-<key[:16]>-<occurrence>`, stable across a resume) name a call.
- `VerbReplay` serves finished verb records by call id and key, once each, in a prefix resume and with `continue_run` alike, and never touches the `agent()` replay; `JournalRun.verb_replay` is set whenever a run resumes.

- `run(verbs={name: handler})` and `FlowRun.verb(name, *args)` call custom verbs from the library API with no model; a bad name is a `ValueError` (reserved or unknown), a handler error a `VerbFailedError`, and with no host a handler's `ask`/`confirm` fail like gates do.
- `FlowProvider` runs `[verbs]` handlers on a hosted run: `MainChatVerbs` shows each call as a tool call on the main chat (`verb-<ordinal>`, `verb-r<k>-<ordinal>` in a continued run) with `verbStarted`/`verbFinished` descriptors, masked arguments and results, and verbs replayed from the journal are not published again. A replaced `approve()` raises no confirmation.
- `flow.toml` gains a `[verbs]` table (`name = "module:function"`). A reserved or malformed name is a config error; `loading.lazy_verbs` builds a `LazyVerb` per entry, which imports its handler on the first call only and caches a failed import (`import_object` is shared with provider loading, whose messages are unchanged).
- A hosted verb's `context.ask(question, options)` is an input request on the main chat and `context.confirm(summary, options)` a tool confirmation (`approve`), both through a `MainChatGates` of their own (ids `verb-<ordinal>-<k>` and `verb-<ordinal>-<k>-<attempt>`, distinct from the verb's call and from `gate-...`); prompts are masked, the answer reaches the handler as typed, `ask` gives None when declined, bad options raise `ValueError` as for `ask()`/`approve()`. They are not journaled: a handler finds a request it already made by `call.call_id`, which is stable across a resume.
- Verbs replay and re-call across a restart (a `FileSessionStore` drain or crash, resumed by itself or by `chat/turnResume`): a finished verb is served from the journal without calling its handler, a cut-off one is called again with the same call id and a `resume: <name>() #<n> was cut off...` notification, and the continued run's calls are `verb-r<k>-<ordinal>` with the cut-off `verb-<ordinal>` cancelled. `test_customverb_restart` covers it in JS and Python; no source change was needed.
- README sections `Custom verbs` and `Resume keys`, the expanded `Custom verbs` and new `[resume] keys` parts of `docs/format.md`, plan status and M12 result, and the AGENTS.md invariants.

### Added — live tests and a sample live flow.toml (M11)

- `test_triage_corpus_live` and `test_review_routed_to_glm_live` (a Review phase routed to a `glm` provider; skipped without one) beside the fan-out live test, all under `AHP_FLOW_LIVE_CONFIG`; `run_corpus` takes a script and args.
- The README's "Tests against real models" gives a sample live `flow.toml` using both `from_config` factories; `test_readme_live_sample_parses` keeps it valid.
- The live tests give the flow provider `roots=` covering the test's working folder (an inner `from_config` provider refuses a folder outside its roots), and the README says plainly that inner providers reach only working directories inside the flow host's roots, so `python -m ahp_host_flow` needs `--root` covering the projects.

### Added — delegation origin on fleet calls (M11)

- A fleet call's node session is created with a delegation `origin` (`{kind: "ahp-py/delegation", session, chat, toolCallId}`) naming the run session, the call's worker chat and its `agent` tool call, sent as `start_session`'s `originChat` and `originToolCall`; node listings carry it, so a client can nest the session under its call.

### Added — `workflow()` reaches client workflows and source-qualified names (M11)

- `workflow('host:child')` (also `client:`, `workspace:`, `user:`) reaches one source only; an unknown source throws `unknown workflow source 'x' in 'x:child': use one of client, workspace, user, host`. A bare name tries client, workspace, user, host in that order, as for a top-level run.
- The engine takes client workflows as data: `RunOptions.client_workflows` (`ClientWorkflow`, `.js` only) and labeled `WorkflowDir` entries in `workflow_dirs`; `Registry` gained `client=`, `find_client` and `_split`. `config.SOURCES` is now `engine.WORKFLOW_SOURCES`.

### Added — kept worktree changesets survive a restart (M11)

- A kept worktree is stored in the session's resume state and republished as a new changeset (Apply and Discard working) after a host restart; one whose directory is gone is dropped with a log line. `FlowProvider` implements ahp-host's `ResumesOnRestore` for sessions holding kept worktrees.
- `python -m ahp_host_flow` now stores sessions under `state_dir` and calls `host.restore()` before serving; `--no-store` keeps the old in-memory behaviour. `build_host` takes `store=`.

### Changed — worktree operations declared by the provider (M11)

- `FlowProvider` implements ahp-host's `ProvidesOperations` (`changeset_operations`) and declares Apply and Discard itself, so a kept worktree's changeset is actionable under ahp-node as well as in `python -m ahp_host_flow`, `flow run` and any embedder's `Host`. The operation ids are unchanged.

### Removed — `register_worktree_operations` (M11)

- `ahp_host_flow.worktree.register_worktree_operations` is gone; nothing needs to register the operations on a host any more.

### Added — watched workflow dirs (M11)

- A flow session watches its local workflow dirs (workspace `.claude/workflows`, user, host) and re-publishes the customizations when a `*.js` or `*.py` is added, edited or deleted, with no message sent. `[workflows] watch_interval` in flow.toml sets the scan interval in seconds (default `2.0`; `0` turns watching off). A watch-triggered refresh never reads a client.

### Added — subagent preamble (M11)

- A line of context goes before the prompt an in-process, fleet or remote provider's inner agent is sent (`engine/preamble.py`: `DEFAULT_PREAMBLE`, `preamble_text`, `with_preamble`). It is on by default; `preamble = false` in a provider's flow.toml table sends the bare prompt, and a string replaces the text. The default text tells the agent its final message is the step's return value. Worker chats, the main chat's `agent` tool call and journal keys keep the bare prompt. In a named chat (`opts.x.chat`) only the first message carries it, since the inner session already has it. The test fakes strip it through `tests/preamble.py`.

### Added — `from_config` loading (M11)

- The loader gives an inner provider's factory `roots` and `state_dir` when it has a parameter of that name (not a bare `**kwargs`) and the table does not set it: the host's roots plus `<state_dir>/runs` (named `flow-runs`, `flow-runs-2`, ... among named roots), and `<state_dir>/providers/<name>`. `FlowProvider(roots=)`, the `flow` node agent (`node.roots`), `flow run --config` (the working folder) and `python -m ahp_host_flow --root PATH` (repeatable) supply the host's roots.
- `[claude]` and `[acp]` extras install `ahp-host-claude` and `ahp-host-acp`, so a flow.toml can name `ahp_host_claude:from_config` and `ahp_host_acp:from_config` directly. README and plan §5 use them instead of wrapper factories.

### Added — extensions (M10)

- `ask()`, `approve()` and `canvas()` verbs in both the JS and the Python runner, with identical argument errors. They reach the host as a `gate` request (`{kind, question, options}` -> `{value}`) and a `canvas` notification (`{url, title}`); `protocol.GATE_ERROR` (-32007) is the error for a gate no client can answer, whose message the verb throws. Gates take their ordinal from a counter separate from `agent()` ordinals, assigned when the request line arrives and shared with `workflow()` children. The engine (`GateRunner`, `engine/gates.py`) re-validates an `ask()` answer against `choices`/`schema`, masks it once, and returns `null`/`false` for a gate aborted mid-wait. Without a `Gates` implementation `ask()`/`approve()` fail clearly and `canvas()` is ignored with a log line.
- Gate journal records: every `ask()`/`approve()` writes a `type: gate` line (ordinal from the gate counter, key = sha256 of kind, question and options, status `open` or `answered`, masked answer) before asking and after the answer. On resume (prefix or `continue_run`) an answered gate whose question and options are unchanged replays its answer by key without asking, and a gate still open is asked again (logged); gates never end the `agent()` cache. `JOURNAL_VERSION` stays 1 and older readers ignore the new record type.
- Gates on the run's main chat (`gates.py`, `MainChatGates`): `ask()` is an input request with a select, text, number or boolean form built from `choices` or a flat `schema` (any other schema is a JSON text answer), asked up to 3 times in all on an invalid answer (`ASK_ATTEMPTS`), then `null` with a log line; `approve()` is a tool confirmation with an edits preview of its `diff`; `canvas()` goes through `canvas_set` (experimental in AHP 1.0.0) and stays on the main chat after the run. Prompts and answers are masked, a schema property's title shown with a question is masked like the rest of it (option ids stay as typed, since answers must match them), an open request is withdrawn when the run is aborted (on a client's cancel the host's own turn cancellation already clears `inputNeeded` and cancels the approve call, so the gates' withdrawal frames are dropped as no-ops there; `test_flowext_gateform_abort_withdraws_*` prove the gates send them), and `flow run --config` fails clearly at a gate ("the workflow's ask() gate needs an answer") because no client is connected. The Python twins of the host gate tests run without Node.
- An open gate cut off by a host restart is withdrawn with a notice and asked again on the resumed turn (as a new request, its tool call under a `gate-r<k>-` id); answered gates replay from the journal without asking.
- `opts.x.provider` pins one `agent()` call to a configured provider (wins over routing rules and the default; a non-object `x` or a non-string/empty provider is ignored); an unknown name fails that call (`null` plus a log line naming the configured providers).
- `opts.x.chat` names a worker chat whose inner session is reused across calls (follow-up turns in one chat; calls to one name are serialized; the chat keeps its first call's config, so a follow-up asking for another `effort` or approval mode runs with the first and logs a line saying so, while `model` goes with each message; closed when the run ends; in-process providers only, refused for fleet/remote and with `isolation: 'worktree'`; on resume the chat and session are recreated and the inner agent forgets earlier turns unless its provider resumes sessions).
- `opts.x.attach` hands an `agent()` call files and prior results as message attachments: `{kind: 'file', path, label?}` becomes a resource attachment (`uri`, `label`, guessed `contentType`) and `{kind: 'result', value, label?}` an embedded JSON resource; the prompt text is unchanged (nothing inlined). In-process providers only; a bad entry fails the call (`null` plus a log line).
- `meta.x.schedule` (a cron string or `{expression, timeZone}`, `UTC` by default) is offered as `_meta['ahp-py/flow'].schedule` on the workflow's customization; an invalid one (checked as ahp-host checks a saved definition) is left out, listed with `warnings` and logged, and the workflow is still listed. A client applies it with `ahp_protocol.ext.flow.with_offered_schedule`; the host never creates the automation itself.
- `shim/flow-shim.js` (paste after meta; keeps the real gates under ahp-host-flow, falls back to agent() or FLOW_SHIM defaults under Claude Code) and the dual-target conformance script `conformance/shim/dual_target.js`, checked under a minimal Claude-Code-like harness and through the provider; Python workflows are ahp-py-only, so there is no Python shim.
- The shim ships with the package as `ahp_host_flow/shim/flow-shim.js` (`ahp_host_flow.shim.source()`, and `flow shim` prints it), byte-identical to the repository's `shim/flow-shim.js`.
- Docs: `docs/format.md` has an Extensions (ahp-py only) section, the README an Extensions section, `AGENTS.md` the M10 invariants, and `docs/plan.md` §6 as built, the status line, the M10 result and the list of what is open after M10.

### Security

- Gate options are re-checked by the host (`engine/gates.options_error`, in `GateRunner.issue`): a script could make the JS runner send options its own checks never saw (a `toJSON` on `choices` or `diff`, a replaced `JSON.stringify`), and the host passed them to the main chat's form unchecked. Unknown keys, malformed `choices`/`schema`/`diff`, and `choices` with `schema` are now refused before a gate ordinal is taken; the verb throws the host's reason. An adversarial audit of the gate verbs (`test_flowext_sandbox_escape`) found no realm escape: their values, promises, errors and prototype chains stay in the script realm, answers cross as JSON only, and a JS child's verbs are its own.
- Attached file paths (`opts.x.attach`) are resolved (symlinks followed) and must be regular files inside the run's working directories; anything else fails the call before a worker chat opens.
- `[workflows] python_sources` can never include `client`: a client cannot supply a `.py` workflow, and the config is refused.
- A client-published workflow listing is trusted for names only as plain file names: an entry with a path separator or `..` (`../x.js`) is skipped, so the read URI never leaves the plugin's `workflows/`. The 1 MiB cap bounds what is kept, not what the client sends (the plugin read API returns the whole file).
- `.py` workflows are arbitrary code on the host, so they load by default only from the host and user sources: `[workflows] python_sources` in flow.toml (default `["user", "host"]`) must include `"workspace"` for a project's `.claude/workflows/*.py`, and client-published plugins never supply one.
- Credential masking before publishing (plan §4.9): a secret printed or returned by an inner agent is masked in the worker chat's text, reasoning, tool calls and results, structured calls (the `StructuredOutput` input and accepted result), approval and input prompts (`ToolConfirmation`, `InputRequest`), step results, `log()` lines, run errors, the `agent()` return and the journal (`[redact]` in `flow.toml`). Values under secret-named keys (`password`, `token`, `api_key`...) are masked at any depth. The inner agent's own view (prompts sent, replies, tool results and answers returned to it) is untouched. The run's own `canvas()` title and URL are masked before `canvas_set`. Known gaps: terminals and background work opened through `ScopedPublisher`, a secret split across a tool-call boundary mid-stream, and the best-effort builtin list (no `key=value` values under 8 characters, URL userinfo or `sk-` keys); the first wait for the after-publishing layer (§4.9, M9).
- `ScopedPublisher` contains an inner session: a `chat=` it passes is honoured only for its worker chat or a tool chat it opened itself. A foreign chat (the run's main chat, another worker) is never reached: config changes, external turns and changesets naming one are dropped, and canvases, terminals, background work and tool chats are redirected to the worker chat. `dropped` is a bounded deque (`dropped_counts` keeps totals by kind), so progress spam cannot grow it.

### Fixed

- A config overlay that reaches a worker chat before its inner session is registered is applied once it is, instead of waiting for the next overlay.
- Customizations are re-published when a workflow source directory changes between runs (re-scanned at each run start and on describe; no file watching).
- Workflow discovery skips symlinks and non-regular files.
- A `CancelledError` raised by a `.py` workflow's own code (it awaited a task it had cancelled) no longer hangs the run or cancels the parent: it is a script error, "the script was cancelled", for the run and for an in-process child. Cancelling the run itself (the host killing it) still cancels it.
- The Python runner maps `Infinity`, `-Infinity` and `NaN` to `null` wherever a value crosses to the host (the return value, `agent()` opts, `workflow()` args, a child's value), as `JSON.stringify` does, instead of failing the run (`return {'left': budget.remaining()}` with no budget set); `log()` and `phase()` print them as JavaScript does.
- The Python runner's `parallel()`/`pipeline()` argument errors read "needs an array of ..." like the JS runner, as the docs claim.
- `Sandbox.run` checks the script's language before opening the journal, so a refused run leaves no journal behind.
- `agent()` no longer hangs when the host cancels the worker turn before it starts: the call returns `null` (skipped) and its inner session is cancelled and closed.
- A failure opening the worker chat, creating the inner session or running the turn now completes the main chat's `agent` tool call as failed instead of leaving it `running`.
- `flow run --config` fails at the first confirmation or input an inner session asks for, naming the call and suggesting `approval_mode`, instead of hanging; it is never auto-approved.
- Inner providers are now really loaded on first use. A provider that fails to load fails only the calls routed to it (`null` plus a log line) and is left out of the model list, instead of stopping startup.
- `flow run --config` rejects `--budget 0` and `--timeout 0` like any other engine flag.
- `python -m ahp_host_flow` refuses a non-loopback `--bind` without `--token-file`.

### Changed

- `agent()` ordinals and the current phase are assigned by the host (`Scheduler.issue`) when the request line arrives, not in the sandbox, so every runner of a run shares one counter and one phase; `phase()` only notifies. The `agent` request no longer carries `ordinal`, and its `phase` is the call's own override or null. A refused call (cap or budget) takes no ordinal.
- The Python runner needs `ahp-host-flow` installed in its interpreter (it runs with `python -I`, which ignores `PYTHONPATH`); an editable install counts.
- `import ahp_host_flow` and `import ahp_host_flow.sandbox` are lazy (PEP 562): the public names load on first use, so the Python runner starts without importing `ahp_host` or third-party packages.

### Added — redaction after publishing (M9)

- Journal: `redact_agent_record(state_dir, run_id, ordinal, reason=, redacted_at=)` rewrites a finished `agent()` record in place (value and error become `[redacted]`, atomic replace, torn tail dropped). Agent records carry an optional `redacted` marker (`{reason, redactedAt}`); `JOURNAL_VERSION` stays 1 because older readers ignore the key. A run resumed from a redacted journal replays `[redacted]` and keeps the marker.
- `ahp_host_flow.redaction`: `find_step` (where a run's call is shown on this host), `redact_step` (journal first, then the worker chat's parts and the `agent` tool call through `Host.redact`; refuses a live run; lists resumed descendants), a request spool (`queue_request`, `process_requests`, `result_path`) and a poller (`start_poller`) for a running server. The prompt, the final value and the inner agent's own context are not redacted. `FlowProvider.live_run_ids()` names the runs live now.
- `flow redact <runId> <ordinal> [--reason]` with `--state-dir DIR` (journal only, no host; never on a run a `flow run` is still writing) or `--config flow.toml` (queues a request under `<state_dir>/redact` and waits `--wait` seconds, default 10, for the host's answer). Exit codes: 0 done, 1 refused or failed, 3 no running host picked the request up yet (it stays queued and is applied when a host next starts). `python -m ahp_host_flow` starts the request poller after the websocket server is up and cancels it on the way out; file-system access to the state dir is the authorization, as for journals.
- Review fixes: `redact_step` requires a stated `actor` (the request spool records `flow redact (local operator <user>)`, or the `actor` a request names), so the audit's "who" is never null. A journal's writer holds `journal.lock` while it is open and `redact_agent_record` raises `JournalBusyError` instead of rewriting under a live writer, in this process or another, which also guards `--state-dir` and the direct API (a journal from before the lock has none to find). A redaction that fails part way raises `RedactionError` listing what was already redacted (`.done`, also in the spool result and printed by `flow redact`); redacting again finishes it. README states plainly that the journal header's script source and `args`, `workflow` records and the main chat's message holding the script text are not redacted. The end-to-end test now checks the stored session of the worker and main chat and, after two restarts, a `chat/turnResume` of the cut-off run replaying `[redacted]`.
- Documented: README "Redacting after publishing", AGENTS, and plan §4.9, §8 (M9 result) and §10. **The agent's own context is not redacted**: the inner session's conversation and provider state keep the original; only the shared view and the journal change.

### Added

- Steering interactive worker chats (plan §4.5): with `interactive = true` a provider's worker chats open `full`, and a steering message on a running one is forwarded to the inner session if it takes steering mid-turn, else rejected with a reason; other worker chats stay read-only.
- Per-child changesets: a worktree an `agent()` call kept (`isolation: 'worktree'` with changes) is published as a changeset on its worker chat, with Apply (to the working tree) and Discard operations (`register_worktree_operations`, called by `flow serve` and `flow run`; an embedder registers them on its own host). The worktree stays until the changeset is resolved. Under ahp-node's `flow` agent, which cannot register operations, the changeset has none. Known gap: the changeset's files are the worktree's, verbatim and unmasked (masking would corrupt the diff).
- Worktree helpers for per-child changesets: `worktree_changes` (a kept worktree's file changes at the paths they land on), `worktree_patch`, `apply_to_repo` and `discard_worktree`.
- Automations run workflows unattended: a saved automation whose message is `/<workflow> <json args>` starts a fresh flow session through ahp-host's automation machinery (manual or cron) and its run is an ordinary flow run (journal, typed progress); a client workflow the template names is captured by the host at save time, so the run never reads the client. A workflow's own default schedule (`meta.x.schedule`) is offered on its customization for a client to apply (see the extensions above).
- `client` workflow source in `flow.toml` (`[workflows] sources`), the highest precedence (`client`, `workspace`, `user`, `host`) and off by default: the default is `["workspace", "user", "host"]`, so a shared host runs a client-published workflow only when the operator opts in.
- The acceptance corpus (plan §3): four real-world-shaped scripts under `conformance/corpus` (`build_to_spec`, `fanout`, `triage`, `commit_prep`), each run unmodified through the provider on a scripted fake (`tests/corpus_fakes.py`) with its structure asserted; `fanout.js` is rewritten with schemas, and its opt-in live test stays behind `AHP_FLOW_LIVE_CONFIG`.
- Client-published workflows in sessions (opt-in, `[workflows] sources` with `client`): listed beside the other sources, run by `/name` or `/client:name` from the text the client served (the journal snapshots it, so resume never needs the client), and re-published live when a client republishes its plugin (re-read in a task, never inline in the client's notification).
- Catalog reads client-published workflows (`workflows/*.js` in a plugin a client publishes) through a `PluginReader`, lists them first in their own `ahp-host-flow.client.<plugin>` container with `shadowedBy` markers, and never reads a client's `.py` (bounded to 200 files of 1 MiB per plugin).
- Docs for M8: README (the `client` source under "Where workflows come from", "Operations": automations, worktree changesets, steering), AGENTS.md (client `.py` never read, no client reads inside `active_clients_changed` or `describe`, the provider's own container for client workflows, worker chat interactivity, the operation ids, the corpus scripts) and `docs/plan.md` (status, §4.3-§4.5, the M8 result note); `docs/format.md` reserved `meta.x.schedule`, now documented under its Extensions section.
- A kept worktree whose changes are empty once read (a commit that leaves the tree as it was, a mode-only change) is kept, not removed, since it may hold a commit: the log line says "but no reviewable changes; remove with `git worktree remove --force <path>`", and no changeset is published.
- `worktree_changes` compares like with like: both sides are read as git stores them (the base blob and the staged blob), so a binary file is byte-exact and a CRLF text file shows only the lines that changed, whatever `core.autocrlf` is. A binary file is not flagged, since `FileChange` has no such field.
- Fleet dispatch (plan §2, §8 M7) with thin worker chats: a provider with `via = "fleet"` runs each `agent()` call as a session on a gateway node through the gateway's fleet tools (`start_session`, `wait_for_sessions`, `read_session`, `stop_session`), called from the run's main turn with no model in between. The worker chat shows the status, a link to the node session, the result and its usage; the node session URI is the journal start record's dispatch handle. The call passes `opts.model` through `models`, else the run's own model when the provider's `models` names it or is empty. Skip and abort stop the node session; the host stopping does not (`FleetDispatcher(aborted=)`), so a resumed run can reattach. `RoutingDispatcher` picks the dispatcher by provider kind; `StepDispatcher` is the shared base. A call fails clearly when no gateway offers the tools, and a continued run waits for the gateway to rejoin (`FlowProvider(fleet_client_wait=...)`).
- Fleet tool calls are watched: when the gateway that offered the tools leaves, or no answer comes within `reply_timeout` (flow.toml, default 900 s; a `wait_for_sessions` slice adds 60 s), the call is retried once on the rejoined gateway (within `fleet_client_wait`), else it fails, `agent()` returns `null` and a log line says why. `start_session` is never retried.
- A fleet call whose approval mode the gateway refuses fails with a log line naming the mode, the provider and the setting to change (`approval_mode` in flow.toml, the run's Approvals, or the gateway's `child_config`), instead of the bare tool error.
- A continued run reattaches a fleet call cut off by a restart to its still-running node session (`wait_for_sessions`/`read_session` on the recorded session) instead of dispatching it again, unless the session is gone, in which case it is started anew with a log line (plan §4.8). This rides `resume_turn`: after a drain-restart by itself, after a crash on a client's `chat/turnResume`.
- Remote providers (plan §8 M7): `[providers.<name>] url`, `token_file`, `agent`, `idle_timeout` dials another host with ahp-client (`ClientDispatcher` in the engine, `RemoteWorkerChats` for the thin worker chat that shows the remote session and the remote turn's text once it completes, recorded as the journal start record's dispatch handle). A remote turn that goes quiet for `idle_timeout` seconds (default 600; an approval or question there cannot be answered from the run) is stopped and the call fails. A remote call cut off by a restart is not reattached: the remote turn it left is stopped, with a log line, and the call runs again. `FlowProvider(remote_dialer=...)` lets tests dial an in-memory host.
- The resume log line for a cut-off call that recorded a session no longer claims every one is reattached: it names the session and leaves the outcome to the dispatcher, which logs what it did (reattached, gone and dispatched again, or a remote turn stopped).
- The `flow` agent type for ahp-node (`[[agents]] type = "flow"; config = ".../flow.toml"`), registered in the `ahp_host.agents` entry points; runs persist in the node's state directory unless flow.toml sets `state_dir`.
- Fleet and remote providers in flow.toml: `[providers.<name>] via = "fleet"; node; agent` (a call runs on a gateway node) and `url; token_file; agent` (dial another host directly), with `reply_timeout` (fleet) and `idle_timeout` (remote) in seconds; `ProviderConfig.kind`, and `LazyProviders` lists only in-process providers.
- Start records carry the node session (`DispatchHandle.session`, `StartRecord.session`); a continued run hands dispatchers the handle a cut-off call recorded (`reattach_handle()`), so a fleet or remote dispatcher can reattach instead of re-dispatching.
- Tests: a real in-memory gateway (`tests/fleet_hosting.py`; `ahp-gateway` is a test-only `dev` dependency, kept out of `src` by an import-linter contract) covers fleet runs, structured results, `max_running`, skip, abort, a refused approval mode, the run's model, a flow-host drain-restart and crash (reattached, through the real gateway, without touching the store or the links), a mid-call gateway restart (retried) and a gateway restart between runs; fake-gateway tests cover reattach, liveness and the reply deadline; remote tests cover the idle timeout and the cut-off remote turn.
- Docs for M7: README ("Fleet and remote providers", restarts), AGENTS.md (the dispatcher split, `fleet`, `agent`, `engine/remote.py`, the abort-only stop rule, `ahp-gateway` as a test-only dependency) and `docs/plan.md` (status, §2 remote, §5 provider kinds, §4.8, the M7 result note, §10 pointer to `ahp-host` `docs/requests.md` entry 12).
- A run cut off by a host restart is resumed from its journal under the same turn, on `ahp-host`'s graceful-restart model: the host fails the run's main turn with `host.restart` and resumes it through `chat/turnResume` (by itself, once, after a drain-restart; on a client's request after a crash). Finished calls replay from the journal by key, calls cut off are dispatched again with a log line, phases already announced are not announced again, and a run can be resumed again after a second restart; no second `runStarted` (a plain "Run <old> resumed ... as run <new>" line instead). JS and Python runs alike.
- `FlowProvider` is a `ResumableAgentProvider` (resume state `{flow: 1, runs: [...]}`, one entry per live run: main chat, turn id, run id, workflow, model, resume count, phase notices published) and `FlowSession` implements `ResumesTurns`: `resume_turn` on a run's main chat relaunches the run (`continue_run`), re-dispatching in-flight calls under fresh `agent-r<k>-` tool call ids. It declines (fails, not resumable) a worker chat, another turn, or a run whose journal is gone, whose entry is dropped with a log line; a JavaScript run with no Node is kept and failed resumable. The resumed run is in the resume state from the moment it is handed over, and a new turn on the chat forgets a run left resumable. `ProviderDispatcher(call_id_prefix=)` sets the prefix (default `agent`, ids unchanged).
- `RunOptions.continue_run` continues a run the host stopped from its own journal snapshot: every finished call replays by key (not only the longest unchanged prefix), and each call cut off by the stop is logged (`... was cut off by a host restart; dispatching it again`) and dispatched again. Journal readers ignore unknown record types (the M10 gate records rely on it).
- Docs for M6: README ("Runs survive a restart": store needed, what continues and what does not, typed progress, resume state, limits), AGENTS.md (resumable provider and `resume_turn`, `continue_run` not `--resume`, unknown journal records ignored, `agent-r<k>` prefix) and `docs/plan.md` (status, §4.8 descriptor decision and later milestones, the M6 result note, §10 pointer to the ahp-host request).
- Docs for M5: README (Python workflows, trust, determinism, the library API), AGENTS.md (the stdlib-only Python runner, lazy package imports, host-assigned ordinals), `docs/format.md` (Python notes per row) and `docs/plan.md` (status and the M5 result note).
- `flow run` accepts `.py` scripts and needs no Node for them; with `--config` the script is served from a temporary host directory and started as `/host:<name>`.
- The provider runs `.py` workflows from the catalog as slash commands, like `.js` ones; Node is needed only for JavaScript. Each run's `RunOptions.python_dirs` holds the allowed sources' workflow directories (for `workspace`, its `.claude/workflows`, not the working directory, and nothing while `[workflows] sources` excludes it), so `workflow()` cannot load an untrusted `.py` file. `RunOptions.python_dirs=None` means a trusted caller (CLI, library); provider paths must always set it.
- The catalog lists `.py` workflows from the allowed sources only, with `meta` read in-process (no Node), marked `_meta["ahp-py/flow"].language = "python"`; a `.js` file wins over a `.py` file of the same name in one directory.
- Library API: `async with ahp_host_flow.run(dispatcher, options) as r:` then `await r.agent(...)`, `r.parallel`, `r.pipeline`, `r.phase`, `r.log`, `r.budget` and `r.workflow`, in-process on the same `Scheduler` and journal with no runner process (`FlowRun`). A journaled library run has no script snapshot (filename `<library>`) and resumes by key.
- Every conformance script has a `.py` twin (and `conformance/workflows/child.py`), checked against the same sidecar by the parametrised conformance test, the resume row included; `workflow.py` also covers a Python parent calling a JS child. Only `determinism.json` carries a `py_result`: Python cannot ban `time` or `random` (plan §4.10).
- `workflow()` across languages: a JS parent can call a Python child and the reverse. A child in the other language runs in a runner of its own on the same scheduler, sharing the agent counter, phase, budget, caps and abort, with only JSON crossing; one level of nesting holds in both directions, the journal snapshots the child, and a timeout or cancel kills it. Protocol: `run` takes `child` and `spent`, the `workflow` request carries `args`, and its result is `{source, filename, spent}` (run it here) or `{value, spent}` (the host ran it).
- `workflow(name)` resolves to `<name>.js` or `<name>.py`: the first directory with either wins, and `.js` wins a tie within one. `RunOptions.python_dirs` limits where `.py` workflows may load from, by name or `{scriptPath}`.
- `.py` workflows run like `.js` ones: `Sandbox(language="py")`, and `run_script` picks Node or the Python runner by the script's file type (on resume, by the journal's filename); `extract_meta` reads a `.py` file's `meta` in-process. `run_script`'s `node` may be `None` for Python scripts.
- Python runner `python -I -m ahp_host_flow.sandbox.pyrunner` (plan §4.10): standard library only, the same newline-delimited JSON-RPC as `runner.mjs` (ASCII-only lines on its own copies of stdin and stdout; a script's `print()` goes to stderr). It reads `meta` with `ast.literal_eval` without running the file and runs `async def main(args)` in a fresh namespace whose globals are the verbs, with the JS semantics and error messages. `ahp_host_flow.verbs` gives the same verbs typed for editors and type checkers and raises `OutsideRunnerError` outside a run. An import-linter contract keeps both stdlib-only.
- Docs for M4b's first part: README (typed progress, masking, worktrees, start records, corpus test), AGENTS.md (`worktree`, the shared meta key, the redaction invariant) and `docs/plan.md` (status, `[redact]` in §5, the M4b result note).
- Fan-out corpus script (`conformance/corpus/fanout.js`), run on fakes in the suite and, opt-in, through the configured providers (`AHP_FLOW_LIVE_CONFIG`).
- `agent()` `isolation: 'worktree'`: the inner session runs in a git worktree under `<state_dir>/runs/<runId>/worktrees/<ordinal>`, removed afterwards when unchanged, kept and logged otherwise; outside a git repository the call returns `null` with a log line. An invalid `effort` option logs one line and is ignored.
- Typed progress on the main chat (plan §4.7), built with `ahp_protocol.ext.flow` under `_meta["ahp-py/flow"]`: system notifications `Run <id>` (`runStarted`), `Phase: <title>` (`phaseStarted`), `Phase finished: <title>` (`phaseFinished`) and `Workflow finished` / `Workflow failed: <error>` (`runFinished` ok/error); each `agent` tool call carries `stepStarted` (ordinal, label, phase, worker chat, model, provider), a subagent link and `awaitingInput` while its worker chat has an open confirmation or input request, and `stepFinished` (ok, null, error or skipped, the result, usage) on its result. `log()` stays a plain notification. Stock clients render the same text; `catalog.FLOW_META_KEY` is now imported from the protocol package.
- `ahp_host_flow.worktree`: git worktree helper for `isolation: 'worktree'` (`create_worktree`, `has_changes`, `release_worktree`, `worktree_path` under `<state_dir>/runs/<runId>/worktrees/<ordinal>`); an unchanged worktree is removed, one with uncommitted or committed changes is kept.
- Journal start records: a `started` record (ordinal, key, dispatch handle with provider name and worker chat URI) precedes each live call's agent record; `ProviderDispatcher` reports its handle through `report_dispatch`. Resume logs `resume: agent() #N started on <provider> (<chat>) but never finished; not replayed` for calls in flight when the old run was killed. `JOURNAL_VERSION` stays 1.
- `TurnTee` masks what it forwards to a worker chat when given a `Redactor` (text and reasoning a line at a time, tool input, output and results, notifications, failures, and the published copies of confirmations and input requests) and reports awaiting input through `on_waiting` while a confirmation or input request is open (`awaitingInput` is derived from this, an approximation of `inputNeeded`); `reply` stays raw and nothing handed back to the inner session changes. `MaskingSink` wraps the turn sink handed to ahp-host's `StructuredTurn`, so its `StructuredOutput` call and result are masked while validation runs on the raw value.
- `[redact]` in `flow.toml` (`patterns`, and `builtin = true` by default for AWS keys, GitHub/GitLab/Slack tokens, PEM private keys, bearer tokens and `key=value` secrets); `Redactor`/`StreamMasker` in the engine; journal values and errors are masked through `RunOptions.redact`.
- `docs/plan.md` §8 splits M4 into M4a (this) and M4b and records the M4a result; README documents the provider and flow.toml.
- An opt-in live smoke test (`AHP_FLOW_LIVE_CONFIG=<flow.toml>`) runs a two-call script against the providers it configures.
- `python -m ahp_host_flow --config flow.toml` serves the provider over WebSocket (loopback, port 4323); `flow run --config flow.toml` runs a script through `ProviderDispatcher` on an in-process host.
- `FlowProvider`/`FlowSession`: a run is a session; workflows from workspace, user and host sources are customizations; a run's `log()`/`phase()` are system notifications, its result the final ```json message, its journal under `state_dir`; cancelling the main turn aborts the run; `permissionMode` and `effort` are `chatMutable`, and a worker chat's overlay is forwarded to its inner session; models from every configured provider are advertised with their vendor.
- `ProviderDispatcher`: each `agent()` call routes to a configured provider, opens a worker chat titled by `label` (or the prompt's first line), runs an inner session with a chat-scoped publisher, the model alias resolved and approval mode and effort in its config; `opts.schema` makes it a structured turn; cancelling the worker chat skips the call (null); the main chat shows the call with a subagent link; usage feeds the budget.
- A run starts from `/<workflow> [json args]`, `/workflow <name> [json args]` or a message starting with a fenced ```js script; anything else gets a short help reply.
- Workflow discovery: workspace (`.claude/workflows` in each working directory), user (`~/.claude/workflows`) and host (`[workflows] dirs`) sources, first match wins, `source:name` to choose; published as customization containers whose `prompt` children carry `_meta["ahp-py/flow"]` (kind, phases, source, shadowedBy), with `meta` read by parsing, never by running.
- `ahp_host_flow.bridge`: `ScopedPublisher` (an inner session's publisher scoped to its worker chat; session-wide calls are dropped, config changes land on the worker chat) and `TurnTee`, promoted from the M0 spike.
- Inner providers load lazily from `load = "module:attr"`: called with no arguments, with a `config` table as keyword arguments, or with `config=Path` for a config path.
- `ahp_host_flow.config`: `flow.toml` (state_dir, node, `[providers.<name>]` with `load`, `config`, `models`, `approval_mode`, `effort`; `[routing]` default and first-match rules on model alias, phase and label glob; `[workflows]` dirs and sources); unknown keys are errors.
- `agent()` re-validates a result against `opts.schema` (an object): a mismatch, an invalid schema or a reference outside it returns `null` with a `log()` line (`conformance/agent_schema.js`); `jsonschema` is now a direct dependency.
- `docs/plan.md` §8 records the M3 result (structured turns live in the host and providers; this package uses them from M4).
- `docs/plan.md` §8 records the M2 result.
- `conformance/resume.js`: a run killed with calls in flight resumes with identical results, its completed calls served from the journal and only the rest dispatched; `docs/format.md` pins the resume rules.
- `flow run --state-dir DIR --run-id ID --resume RUN_ID`: journal a run, name it, or resume one (the script path is optional with `--resume`); the run id is printed to stderr as `[run] <id>`.
- `Sandbox.run`/`run_script` write a journal when `RunOptions.state_dir` is set, accept `source=None` to resume from the journal's snapshot, and report the run id through `on_run_start` before the script starts.
- Resume (`engine/resume.py`): `RunOptions.resume_from` serves `agent()` calls from an earlier run's journal by key: the n-th call with a key gets the n-th record with it, re-stamped with the new ordinal, so later pipeline stages that issue in completion order still replay. The first call with no match logs where the cache ended and runs that call and every later one live. A resumed run takes the script, args, call cap and budget from the old journal (an edited script may be passed instead), resolves child workflows from its snapshots, and writes a new journal under a new run id that copies what it reused and every inherited child snapshot. A journal whose header cannot be written leaves no run directory behind.
- Engine journal (`engine/journal.py`): `<state_dir>/runs/<runId>/journal.jsonl`, append-only and flushed per record. A run header holds the script snapshot, args and the options that affect semantics; each child workflow's source is recorded when first resolved; each completed `agent()` call is recorded with its ordinal, key (sha256 of the canonical JSON of prompt, opts, phase and label), status (`ok`, `null` or `error`), value and output tokens. A torn final line is ignored on read.
- `RunOptions.state_dir`, `run_id` and `resume_from`: where a run's journal goes, the new run's id, and the run to resume from.
- Package skeleton and plan (`docs/plan.md`).
- Node discovery for the script sandbox: `AHP_FLOW_NODE`, else `node` on `PATH`; Node >= 20.
- acorn 8.19.0 (MIT), vendored under `sandbox/vendor/` to read `meta` without running a script.
- `engine.Dispatcher` (one `agent()` call in, its result out) and `EchoDispatcher`, which answers each call with its prompt.
- Script sandbox: a Node subprocess speaking line-delimited JSON-RPC; `meta` is read with acorn and must be a pure literal, without running the script.
- Scripts run in a fresh `node:vm` context per run. `agent()`, `log()` and `phase()` cross to Python, `args` passes through verbatim, and the context has a null-prototype global, so no Node API or host-realm object is reachable through constructors. This enforces determinism and is not a security boundary for hostile scripts. Messages to Node are ASCII-only JSON, so U+2028/U+2029 cannot split a frame.
- `Intl.DateTimeFormat` `format()` and `formatToParts()` without a date throw inside a script, like `Date.now()`.
- `Date.now()`, `Math.random()`, `new Date()` and `Date()` throw inside a script; dates built from explicit values still work.
- `flow run <path> [--args JSON] [--node PATH]`: runs a script with an echo agent and prints its return value as JSON.
- Spike: an inner provider session's turn runs in a worker chat (`open_tool_chat`), with its publisher scoped to that chat (integration test over the in-memory host).
- `docs/plan.md` §8 records the M0 spike result.
- Engine run options (`RunOptions`): concurrency cap (default min(16, CPUs − 2), at least 1), 1000 `agent()` calls per run, an output-token budget, a wall-clock timeout, workflow directories and a run root.
- `Budget` (summed from `AgentResult.usage["output_tokens"]`) and `AbortSignal`.
- Engine `Scheduler`: a concurrency semaphore on dispatch, the per-run `agent()` cap and the budget ceiling (both make `agent()` throw), an abort that cancels in-flight dispatches, and `null` on a dispatcher error, skip or abort. `AgentCall` carries `phase` and `label` for progress listeners.
- `agent()` dispatch goes through the scheduler: `RunOptions` caps concurrency and the number of calls, `budget` (`total`, `spent()`, `remaining()`) is readable synchronously in a script and `agent()` throws once it is spent, an `AbortSignal` (or cancelling the run) makes in-flight `agent()` calls return `null`, and `on_agent_start`/`on_agent_end` see each call with its `phase` and `label`.
- `parallel(thunks)` (a barrier; a throwing thunk resolves to `null`) and `pipeline(items, ...stages)` (no barrier between stages; a stage gets `(prev, item, index)`; a throw drops that item to `null`), at most 4096 items per call.
- Engine `Registry`: resolves `workflow(name)` over an ordered list of directories (first match wins) and `workflow({scriptPath})` inside a run root.
- A host-side exception while handling a script's `agent()` or `workflow()` request (a raising progress listener, say) is answered as an error, which the script sees as a throw, instead of leaving the call waiting forever.
- `workflow(nameOrRef, args)`: runs another script inline in the same run, sharing the concurrency cap, `agent()` counter, budget and abort; one level of nesting, enforced by running each child in its own `node:vm` context whose `workflow` always throws, with the run's counter, spent tokens and phase shared as host-held primitives, so no object crosses between the contexts; an unknown name, unreadable path or child syntax error throws in the parent.
- `RunOptions.timeout`: a per-run wall-clock limit; a script that overruns it (even `while (true) {}`) is stopped by killing Node and the run fails with `RunTimeoutError`.
- `flow run --concurrency N --budget TOKENS --timeout SECONDS --workflows DIR --root DIR`.
- `conformance/`: one script per plan §3 row covered so far (meta, agent, parallel, pipeline, phase/log/args, budget, workflow, determinism, caps), each with its expected result, run against a fake dispatcher.
- `docs/format.md` pins the script semantics M1 implements and lists the choices still to be checked against Claude Code; `docs/plan.md` §8 records the M1 result.

### Fixed

- An unexpected exception in the sandbox output reader now fails every pending request instead of leaving them waiting.
