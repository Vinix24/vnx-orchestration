# ADR-127: After the accept the routine runs by itself

**Status:** proposed
**Date:** 2026-12-28

## Context

After T0 accepted a piece of work the rest needs no judgment: wait for CI, ask the reviewers, merge. T0 did that by hand or with shell scripts outside the repository that stop with the session.

## Decision

One chain per accepted PR waits for CI on the pinned head; it never retries, overrides or books an accept. `vnx pr-carry start <pr> --dispatch-id <id>` starts one chain per PR in its own process session, so it outlives the session. It starts only when the last outcome decision of the dispatch in this project is `accept` and the open PR is on the branch `dispatch/<id>`. That head is pinned. `--head <sha>` is required because an accept belongs to the commit T0 read, not to whatever stands on GitHub later.

The steps, in order:

1. **CI** on the pinned head, through the shared snapshot (ADR-120) and the workflow the merge door uses. Built.
2. **seats.** Built. `evaluate_review_seats` decides; the chain asks every required seat with one `request-and-execute`, at most once per seat and head, one review at a time per project. Stops: `rejected`, `seats_unknown`, `seat_unavailable`, `review_outcome_unknown` (an ask that lost its chain and left no verdict and no run), `head_moved`, `pr_closed`, `head_unknown`, `timed_out`.
3. **warnings.** Built. Every review record on the head is read: a blocking finding is `rejected`; a finding that is not exactly `info`, a required rerun or an unreadable field is `needs_reading`; otherwise `ready`, with the merge door command in the end line.
4. **Merge.** Follows, and is off unless the operator switches it on per project.

Every step is a `pr_carry_step` event (ADR-005), written before the step counts as done. The state file holds codes, numbers and ids only.

## What the chain never does

- book an accept;
- close an open item or a deliverable;
- use an `--override` flag;
- start a round;
- try again by itself.

## What a stop means

A stop is an end line with a code. It asks T0 to look; nothing is retried. A project that switched the CI requirement off gets `no_ci`: the chain never goes on without test evidence. An answer it does not know is a stop. A new `start` continues: CI that passed for the same pinned head is not run again, seats and warnings are read again, another head is a new chain.

## Why there is no daemon that restarts a chain

A chain that died did so for a reason nobody has judged. A restarter would be an automatic retry, which the list above forbids, and a second long-running process that can fail on its own. `wait` and `status` report `died`; T0 decides whether to start again.
