# deliverable-predecessor

Checks a fire's hard predecessors against project-scoped merge receipts, or T0 acceptance for doc/post outputs. Unreadable evidence remains unknown; a closed delivery split across PRs requires every listed part to have merged from its own branch family.
Background: [subsystem register](../core/SUBSYSTEMS.md).

## Failure it prevents

Without it, a deliverable fires before the one it depends on has merged and builds on code that is not on main. `assess` and `judge` clear a hard edge only on positive proof (a project-scoped `pr_merged` receipt, or T0 acceptance for doc/post outputs); unreadable evidence is `predecessor_unknown`, and a dependency kind other than `soft` counts as hard. It fails closed in `refuse` mode. Rows: [D-37](../core/safeguards/dispatch.md#d-37), [P-56](../core/safeguards/planning-state-operator.md#p-56), [P-57](../core/safeguards/planning-state-operator.md#p-57), [P-58](../core/safeguards/planning-state-operator.md#p-58), [P-59](../core/safeguards/planning-state-operator.md#p-59), [P-60](../core/safeguards/planning-state-operator.md#p-60), [P-61](../core/safeguards/planning-state-operator.md#p-61), [P-62](../core/safeguards/planning-state-operator.md#p-62) and 1 more in [planning-state-operator](../core/safeguards/planning-state-operator.md).

## Entry points
[`scripts/lib/deliverable_predecessor_gate.py::assess`](../../scripts/lib/deliverable_predecessor_gate.py), [`scripts/lib/deliverable_predecessor_gate.py::judge`](../../scripts/lib/deliverable_predecessor_gate.py).

## Tests
[tests/test_deliverable_predecessor_gate.py](../../tests/test_deliverable_predecessor_gate.py).

## Decisions
[ADR-096](../governance/decisions/ADR-096-dependency-per-deliverable-and-blast-radius.md).

## Flag
`VNX_DELIVERABLE_PREDECESSOR_MODE`
