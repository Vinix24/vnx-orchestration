# t0-context-rotation

Measures T0 context from transcript usage or the latest compaction boundary and applies warning, force and hard bands. At the force threshold (500,000 tokens by default), the hook denies recognized new-work starts while the brief is not fresh; from the warning band on it then blocks Stop once per band unless its latch or an active Stop hook suppresses another block; unmeasurable context leaves the hook silent.

Background: [T0 context rotation](../operations/T0_CONTEXT_ROTATION.md).

## Failure it prevents

Without this module the orchestrator session keeps working past the point where its context is too large to be reliable, and nobody notices until quality drops. `measure` reads the token count from the transcript, and at the force threshold the hook `handle` denies recognized new-work starts (a dispatch, a PR, a goal) and blocks Stop, so the session rotates instead of starting more work. The hook is silent when context cannot be measured, so it fails open on a missing transcript. No catalogue row yet.

## Entry points

[`scripts/lib/t0_context_budget.py::measure`](../../scripts/lib/t0_context_budget.py); [`scripts/hooks/t0_context_guard.py::handle`](../../scripts/hooks/t0_context_guard.py).

## Tests

[tests/test_t0_context_guard.py](../../tests/test_t0_context_guard.py); [tests/test_env_reads_t0_rotation_flag.py](../../tests/test_env_reads_t0_rotation_flag.py).

## Decisions

[ADR-005](../governance/decisions/ADR-005-ndjson-audit-ledger-primary.md)

## Flag

`VNX_T0_ROTATE_FORCE_TOKENS`
