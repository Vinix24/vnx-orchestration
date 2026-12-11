# merge-door

Runs merge preflight checks, obtains a door permit when required and pins the merge to the checked PR head.
It confirms GitHub's merged state before recording the merge receipt and dispatch-register event.
Background: [enforcement chain](../core/ENFORCEMENT_CHAIN.md).

## Failure it prevents

Without the door, a PR could merge with a gate unread, a head that moved after the checks, or a receipt that never landed. `merge_pr` runs the preflight gates, refuses on missing or unreadable evidence (closed), pins the merge to the checked head with `--match-head-commit`, and confirms GitHub's merged state before it records the receipt. Main refusals: [R-15](../core/safeguards/review-and-merge.md#r-15), [R-16](../core/safeguards/review-and-merge.md#r-16), [R-35](../core/safeguards/review-and-merge.md#r-35), [R-38](../core/safeguards/review-and-merge.md#r-38), [R-39](../core/safeguards/review-and-merge.md#r-39), [R-40](../core/safeguards/review-and-merge.md#r-40), [R-41](../core/safeguards/review-and-merge.md#r-41), [R-42](../core/safeguards/review-and-merge.md#r-42), and 28 more in [review-and-merge](../core/safeguards/review-and-merge.md).

## Entry points

- [`scripts/pr_merge.py::main`](../../scripts/pr_merge.py)
- [`scripts/pr_merge.py::merge_pr`](../../scripts/pr_merge.py)

## Tests

- [tests/test_pr_merge_door_permit.py](../../tests/test_pr_merge_door_permit.py)
- [tests/test_pr_merge_match_head.py](../../tests/test_pr_merge_match_head.py)

## Decisions

[ADR-061](../governance/decisions/ADR-061-deur-afgedwongen.md)

## Flag

—
