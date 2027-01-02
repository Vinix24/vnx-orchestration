# VNX Exit Codes

## Headless Run Failure Classes

The VNX headless pipeline uses named failure classes (not numeric bands).
Source of truth: `scripts/lib/exit_classifier.py`.

| Class | Retryable | Meaning | Operator action |
|-------|-----------|---------|-----------------|
| `SUCCESS` | No | Exit code 0, no error conditions | Check output artifact for results |
| `TIMEOUT` | Yes | Subprocess exceeded time limit | Simplify the prompt or split the task |
| `TOOL_FAIL` | Yes | Transient tool/network error | Retry is safe — check stderr for details |
| `INFRA_FAIL` | Yes | Binary missing, OOM, or infrastructure problem | Check CLI binary install or system resources |
| `NO_OUTPUT` | Yes | Subprocess produced no output (hung or crashed silently) | Check for deadlocks or oversized prompts |
| `INTERRUPTED` | No | Terminated by a signal (SIGTERM, SIGKILL, etc.) | Check for resource limits or manual termination |
| `PROMPT_ERR` | No | Prompt rejected by the CLI | Review and fix the prompt before retrying |
| `UNKNOWN` | No | Unrecognised exit condition | Check exit code and stderr for clues |

## Numeric Exit Codes (CLI scripts)

Operational scripts (`scripts/commands/`) use conventional numeric exit codes:

- `0` — Success
- `1` — General failure (see stderr)
- `2` — Misuse / invalid arguments

### Open-item → track bridge (`scripts/import_open_items_to_tracks.py`)

The bridge (PR-C, #862) defines contract-bound exit codes so an operator or the
autopilot can distinguish failure classes. Source of truth: the `EXIT_*`
constants in `scripts/import_open_items_to_tracks.py`.

| Code | Constant | Meaning | Operator action |
|------|----------|---------|-----------------|
| `0` | `EXIT_OK` | Bridge run committed; all ledger events emitted | None |
| `1` | `EXIT_GENERIC_ERROR` | Unexpected error (see stderr) | Inspect stderr; safe to re-run (idempotent) |
| `3` | `EXIT_SOURCE_MISSING` | The open-items source is absent, unreadable, or structurally invalid (wrong shape) | Restore/repair `open_items.json`; the bridge fails loud rather than treat a missing source as "close every link" |
| `4` | `EXIT_LEDGER_FAILURE` | The DB mutation **committed**, but a post-commit ADR-005 ledger event failed to emit (D3 at-most-once) | Non-fatal: the DB is authoritative and the reconciler re-derives `derived_status`. Investigate the ledger writer; re-running is safe |
| `5` | `EXIT_SCHEMA_PRECONDITION` | The migration 0030 resolution schema (`resolved_at` / `resolution_reason`) is absent (pre-0030 DB) | Run the migration to ≥ 0030, then re-run the bridge. The bridge never reports success on a pre-0030 DB |
| `6` | `EXIT_DB_ERROR` | A DB-layer failure (locked/malformed/SQLite error) — distinct from a ledger failure | Check DB health and locks (`integrity_check`); re-run after resolving |

Exit `4` is the deliberate D3 tradeoff: events are emitted **after** the commit,
so a ledger-emit failure leaves the DB correct (at-most-once, never orphaned) and
the missing event is reconcile-compensated. Exactly-once via a transactional
outbox is deferred to 1.x (#867). See ADR-005 and `docs/MIGRATION_GUIDE.md`.

### Intelligence corpus quarantine (`scripts/vnx_intelligence_corpus_quarantine.py`)

The quarantine tool defines five contract-bound exit codes so an operator can tell
a refusal from an unwinding failure. Source of truth: the `return` statements in
`main` (`scripts/vnx_intelligence_corpus_quarantine.py:110-115`); policy in
`docs/governance/decisions/ADR-070-intelligence-corpus-quarantine.md`; the operator
view in `docs/operations/INTELLIGENCE_CORPUS_QUARANTINE.md`.

| Code | Meaning | Operator action |
|------|---------|-----------------|
| `0` | Done | Continue with the next step |
| `1` | Unexpected error, or a failed audit line in `verify` (nothing was committed); see stderr | Read stderr, fix the cause, re-run the step |
| `2` | Misuse: an argument is missing or `--out` does not exist | Correct the command; nothing was measured |
| `3` | Refused: the permit, the decoy check, the invariant or the manifest does not hold — **nothing changed** | Read the reason (stderr and the `refused` audit line); repair with `baseline --reuse-snapshot` or a new `quarantine` |
| `4` | After the commit or the seal: the after-check, the `VACUUM`, an audit line or a rehearsal verdict that is not fully true failed — the corpus is gone and the artifact is the restore path | Do not clean up; read the error and restore from the artifact |

Exit `3` is a refusal before the first write. Exit `4` is never "try again": the
store is already changed or the artifact is already sealed.

### Agent messages (`vnx msg`, `scripts/msg_cli.py`)

`0` done, `1` unexpected, `2` wrong arguments, `3` refused (the reason code is the first word on stderr), `4` the ledger
was not written, `5` the ledger is unreadable or `status` found an error, `6` `disabled` or `sweep_stale`, `69` the module
of the subcommand is not installed. The full table is in `docs/core/AGENT_MESSAGES.md`; the contract is ADR-115.

### Search (`vnx recall`, `scripts/recall_cli.py`)
`0` every source was read, `1` unexpected, `2` wrong arguments or no project id, `3` a source was read `partly`, `5` one is `unreadable` (goes before `3`); `3` and `5` also when there are hits.

### Start fields (`vnx state`, `scripts/state_cli.py`, ADR-134)
`vnx state check`: `0` no field is `untrue` or `not_measured` (`moved` is no failure), `1` at least one is `untrue`, `2` refused (the code is on stderr), `3` nothing `untrue` and at least one `not_measured`.

### Overview of agents (`vnx agents`, `scripts/agents_cli.py`)

`0` done, `1` unexpected, `2` wrong arguments, `3` refused (agent not in the ledger, `show` without a terminal or of a
restricted folder, nothing unread to mark), `4` not written (lock or write), `5` ledger unreadable.

### Approval box (`vnx action`, `scripts/action_cli.py`)

The codes: the exit table in decision 12 of ADR-118 and `action_classes.EXIT_CODES`. `probe` also gives `3` (`partial`) and `4` (`failed`), decision 11. No JSON on stdout: repeat the call.

### Waiting for CI (`vnx ci`, `scripts/ci_cli.py`)

`vnx ci wait` ends with one line on stdout; the first word on stderr is a fixed code. The contract is ADR-120.

| Code | Meaning |
|------|---------|
| `0` | The newest run on exactly this head ended with `success` |
| `2` | Wrong arguments; a short head is refused |
| `3` | It ended in another way; the line names the conclusion and the run |
| `6` | `other_head`, `closed`, `merged`, or `not_found` (no such pull request in a repository that could be read) |
| `7` | Not known within the timeout: `running`, `no_run`, `incomplete`, `rate_limited`, `refresh_busy`, `unreadable` or `failed` |

`vnx ci status` gives `0` when it shows a reading and `7` when there is none or the last refresh failed.

### After the accept (`vnx pr-carry`, `scripts/pr_carry_cli.py`, ADR-127 and ADR-128)

`start` needs `--head <sha>`, the commit T0 read (12 or more hex characters). `start`: `0` `started` or `already_running`; `3` refused (`no_accept`, `other_dispatch`, `head_moved`, `pr_closed`, `pr_unreadable`, `state_unreadable`, `start_failed`).

`wait` prints the end of the chain as its last line:

| Code | Meaning |
|------|---------|
| `0` | `merged`, or `ready` with a `reason` why the chain did not merge: `merge_off`, `class_high`, `above_limit`, `launchd_path`, `merge_unmeasured` |
| `3` | A stop that needs T0: `ci_red`, `head_moved`, `pr_closed`, `no_ci`, `rejected`, `needs_reading`, `seat_unavailable`, `ledger_unwritable`, `ledger_unreadable`, `state_unreadable`, `internal_error`, `obligation_unregistered` (the merge door would find no review obligation), `door_refused` (`gates` names the gate), `merge_unrecorded` (merged, no receipt), and `ready_for_review` (a chain from before ADR-128: CI green, no review read; `start` goes on) |
| `7` | `ci_unknown`, `seats_unknown`, `head_unknown`, `review_outcome_unknown` (a seat was asked on this head, its run is gone and there is no verdict; it is not asked again), `merge_unknown` (the merge door gave no answer and the PR is not seen merged on this head, or an earlier call of the door still runs), a limit (`timed_out in step <n>`), `no_chain`, `unknown` (the process cannot be measured) or `wait_timeout` (its own `--timeout`) |
| `8` | `died at step <n>` |

With `--wait-only` the chain asks no seat for a review and waits for the verdicts somebody else asked for.

`status` gives `0`, or `7` when the chain is `no_chain` or `state_unreadable`.

### A repair after a red CI (`vnx ci-repair`, `scripts/ci_repair_cli.py`, ADR-133)
`decide <pr> --head <sha>` (40 characters) starts nothing: `0` `would_repair`; `3` a stop: `green`, `head_moved`, `claimed_elsewhere`, `security_path`, `no_named_test`, `red_on_main`, `same_red`, `rounds_used`, `policy_unreadable`, `accepted`, `not_published`, `no_root_id`, `machine_limits`; `7` `unmeasured`, with the reason in `why`. `next` is the command or file to go on with. `list`: `0` `measured`, or `switch_off` (`VNX_CI_REPAIR` is not on, so no head is shown as `never_started`); `7` `unmeasured`, also for a record that cannot be read.

### Standing grants (`vnx grant`, `scripts/grant_cli.py`)

Decision 4 of ADR-116 has the exit codes and the reason codes (first word on stderr). After a `propose` without a point, run `vnx grant sync`, or repeat it with the `--expires-at` of the message.
`vnx grant run` also ends with the state of the use: `7` it failed, `8` `in_progress`, `9` `unknown` (its process is gone; `vnx grant sync` settles it when the door knows the dispatch, and a measurement stays `unknown`). Without `--seq` an item with `times` above 1 is `input_invalid`, exit `2`.
`vnx grant report --since <date> [--json]` ends with `0` for `used <n> times` and `used 0 times`, and with `5` for `not readable: <reason>`. A time without an offset, or a date later than now, is `input_invalid`, exit `2`.

### Merge result (`vnx merge-result`, `scripts/merge_result_cli.py`, ADR-109)
`0` a pass (`run`), found (`status`) or cancelled (`cancel <run_id> --reason "<why>"`). `1` every other outcome of a run, no run found, `nothing to cancel: <state>`, or a store that is `unreadable`. `2` a wrong call (an empty reason is one) or a setting that is refused.

## Notes

- Scripts should default to JSON output for machine parsing.
- Add `--human` to emit human-readable output for operators.
- Keep dispatch/receipt formats unchanged when adding JSON-first outputs.
- The headless failure class is stored in `.vnx-data/state/headless_runs/` as `failure_class` for operator inspection.
