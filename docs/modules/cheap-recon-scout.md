# cheap-recon-scout

Runs an optional reconnaissance pass before the dispatch door claims work, writing a sidecar of candidate code references and a plan sketch. It reuses a sidecar for the same instruction hash and treats scout failures as non-blocking.

Background: [Scout pre-pass](../intelligence/SCOUT_PREPASS.md).

## Failure it prevents

Without a scout, a builder starts with no map of the code the instruction touches and pays for the discovery in its own context. `maybe_run_scout` runs an optional pass before the door claims work and writes a sidecar of candidate code references and a plan sketch, reused for the same instruction hash. It is advisory by design: a scout failure never blocks the dispatch, so the module fails open and refuses nothing. No catalogue row yet.

## Entry points

[`scripts/lib/scout_prepass.py::maybe_run_scout`](../../scripts/lib/scout_prepass.py).

## Tests

[tests/test_scout_prepass_producer.py](../../tests/test_scout_prepass_producer.py).

## Decisions

none

## Flag

`VNX_SCOUT_PREPASS`
