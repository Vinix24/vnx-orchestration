# provider-routing

Resolves model identities against the provider registry and evaluates route constraints before dispatch. The plan compiler selects the execution lane, model and billing class from the validated request and runtime snapshot.

Background: [provider routing contract](../core/100_VERIFIED_PROVIDER_MODEL_ROUTING_CONTRACT.md), [provider lanes](../core/PROVIDER_LANES.md).

## Failure it prevents

Without the compiler a dispatch could fire unpromoted, under an unknown role or task class, or with an unresolved provider or model. `compile_plan` refuses those cases, turns a blocking constraint into a reject and fixes the lane and isolation; `resolve_model_identity` and `ConstraintEnforcer.check_constraints` supply the registry and constraint verdicts. Catalogue rows: [D-11](../core/safeguards/dispatch.md#d-11), [D-12](../core/safeguards/dispatch.md#d-12), [D-13](../core/safeguards/dispatch.md#d-13), [D-14](../core/safeguards/dispatch.md#d-14), [D-15](../core/safeguards/dispatch.md#d-15), [D-16](../core/safeguards/dispatch.md#d-16), [D-17](../core/safeguards/dispatch.md#d-17), [D-18](../core/safeguards/dispatch.md#d-18), and 2 more in [dispatch](../core/safeguards/dispatch.md). The registry and constraint files have no row yet.

## Entry points

[`scripts/lib/providers/provider_registry.py::resolve_model_identity`](../../scripts/lib/providers/provider_registry.py), [`scripts/lib/providers/constraint_enforcer.py::ConstraintEnforcer.check_constraints`](../../scripts/lib/providers/constraint_enforcer.py), [`scripts/lib/dispatch_plan.py::compile_plan`](../../scripts/lib/dispatch_plan.py).

## Tests

[tests/test_constraint_enforcer.py](../../tests/test_constraint_enforcer.py), [tests/test_dispatch_plan.py](../../tests/test_dispatch_plan.py).

## Decisions

[ADR-003](../governance/decisions/ADR-003-oauth-only-claude-routing.md), [ADR-010](../governance/decisions/ADR-010-subprocess-adapter-claude-routing.md), [ADR-036](../governance/decisions/ADR-036-model-identity-from-registry.md).

## Flag

—
