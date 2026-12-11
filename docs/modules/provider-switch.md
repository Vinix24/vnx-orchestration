# provider-switch

Decides whether a switchable provider family may be called, using an off-only environment override, project setting, global setting, then the default on.
It rereads switch state for each decision and refuses unknown identifiers or unreadable state for switchable families.
Background: [provider switch](../core/PROVIDER_SWITCH.md).

## Failure it prevents

Without the switch, a provider that must not be called (such as the unsandboxed kimi gate) could be called, or an unreadable switch file could read as "on". `decide` refuses unsandboxed seats, unknown identifiers and every switchable family when the state is unreadable (closed), and rereads the state on each decision. Catalogue rows: [D-102](../core/safeguards/dispatch.md#d-102), [D-103](../core/safeguards/dispatch.md#d-103), [D-104](../core/safeguards/dispatch.md#d-104), [D-105](../core/safeguards/dispatch.md#d-105), [D-106](../core/safeguards/dispatch.md#d-106).

## Entry points

- [`scripts/lib/provider_switch.py::decide`](../../scripts/lib/provider_switch.py)
- [`scripts/lib/provider_switch.py::require`](../../scripts/lib/provider_switch.py)

## Tests

- [tests/test_provider_switch.py](../../tests/test_provider_switch.py)
- [tests/test_provider_switch_router_isolation.py](../../tests/test_provider_switch_router_isolation.py)

## Decisions

[ADR-044](../governance/decisions/ADR-044-provider-schakelaar.md)

## Flag

—
