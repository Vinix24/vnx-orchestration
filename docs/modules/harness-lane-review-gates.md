# harness-lane-review-gates

Resolves the diff budget shared by the Kimi, GLM and DeepSeek review gates at runtime, with a separate configurable cap for each gate. The default is 800,000 characters; larger values are clamped to the argv delivery ceiling and invalid or non-positive values use the default.

Background: [Provider lanes and review stack](../core/PROVIDER_LANES.md).

## Failure it prevents

A review gate that sends a diff larger than the argv route can carry fails at spawn, and one with no cap at all sends an unbounded prompt to a paid provider. `max_diff_chars` is the one place that resolves the cap per gate: a missing, invalid or non-positive value falls back to the default with a logged warning, and a value above the argv ceiling is clamped, so the result is always bounded and positive and never raises. An unknown gate name gets the default, not "no limit". No catalogue row yet.

## Entry points

[`scripts/lib/gate_lane_contract.py::max_diff_chars`](../../scripts/lib/gate_lane_contract.py).

## Tests

[tests/test_gate_lane_contract.py](../../tests/test_gate_lane_contract.py).

## Decisions

[ADR-008](../governance/decisions/ADR-008-dual-llm-adversarial-review.md), [ADR-042](../governance/decisions/ADR-042-harness-contract.md)

## Flag

`VNX_KIMI_GATE_MAX_DIFF_CHARS`
