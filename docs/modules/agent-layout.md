# agent-layout

Selects `off`, `shadow` or `on` for agent-skill materialisation.
Shadow writes a non-discovered copy; on writes skills to the provider's native discovery location and records materialisation evidence for the receipt.
Unknown values warn and resolve to off; agent-folder resolution is independent of this setting.

## Failure it prevents

Without this switch, skill files would be written into a provider's native discovery location on every run, or a typo in the setting would silently change what an agent can discover. `layout_mode` accepts only `off`, `shadow` or `on`; any other value logs a warning and resolves to `off`, so the default is the inert state (fail-safe, not fail-open: nothing is materialised). `shadow` writes a copy no provider discovers, which lets an operator compare before switching `on`. No catalogue row yet.

## Entry points

- [`scripts/lib/agent_layout.py::layout_mode`](../../scripts/lib/agent_layout.py)

## Tests

- [tests/test_agent_layout.py](../../tests/test_agent_layout.py)
- [tests/test_agent_layout_on.py](../../tests/test_agent_layout_on.py)

## Decisions

[ADR-050](../governance/decisions/ADR-050-agent-layout-fase-1.md), [ADR-059](../governance/decisions/ADR-059-agent-skill-native-materialisation.md)

## Flag

`VNX_AGENT_LAYOUT`
