# deliverable-retarget-withdraw: Move or end a deliverable without holding its track open

An operator can move a deliverable that has not started to another track, or end it with the terminal state `withdrawn`, each with a required reason recorded in the audit event. A rejected or superseded attempt also ends terminal, so it no longer keeps its track open.

## How

Run `vnx deliverable retarget <dispatch-id> --objective <track> --reason "..."` to move one (add `--include-parked` for a parked target), or `vnx deliverable withdraw <dispatch-id> --reason "..."` to end one that was never built. A failed round (`failed_delivery` or `timed_out`) that is no deliverable is ended with `vnx deliverable end-attempt <dispatch-id> --reason "..." [--replaced-by <dispatch-id>]`; it becomes `expired` and proves no delivery. See `vnx deliverable --help` for the full verb list. Background: [horizon planning](../modules/horizon-planning.md) and the [objective reconcile runbook](../operations/OBJECTIVE_RECONCILE.md).

## Modules

- [Deliverable predecessor](../modules/deliverable-predecessor.md)
- [Horizon planning](../modules/horizon-planning.md)

## Pull requests

Track closed: 2026-10-27 (UTC).

[#2241](https://github.com/Vinix24/vnx-orchestration/pull/2241), [#2255](https://github.com/Vinix24/vnx-orchestration/pull/2255), [#2259](https://github.com/Vinix24/vnx-orchestration/pull/2259), [#2272](https://github.com/Vinix24/vnx-orchestration/pull/2272).
