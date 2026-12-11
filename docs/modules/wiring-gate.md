# wiring-gate

Checks new public definitions in a PR diff for callers and can scan a committed Python tree for unused definitions. Unwired definitions in diff mode are advisory unless the gate is required; tree mode also reports files it could not parse.

Background: [gate execution lifecycle](../core/180_GATE_EXECUTION_LIFECYCLE_CONTRACT.md).

## Failure it prevents

Without this module a PR can add a public function that nothing calls, so the code looks finished and does nothing. `analyse_diff` looks for callers of each new public definition in the diff and `check_tree_wiring` scans a committed tree for unused ones and reports files it could not parse. In diff mode an unwired symbol is advisory unless `VNX_WIRING_GATE_REQUIRED` is set; when the caller search itself fails the result is `fail`, not a pass. No catalogue row yet.

## Entry points

[`scripts/lib/wiring_gate.py::analyse_diff`](../../scripts/lib/wiring_gate.py), [`scripts/lib/wiring_gate.py::check_tree_wiring`](../../scripts/lib/wiring_gate.py).

## Tests

[tests/test_wiring_gate.py](../../tests/test_wiring_gate.py), [tests/test_wiring_gate_tree.py](../../tests/test_wiring_gate_tree.py).

## Decisions

[ADR-046](../governance/decisions/ADR-046-een-poortmotor.md).

## Flag

`VNX_WIRING_GATE_REQUIRED`
