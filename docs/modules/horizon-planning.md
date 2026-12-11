# horizon-planning

The opt-in roadmap autopilot synchronizes track state, dispatches a ready feature step, or advances after the queue drains. A failed track synchronization stops progression; advancing still checks completion gates and any required human approval.

Background: [Horizon planning](../core/HORIZON_PLANNING.md).

## Failure it prevents

An autopilot that keeps dispatching on stale state would build the next feature on a track the planner has not yet reconciled, or advance past a gate nobody approved. `autopilot_tick` does nothing unless `VNX_ROADMAP_AUTOPILOT` is on, and it stops with a degraded status when the track synchronization fails, before any feature step or advance. `advance` reconciles first and refuses on failed closure verification or incomplete gates, and it returns `awaiting_human_approval` when the feature needs an approval token. A blocking drift inserts a fix-up feature instead of advancing. No catalogue row yet.

## Entry points

[`scripts/roadmap_manager.py::RoadmapManager.autopilot_tick`](../../scripts/roadmap_manager.py); [`scripts/roadmap_manager.py::RoadmapManager.advance`](../../scripts/roadmap_manager.py).

## Tests

[tests/test_roadmap_manager.py](../../tests/test_roadmap_manager.py).

## Decisions

[ADR-047](../governance/decisions/ADR-047-tracks-db-enige-planbron.md), [ADR-006](../governance/decisions/ADR-006-staging-promote-human-gate.md)

## Flag

`VNX_ROADMAP_AUTOPILOT`
