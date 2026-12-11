# ADR-103 - The locked calibration set: what it measures and what it never decides

**Status:** Proposed 2026-12-09 (track `ijkset-reviewstoelen-op-slot`, deliverable I1, dispatch `dlv-ef84812a20a6`). (open: track ijkset-reviewstoelen-op-slot)
**Date:** 2026-12-09
**Cross-refs:** ADR-008, ADR-102, OI-3210, OI-3214.

## Context

Review seats are compared on anecdotes. The 28-10 benchmark showed that a fixed set of heads with a known outcome makes seats comparable, but only if the set cannot be edited quietly and a result cannot turn into a routing change by itself.

## Decision

1. **Case.** A pinned head commit (full sha) of a merged PR. Group A: codex found a fault there. Group B: a second seat found a fault codex passed. Group C: a clean merged head with no known fault. A fault case carries `fault_files`, `fault_lines`, `fault_mechanism` and `mechanism_terms`; every case may carry `known_minor` (true findings that do not block).
2. **Credited detection.** A finding that names a fault file and the mechanism of the known fault, and whose diagnosis a human confirmed as right. A file alone, or a shared term with a wrong explanation, earns no credit.
3. **False alarm.** A `fail` on a group C case without a finding that holds up after a human read it. A fail that names a `known_minor` item or a verified new defect is not a false alarm.
4. **Comparable month.** Two months compare only when the set digest is the same and on the cases completed by both seats in both months; a seat under 80% completed makes the month "not comparable".
5. **Lock.** `benchmarks/reviewer_calibration/v<N>/{cases.json,lock.json}` plus a `CURRENT` pointer. `lock.json` holds a SHA-256 per case and one over the set. `scripts/review_calibration_set.py verify` refuses a changed set at the same version (against `origin/main`), a lower or skipped version, cases and lock changed apart, and a `CURRENT` naming a missing directory.
6. **No production state.** Calibration runs never write production gate state (`rounds.ndjson`, receipts, review-gate obligations).
7. **Informs, never decides.** A result informs the operator. It never changes a seat, a routing rule or a merge by itself.

## Consequences

- The set measures; ADR-008 decides production routing. Closing the DeepSeek-flash exception in ADR-008 stays an operator decision.
- Growing the set (I3) publishes a new `v<N>` directory and moves `CURRENT`; old versions stay for comparison and are immutable once on `main`: the I1 command (`verify`) refuses any change to a version directory that `origin/main` already holds.
- Case data names no person, client or home path; the private-name guard applies to it.
