# ADR-112 - A builder stops on a proven stall or a cancel, never on a clock

**Status:** Proposed 2026-12-23 (track `builders-stop-on-stall-not-wall-clock`, BS-0, dispatch `dlv-c3c5221184e3`). Accepted when it merges.
**Date:** 2026-12-23
**Decided by:** the operator on 2026-11-25 (inbox `0fc6a88fcdd11e9d`): only a proven stall or an explicit cancel stops a builder; passing `deadline_seconds` warns the T0 and never kills. The rest follows the plan of the track, version 2, cleared on 2026-12-22.
**Cross-refs:** ADR-005 (append-only ledger), ADR-007 (project id in every key), ADR-045 (one end line per attempt), ADR-063 (unknown is never zero), ADR-076 (operator queue), ADR-087 (configuration), ADR-100 (builder sandbox), ADR-106 (retired rollback routes). ADR-111 is reserved by other work.

**Deterministic or model.** Everything here is deterministic: a pure function over observations, a file, fixed codes. No model judges whether a builder hangs.

## Context

Every build lane has two clocks and both kill: the total deadline (`deadline_seconds`, default 3600, range 300 to 14400) and the silence limit (`chunk_timeout`, raised to at least half the deadline by `coerce_chunk_stall`, OI-903). Neither looks at what the builder does.

**Data of 2026-12-22**, from the December event archives of all projects: 2,728 files, 451 recognised by name as builders.

| Longest gap between two events | Builders |
|---|---|
| median | 31 s |
| p90 / p95 | 599 s / 1,108 s |
| 1,800 s or more | 12 |

The first four of that tail (4,377 to 10,147 s) are bookkeeping after the run. The last events of twelve runs that ended on a clock in December show:

| What the builder did | Runs | Stopped by |
|---|---|---|
| ended its turn while its own background command ran | 5 | silence limit (1,804 or 3,603 s) |
| ended its turn with a wakeup 3,526 s ahead | 1 | silence limit (2,706 s) |
| kept sending events, with a `tool_progress` heartbeat every 30 s | 4 | deadline |
| worked, with one long wait earlier | 1 | deadline |
| stopped in the middle of thinking, no command running | 1 | silence limit (3,043 s) |

One of the twelve was a hang. Four more builders in vnx-dev were cut at 3,601 or 5,401 s while they waited for the pre-push check. Three of four live builders had a live shell child, two of them at 0% CPU, so CPU use is no signal.

**Where a clock ends a builder**, in the code of 2026-12-23:

| Place | Clock | Reached by a builder today |
|---|---|---|
| `scripts/lib/subprocess_adapter.py:934` and `:945` (`_stop_on_timeout`, then `stop`) | deadline; silence, or a wait cut short by the deadline | yes: `dispatch_envelope.py:1197` through `envelope_adapters_claude.py:354` and `claude_spawn.py:359` |
| the same two, from `subprocess_dispatch_internals/delivery.py:367` | the same | only on the legacy terminal route; `recovery.py:577` retries there |
| `scripts/lib/_streaming_drainer.py:333` and `:455` | deadline; silence | only a gemini or litellm plan |
| `scripts/lib/provider_spawns/kimi_spawn.py:1081` | a third clock: file-progress heartbeat | no |
| `litellm_spawn.py:713`, `providers/local_gemma/spawn.py:140` | one `timeout` on the whole call | a local-gemma plan; the first only when `provider_dispatch.py` is called directly |

**None of the four provider lanes meant for building has a builder caller today.** `_provider_reject` (`scripts/lib/dispatch_plan.py:303-331`) refuses `kimi`, `codex`, `deepseek-harness` and `glm-harness` with `lane_unsandboxed` (ADR-100 decisions 4 and 5, amendment A3). The adapters in `envelope_adapters_provider.py` still exist, but no plan reaches them for these four; their spawns serve review and panel seats. `gemini`, `litellm:*` and `local-gemma` are not in that refusal: a plan for them still goes through `dispatch_cli.py:4996`.

## Decision

**1. The state of a builder decides, not a clock.** `scripts/lib/builder_liveness.py` is a pure function over the observations.

| State | Evidence it needs | What the lane does |
|---|---|---|
| `working` | an event within the stall window | nothing |
| `waiting` | silent longer than the window, and at least one of: an open wait whose process lives, a live command below the builder, a scheduled wakeup that is not past, a worktree change within the window | keeps running; warns after the wait limit and after each further one |
| `stalled` | silent longer than the window, **and** an empty and trusted list of open waits, **and** a readable process table without a live command, **and** a readable worktree without a change | stops the process group |
| `unmeasured` | silent longer than the window and any part missing, unreadable or contradictory | never a stop; one warning |

- **The stream leads, the process table confirms.** An open wait whose process is gone, a call to an MCP server without a result, and a list that cannot be trusted are `unmeasured`.
- **A live command** is a descendant of the builder, identified by pid plus start time, that is not a helper. A helper (MCP server, hook process, `caffeinate`) is a descendant in the process group of the builder itself, or one that was there when the helpers were recorded, once; everything else is a command. A zombie is no live command. A command that detached is remembered from the last sample.
- The sampler runs only while the stream is silent, once per 60 s. A wrong helper set can only make a hang look like waiting, which is the safe side.
- **A lane whose stream has no wait events** has only `working` and `unmeasured`, until it is measured.

**2. What opens and closes a wait on the claude stream.** Read in `_normalize_cli_event` (`subprocess_adapter.py:742`) and in the message descriptions inside Claude Code 2.1.357, not in a live stream:

| Wait | Opens | Closes |
|---|---|---|
| tool call | `tool_use` block with `id` | `tool_result` block with the same `tool_use_id` |
| background task | `system` / `task_started` | `system` / `task_updated` with an end status, or `system` / `task_notification`, for the same `task_id` |
| all background tasks | `system` / `background_tasks_changed` | the same event: each one replaces the whole set |
| wakeup | `tool_use` of `ScheduleWakeup` | its moment has passed |

- `task_updated` is a patch: one without an end status closes nothing. A task can also leave the set without either closing event, when its process ends.
- `tool_progress` opens and closes nothing. It is an event, so it makes a builder `working`.
- `ScheduleWakeup` is on the deny list of builders (`worker_permissions.py:138`). The rule stays for a lane that allows it.
- The normaliser passes `system` events on unchanged and drops `rate_limit_event`. A line that is not JSON is skipped (`subprocess_adapter.py:978`); after such a line the list is not trusted.

**3. Three thresholds, as registry keys** (ADR-087). A malformed value or one outside its range falls back to the default with one warning.

| Threshold | Value | Key | Basis |
|---|---|---|---|
| stall window | 1,800 s, range 600 to 14,400 | `VNX_BUILDER_STALL_SECONDS` | the longest legitimate silence on record is 1,200 s of thinking (kimi, OI-903); the one real hang lasted 3,043 s |
| wait limit | 3,600 s | `VNX_BUILDER_WAIT_WARN_SECONDS` | only warns |
| sample interval | 60 s | none, a constant | a sending builder costs nothing |

The 1,200 s is no upper bound, so 1,800 s is a start value. BS-1 records the longest silence of each run on its receipt, and the value is checked after a month.

**4. `deadline_seconds` means two things, by kind of lane.** The field keeps its default and range.

| Lane | `stop_policy` | Passing the deadline |
|---|---|---|
| build | `stall` | one warning per dispatch, never a stop |
| review gate, plan-gate seat, benchmark, calibration | `deadline` | stops the run, as today: a gate must end |

`deadline` is the default, so a caller nobody looked at keeps today's behaviour. **The builder's call in `dispatch_envelope.py` passes `stall`, not the adapter:** `plan_gate_panel.py:1753` starts its claude seat through the same `ClaudeSubprocessAdapter`.

**5. A cancel is bound to one attempt.** `vnx dispatch cancel <id> --reason "<text>"` writes one request for `(project_id, dispatch_id, attempt)` in the state directory of the project, published whole by an atomic rename. The lane that owns the process reads it in its read loop, at most 10 s later, and stops its own process group. The command never signals a process: a pid from a file can belong to something else.

| Case | Outcome |
|---|---|
| unknown, finished or foreign-project dispatch | refused, nothing changes |
| request for another attempt than the running one | refused and recorded |
| second request for the same attempt | no-op; the first reason and actor stand |
| the run ended by itself first | that outcome stands; the request closes as "came too late" |
| the lane dies between request and end line | the finalizer or the sweep closes the attempt and reads the request for the reason |

The request carries who asked and when. The worktree is preserved, as on every stop.

**6. No new end state.** ADR-045 closes the set to `completed`, `failed`, `timed_out` and `abandoned` (`receipt_schema.py:421`). A stall and a cancel both end as `failed`, with `reason` `stalled` or `cancelled`.

- Today either clock ends as `timed_out` with reason `timeout`, and `failure_classification.py:400` writes "deadline exceeded" for both. `end_state_for` (`dispatch_exit.py:81`) turns every non-success with the `timed_out` flag into `timed_out`, so neither stop may set that flag.
- The receipt of a stall holds the measured silence and the observations; that of a cancel holds the reason and the actor.
- **No code retries a `cancelled` run by itself.** Only an explicit `--refire` starts a new attempt. The slot is free after the receipt.

| Consumer | Reads | Consequence |
|---|---|---|
| `ledger_end_line.end_status`, `completion_reading.completion_status`, `ledger_attempt_state.attempt_verdict` | `end_state` | nothing to change: `failed` reads as `failure` |
| `dispatch_lifecycle.END_STATE_TARGET` | `end_state` | row goes to `failed_delivery`, an open outcome for the T0 |
| `dispatch_outcome_classifier._map_captured_reason` | `failure_reason`, not `reason` | needs both values; without them it says `provider-error` |
| `failure_classification.FAILURE_CLASSES` | status, error, flag | needs both; its table in `tier_routing.py:136` must hold no retry or climb for `cancelled` |

**7. A warning reaches the T0 in live work.** A warning is one small file per project, dispatch, attempt and kind (`deadline`, `wait`, `unmeasured`) beside the cancel request, replaced and not repeated (`builder_warnings.py`). `live_work` carries it, and `vnx status` and `PROJECT_STATUS.md` print it with the time and the command it waits on. The event archive and `t0_escalations_log.py` get a line too, but an archive line alone does not count as delivered. When the file cannot be written, the lane tries again on the next sample; a failed warning never stops the builder.

**8. Text that leaves is short and masked.** A warning holds the program name and at most 200 characters of the words of the command that cannot be a secret, through `secret_patterns.mask`, masked before it is cut. An allow list decides what stays (the first program, the script of an interpreter, a name of one fixed list, the signs `&&`, `||`, `|`, `;`), not a list of dangerous names; `…` stands for the rest. A cancel reason has at most 500 characters and is refused when `secret_patterns.find` hits, before the first write; the refusal names the pattern, never the text. Error paths use the same function, and when masking fails a fixed text takes its place.

**9. The old overrides cannot stop a waiting builder.**

| Variable | Build lane | Gate |
|---|---|---|
| `VNX_TOTAL_DEADLINE` | only moves the moment of the warning | as today |
| `VNX_CHUNK_TIMEOUT` | replaces the stall window | as today |

**10. Order: BS-0, BS-3, BS-1, BS-2.** No builder may wait without a limit before a cancel exists.

| Build | Delivers | Proof |
|---|---|---|
| BS-3 | the cancel, under the clocks of today | one receipt with reason and actor; the first four cases of decision 5 change nothing else |
| BS-1 | `builder_liveness.py`, the keys, the claude build lane on `stall`; that lane no longer calls `coerce_chunk_stall` | from `vnx dispatch`, a silent command outlives both old clocks and ends with report and receipt; a hung command goes through the warning to a cancel; an unreadable process table stops nothing |
| BS-2 | the same rule on provider lanes **with a builder caller**, and the new meaning in `DISPATCH_RULES.md` | the three cases through the drainer; per spawn, a gate still ends on its deadline |

Kimi, gemini and litellm keep their clocks. Codex, deepseek and glm have no builder caller, so no provider lane qualifies for BS-2 today; see the open points.

## Consequences

- A builder can wait forever on something that never comes, and a hung command looks like waiting. Both hold a slot until the T0 cancels. At night nobody reads the warning. Accepted by the operator's decision.
- The sweep of ADR-045 leaves such a builder alone: `sweep_attempt` returns on liveness before it looks at the deadline (`dispatch_lifecycle.py:883`). BS-1 proves it with a test.

## Alternatives refused

- **Only raise the limits:** two of the twelve runs had 3,600 s of silence and were still cut while waiting.
- **CPU use as the signal:** a legitimate waiter uses none.
- **`kill` by hand:** leaves a dispatch without a reason on its receipt.
- **An end state `cancelled`:** every reader of the closed set would have to learn it, for what `reason` already says.

## Settled in the build

The numbers are those the open points had. Point 2 was settled in part 1 of BS-3 (`dlv-1bc688da3e11`), points 3 to 5 in part 2 (`dlv-da58a20ea860`).

2. **First request wins.** The request is published whole with `os.link`, as the end intent is, because that call refuses an existing file and a rename replaces it.
3. **End state after a dead lane.** The sweep books `failed` with reason `cancelled` once the request is `ABANDON_GRACE_SECONDS` old, without waiting for the deadline, because the operator asked for the stop and nothing may retry it, while the grace leaves the first word to a lane that is still writing its receipt.
4. **The command.** `cancel` is a first word of `scripts/commands/dispatch.sh`, like `stage` and before the retired-key check, so nothing in the environment can block a cancel; a dispatch with the literal id `cancel` is only reachable with `--spec-file`.
5. **Recovery.** `vnx recover` leaves a `failed_delivery` row whose own attempt ended as `cancelled`, and an in-flight row (`running`, or `delivering`, where the door leaves a building dispatch) whose v3 attempt is live or unknown, because the first is the T0's decision and the second may be a builder at work; with an unreadable ledger it moves neither.

## Amendment 2026-12-27: the events in the archives (BS-1 part 1, `dlv-0e3464ee0867`)

Measured in the archives of the last 140 builders (25,640 events), which settles what decision 2 had not read in a live stream:

- `task_started` and `task_notification` came 1,016 times each, always as a pair per `task_id`, also for foreground commands. Notification status: `completed` 876, `failed` 112, `stopped` 28.
- A `task_updated` patch with a status says `completed`, `failed` or `killed`, with `end_time`. 54 patches held only `is_backgrounded`.
- `background_tasks_changed` holds a list `tasks` of `task_id`, `task_type` and `description`, empty when the last one is gone.
- Of 193 tasks in a background set, 160 were named by the set before their `task_started` and 33 after it, so only a second `task_started` is a second open.
- No build ended with an open tool call, task or background set, and no `tool_result` came without its `tool_use`.
- `caffeinate` starts again every few minutes with a new pid, so a set recorded once is not enough: it would count as a live command for ever and no hang would be found. It stays in the group of claude, commands get their own; hence the group rule of decision 1.

Part 1 (`builder_liveness.py`, the judgement alone) is built and called by nothing.

## Amendment 2026-12-28: the warning goes to live work (BS-1 part 3b)

The operator's decision names the T0, and only the T0 can cancel. The operator queue is for questions to the operator. Live work is where the T0 looks at what runs. The T0 still has to look; nothing rings. This closes open point 6.

**The claude build lane runs under the guard (BS-1 part 3d, `dlv-c2116888c25b`).** `_LaneExit.guard_args` in `dispatch_envelope.py` makes a `BuilderGuard` (`builder_guard.py`) for an attempt that can be cancelled, a v3 attempt. The adapter never makes one: a legacy attempt, plan-gate seat, review gate, benchmark or calibration keeps both clocks. Settled with it:

- The wait limit has the range 600 to 86,400 s. `VNX_CHUNK_TIMEOUT` is bound to the range of the stall window.
- An `unmeasured` warning needs five sample intervals, because every silence is unmeasured for about one.
- A stop needs a new sample, never an answer from before that look.
- A warning stands until it is written; the count on the receipt is of written warnings.
- A builder that ended while a child holds its output ends the read.
- The receipt carries `longest_silence_seconds` and `builder_warnings`; without a measurement both are absent (ADR-063). A stall is `stalled` in every table of decision 6, and a retry stays on the same tier, as after a timeout.

## Open points

The plan does not fit the code here. The build named settles each one before it starts; none is decided by this ADR.

1. **BS-2 has no lane.** It names codex, and deepseek and glm if they have a caller; the door refuses all three. What is left is the text in `DISPATCH_RULES.md`.
7. **BS-1, the slot wait.** A waiter for a claude slot gives up after 14,400 s because no holder could last longer (`dispatch_serialization.py:101`). That reason no longer holds. It stays open: a waiter still gives up after 14,400 s, and its dispatch then fails visibly.
8. **BS-1, gaps.** The claude lane sees no sequence number in the stream; the one in the archive is its own. A lost event cannot be seen, only a line that does not parse.
