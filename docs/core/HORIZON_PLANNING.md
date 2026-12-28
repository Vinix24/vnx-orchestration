# Horizon — the planning layer

Horizon is VNX's planning surface: the named home for objectives (tracks),
their deliverables, and the plan-first gate that guards them. It is exposed as
the `vnx horizon` command group (shipped in #1014) and backed by the tracks
database, which is the single source of truth for the roadmap.

The implementation is `vnx_cli/commands/horizon.py` — a thin, tenant-safe
delegate over the existing planning engine (`scripts/planning_cli.py` `cmd_*`
functions + `objective_reconcile`). No planning logic lives in the command
group itself; every verb forwards to the engine after binding a tenant-safe
state directory and a resolved `project_id`.

## Why it has a name

Before Horizon the planning surface was a loose set of `bin/vnx objective`
shell commands and a `pm` skill. Naming it — one module, one command group,
one skill — makes the roadmap addressable and prevents drift: the roadmap is
the tracks DB, reached through `vnx horizon`, not a hand-maintained file.

## Command surface

`vnx horizon <verb>` exposes three domains.

### Objective (track) verbs

| Verb | Purpose |
|---|---|
| `add` | Register a new objective (track). `--plan-scope architecture\|light` is required: `architecture` also requires `--plan-question "<one sentence>"` and seeds `OI-PLAN-<track>` (born plan-gated), `light` seeds nothing. Without them the command refuses and creates nothing. Only `set-plan-scope` moves the scope later (see "Plan scope" below). |
| `list` | List objectives with phase/horizon/blocked state, plus a short `scope:` tag (`arch`/`light`) at the end of each line. |
| `show` | Show one objective in detail, including `plan_scope`, what set it and the design question. |
| `set-plan-scope` | Set a track's `plan_scope` by hand; `--reason` is required, and `--plan-question` for `architecture`. The only command that moves a scope; it never closes or attests `OI-PLAN` (see `docs/core/HORIZON_LIFECYCLE.md` stage 1). |
| `sync` | Reconcile track rows against their declared source. |
| `drift` | Advisory drift report; the reconciler persists `tracks.derived_status` + a `planning_drift.json` summary (never `tracks.phase`). |
| `reconcile` | Close/advance tracks against merged-PR evidence (`--apply` to write). |
| `reconcile-review` | Record a post-run review verdict (`ok`/`false-candidate`) for a reconcile run in `reconcile_history.ndjson`. |
| `reconcile-streak` | Report the auto-close streak (gates `VNX_AUTO_CLOSE`). |
| `closeout` | Read-only check whether a track is complete, without a model: `vnx objective closeout <track> [--json]`. Each check is `pass`, `fail` or `unmeasured` (see "Closeout check"). Writes nothing without `--stage-review`. |
| `close` | Advance a track's phase to done (human-gated transition). Reads the closeout first, as `VNX_TRACK_CLOSEOUT_GATE` says (see "Closeout check"); `--run-commands` lets it run the `check:` commands. |
| `reopen` | Reopen a closed track. |

### Closeout check

`vnx objective closeout <track> [--json]` (logic in `scripts/lib/track_closeout.py`) reads the store, `open_items.json` and GitHub (`gh`, `--repo-root` names the repository), writes nothing to the store, and scopes every read by `project_id`.

- `deliverables` passes when every deliverable is `completed`, or `withdrawn` with a reason (its `deliverable_withdrawn` event); a `failed`, `timed_out` or `dead_letter` row counts only when a later round `<id>-rK` or `<id>-<letter>` completed, and that round is named.
- `open_items` passes when every item linked to the track, or created by one of its dispatches, is `done`, `wontfix`, `deferred` with a reason, or linked to another track that is not done. The track's own plan point `OI-PLAN-<track>` is judged from its link row in the store, not from `open_items.json`: resolved passes with its reason, open fails with `plan not read`, a row that cannot be judged is `unmeasured`. A linked `gate:phantom_guard:<dispatch-id>` finding follows the same rules; open fails with `finding still open`.
- `pull_requests` passes when every PR in the track's `pr_ref` is `MERGED`; a PR that is open or closed unmerged fails, and one GitHub cannot return is `unmeasured`.
- `ci_on_main` passes when `VNX CI` has conclusion `success` on the track's last merge commit, or on a later main commit that contains it; the commit and run id are named. A `failure` on the merge commit with no later containing success fails.
- `done_when` runs the `goal_state` lines ``check: `<command>` [expect: <text>]`` with `--run-commands`, in a temporary worktree of the fetched `origin/main`: exit code 0 (and the text in stdout) passes. No shell, no pipe or redirect, first word `python3`, `pytest`, `git`, `gh`, `./bin/vnx` or `bash <script in the tree>`, limit `VNX_CLOSEOUT_COMMAND_TIMEOUT`. Without the flag, or with no declared line, it is `unmeasured` and starts nothing. The commands are trusted input: the allowlist is not a sandbox.
- `track_review` asks one review seat over the whole track (`scripts/lib/track_closeout_review.py`) when its plan scope is `architecture` or a merged PR touched a security path (`pr_size_policy.is_security_path`); an unreadable scope or policy counts as yes, and a light track without such a path passes without a seat. The range runs from main before the first PR to the last merge, limited to the files of the track's own PRs. `--stage-review` stages one read-only `code-reviewer` dispatch for that range and prints its id; it never fires it (`vnx dispatch <id>` does), and a second call returns the same id. The check passes on a pass verdict for exactly this range, fails on a rejection, and is `unmeasured` when nothing was staged or reported, no verdict is readable, or a PR is not read as merged. A new merge is a new range and asks a new review.

`unmeasured` also means a source could not be read (GitHub unreachable, `open_items.json` absent) or nothing was recorded; it is never a pass. Exit codes: `0` all pass, `1` a `fail`, `2` no `fail` but something `unmeasured`, `3` unknown track in this project. An unreadable store is `2`, reason on stderr.

`vnx objective close` reads this result (`scripts/lib/track_close_gate.py`) after its own checks and before the first phase step. The config key `VNX_TRACK_CLOSEOUT_GATE` decides what it does; a value that is unknown or cannot be read counts as `refuse`, and the message names the value and its source.

`off` runs no closeout and says so. `warn` (default) names every check that is not `pass`, and closes. `refuse` closes only when every check passes. Otherwise (also an unreadable store or an exception) exit `2`, the phase, history and `pr_ref` stay as they are, and one point opens in the operator inbox, which closes by itself when the track is done.

A close that goes on writes a `track_closeout_gate` event to `track_events.ndjson` first, with the setting, the exit code and the names of the checks that did not pass. The dry run shows the same result, writes no event and opens no point. `--attest` is never refused by the gate: it runs the closeout too (not under `off`), and its `track_ops_attest` event carries the same fields under `closeout`.

The gate binds `close` only. `vnx objective reconcile --apply` (also as the SessionStart auto-close), a direct call of `track_reconciler.close_track_if_done` and `vnx track done` close a track without a closeout. `vnx track done` does ask for the close evidence of `close` (derived status `done`, else exit `2` and nothing is written), but runs no closeout check.

### Deliverable verbs

Nested under `vnx horizon deliverable <verb>` and also available as the
top-level alias `vnx deliverable <verb>`:

| Verb | Purpose |
|---|---|
| `add` | Add a deliverable to a track (optional `--task-class`/`--routing-floor`/`--dispatch-paths`/`--depends-on dlv-a,dlv-b`). With `--depends-on` the insert and every hard dependency share one `BEGIN IMMEDIATE`: an unknown id or a cycle refuses the whole add (exit 2, the reason on stderr) and leaves no deliverable behind. A deliverable with `--task-class 03_refactoring` on a `light` track makes it `architecture` and seeds `OI-PLAN-<track>`; the output says so in one line. How many deliverables a track has never counts. |
| `list` | List a track's deliverables, incl. `task_class`/`routing_floor` (explicit "not set" when absent). |
| `promote` | Promote a deliverable (proposed → ready; human gate). Not the only way out of `proposed`: the reconciler completes a deliverable of a track whose real work is done without a promote (see `docs/core/HORIZON_LIFECYCLE.md` stage 6). |
| `close` | afboeken (done): close a ready deliverable → completed (PR evidence as the caller gives it; the attestation `operator` is a fixed text). The reconciler can also complete a deliverable by itself (`deliverable_auto_completed`, stage 6 of the lifecycle). |
| `set` | Tag an EXISTING deliverable with `task_class`/`routing_floor`/`dispatch_paths` — the rubric fields the plan-gate reads (see `_format_deliverable_for_plan`), and the paths a plan-gate run reads when it names none. |
| `depend` | `depend <dlv> --on <dlv> [--kind soft]`: record that a deliverable depends on another (ADR-096 §1-2, `scripts/lib/deliverable_dependencies.py`). An unknown id, an existing active edge or a cycle (named in the message) is refused with exit 2. A removed edge is restored. |
| `undepend` | `undepend <dlv> --on <dlv> --reason "<why>"`: the row stays with `removed_at` and `removed_reason`; an empty reason is refused. |
| `deps` | `deps <dlv> [--json]`: active and removed dependencies of a deliverable, both directions, within one project (ADR-007). Whether a predecessor is satisfied is not read here (B2). |

A deliverable has more than one way to `completed`. `deliverable close` is the command path. The reconciler is the other: `track_reconciler._reconcile_deliverable_dispatches` (OI-840, OI-1969) ends the deliverable stubs of a track whose declared phase is `done`. It writes nothing unless `tracks.phase == 'done'` and every non-deliverable dispatch of the track is terminal (`completed`, `expired` or `dead_letter`); then a `proposed` stub becomes `expired` (event `deliverable_expired_on_done`: nothing was built) and every other non-terminal stub becomes `completed` (event `deliverable_auto_completed`, actor `reconciler`), with no promote and no close command. Merged-PR or track-level evidence alone never completes a stub. It runs inside every `reconcile_track` call, `vnx horizon reconcile` in check mode included. The full rule is in `docs/core/HORIZON_LIFECYCLE.md` stage 6.

### Plan scope

Since #2110 a new track carries one `plan_scope` in `tracks.metadata_json` (`scripts/lib/plan_scope.py`): `architecture` (the track has a plan-gate, `OI-PLAN-<track>`) or `light` (it has none). A track created before P1 carries no `plan_scope` key; it reads as `architecture` with an open `OI-PLAN` and as `light` without one, and reading writes nothing.

- **One scope per track.** `vnx horizon add` requires `--plan-scope`; `bin/vnx horizon add --help` lists it as REQUIRED for a new track.
- **Architecture needs an open design question.** New functionality or a large change whose "how" is still open is `architecture`, and `--plan-question "<one sentence>"` is required with it. A repair, docs, a removal already decided or a small addition on an existing pattern is `light`.
- **Only a person moves it.** `vnx horizon set-plan-scope` needs `--reason`, and `--plan-question` on the way up; going down does not close `OI-PLAN`. No path, task class or deliverable count changes a scope.
- **New functionality needs a track.** A writing `01_code_generation` dispatch without a `track_id` gets `plan_gate_track_unlinked` at the door (`docs/modules/plan-gate-panel.md`).

Birth, the transaction and the event line: `docs/core/HORIZON_LIFECYCLE.md` stage 1.

### Plan-gate verbs

Nested under `vnx horizon plan-gate <verb>`:

| Verb | Purpose |
|---|---|
| `seed` | Seed the `OI-PLAN-<track>` blocker so the track is born plan-gated. |
| `run` | Run the plan-first panel over the plan text; on PASS the blocker resolves. The plan text comes from `--doc <path>` when given, otherwise from the track's `goal_state` plus its deliverables (see below). A `goal_state` under `goal_min_chars` meaningful characters (whitespace-stripped, `configs/plan_gate_panel.yaml`), or a track with zero deliverables, is refused loud; `--doc` wins explicitly over goal+deliverables, and the output names which source the gate judged. |
| `status` | Show a track's plan-gate state + `derived_status`. |
| `attest` | Operator escape-hatch: attest the gate as passed without re-running the panel; requires `--reason` and `--approval-id`. Writes a `plan_gate_pass` record to `.vnx-attest/plan-gates.ndjson` (see `docs/core/HORIZON_LIFECYCLE.md` stage 3). |
| `missing-reasons` | Read-only audit: list resolved plan-gate blockers that carry no `resolution_reason`. |
| `backfill-reason` | Record the missing `resolution_reason` on an already-resolved row; refuses an unresolved row and refuses to overwrite an existing reason. |
| `reblock` | Put back a wrongly-lifted blocker (track is blocked again); the reversal stays visible in `resolution_reason`. |

## Deliverable metadata: task_class and routing_floor (since #1560/#1562)

`task_class` and `routing_floor` are two optional fields on a deliverable that
exist for one reason: the plan-gate rubric reads them. `_format_deliverable_for_plan`
renders every deliverable into the plan text the panel reviews, and rubric
axis 3 (deliverables — scoped, tagged with a `task_class`) and axis 5 (a
routing FLOOR per deliverable) judge exactly these two fields. A deliverable
that carries neither is not an error — the field renders as an explicit
`(missing — not set on this deliverable)` line rather than being silently
dropped, so the panel can tell "not set" from "not shown".

Two commands write them, both validating `--task-class` against the same
closed set and leaving `--routing-floor` as free text (no canonical
vocabulary for it exists anywhere in the repo):

- **`vnx deliverable add --objective <track_id> --output-kind <kind> --title
  "..." [--task-class CLASS] [--routing-floor FLOOR]`** — sets them at
  creation time. Both flags are optional here.
- **`vnx deliverable set <dispatch_id> [--task-class CLASS] [--routing-floor
  FLOOR]`** — tags an EXISTING deliverable. At least one of the two flags is
  required (a bare `set` with neither refuses: "nothing to set"). This is a
  PATCH, not a replace: passing `--task-class` alone leaves an existing
  `routing_floor` (or its absence) untouched, and `title`/other metadata
  survive unmodified. It exists because `add` always mints a fresh
  `dispatch_id`, so it cannot be reused to tag a deliverable that already
  exists.

Both write into the deliverable's existing `metadata_json` blob — no schema
change, no new column, no new ADR-007 uniqueness constraint. `vnx deliverable
list` surfaces both fields, explicitly marked "not set" when absent, same as
the plan text does.

`task_class` is validated against the smart-router closed set
(`scripts/lib/smart_router.py::TASK_CLASSES`); an unknown value is refused
with the valid list in the error, both for `add` and for `set`:

- `01_code_generation`
- `02_code_review`
- `03_refactoring`
- `04_documentation`
- `05_debugging`
- `06_design`
- `07_translation`

Example:

```
vnx deliverable set dlv-abc123 --task-class 01_code_generation --routing-floor sonnet
```

## Plan-gate composition — one seat, a second on BLOCK (since P2)

Operator decision 2026-10-17 (track `plan-gate-alleen-voor-architectuur`, P2).
Until then the governance variant sized the panel (#1507): zero seats for docs,
up to three for core paths, and all five for a new feature. That ladder is gone.
The measurement behind the change: codex alone landed on the five-seat panel's
outcome in 35 of 36 runs.

- **One default seat.** `configs/plan_gate_panel.yaml` names `default_seat`
  (codex) and `escalation_seat` (opus); `plan_gate_panel.compose_panel` builds a
  run from them. One readable PASS from the default seat certifies the gate.
- **A second seat on BLOCK.** When the default seat returns BLOCK, the
  escalation seat reads the same plan in the same run, and `apply_panel_rule`
  decides over both verdicts. A REVISE does not escalate.
- **Both seats from the start for schema, security and outside-repo paths
  (since P1, #2110).** When the run's `--dispatch-paths` (or, when the run
  names none, the `dispatch_paths` of the track's deliverables) fall in the
  schema, security or `outside-repo` class
  (`plan_gate_panel.second_seat_from_start`), both seats read the plan in its
  first round and a PASS needs both readable verdicts (quorum 2). The trace says
  `both seats from the start (<class> path <path>)`.
- **Both seats from the start for irreversible paths (ADR-030, amendment
  2026-10-25).** After those classes, a path in an irreversible category of
  `smart_router.irreversible_path_category` brings the second seat in too:
  `schema-migration`, `receipt-format` (the receipt and ledger format files),
  `fleet-default` (`agents/`, `skills/`, `.claude/skills/`, `.claude/terminals/`),
  named in that order. The trace says
  `both seats from the start (irreversible <category> path <path>)`. A plan
  that touches only `docs/` keeps one seat.
- **An operator override** (`--panel-seats <labels>`) runs exactly the seats it
  names, without escalation, under the quorum of two for several seats. The
  trace logs it as `plan-gate override:` and names the default seat it replaced.
- **The variant stays on the record.** `smart_router.derive_variant` still
  classifies the touched paths (`core` / `code` / `business` / `docs`, strictest
  wins, irreversible work is `coding-strict`). The result lands in the trace and
  on the round record as `governance_variant`, so the history stays readable. It
  no longer decides how many seats sit.

Every run prints its composition on stderr before the seats read. One seat:
`plan-gate seats: weight=default -> 1 seat(s) by default (codex); opus reads on BLOCK.`
Both seats from the start:
`plan-gate seats: weight=default -> 2 seat(s) by default (codex, opus); both seats from the start (security path hooks/x.sh).`
An operator override starts `plan-gate override:` instead (`scripts/planning_cli.py`
`_derive_panel_weight`).

### Planning gaps next to the verdict (warn-first, B9)

Every seat round also reports the planning gaps of the plan it read: a
deliverable in `proposed`/`ready` with no `dispatch_paths` (`no_paths`), a plan
row whose predecessor has no `deliverable_dependencies` row at all
(`missing_dependency`; a row removed with `undepend` was removed on purpose and
is not a gap), a row no deliverable of the track answers to (`unmapped_row`), a
row the plan-table parser could not read (`unreadable_row`), and a document
without a deliverable table (`no_table`). They appear in `--json` as
`planning_gaps` and on stdout as one
`planning_gap <kind> <deliverable or label>: <detail>` line each, or
`planning_gaps: none`. An unreadable store or document is one `unknown` gap
naming the reason, never silence. **The gaps never change the verdict or the
exit code** (operator decision 2026-11-19: warn-first; a later measurement
decides whether they ever weigh). `scripts/lib/plan_gaps.py` reads the store
read-only.

### One read round per plan version

One read round decides (operator decision 2026-12-12, B-20261212-b0205cce). What
it means is read from the seats' own verdicts (`plan_gate_tiebreaker.round_result`):

| The seat round | The track | Exit |
|---|---|---|
| readable PASS | `OI-PLAN` resolved | 0 |
| readable REVISE | `OI-PLAN` resolved; work the findings into the plan or the dispatch brief before building | 0 |
| BLOCK from any seat | stays blocked; change the plan, then run again | 2 |
| a required seat without a readable verdict (`INFRA_FAIL`, `INCOMPLETE`) | stays blocked; the version counts as unread | 1 |

Every seat round appends a `plan_gate_round` record to the seat ledger with the
sha256 of the plan (`plan_sha256`) and each seat's verdict (`seat_verdicts`). The
same version after a BLOCK is refused without a seat call (`route_plan_gate`). The
findings stay in `decision_ref` and the round record; the plan gate writes no open items.

## Plan source without --doc: goal_state plus deliverables, two refusal kinds (since #1560)

When `plan-gate run`/`plan-gate seed`'s panel is not fed `--doc <path>`, the
plan text it reviews is composed from the track's `goal_state` PLUS a
rendered block for each of the track's deliverables (id, output_kind, title,
status, `task_class`, `routing_floor` — see the section above). This exists
because rubric axes 3 and 5 judge deliverables directly: before this fix,
only the goal text reached the panel, and those two axes were structurally
unanswerable regardless of how many deliverables the track actually had
(measured: a 24-seat batch scored 22 revise / 2 block / 0 pass, with a
4-deliverable track refused twice on "no deliverables"). `--doc` still wins
explicitly over this composition — passing it skips the deliverables read
entirely, and a non-empty `goal_state` is marked `ignored_goal` in the trace.

`resolve_plan_source` (`scripts/planning_cli.py`) refuses loud — raising
`PlanRefusal`, tagged by `.kind` — before a panel round is ever burned on a
plan it structurally cannot judge. There are two distinct refusal kinds, and
an operator hitting either needs a different fix:

| `PlanRefusal.kind` | Trigger | What the operator does |
|---|---|---|
| `thin_goal` | `goal_state` has fewer than `goal_min_chars` MEANINGFUL characters (whitespace-stripped; default 200, `configs/plan_gate_panel.yaml`) | Fill in the track's goal to at least the threshold, or pass `--doc <path>` with a plan document. |
| `no_deliverables` | `goal_state` clears the length floor, but the track has zero deliverables | `vnx deliverable add --objective <track_id> --output-kind <kind> --title "..."`, or pass `--doc <path>` with a plan document. |

The non-intuitive half: **a thick goal with zero deliverables still
refuses.** `goal_min_chars` is only an emptiness floor on the goal field
alone (a goal of 200 spaces is refused too, since the length is measured
after stripping whitespace) — it is not a plannability test. The deliverable
check is independent and unconditional: any track with no `--doc` must have
at least one deliverable, no matter how long or detailed its `goal_state` is.

Both refusals surface identically at the CLI (exit code 2, track stays
blocked) and are distinguished in the batch tally
(`cmd_plan_gate_batch`/`configs`) as separate outcome buckets:
`REFUSED_THIN` (`GEWEIGERD-te-dun`) and `REFUSED_NO_DELIVERABLES`
(`GEWEIGERD-geen-deliverables`), so a batch run's summary never conflates
"the goal needs more text" with "the track needs a deliverable".

## Tenant-safe resolution (critical)

Two resolution rules keep Horizon from writing to the wrong store — the exact
class of bug the module was built to prevent.

**State directory.** `planning_cli._resolve_state_dir` resolves the
REPO-LOCAL `<git-root>/.vnx-data/state` — the degraded path that crashes when
run outside a repo and is invisible to the central roadmap. Horizon NEVER
calls it. Every verb resolves the CENTRAL data root via
`_engine.resolve_data_root` (the same resolver `vnx track` / `vnx status` use)
and passes the result as an explicit `state_dir` override to the delegated
`cmd_*` function. See `resolve_state_dir` (`horizon.py:37`).

**Project id (ADR-007).** `--project-id` defaults to `None` at the argparse
layer, never to `'vnx-dev'`. When omitted it is resolved from
`VNX_PROJECT_ID`, a `.vnx-project-id` marker, or the git remote (via
`project_root.resolve_project_id`). If none of those is unambiguous, the
command refuses with exit code 2 rather than silently defaulting — so a
cross-project write can never happen by accident. See `resolve_project_id`
(`horizon.py:46`).

The parity + isolation guarantees are covered by `tests/test_horizon_parity.py`
(#1018): verb/flag/exit-code parity with `planning_cli` against a temp central
store, `--help` parity, and an ADR-007 cross-project isolation test with a
negative control (it fails if the resolver regresses).

## Aliases — one implementation, three entry names

`vnx objective <verb>` and `vnx deliverable <verb>` dispatch to the SAME
handler functions as `vnx horizon <verb>` / `vnx horizon deliverable <verb>`,
matching `bin/vnx`'s top-level `objective` / `deliverable` commands. Only these
two top-level aliases exist: `objective` covers the objective verbs, and
`deliverable` covers the deliverable verbs. The `plan-gate` group has NO
top-level alias — it is reached only through `vnx horizon plan-gate`.

## The roadmap is the tracks DB

Objectives added through `vnx horizon add` live in the tracks database in the
central per-project store (ADR-026), not in a checked-in roadmap file. A track
enters `queued` and is plan-gated: it stays blocked until the plan-first panel
passes, or the operator accepts it manually. There is no automatic round-cap
escape in the panel — a self-accept is a manual operator action with an
approval token:

    vnx horizon plan-gate attest <track_id> --reason "..." --approval-id ...

`attest` clears the `OI-PLAN-<track>` blocker through `_resolve_plan_blocker`,
which (since #1502) requires a non-empty `resolution_reason` and fails closed
otherwise. The reason is required because a gate lift without one is
indistinguishable from a mistake: the pre-fix write path dropped the reason on
87 of 109 lifted blockers (measured 2026-08-15 with
`vnx horizon plan-gate missing-reasons`; the count falls as `backfill-reason`
runs). Do NOT clear the blocker by hand via `tracks.unlink_open_item`. That
raw path writes the row directly and bypasses the reason requirement. Merged-PR
evidence closes tracks through `reconcile`, so declared status is grounded in
git reality rather than a hand-edited list.

## The skill

The planning skill is `horizon` (renamed from `pm` in #1015; `/pm` and `@pm`
still resolve as a backward-compat alias). It is the model-invocable front door
to the same surface — it plans work into Horizon and reasons over the tracks
DB, delegating the actual mutations to `vnx horizon`.

Load `skills/proportionality/SKILL.md` alongside planning to identify touched
risk classes, justify mechanisms and write a removal list. The same rubric is
available for manual plan-gate and code review use. Automatic integration is
separate work (doorloop-per-feature R4b/R4c); R4a adds no gate or receipt field.

## Related

- `docs/core/HORIZON_LIFECYCLE.md` — the narrative: a track from born-planned to closed (plan-gate → work → reconcile → close → auto-close), the ADR-030 enforcement, and the build-before-plan failure mode.
- `docs/core/DISPATCH_RULES.md` — how gated work leaves Horizon and runs.
- `docs/governance/decisions/ADR-007-multitenant-project-id-stamping.md` — the project-id rule.
- `docs/governance/decisions/ADR-026-per-project-store-with-governance-federation.md` — where the tracks DB lives.
