# ADR-102 - A validated calibration answer decides the seat's outcome

**Status:** Proposed 2026-12-09 (track `reviewer-verdict-follows-severity`, deliverable K1, dispatch `dlv-8cb17e5c5d0a`). (open: track reviewer-verdict-follows-severity)
**Date:** 2026-12-09
**Cross-refs:** OI-1938, ADR-080 decision 1, ADR-037, ADR-063.

## Context

139 of 336 codex fail rounds (08-11 to 08-12) said `fail` while rating every finding below blocking. `gate_artifacts._with_verdict_entry` (OI-1938) adds a synthetic blocking entry, and the round books fail with nothing to repair. Severity is the signal the fabric acts on, so the verdict and the severities must agree. A "warning" can still be a real hole (#3318, a permission gap), so a reviewer's second answer cannot be trusted blindly.

## Decision

1. When a seat returns `fail` or `blocked` with no blocking finding, it is asked back once to calibrate its severities. The re-ask runs inside the same seat run and execution id, and is persisted before the call. Exception: a verdict that stands only in the final answer of a harness-lane run, not in its report, is not asked back. It is booked as it is, so a `fail` without a blocking finding stays `fail`.
2. The answer is valid only if it holds the same findings one to one (same `file_path`, `line` and `message`, compared after secret redaction) and every severity is on the known scale. Anything else (dropped, added, empty, unknown or missing severity) is refused with a named reason. The answer is judged as it was written: the `warning` that a first review gets for a severity it leaves out is never filled in here.
3. A validated answer decides the outcome: at least one blocking severity books `fail` with those findings; none blocking books `pass` with advisory findings. A refused answer, or a re-ask that did not run or whose result is unknown, books `unavailable` with a reason, never `pass`.
4. For this case only, the validated answer overrides OI-1938's synthetic entry and ADR-080 decision 1. The round's report states the booked outcome, so ADR-037's report reading does not veto it.
5. The calibration record (`original_verdict`, `reask_attempted`, `reask_result` as `raised_to_blocking`, `confirmed_advisory`, `refused:<reason>` or `not_run`) goes onto the append-only `review_gates/rounds.ndjson` row. A re-ask that books `unavailable` is no verdict and has no row there: its record goes onto the append-only `review_gates/calibration_unavailable.ndjson`, which the weekly report reads too and which counts as no round. The same holds for a re-ask that was answered and whose run then got no verdict (refused, partial or failed to book): one line per execution, with the reason.
6. Exception (OI-3226): when the reviewer's instruction files were changed, the runner sends no re-ask, keeps the first result and books `fail`, not `unavailable`. That is never a pass.

## Consequences

- Fail rounds carry findings someone can act on; a pass is backed by a reviewer who confirmed advisory severities.
- Historical records keep the old reading; `stop_conditions._is_synthetic_verdict_entry` still recognises them. ADR-037 and ADR-080 are not edited.
- Code lives in `scripts/lib/calibration_answer.py`. The wiring into the seat runner is done (`scripts/lib/gate_calibration.py`).
