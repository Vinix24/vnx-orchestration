# ADR-107 - The rulegap inbox contract: accept, reject and expire are told apart from an answer

**Status:** Accepted 2026-12-15 (track `leerlus-leest-reviewbevindingen`, D4a, dispatch `dlv-6869d8c3f999`). Implemented by D4a; D4 (`dlv-7e79f9d58d97`) writes the points.
**Date:** 2026-12-15
**Cross-refs:** ADR-076 (the inbox ledger), ADR-063 (an unreadable source is unknown), plan `leerlus-leest-reviewbevindingen` section 4.

## Context

D3 (`scripts/lib/rule_gap_detector.py`) names a rule gap by `(role, class, mechanism)`. D4 puts each gap to the operator as an inbox point. The queue closes a point with `uitkomst` in `beantwoord` or `vervallen`. A rulegap point needs three outcomes: accepted (the loop does nothing more), rejected and expired (no new point until two PRs newer than the close match the gap again). Accept and reject are both `beantwoord`, so without a rule D4 would re-open accepted gaps or never re-open rejected ones.

## Decision

1. **Ref.** `rulegap:<role>:<class>:<mechanism>`, opened with `bron = 2` (besluit), `revisie = 1` for the first point. `<role>` matches `[A-Za-z0-9][A-Za-z0-9_-]*` (the detector's role pattern); `<class>` is one of `KC NSF NSL EI TP RACE OTHER` (`finding_pattern_class.CLASSES`); `<mechanism>` matches `[a-z][a-z0-9_]*` (a `MECHANISMS` name). The ref is matched whole; a colon, newline or any other character is refused. `generic` findings have no mechanism and never get a ref. `vraag` (200 characters) and `kopieerblok` carry the question and the paste-ready rule text; both pass the secret scan like any point.
2. **Answer.** The operator answers with `vnx inbox answer <point_id> --quote accept` or `--quote reject`. These two words, exact and lower case, are the whole vocabulary; any other quote is refused and nothing is written, so a point cannot be answered into an unreadable state. The reader (`operator_queue_ask._evaluate`) closes an answered point as `beantwoord`, like every other answered point.
3. **Read back.** `operator_queue_ask.rulegap_status(project_id, ref)` returns `(status, closed_at)` for the newest revision of the ref: `open` (`closed_at` None), `accepted` (closed `beantwoord`, answer `accept`), `rejected` (closed `beantwoord`, answer `reject`), `expired` (closed `vervallen`); `closed_at` is the `ts` of the `closed` line. It returns None when no point exists. It decides only on positive evidence: a point closed `beantwoord` with no answer or any other answer raises `QueueUnreadable`, and an unreadable ledger raises too. It never guesses a status. A rulegap point is closed `vervallen` only by an expiry rule or by a replacing revision; D4 owns that rule.
4. **No new ledger field or value.** The existing Dutch `uitkomst` values stay as they are; their move to English is its own track. The answer is read from the existing `citaat` of the `answer` line through a fixed English vocabulary, so a new `closed` field was not needed: the outcome is already recorded, once, in an append-only line that cannot disagree with itself.
5. **The loop never writes under `agents/`.** D4 only opens points. Accepting a rule is the operator's act: the operator copies the `kopieerblok` into the role file through a normal PR. Nothing in the loop edits a role file, and `accepted` triggers nothing.
6. **Re-open rule.** `accepted`: the loop opens nothing, ever. `open`: nothing (the point exists). `rejected` or `expired`: D4 may open the next revision (`revisie + 1`) only when at least two PRs, both newer than `closed_at`, match the gap again. Fewer than two, or a `closed_at` that cannot be read, opens nothing.
7. **Why the queue, not `steering_proposal_store`.** The queue already is the operator's one inbox: it has the answer path (`inbox_cli answer`), the secret scan, the append-only ledger, the push rotation and the summary the operator reads. `steering_proposal_store` holds steering proposals with their own approval chain and has no inbox surface; a second store would give the operator a second place to look and D4 a second set of states to reconcile. The queue lacked only a vocabulary for three outcomes, which decision 2 supplies.

## Consequences

- D4 calls `rulegap_status` before opening a point and treats a raise as "do nothing, say why".
- `parse_ref` grows a ninth form; `antwoord:`, `pr:` and `proposal:` points read exactly as before.
- The vocabulary is part of the contract: adding a third answer needs a new ADR.
