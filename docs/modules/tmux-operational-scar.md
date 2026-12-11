# tmux-operational-scar

The tmux adapter resolves terminal panes and provides delivery, capture, health checks and pane lifecycle operations. Claude dispatch planning selects the headless subprocess lane; the retained adapter is not its default transport.

Background: [runtime state and terminal observations](../core/131_RUNTIME_STATE_MACHINE_CONTRACT.md).

## Failure it prevents

Without this module the tmux delivery lessons (a pane that is gone, a keystroke that does not land, an unhealthy pane) would be relearned per caller, and a claude dispatch could still be sent down a lane that no longer exists. `TmuxAdapter` is the one place that resolves panes and performs delivery, capture and health checks, and `resolve_claude_lane` returns `claude_headless` as the only claude lane, in the one place the compiler asks. Rows on the plan compiler in `dispatch_plan.py`: [D-11](../core/safeguards/dispatch.md#d-11), [D-12](../core/safeguards/dispatch.md#d-12), [D-13](../core/safeguards/dispatch.md#d-13), [D-16](../core/safeguards/dispatch.md#d-16), [D-17](../core/safeguards/dispatch.md#d-17), [D-18](../core/safeguards/dispatch.md#d-18), [D-19](../core/safeguards/dispatch.md#d-19), [D-20](../core/safeguards/dispatch.md#d-20), and 2 more in [dispatch.md](../core/safeguards/dispatch.md).

## Entry points

[`scripts/lib/tmux_adapter.py::TmuxAdapter`](../../scripts/lib/tmux_adapter.py), [`scripts/lib/dispatch_plan.py::resolve_claude_lane`](../../scripts/lib/dispatch_plan.py).

## Tests

[tests/test_tmux_adapter_interface.py](../../tests/test_tmux_adapter_interface.py), [tests/test_dispatch_plan.py](../../tests/test_dispatch_plan.py).

## Decisions

[ADR-012](../governance/decisions/ADR-012-hybrid-interactive-headless.md), [ADR-024 and its amendment](../governance/decisions/ADR-024-single-entry-door-default-dispatch-lane.md).

## Flag

—
