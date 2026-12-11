# control-centre

Shows registered projects with their T0 lease state and heartbeat. Its dispatch command writes an instruction and dispatch metadata to a project's pending queue, then records the forwarding event through the state aggregator.

Background: [Control Centre operations](../operations/CONTROL_CENTRE.md).

## Failure it prevents

Without it, an operator has no single view of which projects have a live T0 lease and heartbeat, and forwards work by hand-copying files into a project's queue. `cmd_status` reads the lease and heartbeat state; `cmd_dispatch` writes the instruction and metadata into the project's pending queue and records the forwarding event, so the dispatch is still subject to the normal promotion gate of the target project. It is a cockpit, not a safeguard. No catalogue row yet.

## Entry points

[`scripts/control_centre_cli.py::cmd_status`](../../scripts/control_centre_cli.py), [`scripts/control_centre_cli.py::cmd_dispatch`](../../scripts/control_centre_cli.py).

## Tests

[tests/test_control_centre_cli.py](../../tests/test_control_centre_cli.py).

## Decisions

[ADR-017](../governance/decisions/ADR-017-wave5-control-centre.md).

## Flag

—
