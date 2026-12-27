# Horizon — the track lifecycle (plan-gate → work → close → auto-close)

`docs/core/HORIZON_PLANNING.md` is the command-surface reference (what each verb
does). This doc is the **narrative**: how a single track moves from born-planned to
closed, where the plan-first gate is enforced, and how auto-close keeps the horizon
in sync with git reality. It is grounded in `scripts/planning_cli.py`,
`scripts/lib/track_reconciler.py`, `scripts/lib/objective_reconcile.py`,
`scripts/lib/dispatch_cli.py`, and `scripts/hooks/session_reconcile_autoclose.sh`.

## The one-line model

A track is **born plan-gated** and stays blocked until its plan passes; work is
**dispatched** (the door enforces the gate); the PR **merges**; **reconcile** closes
the track against merged-PR evidence — but only if the plan gate was actually
resolved. Evidence of completion, not a hand-edited list, is what closes a track.

## The stages

```
  add / roadmap sync
        │
        ▼
  [ queued + plan-gated ]   ← OI-PLAN-<track> blocker seeded (_seed_plan_blocker)
        │
        │  plan-gate run  (PASS or REVISE)   OR   plan-gate attest (operator, approval-id)
        ▼
  [ queued, gate passed ]   ← OI-PLAN blocker resolved_at stamped (_resolve_plan_blocker)
        │
        │  dispatch  ── DOOR ENFORCES the gate (ADR-030) ──►  worker  ──►  PR
        ▼
  [ PR open ]
        │  merge (track_id linkage → tracks.pr_ref auto-populated)
        ▼
  [ merged ]
        │  reconcile  (confirms merged-PR evidence via gh)
        ▼
  [ CONFIRMED ]
        │  close_track_if_done  (revalidate: pr_ref match + NO unresolved blocker + phase eligible)
        ▼
  [ done ]
```

### 1. Birth — born plan-gated

`vnx horizon add` (or a ROADMAP sync) creates a track at phase `queued` and calls
`_seed_plan_blocker`: a synthetic `OI-PLAN-<track>` open-item with `link_type='blocks'`
and `resolved_at IS NULL`. `reconcile_track` derives `derived_status='blocked'` from
that unresolved blocker. The track is now **plan-gated**: nothing should proceed until
one read round ends in PASS or REVISE.

**Plan scope (since P1 of `plan-gate-alleen-voor-architectuur`).** Only an
`architecture` track is born plan-gated. A track created since P1 carries
`plan_scope` in `tracks.metadata_json`, next to `lane_hint`: `architecture` (it gets
`OI-PLAN-<track>`) or `light` (no plan-gate). `vnx horizon add` requires `--plan-scope architecture|light`
and refuses without it. A track is `architecture` when it brings new functionality or a
large change **and** how to do it is still open; `--plan-question "<one sentence>"` names
that question and is required with `architecture` (refused with `light`). A repair, docs, a
removal already decided or a small addition on an existing pattern is `light`. The question
is stored as `plan_question` next to `plan_scope`, shown by `vnx horizon show`, and stands at
the top of the plan text the seat reads. A track from before 2026-12-12 has none: `show` says
"no design question recorded" and nothing refuses it.

The scope moves **only by hand**: no path, task class or deliverable count changes it.
`vnx horizon set-plan-scope <track> architecture --reason "..." --plan-question "..."` seeds
`OI-PLAN-<track>` unless the track already has a plan-gate record; a resolved one is never
reopened, and the scope and the seed commit in one transaction. A stored `architecture`
track with no `OI-PLAN` row of any status (a `horizon add` whose seed failed) gets one
on the next build dispatch at the door or by the same command. Down is
`vnx horizon set-plan-scope <track> light --reason "..."`, which leaves `OI-PLAN` and the question as they
are. Every change writes one `track_plan_scope_set` line (old, new, reason, rule) to
`track_events.ndjson`, the scope chosen at `horizon add` included (old `none`, rule
`horizon add`), and `vnx horizon show` names the scope and the rule that set it.
`objective sync` never touches `plan_scope`, `plan_question` or `lane_hint`: the ROADMAP seeder's write
keeps them as stored at write time. A track from before P1 has no `plan_scope`: it
reads as `architecture` with an open `OI-PLAN` and as `light` without one, and reading
writes nothing.

### 2. Plan gate — pass the plan before the work

Two ways to resolve the `OI-PLAN` blocker (both call `_resolve_plan_blocker`, which
stamps `resolved_at` and reconciles):

- **`vnx horizon plan-gate run <track>`** — runs the plan-first panel over the plan
  text; on PASS the blocker resolves. `--doc <plan-doc>` names a plan document and is
  the intended default when one exists; without it the track's `goal_state` is the
  plan. A `goal_state` under `goal_min_chars` meaningful characters
  (whitespace-stripped, `configs/plan_gate_panel.yaml`) is refused loud (exit 2) naming
  the measured length, the threshold, and the remediation (fill the goal or pass
  `--doc`). When both are present, `--doc` wins explicitly and the output names the
  ignored goal.
- **`vnx horizon plan-gate attest <track> --reason R --approval-id T`** — the operator
  escape-hatch: attest the gate as passed without re-running the panel. The code requires
  a reason and an approval-id and does not check who gives them; the deviation is recorded.

How many seats read the plan: one (codex) by default, and a second (opus) in the same
run when the first returns BLOCK. Both read from the start when a dispatch path is in the
schema, security or `outside-repo` class. The run prints the composition as a
`plan-gate seats: ...` line on stderr. Rule, trace lines and rounds per plan version:
`docs/core/HORIZON_PLANNING.md`, section "Plan-gate composition".

After either, `derived_status` returns to `queued` (unblocked).

### 3. Enforcement — the gate has teeth (ADR-030)

Historically the `OI-PLAN` blocker was consulted **only at close-time**, so a track
could be dispatched and merged with its plan gate never passing (build-before-plan —
see the failure mode below). ADR-030 enforces the gate at the dispatch door,
through one read-only check (`scripts/lib/plan_gate_enforcement.py`), rolled out
advisory-first via `VNX_PLAN_GATE_ENFORCE` (`off | advisory | required`, default
`advisory`; operator override `VNX_OVERRIDE_PLAN_GATE=1` with `VNX_OVERRIDE_PLAN_GATE_REASON`, audited):

- **Dispatch door** (`dispatch_cli._check_track_link_verdict`) — a track-linked
  dispatch whose plan gate is unresolved gets a WARN (`advisory`) or a blocking
  reject (`required`). Shipped. P3 rules and codes: `docs/modules/plan-gate-panel.md`.

The door reads the state of the track in the store. The merge door reads no plan gate and
gets no second proof beside that state (ADR-030, amendment 2026-12-24).

**Evidence file.** Every plan-gate pass leaves one `plan_gate_pass` record in
`.vnx-attest/plan-gates.ndjson` under the repo root: a read round that ended in
PASS or REVISE, a derived zero-seat pass and an operator `attest` (records before 2026-12-12
also name a tiebreaker START or STOP). The record holds the track
id, the project id, the resolver (`run` or `attest`), the time, and when known the seats,
the scope, the approval id, the reason and the governance variant. Each line is
hash-chained to the one before it (`prev_hash`, appended under the ADR-034 flock), whatever
`VNX_HASH_CHAIN_REQUIRED` says. `plan-gate run` and `attest` pass no signing key, so their
record is chained and unsigned: it does not prove who wrote it.
`vnx horizon plan-gate sign <track> --key <key> --identity <identity>` appends a signed copy of the
latest record; a newer run or attest is unsigned again. Nothing is
written for a REVISE, BLOCK, infrastructure failure or refused run. A failed ledger write
prints a warning and the blocker stays resolved. A companion file,
`.vnx-attest/plan-gate-seats.ndjson`, holds one `plan_gate_seat` record per panelist per
run. The writer is `scripts/lib/plan_gate_evidence.py` `emit_plan_gate_pass`;
`verify_plan_gate_pass` reads the chain back and answers verified, present-unsigned or
absent.

Who reads the record, and what is refused without it:

- **Promotion.** `vnx deliverable promote` by a T0 reads it (`cmd_deliverable_promote` through
  `plan_gate_enforcement.verify_promotion_grant`). `VNX_T0_PROMOTION_MANDATE` `off` (default, plus the
  opt-in of the track) and `signed` need a signature that verifies; `plan_gate_cleared` also accepts an
  unsigned record, and a light track without one. For actor class `operator` the record is not read;
  every other class is refused. `vnx deliverable list --json` shows the answer for a T0 as `promote_grant`.
  A refusal for who asks names the command the operator runs, and `VNX_T0_PROMOTION_MANDATE` when the setting is the reason.
  `vnx deliverable promote --track <track>` is for the operator only: it lists the proposed deliverables and promotes exactly those after the operator types their number (learning and dreaming outcomes stay per item).
- **Signing.** `cmd_plan_gate_sign` refuses without a record (exit 3), for an actor class other than
  `operator` (exit 2), and without a signer file that names the identity (exit 4).

What is on and what is not. The chain on `plan-gates.ndjson` is always on: `emit_plan_gate_pass`
appends through `ndjson_hash_chain.append_chained_entry`, so the per-project switch that
the receipt ledger needs does not apply here. Nothing refuses a merge on a missing or broken record today. To check the
chain by hand, run `python3 scripts/audit_chain.py verify .vnx-attest/plan-gates.ndjson`
from the repo root: exit 0 `verified`, exit 1 `broken` with the violations, exit 2
`unchained` when no line carries `prev_hash`. A verified chain checks internal hash
consistency only — each chained line's `prev_hash` matches the hash of the line before
it. It does not establish that no earlier line was changed or removed: rewriting an
earlier line and recomputing its successor's `prev_hash` (or removing a line and
re-anchoring the rest) still verifies with exit 0, because the check trusts whatever the
file itself holds. Without a trusted anchor outside the file, the chain cannot show that
history was never rewritten. It does not show who wrote a line.
The receipt ledger is different: its chain is available
per project and off by default (`docs/core/11_RECEIPT_FORMAT.md`, "Optional hash-chain
field"). Every lock in this chain and every way to open it:
`docs/core/LOCKS_AND_RELEASES.md`.

### 4. Work — dispatch → PR

Gated work leaves Horizon through the single-entry door (`vnx dispatch`; see
`docs/core/DISPATCH_RULES.md`). The dispatch spec carries `track_id` (TL-D1), which
the door validates (nonexistent / already-`done` / plan-gate-unresolved). A worker
runs; the deliverable lands as a PR.

### 5. Merge — provenance linkage

On merge, the track↔PR linkage auto-populates `tracks.pr_ref` from the dispatch's
`track_id`. A `[TL-<slug>]` tag in a PR title is the human-readable version of that
link — grep it when a `pr_ref` looks wrong (a mislinked `pr_ref` is how a track gets
falsely confirmed).

### 6. Reconcile — confirm against git reality

`vnx horizon reconcile` verifies each track's `pr_ref` merge state via `gh` and
nominates CONFIRMED tracks for close. `--apply` writes; without it, it is advisory
(CHECK) and only reports. `reconcile-review` records a post-run verdict; `reconcile-
streak` reports the clean-run streak (now observability-only — see auto-close).

Reconcile also ends the deliverable stubs of a track whose declared phase is `done`. In
`scripts/lib/track_reconciler.py`, `_reconcile_deliverable_dispatches` (OI-840, OI-1969)
runs inside `reconcile_track` before the derived status is computed. A deliverable is a
`dispatches` row of the track with a non-empty `output_ref`. The function writes nothing
unless the track's `phase` is `done` and every non-deliverable dispatch of the track is
in a terminal state (`completed`, `expired`, `dead_letter`); zero real dispatches is
terminal by definition. Only then, for each deliverable of the track that is not yet
`completed`, `expired` or `dead_letter`: a `proposed` stub moves to `expired` with a
`coordination_events` row `deliverable_expired_on_done` (nothing was built), and every
other non-terminal stub (`ready` and the in-flight states) moves to `completed` with a
row `deliverable_auto_completed`, both with actor `reconciler`. Merged-PR or track-level
evidence never completes a stub: nothing links a worker dispatch to the deliverable it
implements, so the reconciler only reports such stubs as close candidates
(`deliverable_close_candidates`) for `vnx deliverable close --evidence`. The function
does not ask GitHub itself, does not set `pr_ref` or `operator_approved_at`, does not
look at the plan gate, an `OI-PLAN` blocker or the promote state, and writes no receipt.
It runs on every `reconcile_track` or `reconcile_all_tracks` call, so a check-mode
`vnx horizon reconcile` writes these transitions too. It is idempotent. #2048
(`6de7fdbc8`) landed this rule after OI-1969: on 2026-10-04 a follow-up deliverable
proposed on a track with merged PRs was completed within minutes, without a promote;
today that stub expires instead.

### 7. Close — evidence + revalidation

`close_track_if_done` (called by reconcile with a system actor + an
`auto-reconcile-<run_id>` approval-id) does a **close-time revalidation** BEFORE any
write:

1. `pr_ref` still matches the nomination snapshot.
2. **No unresolved blocker** — `SELECT ... link_type='blocks' AND resolved_at IS NULL`.
3. Declared phase still eligible (`queued`/`active`).

Any mismatch returns `stale_candidate` with **zero DB writes** (the conservative
two-stage safeguard: a track must survive revalidation to close). On success it walks
the phase graph to `done`. So **a track with an unresolved plan-gate blocker never
closes**, even when its PR is verified merged — check (2) blocks it.

### 8. Auto-close — keep the horizon in sync without a human sweep

One tick runs `reconcile --apply` so merged tracks close on their own:

- **SessionStart hook** (`scripts/hooks/session_reconcile_autoclose.sh`) — fires on the
  interactive operator session (it has keychain `gh` auth that a headless launchd
  context lacks). **Auto-close is ON by default** (`VNX_AUTO_CLOSE` defaults to `1`;
  opt out with `VNX_AUTO_CLOSE=0` → advisory CHECK).

The SessionStart worker is **bound to the session's lifetime** (OI-873/OI-877):
it records its pid in a per-session marker under `$VNX_STATE_DIR/session_reconcile/`
(resolved via `vnx_paths` — the central store is the SSOT, never a repo-local
`.vnx-data/state`), and the **SessionEnd hook**
(`scripts/hooks/session_reconcile_cleanup.sh`) kills the worker's process tree when
the session ends. A reconcile can therefore never outlive its session and hold the
coordination DB write lock fleet-wide. The 900s runtime bound and the flock
singleton stay as further backstops, not replacements.

The `reconcile-streak` (7 clean runs + a reviewed candidate) is **no longer a gate**
on the flip — it is computed for observability only (operator directive 2026-07-10).
The durable safeguard is close-time revalidation (§7), not the streak.

## The failure mode this cycle is built to prevent

**Build-before-plan.** If work is done and merged without the plan gate ever passing,
the track's `OI-PLAN` blocker stays unresolved. Reconcile confirms the merge, but
close-time revalidation (§7 check 2) returns `stale_candidate` — the track is stuck
`queued`/`blocked` forever, surfacing as a pile of done-but-unclosable tracks. This is
a symptom; the disease is missing enforcement at dispatch, which ADR-030 closes
going forward (in mode `required`; `advisory` only warns). Clearing an existing backlog requires an operator `plan-gate attest`
(or a retroactive panel run) per verified-done track — enforcement stops the *new*
occurrence, it does not rewrite history.

## Related

- `docs/core/HORIZON_PLANNING.md` — the command-surface reference (verbs).
- `docs/core/DISPATCH_RULES.md` — how gated work leaves Horizon and runs.
- `docs/governance/decisions/ADR-030-plan-first-gate-enforcement.md` — the enforcement decision.
- `docs/governance/decisions/ADR-026-per-project-store-with-governance-federation.md` — where the tracks DB lives.
