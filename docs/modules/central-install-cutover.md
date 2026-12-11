# central-install-cutover

Checks and audits a central-install target's lag behind main before atomically replacing the `current` symlink. Measured lag over the configured threshold requires a non-empty operator reason, except during rollback; unmeasurable lag is reported as unknown and permits the flip.

Background: [Central installation runbook](../operations/install-central-runbook.md).

## Failure it prevents

Without the guard, an operator flips the `current` symlink of a central install to a build that lags far behind main and the fleet silently runs old code. `_cutover_behind_guard` measures the lag and refuses above `VNX_CUTOVER_MAX_BEHIND_COMMITS` unless a non-empty operator reason is given (rollback is exempt), and audits the flip; `_atomic_symlink_flip` replaces the link atomically so no reader sees a missing `current`. A lag that cannot be measured is reported as unknown and permits the flip, so that path fails open. No catalogue row yet.

## Entry points

[`vnx_cli/commands/update.py::_cutover_behind_guard`](../../vnx_cli/commands/update.py); [`vnx_cli/commands/update.py::_atomic_symlink_flip`](../../vnx_cli/commands/update.py).

## Tests

[tests/test_oi1718_cutover_behind_guard.py](../../tests/test_oi1718_cutover_behind_guard.py).

## Decisions

[ADR-051](../governance/decisions/ADR-051-pin-op-runtime-en-releaseverificatie.md)

## Flag

`VNX_CUTOVER_MAX_BEHIND_COMMITS`
