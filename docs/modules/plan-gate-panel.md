# plan-gate-panel

Composes a configurable plan-review panel and records its seat verdicts and overall decision.
The default composition starts with one seat and escalates on BLOCK; sensitive paths or the gate profile can require two seats from the start.
Background: [dispatch rules](../core/DISPATCH_RULES.md) and [enforcement chain](../core/ENFORCEMENT_CHAIN.md).

## Entry points

- [`scripts/lib/plan_gate_panel.py::compose_panel`](../../scripts/lib/plan_gate_panel.py)
- [`scripts/lib/plan_gate_panel.py::run_panel`](../../scripts/lib/plan_gate_panel.py)

## Tests

- [tests/test_plan_gate_one_seat.py](../../tests/test_plan_gate_one_seat.py)
- [tests/test_gate_profile_plan_gate.py](../../tests/test_gate_profile_plan_gate.py)

## Decisions

[ADR-030](../governance/decisions/ADR-030-plan-first-gate-enforcement.md)

## Flag

`VNX_PLAN_GATE_ENFORCE`

The dispatch door follows [ADR-092](../governance/decisions/ADR-092-optionele-features-expliciet.md),
with the P3 rules of track plan-gate-alleen-voor-architectuur on top. An unknown or unreadable mode
reads as `required` (code `plan_gate_enforce_unknown`, with a logged warning). Every rule below blocks
under `required` and warns with the same code under `advisory` (the default until P3b):

| Rule | Code |
|---|---|
| architecture track with an open `OI-PLAN` | `plan-gate-unresolved` |
| `plan_scope` unknown or `metadata_json` unreadable: read as architecture | `plan_gate_scope_unknown` |
| architecture track without `OI-PLAN` and without a resolved record (the door seeds `OI-PLAN` in every mode, but only after this check, in its bookkeeping on a fire, so the first dispatch still gets the code) | `plan_gate_blocker_missing` |
| tracks DB unreadable | `plan_gate_evidence_unreadable` |
| `track_open_items` or `resolved_at` missing (a light track only warns) | `plan_gate_evidence_unsupported` |
| build dispatch without `track_id` whose paths give architecture (`plan_scope.dispatch_rule`) | `plan_gate_track_unlinked` |
| `VNX_OVERRIDE_PLAN_GATE=1` without `VNX_OVERRIDE_PLAN_GATE_REASON` | `plan_gate_override_no_reason` |

A `light` track is never refused; a track with a resolved `OI-PLAN` (PASS, tiebreaker START or attest)
passes. `VNX_OVERRIDE_PLAN_GATE=1` counts only with a non-empty `VNX_OVERRIDE_PLAN_GATE_REASON`; it
then waives the refusal and records the code and the reason (`override_reason`) in `waived_guarantees`.
Without a track, the existing track requirement still applies and a waiver names `track_unlinked`
or `no-track:<reason>`. The list includes the optional
feature snapshot, participates in the plan digest, and reaches the receipt under `route_decision.decision`.
