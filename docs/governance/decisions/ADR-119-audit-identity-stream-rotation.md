# ADR-119 - One identity block, one event stream per dispatch, and a ledger that rotates per epoch

**Status:** Proposed 2026-12-23 (track `audit-spoor-volledig`, V-0, dispatch `dlv-184f200d8fdd`). Accepted when it merges.
**Date:** 2026-12-23
**Decided by:** the T0, on the inventory of 2026-12-23 and its ten open questions. Decides groups 2 to 4, which ADR-045 left to a later ADR.
**Cross-refs:** ADR-005 (append-only ledger), ADR-007 (project id in every key), ADR-029 (chain epochs), ADR-034 (external anchor), ADR-037 and ADR-046 (gate outcomes), ADR-038 (outcome identity), ADR-045 (one start and one end line), ADR-056 (`unknown` as identity), ADR-063 (unknown is never zero), ADR-081 (event archive), ADR-083 (the tail decides on chaining), ADR-090 (account slots). ADR-112 and ADR-118 belong to other work.

**Deterministic or model.** Everything here is deterministic: closed value sets, a registry lookup, hashes, locks, counts. No model fills, corrects or judges a field.

## Context

The trail must answer for every dispatch: who, for which track, with which model, on which commit, and what the worker did. Checked in the code of 2026-12-23:

- **No line names its track.** None of the six line types carries `track_id`; the door has it in `spec.track_id`. The field `track` is a lane letter that `report_parser.py` derives from the terminal, while `replay_context_assembler.py` looks it up as a horizon track.
- **An abandoned line can name the wrong parent.** `_export_worker_env` puts the parent of dispatch B in the door's environment. `_door_lifecycle_sweep` then runs in that process and may book the end of dispatch A. `_stamp_model_identity` copies the variable onto A's line. Passing the right parent does not help: `prepare_end_line` removes every name in `DERIVED_STAMP_FIELDS`, `parent_dispatch` included.
- **The stream of a run is not one file.** `T0` to `T3` share one live file per terminal. Through the door only gemini, litellm and local-gemma plans still use it, because `_provider_reject` refuses the other non-Claude builders; the legacy route does too. Above 10 MB lines move to `size-rotation-<ts>`, a name without the dispatch id. A second attempt extends the archive of the first. Teardown events arrive after the end line.
- **A chained ledger cannot rotate.** `compact_state.py` refuses it above `RECEIPTS_MAX_RECORDS` (10,000). The ledger of this project holds 65,278 lines (counted by the T0).
- **The limit is not held today either, without a chain.** The only schedule for `compact_state.py` in the repository is `install_nightly_crons.sh`. It names no store, so `resolve_data_dir` picks the `.vnx-data` of the checkout, not the central store. Inferred from the code; the installed schedule was not read.
- **The central mirror does not chain.** `append_record_locked` and its fallback append without reading the tail.

## Decision

**1. The identity block: fixed fields, and a fixed value for "not known".** One pure module, `scripts/lib/identity_block.py`, builds it. It never raises and never guesses.

| Field | Type | Who fills it | Not known |
|---|---|---|---|
| `project_id` | string | the writer, from the store it writes to | `unknown`; the lifecycle types keep refusing an absent one |
| `dispatch_id` | string | the writer | **omitted**, never `unknown` |
| `track_id` | string | the door, from the spec; every later line from the start line | `no-track:<reason>` |
| `parent_dispatch` | string | as `track_id` | `none` when the spec names none, else `unknown` |
| `role` | string | as `track_id` | `unknown`; `identity_unresolved` and `None` are written as `unknown` |
| `provider` | string | see decision 2 | `unknown` |
| `model` | string, registry id | see decision 2 | `unknown` |
| `model_raw` | string | the name before normalisation | `unknown` |
| `model_unresolved` | `true`, or absent | set when `model` is a name but not a registry key | - |
| `writer_sha` | string | the append layer | `unknown` on gate and merge lines |

- **Reasons of `no-track`:** `none-given` (the spec names none), `not-recorded` (no start line, or one from before the block), `no-dispatch` (the line has no dispatch id), `lookup-failed` (the ledger could not be read). A closed set.
- **`dispatch_id` stays omitted**, because it is in `OUTCOME_ID_FIELDS`. With the text `unknown`, two different gate lines would share one outcome id and the second would be refused as a duplicate, for good. A gate line without a dispatch id already goes to `gate_events.ndjson` (`should_route_to_gate_stream`); that stays.
- **An absent model is still refused** where `_validate_model_present` does so today: that report is quarantined and visible. A name the registry does not know is written and flagged, never refused.

*Built by V-6. Proof: a table test per field with the value present, missing, `None`, blank and malformed; an unknown model name keeps its raw text and gets the flag.*

**2. Which line carries what.** R: always written, with the value of decision 1 when not known. O: omitted when not known. -: not on this line.

| Field | start | end | `report_ingested` | gate request | gate result | merge |
|---|---|---|---|---|---|---|
| `project_id`, `track_id`, `parent_dispatch`, `role`, `writer_sha` | R | R | R | R | R | R |
| `dispatch_id` | R | R | R | O | O | O |
| `provider`, `model`, `model_raw` | R, planned | R, ran | R, as reported | R, reviewer asked | R, reviewer that ran | - |
| commit | `base_sha` | `head_sha` or `no_push`, plus `pushed` | - | `commit_sha`, O | `commit_sha`, O | `merge_sha`, O |
| `requested_by`, `requested_by_account`, `requested_target` | R | - | - | - | - | - |
| `events_count`, `events_sha256` or `events_unavailable` | - | R | - | - | - | - |

- On gate lines `track_id`, `parent_dispatch` and `role` describe the dispatch under review; `provider` and `model` describe the reviewer.
- **Later lines read the start line**, never an environment variable: a lifecycle line that of its own attempt, a gate or merge line that of the highest attempt. `report_ingested` keeps provider and model from the report, because that is what it witnesses; the rest comes from its start line.
- **The end line has `model_source`:** `reported` when the harness named its model (`model_resolved`), else `planned`, copied from the start line. A planned model is thus never read as a measured one.
- `schema_version` stays 3 on lifecycle lines and 2 on gate and merge lines.
- A top-level `commit_sha` on the request also enters its dedupe key. A repeated request for a new head becomes a line of its own.

*Built by V-7 (start, end), V-8 (`report_ingested`), V-9 (gates), V-10 (merge). Proof: per writer, one line with every field and one with nothing resolvable; both are appended.*

**3. The parent of a line comes from its own start line.** `_stamp_model_identity` no longer copies `parent_dispatch`, `task_class`, `tier_from` or `tier_to` from the environment onto the three lifecycle types; all four have the same defect. The door passes them to the start line; the end line, also from the sweep, copies them from there. The four names leave `DERIVED_STAMP_FIELDS`, so the intent freezes them. An intent frozen before this change still publishes: it lacks the names, and nothing adds them.

*Built by V-7, which therefore also owns `append_receipt_internals/payload.py` and `append_receipt_internals/lifecycle.py`. Proof: a sweep that abandons A while the environment names the parent of B; A's line names A's parent. And: an old intent publishes.*

**4. `requested_by` names the requester.** It holds the session id of the T0 (`CLAUDE_CODE_SESSION_ID`), and `requested_by_account` the slot of ADR-090: `vnx`, `sm` or `unknown`. Never a path or an address. Both are `unknown` when absent, and the start line is still written. The present value (`terminal:<id>`, `door:<pid>`) names the target and moves to `requested_target`.

*Built by V-7. Proof: with and without a session in the environment; an unreadable account mapping gives `unknown`.*

**5. `head_sha` stays the local head; `pushed` says whether it arrived.** `pushed` is `true` or `false` from the lane's own push result, else the text `unknown`. A failed or skipped push is `false`; an abandoned run is `unknown`. A push that git reports as refused is `false`, a push that broke off (a timeout, a lost connection) is `unknown`. No network call at the exit: it could hang while the lane holds its lock.

*Built by V-7. Proof: a successful, a refused and an unreported push.*

**6. Gate and merge lines get `writer_sha`.** The one stamp site, `stamp_lifecycle`, also stamps `review_gate_request`, `review_gate_result` and `pr_merged`. `writer_sha()` raises when git does not answer. On the lifecycle types that stays a refusal; on these three the line says `unknown`. V-9 builds the stamp for all three, so V-9 lands before V-7 and V-10, which touch the same file or need it.

*Built by V-9. Proof: git does not answer; the gate line lands with `unknown`, the start line is refused.*

**7. An incomplete block is counted, never refused.** Losing the line is worse than a flag. V-14 adds the defect `incomplete_identity`, with the key and the field names.

- Incomplete is: a field of decision 2 missing, the value `unknown`, a `no-track` reason other than `none-given`, `model_unresolved: true`, or an omitted commit on a gate or merge line. `parent_dispatch: none` is complete.
- The cutoff is the merge commit of the last of V-7 to V-10, tested against `writer_sha`. A line without a usable `writer_sha` counts as incomplete; it is never left out as "old" on that ground. History without the field is excluded by time: lines ingested before that merge.
- The count reads gate and merge lines too, although their version is 2, and also `gate_events.ndjson`. Otherwise every gate line without a dispatch id would be missing from the count unseen.
- `learning_ledger_gate.py` refuses on the names in its own `DEFECT_RULES`. The new name does not enter that list.

*Built by V-14. Proof: one case per kind of incomplete, a line before the cutoff, and the learning gate unchanged with a count above zero.*

**8. Every dispatch has its own stream.** The live file is `events/<terminal>/<dispatch_id>.ndjson` on every terminal, as it is now for `PER_RUN_TERMINALS`. Only an event without a usable dispatch id stays in `events/<terminal>.ndjson`.

- **Second attempt.** Attempt 1 has the plain name, attempt k above 1 `<dispatch_id>.attempt-<k>`, live and in the archive; nothing is ever renamed. At the hand-over, after the refusal of a live predecessor, the door archives what the predecessor left live and writes k to `events/<dispatch_id>.attempt`, which every writer and reader follows. If the archiving fails the run starts; if the number does not read back it is refused with `event_stream_attempt_unwritable`. The spec is read before the number is written, and a refusal that certainly leaves no start line of attempt k puts the number back.
- *Changed 2026-12-31 (programme decision 477):* the first design renamed the archive of the previous attempt, and a rename leaves ledger lines with an old name or a run that mixes two attempts.
- **More than 10 MB.** Size rotation moves a run's lines into the run's own archive, in order. `size-rotation-<ts>` remains for the shared file only. The hard limit of 50 MB does the same. When even that archive write fails the stream is still emptied, so the lane does not block, and the new first line is an event `stream_truncated` with the number of bytes lost.
- **Readers** with a hand-built path go through `EventStore`: `report_assembler.py`, `report_extraction.py` and `t0_decision_summarizer.py`. `event_analyzer.py` and `retroactive_backfill.py` read an attempt suffix as the same dispatch.

*Built by V-12, alone in its round. Proof: two interleaved dispatches on `T1` keep all their lines; attempt 2 leaves two files; a run above the threshold has one archive with every line in order.*

**9. The end line proves its stream.** After GOVERN and before the end line is frozen, the lane moves the last live lines into the archive and reads that file.

- **`events_count` is N**, the number of newline bytes (`0x0A`) in the decompressed archive of this attempt at that moment.
- **`events_sha256` is the SHA-256, in lower-case hex, of the decompressed bytes from offset 0 up to and including the N-th newline.** Raw bytes: no parsing, no re-serialising, no key order. An unterminated tail is not covered.
- **Teardown events** come after the end line. They are appended after line N and stay outside, by definition. A checker reads the first N lines and ignores the rest. The line's own `events_path` names the file; the hash decides whether it is the right file.
- **`events_unavailable: <reason>`** replaces both fields: `no_stream`, `archive_failed` or `abandoned`. Never N = 0 for "not read". A failure here never stops the end line.
- The sweep does not hash: it does not own the stream. The file stays readable under its name.

*Built by V-13. Proof: recompute from a plain and a `.gz` archive, before and after teardown events, above 10 MB, and for attempt 1 after attempt 2 has run; one changed byte in the first N lines fails.*

**10. A chained ledger rotates only at an epoch boundary.** The nightly step holds `append_receipt.lock` for the whole operation. L is `RECEIPTS_MAX_RECORDS`.

1. When the open epoch holds L lines or more, append the marker of the next epoch.
2. Archive the oldest closed epoch, whole, when the live file keeps at least L lines without it **and** the epoch holds no unfinished `v3` start. Repeat.

Archiving right after opening an epoch would leave readers of recent lines with one marker. With this rule the live file holds between L and about 2L lines.

- **The archive** is `state/archive/t0_receipts_epoch-<NNNNNN>.ndjson.gz`, the bytes of the epoch from its marker to the byte before the next one; epoch 0 has no marker. `dispatch_legacy_rows.py` finds this name with its present pattern, after the dated archives. It is never deleted by this step.
- **Write order:** archive to a scratch file, fsync, rename, fsync the folder, read back and compare; only then replace the live file. A crash in between leaves the epoch in both places, never in neither. The next run finds an equal archive and finishes. A different archive under that name stops the step with exit 1, and nothing is removed. The present order, live file first, must not be copied.
- **The marker** keeps its fields and gains `prev_epoch`, `prev_epoch_lines`, `prev_epoch_tail_hash` (the entry hash of the last line) and `prev_epoch_sha256` (over the raw bytes of the closed epoch). The last one also binds epoch 0, which has no chain. `append_epoch_marker` fills them, so the seal of HC-3 does too. An epoch followed by a marker without these fields is never archived.
- **An epoch held by an unfinished start** gives exit 1 with its key. The sweep ends every start after its deadline plus 30 minutes, so such a start after 10,000 lines is a fault to look at.
- **An unsealed ledger** keeps the present rotation by lines.

*Built by V-4. Proof: 10,001 chained lines rotate and verify; a crash after the archive rename; a changed archive; a held start; a writer that waits on the lock.*

**11. One reader for archive and live.** `ledger_segments(path)` yields the archives in order and then the live file. The dated archives of before the seal come first; they are read, never verified. It opens the live file **first**: a rotation in between then shows an epoch twice, never not at all. An epoch present in both is read from the live file.

- **`verify_chain(path)` does not change** and speaks for one file. **`verify_ledger(path)`** runs it on every segment and checks each marker against the segment before it: number, line count, tail hash, SHA-256. A missing or unreadable archive is `broken` with `archive_missing` or `archive_unreadable`. A first marker with `prev_epoch_lines: 0` needs none. `audit_chain.py verify`, check C of `fabric_audit.py` and `ledger_health.py` use the new function. The callers that verify another ledger, such as `evidence_bound_gate.py`, keep the old one.
- **A reader that needs a start line** looks in the live file, then in the archives, newest first. `lifecycle_count.py` does so before it reports `end_without_start`; an archive it cannot read makes the count `unmeasured`. `v3_in_flight` needs no archive, because of rule 2 above.
- **The end-line lookup drops the byte offset.** `_end_lines_from_offset` starts at `ledger_offset`, which points past the end after a rotation. The line would then read as not landed, and the intent would never publish. The lookup scans the segments for the key. The field stays in the intent and is no longer used.

*Built by V-4, which therefore also owns `dispatch_lifecycle.py`. Proof: a pair across the cut gives no defect; an intent frozen before a rotation publishes after it; each kind of damaged archive is `broken`.*

**12. The mirror never writes an unchained line into a sealed ledger.** Under the lock of the central ledger it drops the `prev_hash` of the source, reads the tail and lets `append_chains` decide, like any append. A chaining tail gets the line with a fresh link. A tail that is ambiguous, or unchained on a ledger with a marker, is refused; the line stays in `pending_mirrors.ndjson`, visible as mirror debt.

- Dropping the foreign `prev_hash` matters on an unsealed ledger too: one such line makes the tail read as `chaining`, and every later line would chain without a marker.
- The fallback writer in `payload.py` goes away. An import that fails queues the line.
- `project_id: unknown` is no mirror target. Today it resolves to a store with that name.

*Built by V-3. Proof: a mirror into a sealed, an unsealed, an ambiguous and an unknown target; `verify_chain` stays valid in each.*

**13. Order: rotation first, then the seal.** V-3 and V-4 stand in a release that every writer runs, before HC-3 seals the ledger. After the seal there is no way back (ADR-083 decision 5), and a sealed ledger that cannot rotate only grows. HC-3 has two more conditions: a nightly run whose log names the **central** store as `state_dir`, and a live file under 2L lines before the seal. V-4 gives `compact_state.py` an explicit store argument and puts it in the installed schedule. The seal is the last step.

*Proof: the operator's log of that run, and `verify_ledger` right after the seal.*

**14. The field `track` goes away, and is not renamed.** It repeats `terminal`. Its readers move to `track_id` first, and treat a `no-track:` value as no track; then `report_parser.py` stops writing it. Old lines keep it, and no reader translates a letter into a track.

*Built by V-11, after V-8. Proof: the replay prompt finds the goal of a dispatch with a track, and finds none for an old line.*

**15. Not in this track, or smaller than asked.**

- **`dispatch_correction` moves out.** A live lane cannot be booked `abandoned`, except in the milliseconds ADR-045 § 5 names, and the T0 can decide on the report. It is built when a real case is counted.
- **V-5 keeps its hooks on the report.** A `report_ingested` with an `end_outcome_id` looks up its end line. A report that comes before its end line is tried again on the next scan. *Proof: both orders run the hook exactly once.*
- **The pull-request limit is 800 changed lines, 300 for a security path.** V-4, V-7, V-9, V-12 and V-13 need no split.

## What this changes in earlier ADRs

| ADR | Decision there | Now |
|---|---|---|
| ADR-029 § 1 | the marker has four fields; a rotation may open an epoch | four more fields, and the rule for when |
| ADR-029 § 2 | `verify_chain` walks one file | unchanged; `verify_ledger` adds the archives |
| ADR-034 § 1, § 2 | every anchored epoch is in the ledger file, at an absolute line number | stands. An anchored ledger is **not rotated**: archiving an epoch would read as a rollback. `seal_and_commit_origin` writes `anchored: true` on its marker; the nightly step then opens and archives nothing and exits 1 (V-4, with a test) |
| ADR-034 § 4 | one lock, `append_receipt.lock` | unchanged; the rotation takes it too |
| ADR-045 § 3 | the end line is searched from the byte offset of the intent | searched by key over all segments |
| ADR-045 § 8 | `writer_sha` on three types; `track` stays; `requested_by` as built | six types; `track` leaves with V-11; `requested_by` names the requester |
| ADR-081 decision 1 | one archive per id | one per id and attempt |
| ADR-083 decisions 1, 3 | the append reads the tail | the mirror does too |
| ADR-083, writers that refuse | `compact_state.py` refuses a chained ledger | it rotates one at an epoch boundary; the other writers still refuse |

## Consequences

- A start or end line grows by about ten fields. A reader that does not know them is not affected.
- Gate and merge writers read the ledger for one start line. When that fails they write `lookup-failed` and go on.
- Lines written between V-9 and V-7 say `no-track:not-recorded`. The cutoff keeps them out of the count.
- `verify_ledger` reads all archives, so its cost grows with history. It runs in audits, never in an append.
- After HC-3 check D of `fabric_audit.py` turns RED for this project: ADR-034 calls a chained ledger without an anchor `broken`, and `chain_epoch_seal.py` makes none. This ADR does not soften that check.

## The way back

| Part | Way back |
|---|---|
| V-3, V-4 | revert only while no ledger is sealed and no epoch archive exists; after that, fix forward |
| V-6 to V-10 | revert the writers, then V-6. Lines with extra fields stay readable, and a frozen end line holds its own |
| V-11 | a revert brings the field back for new lines only |
| V-12 | revert only with no run in flight; a live file under the new name would be orphaned |
| V-13, V-14 | plain revert; the fields are optional for a reader, and the count only reads |

## Left open

- **HC-3 and the anchor.** The operator chooses before the seal: accept check D as RED, or seal with `audit_chain.py seal` and do without rotation until the anchor can follow an archive. Recommendation: the first, because the size is a daily problem.
- **Worker directory.** It does not exist yet when the start line is written. The location follows from the dispatch id.
- **The stream of an abandoned run** has no hash. Build it when a case needs one.
- Neither the wrong parent nor the broken mirror was reproduced on a live store. The tests of V-7 and V-3 do that first.
