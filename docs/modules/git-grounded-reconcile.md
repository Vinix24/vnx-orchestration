# git-grounded-reconcile

Derives and persists track status from dispatches, dependencies, blockers and merged-PR evidence. Merge evidence combines local event and receipt ledgers with a cached GitHub lookup rooted in the project repository.

Background: [state fabric](../core/STATE_FABRIC.md), [horizon lifecycle](../core/HORIZON_LIFECYCLE.md).

## Failure it prevents

A track's status can drift from what git shows: one merged PR of a five-PR plan marks the track done, a stale row freezes it, or a corrupt delivery kind reads as complete. `reconcile_track` derives the status from dispatches, dependencies, blockers and merged-PR evidence, and fails closed: a store without `track_pr_delivery` is a hold ([P-14](../core/safeguards/planning-state-operator.md#p-14)), one non-complete marking vetoes `done` ([P-15](../core/safeguards/planning-state-operator.md#p-15)), an unknown delivery kind or dependency kind blocks ([P-17](../core/safeguards/planning-state-operator.md#p-17), [P-18](../core/safeguards/planning-state-operator.md#p-18)), and a deliverable stub is ended only on a declared `done` ([P-26](../core/safeguards/planning-state-operator.md#p-26)). A stale row from an unlinked PR is ignored by design ([P-16](../core/safeguards/planning-state-operator.md#p-16)). The close-evidence checks in the sibling reconciler files are P-19 to P-25 in the same chapter.

## Entry points

[`scripts/lib/track_reconciler.py::reconcile_track`](../../scripts/lib/track_reconciler.py), [`scripts/lib/track_reconciler.py::_load_merged_pr_numbers`](../../scripts/lib/track_reconciler.py).

## Tests

[tests/test_track_reconciler.py](../../tests/test_track_reconciler.py), [tests/test_objective_reconcile.py](../../tests/test_objective_reconcile.py).

## Decisions

[ADR-026](../governance/decisions/ADR-026-per-project-store-with-governance-federation.md), [ADR-047](../governance/decisions/ADR-047-tracks-db-enige-planbron.md).

## Flag

—
