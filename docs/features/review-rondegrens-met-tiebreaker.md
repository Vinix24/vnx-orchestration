# review-rondegrens-met-tiebreaker: A review round cap with a tiebreaker

When a PR reaches the review round cap, one registry model picks the next step instead of the reviews continuing without end: one extra round with a named intervention, back to the plan, or merge with open items. The verdict is recorded, and `mergen-met-OI` lifts only the codex seat's veto on that one head and needs an operator approval.

## How

Run `vnx review cap-verdict --pr <N> --for-dispatch <dispatch-id>`; open a PR that was reviewed before the round ledger with `vnx review rounds open --pr <N> --reason "..."`. See `vnx review --help`. The rules are in [dispatch rules](../core/DISPATCH_RULES.md) (B3) and [ADR-041](../governance/decisions/ADR-041-tiebreaker-bij-de-review-cap.md).

## Modules

- [Plan-gate panel](../modules/plan-gate-panel.md)
- [Merge door](../modules/merge-door.md)

## Pull requests

Track closed: 2026-11-05 (UTC).

[#2301](https://github.com/Vinix24/vnx-orchestration/pull/2301), [#2300](https://github.com/Vinix24/vnx-orchestration/pull/2300), [#2302](https://github.com/Vinix24/vnx-orchestration/pull/2302), [#2306](https://github.com/Vinix24/vnx-orchestration/pull/2306), [#2319](https://github.com/Vinix24/vnx-orchestration/pull/2319).
