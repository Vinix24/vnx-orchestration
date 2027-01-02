# How work flows: from operator intent to a merged PR

One page that follows a piece of work through VNX and says, at every step, who decides there and what is checked. It is the walk. The catalogue of single mechanisms is `docs/core/SAFEGUARDS.md`; this page links into it and does not copy it.

Read on base `116696a11`. Every `path::symbol` was confirmed with `git grep` on that base (find one with `git grep -n "def <symbol>"`). No line numbers: they rot.

## How to read a step

Each step has four labels:

- **Who decides**: `mechanical` (code), `LLM` (a model) or `human` (a person). A step that is two says which part is which.
- **What is checked**: the condition the step holds.
- **When it fails**: the refusal or reason code, quoted as the code emits it. Some are Dutch; they are quoted as they are.
- **Where**: `path::symbol`.

Depth is by link. The lane, provider and gate rules are in `docs/core/DISPATCH_RULES.md`; the chain that stops an agent merging its own unreviewed change is in `docs/core/ENFORCEMENT_CHAIN.md`; the track state machine is in `docs/core/HORIZON_LIFECYCLE.md`; every lock and the way to open it is in `docs/core/LOCKS_AND_RELEASES.md`; the system picture is in `docs/core/00_VNX_ARCHITECTURE.md`.

## Where a model judges

A model judges in six places. In none of them does its output pass on its own word.

| Model step | What a model does | The deterministic check after it |
|---|---|---|
| The worker (step 8) | Writes the change, the report and the PR text | The lane never reads the worker's report, PR text or git config as proof. It checks the pushed tree and range (`check_pinned_tree`, `check_pushed_range`), scans added lines for secrets (`find_published_secrets`), reads the recorded pre-push result (`pre_push_state`), takes the PR text from the pinned commit (`_pr_text`), and a worker that claims completion with an empty diff is a phantom (`phantom_guard`). The report must pass `validate_body` and the receipt needs a real model (`_validate_model_present`). |
| The review seat (step 11) | Reads the diff, gives PASS or FAIL with blockers | The verdict is booked only for the head it reviewed, in the round ledger, with the cap counted by code (`record_result`, `review_rounds`). The merge door reads the stored record, not the seat's text (`check_review_gate_for_merge`). |
| The cap tiebreaker (step 12) | Chooses one outcome when a PR hits the review cap | Code allows only the outcomes the rule permits, one intervention for `verkleinen`, a strict fence parse (`parse_answer`), receipt before row (`record_verdict`), and one `verkleinen` per PR (`next_step`). |
| The plan-gate panel seats (step 2) | Each seat reads the plan and answers PASS, REVISE or BLOCK in a fenced block | `parse_verdict` reads the fence, `apply_panel_rule` applies quorum and the no-verdict rule, a panel with nothing readable is `INFRA_FAIL`, and the plan text is cleaned before a seat sees it (`_sanitize_doc`). PASS or REVISE clears the gate and BLOCK holds it (`round_result`). The door reads the stored evidence, not the panel (`track_rule_code`). |
| `/build-log wrap` content (step 17) | Writes the handoff and the daily log for the next T0 | Only its shape, time and bucket are checked: `wrap:` block bound to this wrap, fresh time window, every nugget heading in the bucket (`verify_wrap_proof`). The content itself is not judged. |

The model that routes (`auto` model and gate in the door) is not in this list: the smart router is a table lookup in `routing_recommendations.yaml`.

## Where a person decides

| Human gate | Where | What records it |
|---|---|---|
| Promote a deliverable, and promote a staged spec bundle | `scripts/planning_cli.py::cmd_deliverable_promote`; the staging promotion `compile_plan` checks (ADR-006) | The deliverable moves `proposed` to `ready` with `operator_approved_at`; the plan carries `staging_promoted`. |
| Sign a plan-gate pass | `scripts/planning_cli.py::cmd_plan_gate_sign` | The signed pass in the plan-gate ledger, checked by `verify_promotion_grant`. |
| Grants and `rounds open` attestation | `scripts/lib/operator_queue_grant.py::check_actor`; `scripts/review_rounds_cli.py` | A `grant` line in the operator queue ledger; an `opened` line in the round ledger. |
| Overrides with a reason: B3 cap, worker-claude, plan-gate, morning pause, merge door | `scripts/lib/dispatch_cli.py::_check_b3_cap_verdict`, `scripts/lib/dispatch_cli.py::_override_gate_and_effective_model`, `scripts/pr_merge.py::_run_pause_gate` | A refusal when the reason is empty; with a reason, a ledger line (`b3-override`, `AUDIT worker-claude-override-applied`, the `door_check` block on the receipt). |
| The morning pause override | `scripts/pr_merge.py::_run_pause_gate` | `--override-morning-pause` needs a non-empty reason; the override line is appended and an unrecorded override refuses (`morning_pause_override_unrecorded`). |
| The inbox answer | `scripts/lib/operator_queue_ask.py::answer` | An `answer` line with the quote and who recorded it. |
| The emergency rotation skip | `scripts/t0_rotate_spawn.sh` (`--skip-wrap-reason`) | A `t0_context_rotation_wrap_skipped` receipt, booked before any window opens. |

## The walk

### 1. Intent and track

An operator intent becomes a track (an objective) under a horizon: `vnx objective` (alias `vnx horizon`) creates and edits it.

- **Who decides**: mechanical for the record; human for the goal.
- **What is checked**: phase, horizon, plan scope and lane hint come from closed sets; a goal that is too thin is refused.
- **When it fails**: `InvalidPhaseError`, `InvalidHorizonError`, `GoalTooThinError`, `InvalidTransitionError`.
- **Where**: `scripts/lib/tracks.py::create_track`, `scripts/lib/tracks.py::transition_phase`, `scripts/planning_cli.py::main`. States: `docs/core/HORIZON_LIFECYCLE.md`. Catalogue: `docs/core/SAFEGUARDS.md`, area "Planning, state and operator" (`docs/core/safeguards/planning-state-operator.md#p-01` to `#p-13`).

### 2. Plan-first and the plan gate

A track that needs a plan is planned and judged by a panel before any build of it runs.

- **Who decides**: LLM (the panel seats); mechanical (fence parse, quorum, `INFRA_FAIL`, text cleaning); human (signing the pass, step 3).
- **What is checked**: at least the quorum of readable verdicts; no seat without a verdict may sit behind a PASS; a doc that tries to forge the verdict fence is cleaned first.
- **When it fails**: the panel returns `REVISE` or `INFRA_FAIL`; no pass evidence is written.
- **Where**: `scripts/lib/plan_gate_panel.py::run_panel`, `scripts/lib/plan_gate_panel.py::apply_panel_rule`, `scripts/lib/plan_gate_panel.py::parse_verdict`, `scripts/lib/plan_gate_panel.py::_sanitize_doc`, `scripts/lib/plan_gate_evidence.py::emit_plan_gate_pass`. Catalogue: `docs/core/SAFEGUARDS.md`, area "Planning, state and operator" (`docs/core/safeguards/planning-state-operator.md#p-27` to `#p-45`); panel spend is D-71 in `docs/core/safeguards/dispatch.md#d-71`.

### 3. Deliverables, dependencies and paths

A track is cut into deliverables. Each carries a task class, paths, and hard dependencies on other deliverables.

- **Who decides**: mechanical.
- **What is checked**: a task class that exists; a dependency on a real deliverable; no cycle.
- **When it fails**: `DependencyRefused`; an unknown task class is refused at add time (and again at the door, D-13).
- **Where**: `scripts/planning_cli.py::cmd_deliverable_add`, `scripts/lib/deliverable_dependencies.py::depend`, `scripts/lib/deliverable_dependencies.py::find_cycle`. Door: `docs/core/safeguards/dispatch.md#d-13`.

### 4. `vnx deliverable fireable`

Lists which `ready` deliverables may start now, in priority order.

- **Who decides**: mechanical.
- **What is checked**: an unmerged hard predecessor, an overlap of paths with live work or open PRs, and a scope that cannot be read all drop the deliverable.
- **When it fails**: the deliverable is listed with its drop reason: `predecessor_open: <id>`, `overlap: <path> with <other>`, `unknown: <why>`. An unreadable scope is `unknown`, never clear.
- **Where**: `scripts/lib/deliverable_fireable.py::select`, `scripts/planning_cli.py::cmd_deliverable_fireable`. The door repeats both checks at fire time: `docs/core/safeguards/dispatch.md#d-37`, `docs/core/safeguards/dispatch.md#d-38`.

### 5. Promote

The operator moves a deliverable `proposed` to `ready`. A T0 may do it only under the project mandate, or through `scripts/planning_cli.py::promote_under_grant` for the one deliverable of its open claim on a standing grant (ADR-116; `vnx grant run` calls it).

- **Who decides**: human; mechanical for the mandate check (`off`, `signed`, `plan_gate_cleared`).
- **What is checked**: state is `proposed`; the track's plan gate does not block; an agent never promotes `learning` or `dreaming` output (`OPERATOR_ONLY_OUTPUT_KINDS`); the actor class may promote. Under a grant the mandate check is replaced: the switch is on, the class is `t0`, and the grants ledger holds an open claim of this very process for this deliverable on a grant that is not revoked; anything else returns a code of ADR-116 (`tests/test_promote_under_grant.py::test_without_positive_proof_nothing_is_promoted`).
- **When it fails**: `Cannot promote <id>: expected state 'proposed', found <state>`; `output_kind <kind> is never promoted by an agent`; `actor class <cls> may not promote: ...; the operator promotes`.
- **Where**: `scripts/planning_cli.py::cmd_deliverable_promote`, `scripts/lib/plan_gate_enforcement.py::verify_promotion_grant`, `scripts/lib/tracks.py::OPERATOR_ONLY_OUTPUT_KINDS`.

### 6. Stage the spec bundle

`vnx dispatch` stage writes the spec, the instruction and the metadata into `dispatches/pending/<bundle>`.

- **Who decides**: mechanical; the operator promotes the bundle after (ADR-006).
- **What is checked**: schema version, project id, id shapes, instruction file (absolute, regular, UTF-8), deadline range, skill, gate name, `work_ref`, `dispatch_path`s; the bundle dir resolves inside the data root.
- **When it fails**: `bad-schema`, `project-mismatch`, `bad-dispatch-id`, `instruction-unreadable`, `bad-path`, `bad-skill`, `bad-work-ref`; at staging a `ValueError` or `UnknownSkillError`, printed as `REJECT [staging-error]`, exit 1.
- **Where**: `scripts/lib/dispatch_spec.py::validate`, `scripts/lib/dispatch_bridge.py::bridge_dispatch`, `scripts/lib/dispatch_bridge.py::_make_bundle_dir`. Catalogue: `docs/core/safeguards/dispatch.md#d-01` to `#d-10`, `#d-22` to `#d-25`.

### 7. The door and its refusals

`vnx dispatch` is the one door. It verifies the promotion root, resolves project and routing, then runs the constraint verdicts and compiles the plan.

- **Who decides**: mechanical; human for each override (reason required and logged). The router is a table lookup, not a model.
- **What is checked**: promotion and its root, project id, provider switch, lane reachability, stash posture, permission digest, review gate present, track link, plan gate, B3 cap, predecessor, blast radius, stop conditions, stale checkout, role, task class, skill, provider, model, then the start line and an owned attempt.
- **When it fails**: `REJECT [<code>]` with the code the verdict names: `ADR-006-untrusted-root`, `project_id_unresolved`, `content-class-provider` (content this provider may not get, `DISPATCH_RULES.md` §5.3; the envelope checks personal content again right before the start), `provider-disabled`, `lane-known-rejected`, `claude-login-ended` (books no receipt), `gate-config-unreadable`, `bad-track-link`, `track-required`, `plan-gate-unresolved`, `b3-cap-reached`, `deliverable-predecessor-unmerged`, `deliverable-not-promoted`, `blast-radius-overlap`, `stop-conditions-triggered`, `unknown-role`, `unknown-task-class`, `lane_unsandboxed`, `refire_attempt_live`, `ledger_corrupt`. A refusal books one `blocked` / `delivery_refused` receipt.
- **Where**: `scripts/lib/dispatch_cli.py::run_dispatch`, `scripts/lib/dispatch_plan.py::compile_plan`, `scripts/lib/dispatch_start.py::begin`, `scripts/lib/plan_gate_enforcement.py::track_rule_code`. Catalogue: `docs/core/safeguards/dispatch.md#d-11` to `#d-52`. Lane and gate rules: `docs/core/DISPATCH_RULES.md`.

### 8. The lane: worktree, sandbox, spawn

For a `claude` build the door resolves to the headless lane. It creates a worktree for this dispatch, a private `TMPDIR`, and spawns the worker inside a macOS sandbox.

- **Who decides**: mechanical.
- **What is checked**: one worktree per dispatch id with a matching claim; the base ref resolves; the tmp dir is mode 0700 and not a symlink; the sandbox exists (`sandbox-exec`), secret directories are denied for read, the write boundary is the worktree, tokens are stripped from the environment, and a caller's `--settings` cannot override the sandbox block.
- **When it fails**: the dispatch aborts before a worker starts. There is no fallback to the shared checkout. An unreadable secret directory is an error, not an empty deny list.
- **Where**: `scripts/lib/dispatch_worktree_isolation.py::create_dispatch_worktree`, `scripts/lib/dispatch_envelope.py::_work_then_govern`, `scripts/lib/claude_sandbox.py::preflight`, `scripts/lib/claude_sandbox.py::apply_to_argv`. Catalogue: `docs/core/safeguards/dispatch.md#d-53` to `#d-56`, `#d-76` to `#d-101`.

### 9. The worker

The model does the work.

- **Who decides**: LLM.
- **What is checked**: nothing it writes is trusted. See "Where a model judges", row 1.
- **When it fails**: an exception in the worker still runs the govern step (report and receipt). Success with no receipt ends as `receipt_missing`, return code 1.
- **Where**: `scripts/lib/dispatch_envelope.py::_work_then_govern`, `scripts/lib/dispatch_envelope.py::_envelope_outcome`. Catalogue: `docs/core/safeguards/dispatch.md#d-55`, `#d-56`.

### 10. Publication: tree and range, secrets, push, PR

After the worker the lane publishes. It does this from its own bare repo, not from the worker's.

- **Who decides**: mechanical.
- **What is checked**: no commit in `base..sha` touches `.vnx/pr`, `.vnx/report` or `.vnx/inputs`; no secret in an added line, message, branch or file name; the recorded pre-push result is green; the push goes to the remote URL captured before the worker ran, with hooks off; a new PR gets the title and body of the first published commit that is not a merge (else the pinned commit); one sha per dispatch.
- **When it fails**: `pr_metadata_in_commit`, `report_in_commit`, `inputs_in_commit`, `pinned_tree_unreadable`, `pushed_range_unknown`, `secret_in_publication`, `secret_scan_failed`, `forbidden_path_in_publication`, `forbidden_paths_unavailable`, `private_name_in_publication`, `publication_names_unavailable`, `pre_push_red`, `lane_push_failed`, `lane_pr_failed`, `rate_limited` (the push stands; the GitHub limit refused the PR step, also after a wait of at most 15 minutes), `push_url_differs`, `publication_record_conflict`, `lane_not_published` when a worker committed past base and the remote branch does not hold exactly that head, and `publication_outcome_unknown` when the head or the remote cannot be read (the worktree is kept). The collected report ends with one `publication:` line; a `finding-verifier` says `publication_skipped_report_only`.
- **Where**: `scripts/lib/lane_publication.py::check_pinned_tree`, `scripts/lib/lane_publication.py::check_pushed_range`, `scripts/lib/lane_publication.py::find_published_secrets`, `scripts/lib/lane_publication.py::pre_push_state`, `scripts/lib/lane_publication.py::trusted_push`, `scripts/lib/lane_publication.py::_pr_text`, `scripts/lib/dispatch_envelope.py::_unpublished_commits_fail`. Catalogue: `docs/core/safeguards/dispatch.md#d-57` to `#d-66`.

### 11. Report and receipt

The worker's report becomes a receipt in the append-only ledger.

- **Who decides**: mechanical (the worker wrote the report; code checks it).
- **What is checked**: the four headings are present and non-empty; the identity block names a real model; a delivery that claims success with an empty diff is a phantom; the receipt append runs under a lock.
- **When it fails**: `validate_body` fails the report; a dispatch-lane report without a real Model is refused at receipt-write time; `PHANTOM: status=... claims completion but the worktree diff is EMPTY`. The guard abstains when the diff cannot be resolved (`phantom-guard ABSTAINED`) and can be overridden with `VNX_OVERRIDE_PHANTOM_GUARD`; both are recorded in the receipt, not silent.
- **Where**: `scripts/lib/report_body_contract.py::validate_body`, `scripts/lib/append_receipt_internals/validation.py::_validate_model_present`, `scripts/lib/phantom_guard.py::guard_at_govern`, `scripts/lib/append_receipt_internals/payload.py::append_receipt_payload`. Catalogue: `docs/core/SAFEGUARDS.md`, area "Planning, state and operator" (`docs/core/safeguards/planning-state-operator.md#p-70` to `#p-87`). Receipt format: `docs/core/11_RECEIPT_FORMAT.md`.

### 12. The review seats

Each PR gets the seats its risk class demands. A seat is a separate model run on the PR head.

- **Who decides**: LLM for the verdict; mechanical for who may be asked and when.
- **What is checked**: the provider switch, the seat stack for the risk class (`resolve_review_seats`), no second verdict on the same head, the round ledger readable, the PR below the cap, one run at a time.
- **When it fails**: `verdict_on_head`, `b3_cap`, `round_ledger_unreadable`, `round_history_missing`, `reanchor_origin_uncounted`; an unknown seat name is refused (`ReviewSeatError`).
- **Where**: `scripts/lib/review_seats.py::resolve_review_seats`, `scripts/lib/gate_request_handler.py::GateRequestHandlerMixin.request_reviews`, `scripts/lib/gate_result_parser.py::GateResultParserMixin.record_result`, `scripts/lib/review_rounds.py::cap_refusal_text`. Seats and takeover chain: `docs/core/ENFORCEMENT_CHAIN.md`. Catalogue: `docs/core/SAFEGUARDS.md`, area "Review and merge".

### 13. Rounds and the cap verdict

Code counts the rounds. At the cap a tiebreaker model chooses; code validates and books.

- **Who decides**: mechanical (count, cap, booking); LLM (the tiebreaker's choice); human (`rounds open` attestation, `--override-b3`, `answer --grant`, approval of `mergen-met-OI`).
- **What is checked**: the answer has one allowed outcome and, for `verkleinen`, one named intervention; the receipt lands before the row; a second `verkleinen` on one PR is refused; a `verkleinen` grants one round bound to the head.
- **When it fails**: `TiebreakerParseError` (no fence, a findings list, an outcome the rule does not allow, `verkleinen` without its intervention); `CapVerdictRefused`; `CapVerdictReceiptError`; the PR stays capped. The outcomes are `verkleinen`, `terug-naar-plan` (B3.1) and `verkleinen`, `mergen-met-OI` (B3.2).
- **Where**: `scripts/lib/review_cap_tiebreaker.py::decide`, `scripts/lib/review_cap_tiebreaker.py::parse_answer`, `scripts/lib/review_cap_verdicts.py::record_verdict`, `scripts/lib/review_cap_verdicts.py::next_step`, `scripts/lib/review_cap_aftermath.py::carry_out`, `scripts/review_rounds_cli.py::_cap_verdict`. The door side is D-35 and D-36: `docs/core/safeguards/dispatch.md#d-35`, `#d-36`. Catalogue: `docs/core/SAFEGUARDS.md`, area "Review and merge".

### 14. The merge door

`scripts/pr_merge.py` is the only merge path. It runs the preflights in order and stops at the first refusal.

- **Who decides**: mechanical; human for an override with a reason.
- **What is checked**: in `PREFLIGHT_ORDER`: `ci`, `pr_size`, `review`, `merge_result` (ADR-109, off by default), `test_stability` (ADR-129, off by default), `adr`, `contract_invalid`, `branch_protection`, `main`, `morning_pause`, `door`. Then `gh pr merge --match-head-commit <sha>`; only when GitHub reports `MERGED` is the binding receipt written.
- **When it fails**: the preflight returns `NO-GO` with a reason code (`pr_size_config_unreadable`, `pr_size_config_loosened`, `base_ref_mismatch`, `base_ref_unverifiable`; `morning_pause: <reason>`). The door writes a `pr_merge_refused` receipt naming the gate that stopped it (`refused_by`). A refusal-record write that fails is reported, never raised silently.
- **Where**: `scripts/pr_merge.py::merge_pr`, `scripts/pr_merge.py::_run_door`, `scripts/pr_merge.py::PREFLIGHT_ORDER`, `scripts/pr_merge.py::_do_merge`, `scripts/pr_merge.py::_emit_receipt`, `scripts/closure_verifier.py::check_review_gate_for_merge`, `scripts/lib/merge_preflight_ci_check.py::check_ci_run_for_head`, `scripts/lib/merge_preflight_adr_check.py::check_adr_numbers_for_pr`, `scripts/lib/pr_size_policy.py::verdict`. Branch protection and the GitHub check chain: `docs/core/ENFORCEMENT_CHAIN.md`. Locks and how each opens: `docs/core/LOCKS_AND_RELEASES.md`.

### 15. After the merge: rework edges

Merged commits are traced back to the work they fix.

- **Who decides**: mechanical.
- **What is checked**: each fix commit is blamed to its origin commit and dispatch; the rework metrics read receipts, the round ledger and GitHub, and a measurement that cannot be made is not counted as zero.
- **When it fails**: `BlameRunError` on a git read that fails; the watermark moves only after a run.
- **Where**: `scripts/lib/rework_blame_edges.py::run_blame_edges`, `scripts/lib/rework_metrics.py::compute_metrics`. Catalogue: `docs/core/SAFEGUARDS.md`, area "Review and merge".

### 16. Close the deliverable and the track

A deliverable closes on its own merge receipt; a track closes only when its deliverables did, with an operator attestation.

- **Who decides**: mechanical (reconciler, evidence); human (the close attestation).
- **What is checked**: a `pr_merged` receipt for this deliverable; a failed base is accepted only on its own merge receipt; the track's declared status is compared with the status derived from its deliverables.
- **When it fails**: the close is refused with the reconciler's reason and the track stays open.
- **Where**: `scripts/planning_cli.py::cmd_deliverable_close`, `scripts/planning_cli.py::_close_on_own_merge`, `scripts/planning_cli.py::cmd_objective_close`, `scripts/planning_cli.py::cmd_objective_reconcile`, `scripts/lib/track_reconciler_closure.py`. Catalogue: `docs/core/SAFEGUARDS.md`, area "Planning, state and operator" (`docs/core/safeguards/planning-state-operator.md#p-14` to `#p-26`).

## The two loops around the walk

### 17. T0 rotation

When the orchestrator's context fills, a guard demands a rotation. The successor starts only after a proven wrap.

- **Who decides**: mechanical (guard, proof, spawner); LLM (the `/build-log wrap` content); human (the emergency skip).
- **What is checked**: the guard blocks new work above the threshold of tokens; the spawner needs tmux and a handoff written in the last N minutes (default 15), and a `wrap:` block that binds to this wrap; the first numbered next step must exist.
- **When it fails**: exit 6 with "run /build-log wrap" when there is no proof; exit 5 when the new window is in another folder; a refusing ledger refuses the spawn.
- **Where**: `scripts/hooks/t0_context_guard.py::blocked_start`, `scripts/lib/t0_rotation_state.py::finish_wrap`, `scripts/lib/t0_rotation_state.py::verify_wrap_proof`, `scripts/t0_rotate_spawn.sh`. Contract: `docs/operations/T0_CONTEXT_ROTATION.md`.

### 18. The operator inbox

Open points that need a person go into an inbox ledger. The person answers; a grant on a PR point lets one thing pass.

- **Who decides**: mechanical (ledger, state of a point); human (the answer and the grant).
- **A question about a proposal** (ADR-123 decision 10): name it with `vnx inbox ask --action <proposal_id>`; without it the question does not count.
- **What is checked**: the point exists and is open and unanswered; the quote is present and bounded; `--grant` needs a `pr:<n>` point shown on a channel other than `cli`, with a ceiling and a reason; the actor class is `operator` or `t0`. A `grant:<proposal_sha256>` point (ADR-116) opens only with the question and copy block of a proposal in the grants ledger, and every answer on it needs that same actor class and a presentation from before the second of the answer (`try again in a second`). It closes as `beantwoord` on any answer, as `vervallen` at `expires_at`, and stays open as `unknown` while the grants ledger is unreadable. An `action:<proposal_id>` point (ADR-118) is opened by the approval box only, after each of its write commands and in `vnx action sweep`, for every proposal that waits for the operator: `ask` and `answer` refuse it. It closes as `vervallen` when the proposal expired and as `beantwoord` when it stopped waiting for another reason, and stays open as `unknown` while the approval ledger gives no answer. A `revision:<proposal_id>` point (ADR-123) is opened by `vnx action sweep` only, when a new version that the operator asked for did not come within `VNX_ACTION_REVISION_DUE_H` hours; `ask` and `answer` refuse it too. It closes as `vervallen` when the new version is offered and as `beantwoord` on the `--drop` of its copy block.
- **When it fails**: `answer: the point does not exist`, `answer: the point is closed`, `answer: the point is already answered`, `answer: --grant needs a pr:<n> point`, `answer: --grant needs a ceiling and a reason on the point`; `answer: a grant: point needs to be presented to the operator on a channel other than cli`; `answer: actor class <class> may not grant; only operator or t0`.
- **Where**: `scripts/lib/operator_queue_ask.py::answer`, `scripts/lib/operator_queue_ask.py::_answer_refusal`, `scripts/lib/operator_queue_grant.py::check_actor`, `scripts/lib/operator_queue_grant.py::measure_grant`, `scripts/lib/operator_queue.py::latest_grant`. Catalogue: `docs/core/SAFEGUARDS.md`, area "Planning, state and operator" (`docs/core/safeguards/planning-state-operator.md#p-95` to `#p-112`).
- **The daily check of a process**: `vnx action proof-check --project <id>` also writes to the ledger of the approval box, for the proof over counted days (ADR-123 decision 13). A job of the project itself runs it once a day, after midnight UTC, and says on stdin about yesterday: `day`, `ran`, `items_in`, `items_offered`, `items_incomplete` and `items_no_action` (judged to need nothing). No operator is needed, and it works with the box on `off`. VNX adds whether `VNX_BUSINESS` was `on` for that whole day (`on`, `not_on` or `unknown`). The same check again changes nothing; another one for that day is `already_checked`, and any other day is `day_not_open`. A forgotten check cannot be made up for later: that day is `broken`.
- **How often a person had to help**: `vnx action proof --project <id> --from <date> --to <date> --json` shows each chain that started in the period (UTC, both dates count): `steered` with the facts in `steered_by` (`revise`, `changed_by_hand`, `question`), and per proposal whether the ledger says who decided, which model, which account and for which reason. The share is steered chains divided by all chains that started in the period, also the rejected, expired and open ones. `share` is `null` below 30 chains (`too_few`) and when a chain cannot be judged (`steered_unknown`), for example because the inbox cannot be read or a repair names one of its proposals. It writes nothing and works with the box on `off`; an approval ledger that cannot be read gives its code and no report.
- **What makes a day `broken`**: the same report gives in `days` the state of each UTC day: `counted`, `quiet` (nothing came in), `pending` (today, and yesterday until its check is there) or `broken` with all its `reasons`. The switch was not `on` the whole day (`box_off`) or nobody can tell (`box_unknown`); a repair or damage covers the day (`ledger_unreadable`, `probe_unreadable`); the daily check is not there (`check_missing`), names incomplete items (`check_failed`), does not account for every item (`items_unexplained`) or says that the process did not run (`process_not_run`); or a chain that started that day ended without one of its four answers (`answer_missing`). `probe` shows the result of the probe and breaks no day. `run` counts back to the first broken day, whatever period was asked: only `counted` days count, and a `quiet` day keeps the run alive. A broken day starts the count again, so the operator repairs the cause: the job that gives the check, the switch, or the ledger with `vnx action repair`.
- **What the operator does about a broken day**: first the cause, because the next day breaks on it too. Then choose: let the count start again, or accept that one day at a terminal with `vnx action proof-accept --project <id> --day <date> --reason <text>`. The screen shows the day with its reasons, and the operator types the project id. An accepted day stays `broken`, no longer ends the run and does not count, so the run needs one more day. When the reasons changed since the screen showed them it is `confirmation_differs`, a day that is not broken (also today, and yesterday while its check can come) is `day_not_broken`, and a day that was accepted already keeps its first reason (`repeated`). The reason is masked before it is written. `line` in `vnx action proof` and `proof` on each source in `vnx action list` show the run, such as `Proof: day 6 of 14, 71 chains, 9 steered, 0 broken`, where `broken` counts the accepted days. In the list it is `null` until the first daily check, and also when it cannot be made; then one line on stderr names the project and the code or type of the fault.

## Looking something up

`vnx recall "<words or a number>"` searches the decisions (ADR-077), the questions to the operator (ADR-076) and the messages of your role (ADR-115) of this project. It only reads, stores nothing and uses no model. `vnx recall "besluit 463" --also notes/decisions.md`:
```text
Rows that match:
also notes/decisions.md 463 2026-12-31 -
    463. A limit per pull request (2026-12-31) The limit is 450 changed lines.
source messages: unreadable, unknown rows; the caller holds no role: not_listener
```
- **Order**: the row with that number, then rows that name it, then by relevance. `463`, `besluit 463`, `#3979` and a full id count as a number; a number between other words is a word. **`--also <path>`** adds one Markdown file, a row per `## ` heading; text above the first heading is not searched.
- **Nothing found** is said only when every source is `read` or `empty`. With `partly` or `unreadable` the exit code is not `0`, also with hits: `docs/EXIT_CODES.md`. Outside a session that holds a role (`vnx msg listen`) the messages are `unreadable`. **A row with a secret** shows its number and source only. **Where**: `scripts/lib/recall.py::recall`, `scripts/lib/agent_messages.py::role_messages`.

`vnx change list [--state open|unresolved|merged|closed]` and `vnx change show <L-12>` show the local changes of this project (ADR-124); both take `--json`, only read and repair nothing. A row that differs from its last ledger line is named with both states. `show` gives per review seat `pass`, `fail`, `not filled`, `other head`, `none` or `unreadable` for the current head. It does not count review rounds, so `pass` is not a merge verdict. **Where**: `scripts/change_cli.py`.
