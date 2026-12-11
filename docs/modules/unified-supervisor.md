# unified-supervisor

Enables periodic lease expiry and runtime anomaly checks in the dispatcher when unified mode is selected. The anomaly tick records detected problems and creates open items for blocking anomalies unless disabled.

Background: [runtime supervision contract](../core/131_RUNTIME_STATE_MACHINE_CONTRACT.md), [unified supervisor operations](../operations/UNIFIED_SUPERVISOR.md).

## Failure it prevents

Without this module a lease that nobody renews stays held forever and a stuck runtime goes unnoticed, so later dispatches wait on a worker that is gone. `lease_sweep.run` expires leases whose TTL has elapsed, and `runtime_supervise.main` detects runtime anomalies, records them and opens an item for each blocking one unless that is disabled. It runs only when unified mode is selected, so with the mode off nothing sweeps. No catalogue row yet.

## Entry points

[`scripts/lib/runtime_supervise.py::main`](../../scripts/lib/runtime_supervise.py), [`scripts/lib/lease_sweep.py::run`](../../scripts/lib/lease_sweep.py).

## Tests

[tests/test_runtime_supervise.py](../../tests/test_runtime_supervise.py), [tests/test_lease_sweep.py](../../tests/test_lease_sweep.py), [tests/test_dispatcher_supervisor.py](../../tests/test_dispatcher_supervisor.py).

## Decisions

none

## Flag

`VNX_SUPERVISOR_MODE`
