# receipt-pipeline

Converts worker reports into governed receipts and scans report directories with per-outcome accounting. Receipt payloads pass through a shared append path that validates, enriches and deduplicates them under a lock.

Background: [receipt format](../core/11_RECEIPT_FORMAT.md), [receipt pipeline](../operations/RECEIPT_PIPELINE.md).

## Failure it prevents

Without this module a worker report would never become a receipt, or a malformed receipt would enter the ledger and poison every reader of it: no timestamp, a free-text event name, a dispatch-bound event with no dispatch id, a worker receipt with no real model, a terminal receipt with an empty status. `append_receipt_payload` validates the payload on the shared append path before anything is written, and `scan_and_convert` accounts for each report by outcome, so a refused report stays visible instead of vanishing. These checks fail closed. Rows on the append path: [P-78](../core/safeguards/planning-state-operator.md#p-78), [P-79](../core/safeguards/planning-state-operator.md#p-79), [P-80](../core/safeguards/planning-state-operator.md#p-80), [P-81](../core/safeguards/planning-state-operator.md#p-81), [P-82](../core/safeguards/planning-state-operator.md#p-82), [P-83](../core/safeguards/planning-state-operator.md#p-83), [P-84](../core/safeguards/planning-state-operator.md#p-84).

## Entry points

[`scripts/lib/report_to_receipt_converter.py::scan_and_convert`](../../scripts/lib/report_to_receipt_converter.py), [`scripts/lib/append_receipt_internals/payload.py::append_receipt_payload`](../../scripts/lib/append_receipt_internals/payload.py).

## Tests

[tests/test_report_to_receipt_converter.py](../../tests/test_report_to_receipt_converter.py), [tests/test_receipt_v2_pr4_wiring.py](../../tests/test_receipt_v2_pr4_wiring.py).

## Decisions

[ADR-005](../governance/decisions/ADR-005-ndjson-audit-ledger-primary.md), [ADR-035](../governance/decisions/ADR-035-receipt-v2.md), [ADR-055](../governance/decisions/ADR-055-processor-liveness-heartbeat.md).

## Flag

—
