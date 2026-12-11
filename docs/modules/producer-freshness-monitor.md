# producer-freshness-monitor

Checks freshness per producer key against configured cadences and expected keys, distinguishing ongoing producers from one-shot artefacts. The CLI combines the sweep with job-exit harvesting and writes a report and heartbeat unless running read-only.

Background: [producer freshness monitor](../operations/PRODUCER_FRESHNESS_MONITOR.md).

## Failure it prevents

Without this monitor a producer that went silent, or whose source cannot be read, looks healthy, and a table can look alive while one key is dead. `run_sweep` judges freshness per producer key against its cadence, reports an unreadable source as a finding, and skips staleness only for one-shot artefacts; a heartbeat is written on every sweep so a sweep with no findings differs from one that never ran. Catalogue rows: [P-125](../core/safeguards/planning-state-operator.md#p-125), [P-126](../core/safeguards/planning-state-operator.md#p-126), [P-127](../core/safeguards/planning-state-operator.md#p-127), [P-128](../core/safeguards/planning-state-operator.md#p-128).

## Entry points

[`scripts/lib/producer_freshness.py::run_sweep`](../../scripts/lib/producer_freshness.py), [`scripts/producer_freshness_monitor.py::main`](../../scripts/producer_freshness_monitor.py).

## Tests

[tests/test_producer_freshness.py](../../tests/test_producer_freshness.py), [tests/test_producer_freshness_store_resolution.py](../../tests/test_producer_freshness_store_resolution.py).

## Decisions

none

## Flag

—
