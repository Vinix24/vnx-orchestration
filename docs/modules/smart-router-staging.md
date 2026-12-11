# smart-router-staging

Gates AUTO routing by enabled cost tier and a deterministic SHA-256 canary bucket. Disabled tiers and control-group dispatches decline to the existing routing path; defaults enable no tiers and route no canary traffic.

Background: [Smart router design](../core/110_SMART_ROUTER_DESIGN.md).

## Failure it prevents

Without this module, turning on AUTO routing would send every dispatch through the router at once, including the expensive cost tiers, and the routed and unrouted halves could not be compared. `load_staging_config` enables no tier by default and fails closed to a canary of 0 on an unparseable value, and `staging_verdict` declines a disabled tier or a canary-control dispatch to the existing path, with the reason written into the receipt. The canary bucket is a SHA-256 of the dispatch, so a re-evaluated dispatch lands in the same group. No catalogue row yet.

## Entry points

[`scripts/lib/providers/smart_router/staging.py::load_staging_config`](../../scripts/lib/providers/smart_router/staging.py); [`scripts/lib/providers/smart_router/staging.py::staging_verdict`](../../scripts/lib/providers/smart_router/staging.py).

## Tests

[tests/smart_router/test_staging.py](../../tests/smart_router/test_staging.py).

## Decisions

[ADR-087](../governance/decisions/ADR-087-een-configuratie-oppervlak.md)

## Flag

`VNX_SMART_ROUTER_CANARY_PCT`
