# ADR-122 - The early round beside the full round

**Status:** Proposed
**Date:** 2026-12-27
**Decided by:** T0 dispatch ER1, track `impact-selection-tuning`.
**Cross-refs:** ADR-098 (impact shadow workflow), ADR-074 (impact selection), ADR-063 (unknown is never zero).

## Context

A builder hears of a failing test after the whole CI run, 17 minutes. A small selection beside it finds 49 of 59 real failures of the last 18 days and knows the first after about 3 minutes.

## Decision

1. **Beside, never instead.** `scripts/ci/early_round.py` runs beside the full round. The full round always runs and decides.
2. **The check is always green; the signal is a word.** `closure_verifier`, `deterministic_gate` and `governance_enforcer` read every check of a pull request, so a red early check would block.
3. **The words:** `nothing_found`, `confirmed`, `unconfirmed`, `not_run:<reason>`. No word is unknown, never `nothing_found` (ADR-063).
4. **One confirming rerun** of the first failing file, alone: 17 of 84 red runs with a failing test were flaky, and `confirmed` starts a repair at once.
5. **One selector with one extra rule:** `pre_push_check.select_tests` plus the tests that search the source. The extra rule stays out of the pre-push check, which it would double.
6. **Off by default.** The workflow that calls it is a later change and has to switch it on.
7. **No history** of recently failed tests (3 of 59).
8. **No concurrency group** on `VNX CI` or `Impact shadow` (ADR-098).
9. **A plugin ends the run at the first failure** (`scripts/ci/early_stop.py`): with `--dist loadfile`, `--maxfail=1` lets the other workers finish their files and ends with exit 2, not 1.

## Consequences

The script has `plan` today; `signal` (decisions 3 and 4) is still to be built. A green early check says nothing about the change. A reader takes the word, and treats an absent word as unknown.

## Way back

Remove the workflow call; nothing else reads the script.
