# Headless Review Evidence Contract

**Status**: Canonical
**Purpose**: Define the required request, artifact, report, and receipt surfaces for headless review jobs so T0 can enforce review-gate evidence deterministically.

This contract applies to headless review providers used for governance evidence, including:
- `codex_gate`
- `kimi_gate`
- `glm_gate`
- `deepseek_gate`
- `claude_github_optional`

`gemini_review` is retired (operator decision 2026-09-26) and can no longer be requested. Result records written before then keep that gate name and stay readable as history.

It does not replace the generic headless execution contract in [HEADLESS_RUN_CONTRACT.md](../contracts/HEADLESS_RUN_CONTRACT.md). It narrows that contract for review-gate runs that T0 depends on for closure decisions.

## 1. Why This Exists

Headless review jobs are only useful to VNX if they produce evidence T0 can reason about.

The minimum acceptable outcome is not:
- a prose comment
- a transient CLI output blob
- a gate result with no durable report path

The minimum acceptable outcome is:
1. a review-gate request linked to a PR and review contract
2. a durable operator-readable report
3. a structured gate result receipt
4. deterministic linkage between request, report, receipt, and closure decision
5. an explicit execution lifecycle state that distinguishes `requested` from `running` and from `completed`

If any of these are missing, closure must remain blocked.

## 2. Required Inputs For Every Headless Review Job

Each headless review job MUST be bound to all of the following:

| Field | Required | Description |
|---|---|---|
| `gate` | Yes | One of `codex_gate`, `kimi_gate`, `glm_gate`, `deepseek_gate`, `claude_github_optional` |
| `pr_id` | Yes | Canonical PR id such as `PR-3` |
| `branch` | Yes | Branch under review |
| `review_contract_path` | Yes | Path to the canonical review contract input |
| `contract_hash` | Yes | Hash of the contract content used to render the request |
| `review_mode` | Yes | `per_pr` or `final` |
| `risk_class` | Yes | `low`, `medium`, or `high` |
| `changed_files` | Yes | Changed files considered during review |
| `requested_by` | Yes | Normally `T0` |
| `report_path` | Yes | Expected normalized markdown report path |

### Input Invariants

1. T0 MUST NOT request a headless review job without a review contract.
2. T0 MUST carry the `contract_hash` through request, result, and closure review.
3. The `report_path` MUST be known before the review is considered closure-relevant.

## 3. Required Output Surfaces

Every headless review job MUST produce all three output surfaces below.

`queued` or `requested` state alone is never completion evidence.
It only proves that T0 asked for the gate.

### 3.1 Request Record

The request record lives under:

`$VNX_STATE_DIR/review_gates/requests/`

It is the durable proof that T0 asked for the gate.

### 3.2 Normalized Markdown Report

Every headless review job MUST produce an operator-readable markdown report under:

`$VNX_DATA_DIR/unified_reports/`

This is the same directory that interactive terminal workers write to. The receipt processor scans this directory (root level, non-recursive) to fire receipts to T0. Headless reports MUST be written here — not in a subdirectory — so they are visible to the receipt pipeline.

Recommended filename pattern:

`YYYYMMDD-HHMMSS-HEADLESS-<gate>-<pr-id>.md`

Minimum report sections:
- gate identity
- PR identity
- contract hash
- review scope
- summary verdict
- blocking findings
- advisory findings
- required reruns
- residual risk
- artifact linkage

### 3.3 Structured Gate Result

The structured result lives under:

`$VNX_STATE_DIR/review_gates/results/`

It is the machine-readable closure input that T0 and the closure verifier use.

### 3.4 Execution State Semantics

Headless review orchestration MUST distinguish these states:

- `queued` or `requested`
  - request exists, but execution has not yet been proven to start
- `running`
  - the gate is actively executing
- `pass`, `fail`, `blocked`, `not_configured`
  - terminal states that can be reasoned about during closure

T0 MUST NOT treat `queued` or `requested` as evidence that the gate is already running.
T0 MUST NOT treat `queued` plus ad hoc shell output as valid closure evidence unless the structured result and normalized report are also present.

### 3.5 Takeover: `takeover_from` and its companions

When a seat cannot review, the next seat in the takeover chain reads the PR in its place. The default chain is `codex_gate,deepseek_gate,claude_gate` (operator decision 2026-11-11: the Kimi subscription is cancelled, so kimi_gate left the chain, deepseek_gate holds seat 2 and claude_gate is the last link; operator decision 2026-10-04: deepseek_gate is the API-credit fallback after kimi_gate; operator decision 2026-10-17: glm_gate left the default chain and stays reachable through an explicit chain; a takeover record of deepseek_gate signs the seat it took over because `deepseek_gate` is a `Gate` enum member and a review peer in the closure verifier) (`gate_request_handler._DEFAULT_REVIEW_GATE_TAKEOVER_CHAIN`, `VNX_REVIEW_GATE_TAKEOVER_CHAIN` sets another order or an empty chain). A seat is passed over only when its own result for this PR head says the lane is exhausted, or its provider is recorded unreachable. A result about another head does not count (`gate_recorder.result_is_for_head`). A chain that runs out ends as `chain_exhausted`, never as a silent re-dispatch.

The record of the seat that took over carries these fields:

| Field | Meaning |
|---|---|
| `takeover` | `true` |
| `takeover_path` | list of `{gate, reason, detail, status}`, one entry per seat that was passed over |
| `takeover_from` | the gate of the last hop in `takeover_path`: the seat directly passed over. In a chain of several hops it is not the first seat. The signer is the record's own `gate` |
| `takeover_reason`, `takeover_source_status` | taken from the last hop |
| `failure_reason` | prose |

In a `chain_exhausted` result `takeover_from` is the gate that was originally requested, and `commit_sha` is the head the walk was about (empty or absent: unknown). A record of another head counts for nothing, and the next request that finds a reader for the seat removes the record. The fields are written by `gate_request_handler._stamp_takeover_annotations` (request file, and the result file when it exists), copied onto the result by `gate_recorder.stamp_request_identity` when the request has `takeover` true, set by `_chain_exhausted_result`, and copied to the `review_gate_request` receipt in `request_reviews`. Read the last line of a gate report with `takeover_from` in mind: "kimi_gate: PASS" can be a seat that took over, and `takeover_from` names whose turn it was.

The merge door does not read `takeover_from`. It reads `takeover` and `takeover_path` (`closure_verifier._find_takeover_successor_results`): a successor counts for the declared gate only when it is a review gate, has `takeover: true`, and its `takeover_path` names the declared gate, matches the PR scope, and passes the same evidence chain. The obligation booking `fulfilled_by_takeover_evidence` is the other way a takeover stands for a gate (`_consult_obligation_takeover_booking`). `vnx pr-ready` prints the result as `OK via overname` or `OK via takeover-boeking`. Tests: `tests/test_beta3_e1_review_gate_chain.py`, `tests/test_oi1576_merge_door_takeover_evidence.py`, `tests/test_oi1719_obligation_takeover_booking.py`. Every release around the review stage: `docs/core/LOCKS_AND_RELEASES.md` stage 6.

## 4. Required Gate Result Fields

Every `review_gate_result` relevant to closure MUST include:

| Field | Required | Description |
|---|---|---|
| `gate` | Yes | Gate name |
| `pr_id` | Yes | Canonical PR id |
| `branch` | Yes | Branch under review |
| `status` | Yes | `pass`, `fail`, `blocked`, `not_configured`, or another explicit provider state |
| `summary` | Yes | Short verdict summary |
| `contract_hash` | Yes | Must match the request contract hash |
| `report_path` | Yes | Path to normalized markdown report |
| `blocking_findings` | Yes | Array, may be empty |
| `advisory_findings` | Yes | Array, may be empty; pre-scan notices come after the warnings |
| `prescan_notices` | No | `{"count": n, "files": [...]}`, only when `n` is not 0. The report lists these apart from `### Advisory`, as one bullet under `### Pre-scan notices` |
| `blocking_count` | Yes | Integer |
| `advisory_count` | Yes | Integer |
| `required_reruns` | Yes | Array, may be empty |
| `residual_risk` | Yes | String or empty string |
| `recorded_at` | Yes | ISO timestamp |

### Explicit-State Rule

Optional gates are allowed to be intentionally absent, but they may never be silently absent.

So:
- `claude_github_optional` may be `not_configured` or `configured_dry_run`
- but it may not simply have no state at all

Required gates are stricter:
- a required gate may be `queued` temporarily
- but it is still incomplete until a terminal result state and normalized report exist
- `queued` must never be interpreted as a passing or near-passing state

## 5. T0 Enforcement Rules

T0 MUST enforce all of the following before completing a PR or declaring closure-ready state:

1. If the review stack requires a gate, a gate request record must exist.
2. If the review stack requires a gate, a gate result must exist.
3. The gate result must carry the same `contract_hash` as the review contract.
4. The gate result must contain a valid `report_path`.
5. The normalized markdown report must exist at `report_path`.
6. All blocking findings must be resolved or explicitly re-reviewed before closure.
7. Missing, contradictory, or ambiguous review evidence blocks closure.
8. A required gate that remains only `queued` or `requested` blocks closure.
9. A gate result with empty `contract_hash` blocks closure.
10. A gate result with empty `report_path` blocks closure.

### Closure Blocking Examples

Closure MUST fail if any of the following is true:
- receipt exists but `report_path` is missing
- report exists but no `review_gate_result` exists
- request/result `contract_hash` does not match the review contract
- gate says `pass` but unresolved blocking findings remain
- optional gate has no explicit state
- required gate remains `queued` with no proof of completion
- gate result exists but `contract_hash` is empty
- gate result exists but `report_path` is empty
- gate execution was run ad hoc in a shell but never recorded into request/result/report surfaces

## 6. Relationship To Unified Reports

Headless review jobs are not exempt from the normal VNX evidence flow.

They may keep raw subprocess logs elsewhere, but they still MUST project a normalized markdown report into:

`$VNX_DATA_DIR/unified_reports/`

This keeps headless review evidence inside the same operator-visible report surface as interactive worker reports and ensures the receipt processor fires receipts to T0.

## 7. Trial And Feature Plan Requirements

Any feature plan that depends on headless review evidence MUST explicitly define:
- which PRs require which gates
- which gates are policy-required versus optional
- the expected `report_path` convention
- how T0 should behave on missing or contradictory evidence
- whether T0 must actively start execution after request creation
- that `queued` is only request state, not completion evidence

If a feature plan omits this, T0 must treat the plan as under-specified and refuse closure claims based on incomplete review evidence.

## 8. Required T0 Execution Pattern

For any required headless review gate, T0 must follow this order:

1. create the request record
2. actively start the gate execution
3. wait for execution to finish or fail explicitly
4. write the normalized markdown report
5. record the structured result
6. verify request, result, report, and contract linkage before closure

If the repo has no automatic runner, T0 must not passively wait on `queued`.
T0 must either:
- actively start the gate
- dispatch a worker to execute the gate
- or explicitly block progression because no execution path exists

## 9. Operator Reading Order

When validating a headless review outcome, read in this order:

1. review contract
2. gate request record
3. normalized markdown report
4. structured gate result
5. closure verifier result

This preserves the distinction between:
- what was requested
- what the reviewer concluded
- what the governance system accepted
