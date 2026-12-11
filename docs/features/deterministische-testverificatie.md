# deterministische-testverificatie: Receipt test counts come from JUnit

CI runs the head's tests on base and on head and gives a verdict per test, so regression evidence is checked rather than claimed. Receipts take their test counts from the builder's JUnit XML sidecar when `VNX_JUNIT_COUNTS` is enabled; a missing or rejected sidecar falls back to the report text with the rejection reason recorded. A JUnit attribute listing quoted in a report is not read as a failing run.

## How

Workers write a JUnit file next to their report (`pytest --junitxml=<report>.junit.xml`). The receipt format is described in the [receipt pipeline runbook](../operations/RECEIPT_PIPELINE.md).

## Modules

- [Deterministic test verification](../modules/deterministic-test-verification.md)
- [Receipt pipeline](../modules/receipt-pipeline.md)

## Pull requests

Track closed: 2026-10-28 (UTC).

[#2208](https://github.com/Vinix24/vnx-orchestration/pull/2208), [#2222](https://github.com/Vinix24/vnx-orchestration/pull/2222), [#2211](https://github.com/Vinix24/vnx-orchestration/pull/2211), [#2333](https://github.com/Vinix24/vnx-orchestration/pull/2333).
