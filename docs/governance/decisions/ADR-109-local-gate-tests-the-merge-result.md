# ADR-109 - The local gate tests the PR head merged with the newest main, and the merge door binds that evidence to the pair

**Status:** Proposed 2026-12-20 (track `local-gate-tests-merge-result`, MR-1, dispatch `dlv-6e93dd4fa8f5`). Accepted when this ADR merges. Implemented by MR-2 to MR-5 (section "Deliverables"). Operator decision 2026-12-19 (inbox `45890363563a0bab`).
**Date:** 2026-12-20
**Cross-refs:** ADR-005 (ledger first), ADR-007 (multi-tenant `project_id`; decision 2), ADR-061 (the merge door and its permit), ADR-063 (an unreadable source is unknown), ADR-073 (the `main` window and the admission lock), ADR-087 (one config surface), ADR-097 (amendment M9: the local gate variant of the CI run record), ADR-105 (the pre-push record), `docs/operations/CONSUMER_PRE_PUSH.md`. Track `integratiecandidate-en-merge-trein` (decision 5). The number ADR-109 was free on `origin/main` at `2ca8b502e`.

Line and symbol references are to `origin/main` at `2ca8b502e`. Measurements are from `claudedocs/2026-12-18-benchmark-per-fase/rapport.md` (script `mc_extra_rondes.py`, `seo_poorttijden.py`); no other number is cited.

## Context

Two projects, mission-control and seocrawler-v2, have no GitHub CI per PR. Their required test is a local gate that a worker or T0 runs on a checkout. Mission-control also requires the branch to be up to date with main (`strict: true`), so every merge forces every other open PR to update its branch.

Updating a branch moves the PR head. Every review seat's PASS is bound to the head, so each update costs a new round per seat. Measured in mission-control over the benchmark period (`rapport.md`, "Waar de extra rondes vandaan komen"):

- 66 PRs had only main merged in after approval: 118 extra review results and 2 rejections. The local gate then went red 6 of 71 times. Testing again found something; reviewing again found almost nothing.
- 60 of 213 approved PRs were "only main merged in, then through the gate again": median 3.4 h from approval to merge, P75 6.3 h, against 0.5 h for a PR that merged directly.
- On average 3.8 PRs are open during the day, so each merge forces the rest to update.
- seocrawler-v2's gate runs a median of 39 minutes (530 runs).

The inbox rule `1b71add0e862f7f9` ("review starts only after a green test on an updated head") attacks the order of test and review. It does not stop the head from moving after approval, and it adds a wait in front of every review. This ADR attacks the cause: the **PR head must never move for a main update**. The test runs on a temporary merge of the unchanged head and the newest main; a PASS per seat on that head stays valid; the merge door decides whether the test evidence still matches main.

The pieces exist, but none does this:

- `scripts/ci/pre_push_check.py` runs the project's test command (`read_config_command`, key `pre_push_command` in `.vnx/config.yml`) and writes a record (`schema: vnx-pre-push-record/1`, `head_sha`, `tree`, `verdict`, line 648). It tests the checkout it is given, which is the PR head alone.
- `scripts/lib/gate_worktree.py` makes an isolated detached checkout of `origin/<branch>` (`create_gate_worktree`, `fetch_branch`, `remove_gate_worktree`) under a lifetime lock (`_acquire_lifetime_lock`). It has no notion of a second parent.
- `scripts/pr_merge.py` pins the merge to the head (`_do_merge`, `--match-head-commit`), serializes admission under `_main_admission_lock` (file `main_admission.lock`) and publishes a door permit (`_door_check_block`). It reads CI for the head only (`merge_preflight_ci_check.check_ci_run_for_head`) and knows nothing about the base the test used.

## Decision

### 1. What is tested, and the evidence pair

A run builds the **merge result** of the PR head and the newest main, with no push and no change to the PR branch:

1. Resolve `head_sha` (the PR's `headRefOid`) and `base_sha` (the tip of the PR's `baseRefName` on origin, fetched at run start) once, and record both.
2. `git merge-tree --write-tree <base_sha> <head_sha>` computes the merged tree. Exit status 1 is a conflict: state `merge_conflict`, no test is run.
3. `git commit-tree <tree> -p <base_sha> -p <head_sha>` makes a synthetic two-parent commit that is never referenced by a branch or tag. It is checked out into a detached gate worktree; the project test command runs there (decision 6 for which command).
4. The result is `pass` only on a green exit of the command **and** a record whose `tree` equals the computed merged tree. A record for another tree is `runner_error` (`tree_mismatch`).

The evidence is the **pair** `(head_sha, base_sha)` plus the result tree. Nothing else counts as the same evidence. Review PASS stays bound to `head_sha` alone and is not touched by any of this.

Everything in this section is deterministic: git plumbing, digest comparison, exit codes. No model takes part.

**Rejected:** merging main into the PR branch and pushing (the status quo; it moves the head and costs the review rounds measured above). Also rejected: testing the head alone and trusting that main did not touch the same files (the six red local gates out of 71 after a main merge show that is false).

### 2. Evidence store and publication (T5)

**Where.** One table `merge_result_runs` in `runtime_coordination.db`, created by a new schema file after `schemas/runtime_coordination_v9.sql`, and one append-only NDJSON line per state transition in `merge_result_runs.ndjson` in the project's state dir (ADR-005: the ledger is written first, the table is the index the door reads).

**Keys (ADR-007).** The table carries `project_id TEXT NOT NULL` and every key is composite over it:

- `PRIMARY KEY (project_id, run_id)`
- `UNIQUE (project_id, pr_number, head_sha, base_sha, attempt)`

Columns: `project_id`, `run_id`, `pr_number`, `head_sha`, `base_sha`, `result_tree`, `attempt`, `state`, `reason`, `claim_id`, `runner_pid`, `runner_host`, `heartbeat_at`, `started_at`, `finished_at`, `command_digest`, `record_digest`. A single-column key on `run_id` or `pr_number` is not allowed. The review-gate prompt of MR-3 cites ADR-007 explicitly.

**Publication is one compare-and-set.** A run is created `pending`, claimed `running` with a fresh random `claim_id`, and finishes with exactly one statement:

`UPDATE merge_result_runs SET state=?, ... WHERE project_id=? AND run_id=? AND state='running' AND claim_id = ?`

Zero rows changed means someone else ended the run (restart recovery, supersede): the runner writes nothing and exits non-zero. Before the statement a `pass` re-reads the PR head from GitHub; a head that is no longer `head_sha` publishes `superseded`, never `pass`. A `pass` row is computed from the run's own `head_sha`, `base_sha` and `result_tree` columns; a second run for another pair has another `run_id` and cannot write this row. There is no path that reads "the latest green" for a PR: every reader asks for an exact pair.

`record_digest` is the sha256 over the canonical JSON of the row's identity and outcome fields; the door recomputes it. A mismatch is `unreadable` (decision 3).

**Restart recovery.** A runner heartbeats every `VNX_MERGE_RESULT_HEARTBEAT_S`. At the start of any run and on every door read, a `running` row whose heartbeat is older than `VNX_MERGE_RESULT_HEARTBEAT_TTL_S`, or whose `runner_pid` is gone on the same `runner_host`, is moved by the same compare-and-set to `runner_error` with reason `interrupted`. An interrupted run is never `pass` and is never resumed: a new attempt starts from step 1 with a new `run_id` and a new `base_sha` read. Two overlapping runs for the same PR are told apart by `UNIQUE (project_id, pr_number, head_sha, base_sha, attempt)` and by the single queue slot of decision 4.

### 3. Non-PASS outcomes, read fail-closed (T6)

| State | Meaning | Written by |
|---|---|---|
| `pending` | queued, not started | `vnx merge-result run` |
| `running` | claimed, heartbeating | the runner |
| `pass` | green on this exact pair and tree | the runner, one CAS |
| `fail` | the command ran and exited non-zero | the runner |
| `timeout` | the command passed `VNX_MERGE_RESULT_TIMEOUT_S` | the runner |
| `cancelled` | an operator or a supersede ended it | `vnx merge-result cancel`, the supersede check |
| `runner_error` | the command could not run, `tree_mismatch`, `interrupted` | the runner, recovery |
| `merge_conflict` | `git merge-tree` reported a conflict | the runner |
| `superseded` | the PR head moved while the run was going | the runner |

Every state except `pass` has a `reason`. The door and every other consumer decide only on a positive match: `state == "pass"` exactly, `project_id`, `pr_number`, `head_sha` and `base_sha` equal to the asked pair, `record_digest` recomputes. A row that is missing, has an unknown `state`, a null or empty required field, a digest that does not recompute or a database that cannot be read is `unreadable` (ADR-063) and refuses, with `evidence_unreadable` and what was missing. `merge_conflict` is a refusal with reason `merge_conflict: <paths>` (first paths named, capped), never a retry. The consumers named in MR-3 each get a test case per branch: field missing, `None`, malformed, unknown value, all staying blocking.

### 4. Admission at merge time, and a coordination policy for long gates (T1, T6)

**Binding at the door.** A new preflight `merge_result` enters `PREFLIGHT_ORDER` between `review` and `adr` (after the cheap, head-bound gates; before the permit). Under the existing `_main_admission_lock`, inside `_locked_door_merge` and next to `_reread_main_gate`, the door:

1. reads the live tip of the PR's base from origin (`_gh`, fresh, never from the earlier read);
2. finds the evidence row for `(project_id, pr_number, head_sha, base_sha=<live tip>)` where `head_sha` is the head the door pinned (`headRefOid`);
3. admits only on `state == "pass"` and a recomputed `record_digest`. It also recomputes `git merge-tree --write-tree` for that pair, which is cheap, and refuses a tree that differs from `result_tree`.

When main moved after the test, there is no row for the live tip and the door refuses with `main_moved: tested <base_sha>, main is <live tip>`. **What the door asks for then is the test again, `vnx merge-result run --pr N`. It never asks for a review**, and the PR head does not change. The check runs under the same lock as the merge, so a second door merge in the same project cannot move main between the check and `gh pr merge --match-head-commit`. The `pr_merged` receipt records `merge_result: {run_id, head_sha, base_sha, result_tree}`.

**The limit, stated.** The lock serializes door merges on one machine. A merge that bypasses the door (a direct push, another machine) can still move main between the read and the merge, and GitHub has no compare-and-swap on the base. The door therefore also compares, after the merge, the first parent and the tree of the merge commit with the tested `base_sha` and `result_tree`, and writes `merge_result.landed` on the receipt: `as_tested`, `untested_base`, `other_tree` or `unknown` with a reason. A tree that differs opens one blocker; an equal tree on another base opens none, because what landed is byte for byte what was tested. A rebase merge compares only the tree (`parent: not_comparable`). A failed read is `unknown` and never changes the exit code. That is detection, not prevention. Prevention for a bypass stays with branch protection, which is why decision 5 keeps `strict: true` until MR-4 has proven the door check.

**A PR that changes its own test.** The same field holds `test_command_changed`: `true` when the diff touches the file with `pre_push_command`, `scripts/ci/pre_push_check.py` or a file that the command names by its path from the root, `false` when not, `null` with a reason when that cannot be read. The door prints one line on `true` and refuses nothing. The text of the command is written nowhere.

**Starvation policy (long gates).** Every merge moves main and invalidates every in-flight test. With 3.8 open PRs and a 39-minute gate (seocrawler-v2) a free-for-all never converges. The policy is a **queue of one per project** with a reservation, plus an optional lag bound:

- One merge-result run per project at a time (the `running` row is the slot; a second `pending` waits). Order is first in, first out by `pending` time.
- The PR whose run is `running` or has just passed holds a **reservation** on its `base_sha`: the door refuses another PR's merge with `queue_reserved: PR #N holds main until <time>` until that PR merges, fails or the reservation lapses after `VNX_MERGE_RESULT_RESERVATION_MIN`. The reservation covers a PASS awaiting its merge, so the merge of the PASS PR is the next merge, and `main_moved` cannot happen to it unless something bypasses the door.
- A PR whose run ended `main_moved` more than `VNX_MERGE_RESULT_MAX_RETESTS` times (default 2) moves to the front of the queue.
- Optional, per project, default 0: `VNX_MERGE_RESULT_MAX_BASE_LAG`, the number of merges main may be ahead of the tested `base_sha`. At 0 the pair must be exact. At N above 0 the door also admits when main is at most N first-parent commits ahead, `git merge-tree` of the head with the live tip is conflict-free, and the files changed between `base_sha` and the live tip do not intersect the PR's files. That admits a weaker guarantee (a semantic clash between disjoint files is possible), so it is opt-in and its use is recorded in the receipt as `base_lag: N`. mission-control starts at 0.

**Progress criterion (measurable).** Per project and day: no PR waits longer than `queue_length x gate P50 + one reservation window`; no PR is tested more than `VNX_MERGE_RESULT_MAX_RETESTS + 1` times for `main_moved`; the queue's oldest `pending` age is reported by `vnx merge-result status`. Throughput of one PR per gate time is the price of exactness; for seocrawler-v2 that is the number to read before MR-5 activates (the lag bound is the lever if it is too low).

**Rejected:** testing against "newest main at run start" with no coordination (starves under a busy main); letting the door re-run the test itself (a merge would take a gate duration under the admission lock, whose timeout `MAIN_LOCK_TIMEOUT_S` is the length of one merge); a GitHub merge queue (it runs GitHub checks, and these two projects' required test is local).

### 5. Relation to the merge-train plan

Track `integratiecandidate-en-merge-trein` chose option A, `strict: true`. This component **is a step towards it and runs beside it; it replaces nothing of it yet.** While `strict: true` stays on in mission-control, GitHub refuses a merge of a branch that is behind main, so nothing in this ADR can make the door less strict. Only after MR-4 has run in mission-control with the door check `merge_result` enforcing and measured (decision 9), the project's T0 may switch `strict: true` off: from that moment the door check is the only guard that the tested pair equals the merged pair, and the "branch is behind main" refusal of GitHub no longer applies. Switching it off is a separate operator decision per project after the go/no-go of decision 9, never a side effect of this release.

### 6. Reuse first

| Reused as is | For |
|---|---|
| `scripts/ci/pre_push_check.py` | The test command (`read_config_command`, `pre_push_command` in `.vnx/config.yml`), the `--record` file (`head_sha`, `tree`, `verdict`), the step timeout `VNX_PRE_PUSH_STEP_TIMEOUT`, exit codes 0, 1, 2. The runner calls it with `--repo <merge-result worktree> --base <base_sha> --record <path>`. At `HEAD` = the synthetic commit, `<base_sha>...HEAD` is exactly the PR's diff, so touched-file selection stays correct. |
| `scripts/lib/gate_worktree.py` | Detached worktree under the lifetime lock, removal and the refusal rules of `remove_gate_worktree`, `_sanitize`, `_worktree_dir`. |
| `scripts/pr_merge.py` | `_main_admission_lock`, `_locked_door_merge`, `_preflight_record`, `_door_refuser`, `--match-head-commit`, the receipt. |
| `scripts/lib/config_registry.py` | Keys, with the precedence of its `get()`. |
| `scripts/lib/merge_preflight_ci_check.py` | The pattern (a module the door calls, fail-closed, one verdict). |

| New | Why it cannot be an extension |
|---|---|
| `create_merge_result_worktree` in `gate_worktree.py` (a function beside `create_gate_worktree`) | `create_gate_worktree` takes `origin/<branch>` and has no second parent. A parameter would turn a one-purpose function into a mode switch; a sibling shares the lock, sanitizing and teardown. |
| `scripts/lib/merge_result_gate.py` (state machine, CAS, recovery, queue) and `vnx merge-result` | `pre_push_check.py` is a stateless check that must stay usable by any caller (ADR-105 gates the lane's push on its record). State, queueing and a store do not belong in it. |
| `scripts/lib/merge_preflight_merge_result.py` | The door needs a binding to the pair; `check_ci_run_for_head` binds to the head alone by contract. |
| the table `merge_result_runs` | A pair-bound record with compare-and-set; the existing pre-push record is a file the lane reads once. |

`pre_push_command` is the default test command. A project whose local gate is another command sets `VNX_MERGE_RESULT_COMMAND` (decision 8). With neither, the run state is `runner_error` with reason `not_configured`: an unconfigured project is never `pass`. `docs/operations/CONSUMER_PRE_PUSH.md` stays the contract of the command itself.

### 7. Removal list

| What | Removed when |
|---|---|
| The door rule of inbox `1b71add0e862f7f9` (review starts only after a green test on an updated head) | At MR-4 activation in mission-control: the inbox point is closed with this ADR as the answer. It was never written into the door; there is nothing to delete in `scripts/`. |
| Any "update the branch" step in the mission-control flow (a T0 or worker step that merges main into the PR branch before the merge) | In mission-control's own repository, by its T0, in MR-4, after the go/no-go window shows the door check refusing correctly. Kept until then. |
| `strict: true` in mission-control | By the operator after the go/no-go, decision 5. |
| The re-anchor path (`scripts/gate_reanchor_cli.py`) for main-only updates | Not removed: it stays for a head that changed for another reason. It is no longer needed for the main-only case once the switch is on. |

Nothing else is removed. No path in `scripts/` is made redundant by this release, so nothing is deleted from VNX in MR-2 to MR-5.

### 8. Per-project switch and keys

All keys are registered in `scripts/lib/config_registry.py` (category `gate`, project scope, ADR-087), default off, and resolved through its `get()`; no read-site holds a literal.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `VNX_MERGE_RESULT_MODE` | enum `off`, `shadow`, `enforce` | `off` | `shadow`: runs and records, the door writes its verdict into the receipt but does not refuse. `enforce`: the door refuses. An unknown value reads as `enforce` and is named in the record (fail-closed on a typo). |
| `VNX_MERGE_RESULT_COMMAND` | string | empty | Test command; empty falls back to `pre_push_command`. |
| `VNX_MERGE_RESULT_TIMEOUT_S` | integer | 3600 | The command's timeout; seocrawler-v2 sets it above its 39-minute median with headroom. |
| `VNX_MERGE_RESULT_HEARTBEAT_S` / `_HEARTBEAT_TTL_S` | integer | 30 / 120 | Heartbeat interval and the age after which `running` is `interrupted`. |
| `VNX_MERGE_RESULT_MAX_BASE_LAG` | integer | 0 | Decision 4. |
| `VNX_MERGE_RESULT_MAX_RETESTS` | integer | 2 | Decision 4. |
| `VNX_MERGE_RESULT_RESERVATION_MIN` | integer | 60 | How long a PASS PR holds main. |
| `VNX_MERGE_RESULT_KEEP_DAYS` | integer | 30 | Retention of finished rows and worktree logs. |

A value that is not a positive integer reads as the default and is named, never as 0 (the rule of `VNX_MAIN_UNVERIFIED_MAX`). Mode `off` reads nothing and writes nothing: the door output is byte-identical to today's, which is what MR-3's tests pin.

### 9. Rollout, measurement and rollback

MR-4 (mission-control) and MR-5 (seocrawler-v2) are run by those projects' T0s on a **released** VNX version. The consumer version needed is the first release tag after v1.13.0 that contains MR-2 and MR-3 (the changelog of that release names it); a project on an older VNX has no `merge_result` preflight and cannot enable the mode.

Activation and the go/no-go are separate steps:

1. **Activation.** `shadow` for one week of merges, then `enforce`. Shadow is accepted when every door verdict in the receipts that would have refused names a reason from decision 3 and none is `evidence_unreadable` without a cause.
2. **14-day go/no-go.** Counted from the day `enforce` is on. Re-run `mc_extra_rondes.py` the same way as the baseline and compare against it: **66 PRs with only main merged after approval, 118 extra review results, 2 rejections.** Go means that figure falls to the point where a PR whose head did not move for a main update has no extra review result; the operator sets the threshold when reading the first measurement (the baseline gives the unit, not the target). No-go, or an `evidence_unreadable` that the door could not explain, means rollback.
3. `strict: true` goes off only after go (decision 5).

**Rollback.** Set `VNX_MERGE_RESULT_MODE=off`. The door stops reading the table and reverts to today's behaviour in the same release; nothing needs a downgrade. Recorded evidence is kept, read-only, until `VNX_MERGE_RESULT_KEEP_DAYS`, so a later switch back on never reuses a row: a `pass` is valid only against the exact pair and `base_sha` is checked live, so an old row cannot match a new main. If `strict: true` was already off, rollback includes putting it back on first (the sequence is written into MR-4's runbook); otherwise a head updated by main again costs the review rounds measured above.

## Deliverables

Each PR is a worker dispatch through the door, review gates as the routing floor below, `Dispatch-ID` in every commit. 300 lines is the cap for gate and security paths (ADR-088 `pr_size`; the files touched here are gate paths), so a PR over it is split before review.

**MR-2: worktree and runner (no door change).** `create_merge_result_worktree` in `gate_worktree.py`, `scripts/lib/merge_result_gate.py` (compute pair, `merge-tree`, run via `pre_push_check.py`, the state machine of decision 3 without the queue), the schema file and table (decision 2), the ledger line, `vnx merge-result run|status|cancel`. Evidence: tests for each state of decision 3 incl. conflict, timeout, tree mismatch; a CAS test with two overlapping runs where the second writes nothing; an interrupted-run recovery test; a table test that `PRIMARY KEY` and `UNIQUE` contain `project_id`. Depends on: this ADR. Routing floor: codex strict diff review (state and write order), kimi operational angle, risk class high (T1, T5, T6). If over 300 lines: schema + store first, runner second.

**MR-3: the door check and its switch.** Part a: `scripts/lib/merge_preflight_merge_result.py`, the `merge_result` entry in `PREFLIGHT_ORDER`, the second look under `_main_admission_lock`, `main_moved`, `VNX_MERGE_RESULT_MODE` with `off` and `enforce`, and `merge_result` on both receipts. Then, each a part of its own: the mode `shadow` (until it is there the word reads as `enforce`, and MR-4 waits for it), and the check after the merge that the first parent is the tested `base_sha`. Evidence: one test per refusal reason; per field of the evidence, a case with the field missing, `None`, malformed and an unknown value, all refusing; a test that mode `off` leaves the door output and receipt unchanged; a test where main moves between the first look and the lock. Depends on: MR-2 merged. Routing floor: codex strict diff review plus kimi, risk class critical for the door (T1, T6); the review-gate prompt cites ADR-007 and this ADR.

**MR-3c: the queue.** The queue of one, the reservation (`queue_reserved`), the retest count and the lag bound, with their keys of decision 8. Built when the shadow week shows that PRs wait for each other. Depends on: MR-3. Routing floor: as MR-3.

**MR-3b: docs and the release.** `docs/core/DISPATCH_RULES.md` section on the door check, `docs/operations/CONSUMER_PRE_PUSH.md` pointer, the changelog entry that names the consumer version, ADR status update. Evidence: `python3 scripts/generate_adr_index.py --check` green. Depends on: MR-3. Routing floor: one seat, docs only.

**MR-4: mission-control activation (run by that project's T0).** On the released version: shadow week, enforce, the 14-day re-measurement with `mc_extra_rondes.py`, a written go/no-go note next to the baseline, then the `strict: true` decision. Evidence: the measurement output against 66 / 118 / 2 and the list of door refusals with reasons. Depends on: MR-3b released. Routing floor: operator decision at go/no-go; a T0 dispatch for the project-side change (remove the update-branch step), docs or config only.

**MR-5: seocrawler-v2 activation (run by that project's T0).** Same sequence with `VNX_MERGE_RESULT_TIMEOUT_S` above the 39-minute median, queue of one on, and the progress criterion of decision 4 read from `vnx merge-result status` for the first two weeks. Evidence: the queue-age report and the retest counts per PR. Depends on: MR-4 go. Routing floor: operator decision, T0 dispatch, config only.

## Consequences

- The PR head stays put for a main update; review PASS per seat remains valid. The cost moves to tests: one run per PR per main it is tested against, serialized per project.
- Throughput of a project with a long gate is bounded by one gate per merge unless it opts into the lag bound.
- A new central-DB table (ADR-007 applies, decision 2) and one more preflight in the door (its output grows by one record; mode `off` keeps it unchanged).
- A merge made outside the door cannot be prevented, only detected (decision 4). `strict: true` is the prevention until MR-4 is proven.
- Keys, states, reasons, commands and fields are English (CLAUDE.md build rules).

**Not decided here:** the go/no-go threshold of the 14-day re-measurement (the operator sets it on the first measurement); whether any other project gets the component. It is per project, default off, and this ADR names only mission-control and seocrawler-v2.

## Amendment 27 December 2026: a change can live on the machine (ADR-124)

`pr_number` may hold a change number (900000001 and up, shown as `L-1`). Where this ADR says that the runner or the door reads the head or the tip of the base "from GitHub" or "from origin", it asks the home of the change, and only that home.

**Correction of decision 2.** The table does not come from a new schema file after `runtime_coordination_v9.sql`: `v10` exists, number 11 is taken by `_migrate_v11_composite_keys` in `coordination_db.py`, and a database whose `user_version` is already higher skips the file without a message. The table is made by its own module with `CREATE TABLE IF NOT EXISTS`, as `config_store_db.py` (its docstring gives the reason) and `dispatch_outcome_classifier.py` do. The same holds for the tables of ADR-124.
