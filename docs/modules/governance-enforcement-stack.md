# governance-enforcement-stack

Combines receipt chaining, signed attestations and evidence verification around PR attribution. The PR verifier checks feature changes using signers trusted by the base branch; docs/tests-only changes are exempt and evidence checking is advisory by default.

Trace-token CI, `vnx install-git-hooks`, the installed `commit-msg` hook and the Python validator read provenance switches in order: emergency override, project row, global config, environment, registry default. A project row of `0` therefore overrides environment `1`; a row of `1` blocks tokenless commits without an environment export. Unreadable or malformed configuration retains enforcement and refuses legacy-only tokens. Shell readers locate `bin/vnx` in their own installation, including embedded installs and symlinked hooks.

For GitHub pull requests, CI validates the exact head SHA in the event payload. Missing, malformed or unavailable head evidence blocks validation; GitHub's synthetic merge checkout is outside that commit range.

Background: [attestation pipeline](../governance/ATTESTATION_ENFORCEMENT.md), [enforcement chain](../core/ENFORCEMENT_CHAIN.md).

## Failure it prevents

Without it a commit or PR could reach the base branch with no traceable origin, a forged or self-signed attestation, or a rewritten receipt chain. `verify_pr` checks attribution and signatures against the signer list read from the base branch, so a PR cannot edit its own verifier ([R-134](../core/safeguards/review-and-merge.md#r-134)); trace-token CI and the commit hook keep enforcement when configuration is unreadable or malformed, and a missing or unavailable head SHA blocks validation. Docs and tests-only changes are exempt, and the evidence check is advisory by default, so the stack is partly open by design (the attestation job itself is advisory until its trial count is met).

## Entry points

[`scripts/lib/verify_pr.py::verify_pr`](../../scripts/lib/verify_pr.py), [`scripts/lib/attestation.py::emit_governed_attestation`](../../scripts/lib/attestation.py).

## Tests

[tests/test_verify_pr.py](../../tests/test_verify_pr.py), [tests/test_attestation.py](../../tests/test_attestation.py).

## Decisions

[ADR-023](../governance/decisions/ADR-023-receipt-hash-chain.md), [ADR-027](../governance/decisions/ADR-027-signed-attestation-enforcement.md), [ADR-087](../governance/decisions/ADR-087-een-configuratie-oppervlak.md).

## Flag

`VNX_CI_GATE_REQUIRED` — the ledger's flag for this stack: require the CI gate before merge. Whether the shadow-or-strict checks log or refuse follows `VNX_ENFORCEMENT_PROFILE` (`shadow` by default, or `enforced`; [ADR-087](../governance/decisions/ADR-087-een-configuratie-oppervlak.md)).
