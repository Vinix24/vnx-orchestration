# ADR-134 - The truth of a start field is its source, compared on every build

**Status:** Proposed 2027-01-02 (track `state-and-learning-are-true`, A2, dispatch `dlv-c2348e306695`). Accepted when it merges.
**Date:** 2027-01-02
**Cross-refs:** ADR-005 (append-only ledger), ADR-007 (project and state dir together), ADR-063 (unknown is never zero), ADR-087 (configuration).

**Deterministic or model.** All of it is deterministic: counts, times, ids and fixed codes.

## Context

A T0 acts on the fields of `t0_index.json` and `t0_state.json`. The checks on them measured age, and a file of a minute ago with a wrong value is fresh. On 2027-01-01 three fields had been wrong for weeks in five projects. The script that found them ran by hand only.

## Decision

**1. The authority is the source.** Per field that is the source in its row of `docs/operations/STATE_FIELDS.md`. The index and the state are copies. There is no second register.

**2. A comparison counts from the source itself,** never through the function that wrote the field: a fault in that function would agree with itself.

**3. Four results.**

| Result | Meaning |
|---|---|
| `true` | the field says what the source says |
| `untrue` | it does not, and no later change explains it |
| `moved` | the source changed after the build read it, so the difference proves nothing |
| `not_measured` | no answer, with a code |

`moved` and `not_measured` are never shown as true. `moved` alone is no failure, because a busy store always moves.

`vnx doctor` fails on `untrue`. It warns when the comparison as a whole gave no result, and on a `not_measured` field unless its source is not there (`source_absent`, `source_table_absent`) or an older release wrote its record (`record_without_field`). Those two are normal for a project, so the row passes and still gives the count. It is also quiet on `worktrees_not_visible`: the builder leaves a bundle with a worktree out and the comparison cannot see worktrees, so the comparison itself cannot answer, whatever the state of the project. The set is `state_truth.py::QUIET_CODES`. `vnx state check` and its exit codes do not make this difference.

**4. A kept result names its index.** It says when it was measured and for which index. For another index than the one that is read it says nothing, and it counts as `not_measured`.

**5. Every build compares.** The index is on disk first, with `not_compared_yet`. Then the comparison runs in its own process, at most `VNX_STATE_TRUTH_LIMIT_S` seconds, and its result goes into that same index in one atomic write. The setting is per project, 30 without one, at most 600; `0` switches the comparison of a build off (`limit_is_zero`), and a value that is no whole number from 0 to 600 or cannot be read compares nothing (`limit_unreadable`), never the default. A comparison that fails never costs the index.

**6. What leaves.** A field that nobody reads leaves. A field without a comparison is named as not measured, and that alone is no reason to remove it.

## Consequences

- A build holds its lock a few seconds longer. No session start waits for it, because that build runs detached.
- `vnx state check` and `vnx doctor` measure again when asked, so they can say `moved` where the kept result says `true`.
- **The way back:** revert the pull request that added the comparison. `VNX_STATE_TRUTH_LIMIT_S=0` switches it off for the builds of a project.
