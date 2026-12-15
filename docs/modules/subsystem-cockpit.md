# subsystem-cockpit

Builds subsystem rows from canonical configuration flags and flagless registry entries for the CLI.
The CLI attaches health from registered probes when requested, otherwise from health beacons or the committed ledger's seed values.
Background: [subsystem register](../core/SUBSYSTEMS.md).

## Failure it prevents

A probe run that fails could otherwise print as a table of `unknown` rows, which reads as a completed measurement. With `--probe`, `vnx_subsystems` prints no table when the aggregator cannot be imported or raises: the reason goes to stderr and the exit code is 1. No catalogue row yet.

## Entry points

- [`vnx_cli/commands/subsystems.py::vnx_subsystems`](../../vnx_cli/commands/subsystems.py)

## Tests

- [tests/vnx_cli/test_subsystems.py](../../tests/vnx_cli/test_subsystems.py)

## Decisions

[ADR-087](../governance/decisions/ADR-087-een-configuratie-oppervlak.md), [ADR-079](../governance/decisions/ADR-079-documentatie-volgt-de-code.md)

## Flag

—
