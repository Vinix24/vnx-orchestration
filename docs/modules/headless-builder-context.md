# headless-builder-context

Selects which Claude settings levels a headless builder loads, defaulting to `project,local`.
When user settings are excluded, it carries `cleanupPeriodDays` and excludes user memory paths; selecting all three levels restores the original CLI arguments.

## Failure it prevents

A headless builder that loads the operator's user-level settings and memory works from private context that is not in the repository, so its output differs from run to run and from machine to machine. `_builder_cli_args` limits the loaded setting levels to `project,local` by default and excludes user memory paths. It fails open on purpose: if the setting cannot be read, it logs a warning and returns no extra arguments, which keeps the earlier posture (all three levels) rather than blocking the spawn. No catalogue row yet.

## Entry points

- [`scripts/lib/envelope_adapters_claude.py::_builder_cli_args`](../../scripts/lib/envelope_adapters_claude.py)

## Tests

- [tests/test_envelope_claude_adapter_setting_sources.py](../../tests/test_envelope_claude_adapter_setting_sources.py)

## Decisions

[ADR-087](../governance/decisions/ADR-087-een-configuratie-oppervlak.md)

## Flag

`VNX_BUILDER_SETTING_SOURCES`
