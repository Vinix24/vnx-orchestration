# claude-tmux-serialization

Limits Claude dispatch concurrency with account-level exclusive file-lock slots shared by the Claude lanes. The historical `claude-tmux` serialization class holds its slot across execution and receipt handling, releases it on exit, and defaults to ten slots.

Background: [Provider lanes](../core/PROVIDER_LANES.md).

## Failure it prevents

Without a cap, a burst of `claude` processes authenticates against one subscription at once and risks rate limits or account action. `serialize_lane` takes one of N account-level exclusive file-lock slots (`VNX_TMUX_MAX_CONCURRENT`, default ten), holds it across execution and receipt handling, and releases it in `finally`; the kernel drops the flock if the process dies, so no stale lock needs cleaning. The lock wait is finite and ends in `LockWaitTimeout` rather than polling forever. The plan side that assigns the class is [D-19](../core/safeguards/dispatch.md#d-19). No catalogue row yet for the lock itself.

## Entry points

[`scripts/lib/dispatch_serialization.py::serialize_lane`](../../scripts/lib/dispatch_serialization.py).

## Tests

[tests/test_dispatch_serialization.py](../../tests/test_dispatch_serialization.py).

## Decisions

[ADR-087](../governance/decisions/ADR-087-een-configuratie-oppervlak.md)

## Flag

`VNX_TMUX_MAX_CONCURRENT`
