# ADR-127: After the accept the routine runs by itself

**Status:** proposed
**Date:** 2026-12-28
**See also:** ADR-133 lets a red CI start a repair round before the accept. This chain does not change: after the accept it still starts no round.

## Context

After T0 accepted a piece of work the rest needs no judgment: wait for CI, ask the reviewers, merge. T0 did that by hand or with shell scripts outside the repository that stop with the session.

## Decision

One chain per accepted PR waits for CI on the pinned head; it never retries, overrides or books an accept. `vnx pr-carry start <pr> --dispatch-id <id>` starts one chain per PR in its own process session, so it outlives the session. It starts only when the last outcome decision of the dispatch in this project is `accept` and the open PR is on the branch `dispatch/<id>`, or, for a later round such as `<id>-r2`, on the branch of its first round. The accept is that of the round named. That head is pinned. `--head <sha>` is required because an accept belongs to the commit T0 read, not to whatever stands on GitHub later.

The steps, in order:

1. **CI** on the pinned head, through the shared snapshot (ADR-120) and the workflow the merge door uses. Built.
2. **Review seats and their warnings.** ADR-128. Built.
3. **Merge.** Built. First the chain books the review obligation of the PR (`gate_obligation_runner.py --no-review`, which starts no reviewer), because the door refuses a PR without one: `obligation_unregistered`. It ends in `ready` with a reason unless `VNX_PR_CARRY_MERGE` is exactly `1`, the class is `low` or `medium`, the size is a plain GO within the limit and no path is a launchd job. Then it calls `pr_merge.py` once, with `--head` on the accepted commit; the `calling` line is in the ledger before that call. An answer it cannot read costs one read of the PR, never a second call. An earlier call of the door that still runs ends the new chain in `merge_unknown`.
4. **Main.** Follows: wait for room on main before the call, and for the CI of the merge commit after it. Until then a merge ends in `merged`.

Every step is a `pr_carry_step` event (ADR-005), written before the step counts as done. The state file holds codes, numbers and ids only.

## What the chain never does

- book an accept;
- close an open item or a deliverable;
- use an `--override` flag;
- start a round;
- try again by itself.

## What a stop means

A stop is an end line with a code. It asks T0 to look; nothing is retried. A project that switched the CI requirement off gets `no_ci`: the chain never goes on without test evidence. An answer it does not know is a stop. A new `start` continues: a step done for the same pinned head is not done again, another head is a new chain.

## Why there is no daemon that restarts a chain

A chain that died did so for a reason nobody has judged. A restarter would be an automatic retry, which the list above forbids, and a second long-running process that can fail on its own. `wait` and `status` report `died`; T0 decides whether to start again.
