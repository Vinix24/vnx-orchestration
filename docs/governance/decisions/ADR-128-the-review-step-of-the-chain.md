# ADR-128: The review step of the chain

**Status:** proposed
**Date:** 2026-12-29
**Amends:** ADR-127 (step 2, the end code `ready_for_review` and what a new `start` repeats)

## Context

The chain of ADR-127 ended after a green CI in `ready_for_review`. T0 then waited for the reviewers and read their warnings by hand. The first attempt (#3790) also asked the reviewers and grew too large to review.

## Decision

After CI the chain asks the required seats that nobody asked, waits for the verdicts, reads their warnings, and ends in `ready` or in a stop with a code.

1. **One judge.** The chain reads the seats with `evaluate_review_seats`, the function of the merge door. Nothing else decides which seats are required or filled.
2. **`ready`** needs a verdict that stands at that moment on the pinned head. The last step evaluates the seats again, and reads the head once more right before it says `ready`. A new `start` repeats no CI that passed on this head, but reads seats and warnings again.
3. **The stops** (exit codes: `docs/EXIT_CODES.md`):
   - `rejected`: a review on this head has a blocking finding.
   - `needs_reading`: a finding that is not exactly `info`, a required rerun, or a record or field that cannot be read.
   - `seat_unavailable`: a required seat ended without a verdict that counts, or its verdict is gone.
   - `seats_unknown`: the required seats cannot be established, which is never "no seat needed". `head_unknown`: GitHub gives no readable head or state, also after two more reads 5 seconds apart. A moved head is `head_moved`, a closed PR `pr_closed`.
   - `review_outcome_unknown`: a seat was asked, its run is gone and one more evaluation gives no verdict.
   - `ledger_unreadable`: the claims cannot be read, which is never "nobody was asked".
   - `timed_out`: a seat stayed silent until the limit (`--seat-limit-minutes`, 45 by default). Silent is: no record on this head, or one that is still running.
4. **Waiting is cheap.** The chain looks at the record files every 5 seconds and asks GitHub for the head at most once per 30 seconds, plus once right before a pass. An evaluation fetches the PR for its risk class, so it runs when a record changed and after a read of the head, not at every look.
5. **What is kept.** The state file and the ledger hold codes, gate names and counts. The text of a finding goes, masked, to the terminal and the log only.
6. **`ready_for_review`** in an older state file means "CI green, no review read". It stays readable, asks for T0 (exit 3), and never becomes `ready` by itself: a new `start` goes on to the seats.
7. **A stop is visible.** A chain that stopped or died shows in the start state of T0. A chain that no longer runs is listed in `pr_chains` of `t0_state.json`, and in short in `t0_index.json`.
8. **One ask per seat and head, one seat at a time.** One call of `review_gate_manager.py request-and-execute` asks one seat: the first unfilled seat in the order of the stack, when it is silent and has no claim and no living run. A later seat is asked only when every seat before it is filled and the evaluation after that verdict still requires it. Until seat 1 has a verdict the signal rule requires every seat, but a later seat can turn out not to be needed, and each ask costs a paid review. The `asking` line in the ledger is the claim, written before the state and before the run; not confirmed is `ledger_unwritable` and starts nothing. A claimed seat is never asked again on this head, also after a crash.
9. **A living run is waited for**, whoever started it, also next to an `unavailable` record: a rerun writes its new record at the end. A run that cannot be read counts as living.
10. **One review at a time per project.** The review run itself holds the lock, so it stays taken when the chain dies. The run gets the whole seat limit; over it, the run ends with every process below it. A supervising process between the chain and the run holds that limit, so it also counts when the chain has died. Its exit code and output decide nothing, but a reason code in the output may explain a stop.
11. **`--wait-only`** on `start`: the chain asks nobody and reads no claims; a silent seat is waited for until the limit. For a machine where the reviews have their own queue, and the way on after `review_outcome_unknown` when T0 asks the seat by hand.

## The way back

`vnx pr-carry` is started by hand, so not starting it is enough.
