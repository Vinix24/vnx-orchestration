# ADR-132 - A Claude T0 may compact, and new work waits until the brief was read

**Status:** Accepted 2027-01-01 (operator decision B-20270101-f8e0ae49, track `compaction-with-a-fresh-brief`, dispatch `dlv-9d3cb1a1c723`).
**Date:** 2027-01-01
**Cross-refs:** ADR-005 (append-only ledger), ADR-108 (the codex T0, decision 8).
**Replaces:** the Claude rule that followed from the operator decision of 2026-09-25: an automatic compaction means a rotation. The bands of that decision stay.

## Context

The guard treated a transcript with an automatic compaction as 500,000 tokens for the rest of the session: every new dispatch was refused and a rotation demanded, also when the brief had been read again.

Measured on 120 questions about the work: 96 right answers after a compaction plus the brief, 89 after a compaction alone, 67 after a rotation. In a chain of three compactions a session kept 2 of 8 work rules without the brief and 5 of 8 with it; after a rotation it kept 5 of 8.

## Decision

**1. A Claude T0 may compact.** A full session compacts itself and goes on. The guard derives no rotation from it: the level follows the measured size only.

**2. New work waits until the brief was read.** After any compaction a new dispatch, staging, `gh pr create` and a new `/goal` are refused until one complete `Read` of `daily-log/handoff.md`. A read that returned only the first page does not count; a brief that one `Read` cannot hold is shortened first. A project without a brief is asked nothing.

**3. A rotation stays possible on request.** The bands, the spawner, the latch and the receipts of a rotation do not change.

## The losses that ADR-108 names under "Why not option B"

| Loss | What happens with it |
|---|---|
| The build-log wrap | The build-log notes are no longer forced at a compaction. The brief is. |
| The handoff and the fresh `t0_state.json` of `/kickoff` | The guard asks for the brief. The SessionStart hooks run again after a compaction and give the state. |
| An active `/goal` | It goes on: it is the same session, so there is nothing to carry over. |
| The receipts | Part three of this track writes one receipt per compaction. Until it merges, a compaction stands only in the transcript. |

## What the ledger holds

A refusal of the guard changes no state and is not in the ledger, as today for the bands. The compaction itself is an event, and part three records it.

## Consequences

- ADR-108 decision 8 is about a codex T0 and stays as it is: the compaction of codex has no event that was measured, so the guard could not tell when to ask for the brief.
- The brief is now what carries the work rules across a compaction. A stale brief is read and counts: the guard checks the read, not the age.
