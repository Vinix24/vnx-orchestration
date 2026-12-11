# headless-dispatch-routing

Selects execution targets by task class and registry eligibility. With headless routing enabled, research and documentation synthesis prefer headless targets and can fall back to interactive targets; `coding_interactive` remains restricted to interactive targets.

Background: [Headless run contract](../contracts/HEADLESS_RUN_CONTRACT.md).

## Failure it prevents

Without routing by task class, a coding task could land on a headless target that cannot hold a session, or research work could wait for a busy interactive terminal. `DispatchRouter.route` selects a target from the registry by task class, keeps `coding_interactive` on interactive targets, and returns a `RoutingDecision` that records every choice as a coordination event. When no eligible target exists the decision is unrouted (`selected_target` is None), not a guess. No catalogue row yet.

## Entry points

[`scripts/lib/dispatch_router.py::DispatchRouter.route`](../../scripts/lib/dispatch_router.py).

## Tests

[tests/test_headless_system.py](../../tests/test_headless_system.py).

## Decisions

[ADR-012](../governance/decisions/ADR-012-hybrid-interactive-headless.md)

## Flag

`VNX_HEADLESS_ROUTING`
