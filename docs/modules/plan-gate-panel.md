# plan-gate-panel

Composes a configurable plan-review panel and records its seat verdicts and overall decision.
The default composition starts with one seat and escalates on BLOCK; sensitive paths or the gate profile can require two seats from the start.
Background: [dispatch rules](../core/DISPATCH_RULES.md) and [enforcement chain](../core/ENFORCEMENT_CHAIN.md).

## Failure it prevents

Without the panel a plan could be certified by an empty panel, by one seat when several were required, or by a verdict the plan text spoofed. `run_panel` and `compose_panel` collect seat verdicts and `apply_panel_rule` decides: no results, a missing verdict or a tie never pass (closed). Catalogue rows: [P-35](../core/safeguards/planning-state-operator.md#p-35), [P-36](../core/safeguards/planning-state-operator.md#p-36), [P-37](../core/safeguards/planning-state-operator.md#p-37), [P-38](../core/safeguards/planning-state-operator.md#p-38), [P-39](../core/safeguards/planning-state-operator.md#p-39), [P-40](../core/safeguards/planning-state-operator.md#p-40), [P-42](../core/safeguards/planning-state-operator.md#p-42), [P-43](../core/safeguards/planning-state-operator.md#p-43), and 1 more in [planning-state-operator](../core/safeguards/planning-state-operator.md).

## Entry points

- [`scripts/lib/plan_gate_panel.py::compose_panel`](../../scripts/lib/plan_gate_panel.py)
- [`scripts/lib/plan_gate_panel.py::run_panel`](../../scripts/lib/plan_gate_panel.py)

`VNX_VENDORS` and `VNX_SINGLE_VENDOR` (ADR-131) are read by [`vendor_policy.py`](../../scripts/lib/vendor_policy.py). Under `single`:

- The default and the escalation seat are two models of that vendor with a fresh answered probe. The seats in the yaml are not used; `--panel-seats` with a seat of another vendor is refused (`vendor_not_configured`).
- With one model the run is refused before any model starts: `same_model_not_allowed`, or `reading_not_accepted` when `VNX_REVIEW_SAME_MODEL_GATES` allows it, because the approval `reading.accept` is not built yet. A profile that asks for more than two seats is refused too.
- A seat without a readable verdict is `no-verdict`. Seat and round records get `single_vendor`, `vendor` and `second_is`.

The door and every model start, builders and jobs included, refuse another vendor. The review stack does not follow the keys yet.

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
| writing `01_code_generation` dispatch without `track_id` ("new functionality needs a track"); a `no-track:<reason>` tag lets it through | `plan_gate_track_unlinked` |
| `VNX_OVERRIDE_PLAN_GATE=1` without `VNX_OVERRIDE_PLAN_GATE_REASON` | `plan_gate_override_no_reason` |

The door reads the stored scope only; a path or task class never makes a track architecture.
A `light` track is never refused; a track with a resolved `OI-PLAN` (PASS, REVISE or attest)
passes. `VNX_OVERRIDE_PLAN_GATE=1` counts only with a non-empty `VNX_OVERRIDE_PLAN_GATE_REASON`; it
then waives the refusal and records the code and the reason (`override_reason`) in `waived_guarantees`.
Without a track, the existing track requirement still applies and a waiver names `track_unlinked`
or `no-track:<reason>`. The list includes the optional
feature snapshot, participates in the plan digest, and reaches the receipt under `route_decision.decision`.
