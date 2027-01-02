# VNX Receipt Pipeline

**Version**: 2.0.0
**Last Updated**: 2026-07-22
**Status**: Active
**Purpose**: How worker output becomes a governed receipt in the NDJSON audit ledger.

A receipt is the record that a dispatch happened and what it produced. Without a receipt, work is invisible to governance. This document describes the two paths a dispatch takes to land a line in `.vnx-data/state/t0_receipts.ndjson`, the shared append primitive both paths write through (ADR-035 §7.1), the query interface T0 reads the ledger with (ADR-035 §5), and the optional integrity layers (`events_path`, hash-chain) on top.

For the receipt schema itself, see `docs/core/11_RECEIPT_FORMAT.md` (v2.0.0 — `verdict{}`, `verification{}`, `warnings[]`, `schema_version`). For the canonical-ledger principle, see ADR-005. For the full v2 redesign, see ADR-035 (Accepted).

## Canonical paths

```
.vnx-data/unified_reports/<dispatch_id>.md        worker report (markdown)
.vnx-data/unified_reports/headless/<dispatch_id>.md   headless review-gate report
.vnx-data/state/t0_receipts.ndjson                receipt ledger (append-only)
.vnx-data/events/archive/{terminal}/<id>.ndjson   archived per-terminal event stream
```

`VNX_STATE_DIR` defaults to `$VNX_DATA_DIR/state`; `VNX_REPORTS_DIR` to `$VNX_DATA_DIR/unified_reports`. The `.vnx-data/` tree is gitignored runtime state — never commit it.

## Two receipt paths, one shared append primitive

VNX has two production lanes that produce receipts. Since ADR-035 §7.1, both funnel through the **same** append primitive — `scripts/lib/append_receipt_internals/idempotency.py::_write_receipt_under_lock` — not two independent writers each opening the ledger file. This closes a genuine race that predates it: Path 1 used to open `t0_receipts.ndjson` itself and take its own `flock` on that file handle, while Path 2 took an exclusive lock on a separate lock file (`append_receipt.lock`). Two different locks meant a concurrent Path-1 write and Path-2 write could each read the same hash-chain tail and fork the chain even if both honored the hash-chain switch (now `VNX_HASH_CHAIN_REQUIRED`). Routing both through one lock file, one validator call, and one chain-stamping code path closes that by construction — there is exactly one place a receipt is written, not two implementations kept in sync by convention.

- **Path 1 — governed dispatch envelope** (`scripts/lib/governance_emit.py::emit_dispatch_receipt`, subprocess/multi-provider lanes). Builds its receipt dict, then calls the shared primitive.
- **Path 2 — report-on-disk → receipt processor** (`scripts/append_receipt.py` → `append_receipt_internals/payload.py::append_receipt_payload`, interactive/headless lanes). Calls the same shared primitive.

Both paths also run the same validator (`append_receipt_internals/validation.py::_validate_receipt`) before the write commits — a `warnings[]` shape violation, a missing `event_type`, or (for `schema_version >= 2`) a trimmed legacy field on the receipt is rejected identically regardless of which path produced it. See `docs/core/11_RECEIPT_FORMAT.md` §1 for the full v2 field/validation reference.

### Path 1 — Governed dispatch envelope (subprocess + multi-provider)

Subprocess and multi-provider dispatches emit their own receipt inline at the GOVERN step. There is no separate watcher. Two sub-paths share `governance_emit.emit_dispatch_receipt` but differ in write ordering and idempotency behavior.

**Envelope sub-path (`dispatch_envelope.py` — subprocess / tmux lane)**

```
worker runs (subprocess / tmux lane)
        ↓
envelope GOVERN step
        ↓
emit_unified_report   →  .vnx-data/unified_reports/<dispatch_id>.md   (report first)
        ↓
_receipt_exists_for_dispatch() dedup check
        ↓
emit_dispatch_receipt →  .vnx-data/state/t0_receipts.ndjson           (receipt second, skipped if already present)
```

Report is written first so the receipt can carry the `report_path` linkage. `dispatch_envelope.py` checks whether a receipt already exists for the `dispatch_id` before writing (`_receipt_exists_for_dispatch`), making this sub-path idempotent against double-emit.

**Multi-provider sub-path (`provider_dispatch.py`)**

```
worker runs (provider lane)
        ↓
archive event stream → .vnx-data/events/archive/{terminal}/{dispatch_id}.ndjson
        ↓
emit_dispatch_receipt →  .vnx-data/state/t0_receipts.ndjson           (receipt first)
        ↓
emit_unified_report   →  .vnx-data/unified_reports/<dispatch_id>.md   (report second)
```

The receipt is written before the report. `report_path` is pre-computed as a deterministic string (`unified_reports/<dispatch_id>.md`) so the linkage is valid even though the file is written afterward (`provider_dispatch.py:480-482`). `emit_dispatch_receipt` is called unconditionally on this path — no dispatch-level dedup check is applied, so duplicate GOVERN calls can produce duplicate ledger lines.

Both sub-paths: the receipt write (via the shared append primitive) is fail-closed (raises on `OSError` rather than silently losing the receipt). The multi-provider path stamps `events_path` on the receipt (see below); the subprocess and tmux lanes leave `events_path` null.

This is the lane to know about when working on dispatch infrastructure or the subprocess adapter.

### Path 2 — Report-on-disk → receipt processor (interactive + headless)

Interactive workers and headless review gates write a markdown report to disk; a long-running processor converts it to a receipt. This is the "report → receipt processor → ledger" flow the project CLAUDE.md describes as the mandatory report contract.

```
worker writes report   →  .vnx-data/unified_reports/<dispatch_id>.md
        ↓
receipt_processor.sh detects the new report (monitor mode, timestamp cutoff)
        ↓
report_parser.py parses the markdown into receipt JSON
        ↓
append_receipt.py appends to t0_receipts.ndjson  (idempotent, lock-serialized)
        ↓
rp_delivery.sh moves the receipt through the outbox (pending/ → processed/); no pane push
```

- `scripts/receipt_processor.sh` watches `VNX_REPORTS_DIR` (and `VNX_REPORTS_DIR/headless`) for new reports. Each poll computes the age cutoff once and uses the existing `RP_PYTHON` interpreter to select regular, non-hidden `*.md` files from both directories with mtime **at or after** that cutoff. Monitor uses the watermark (24-hour fallback); catchup uses `MAX_AGE_HOURS`; manual uses the watermark when available, otherwise that window. Every candidate still passes `should_process_report` with the same cutoff, including its hash dedup check. Other callers retain their own cutoff lookup.
- The poll emits one `Skipped N too-old report(s) this cycle` summary for prefilter exclusions. Missing directories count as empty; unscannable directories and entries whose stat fails are skipped and counted in `_SPR_POLL_SCAN_ERRORS` each cycle. Each distinct directory/entry and error type logs at ERROR once per process. Readable reports, the scheduled converter scan, outbox retry, and both heartbeat writes continue. Any unscannable directory holds the Bash watermark for that cycle so older reports remain eligible after recovery. A missing completion marker (Python crash or truncated output) still aborts the cycle visibly. The heartbeat schema stays unchanged because its contract test enforces the exact key set; scan counts are not exposed by the liveness reader. `last_cycle_seconds` remains unchanged.
- Flood protection (`check_flood_protection`, `scripts/lib/receipt_processor/rp_dedup.sh`): above `VNX_FLOOD_THRESHOLD` queued reports the processor writes `FLOOD DETECTED!` at ERROR to `$VNX_STATE_DIR/receipt_processing.log` and creates `receipt_flood.lock`. That is the whole alert: no tmux pane is touched (the processor loads no pane library). The heartbeat records the lock as `flood_lock`, and `scripts/lib/processor_liveness.py` reads a live processor with the lock (file or field) as `blocked`, which counts as `fail`, so `system_health` is `degraded`. A stopped processor reads `dead` (or `absent`), also never healthy. The T0 session start (`hooks/sessionstart.sh`) reads the same module live and prints one line above `Beacon health` for `dead`, `stalled`, `blocked` or a heartbeat that was not measured, and none for `fresh` or `absent`.
- `scripts/report_parser.py` extracts the receipt fields from the report.
- `scripts/append_receipt.py` performs the append, via `append_receipt_internals/payload.py::append_receipt_payload`, which calls the shared append primitive that also applies hash-chaining when `VNX_HASH_CHAIN_REQUIRED` is enabled through `vnx config set` (see below — as of ADR-035 §7.1, Path 1 goes through the same primitive and the same chain-stamping).
- Delivery to T0 is a pull, not a push. `scripts/lib/receipt_processor/rp_delivery.sh` keeps only the **outbox**: the receipt is persisted to `receipts/pending/` first and then moved to `receipts/processed/`; a retry poller drains anything still pending after a restart. T0 becomes aware of receipts through `open_outcomes` (`scripts/receipt_query.py open-outcomes`, `docs/core/DISPATCH_RULES.md` §13): a dispatch without an outcome a T0 decided on (reject, investigate, only evidence, or still in `dispatches/active/` without one) stays on that list until a T0 decides.
- The contract check of a `report_ingested` line waits for a successful end line of the same project, dispatch and attempt. The pattern adoption does not run for such a line yet, only for a legacy `task_complete`. `scripts/lib/receipt_end_hooks.py` reads the ledger forward at the end of every scan and runs what is due; `$VNX_STATE_DIR/receipt_end_hooks.json` holds the byte position, the open attempts and the marks of closed ones, in one atomic write. The first run starts at the end the ledger had when the processor started (logged once), so older dispatches are not checked. A compacted or replaced ledger is read again from the start. The check is done once `verify_claims.py` gives a verdict (`pass`, `fail` or `no_contract`); an error is tried again on the next scan, at most five times. A finished, failed, exhausted or overdue attempt (no end line 4.5 hours after its report was read) stays as a mark for 30 days, so it never runs again. When the state file cannot be read or written, or the ledger is missing or has a corrupt line, nothing moves or runs and the log has one WARN per reason; after the repair the next scan goes on from the same position.
- `scripts/report_watcher.sh` is **deprecated** (it exits 0 immediately); `receipt_processor.sh` is the single watcher.

Headless and CLI flows write the ledger line regardless of any tmux pane; `open_outcomes` is how T0 learns what to look at (`docs/core/DISPATCH_RULES.md` §13).

## The mandatory report contract

Every agent and worker writes a unified report on completing a task. The report is what enters the governed audit trail:

```
report on disk → receipt processor → t0_receipts.ndjson
```

Reports must carry the required headings (`## Summary`, `## Changes`, `## Verification`, `## Open Items`) and a `Dispatch-ID`. The contract is enforced by `scripts/lib/report_body_contract.py` and validated by `scripts/validate_report.py` / `scripts/guardrails/verify_report_schema.sh`. A report missing the contract produces no clean receipt — the work has no audit record.

## The query interface (ADR-035 §5)

`scripts/receipt_query.py` is how T0 and tooling read the ledger, replacing the tmux pane-paste push. Every subcommand tolerates a mixed v1/v2 ledger — a `schema_version`-absent line is read as v1, never a crash.

```bash
scripts/receipt_query.py open-outcomes --state-dir <dir> [--project-id <id>] [--limit N] [--json]
scripts/receipt_query.py decide     <dispatch_id> accept|reject --reason <why> --state-dir <dir> [--project-id <id>] [--json]
scripts/receipt_query.py by-dispatch <dispatch_id> --state-dir <dir> [--project-id <id>] [--json]
scripts/receipt_query.py by-pr      <pr_id>        --state-dir <dir> [--project-id <id>] [--json]
scripts/receipt_query.py since      <ISO8601>       --state-dir <dir> [--project-id <id>] [--json]
scripts/receipt_query.py by-track   <track_id>      --state-dir <dir> [--project-id <id>] [--json]
scripts/receipt_query.py digest     --state-dir <dir> [--window 24h] [--max-age-days 7] [--project-id <id>] [--json]
scripts/receipt_query.py reconcile-oi-pending --state-dir <dir> [--max-age-days 7] [--project-id <id>] [--json]
```

Every subcommand resolves its project the same way: `--project-id`, else derived from `--state-dir`, else `VNX_PROJECT_ID`, else it exits 2 with an error. There is no default project.

- **`open-outcomes`** — the dispatches of this project without an outcome a T0 decided on (`scripts/lib/open_outcomes.py`): a `reject`, `investigate` or `unknown` outcome in the ledger since `OPEN_OUTCOMES_EPOCH`, and a dispatch still in `dispatches/active/` that the drain leaves standing (no receipt past 1h, no outcome of its own, a failure). Stateless: nothing is consumed, two readers see the same list. It replaced the byte-cursor `pull` (fabric-state-herstel D4b).
- **`decide`** — appends a T0 decision (`outcome_decision`, with `project_id`) to `t0_decision_log.jsonl` through `t0_decision_log.write_decision` (append under `flock`). The last decision per dispatch in file order counts; the active-drain moves a decided dispatch out of `dispatches/active/`.
- **`by-dispatch`** — thin wrapper over `receipt_provenance.find_receipts_by_dispatch`.
- **`by-pr`, `since`** — linear scan with a predicate over `pr_id`/`timestamp` (both are plain fields on every line already; no new index or SQLite projection — ADR-035 §8 non-goal at current ~8k–13k lines/ledger scale). Both also read `gate_events.ndjson`, where a verdict without a dispatch id lands, name the file per line (JSON: `sources`), and exit 1 when either file cannot be read; `by-pr` falls back to `pr_number` for a line without `pr_id`.
- **`by-track`** — **not** a linear scan: the receipt carries no `track_id` field (that would reintroduce the anti-pattern §4 of ADR-035 removed for `session{}`). Instead a two-step join reusing existing code: `tracks.get_recent_receipts`'s `SELECT dispatch_id FROM dispatches WHERE track = ? AND project_id = ?` query, then `find_receipts_by_dispatch` per resolved `dispatch_id`.
- **`digest`** — verdict counts (`accept`/`investigate`/`reject`/`unknown`) over `--window` (default `24h`), the top `warnings[]` codes sitting at `destination: "counted"` with running totals, an `oi_pending_unresolved_count`/`oi_pending_unresolved` tally (dedup-key-joined against the *current* open-items store — never a rewrite of the immutable receipt line), and an `oi_pending_escalated_count`/`oi_pending_escalated` tally of entries already past `--max-age-days` (default 7) — computed over the full ledger regardless of `--window`, since an entry old enough to fall outside the window must still be able to escalate.
  Its `overrides` section (`scripts/lib/override_traces.py`, read-only) lists every override used in the window, newest first, one line per override also when two traces hold it, or a gate receipt and the merge receipt; two gate receipts on different heads are two. It reads `t0_receipts.ndjson`, `review_gates/rounds.ndjson`, `route_decisions.ndjson`, `sidedoor_overrides.ndjson`, `deliverable_predecessor.ndjson`, `blast_radius.ndjson`, `morning_round.ndjson` and `governance_audit.ndjson` (also the legacy `events/` copy). A missing file holds no lines; a file it cannot read whole is listed as unread. An object of an unknown shape whose own time lies before the window is not listed. Not read: the attest override trail (`.vnx-attest/`, in a repository checkout, not in the state dir). `reproductions.ndjson` holds no override and is not read here: it is the ledger of the independent reproductions, joined to the receipt on `project_id` and `dispatch_id` (ADR-126).
- **`reconcile-oi-pending`** — scans the ledger for unresolved `oi_pending` warnings and retries `open_items_manager.add_item_programmatic` per entry using the preserved dedup key (`code`). A real failure is counted in `failed` (never a bare swallow) and an entry still failing past `--max-age-days` is reported as `escalated` — the same threshold `digest`'s escalation count reads, so a standing failure stays visible every time either command runs.

Every T0 cycle's step 0 is `open-outcomes` (`docs/core/DISPATCH_RULES.md` §13), followed by `digest` for the rollup and, on the same cadence, `reconcile-oi-pending`.

## `events_path` — receipt → event-stream linkage (PR #843)

The multi-provider GOVERN path archives the live per-terminal event stream and records its path on the receipt:

```
events_path = .vnx-data/events/archive/{terminal}/{dispatch_id}.ndjson
```

Governed-path receipts (written by `emit_dispatch_receipt`) always carry `events_path`; the value is `null` for lanes that produce no per-terminal event stream (tmux, claude subprocess) or when the archive step was skipped. Tmux worker-authored completion receipts (written by the worker via the completion command) omit `events_path` entirely — the key is absent, not null. The live `.vnx-data/events/T{n}.ndjson` is a ring buffer truncated after each dispatch — the durable copy lives in the archive directory keyed by `dispatch_id`. See `docs/operations/EVENT_STREAMS.md`.

## Hash-chain integrity (ADR-023, experimental opt-in)

`vnx config set VNX_HASH_CHAIN_REQUIRED 1 --approval-id <approval-id> --reason "<why>"` enables an experimental hash-chain on receipt appends for the current project; add `--global` for the global value. Seal an existing unchained ledger before enabling it (ADR-029). **As of ADR-035 §7.1, both write paths honor the flag identically** — the shared append primitive (`_write_receipt_under_lock`) is the one place that checks it and stamps `prev_hash`, under the one lock file both Path 1 and Path 2 now share. This closes what was previously documented as a gap ("Path 1 does NOT chain, full per-path enforcement DEFERRED to 1.0.1") — that deferral is done, not by teaching Path 1 its own chain-awareness in isolation, but by removing the second independent writer entirely. Default is still OFF. See ADR-023.

**The central mirror** copies a receipt from another store, such as a worktree's, to the central ledger of its project (`payload.py` → `dual_writer.append_record_locked`). It drops the source's `prev_hash` and lets the central tail decide, like any append (ADR-119 decision 12). An ambiguous or unreadable tail, or an unchained tail behind an epoch marker (`sealed`), refuses the line: it waits in `pending_mirrors.ndjson` beside the source ledger, and the warning `central_receipt_mirror_pending` names the ledger and its state under `refused`. A receipt with `project_id: unknown` is not mirrored.

**Rotation.** The nightly `compact_state.py --state-dir <store>/state` keeps an unsealed ledger at 10,000 lines and puts the rest in a dated archive. A line ends at `\n` only, so a record with a raw U+0085, U+2028 or U+2029 stays whole. A chained ledger rotates per epoch (ADR-119 decision 10), with the append lock held: when the open epoch holds 10,000 lines it appends the next `chain_epoch_start` marker, which carries the line count, tail hash and SHA-256 of the closed epoch, and it moves the oldest closed epoch whole to `state/archive/t0_receipts_epoch-<NNNNNN>.ndjson.gz` once 10,000 lines stay without it. The archive is read back before the live file changes, so a crash leaves the epoch in both places and the next run finishes. The step moves nothing and exits 1, with the event named here, for an unfinished `v3` start (`receipts_epoch_held`, with its key), an anchored ledger (`receipts_anchored_ledger`), a git that does not say whether it is anchored (`receipts_anchor_unknown`), an epoch its marker does not vouch for (`receipts_epoch_not_bound`) and another archive under the same name (`receipts_archive_differs`); `--dry-run` says what it would do. An anchored ledger never rotates, because the anchor check reads the live file only. Two things say that it is anchored: a line in the ledger (a marker with `anchored: true`, or the `chain_epoch_anchored` entry that the anchoring seal appends for an epoch opened without it), and `governance/chain-origin.ndjson` on `origin/main`. Before it opens or archives an epoch, the step asks the checkout that `compact_state.py` stands in, after a fetch and without the append lock; that checkout must be of the store's project, else the answer is not known. A step with nothing to do makes no git call. `ledger_segments` gives a reader the archives and the live file, so the lifecycle count, the receipt coverage, the end line and the start line give the same answer before and after a rotation (the start line opens an archive only when the live file has none); an archive that cannot be read is `unmeasured`, `skipped_unverified` or a failed lookup, never "nothing found". `audit_chain.py verify` checks them all with `verify_ledger`; never delete an epoch archive, because the chain is then `broken` (`archive_missing`). **The way back:** revert the code only while no ledger is sealed and no epoch archive exists; after that, fix forward.

## Downstream consumers

Once receipts are on disk, deterministic tooling reads the ledger:

- **Cost metrics** — `scripts/cost_tracker.py` / `vnx cost-report` aggregates receipts by model, terminal, and provider into `.vnx-data/state/cost_metrics.json`. Static pricing table, no external billing API; missing fields counted as `unknown`.
- **Quality intelligence** — receipt `findings`/`risk` (v1) or `verdict{}`/`warnings[]` (v2) feed the quality projections; `cqs_calculator.py` reads `verdict{}`/`warnings[]` first, falling back to the pre-v2 `quality_advisory{}` only when replaying a receipt that predates the cutover.
- **Audit chain** — `scripts/audit_chain.py` verifies integrity when chaining is enabled.
- **T0 cycle step 0** — `open_outcomes` (see "The query interface" above) is the default way T0 becomes aware of receipts that need a decision (`docs/core/DISPATCH_RULES.md` §13).

## Troubleshooting

### No receipts appearing

```bash
# Is the processor running?
pgrep -af receipt_processor

# Recent reports vs recent receipts
ls -lt .vnx-data/unified_reports/*.md | head -5
tail -5 .vnx-data/state/t0_receipts.ndjson | jq -r '.dispatch_id + " " + .status'

# Pending (undelivered) receipts in the outbox
ls .vnx-data/receipts/pending/ 2>/dev/null
```

Common causes: processor not running; report predates monitor-mode startup (use catchup mode); report fails the contract (run `scripts/validate_report.py <report>`).

### Receipt written but T0 did not see it

There is no pane push: T0 reads `open_outcomes` instead: `python3 scripts/receipt_query.py open-outcomes --state-dir <state-dir>` (rationale: `docs/core/DISPATCH_RULES.md` §13). If receipts are on disk (`tail .vnx-data/state/t0_receipts.ndjson`) but T0 shows nothing, check `open_outcomes` before suspecting the pipeline — the audit write already succeeded.

### Unresolved project identity

Receipt stamping uses `resolve_stamp_project_id`, anchored to the destination
store. A canonical store layout, `.vnx-project-id` marker, or `VNX_PROJECT_ID`
must supply an agreeing project identity; there is no guessed `vnx-dev`.
An unresolved converter report remains in place without either processed
watermark. The scan counts an error, logs `project_id_unresolved` with the
report path, and records that reason in the converter health beacon's
`details.errors` and `skip_metrics.ndjson` for `vnx doctor` (context
`receipt_processor`). Once the source is available, the next scan retries
the same report. A dry run reports the error without writing the counter.

### Stranded reports — refused for a missing/invalid model

`append_receipt_internals/validation.py::_validate_model_present` fail-closed
refuses (`AppendReceiptError` code `missing_model` / `invalid_model_shape`)
any dispatch-lane report whose resolved `model` is absent or a sentinel
value (`"unknown"`, `"none"`, ...). Unlike a malformed report, this is never
auto-retried into success: nothing re-derives the model on its own. The
verdict depends on the report's bytes only, so the converter does not keep
the file in the scanned directory: on the first refusal it moves the report
to `<state_dir>/receipt_deadletter/` (an `INDEX.txt` line with reason code
`missing_model`, shared with `rp_deadletter.sh`) and records its hash in the
Bash watermark (`processed_receipts.txt`). Before that, the refused report
stayed in `unified_reports/`, was refused again on every scan, and held both
beacons below at `fail` for as long as it lay there (15 reports, 07-09 to
08-09), which hid the next new refusal behind an alarm that was already on.

Quarantine is not deletion. The report stays readable. To book it, add a
verified model to the file and copy it back into `unified_reports/`: the new
bytes have a new hash, so the watermark entry does not shadow it. Copying it
back unchanged does nothing. `--dry-run` moves nothing. A caller that gives
the converter no state dir (`convert_report_to_receipt` without
`receipts_file`) leaves the report where it is for the next directory scan.

The converter's own health beacon (`health/report_to_receipt_converter.json`)
carries `details.rejected_count` (an integer, per scan) AND, as of F1-3
(20260906-f13-gestrande-rapporten), `details.rejected` — a history of
`{dispatch_id, file, reason, rejected_at}` per rejection, accumulated across
scans and capped at 200 entries (oldest evicted). A bare count with no name
attached is not actionable; read `details.rejected` first to see WHICH
reports were refused before reaching for the recovery tool below.

```bash
jq '.details.rejected' .vnx-data/health/report_to_receipt_converter.json
```

Because the refused report is gone from the next scan, the beacon cannot
derive its status from the scan alone. Both beacons (`report_to_receipt_converter`
and `receipt_conversion_rejections`) stay at `fail` while the history holds a
refusal younger than `REJECTION_ALARM_WINDOW_SECONDS` (24 hours,
`receipt_conversion_rejection_beacon.py`), also when the same scan booked
another receipt. After that they return to `ok`; the history stays in
`details.rejected`. `receipt_conversion_rejections` reads the same history
with the same rule (`details.recent_rejected` names the reports holding the
alarm), so the two never disagree about the same scan.

The converter beacon is also `fail` when the scan itself left a report without
a receipt: `details.error_count > 0` (including a report that cannot be read),
or `details.retried_malformed_count > 0` (a malformed report still in the
scanned directory), whatever else was booked. It returns to `ok` on the first
scan without them, unless one of the other conditions holds.
`details.errors` names the errored reports.

`scripts/restore_stranded_reports.py` recovers reports still lying in
`unified_reports/` (those stranded before the quarantine existed). It does not
read `receipt_deadletter/`. It restores them ONLY when a real model can be
VERIFIED, never guessed or defaulted:

```bash
# Scan only — lists every stranded report and its candidate source (or
# "UNRESTORABLE" when none exists). Makes no changes.
python3 scripts/restore_stranded_reports.py --list

# Restore + book receipts for every report a source was found for.
python3 scripts/restore_stranded_reports.py --apply
```

Verified sources, tried in this fixed order — the first hit wins:

1. the dispatch's own `dispatch-spec.json` (`model`/`provider`);
2. an earlier ledger receipt for the same `dispatch_id` that carries a real
   `model` (any `event_type` — not scoped to a specific one, since the
   canonical dispatch-lifecycle events this might suggest do not occur in
   practice; see the module docstring for the measurement);
3. the report's own frontmatter `model:`/`provider:`, or a bullet-form
   `- Model: x` line the converter's own parser does not recognise (it only
   reads `**Model**:` bold fields).

A report with no verifiable source in any of the three is listed
UNRESTORABLE and is never touched — no default, no guessed value, ever.

Restoring never rewrites a report's existing bytes: it only APPENDS a
`## Restored identity` section at the end (which source, and when), after
the receipt has been booked with `identity_restored: true`. The resulting
receipt still goes through every OTHER fail-closed check the converter
itself applies (branch-on-origin, body contract, ...) — supplying the model
unblocks the model check specifically, it does not bypass the rest of the
pipeline, so a restored report can still legitimately land as `task_failed`
if e.g. its branch was since deleted from origin. Re-running `--apply` on an
already-restored report is a no-op (the `## Restored identity` marker is
checked before anything else runs) — safe to run repeatedly, e.g. after
fixing one more `dispatch-spec.json` by hand.

### Verify ledger integrity

```bash
python3 scripts/audit_chain.py verify .vnx-data/state/t0_receipts.ndjson
python3 scripts/audit_chain.py walk   .vnx-data/state/t0_receipts.ndjson | tail -20
```

## See also

- ADR-005 — Append-only NDJSON ledger as the canonical audit surface
- ADR-023 — Receipt hash-chain (`prev_hash`, three-state verify)
- ADR-035 — Receipt v2 redesign: shared append primitive (§7.1), query interface (§5), warning-destination rule (§6)
- `docs/core/11_RECEIPT_FORMAT.md` — receipt schema (v1 + v2 fields, `events_path`, `prev_hash`)
- `docs/core/DISPATCH_RULES.md` §13 — open outcomes (T0 cycle step 0)
- `docs/operations/EVENT_STREAMS.md` — per-terminal event streams and the `events_path` linkage
- `scripts/lib/governance_emit.py` — `emit_dispatch_receipt` (Path 1)
- `scripts/receipt_processor.sh`, `scripts/report_parser.py`, `scripts/append_receipt.py` — Path 2
- `scripts/lib/append_receipt_internals/idempotency.py::_write_receipt_under_lock` — the shared append primitive both paths write through
- `scripts/receipt_query.py` — the open-outcomes/decide/by-dispatch/by-pr/since/by-track/digest/reconcile-oi-pending interface
- `scripts/restore_stranded_reports.py` — recovers reports fail-closed refused for a missing/invalid model (verified sources only, never a guessed value)
- `scripts/lib/report_body_contract.py` — the mandatory report contract
