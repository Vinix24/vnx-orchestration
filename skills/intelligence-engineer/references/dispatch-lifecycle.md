# Dispatch Lifecycle

How a dispatch flows through VNX from creation to intelligence injection back into T0.

## The seven stages

```
┌──────────┐   ┌──────────┐   ┌──────────┐   ┌──────────┐
│ 1.CREATE │ → │ 2.APPROVE│ → │ 3.DELIVER│ → │ 4.EXECUTE│
└──────────┘   └──────────┘   └──────────┘   └─────┬────┘
                                                    │
                                                    ▼
   ┌──────────┐   ┌──────────┐   ┌──────────┐
   │ 7.INJECT │ ← │ 6.DECIDE │ ← │ 5.RECEIPT│
   └──────────┘   └──────────┘   └──────────┘
```

## Stage details

### 1. CREATE (T0 stages a bundle)

`vnx dispatch stage ...` writes the bundle and never fires.

**Persists to:**
- `.vnx-data/dispatches/pending/<dispatch-id>/instruction.md` and `dispatch-spec.json`

**Code:** `scripts/lib/dispatch_bridge.py` (`stage_spec_bundle`).

### 2. APPROVE (human gate)

The staged bundle is the gate (ADR-006). `vnx dispatch <dispatch-id> --dry-run` prints the compiled plan and permit and spawns nothing.

### 3. DELIVER (the door starts a worker)

`vnx dispatch <dispatch-id>` compiles the lane, registers and claims the dispatch row, and starts a headless worker in its own worktree. No daemon scans `pending/` and no pane receives anything.

**Persists to:**
- `rc.dispatches` row (registered, then `claimed`) and a `dispatch_attempts` row

**Code:** `scripts/lib/dispatch_cli.py` (`run_dispatch`), `scripts/lib/dispatch_plan.py` (`compile_plan`).

### 4. EXECUTE (worker runs)

The headless worker executes the instruction in its worktree. The event stream is written under `.vnx-data/events/` and archived per dispatch.

**Code:** `scripts/lib/dispatch_envelope.py`.

### 5. RECEIPT (report, then receipt)

The worker writes a report. The lane collects it, and the receipt processor, kept alive by launchd, turns reports into receipts.

**Persists to:**
- `.vnx-data/state/t0_receipts.ndjson` (atomic append via `fcntl.flock`)

Receipt format spec: `docs/core/40_RECEIPT_CONTRACT.md`.

**Code:** `scripts/receipt_processor.sh`, `scripts/append_receipt.py`.

### 6. DECIDE (T0 closes the outcome)

T0 reads the dispatches it still has to decide on and records a decision for each (`docs/core/DISPATCH_RULES.md` §13).

**Code:** `scripts/receipt_query.py` (`open-outcomes`, `decide`); `scripts/check_active_drain.py` drains decided dispatches out of `active/`.

### 7. INJECT (intelligence flows back)

On next SessionStart, `build_t0_state.py` reads central QI + RC, filters by scope match, writes `t0_state.json` with intelligence block.

**Reads:**
- `qi.success_patterns` filtered by `project_id`, `valid_until IS NULL`, `confidence >= 0.7`
- `qi.antipatterns`, `qi.prevention_rules` similarly
- `rc.dispatches` recent + `rc.coordination_events` recent

**Persists to:**
- `.vnx-data/state/t0_state.json` (atomic write)
- `rc.intelligence_injections` row recording what was injected

T0 then reads `t0_state.json` automatically as the SessionStart context.

**Code:** `scripts/build_t0_state.py`, `scripts/lib/intelligence_injection.py`.

## Retention rules per stage

| Artifact | Retention |
|---|---|
| `dispatches/pending/` | until fired or operator-pruned |
| `dispatches/active/` | until completed |
| `dispatches/archive/` | 90 days, then operator decision |
| `rc.dispatches` rows | indefinite (operator may prune for disk) |
| `events/T<n>.ndjson` | per-dispatch ring buffer (truncated post-dispatch) |
| `events/archive/<terminal>/...` | 30 days |
| `t0_receipts.ndjson` | append-only, indefinite |
| `qi.*` learned patterns | until `valid_until` set |
| `qi.code_snippets` | indefinite (operator prunes) |

## Common failure modes & where to look

| Symptom | Likely cause | Look at |
|---|---|---|
| "T0 doesn't have intelligence" | Injection wrote nothing | `rc.intelligence_injections` (empty?) → check scope match in `intelligence_injection.py` |
| "Receipt not archived" | T0 didn't process | `pr_queue_manager.py status`, check incident_log |
| "Dispatch stuck in active" | Lease held by dead worker | `terminal_leases` for stale lease (`expires_at < now`) → janitor process |
| "Events file empty" | Dispatch ended; check archive | `events/archive/<terminal>/<dispatch_id>.ndjson` |
| "Cross-project query returns nothing" | project_id filter mismatch | check `~/.vnx/projects.json` slug vs central rows' project_id |

## Project_id at each stage

The `project_id` is established at CREATE (read from registry by T0) and propagated through every subsequent stage. Stages 1-6 each write rows with `project_id` stamped from the registry-derived value. Stage 7 INJECT filters reads by `project_id` for scope match.

When migration consolidates per-project DBs into central (P4), stages 1-6 already happened locally with project_id stamping; the migration just relocates the rows. Source rows' project_id should be overwritten with the registry's canonical slug at import time (the round-5 fix made this robust against pre-existing values).

## Dispatch chain (parent → child)

For retries / fix-forwards: each new dispatch references its parent via `parent_dispatch`. Walk the chain:

```sql
WITH RECURSIVE chain AS (
    SELECT dispatch_id, parent_dispatch, 0 AS depth
    FROM dispatches WHERE dispatch_id = ?
    UNION ALL
    SELECT d.dispatch_id, d.parent_dispatch, c.depth + 1
    FROM dispatches d
    JOIN chain c ON d.parent_dispatch = c.dispatch_id
)
SELECT * FROM chain ORDER BY depth;
```

For cross-project chains: prefix-rewrite `parent_dispatch` to `<project_id>:<id>` so chains can span projects unambiguously.
