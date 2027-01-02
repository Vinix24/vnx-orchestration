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

**4. A kept result names its index.** It says when it was measured and for which index. For another index than the one that is read it says nothing, and it counts as `not_measured`.

**5. Every build compares.** The index is on disk first, with `not_compared_yet`. Then the comparison runs in its own process, at most `VNX_STATE_TRUTH_LIMIT_S` seconds, and its result goes into that same index in one atomic write. A comparison that fails never costs the index.

**6. What leaves.** A field that nobody reads leaves. A field without a comparison is named as not measured, and that alone is no reason to remove it.

## Consequences

- A build holds its lock a few seconds longer. No session start waits for it, because that build runs detached.
- `vnx state check` and `vnx doctor` measure again when asked, so they can say `moved` where the kept result says `true`.
- **The way back:** `VNX_STATE_TRUTH_LIMIT_S=0`. The index then says `limit_is_zero`.
