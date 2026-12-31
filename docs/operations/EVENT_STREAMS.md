# Event Streams

**Status**: Active
**Last Updated**: 2026-12-31
**Purpose**: Explain the lifecycle of the NDJSON event streams so that operators and future investigators don't misread a missing live file as a broken writer.

---

## One stream per dispatch (ADR-119 decision 8)

Every dispatch writes its own live file, on every terminal:

```
.vnx-data/events/{terminal}/{dispatch_id}.ndjson
```

At the end of the run that file moves into `.vnx-data/events/archive/{terminal}/{dispatch_id}.ndjson`. A move extends the archive the run already has and never replaces it; the live file goes away in the same locked step. No live file means: look in the archive.

- **Shared file.** Only an event whose dispatch id is empty or not one file name goes to `.vnx-data/events/{terminal}.ndjson`. Lines of dispatches that an older version left there stay where they are: no dispatch moves or changes them, and a report still finds them there and puts all lines of its dispatch in the order of their timestamps (`EventStore.run_lines`). This ends when the shared file is emptied (`clear` without a dispatch id) or moved by its size rotation (below): a report does not look in `size-rotation-<ts>.ndjson`.
- **Second attempt.** Attempt k above 1 writes to `{dispatch_id}.attempt-<k>.ndjson`, live and in the archive; attempt 1 has the plain name, and no file is renamed. The door writes k to `.vnx-data/events/{dispatch_id}.attempt` at the hand-over; a file there without a whole number above 1 makes every read and write of that dispatch fail. A report reads the current attempt. An archive from before 2026-12-31 can hold two attempts.
- **Size.** Above 10 MB the lines move to the end of the run's own archive, in order; those of the shared file go to `size-rotation-<ts>.ndjson`. When that keeps failing up to 50 MB the stream is emptied, and its new first line is an event `stream_truncated` with `bytes_lost`.

An archive file can later be compressed in place to `{dispatch_id}.ndjson.gz`. Every reader resolves either form through the helpers in `scripts/lib/event_store.py` (`resolve_archive_file`, `open_archive_text`, `list_archive_files`, `find_archive_file`). When both exist the plain file wins. The `vnx-data-footprint` effectiveness probe measures archive bytes, plain archive bytes past the retention window, salvage bytes and free disk per store.

## Which terminals produce this stream

Only **subprocess-routed** terminals emit an event stream.

- T0 defaults to the tmux adapter and does **not** produce a per-terminal stream unless `VNX_ADAPTER_T0=subprocess` is set.
- T1 / T2 / T3 use the subprocess adapter by default in current configurations, but this is controlled per-terminal via `VNX_ADAPTER_T{n}=subprocess`.
- Terminals routed through the tmux adapter produce no per-terminal NDJSON at all. Their activity is observable via `t0_receipts.ndjson`, `governance_audit.ndjson`, and the receipt pipeline.

## Why one file per terminal was not enough (OI-2115, OI-1869)

Every harness seat run is dispatched on the one terminal `plan-gate`: review-gate seats (`gate_runner`'s harness lane), plan-gate panel seats and deliberation panel seats, the provider lane as well as the claude seat.

Why: until 2026-10-16 every harness seat wrote the one file `events/plan-gate.ndjson`. Two seats that ran at once destroyed each other's streams. The second run's first append archived and cleared the first run's stream (the boundary guard). Its end-of-run teardown archived the first run's later events under its own id and truncated them. The first run's teardown then replaced its own archive with what it wrote last. Measured on deepseek_gate for #2075 and #2076, started five seconds apart: the archive of #2076 held 412 bytes, only its `provider_teardown_worktree` event, and the R6 final-answer reader (`final_answer_verdict`) booked `unavailable`. With one stream per run, seats can run in parallel and each keeps its own final answer.

Every claude dispatch the door sends to the headless lane runs under the one target id `ephemeral` (`dispatch_plan.compile_plan`, D12; the name is `event_store.HEADLESS_LANE_TERMINAL`). Each builder writes its own live file:

```
.vnx-data/events/ephemeral/{dispatch_id}.ndjson
```

and its envelope teardown (`envelope_govern_support._archive_dispatch_events` and `_clear_dispatch_events`, called from `envelope_govern._govern`) moves it into the unchanged archive path `.vnx-data/events/archive/ephemeral/{dispatch_id}.ndjson`, extending an archive the run already has. Why: until 2026-10-17 every builder appended to `events/ephemeral.ndjson`. A builder's start (`SubprocessAdapter.deliver`), its first append and its teardown event each archived and emptied the stream of a builder that was still running (OI-1869, OI-1895, OI-1930). Measured 2026-10-16 in the fire logs of three parallel opus builders: `event_store: dispatch boundary 20261016-cr-b1-r2 -> 20261016-xd-d1-shadow — archived previous dispatch events and cleared live file (end-teardown had not run)`, and twice more.

The dashboard reads a terminal as one lane. `EventStore.list_lanes` adds up the terminal's shared stream and every live run's own stream, and lists each live run under `runs`. The live tail `/api/agent-stream/{lane}` streams all of them in timestamp order (`EventStore.tail_lane`), or one run with `?dispatch_id={id}`. The raw tail `/api/events/stream?terminal={lane}` needs `&dispatch_id={id}` and refuses the request without it, because no run writes the shared file. Archives are listed and readable as before.
Two writers put events under a dispatch id on a terminal where no teardown follows: `decision_executor` (`T0`, the `t0_dispatch` event) and the parent-side worktree reap of a plan-gate seat (`plan-gate-parent`). Each archives its own stream directly after the write (`EventStore.archive_completed_stream`), so it does not stay listed as a live run. A failed archive step is logged and leaves the live file; the outcome of the dispatch or the panel does not change.

## Receipt linkage: the `events_path` pointer (PR #843)

Governed-path receipts (written by `emit_dispatch_receipt`) always carry an `events_path` field that points at the archived event stream:

```
events_path = .vnx-data/events/archive/{terminal}/{dispatch_id}.ndjson
```

Once an archive is compressed, the file at that path is `<events_path>.gz`. Receipts are never rewritten: a consumer that finds no file at `events_path` tries `events_path + ".gz"`.

For multi-provider dispatches, the GOVERN step archives the live stream and records its path on the receipt. The receipt → stream linkage is an explicit data pointer, not a filename convention you have to reconstruct from the `dispatch_id`.

The value is `null` for lanes that produce no per-terminal stream (the tmux adapter, claude headless, claude subprocess) or when the archive step was skipped. Historical: the removed tmux-spawn worker lane's worker-authored completion receipts (written by the worker via the completion command) used to omit `events_path` entirely, the key absent rather than null. Today only the terminal-pinned tmux adapter (T0, unless `VNX_ADAPTER_T0=subprocess`) is left in that no-stream category. For receipts without a stream, the receipt itself, the unified report, and the dispatch register carry the trail.

To walk from a receipt to its events: read `events_path` from the receipt line and open that archive file. To walk the other way, the archive filename already encodes `{terminal}` and `{dispatch_id}`, which match the receipt's `terminal_id` and `dispatch_id`. See `docs/core/11_RECEIPT_FORMAT.md` for the field and ADR-005 for why the linkage is explicit.

## The end line proves the stream (ADR-119 decision 9)

The `dispatch_finished` line of an attempt holds `events_count`, `events_sha256` and `events_path` (relative to the events folder), or `events_unavailable` with the reason. `event_store.check_stream_proof` recomputes the hash over the first `events_count` lines. See `docs/core/11_RECEIPT_FORMAT.md`.

## Historical context

In April 2026 an audit (finding W-2) flagged `T1.ndjson` and `T2.ndjson` as "partially silent" based on observing 0-byte live files between dispatches. A follow-up investigation (OI-AT-6) proved the observation was correct but the interpretation was wrong: the files are ring buffers by design, and events were being durably archived the whole time. This document exists so that future observers don't re-derive the same wrong conclusion.

## Related docs

- [Receipt Pipeline](RECEIPT_PIPELINE.md) — how receipts flow from archived events to the audit trail
- [Receipt Format](../core/11_RECEIPT_FORMAT.md) — the receipt schema, including the `events_path` field
- [Subprocess lane rule](../core/DISPATCH_RULES.md) — how the per-terminal routing is selected
- ADR-005 — Append-only NDJSON ledger (why receipt → stream linkage is an explicit pointer)
