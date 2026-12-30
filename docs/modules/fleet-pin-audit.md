# fleet-pin-audit

Audits project pins, engine links and the central release store, producing a verdict per project.
Dead or unregistered installations, store findings and measured release lag above the configured threshold make the audit exit 1.

## Failure it prevents

A project pinned to a release that no longer exists, or never registered, or linked to an engine outside the central store, would run old governance code and nobody would notice. `classify_project` measures the pin, the engine link and the release lag and gives each project one verdict; `main` exits 1 on a dead or unregistered installation, a store finding or a lag above `VNX_FLEET_PIN_MAX_LAG_RELEASES`. A valid pin without a store link is reported as half-configured, not as current. It reports and exits; it does not repair a project. No catalogue row yet.

With `--scan-root` the audit also looks in each project's worktree roots. It creates no folder there and reads `VNX_WORKTREE_ROOT` through the config registry chain over that project's own store. A project whose roots cannot be resolved does not stop the others: the report (`unresolved_projects`), the text output and the beacon name it with its reason, and the exit code is 2.

## Entry points

- [`scripts/fleet_pin_audit.py::main`](../../scripts/fleet_pin_audit.py)
- [`scripts/fleet_pin_audit.py::classify_project`](../../scripts/fleet_pin_audit.py)

## Tests

- [tests/test_fleet_pin_audit.py](../../tests/test_fleet_pin_audit.py)

## Decisions

[ADR-087](../governance/decisions/ADR-087-een-configuratie-oppervlak.md)

## Flag

`VNX_FLEET_PIN_MAX_LAG_RELEASES`
