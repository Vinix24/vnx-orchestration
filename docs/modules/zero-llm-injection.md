# zero-llm-injection

Selects stored intelligence and contextual material for dispatch prompts using deterministic queries, confidence/evidence thresholds and payload limits. The shared injection builder formats the selected items and records their dispatch attribution.

Background: [dispatch intelligence](../core/DISPATCH_AND_INTELLIGENCE_ARCHITECTURE.md#7-intelligence--injection-and-the-self-learning-loop), [intelligence system](../core/technical/INTELLIGENCE_SYSTEM.md).

## Failure it prevents

Without this module the intelligence put into a dispatch prompt would be chosen by a model call that costs tokens, varies per run and cannot be replayed. `IntelligenceSelector.select` uses deterministic queries with confidence and evidence thresholds and payload limits, and `fetch_intelligence_section` formats the result and records which dispatch received which items. It adds context only: it refuses nothing, and a failed selection means a prompt without that section, not a blocked dispatch. No catalogue row yet.

## Entry points

[`scripts/lib/intelligence_selector.py::IntelligenceSelector.select`](../../scripts/lib/intelligence_selector.py), [`scripts/lib/intelligence_injection.py::fetch_intelligence_section`](../../scripts/lib/intelligence_injection.py).

## Tests

[tests/test_intelligence_selector.py](../../tests/test_intelligence_selector.py), [tests/test_intelligence_injection.py](../../tests/test_intelligence_injection.py).

## Decisions

[ADR-026](../governance/decisions/ADR-026-per-project-store-with-governance-federation.md), [ADR-069](../governance/decisions/ADR-069-intelligence-effectmeting.md).

## Flag

—
