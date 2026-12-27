# phantom_guard

Flags a delivery worker's completion claim as phantom when the supplied worktree or pushed-branch diff is empty. Read-only work, review roles and review task classes are exempt; spending tokens does not establish that a deliverable exists. On the envelope lanes a report that declares `blocked`, `failed` or another failure status is no completion claim, whatever the exit of the process was.

Background: [dispatch governance and phantom guard](../core/DISPATCH_AND_INTELLIGENCE_ARCHITECTURE.md#6-govern--the-phantom-guard).

## Failure it prevents

Without it a worker could report success with nothing delivered, and spent tokens would pass for a deliverable. `phantom_guard` flags a completion claim whose worktree or pushed-branch diff is empty; `guard_at_govern` resolves the diff and abstains when it cannot be resolved. Read-only work, review roles and review task classes are exempt. Catalogue rows: [P-70](../core/safeguards/planning-state-operator.md#p-70), [P-71](../core/safeguards/planning-state-operator.md#p-71), [P-72](../core/safeguards/planning-state-operator.md#p-72), [P-73](../core/safeguards/planning-state-operator.md#p-73), [P-74](../core/safeguards/planning-state-operator.md#p-74), [P-75](../core/safeguards/planning-state-operator.md#p-75), [P-76](../core/safeguards/planning-state-operator.md#p-76), [P-77](../core/safeguards/planning-state-operator.md#p-77).

## Entry points

[`scripts/lib/phantom_guard.py::phantom_guard`](../../scripts/lib/phantom_guard.py), [`scripts/lib/phantom_guard.py::guard_at_govern`](../../scripts/lib/phantom_guard.py).

## Tests

[tests/test_phantom_guard.py](../../tests/test_phantom_guard.py), [tests/test_phantom_guard_fix_forward.py](../../tests/test_phantom_guard_fix_forward.py).

## Decisions

none

## Flag

—
