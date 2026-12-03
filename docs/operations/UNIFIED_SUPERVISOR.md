# Unified Supervisor — Operator Guide

> SUP-PR1 (`cleanup_worker_exit`), SUP-PR2 (`lease_sweep`), SUP-PR3
> (`runtime_supervise`), and SUP-PR4 (`receipt_processor_supervisor`) are all
> on `main`. There is no remaining prerequisite before enabling
> `VNX_SUPERVISOR_MODE=unified` per project.

---

## What it is

The unified supervisor is a thin wiring layer that activates three existing-but-idle
components — `LeaseManager.expire_stale()`, `RuntimeSupervisor.supervise_all()`, and
`cleanup_worker_exit.py` — on a periodic schedule inside the dispatcher's main loop,
and wraps both long-running daemons (dispatcher + receipt processor) in respawn loops
with exponential backoff. In **legacy mode** (the default) none of these components
fire automatically, so existing deployments are unaffected. In **unified mode** the
daemons become self-healing and stale leases clear without operator intervention.

The MC outage on 2026-04-28 had three independent causes:

1. **No periodic TTL sweep** — `terminal_leases.state='leased'` rows accumulated when
   workers exited abnormally.  `LeaseManager.expire_stale()` existed but had no caller.
2. **No dispatcher restart** — `dispatcher_minimal.sh` exited via `set -euo pipefail`
   on an unhandled error.  `dispatcher_supervisor.sh` existed but was not running.
3. **Stale `pending/` re-pickup** — when a worker crashed before the dispatch file was
   moved out of `pending/`, the next dispatcher poll re-picked it, causing duplicate
   runs.  `cleanup_worker_exit.py` (SUP-PR1) is the single-owner fix.

---

## When to enable

Enable `VNX_SUPERVISOR_MODE=unified` when you observe any of these signals:

- The dispatcher exits silently and you need to restart it manually.
- `terminal_leases` rows are left in `state='leased'` after a worker crash.
- A dispatch runs more than once (duplicate re-pickup from `pending/`).
- You need `ps aux | grep dispatcher` to confirm the dispatcher is still alive.

The flag is per-project — enable it in one project without affecting others.

---

## How to enable per project

### Step 1 — set the flag in `bin/vnx`

Open `bin/vnx` in your project root and add:

```bash
export VNX_SUPERVISOR_MODE=unified
```

This is the only required change to enable the in-loop ticks (`expire_stale` every 30s,
`supervise_all` every 60s, `cleanup_worker_exit` on every worker exit).

### Step 2 — stop the bare dispatcher

```bash
kill $(cat .vnx-data/pids/dispatcher_minimal.pid)
```

Wait for the process to exit (`ps aux | grep dispatcher_minimal` returns nothing).

### Step 3 — start dispatcher under the supervisor wrapper

```bash
nohup bash scripts/dispatcher_supervisor.sh \
  > .vnx-data/logs/dispatcher_supervisor.log 2>&1 &
```

The supervisor enforces its own singleton; starting it twice is safe (the second
instance exits immediately).

### Step 4 — start receipt processor under its supervisor wrapper

```bash
nohup bash scripts/receipt_processor_supervisor.sh \
  > .vnx-data/logs/receipt_processor_supervisor.log 2>&1 &
```

Both wrappers use the same respawn pattern: exponential backoff from 2 s → 60 s,
reset after 60 s of stable runtime, SIGTERM → wait 10 s → SIGKILL on stop.

---

## Verification

After starting both supervisors, confirm the system is healthy:

```bash
# Wrapper processes are alive
ps aux | grep dispatcher_supervisor | grep -v grep
ps aux | grep receipt_processor_supervisor | grep -v grep

# Lease sweep firing every ~30 s
cat .vnx-data/state/.last_lease_sweep_ts

# Runtime supervision firing every ~60 s
cat .vnx-data/state/.last_runtime_supervise_ts

# Lease sweep activity
tail -f .vnx-data/logs/lease_sweep.log

# Supervisor restart events (should be rare after initial start)
tail -f .vnx-data/logs/dispatcher_supervisor.log
```

Expected steady-state: `.last_lease_sweep_ts` advances every ~30 s, `.last_runtime_supervise_ts`
advances every ~60 s, and no `RESTARTING` entries appear in `dispatcher_supervisor.log`
unless you deliberately kill the dispatcher.

---

## Rollback

To revert to legacy bare-dispatcher mode:

```bash
# 1. Remove the flag from bin/vnx (or unset it in your shell)
unset VNX_SUPERVISOR_MODE

# 2. Stop supervisor wrappers
kill $(pgrep -f dispatcher_supervisor)
kill $(pgrep -f receipt_processor_supervisor)

# 3. Restart bare daemons as before
nohup bash scripts/dispatcher_minimal.sh > /dev/null 2>&1 &
nohup bash scripts/receipt_processor.sh  > /dev/null 2>&1 &
```

No database schema changes are involved — rollback is instant.

---

## Troubleshooting

### Stale lock prevents supervisor from starting

Symptom: `dispatcher_supervisor.sh` exits immediately with
`another instance is already running`.

```bash
# Check if the PID in the lock is still alive
cat .vnx-data/pids/dispatcher_supervisor.pid
kill -0 $(cat .vnx-data/pids/dispatcher_supervisor.pid) 2>&1

# If the PID is dead, remove the stale lock and PID file
rm -f .vnx-data/locks/dispatcher_supervisor.lock
rm -f .vnx-data/pids/dispatcher_supervisor.pid
```

Then restart the supervisor. The `_clear_stale_dispatcher_lock` function inside
`dispatcher_supervisor.sh` handles this automatically on the next restart attempt
as long as the wrapper itself is running.

### Supervisor PID file exists but wrapper is not respawning

Symptom: `.vnx-data/pids/dispatcher_supervisor.pid` exists, but `ps aux` shows no
matching process, and the dispatcher is also not running.

```bash
# Remove stale state and restart cleanly
rm -f .vnx-data/pids/dispatcher_supervisor.pid
rm -f .vnx-data/locks/dispatcher_supervisor.lock
nohup bash scripts/dispatcher_supervisor.sh \
  > .vnx-data/logs/dispatcher_supervisor.log 2>&1 &
```

### `lease_sweep.log` shows repeated failures

Symptom: `LEASE_SWEEP_ERROR` entries in `.vnx-data/logs/lease_sweep.log`.

Check that `scripts/lib/lease_sweep.py` and `scripts/lib/project_root.py` are
present. Then inspect the error detail:

```bash
tail -40 .vnx-data/logs/lease_sweep.log
python3 scripts/lib/lease_sweep.py --state-dir .vnx-data/state --dry-run
```

### Dispatcher restarts in a tight loop (backoff not resetting)

Symptom: `dispatcher_supervisor.log` shows `RESTARTING (backoff=60s)` repeatedly.

The dispatcher is crashing before `BACKOFF_STABLE` (60 s) elapses. Check the
dispatcher's own log:

```bash
tail -80 .vnx-data/logs/dispatcher_minimal.log
```

The most common cause is a pending dispatch file that triggers an error on every
poll. Inspect `pending/` and move or delete the offending file.

---

## Objective reconcile tick (D4 — advisory-first)

When `VNX_SUPERVISOR_MODE=unified`, the dispatcher prelude fires `_maybe_objective_reconcile`
as the last tick helper. This periodically runs `objective reconcile` against the live
project state so tracks whose PRs merge between manual reconcile calls close automatically.

### Interval

```
VNX_OBJECTIVE_RECONCILE_INTERVAL=900   # seconds between reconcile runs; default 900 (15 min)
```

State file: `.vnx-data/state/.last_objective_reconcile_ts`.
Log: `.vnx-data/logs/objective_reconcile.log`.

### Default mode: CHECK (advisory)

By default the tick runs in CHECK mode — it verifies PR states and reports candidates but does
**not** advance declared phases. This is the safe default: an operator can review the output
in `objective_reconcile.log` or via `vnx objective reconcile --json` before enabling writes.

### Enabling auto-close: VNX_AUTO_CLOSE

To enable automatic phase advancement, set `VNX_AUTO_CLOSE=1` in `bin/vnx`. The tick then
appends `--apply` to the reconcile command and closes CONFIRMED tracks on each run.

**Before setting VNX_AUTO_CLOSE=1**, verify the flip criterion is met:

```bash
vnx objective reconcile-streak --project-id <pid>
```

The flip criterion requires:
- A consecutive streak of at least 7 clean runs (gh=ok, zero unverified, no false-candidate reviews).
- At least one run in the streak has a confirmed candidate with an `ok` operator review.

Record operator reviews with:

```bash
vnx objective reconcile-review <run_id> --reviewer <name> --verdict ok
vnx objective reconcile-review <run_id> --reviewer <name> --verdict false-candidate --note "..."
```

`run_id` comes from the `run_id` field in `reconcile_history.ndjson` or `reconcile_summary.json`.

### Rollback

Unset `VNX_AUTO_CLOSE` (or remove it from `bin/vnx`) to revert to CHECK mode without
restarting the supervisor. The next tick will omit `--apply`.

---

## Architecture summary

```
bin/vnx
  └── export VNX_SUPERVISOR_MODE=unified

scripts/dispatcher_supervisor.sh           ← wrapper (backoff + respawn)
  └── scripts/dispatcher_minimal.sh     ← inner loop
        ├── _maybe_expire_stale_leases()      ← every 30s → scripts/lib/lease_sweep.py
        ├── _maybe_runtime_supervise()        ← every 60s → scripts/lib/runtime_supervise.py
        ├── _maybe_objective_reconcile()      ← every 900s → planning_cli.py objective reconcile
        └── _maybe_cost_ledger_replay()       ← every 60s, in EVERY mode → scripts/cost_ledger_replay.py,
                                                killed after 20s (ADR-043 §6: the spool is no supervision)

scripts/receipt_processor_supervisor.sh    ← wrapper (backoff + respawn)
  └── scripts/receipt_processor.sh     ← inner poll loop

scripts/lib/cleanup_worker_exit.py         ← called by both adapters on worker exit
  ├── LeaseManager.release()
  ├── WorkerStateManager.transition() → exited_clean / exited_bad
  └── dispatch file → completed/ or rejected/
```

State files: `.vnx-data/state/.last_lease_sweep_ts`,
`.vnx-data/state/.last_runtime_supervise_ts`,
`.vnx-data/state/.last_objective_reconcile_ts`,
`.vnx-data/state/.last_cost_ledger_replay_ts`.

Logs: `.vnx-data/logs/dispatcher_supervisor.log`,
`.vnx-data/logs/receipt_processor_supervisor.log`,
`.vnx-data/logs/lease_sweep.log`,
`.vnx-data/logs/objective_reconcile.log`,
`.vnx-data/logs/cost_ledger_replay.log`.

The cost-ledger replay's host is no longer this tick: since the ADR-043 §6 amendment
of 2026-12-03 it is the per-project launchd job `com.vnx.cost-ledger-replay.<project_id>`
(`scripts/launchd/com.vnx.cost-ledger-replay.plist` → `scripts/cost_ledger_replay_job.py`,
every 300 s, killed after 20 s, a `fail` or `stale` `cost-ledger` beacon on a failing
replay). The tick above stays until the dispatcher's tick host is removed.

Full design rationale: private research note, not shipped in the repo (see the
note at the top of this file).
