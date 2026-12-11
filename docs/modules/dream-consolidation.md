# dream-consolidation

Consolidates a project's intelligence patterns into a pending review document; applying archive and source-invalidation actions requires the separate approval path. Scheduled and manual cycles share the arm-switch and probe checks, with degraded probe health permitting proposal-only consolidation.

Background: [Dreaming](../intelligence/DREAMING.md).

## Failure it prevents

Without this module the pattern memory either only grows (stale patterns keep being offered to workers) or a background job rewrites it with nobody looking. A cycle only writes a pending review document; the archive and source-invalidation actions run in `approve_cycle`, a separate human-approved step, and a cycle id that could escape the dream state directory is rejected. The cycle is skipped when `VNX_DREAM_SCHEDULER_ENABLED` is off or the injection-effectiveness probe reports an unrecognised health, and a degraded probe only permits a proposal. That an agent never promotes dreaming outcomes is [P-49](../core/safeguards/planning-state-operator.md#p-49). No catalogue row yet for the cycle gate itself.

## Entry points

[`scripts/dream/consolidator.py::run_dream_cycle`](../../scripts/dream/consolidator.py); [`scripts/dream/review_gate.py::approve_cycle`](../../scripts/dream/review_gate.py).

## Tests

[tests/test_dream_consolidator.py](../../tests/test_dream_consolidator.py); [tests/test_dream_approve_invalidates_and_skips.py](../../tests/test_dream_approve_invalidates_and_skips.py).

## Decisions

[ADR-019](../governance/decisions/ADR-019-auto-dream-memory-consolidation.md), [ADR-066](../governance/decisions/ADR-066-dream-liveness-watch.md)

## Flag

`VNX_DREAM_SCHEDULER_ENABLED`
