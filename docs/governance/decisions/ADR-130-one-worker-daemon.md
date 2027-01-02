# ADR-130 - One worker daemon starts the next dispatch, and the two older claimers go

**Status:** Proposed 2026-12-31 (track `one-worker-daemon`, OD-0, dispatch `dlv-1786f82927d3`). Accepted when it merges.
**Date:** 2026-12-31
**Decided by:** the operator approved the plan of track `one-worker-daemon`. The programme manager chose the small loop on the operator's behalf on 24 December 2026. Where this ADR fills a gap in that plan, the text says "filled in here".
**Cross-refs:** ADR-005 (append-only ledger), ADR-006 (human gate), ADR-007 (composite keys over `project_id`), ADR-018 (the pool), ADR-042 (names the headless daemon for removal), ADR-062 (slot policy), ADR-063 (unknown is never zero), ADR-087 (configuration), ADR-096 (`select`, the claim section), ADR-106 (the door is the only route).
**Amended by:** ADR-133, for decision 4: a red CI may start a repair round, at most two per delivery. Every other retry stays a decision of the T0, and the limit of one builder per project stays. Also for decision 10, for such a round only: decision 4 of ADR-133 names the line `dispatch_started`, and not `dispatch_attempts`, as the authority on a start.

**Deterministic or model.** Choosing, filtering, the limits, the claim, the ledger, the stale check and liveness are all deterministic: queries, path sets, file formats and fixed reason codes. One model may come later, to rewrite two sections of an old brief (decision 11), because describing what changed in the code is open language. It decides nothing, and code checks what it returns.

## Context

Nothing in the fabric starts the next dispatch. The T0 session does, or a script that a person keeps beside it. When that session ends, building ends. Checked in the code of 2026-12-31:

- **`dispatch_bridge.deliver_via_door` has four callers:** `headless_dispatch_daemon._deliver` (its fallback), `pool_worker_runner` (`_deliver_claude`, `_deliver_provider`), `adapters/claude_adapter.py` and `vnx_cli/commands/dispatch_agent.py`. It calls `bridge_dispatch`, which stages a bundle and then calls `dispatch_cli.run_dispatch`.
- **The headless daemon** (`DispatchDaemon._scan`) reads loose `.md` files in `dispatches/pending/`, never a staged bundle, which is a directory. `parse_dispatch_metadata` skips a file that names no terminal.
- **The pool** claims with `runtime_state_machine.claim_next_queued_dispatch`, which reads rows in state `queued`. The door registers a row and moves it to `claimed` on one connection with one commit (`dispatch_cli._persist_dispatch_row_once`), so nobody ever sees a door row in `queued`. Two other functions can write that state (`DispatchBroker.register`, `InboundInbox.process`); in `scripts/` only a hand command (`runtime_core_cli.py register`), the off-by-default `MixedExecutionRouter` and the certification checks reach them.
- **`deliverable_fireable.select`** reads the `ready` deliverables of one project. It refuses an open, retired or unreadable predecessor, a missing or incomplete scope, and overlap with live work or an open pull request, and then picks a set without mutual overlap. It does not know hold, an earlier attempt, a stale brief or a damaged bundle.
- **When live work cannot be measured,** `blast_radius_sources.live_subjects` returns `unavailable` with a reason, and `select` drops every candidate as `unknown`. One lock that cannot be probed becomes a subject without paths, which has the same effect. The door itself only warns by default (`VNX_BLAST_RADIUS_MODE` is `warn`).

## Decision

**1. The choice.** One loop around `deliverable_fireable.select` is the worker daemon. The reason is where the work comes from, not the door: since ADR-106 the older claimers go through the door too. The headless daemon reads a folder that also holds years of old files, and only files that name a terminal. The pool reads a list that the door never fills. Neither chooses work that may start now.

**2. One form remains.** The removal is part of this track and follows directly after the live proof, not in a later release, because two sleeping claimers beside a live one are two ways to start work twice.

| Older form | Goes | Stays, and who uses it | Build |
|---|---|---|---|
| Headless daemon | `scripts/lib/headless_dispatch_daemon.py`; `scripts/headless_orchestrator.py`, its only importer, which nothing in `scripts/`, `bin/` or `scripts/launchd/` starts; the tests `test_dispatch_daemon`, `test_headless_dispatch_daemon_wave5`, `test_headless_dispatch_daemon_alternate_lease`, `test_headless_orchestrator`; its cases in the tests that import either module; its rows in `check_no_file_derived_data_paths.py` and `dispatch_sidedoor_audit.py`; its lines in `docs/modules/pool.md` and `LOCKS_AND_RELEASES.md`. It has no `vnx` command, no job and no daemon register row | `deliver_via_door` (`dispatch_agent.py`, `claude_adapter.py`); `dispatch_enricher.py` (`envelope_prepare.py`, `provider_dispatch.py`, `subprocess_dispatch.py`); `worker_registry.py` (`dispatch_plan.py`, `routing_policy.py`, `vnx_start_runtime.py`); `llm_decision_router.py` (`shadow_mode_runner.py`, `decision_shadow.py`); `runtime_core_cli.py` (T0 recovery); `adapters/`, whose `resolve_adapter` then has no caller and gets its own round | F |
| Pool | `scripts/lib/pool_manager.py`, `pool_worker_runner.py`, `pool_reaper.py`, `pool_state_repo.py`, `pool_decision_engine.py`, `pool_provider_allocator.py`, `pool_worktree_manager.py`, `pool_scaling_policies/`; `claim_next_queued_dispatch`; `scripts/bundle_pair_inventory.py`; `scripts/control_centre/pool_supervisor.py` and the pool block of `orientation_renderer.py`; `_seed_default_pool_config` in `init_cmd.py` with its call; `vnx pool` (`vnx_cli/commands/pool.py`, `vnx_cli/main.py`, `bin/vnx`, `vnx_mode.py`, `t0_role_sources_audit.py`, `pip_install_smoke.sh`); `tests/pool/`, `tests/test_pool_*.py`, `test_vnx_pool_cli`, `test_cost_aware_policy`, `test_scaling_policies`, `test_migrate_pool_seed`, `test_claim_next_queued_dispatch`, `test_bundle_pair_inventory`, and the pool cases in other tests; `docs/modules/pool.md`, `docs/operations/POOL_OPERATIONS.md` and the pool lines in the other documents, `CLAUDE.md` and the skills; the row `pool` in `config_registry.py`, from which `SUBSYSTEMS.md` is generated; its rows in the two checks named above and its pattern in `process_cleanup.py` | The tables `pool_config`, `worker_pools`, `worker_pool_membership` and `terminal_leases`, with their migrations and `schema_manifest.py`: dropping them is a migration of its own. `build_central_view.py` reads them and stays with them. `subprocess_dispatch.py` keeps its direct entry, but its heartbeat (`_pool_heartbeat_loop`) and its pid line go, because they import `pool_state_repo`. `worktree_inventory.py` keeps the `pool-` prefix, so old trees are still reported | G |

Both removals add their paths to `scripts/ci/retired_paths.d/`. Each build repeats the search before it deletes, because this list is of today.

**3. Starting reuses what exists.** The daemon runs `vnx dispatch <id>` on the bundle that is already staged, as a child in its own session (`start_new_session=True`), so a restart of the daemon does not end a builder. `deliver_via_door` takes the text of an instruction and stages it again, so the bundle that runs is not the one that was approved, and a field the caller does not pass on is lost. `vnx dispatch <id>` hands the existing `dispatch-spec.json` to `dispatch_cli.py`. The older forms have no smaller route for a staged bundle: the pool runner reads the spec back (`_staged_refs`) only to stage it a second time. So `vnx dispatch <id>` is the choice.

**4. Always through the door, one builder per project, never a second attempt.** A retry is a decision of the T0, because a failure asks for judgment. "One" is decided at the claim, inside `blast_radius_gate.section`, where `dispatch_cli._check_and_claim_in_section` checks and claims (ADR-096 decision 15). The daemon passes `--max-live <n>`; the door counts live, starting and unmeasured dispatches in that section and refuses with `max_live_reached` or `max_live_unknown`. The count before the call only saves a useless start. A T0 may still start a second builder by hand. The promise is that the daemon never adds one.

**5. Filter first, then choose.** Hold, an earlier attempt, a stale brief and a bundle that does not verify are filtered before the overlap selection. Otherwise a candidate that may not start would push out one that may.

**6. Hold.** `ready` means approved, not "may start now". `vnx deliverable hold <id> --reason "<why>"` and `vnx deliverable unhold <id>` set and clear it, and the row stays as a trail. By hand a held deliverable still goes through the door, with a warning, because a person who types the id has decided.

**7. Off by default.** `VNX_WORKER_DAEMON` is `off` or `on` per project. With `off` the daemon reports what it would start and starts nothing. Turning it on is a decision of the operator; running it as a background job is also a request to whoever operates the machine.
   - **What records it today:** `config_store_db.set_config` writes the value and a row in `project_config_audit` (`changed_by`, `approval_id`, `reason`, old and new value) in one transaction. A key with `approval=True` in `config_registry.py` is refused without an approval id.
   - **What nothing stops yet:** an agent can set it. `scripts/config_cli.py` writes the constant `operator` as the actor, whoever runs it, and an approval id is free text that nobody checks. The audit shows that it changed, not who changed it.
   - The key gets `approval=True`, and the loop reads it with `config_store_db.read_approved`: the project row alone, so an environment variable cannot turn it on.
   - `vnx daemon pause` and `vnx daemon resume` set and clear a marker in the state directory. They work without touching launchd, and a running builder goes on.

**8. The limits of the machine come from one file.** How many builders a project may have, the highest load over five minutes, the least free memory and disk, and the quiet hours with their dates are in one file per machine, owned by its operator. They belong to the machine and must change without a release. The format is JSON, as ADR-062 has for its slot policy (`host.json`): one format for the operator's files on one machine, and the standard library reads it, so a Python without yaml can too. It is a file of its own beside `host.json` and not a section in it, because the slot store refuses a `host.json` that is not valid JSON (`policy_invalid`), so a missing comma in a new quiet window would refuse slot requests. No second copy of a value stands in the code, in the configuration register or in a script. One function reads it, `machine_limits.read(project_id, now)`, and it returns the limits or a refusal with a reason.

```json
{
  "default": {
    "max_builders": 1,
    "max_load_5m": 12,
    "min_free_memory_gb": 4,
    "min_free_disk_gb": 20,
    "quiet_hours": [
      {"first_day": "2027-01-04", "last_day": "2027-01-08", "start": "09:00", "end": "17:00", "reason": "example: the machine is in use"}
    ]
  },
  "projects": {
    "example": {"max_load_5m": 8}
  }
}
```

The numbers are examples. `default` is the default section, and each entry of `projects` is the section of one project, which overrides per key; its `quiet_hours` replaces the whole list. `quiet_hours` is a list of windows: each has its first and last date and its start and end time, which hold on each of those days. JSON has no comments, so the operator writes why a window is there in its own field, `reason` (it may be left out, filled in here). The path is fixed per platform in the module, as `scripts/lib/slot/host_paths.py` does, and no environment variable chooses it. Until decision 15 is built, a value of `max_builders` other than 0 or 1 is refused (filled in here).

**9. Not readable is not allowed.** Each of these has its own fixed reason, and with each of them nothing starts (ADR-063):

| Reason | When |
|---|---|
| `limits_missing`, `limits_unreadable` | no file, or it cannot be read or parsed |
| `limits_unknown_key`, `limits_key_missing`, `limits_bad_value` | a key that is not known, a key that neither `default` nor the project's section gives, a value of the wrong type. `limits_bad_value` also covers `NaN` or `Infinity`, and a key that stands twice in one object: `json` accepts all three without a word, so `read` must refuse them itself |
| `limits_window_conflict` | a quiet window that contradicts another |
| `load_unmeasured`, `memory_unmeasured`, `disk_unmeasured` | no measurement |
| `store_unreadable` | the project database, the switch or the ledger cannot be read |
| `live_work_unmeasured` | `live_subjects` gives `unavailable`, or a lock could not be probed |
| `fetch_not_recent` | no successful fetch of `origin/main` in this round |

**10. Every start has a known outcome.** One append-only ledger per project, `worker_daemon.ndjson` in its state directory. A line `intent` stands there, fsynced, before the call to the door, and a line after it says `started`, `refused` or `unknown`, because a crash between the two must be visible.
   - The exit code of the door does not decide: it is 1 for a refusal and also for a builder that failed, and it only comes when the builder ends. The outcome comes from the attempt record of the door, `dispatch_attempts`.
   - `started`: an attempt newer than the intent, also when the door closed it before the builder ran; that one is a failed attempt for the T0. `refused`: the door process ended, it left no attempt, no route decision and no `door_bookkeeping_failed` fact. Everything else is `unknown`. The door may run a builder without an attempt row when the database stays locked (`_persist_dispatch_row` returns `None`), so "no row" alone is never `refused`.
   - After a restart the daemon first resolves open intents this way, before it chooses anything.
   - `unknown` blocks that deliverable and becomes one point for the T0.
   - A `refused` start is not tried again for the same bundle; a T0 starts it by hand or stages it again. The exception is `max_live_reached`, where nothing was wrong with the bundle (filled in here).
   - A round in which nothing starts writes its reason once, and not again until the reason changes.

**11. A brief that got old.** Staging records the commit of `origin/main` the brief was written on. Today the spec only holds `base_ref`, a name, and `_resolve_start_base_sha` turns it into a commit at the start. Before a start the daemon fetches and compares, because a builder follows a brief that no longer fits without noticing.
   - Stale: a hard predecessor merged after that commit, or a file changed that the brief writes to, names, or that a Python file it writes imports directly.
   - No recorded commit is stale. A failed fetch starts nothing (`fetch_not_recent`); the fetch of the door only warns.
   - The check runs again directly before the door call.
   - A model may later refresh only the sections "Why" and "Current state". Code replaces those two and takes everything else from the old brief byte for byte. Without a valid answer the brief stays stale.

**12. Liveness.** The daemon has a row in `scripts/lib/daemon_register.py`, because a daemon that nobody expects can die unseen.
   - Today a row holds a name, script names, a state and a fixed `expected`. An `active` row must be run by a `KeepAlive` plist in `scripts/launchd/` (`tests/test_daemon_register.py`). The build makes `expected` of this row follow the switch of the project.
   - `measure_daemon_liveness` looks for a process with that script name on the whole machine, so the daemon of another project would count. The heartbeat in the project's own store therefore decides, and the process is only extra evidence.
   - A heartbeat older than three rounds is `stale` in the T0 state and in the health beacon.
   - Each daemon is shown on its own line, also in `t0_index.json`, which now keeps only `overall` (`_slim_health_for_index`). A dead receipt processor and a live worker daemon must read as exactly that.

**13. The account.** Started by launchd, the daemon has no session above it and runs on the default account of the machine. The job file holds no account and no token, because it is a file in a public repository.

**14. The proof is on this project.** The T0 session is closed, the next ready dispatch starts, and the builder delivers a pull request and a report. A second run with a builder that fails shows up as an open outcome. No other project before that. Removing the older forms comes directly after it; removing `vnx pool` also waits for an answer of the operator, because it is a public command.

**15. More than one builder later.** The track `vloot-in-de-fabric` raises the number in this same loop. Its tick in the supervisor is no longer built, because that would be a third form.

## Build contract

New tables and columns in a central database get composite keys over `project_id` (ADR-007). The review of B and C must cite it.

| Part | Files it owns | What others call |
|---|---|---|
| A. Limits | `scripts/lib/machine_limits.py` | `read(project_id: str, now: datetime) -> Limits \| Refusal`; `Refusal(reason: str, detail: str)`; `Limits(max_builders: int, max_load_5m: float, min_free_memory_gb: float, min_free_disk_gb: float, quiet_until: datetime \| None)`; `measure(limits: Limits) -> Refusal \| None` |
| B. Loop, switch, hold, ledger | `scripts/lib/worker_daemon.py`, `worker_daemon_ledger.py`, `deliverable_hold.py`; the table `deliverable_holds` (a migration in `schemas/migrations/` and its row in `schema_manifest.py`) with key `(project_id, deliverable_id, held_at)`; `hold` and `unhold` in `scripts/planning_cli.py`; `vnx daemon` in `bin/vnx`; the key in `config_registry.py`; the argument `admit` of `select`; `--max-live` in `dispatch_cli.py` | `run_round(ctx: DaemonContext, now: datetime) -> RoundResult`; `select(..., admit: Callable[[str], str \| None])`, where a text is the reason to drop; `deliverable_hold.active(state_dir, project_id, deliverable_id) -> Hold \| None`; `worker_daemon_ledger.open_intents(state_dir, project_id) -> tuple[Intent, ...]` |
| C. Stale check | `scripts/lib/brief_freshness.py`; the field `brief_base_sha` in `dispatch_bridge.stage_spec_bundle` and `dispatch_spec.py` (in the spec file, no column) | `assess(spec_file: Path, repo_root: Path, state_dir: Path, project_id: str, main_sha: str) -> str \| None`: the reason it is stale, or `None`; `fetch_main(repo_root: Path) -> str \| Refusal` |
| D. Job, register row, heartbeat | `scripts/launchd/com.vnx.worker-daemon.plist`; the row in `daemon_register.py`; `worker_daemon_health.py`; its lines in `build_t0_state.py` | `beat(state_dir: Path, project_id: str, round_seconds: int, status: str) -> None`; `read_liveness(state_dir: Path, project_id: str, now: datetime) -> dict` with state `running`, `paused`, `off`, `stale`, `absent` or `unknown` |
| E. Proof | one document in `docs/investigations/` with the ledger lines and the pull request | nothing |
| F. Headless daemon goes | the row "Headless daemon" of decision 2 | nothing |
| G. Pool goes | the row "Pool" of decision 2; the status of ADR-018 | nothing |

Order: A and C can run side by side, then B, then D, then E, then F, then G. C owns the staging field and B owns the door flag, so they do not write the same file.

## Consequences

- **What it does not solve.** It starts approved work. It does not plan, review or merge. Without a T0 a finished pull request waits, and a candidate that overlaps it waits too.
- A `ready` deliverable without a staged bundle never starts: `select` accepts one on its metadata, but the daemon needs a bundle that verifies.
- Every brief that was staged before part C is stale, because it has no recorded commit. It must be staged again or started by hand.
- ADR-018 gets status superseded when the pool goes (part G), and not in this pull request.
- **How it is measured:** the time between the end of one builder and the start of the next, and the number of starts that had to be stopped by hand, which must be zero.
- **The way back:** the switch to `off`, or `vnx daemon pause`. After F and G the older forms come back only with a revert.

## Alternatives

- **The headless daemon with another source.** What remains after its folder, its terminals and its leases are gone is a loop with a sleep, and that is the smallest part.
- **The pool with a feeder that fills `queued`.** The feeder would have to choose the work, so it would be this daemon, with a second claim behind it that the door does not know.
- **A hand-kept list of ids in the repository.** It is old as soon as something merges, and it is a second truth beside the state `ready`.
- **Starting from the receipt processor.** A processor that starts work can no longer be restarted without risk, and a dead one would stop both the audit trail and the building.
- **The limits in the configuration register.** They belong to a machine and not to a project, and they must change without a release.
