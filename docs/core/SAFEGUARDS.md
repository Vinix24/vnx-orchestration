# Safeguards

The catalogue of what keeps a wrong state from passing silently in VNX, written so a peer can check each row against the code. A safeguard is anything that refuses, checks, blocks, retries, keeps, quarantines, caps or records, so that a wrong state cannot pass silently. The big ones (the dispatch door, the merge door) and the small ones (a symlink check on a report file) are in the same tables.

This page is the index. The mechanism of each chain lives elsewhere and is not repeated here: `docs/core/ENFORCEMENT_CHAIN.md` (what stops an agent merging its own unreviewed change) and `docs/core/DISPATCH_RULES.md` (the lane, provider and gate rules).

## How to read a row

Every area chapter has one table per sub-area, with these columns:

| Column | Meaning |
|---|---|
| id | A stable anchor, `D-NN` for the dispatch chapter, `R-NN` for the review and merge chapter, `P-NN` for the planning, state and operator chapter. Links and reviews cite it. |
| failure prevented | The concrete thing that would go wrong without the safeguard. |
| mechanism | What the code does, in one or two sentences. |
| kind | Who decides: see below. |
| fail mode | What happens when the check itself cannot be made: see below. |
| where | `path::symbol`. Find it with `git grep -n "def <symbol>"`. No line numbers: they rot. |
| proof | `tests/<file>::<test>`, a test that names the code, or `none`. |
| ADR | The decision record, when there is one. |

Kinds:

- `deterministic`: code decides, no model and no person in the loop.
- `llm`: a model judges (a review seat, a panel). The dispatch chapter has none; the model-judged steps sit before or after its checks. The review and merge chapter has two: the reviewer seat (R-85) and the cap tiebreaker (R-95).
- `human`: a person's decision is the mechanism itself.
- `deterministic + human override`: the code decides and refuses, and an operator can lift the refusal with a reason that is logged.

Fail mode, per row:

- **closed**: when the evidence is missing, unreadable or unknown, the result is a refusal that names why. This is the default and the aim.
- **open**: the check warns or lets the work go on when it cannot decide. Each open row says where and why (an advisory mode, an unmeasurable state treated as "do not halt", a warning-only check).
- **other**: the check is neither a refusal nor a pass on doubt: a blocking wait on a lock, an all-or-nothing write, an idempotent no-op, exactly one transition, a fail-safe to "not refused". The row names how the code behaves.

A proof is a test that names the code. It was not run against a mutated source, so "fails without the mechanism" is read from the assertion, not measured. A row with proof `none` is also listed in the chapter's Known gaps.

## Chapters

| Area | Page | Rows |
|---|---|---|
| Dispatch: the door, lanes and publication, worktree and tmp dirs, sandbox, providers and routing, cost | `docs/core/safeguards/dispatch.md` | 122 |
| Review and merge: pre-push and CI checks, review seats and verdicts, rounds and the cap, the merge door, rework metrics | `docs/core/safeguards/review-and-merge.md` | 134 |
| Planning, state and operator: tracks and plans, the plan gate, promote, deliverables and the fireable list, the phantom guard, report and receipt, ledgers and writes, track close, the operator inbox, T0 rotation, health and freshness | `docs/core/safeguards/planning-state-operator.md` | 136 |

The dispatch chapter was read on `72d30c317`. The review and merge chapter was read on `72d30c317` and re-checked against `116696a11`. The planning, state and operator chapter was read on `72d30c317` and re-checked against `93eae9075`. Its row count is the number of safeguards read, not a claim that the area has no others; the chapter lists what it did not read.
