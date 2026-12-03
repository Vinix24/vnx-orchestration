# DISPATCH_RULES.md — the enforced dispatch ruleset (SSOT for T0)

> Canonical, machine-checkable dispatch rules extracted from the t0-orchestrator skill (PR-11).
> The skill stays slim and points here. Each rule is `id → condition → action`. Where a rule is
> enforced in code, the enforcer is named — the doc describes intent, the code is authoritative.
>
> SSOT cross-refs: provider constraints → `scripts/lib/providers/provider_constraints.yaml`;
> routing policy → `scripts/lib/providers/routing_policy.yaml`; pricing/registry →
> `scripts/lib/providers/wave7_models.yaml`. The single dispatch entry is the door
> (`vnx dispatch` / `scripts/lib/dispatch_cli.py`); it runs `compile_plan` + a permit for every lane.
> The door is merged (PR #896) and **default-ON** since 2026-06-24 (ADR-024;
> `VNX_SINGLE_ENTRY_DISPATCH` resolves on via `scripts/lib/dispatch_flags.py` `_DEFAULT_ENABLED = True`;
> `VNX_DISPATCH_LEGACY=1` is the absolute per-terminal rollback). Every dispatch routes through the
> door, which selects the per-lane path in §5/§8.
>
> End-to-end architecture (door → assembly → delivery → govern → intelligence): see
> **`DISPATCH_AND_INTELLIGENCE_ARCHITECTURE.md`**.

Before routing/startup, the door resolves identity via `project_scope.resolve_stamp_project_id`
(AG-1f1, ADR-094). Explicit ad-hoc ids win; staged bundles retain store-authority/operator-pin checks.
Otherwise store, marker and `VNX_PROJECT_ID` sources must agree. No source raises `TenantUnresolved`,
exits non-zero with `vnx init`/`VNX_PROJECT_ID` guidance and records a `door` refusal ERROR/counter.
Resolved ids reach specs/plans and legacy startup; emitters retain explicit roles without ambient identity.

## 1. Decision tree (first matching rule wins)

| id | condition | action |
|---|---|---|
| D1 GHOST | `receipt.dispatch_id` starts `unknown-` or empty | WAIT |
| D2 DUP | dispatch_id already in recent_receipts | WAIT |
| D3 REJECT | status=failure/failed OR risk>0.8 OR blocking findings | REJECT (don't hunt for reasons to approve) |
| D4 ESCALATE | architectural change OR new dependency OR policy question | ESCALATE |
| D5 INVESTIGATE | risk 0.3–0.8 OR advisory=hold | DISPATCH follow-up to T3 |
| D6 TERMINAL | all terminals busy / none ready | WAIT |
| D7 COMPLETE | completion_pct=100 AND no blockers AND no pending OIs AND gates verified | COMPLETE |
| D8 DEFAULT | receipt valid AND work pending | DISPATCH one block |

Efficiency: risk ≤ 0.3 + success + no blockers → fast path, skip deep verification. Verify (spot-check 3 claims) only when risk > 0.3. Evidence for verification: `git log --oneline -1 -- <file>`, grep the fix present, grep old pattern = 0, test pass-counts (automated counts are acceptable).

## 2. Gates before COMPLETE / merge

- **Review-gate evidence (3 surfaces, all required):** request in `.vnx-data/state/review_gates/requests/`, result in `.../results/`, normalized report in `$VNX_DATA_DIR/unified_reports/`. A result with empty `contract_hash` or empty `report_path`, or a report with no matching structured result, is **incomplete evidence → blocks completion**. `queued`/`requested` ≠ executing.
- **Subscription first for seat 1, seat 2 on API credit (operator decisions 2026-09-26 and 2026-11-11):** the default review stack is `codex_gate,deepseek_gate` (`VNX_DEFAULT_REVIEW_STACK`, `scripts/lib/config_registry.py:118`). Seat 1 is a subscription reviewer (codex CLI). Seat 2 is `deepseek_gate` on API credit with `deepseek-v4-pro`, under the DeepSeek day cap (`scripts/lib/paid_lane_budget.py`), because the Kimi subscription was cancelled on 2026-11-11. `kimi_gate` stays a registered name but is never run: an explicit stack or chain that names it gets the seat refused with `lane_unsandboxed` (ADR-100 decision 5), booked like `provider_switched_off`, and the other seats keep working. `claude_gate` (R7, operator decision 2026-10-22) is a subscription reviewer and the last link of the takeover chain: `claude -p` headless with model `sonnet` on the operator's own claude subscription, run by `scripts/lib/claude_gate_lane.py` (never provider_dispatch, which refuses claude), in its own worktree on the PR head with MCP off, read-only by allow-list: only `Read`, `Grep` and `Glob` exist and are allowed (`--tools`, `--allowedTools`), `--permission-mode dontAsk` and `--permission-prompts none` refuse every other call, and neither `--dangerously-skip-permissions` nor a role profile from the adapter reaches its argv. Its verdict counts only from a run that ended in a completion event with subtype `success` and `is_error` false and exit 0; any other end is booked as an execution failure with the cause in `reason_detail` and the run's answer left out of the report. It runs with no `ANTHROPIC_BASE_URL`, no `ANTHROPIC_API_KEY` and no other `ANTHROPIC_*` variable in its environment, even when the process that starts it carries them. Its cost line is 0 with source `subscription`. `glm_gate` (OpenRouter credit) is not a standing seat: it left the default chain on 2026-10-17 and stays a registered gate that an explicit chain or stack can still name. The takeover chain is `codex_gate,deepseek_gate,claude_gate` (`VNX_REVIEW_GATE_TAKEOVER_CHAIN`, `scripts/lib/config_registry.py:141-143`, equal to `gate_request_handler._DEFAULT_REVIEW_GATE_TAKEOVER_CHAIN`); `claude_gate` is last because it failed its calibration run on sonnet and on opus, so it reads only when deepseek is out or passed over. `gate_recorder.GATE_BILLING` classifies every gate, and `tests/test_review_stack_subscription_first.py` fails when seat 1 of a default stack is not a subscription gate or when a default stack, chain or profile names `kimi_gate`. The guard holds for seat 1 only: seat 2 and the chain may be metered. `vnx gate <pr> --only kimi` (or `--only claude`) runs the gate through the same governed lane as any other gate (`gate_runner`'s harness lane, since v1.6.2), so it no longer books the `not_executable` / `gate_not_subprocess_routable` record of a script-runner registration. Every seat gets its own reviewer (OI-2058, R5a): with codex alone out, deepseek reads codex's seat and claude reads deepseek's. A reviewer that runs out during `request-and-execute` hands its seat on in the same call; a reviewer that decided, PASS or FAIL, keeps it.
- **Which seats a merge requires: one at low and medium, every seat at high and critical (R3b; operator decision 2026-10-17, ADR-008 amendment 2026-10-23):** `review_seat_evaluation.seats_for_risk` is the one rule. At `low` and `medium` only the first seat of the stack, in stack order, is required (`codex_gate` in the default stack; with `deepseek_gate,codex_gate` it is deepseek). At `high` and `critical` every seat is required, each with a PASS on exactly the head being merged. The class is the one of that head: the PR diff against its merge base with the PR's own base branch (its `baseRefName`, never `origin/main` by default), after a fetch of the PR head and that base into the checkout (`review_risk_class.merge_head_risk_class`). The door, `vnx pr-ready` and `vnx-gate/review` each pass the base they read from the PR; the request side reads the same base (`gate_recorder.get_pr_base_branch`). A request record read against another base than the merge's is recomputed. A path in a category of `smart_router._PLAN_SCOPE_PREFIXES` (schema, security, gate or merge logic, store resolution, the receipt conversion, a path outside the repo) or a spec with `irreversible: true` makes it `high`; a base that is missing or no plain branch name, a failed fetch, an unreadable diff and a checkout that cannot be established make it `high` too. The caller's `--risk-class` only raises it; no flag lowers it, and a false positive is fixed in the path table in its own reviewed PR. The dispatch door, the lanes, `scripts/lib/providers/` and the fleet defaults (`skills/`, `.claude/skills/`, `agents/`) stay `medium`. A seat list a caller names keeps all its seats at every class. The merge door, `vnx-gate/review`, `vnx pr-ready` and track closure read the same class through `review_seat_evaluation`, and `vnx gate` prints the class with the seats the door requires (`RISK CLASS high: <reason>; the merge door requires codex_gate, deepseek_gate of stack ...`). The second seat is requested only after the first seat has a PASS on a head and the VNX CI workflow concluded `success` on that same head, and only when that head is high or critical. The obligation runner does not request it yet: until it does, the T0 requests it by hand under that same condition (`--review-stack deepseek_gate`).
- **The signal rule (operator decision 2026-10-30; ADR-008 amendment 2026-10-30; active for vnx-dev since 2026-11-09):** the rule next to `first_seat_or_every_seat_by_risk` is `seats_for_signals`: after a codex PASS on a head the door asks the second seat only when at least one signal holds, a real warning from the first seat that is not a pre-scan notice, `smart_router.security_path_kind` or the category `security`, the category `schema`, `irreversible: true` in the spec, or the deterministic sample `int(sha256(head_sha), 16) % 5 == 0`. A head on a `gate-merge` path is not a signal by itself; that is the operator decision and it deliberately costs risk (#2184 sat on such a path without a warning). It fails closed on every `unknown` input (no verdict or a FAIL from the first seat, an unknown warning count, a takeover on the first seat, an unknown risk class, an unreadable spec), and on any of those every seat stays required; a FAIL of the second seat blocks as it does today, and a caller cannot turn a signal off. **Which rule holds now:** vnx-dev decides by `first_seat_or_every_seat_on_signal` since 2026-11-09, set as a `project_config` row written through `config_store_db.set_config` with an approval id; every other project has no row and keeps `first_seat_or_every_seat_by_risk`, so they do not silently change rule. `VNX_OVERRIDE_REVIEW_SEAT_RULE` is the immediate emergency brake. One key switches between the two rules: PR 4 of track `tweede-stoel-op-signaal` reads it, PR 5 registers it as `VNX_REVIEW_SEAT_RULE`. Rollback: set the row back to `first_seat_or_every_seat_by_risk` (or use the `VNX_OVERRIDE_REVIEW_SEAT_RULE` brake) when the plan's rollback criterion holds, a miss ratio above 10 percent of the sample, and re-measure after 50 merges. Measurement and shadow test: ADR-008, amendment 2026-10-30 (activation section 2026-11-09).
- **Same-model reviewers are passed over unless explicitly exempted (R7/R7b, operator decisions 2026-10-22 and 2026-12-01):** when a seat is filled, first choice or takeover, a non-exempt reviewer that runs the same model as the one that built the PR head is passed over exactly like an unavailable one: the seat rolls to the next gate in the chain and the record carries `takeover_from` and `takeover_reason: model_matches_builder`. A reviewer of the same vendor on a different model may take the seat (a `deepseek-flash` build is read by `deepseek_gate` on `deepseek-v4-pro`, so a flash build is reviewed by the same vendor; a `deepseek-v4-pro` build passes `deepseek_gate` over and seat 2 rolls to `claude_gate`); the seat's `builder_vendor` then says `rule: model_differs` with `builder_model` and `reviewer_model`. **Exemption (Vincent, 2026-12-01):** `VNX_REVIEW_SAME_MODEL_GATES` is a registered comma-separated list, default `codex_gate`; an empty value restores strict R7b for every gate. Unknown gate names are refused with a reason at read time. Resolution uses the registry's one order: `VNX_OVERRIDE_REVIEW_SAME_MODEL_GATES` > project config > global config > `VNX_REVIEW_SAME_MODEL_GATES` > default; unreadable config refuses the read. An exempt gate takes the seat only when both models are known and compare equal. Its `builder_vendor` record says `rule: same_model_allowed`, `builder_model`, `reviewer_model` and `same_model_gates_source` (the selected layer). Unknown models still pass the gate over. Basis: in the 2026-11-26 sample, codex re-read 10 merged codex-built PRs and rejected 3 that DeepSeek and Claude had passed (OI-3090, OI-3091, OI-3092). The default therefore lets `codex_gate` review a codex `gpt-6-astra` build on `gpt-6-astra`; DeepSeek is not exempt by default. Seat requirements, the signal rule and the takeover order are unchanged. Vendors: `codex_gate` openai, `kimi_gate` moonshot, `claude_gate` anthropic, `deepseek_gate` deepseek, `glm_gate` zhipu. The builder's vendor and model come from the `provider` and `model` of the dispatch spec of the dispatch the review request names (`scripts/lib/review_vendor.py`, through `provider_switch.family_of`); a placeholder model (`default`, `auto`, `none`, empty) means the lane picked its own, so the model is read from the latest receipt of that dispatch in `state/t0_receipts.ndjson` (`model_resolved`, else `model`), never from the review process's environment or a lane constant; no receipt, or a model `model_normalizer.is_unknown_model` calls unknown, leaves it unknown. The reviewer's model is `gate_lane_contract.gate_model` (the gate's env var at decision time, else its default; `codex_gate` as `gate_runner` picks it). Two names are one model when the registry (`wave7_models.yaml`) answers both with the same model (`model_normalizer.comparable_model_name`): a name resolves to its registry key or alias, the key to the model that answers it, which is its `served_by` when the vendor answers it with another model (the phased-out `deepseek-v4-flash` is `deepseek-flash`) and else the id it is called with (`litellm_name` without the routing prefix, else `cli_model_arg`). So `sonnet` and `claude-sonnet-5-5` are one model, and so are `deepseek-v4-pro` and `deepseek-v4-pro-default`. Same vendor with either model unknown, or with a name the registry does not resolve to a model it knows (a retired id, `kimi-default`, a key whose entries name two models), fails closed: the reviewer is passed over with `takeover_reason: model_unknown_for_same_vendor`, and the hop's `detail` names the model. When the builder's vendor cannot be determined (no dispatch named, no spec, a spec that names no maker or names two), no rule applies, and every seat says so in `builder_vendor` (`rule: not_applied` with the reason). A seat whose remaining reviewers all run the builder's model without an exemption ends as `chain_exhausted`: no merge until a reviewer on another model can read it. The merge door is unchanged by this: it still requires a PASS on every required seat for the exact head, and a seat filled by `claude_gate` counts like any takeover (ADR-037: an absent seat is absence, not a vote against). The provider switch (ADR-044) leaves claude outside the switch, and `claude_gate` is never refused by it.
- **One run per PR head (R10, operator approval 2026-10-22):** every review-gate run launches in `GateExecutorMixin.execute_gate` (callers: `review_gate_manager.py request-and-execute` and `execute`, and the obligation runner through `request_and_execute`), under an exclusive, non-blocking `flock` on one lock file per (project, PR, gate, head) in `state/review_gates/run_locks/` (`scripts/lib/gate_run_guard.py`), held for the whole run. The obligation runner takes the same lock before it requests anything. A launch that finds the lock held does not run: one log line names the key and the holder's pid, the call answers `in_flight` (never a pass; the CLI prints `IN FLIGHT` and exits 1), and the runner counts no attempt and leaves the obligation as it was. The kernel releases the lock when its holder exits, a crash included. A clean release removes its file; the runner removes the file of a holder that died on every write run (`sweep_run_locks`, `swept_run_locks` in its summary). Under the lock both read again: `execute_gate` answers with a verdict that landed in the round ledger for the seat on that head (R1's refusal, read after the request), and the runner books a decided, complete-evidence verdict on the head, or an obligation another run booked meanwhile, instead of running. **Retry cap:** one obligation gets at most two runs per head in which the reviewer ran without a bookable verdict (`gate_execution_degenerate`, `timeout`, `stall`, a `partial_review`). After the second it stays `pending` under `degenerate_retry_cap` (the count is `head_runs` on the obligation), the runner reports `retry_capped` and does not run it on that head again, and the T0 sees it in `open_outcomes` as kind `gate_retry_cap` (§13). A refusal that ran no reviewer (`lane_exhausted`, a setup failure) does not count, and a new head starts at zero. A run that ends in `verdict_without_findings` counts toward the same two runs per head: the writer (`gate_artifacts.materialize_artifacts`) books a `fail` or `blocked` with zero findings of any severity as `unavailable` with that reason (ADR-080 besluit 1), with a `review_gate_result` receipt carrying `gate_status: unavailable` and `reason: verdict_without_findings`, a `## Herclassificatie` section in the report and no line in `rounds.ndjson`. When the second such run ends the obligation gets reason `verdict_without_findings_retry_cap` instead of `degenerate_retry_cap`, and the next request passes the gate over with a hop of that name (`_walk_takeover_chain`): the seat goes to the next reviewer of the takeover order. With no successor, an empty chain included, the seat ends in the named chain-exhausted state (`pr-<n>-<gate>-chain-exhausted.json`), never in a third run of that gate (OI-2984). `open_outcomes` lists that cap as kind `gate_retry_cap` too. The one operator way past the verdict rescue and the cap is `gate_obligation_runner.py --dispatch-prefix <id> --force-rerun --reason "..."`: logged, and recorded as `force_rerun` on the obligation, the request and the result record. It never passes a run in flight, and the round ledger still refuses a second verdict in a seat that has one on the head (§3).
- **A truncated diff is not a pass (OI-1851, per-gate cap since OI-1874):** glm_gate/kimi_gate/deepseek_gate/claude_gate (standalone and via `gate_runner`'s harness lane) cut the diff at a cap resolved by `gate_lane_contract.max_diff_chars(gate)`, keyed per gate (`VNX_KIMI_GATE_MAX_DIFF_CHARS`, `VNX_GLM_GATE_MAX_DIFF_CHARS`, `VNX_DEEPSEEK_GATE_MAX_DIFF_CHARS`, `VNX_CLAUDE_GATE_MAX_DIFF_CHARS`). All of them share one default of 800000 chars (operator decision 2026-10-03: every reviewer may read up to 500,000 tokens of diff; 3.8 chars per token measured would be 1,900,000 chars). The default is held at 800000 because the harness-lane prompt travels as one command-line argument and macOS `ARG_MAX` is 1,048,576 bytes (OI-1961, `ARGV_SAFE_MAX_DIFF_CHARS`); a configured value above that ceiling is clamped to it with a WARNING, a project may lower it per gate. Each gate resolves its own cap exactly ONCE per run (OI-1874 r3) and reuses that one value for both the prompt it builds and the `execution_depth` it records — two separate reads of a config value that can change mid-run (a project-config write racing the run) used to let the prompt's actual truncation disagree with the recorded `diff_truncated`. Every record carries the real size in `execution_depth` (`diff_chars`, `diff_truncated`, `diff_limit`, `truncated_files`). A clean verdict on a cut diff is `partial_review`, unless an agentic run with a parsed tool stream read at least one file per cut file; a fail stays a fail. The merge door gives NO-GO on it, and on any record showing an unread truncation, naming the size. Way out: a peer's full pass on the same head (e.g. `codex_gate`, uncapped), or split the PR. Under the cap nothing changes.
- **CI workflow conclusion (mandatory):** `gh run list --branch <head> --workflow "VNX CI" --limit 1 --json conclusion --jq '.[0].conclusion'` must equal `success`. `gh pr checks` listing green names is NOT sufficient — a multi-step job can still produce a `failure` conclusion. `VNX CI` is the fabric's own workflow; a project names its own with `ci_workflow` in its `branch_protection.yaml` on main (else `VNX CI`). No `enforcement` setting softens this gate, and a PR that changes, adds or removes `ci_workflow` needs `--allow-weaken "<reason>"`, because it would choose the workflow every later PR is judged on.
- **Function size ratchet (CI, blocks the merge):** the step `Function size ratchet` runs in the required job `Lint Patterns (silent-except + atomic-write)` and calls `scripts/ci/check_function_size_ratchet.py` against the merge base. It fails on two kinds: `crossed` (a function over 70 executable lines that is new or had 70 or fewer at the merge base) and `grew` (a function already over 70 that got longer). A head file that does not parse is reported as `unparseable`. Executable lines exclude blank lines, comment-only lines and the function's own docstring. Existing oversized functions block nothing as long as they do not grow, and a moved or renamed function counts as new. There is no allowlist and no override: the way out is a smaller function. The reviewer prompt no longer asks for a function-size finding (operator decision 2026-10-03), because CI decides it.
- **Receipt status:** `done`/`success`=review; `failed`/`failure`=REJECT+investigate; `unknown`=WAIT for finale (TTL 30 min, re-poll) — **`unknown` is NEVER `failure`**.
- **Post-merge sequence (mandatory):** after the merge via `pr_merge.py` (§2.1 below, not raw `gh pr merge`, which writes no `pr_merged` receipt), run `git pull --ff-only` then `vnx objective reconcile --project-id <pid>` to auto-close any track whose `pr_ref` points to the just-merged PR (advisory CHECK by default; add `--apply` to write).
- **Branch-protection preflight (golf B, B1):** `pr_merge.py` refuses a merge when live branch protection on `main` drifts from the project's `branch_protection.yaml`, or when the PR's own copy of that YAML weakens it (`--allow-weaken "<reason>"` is the only override). "The project" is the repo the merge goes into (`VNX_PROJECT_ROOT`, else the git toplevel of the cwd; the first output line is `doelrepo: owner/name`), and how strictly it is held is the project's call (`enforcement: enforce | warn | off`, OI-1849). Operator setup (GitHub App `vnx-gate`, keychain, first apply, migration, rollback) and how a consumer project sets this up: `docs/operations/FORGE_GATE.md`.
- **De samenvattende check `vnx-gate/review` (golf B, B3):** naast één check-run per poort (`vnx-gate/glm_gate`, ...) publiceert `scripts/lib/forge_gate_publisher.py review --pr <n>` één check-run per head die de enige vraag beantwoordt die branch protection nodig heeft: ligt er een geldig review-akkoord op déze commit. De regel is niet opnieuw opgeschreven: hij is `review_seat_evaluation.evaluate_review_seats`, dezelfde seat-evaluatie als de merge-deur (OI-2058, OI-2064, R5b), inclusief de overnameketen (OI-1576) en de uitsluiting van `ci_gate` als ondertekenaar (OI-1645). `success` alleen als elke vereiste seat gevuld is door een eigen reviewer met een bewezen pass op deze kop. `failure` zodra een review-peer op deze kop afkeurt (een FAIL-verdict of een blokkerende bevinding, in zijn JSON of in zijn rapport op schijf, wat de JSON ook zegt), of een seat-reviewer sprak en het bewijs niet houdt. `action_required` zolang een vereiste seat niet heeft gesproken: afwezigheid, uitval, een oordeel over een andere commit, of alleen een `ci_gate`-pass. Na de merge van R5b herpubliceert de T0 de check op elke open PR-kop, zodat geen oude `success` blijft staan. Nooit `neutral` of `skipped`: GitHub leest die op een verplichte check als VOLDAAN. De check staat in `pending_checks` en is dus nog niet verplicht — `pending-preview` toont het exacte PUT-object dat de promotie oplevert.

### 2.1 The governed merge contract (`scripts/pr_merge.py`)

The canonical T0 merge path is not raw `gh pr merge` — it is `scripts/pr_merge.py`, which runs the gates above, executes the merge pinned to the approved head (`--match-head-commit`), and emits the binding `pr_merged` receipt. A merge is not done when GitHub says so; it is done when GitHub says so **and** the receipt landed. The CLI gives two signals for that, and they are not the same:

- **`success`** means "the merge happened on GitHub." This is its original meaning and it keeps it; existing readers of `success` must not silently get a different answer (a deliberate choice in #1722, not an accident).
- **`receipt_ok`** means "the binding `pr_merged` receipt landed in `t0_receipts.ndjson`." This is the verdict that the audit trail has its evidence.

Three outcomes, three responses:

| outcome | `success` | `receipt_ok` | CLI exit | what the operator does |
|---|---|---|---|---|
| merge happened + receipt landed | `True` | `True` | `0` | nothing — the merge and its proof are both recorded. |
| merge happened + receipt did **not** land | `True` | `False` | non-zero | **do not re-merge.** The merge on GitHub is irreversible; only the proof is missing. Re-run `python3 scripts/pr_merge.py --pr <n>` after fixing the receipts file so the audit-trail evidence is captured. |
| merge did not happen | `False` | `False` | non-zero | the PR is unchanged; diagnose the error and retry the merge from the top. |

The middle row is the one that bites. A non-zero exit there is **not** "the merge failed" — the merge went through. Reading it as a failure and merging again operates on an already-merged PR, which is a no-op at best and a double-receipt / state corruption at worst. The error text on stderr says so explicitly, by design.

`--dry-run` is the one exit-0 path that involves no merge and no receipt; it is not a fourth outcome, it skips both.

The `dispatch_register.ndjson` register event is **best-effort**, not binding. Its `register_ok` flag is surfaced for visibility ("ok" / "warn-not-written") but never gates the exit code. Only the `t0_receipts.ndjson` receipt is binding. A doc that implies the register event is binding states it wrong.

**Where this is enforced:** `merge_pr` returns the result dict; `main` maps the three rows to exit codes (`EXIT_OK` only on dry-run or `success and receipt_ok`, else `EXIT_ERROR`). The code is authoritative; this section describes intent.

### 2.2 The merge door as a whole (`scripts/pr_merge.py`)

The preflights run in the order of `PREFLIGHT_ORDER` (the table lists five; `pr_size`, `main`, `morning_pause` and `door` are described below it and in 2.2.1). The door stops at the first refusal, writes a `pr_merge_refused` receipt (status `blocked`, the later preflights marked `not_evaluated`; nothing under `--dry-run`) and exits non-zero. The first output line names the target repo (`doelrepo: owner/name`).

CI runs only when the optional-feature snapshot's `ci_requirement(project_id)` requires it (ADR-092): the flag, enforcement dial, declared CI checks and review stack each count. When none requires CI, its preflight keeps verdict GO for the permit contract but explicitly records `status: waived`, `reason_code: ci_not_required` and the reason. A waiver still requires a valid PR head and branch. Unknown or unreadable feature configuration refuses with `OptionalFeatureRefused` and its named cause.

The door reads protection from one pinned main SHA through the existing lookup order and parser. The CI preflight and merge/refusal receipt carry the same `optional_features` snapshot and `waived_guarantees` list. Its `branch_protection.server_verified` is true only after the existing live comparison succeeds under `enforce`; `warn` carries the measured `drift_fields` (`branch_protection` when the server has no protection), and `off` stays unverified. A caller that never ran the door has no snapshot fields.

The `vnx-gate/door` check-run summary lists those recorded waivers on both creation and re-permit, without reading configuration again. A recorded empty list says `nothing waived`; missing or malformed legacy display data says `waived guarantees unavailable` without changing permit/publication rules. `vnx doctor` reads fresh under `current state`: each waiver names its feature, key, value, source and guarantee. Waivers and a CI-off request overruled by another canonical CI source are informational; `OptionalFeatureRefused` is a failure naming its code. This current state is not evidence of an earlier action.

With `vnx doctor --project-dir B`, the config resolver reads B's resolved runtime data root (`state/runtime_coordination.db`), including its profile and review stack; branch protection also comes from B. Doctor, the dispatch door and the merge door use one enforcement-dial lookup: `$VNX_HOME/.vnx/governance_enforcement.yaml`, then `<project_root or $PROJECT_ROOT>/.vnx/governance_enforcement.yaml`, then `$VNX_HOME/governance_enforcement.yaml`. An explicit project root replaces only the middle candidate; the first existing entry wins. Ambient `VNX_STATE_DIR` cannot substitute another project's config store. An absent store is an uninitialised project: a WARN naming the missing `state/runtime_coordination.db`, which does not fail non-strict doctor. An unreadable or corrupt store or failed config autowire stays a named FAIL, even with environment overrides; it never means `nothing waived`.

| # | Preflight | Refuses when | Release |
|---|---|---|---|
| 1 | `ci` (`_run_ci_gate`) | the PR head cannot be resolved, the head SHA is not 40 characters, the project's CI workflow has no run for that SHA, a run is running or queued, or the latest completed run is not `success` | `--override-reason "<text>"`; one reason also covers preflight 2 |
| 2 | `review` (`_run_review_gate`) | no obligation names a gate for this PR, or `check_review_gate_for_merge` does not return GO: every required seat must be filled by a distinct reviewer on the head (OI-2058 R5b). Since R3b the risk class of the head decides which seats are required: the first seat of the stack at low and medium, every seat at high and critical, the class derived from the PR diff against the PR's own base (`baseRefName`) after a fetch and fail-closed to high (section 2, "Which seats a merge requires"). No review peer may reject the head, by a FAIL verdict or a blocking finding in its JSON or in its report on disk, whatever the JSON says (`scripts/lib/review_seat_evaluation.py`; evidence, head scope, takeover rules: `docs/core/45_HEADLESS_REVIEW_EVIDENCE_CONTRACT.md`). A seat filled by a takeover (`claude_gate` included, R7) counts like the seat's own gate when its record carries the seat in `takeover_path` and a PASS on the exact head; a pass on another head counts for nothing. The refusal names the class, its reason (the deciding path and its category, or "no high-risk path"), the required seats, every unfilled seat and who could still fill it | the same reason; no flag lowers the class |
| 3 | `adr` (`_run_adr_gate`) | an ADR file added by the PR reuses a number already on the base branch; skipped for a PR GitHub already shows as MERGED | none |
| 4 | `contract_invalid` (`_run_contract_invalid_gate`) | the latest decided deliverable outcome receipt of the dispatch is `contract_invalid`, or the ledger is unreadable; without a resolvable dispatch id the gate is a loud GO (section 14) | `--override-contract-invalid "<text>"`, for that one code only |
| 5 | `branch_protection` (`_run_branch_protection_gate`) | the running door differs from main, live protection drifts from `branch_protection.yaml`, or the PR's YAML weakens main's | `--allow-weaken "<text>"`, for a weakening the PR's own YAML makes; drift under `enforcement: enforce` and a door mismatch have no release |

The review preflight reads `VNX_REVIEW_SEAT_RULE` through `review_seat_evaluation.active_seat_rule` (the one helper, over the same `config_runtime` path the review stack uses): unset — the state of every project without a row — and `first_seat_or_every_seat_by_risk` keep the risk rule, any other value fails closed to it and is recorded by name, and `first_seat_or_every_seat_on_signal` activates the signal rule of section 2. Track closure and the enforcement check judge a receipt under the rule its own record names, never under the current key. Since 2026-11-09 vnx-dev decides by `first_seat_or_every_seat_on_signal`, set as a `project_config` row written through `config_store_db.set_config` with an approval id; every other project has no row and keeps `first_seat_or_every_seat_by_risk` (the unset key). Rollback: the row set back to `first_seat_or_every_seat_by_risk`, or `VNX_OVERRIDE_REVIEW_SEAT_RULE` as the immediate brake; re-measure after 50 merges and revert when the miss ratio rises above 10 percent of the sample.

The door checks itself inside preflight 5 (`_door_blob_hash_gate`): it hashes eight files of its own library with `git hash-object` and compares them with the blob SHAs on `main` (or on the release tag for an install): `scripts/pr_merge.py`, `scripts/lib/forge_protection_drift.py`, `scripts/lib/merge_preflight_adr_check.py`, `scripts/lib/merge_preflight_ci_check.py`, `scripts/lib/contract_invalid_ledger.py`, `scripts/lib/merge_target.py`, `scripts/lib/vnx_paths.py` and `scripts/lib/ci_contexts.py`. The check runs inside `pr_merge.py` itself, and it runs after preflights 1 to 4, not before them.

After the five preflights `merge_pr` calls `_do_merge`:

1. **The pin.** `gh pr merge --<method> --match-head-commit <sha>` with the SHA preflight 1 approved. A head that moved since is refused (`_is_head_moved_refusal`). `--auto` is added only when the repo allows auto-merge. A direct caller of `merge_pr` with an empty `head_sha` merges unpinned.
2. **GitHub must say MERGED.** A zero exit of `gh` is not a merge. `_pr_actually_merged` reads the PR again and requires state `MERGED`.
3. **The binding receipt.** `_emit_receipt` writes `pr_merged` with all five `preflight_gates` records (each overridden gate shows `overridden: true`) and `review_seats`: the seat rule the merge was judged under, the effective seats and their source, the head and who filled which seat (`seats` empty with `verdict: overridden` after `--override-reason`). Since R3b the rule is `first_seat_or_every_seat_by_risk`, and the record also carries `base_branch`, `stack`, `required_seats`, `risk_class`, `risk_reason`, `risk_source` and the full `risk` record (an override record carries `base_branch` too, so closure reads the class against the same base). Track closure applies the seat rule to a merge with that field and keeps a merge without it under the rule it was merged under; a merge recorded under the older `every_seat_distinct_reviewer` stays judged by that rule, without a class. Under the new rule closure demands the record's `required_seats` and nothing else of the stack: a seat the class did not require gets no per-gate check, while its FAIL on the merged head still fails closure, as it refuses the door. A record whose `stack`, `seats`, `required_seats` and `risk_class` do not agree leaves no seat out. The exit is 0 only when the merge happened and the receipt status is `appended` or `duplicate` (the three outcomes of section 2.1). The `dispatch_register.ndjson` event is best-effort and never changes the exit code. When the signal rule is active, the record carries that rule name and the signals found; until then the rule recorded is the one named here.

`pr_size` (`_run_pr_size_gate`, ADR-088) runs right after `ci` and before `review`, so an oversized PR costs no review round. It calls `pr_size_policy.verdict` on the head `ci` pinned, measured with git in the target repo (never GitHub's additions field), with the door's own project and store (`active_store`, read strict). `VNX_PR_SIZE_ENFORCE` decides: `refuse` is a NO-GO with `pr_size_above_limit`, `pr_size_unmeasured` (naming the failed step), `pr_size_config_unreadable` or `pr_size_config_loosened`; `warn` passes with that reason on the receipt; `off` measures nothing and records `waived: pr_size`. Above the limit the door reads the operator's grant (`pr_size_policy.read_grant` over `operator_queue.latest_grant`, the inbox ledger of that store; ADR-088 decision 5): measured lines at or below the granted ceiling are GO `pr_size_within_exception`, above it `pr_size_above_exception`; no grant keeps `pr_size_above_limit`, and a ledger or grant row that cannot be read, or no project id, is `pr_size_exception_unknown` (never "no grant", never "granted"). Every run measures its own head, so a grant does not cover a later round that grew. An unreadable store or a loosening override refuses in every mode, and an exception inside the gate is `pr_size_unmeasured` naming its type. The preflight record and both receipts always carry a `pr_size` block: `verdict`, `lines`, `limit`, `limit_kind`, `security_paths_hit` (first three), `mode`, `source`, `reason`, `waived`, `detail`, `errors`, and the grant judged under: `grant_point_id`, `grant_ceiling`, `grant_quote`, `grant_by`, `grant_at` (empty without one) (`verdict: not_evaluated` when an earlier gate refused). No release flag yet.

A raw `gh pr merge` runs none of this code; only GitHub's branch protection applies to it. Every release of this door, who may use it and the trail it leaves: `docs/core/LOCKS_AND_RELEASES.md` stage 7.

`vnx pr-ready <PR> [<PR> ...] [--json] [--verbose]` (`scripts/pr_ready.py`, `scripts/lib/pr_readiness.py` `assess`) lays out the evidence per PR before the door is called: a header line, `CI` (required contexts passed of total), `GATES` (each review seat, through the door's own seat evaluation since R5b: OK on head, OK via takeover, NOT on head, absent, UNMEASURABLE; plus a NO-GO line for every reviewer that rejected the head, also when another reviewer filled the seat its gate name stands for, so the review side says READY exactly when the door says GO), `COST` (what is still outstanding) and `VERDICT` (`READY`, `NOT READY` or `UNMEASURABLE`). Exit codes: 0 ready, 1 not ready, 2 unmeasurable (it beats not ready), 10 bad input. Nothing consults it: it reads the declared gates and the required branch-protection contexts, not the door's workflow-run check, and it runs neither the ADR, `contract_invalid`, door-integrity nor weakening checks. `READY` does not mean the door will merge.

### 2.2.1 The main gate (ADR-073)

`main` stands in `PREFLIGHT_ORDER` before `door`, always. Without `VNX_MAIN_UNVERIFIED_MAX` the gate writes `mode: off`, verdict GO, reason `niet geconfigureerd`, and the merge behaves as before: no `gh` read, no lock.

With the key (per project, in `project_config`) the window is every merge since the last green VNX CI run with the heavy profile (`scripts/lib/main_window.py`). The gate is NO-GO on:

- a red run, named "vermoedelijk, niet bewezen" with the run id;
- a named run state: `stale_run`, `no_run` or `receipt_only_stale`;
- an unmeasurable window (for example `history_incomplete`, `base_time_unknown`, `invalid_input`), an unreadable config (`config_unreadable`) or an exception while reading (`window_unreadable`);
- running merges that reach N (`unverified_limit`).

A merge known only from its `pr_merged` receipt counts: GitHub can lag behind the merge it just accepted.

The lock is one flock per project, the file `main_admission.lock` in the state dir. When the window is on, the door takes it after the early `main` check and re-reads the window under it as the last check before it publishes the door permit and runs `gh pr merge` (`_locked_door_merge`, `_reread_main_gate`). The re-read sits before the permit, so a NO-GO there needs no permit revoke. A wait past `MAIN_LOCK_TIMEOUT_S` refuses with `main_lock_timeout` (the holder is named). A window that turned NO-GO under the lock refuses with `main_window_changed_under_lock`. The lock is released after the receipt. Both receipts carry `main_admission`, including `lock_wait_s`.

`--override-main "<reason>"` covers only this gate, never the CI gate (`--override-reason`). An empty reason is refused. The reason lands on the receipt. The way back on a red main is a revert PR or a fix-forward PR merged with `--override-main revert_or_fix_forward`.

`--override-morning-pause "<reason>"` covers only the `morning_pause` preflight (it runs between `main` and `door`, ADR-095): inside the morning pause a merge is refused without it, an empty reason is refused, and every refusal and override is one line in the morning-round ledger, and an override whose ledger line cannot be written is refused too (`morning_pause_override_unrecorded: <exception type>`).

Who sets the key: Vincent, or the T0 with his approval-id, through `config_store_db.set_config` (it writes an audit row). A builder never does.

The probe `vnx main-window status [--json]` (`scripts/main_window_cli.py`) is read-only. It prints `verdict`, `mode`, `reason`, `base` (sha and run), `running` and `first red`, plus `config:` lines for an invalid config; `--json` gives the full admission record. Exit 0 is GO (also mode off), 1 NO-GO, 2 the probe could not run. A merge chain asks the probe and starts a merge only on GO. The door stays the guardrail, so a running window gives no string of `pr_merge_refused` receipts.

### 2.3 The CI sweep and what a green CI does not prove

The Profile A job of `.github/workflows/vnx-ci.yml` runs pytest over `tests/` in two phases and skips every file listed in `scripts/ci/test_exclusions.txt`. The serial phase runs the entries of `scripts/ci/serial_tests.txt` with `-p no:xdist` (the file holds comments only, so the phase is inactive). The parallel phase runs the whole tree with `-n 4 --dist loadfile`, a 180 second limit per test, and is followed by the required completeness step (`scripts/ci/check_xdist_parity.py`). `VNX_CI_XDIST=0` falls back to one serial run. The full description is `docs/core/CI_PROFILE_A.md`. At base `d8b58c359` the exclusions file has 208 lines: 93 entries and 115 comment or blank lines. Format: one entry per line, `tests/<path>.py  # <OI or measurement>`; whole-line comments and blank lines are skipped. `scripts/ci/profile_a_pytest_args.sh`, which the job calls, strips the comment and passes `--ignore=<path>` to pytest, and it does not check that the path exists. `scripts/ci/check_test_exclusions.py` requires a reason, an existing path and no duplicate; it runs from `scripts/local-ci.sh`, and in CI only through `tests/test_ci_check_test_exclusions.py`, which is inside the sweep. Of the 1584 tracked `test_*.py` files under `tests/`, 93 (about 5.9 percent) are excluded. The reasons: 80 cite OI-1227 (red when run alone), 5 cite OI-1420 (green alone, red in the sweep), the other 8 cite a single OI or a measurement.

The sweep also skips tests whose name or class contains `TestFlagGateClaude`, `test_ensure_receipt_does_not_touch_real_store`, and the `live`-marked replay tests under `tests/f39/`. A PR that changes only `docs/`, `claudedocs/` or root `.md` files runs 4 test files instead (the light profile, `scripts/ci/classify_ci_profile.py`).

So a green CI does **not** prove:

- that an excluded test file passes, or that it would catch the change of the PR;
- that the door logic works against live GitHub: the suite stubs the `gh` calls of the ADR, branch-protection and target-repo gates in `tests/conftest.py`;
- that a review verdict exists, that the ADR number is free, that the dispatch is not `contract_invalid`, or that branch protection holds: those are the merge door's checks, and CI does not run the door;
- function size outside `scripts/`, `vnx_cli/` and `dashboard/`, or inside a `tests` or `spikes` path; lint patterns outside `scripts/` and `dashboard/` or on lines the PR did not add;
- anything on a docs-only PR beyond the four light-profile files.

A required check is not a verdict either: the `Dispatch-ID Slug-Match Gate` is a required context whose workflow exports `VNX_SLUG_ENFORCEMENT=0` (shadow). Override, project row and global config outrank that env value; unreadable configuration retains enforcement. Do not quote a test count from a green run. Every CI lock, its release and its test: `docs/core/LOCKS_AND_RELEASES.md` stage 5.

### 2.4 The gate profile (`VNX_GOVERNANCE_PROFILE`)

One key sets a project's gate weight in one move: the review stack the door asks, the review round
cap, the takeover chain and the plan-gate seats.

- **Where the reasons live.** The durable contract, the full table and every decision behind it are
  **ADR-060** (`docs/governance/decisions/ADR-060-poortprofiel-per-project.md`). The safety floor and
  the `gate-merge` exception are **ADR-008, amendment 4 (2026-11-08)**. This section is the operator
  half; it repeats neither document.
- **Setting it.** One `project_config` row, `VNX_GOVERNANCE_PROFILE`, per project. Write it through the
  audited operator surface (`scripts/lib/config_store_db.py:133`: the value plus a mandatory
  `project_config_audit` row in one transaction); that surface needs an `approval_id` for this key
  because its registry entry is marked `approval=True` (`scripts/lib/config_registry.py:205-215`).
  The `vnx` CLI has no config subcommand: write the row through that surface.
- **Precedence, per value.** `VNX_OVERRIDE_<BARE>` > the `project_config` row > the enforcement layer
  (the two stacks only) > the profile > the global file `~/.vnx/config.json` (ADR-087) > `VNX_<BARE>`
  > the registry default (`config_registry.resolve_with_source`, `scripts/lib/config_registry.py`).
  The profile deliberately outranks a bare env var and a global value; an operator value on a field's own key, `override` or row,
  outranks the profile (`scripts/lib/gate_profile.py:173`).
- **What each profile does.** `standard` contributes nothing: every reader keeps its own chain, so an
  unset key and `standard` are today's behaviour (`gate_profile.PROFILE_TABLE`,
  `scripts/lib/gate_profile.py:66`). `ci_gate` joins a stack when `VNX_CI_GATE_REQUIRED` is true, never
  because of the profile. `heavy` adds `claude_gate` as a third stack seat and keeps the same three
  takeover names as the other profiles. Since 2026-11-11 no profile names `kimi_gate`.

| Profile | Review stack (door asks) | Round cap | Takeover chain | Plan-gate seats |
|---|---|---|---|---|
| `light` | `codex_gate` (+`ci_gate`) | 2 | codex, deepseek, claude | 1 |
| `standard` (default) | `codex_gate,deepseek_gate` (+`ci_gate`) | 3 | codex, deepseek, claude | 1 |
| `heavy` | `codex_gate,deepseek_gate,claude_gate` (+`ci_gate`) | 5 | codex, deepseek, claude | 2 |

**Reading the effect.**

- `vnx gate-profile show` prints the profile with its source, both stacks with the source of every
  name, and the four values with their own source (`scripts/gate_profile_cli.py:53`).
- `--json` gives the same as a record; `--value <field> [--csv]` prints one value for a script.
- Two views, one function: `review_stack` is what the door asks (`scripts/lib/gate_profile.py:292`),
  `required_stack` is what `vnx gate` verifies (`:317`) — the `checks.*_required` dials from
  `.vnx/governance_enforcement.yaml` applied on top. Level >= 2 makes those gates the stack; level 0
  removes a seat; level 1 requires nothing. When the two views differ, the command prints the
  two-sources warning (`:77`).
- In this project the dials are codex 2, deepseek 2, ci 3 (`.vnx/governance_enforcement.yaml:15-28`), so
  `required_stack` is `codex_gate,deepseek_gate,ci_gate`, equal to today's request stack.

**The trail in receipts and records.**

- The review request record, the `review_gate_result` receipt and the `pr_merged` record carry
  `profile`, `profile_source` and `profile_error` (`scripts/lib/review_seats.py:128`,
  `scripts/lib/gate_recorder.py:1943`, `scripts/lib/review_seat_evaluation.py:1704`). A refused value
  adds `profile_raw` and leaves `profile` null.
- A record without the keys is **unknown**, never `standard`. The fields are additive and carry no
  schema bump.
- The plan-gate's `gov_trace` and its evidence record say `profile=<name> (<source>)`
  (`scripts/planning_cli.py:4868`, `scripts/lib/plan_gate_evidence.py:114`).

**`light` on a signal path is refused.**

- A security, schema, irreversible, outside-repo or store-resolution head keeps two review seats under
  every profile. `light` has one, so on such a head the door refuses and names the profile and the
  path in `RequiredSeats.error` (`scripts/lib/review_seat_evaluation.py:791`). It never quietly raises
  the stack to two: raising would make the profile lie.
- The one exemption is a head whose deciding category is **only** `gate-merge`
  (`scripts/lib/review_seat_evaluation.py:770`), the operator decision of 2026-10-30.
- The escape is explicit and stays in the request: name a two-seat stack
  (`--review-stack codex_gate,deepseek_gate`) and the stack wins over the profile.
- On the plan-gate side the floor is `second_seat_from_start`
  (`scripts/lib/plan_gate_panel.py:2381`), which `compose_panel` takes as
  `max(profile_seats, floor)` (`:647`).

**A malformed value fails closed.**

- An unset, empty or whitespace value is `standard`. After one `strip()` only `light`, `standard` or
  `heavy` is legal, case-sensitive. Anything else (`zwaar`, `Heavy`, `high`) raises
  `GateProfileConfigError` naming the raw value and its source (`scripts/lib/gate_profile.py:99`).
- Nothing falls back to `standard`: the door requests nothing and blocks, `vnx gate` stops with the
  reason instead of picking a literal (`scripts/commands/gate.sh:33`), the plan-gate refuses
  (`scripts/planning_cli.py:4851`), and `vnx gate-profile show` prints the error and exits 2
  (`scripts/gate_profile_cli.py:35`).
- A typo therefore stops merges in that project until the row is corrected. That is the design, not a
  bug.

**Rollback.**

- Remove the key or set the row to `standard`; that is the whole rollback, no code and no migration.
  It restores the old chain for **future** requests; open obligations keep the requirement they were
  booked under.
- ADR-060 §7 states per clause what of the change contract holds today and what is a limit: a
  not-yet-started obligation is **not** retired by a lighter profile (no code path ties `retired` to
  the profile), and an explicitly named stack is not re-judged against a profile that became stricter.

### 2.5 The review scope (`VNX_REVIEW_SCOPE`)

A profile key with three values (ADR-064 "De schakelaar", ADR-060 amendment): `full` (default: every round is a full review), `delta_shadow` (the full round decides, the shadow delta runs next to it and books in `review_gates/shadow/delta.ndjson`) and `delta` (the codex seat decides an eligible medium follow-up head with the delta round and runs no shadow; every other head stays a full round whose record names `full_review_reason`, and the second seat stays full). `review_scope.active_review_scope` reads it and answers `full` for an unset, empty, unknown or unreadable value and for a `delta` row without an approval id. The operator sets it as a `project_config` row through `config_store_db.set_config` with an approval id; writing `delta` is refused unless the DR-5 measurement over all shadow lines passes with a planted manifest, DR-7 is merged with its reconstruction test on `main`, and the latest `VNX CI` run on `main` concluded `success`; a check that cannot be made refuses. Rollback is the key on `full` or the row removed: the next request is a full review, no record is rewritten.

### 2.6 The seven review invariants (T0 closure check, moved from the T0 role)

All seven hold before a PR closes; any missing or mismatched surface blocks completion. The receipt converter and the merge door enforce them; this is the reviewer's checklist.

| # | Invariant | Blocks on |
|---|---|---|
| 1 | Request record exists | `review_gates/requests/` |
| 2 | Execution actively started (not just `queued`) | Runner confirmed or dispatch sent |
| 3 | Result record exists | `review_gates/results/` |
| 4 | `contract_hash` matches active review contract | Non-empty + matches |
| 5 | `report_path` non-empty in result | Present in result payload |
| 6 | Markdown report file exists | `$VNX_DATA_DIR/unified_reports/` |
| 7 | Result JSON and report verdicts agree | No contradiction between the two |

When result and report disagree it is an evidence failure, not a soft warning: do not close. The workflow-level `VNX CI` conclusion for the exact PR head is checked by the merge door (§2.1); `gh pr checks` lists jobs while the workflow can still conclude `failure` (merges on 2026-05-06/07 missed exactly that).

## 3. PR size + iteration caps

- Target **300–450 changed lines** (tests included); **hard cap 450**, and **300 or less** on security, permission and auth paths (operator decision 2026-11-09, measured on 67 merges of 2026-11-08: 150–300 lines 0.8 h and 1.23 review rounds, 300–450 lines 0.6 h and 1.33 rounds, above 450 lines 1.5 h and 2.89 rounds). Serially dependent changes on the same files are bundled into one PR; independent PRs stay separate. In code, `check_pr_size` warns above 450 (GO, "large but not blocking") and holds above 600; above 450 split via track_dependencies. Exceptions (no cap): auto-generated migration SQL, single-bug-class test surface, mechanical renames. Put the LOC budget in the dispatch instruction.
- **Measurement (#1249):** `check_pr_size` (`scripts/pre_merge_gate.py`) measures `merge_base(base, head)..head`, and fails loud when the base cannot be resolved. It previously measured `git diff HEAD~1 HEAD` — the dirty working copy relative to one commit back — which over/under-counted whenever local HEAD carried commits the PR itself doesn't (258 reported lines for a PR that actually had 110, including 50 deletions not in the PR).
- **B3.1** — if a review round finds ≥3 blocking findings → stop fix-forward, dispatch `architect` for system-level review, decide rewrite-or-defer. In code the tiebreaker decides (`vnx review cap-verdict`, ADR-041): `verkleinen` (one extra round) or `terug-naar-plan`, which turns the remaining codex blockers into OIs, sends the deliverable back to `proposed` (the operator promotes it again), closes the PR, and from then on the merge door counts no PASS of that PR, `--override-b3` included.
- **B3.2** — two thresholds, either one stops: **(a)** a round has ≥1 blocker AND cumulative blockers ≥6; **(b)** the number of codex FAIL rounds on distinct heads since the PR's `opened` line reaches `VNX_REVIEW_ROUND_CAP` (default 3, per project, `review_rounds.round_cap`; a malformed value fails loud and never falls back to 3 — the same contract as the plan gate's `max_rounds`). Stop, scope-shrink + OI (override `--override-b3 --reason "..."`). The rule name stays B3.2 (no migration: the store's `CHECK (cap_rule IN ('B3.1','B3.2'))` is unchanged); the ledger record and the receipt name which threshold fired as `threshold: blockers | rounds`. The setting resolves `VNX_OVERRIDE_REVIEW_ROUND_CAP` (env) > the project's `project_config` row > `VNX_REVIEW_ROUND_CAP` (env) > default. `vnx` has no config subcommand: a non-default goes through `dashboard/api_config.py` or a `project_config` row, and setting the override high is the rollback without code.
- **Enforced in code (R1).** Every PASS and FAIL of every review seat is a line in `state/review_gates/rounds.ndjson`, keyed by project, PR, head and seat (`scripts/lib/review_rounds.py`), written before the result record; a write that fails publishes no verdict. A round is a codex-seat verdict on its own head (a takeover in that seat counts, the second seat does not, a returning blocker counts again); B3.1 is checked before B3.2, B3.2's blocker thresholds before its round cap, and the cap stays once it falls. The gate refuses a second run on a head that has a verdict in that seat and every codex-seat run on a PR at the cap (`gate_request_handler`), the merge door counts a PASS only when its line is in the ledger and never a codex-seat PASS at the cap, and `dispatch_cli` refuses a build on a capped PR's branch. `--override-b3 --reason "..."` on `review_gate_manager.py request|request-and-execute`, `pr_merge.py` and `dispatch_cli.py` wins over the cap and is recorded (ledger line, `review_gate_result`, `pr_merged`). The door counts only a PR that is opened in the ledger (an `opened` line). The gate writes it for a PR without any earlier review; one earlier headless report, decided result record or `review_gate_result` receipt, or a source among those that cannot be read, makes the gate refuse every seat as `round_history_missing` (`--override-b3` does not lift that). A PR with review history from before the ledger opens only with `vnx review rounds open --pr N --reason "..."`, and the cap starts at zero from that line: everything booked for the PR before it (a blocker, a FAIL, a PASS) counts for nothing at the gate, the merge door and the dispatch door (`Ledger.for_pr`). With `--data-dir` and a `VNX_STATE_DIR` that overrides the state dir with another one, the command refuses and names both ledgers. A re-anchored verdict (`gate_reanchor_cli.py`) gets a line for its new head that names the head it came from, only when that head's line is counted, and it is no new round. A seat handed to the next reviewer within one call passes the ledger again first, as its first request did. An unreadable ledger stops every PR it can touch until the operator sets the file aside; nothing removes or rewrites a ledger line.
- **The env carrier (RG-5).** The same override also comes through `VNX_OVERRIDE_B3=1` plus `VNX_OVERRIDE_B3_REASON="..."`, at both doors (`pr_merge.py`, `review_gate_manager.py`). The flag wins when both carriers are given, and either carrier without a non-empty reason is refused with the door's existing text — there is no override without a reason on the receipt. The merge record and the gate record carry the reason with `carrier: flag | env`.
- **`mergen-met-OI` counts at the door (R2c, RG-4).** A B3.2 tiebreaker can pick `mergen-met-OI`: the remaining codex blockers become open items (dedup key `review-cap:<project>:<verdict>:blocker-<n>`), the deliverable stays where it is and the PR stays open. The merge door then counts the codex seat on **that one head** without a PASS, under three conditions, each read fresh at the door: the verdict stands on the head being merged (`vnx review cap-verdict`); an `operator_approval` names the verdict id, the PR number **and** the head sha — one approval per use, so a second verdict or a new head needs a new approval; and the aftermath is booked complete (every remaining blocker has its open item, and the `merge_ready` record carries `open_items_written` with that count). A half-written aftermath is a NO-GO that names what is missing. The verdict lifts only the codex seat's veto on that head: every other FAIL record stays a veto, and on a high PR the kimi seat still needs its own PASS. Before the merge the door republishes `vnx-gate/review` for that head — with the `--override-b3`/`VNX_OVERRIDE_B3` reason or the verdict as evidence — and refuses, naming the check, when that publication does not go out.

## 4. Skill routing (route to the most specific specialist)

| Work | Skill |
|---|---|
| schema/migrations/SQLite/FTS5/multi-tenant/UPSERT/"rows missing" | **database-engineer** (MUST, not backend-developer, for `schemas/`, `scripts/migrate*`, `_import_table`, any SQLite schema touch) |
| VNX intelligence schema, central DBs, dispatch lifecycle, project_id propagation | intelligence-engineer |
| endpoints/scripts/refactor/general server-side | backend-developer |
| UI/dashboards | frontend-developer | review | reviewer (DB second-opinion when `schemas/` touched) |
| api design | api-developer | tests | test-engineer | perf | performance-profiler | security | security-engineer |
| architecture/planning (NOT implementation) | architect | skills | skill-creator |

This table routes a dispatch to a role. Binding a *skill* — a method document that rides along with an existing role — is a spec field, not a routing decision: see §15 (ADR-048).

A role also declares a *set* of skills (`agents/<role>/config.yaml:skills`). That set is a second, independent axis from the single bound slug, and from `VNX_AGENT_LAYOUT=on` (R6 of `agent-skill-discovery-binding`) it is materialised where the provider discovers it: see §15 "Where the role's skills land" (ADR-059).

## 5. Lane selection (which dispatch path)

| Task | Lane |
|---|---|
| Parallel / independent claude feature work (default since A2, 2026-08-26) | `dispatch_envelope.run_envelope_headless_plan` (`claude_headless`) — `claude -p` via envelope, isolated worktree, subscription-safe |
| Same work, but a human needs a live pane to watch or intervene | Not offered. The tmux-spawn lane was removed on 2026-09-18 (`docs/operations/TMUX_SPAWN_LANE.md`) |
| Terminal-pinned single-worker PR (Wave 5 smart-context, lease, triple-gate) | `subprocess_dispatch.py` |
| Work expected to run >30 min | `subprocess_dispatch.py` |
| PR review gate | `review_gate_manager.py` / `t0_gate_enforcement.sh` |
| Pure utility (no PR, no gate) | direct Bash |

T-G1 removed the per-terminal selector for the workers: T1, T2 and T3 always deliver on the subprocess branch, `VNX_ADAPTER_T{n}` is not read for them, and no value moves a worker back to tmux. T0 keeps the explicit opt-in (`VNX_ADAPTER_T0=subprocess`) until T-B2. `subprocess_dispatch.py`'s `main`/`__main__` and `_pool_heartbeat_loop` stay as the hard-parked rollback route (`VNX_SINGLE_ENTRY_DISPATCH=0` / `VNX_DISPATCH_LEGACY=1`).

PR/gate work is routed through `vnx dispatch`, which selects the lane; the single-entry door is the default single funnel for that selection (ADR-024, see header). `dispatch_plan.resolve_claude_lane()` is the single source of truth for the claude lane: a `provider=claude` spec resolves to `claude_headless`, with or without an explicit `allow_headless` (which needs a `headless_reason` and adds a "HEADLESS lane opted-in" plan warning). The tmux-interactive lane, its `force_tmux` opt-out and its `VNX_ALLOW_TMUX_LANE` brake were removed on 2026-09-18. A staged spec on disk that still carries `force_tmux: true` is ignored with a loud stderr warning and runs headless (`dispatch_cli._note_removed_lane_keys`); a spec that carries `force_tmux: false` is ignored with a log line. T1/T2/T3 build workers default to the `sonnet` model on the claude lane (`workers-kimi-pinned`, `pin_semantics: default` — see §8), so the headless lane is their default; a spec that names another model or provider overrides it. Door defaults: `base_ref` `origin/main`, `deadline_seconds` 3600 (receipt-wait ceiling, `stage_spec_bundle`); the staging gate is the staged bundle itself (ADR-006).

**History: why the default moved (measured, not a preference):** the envelope lanes behind `claude_headless` wired the OI-1115 duplicate-PR guard (`skip_pr`); the tmux lane never did until A3. Field consequence 25/26-08-2026: 3 of 3 dispatches built on an existing dispatch branch opened a second PR on the same sha (#1685, #1686, #1687). A3 (#1689, main `50255a3c`) closed that gap on the tmux side, and A2 (#1693, main `282de69b`) separately moved the default to headless. Headless also closes two governance gaps (isolation, report-before-receipt — see §8). Since 2026-09-18 headless is the only claude lane.

**Deadline override (20260716-deadline-passthrough):** the consumer-door `vnx dispatch-agent --deadline-seconds N` (300-14400, out-of-range hard-errors) overrides the 3600s default end-to-end via `dispatch_bridge.deliver_via_door(deadline_seconds=...)` -> `stage_spec_bundle(deadline_seconds=...)`. `bin/vnx dispatch` needs no separate flag — on the staged path it only ever consumes an already-staged `dispatch-spec.json`, so a bundle staged with a custom `deadline_seconds` (via `stage_spec_bundle` directly, per §12) already carries it through. The exception is the raw `.md` legacy lane (`scripts/commands/dispatch.sh` `cmd_dispatch`, `:288`/`:315`): a bare `vnx dispatch <file.md>` is refused outright under the door default (ADR-025, implemented 2026-09-27) — it only reaches the legacy lane under the `VNX_DISPATCH_LEGACY=1` rollback hatch, and even there it never reads a `dispatch-spec.json`, so it has no deadline override to carry.

**Worker permissions default (#1016, revised 14-08):** detached subprocess workers launch **scoped** by default — `--permission-mode acceptEdits` + empty ambient MCP + role allow-list from `.vnx/worker_permissions.yaml`. The old blanket `--dangerously-skip-permissions` default rested on the worktree argument, which weighed one axis and missed the MCP axis: worktree isolation bounds the filesystem, not the network, and an MCP server talks to a service outside the checkout (measured 14-08: six ambient MCP servers still connected from a dispatch worktree without opt-in). Blanket skip is now the explicit opt-out — `VNX_WORKER_BLANKET_SKIP=1`, or the legacy `VNX_WORKER_SCOPED=0`/`false`/`no`/`off`. A `working_tree_only` dispatch (plan-review/plan-write, no commit/push allowed) fail-closes: it refuses the opt-out paths where the commit/push deny would not bind. Full detail: `docs/operations/WORKER_PERMISSIONS.md`.

**Codex execution deadline (OI-3083):** the envelope's `codex` lane passes `float(spec.deadline_seconds)` to `spawn_codex(total_deadline=...)`, matching the Claude subprocess and provider-plan adapters. A declared 3600s or 5400s deadline therefore replaces the spawn helper's 600s default. With no explicit stall override, the shared OI-903 policy raises Codex's 60s chunk timeout to half the total deadline: 1800s and 2700s respectively. Silence lasting that long can still stop a worker before the total deadline; shorter thinking gaps survive. Explicit `VNX_CHUNK_TIMEOUT` overrides retain precedence. Regression coverage: `tests/test_codex_adapter_deadline.py` and `tests/test_streaming_drainer.py`.

**Known gap (OI-188):** no lane reliably edits files under `.claude/skills/` — Claude treats the loaded skill dir as read-only. Edit skill files manually from T0/operator.

### 5.1 The side-door audit gate — three states, an override, a fail switch

`scripts/lib/dispatch_sidedoor_audit.py` (CI step "Side-door exhaustiveness audit" in `vnx-ci.yml`) scans for files that invoke a lane script as a delivery path and classifies each into THREE states, not two:

- **(a) door-routed** — the invocation routes through the door (`dispatch_bridge.deliver_via_door`). Handled, no finding. `DOOR_ROUTED_CALLERS`.
- **(b) known OPEN side door** — the file calls a lane directly (not through the door) and is tracked until closed. A loud finding, reported by name with `owner`, `closure`, and `tracking`. `OPEN_SIDE_DOORS` (structured records — a comment is NOT a closure condition).
- **(c) unaudited** — a scanned caller in neither list. A NEW side door; the watcher FAILS.

Override (house style of `VNX_OVERRIDE_WORKER_CLAUDE`): `VNX_OVERRIDE_SIDEDOOR=1` plus a non-empty `VNX_OVERRIDE_SIDEDOOR_REASON`. The flag is INERT without the reason — a flag with no reason never lets a bypass through (blocking refusal). It only ever softens a bucket-(b) fail, never an unaudited (c) caller.

The bypass is recorded, not just allowed: each applied override appends one NDJSON record (timestamp, reason, path, owner, closure, tracking) to `<data-dir>/state/sidedoor_overrides.ndjson` (same tree as receipts and escalations). Count how often: `wc -l <data-dir>/state/sidedoor_overrides.ndjson`; read the fields back via `dispatch_sidedoor_audit.read_sidedoor_overrides(<path>)`.

The fail switch is `FAIL_ON_OPEN_SIDEDOOR` in `dispatch_sidedoor_audit.py`. It is **OFF in this PR** (bucket (b) reports loudly but exits 0). **Deel 2 (route `plan_gate_panel.py` through the door) flips it ON in the same PR** that closes the open side door, so main never goes red between the two. A green watcher while `plan_gate_panel.py` is still under `OPEN_SIDE_DOORS` is a dated choice, not a property of the gate.

### 5.2 Hard predecessors (ADR-096 B2)

The door reads the active `hard` dependencies of the fire's deliverable (the dispatch id without its `-rN`, `-b` or `-c-rN` suffix) and refuses the fire while one is unsatisfied: `deliverable_predecessor_unmerged`, `predecessor_retired` (withdrawn, cancelled, superseded or retired) or `predecessor_unknown` (a ledger or DB it cannot read, an unknown status or output kind). Satisfied is only a `pr_merged` receipt in `state/t0_receipts.ndjson` with `conclusion` merged, the project's `project_id`, `branch` `dispatch/P` and `dispatch_id` P or a round of P; a `doc`/`post` predecessor is satisfied only by a T0 `accept` in `t0_decision_log.jsonl`. A `soft` dependency is printed only. `VNX_DELIVERABLE_PREDECESSOR_MODE` (`refuse` default, `warn`, `off`) is a project key; an unknown stored value reads as `refuse`. `--override-predecessor "<reason>"` fires this one candidate; an empty reason is refused. Every refuse, warn and override on a real fire is a line in `state/deliverable_predecessor.ndjson`, key `(project_id, ts, dispatch_id, seq)`; `--dry-run` prints the verdict and writes nothing. Code: `scripts/lib/deliverable_predecessor_gate.py`, `dispatch_cli._check_predecessor_verdict`.

**Blast radius (ADR-096 B4b).** A writing fire's write paths (an existing directory keeps its trailing `/`) are compared through `blast_radius.check` with the `live` and `starting` dispatches in `live_work` and the open PRs' changed files; the candidate's own work is left out — its `pr_id`, its `work_ref` branch (`origin/x` read as `x`) and the `dispatch/<round-base>` branch of its dispatch id — and a declared predecessor only when the predecessor gate itself guarantees it under `refuse` (a hard edge and no `--override-predecessor`); under `warn`/`off`, with an override reason or on a soft edge its open work still counts. A shared file, or a directory holding the other's path, is `blast_radius_overlap`; an incomplete or invalid candidate scope, `unmeasured` live work, unreadable PR files, a gh error or a PR list at its limit of 200 (`open_prs_truncated`) is `blast_radius_unknown`, local to this candidate. `VNX_BLAST_RADIUS_MODE` (`warn` default, `refuse`, `off`) is read through `config_runtime`; an unknown stored value reads as `refuse`. `--override-overlap "<reason>"` fires this one candidate; an empty reason is refused. Every hit on a real fire is a line in `state/blast_radius.ndjson`, key `(project_id, ts, dispatch_id, seq)`; `--dry-run` writes nothing. On a real fire the check and the claim run in one serialised section (ADR-096 §15) — `blast_radius_gate.section` holds an exclusive `flock` on `state/blast_radius.lock` from the check through the claim, so a second fire in the same second blocks there and then sees the first as `starting` instead of reading "clear"; a `--dry-run` takes no lock. The open-PR read inside that section runs under one total deadline, `VNX_BLAST_RADIUS_READ_DEADLINE_S` (default 45 s, read through `config_runtime`; a value that is not a positive int reads as 45): each gh call gets what is left (1-30 s), a PR not read in time is `read_deadline` and unknown for this candidate only, a cached PR is still served, and a deadline passed before the list is an unavailable source, never a fleet stop. Code: `scripts/lib/blast_radius_gate.py`, `dispatch_cli._blast_radius_candidate`, `dispatch_cli._check_blast_radius_verdict`.

## 6. Concurrency — the subscription session cap (serialize, N-slot)

Every `claude` dispatch runs on `claude_headless` (`resolve_claude_lane` in `scripts/lib/dispatch_plan.py` returns it unconditionally) and holds one account-level serialization slot. The session cap is a property of the subscription, so it applies to headless runs exactly as it did to the tmux lane that was removed on 2026-09-18 (`docs/operations/TMUX_SPAWN_LANE.md`). Claude runs on **subscription** sessions, which have a concurrent-session cap **shared with every other Claude agent on the account** (production agents, other terminals). Exceeding it = the dispatch immediate-exits in ~0.1s (`rc=1`), NOT a code error.

- **Default: serialize claude dispatches — N-slot, N=10 (operator directive 2026-08-21, dispatch-20260821-t0-tmux-concurrency-10; raised from N=5, operator directive 2026-08-11, dispatch-20260811c-b).** Provider lanes (codex/kimi/glm/deepseek) do NOT use the Claude subscription and stay parallel. The N=5 default itself was raised from the historical N=1 default once #1451 gave every tmux dispatch its own named paste buffer — concurrent dispatches used to cross each other's instructions through tmux's single shared paste buffer (measured 15/20 crossings at 4 simultaneous dispatches; 0/20 after #1451). Raising concurrency further is only sound on a fabric that carries that fix.
- **Enforced** for door-routed dispatches by `serialize_lane()` (`scripts/lib/dispatch_serialization.py`, PR-6 + the concurrency-config follow-up, #1017), an account-level N-slot `flock` gated on `plan.serialization_class` of the claude class (the class id and lock-file names still carry a name from the lane that was removed on 2026-09-18). Direct lane callers (e.g. the benchmark) bypass the door and MUST self-serialize: benchmark flag `--claude-serial`; policy `routing_policy.yaml: claude_serial_under_load`.
- **`VNX_TMUX_MAX_CONCURRENT` (N-slot semaphore, #1017; registry-backed since dispatch-20260821-t0-tmux-concurrency-10, `config_registry.py`)** — overrides the default. `serialize_lane` acquires the first free slot among `N` independent `flock`s on `<lock_dir>/<class>-slot-{0..N-1}.lock` (`dispatch_serialization.py:69-81,188-256`). Missing, `0`, negative, or unparseable values clamp to `10` (the subscription-safe default) — only a valid positive integer overrides it with a different concurrency level. Precedence (read through `config_runtime`, ADR-087): `VNX_OVERRIDE_TMUX_MAX_CONCURRENT` wins; then the stored `project_config` row (the same surface an operator's dashboard flips); then the exported env var; then the `10` default. A stored row beats an exported env value. Raising it is an explicit, informed operator choice, not a default the code creeps towards: raising it further trades serialization safety for throughput against the account's real session cap. The lock dir is account-level (`~/.vnx-data/locks`, no setting), shared across every project on the account by design — a per-project lock dir would give 10 slots per project instead of 10 across the account and multiply past the real session cap.
- **`--force-release-lock [<class>]` now releases every held slot for that class** (glob `<lock_dir>/<class>-slot-*.lock`, default class is the claude class) — not a single lock file. Each matching slot is inspected independently: a dead holder is released silently, a live holder gets a loud double-run warning before its lock file is removed (the flock on the unlinked inode stays held by the original process; a fresh acquire on the new inode can then run genuinely in parallel with it). Only force-release a live holder that is hung and not progressing.
- **Holder metadata is cleared on release (#1249).** `serialize_lane` writes holder metadata (pid/dispatch_id/timestamp) into the slot's lock file at acquire time; until #1249 it never cleared that metadata on release, so a freed slot's lock file still showed the prior holder and both `force_release` and any diagnostic reader saw it as OCCUPIED. It is now truncated on every release path, including the exception path, so a genuinely free slot reads as free.
- **Diagnostic:** a Claude cell that DNFs at ~0.1s with `rc=1` = session-cap/rate-limit (capacity), not a bug. A Claude cell with `cost=$0.0000` confirms the subscription lane (headless bills the subscription — see the headless note in §7/§8). Remedy: wait for the usage-window reset, free a session, or (deliberately) raise `VNX_TMUX_MAX_CONCURRENT`; re-run with `--retry-from`.

## 7. Common dispatch failure modes (scan before any multi-lane / parallel dispatch)

These recur — observed, not hypothetical. A dispatch that "did nothing" or "billed wrong" is almost always one of these.

| Symptom | Root cause | Guardrail |
|---|---|---|
| Parallel claude: ~0.1s exits | subscription session-cap under concurrent claude load | Serialize claude dispatches (§6). |
| The whole Bash dispatch command is blocked by the PreToolUse hook | the spawn-guard greps T0's own Bash tool-call text for a raw spawn attempt; an inline `--instruction`/heredoc containing literal `claude -p`/`--print`, `kimi --print`/`-p`, `codex exec`, or `--dangerously-skip-permissions` trips it | Write the instruction to a file and pass `--instruction "$(cat /abs/path.md)"` — the hook sees the literal `$(cat …)` (no spawn token); the shell expands at run time. Keep the inline command free of those tokens. Note: the governed spawn injects its own permission posture (scoped `--mcp-config ... --strict-mcp-config` by default since 14-08; `--dangerously-skip-permissions` only when the operator opts back in via `VNX_WORKER_BLANKET_SKIP=1`) — that internal use is not what the hook is guarding against; it blocks the *literal token appearing in T0's own Bash command*, i.e. a raw/manual spawn attempt. |
| Worker dirties the shared checkout / parallel cells collide | lane ran in the shared checkout; provider lanes isolate by default, and (pre-PR-7) creation could silently fall back to shared | Provider/parallel work: verify a worktree was created (PR-7 makes this fail-loud). Never two writers in one checkout. |
| Claude silently bills API instead of subscription | a direct API key/base-url override bypassing the lane, or stale `HEADLESS_FORCED_MODELS` | The headless lane (opened 2026-08-11, `claude-headless` constraint) bills the subscription, not API credits — `cost=$0.0000` confirms it; nonzero means something bypassed it (e.g. `ANTHROPIC_API_KEY`/`ANTHROPIC_BASE_URL` set in the environment). |
| Provider dispatch rejected / wrong endpoint | wrong provider string | Use §8. `litellm:zai` is CORRECT for GLM (resolves to OpenRouter, satisfies `zai-via-openrouter-only`). `provider=kimi` is refused at the door with `lane_unsandboxed` (ADR-100 decision 5). |
| Worker can't find named files → no change → unscorable | seed/target paths not materialized at the worker's CWD | Pass `--dispatch-paths` for the touched paths; make the instruction's paths match the worker's CWD. Benchmark cells materialize the seed at the worktree root. |
| A fallback picks a seat or lane that cannot answer (quota spent, key refused) although its CLI or package is present | `is_available()` measured presence, not reachability (OI-1454) | Availability is presence AND not recorded unreachable. `scripts/lib/provider_reachability.py` keeps one record per provider in `<state_dir>/provider_reachability/<provider>.json`, written by real outcomes (gate results, provider-lane dispatches, codex/litellm adapter calls; classifier providers only read it) and expiring on its own (an unreachable record lives one quota cooldown, a reachable one 15 minutes). The review-gate takeover walk and `lane_available` skip a provider recorded unreachable and name the reason. `unmeasured` is never read as `reachable`. There is no probe: a probe run with the caller's environment does not carry the lane's credential (OI-1507). An operator who fixed the cause clears a record early by deleting its file. |
| Parallel review or panel seats: a seat books `unavailable` with `final answer unavailable: <id>.ndjson holds no result event`, while its report holds a full review | until 2026-10-16 every harness seat wrote the one live stream `events/plan-gate.ndjson`, so a second seat's boundary and teardown archived, cleared and replaced the first seat's stream (OI-2115, #2075/#2076) | Fixed: `plan-gate` is a per-run terminal (`event_store.PER_RUN_TERMINALS`). Each run writes `events/plan-gate/<dispatch_id>.ndjson` and its teardown moves only that stream into `events/archive/plan-gate/<dispatch_id>.ndjson`. Seats may run in parallel; see `docs/operations/EVENT_STREAMS.md`. On a fabric version before this fix, run seats one after another. |
| Lane reports `done` but worktree dirty / no push | lane auto-commit ran before a post-commit edit, OR long worker hit the receipt deadline | Verify the branch was pushed (`worktree_state: pushed`); recover by committing+pushing the verified worktree output (advance on verified evidence, never a fabricated receipt). |

## 8. Provider-string routing cheat-sheet

| Model(s) | Lane / provider string | Constraint |
|---|---|---|
| sonnet / opus (claude) | `claude_headless` (the only claude lane, envelope `claude -p`) | Subscription. T0 is pinned to Opus (`t0-opus-only`). **T1/T2/T3 build workers default to sonnet** (`workers-kimi-pinned`, `pin_semantics: default`; operator decision 2026-09-23, confirmed 2026-09-26: sonnet is the standing default while there is usage). The id keeps its old name because `_load_model_pins_from_yaml()` (`scripts/lib/dispatch_cli.py`) keys on that exact string. `default` is advisory: a spec that names its own model or provider wins, so `kimi-k3` stays an explicit per-dispatch choice (see the kimi row below). A build-worker dispatch with `provider=claude` and no explicit model resolves through `_load_model_pins_from_yaml()` and the D4 model-tier step (`scripts/lib/dispatch_plan.py`) to `sonnet` and needs no override. `VNX_OVERRIDE_WORKERS_KIMI_PINNED=1` only downgrades the `workers-kimi-pinned` warning's log severity; it does not change routing. Headless `claude -p` has been the default claude lane since A2 (2026-08-26, #1693, main `282de69b`) and is the only one since 2026-09-18 — every `provider=claude` spec resolves to `claude_headless` via `dispatch_plan.resolve_claude_lane()`; the earlier 2026-08-11 operator directive only unblocked the lane (`claude-headless` constraint downgraded to warn, `lane_safety.headless_block.enabled: false`), A2 is what made it the default resolution. `VNX_OVERRIDE_CLAUDE_HEADLESS=1` re-lifts the headless block if it's ever re-enabled — a separate, older override, not the default toggle. The lane runs on the subscription, not API credits. Both governance gaps the old tmux default was hedging against are closed on headless: `isolation=worktree` is honored (`run_envelope_headless_plan()` creates the dispatch worktree via `create_dispatch_worktree()`, passes `cwd=wt_path` to the adapter, and hard-aborts rather than falling back to the main checkout on creation failure — PR #1416, main `9f32ae84`, 2026-08-08), the fail-closed report gate binds on envelope lanes before the receipt is emitted (PR #1420, main `c28b7ac4`, 2026-08-09), and the door stopped silently no-op'ing an isolation guarantee it couldn't verify (PR #1478, 2026-08-12). Measured on main 2026-08-21: `pytest -k HeadlessIsolationGuard` → 7 passed, `pytest tests/test_headless_worktree_isolation.py` → 6 passed. Serialize under load (§6, N-slot via `VNX_TMUX_MAX_CONCURRENT`, default 10 — the headless lane holds the claude serialization class, OI-1417). |
| codex (gpt-5.x) | `provider_dispatch.py --provider codex` | Has tools. Retry once on lane-launch DNF (`codex_retry_once`). |
| kimi (k2.x / k3) | none: refused at the door | **Refused as a builder (ADR-100 decision 5, 2026-12-02).** `compile_plan` rejects `provider=kimi` with reason `lane_unsandboxed` before any lane or spawn is chosen: kimi runs with `--yolo` and has no path scope and no sandbox (`scripts/lib/permission_harness_map.py`, `_KIMI`). `kimi_gate` is refused the same way as a reviewer seat: `provider_switch.decide("kimi_gate")` returns `lane_unsandboxed`, and the seat walk and `gate_runner` book it like `provider_switched_off` (`not_executable`, a takeover hop, or a `chain_exhausted` record), never as a pass; no switch state turns it back on. Use sonnet (or another sandboxed builder). |
| GLM-5.2 / 5.3 / 5.3-flash | `provider_dispatch.py --provider litellm:zai` | Resolves to `openrouter/z-ai/<model>` + `OPENROUTER_API_KEY` → satisfies `zai-via-openrouter-only`. The default single-entry door normalizes this to the `glm-harness` lane (`glm-via-harness-only`). Allowlist lives in `provider_constraints.yaml` (`deprecated-glm-models`); GLM-5.2 is the default, GLM-4.5/4.6/5/5.1 rejected. |
| DeepSeek (tools) | `provider_dispatch.py --provider deepseek-harness` | Anthropic-compat via harness, own `DEEPSEEK_API_KEY` + hardening. NOT on the prod OAuth subscription (`deepseek-harness-subscription-blocked`). |
| DeepSeek (bare) | `provider_dispatch.py --provider litellm:deepseek` | Chat-only, NO tools. Baseline only. |
| local gemma | `provider_dispatch.py --provider local-gemma` | Free, local; mechanical / cutoff-resilient checks. |

The operator can turn any of the non-claude, non-codex providers above on and off per family, globally or per project, with `vnx providers`. A switched-off provider is refused at the door (`REJECT [provider-disabled]`) and at every launch function; see `docs/core/PROVIDER_SWITCH.md`.

**What a `claude_headless` builder loads.** `ClaudeSubprocessAdapter.run` starts `claude -p` with `--setting-sources project,local`: the project level (`<worktree>/.claude/settings.json` with the scope, spawn-block and `Stop` report hooks) and the local level load, the operator's user-level `CLAUDE.md`, rules, skills, plugins and hooks do not (about 39,000 tokens of start context per build, measured 2026-11-13). One user setting is carried explicitly from `$CLAUDE_CONFIG_DIR/settings.json` (else `~/.claude/settings.json`): `cleanupPeriodDays` as `--settings`, so the shared transcript store is not purged at the 30-day default. `effortLevel` is not carried: models from Opus 5.5 on ignore that user key and start at their own default, and `--effort` would raise the builder above it (OI-2799). A worktree lives under `$HOME`, so the CLI's walk-up still reads `~/.claude/CLAUDE.md` and `~/.claude/rules/*.md` as project memory whatever `--setting-sources` says (claude-code#87590); the same `--settings` JSON therefore carries `claudeMdExcludes` with `<dir>/CLAUDE.md` and `<dir>/rules/**` for `~/.claude` and the config dir in use, each also in its resolved form (OI-2797). The key is `VNX_BUILDER_SETTING_SOURCES` (default `project,local`); `user,project,local` restores the old argv with no flag, and an unreadable user settings file does the same. Review seats (`claude_gate_lane.py`), the harness lanes, `provider_dispatch.py`, `subprocess_dispatch.py` and every T0 or interactive session are unchanged.

**Report contract (applies to every lane in this table).** A dispatch is invisible to governance without a receipt, and there is no receipt without a report. Every lane worker must write a unified report carrying the four mandatory headings: `## Summary` (≥50 chars), `## Changes`, `## Verification`, `## Open Items`, plus its `Dispatch-ID` and a real `Model`/`Provider` identity pair. Full contract in §9 and `scripts/lib/report_body_contract.py`.

The fail-closed model check makes this stricter than the four headings: a dispatch-lane report without a real `Model` value is REFUSED at receipt-write time (`scripts/lib/append_receipt_internals/validation.py::_validate_model_present`), even when the report otherwise passes the contract. A report that "looks complete" can still never land a receipt.

Whether a provider emits the four headings on its own, or needs them named in the instruction, was measured against the most recent unified reports in `$VNX_DATA_DIR/unified_reports/` (1500 most-recent, not assumed):

| Provider (lane) | Delivers the 4 headings natively? | Measured (reports with all four) |
|---|---|---|
| claude (subscription; measured over tmux + headless reports) | Yes | 262/262 |
| codex | No (needs an instruction-foot) | 24/260 |
| deepseek-harness | No (needs an instruction-foot) | 69/231 |
| glm-harness | No (needs an instruction-foot) | 10/168 |
| kimi | No (needs an instruction-foot) | 7/139 |

**How the headings reach the worker (OI-1850).** The door appends the directive on every lane. `skill_context._inject_skill_context` closes each worker prompt with `report_body_contract.with_directive`, which is built from the same `_REQUIRED_SECTIONS` the validator reads, and adds the identity block (`**Dispatch-ID**`, `**Model**`, `**Provider**`). Nobody appends the headings by hand any more. The fabric prompt (`prompts/base_worker.md`) names no heading list of its own and points at the directive. `dispatch_prepare.prepare` opts the seam out and places the directive itself as the last block; `with_directive` is idempotent, so a prompt never carries it twice. Gate reviewers (`gate_runner` prompts, built with `PromptAssembler.assemble`) answer with a verdict and get no directive.

Until OI-1850 only `dispatch_prepare.prepare` added it. The headless lane, the provider lanes and the terminal-pinned subprocess lane on its default flag never did, and the fabric prompt asked for "What changed" and "Known limitations" instead: 175 `contract_invalid` receipts in mission-control, probe D-86244666. A role file (`prompts/roles/<role>.md` or a project `agents/<role>/CLAUDE.md`) that lists other report headings makes the door log a warning with the path and the differing headings. It does not block: the directive stands after the role text and wins.

The table above is the OI-1180 measurement of what each provider emits without the directive. A deepseek worker does not emit the four headings on its own, and without them there is no receipt.

## 9. Manager-block contract

A dispatch is delivered exactly once: `vnx dispatch <id>` fires the staged spec bundle through the
door and the lane hands it to the worker. A staged dispatch is never ALSO written out as a manager
block — that is the duplicate delivery the promote-vs-manager-block rule forbids. Manager blocks are
only for work outside the staged system: ad-hoc follow-up instructions, new issues or decisions no
dispatch covers, and a re-dispatch after rejection with changed instructions. The staging-`.md`
promote flow that used to sit in front of this rule is retired (T-A10,
`terminal-binding-afbouwen`): `pending/<id>/dispatch-spec.json` is the only queue and
`vnx dispatch <id>` is the only command that fires it.

Every dispatch: `[[TARGET:A|B|C]]` … `[[DONE]]`, headers `Role/Track/Terminal/PR-ID/Priority/Cognition/Dispatch-ID/Parent-Dispatch/Reason`, `Workflow` + `Context`, explicit success criteria. A headless-gate dispatch must name the expected report path + receipt/result linkage. Report contract (every worker): `## Summary` (≥50 chars) / `## Changes` / `## Verification` / `## Open Items`, with the `Dispatch-ID`. Validate roles: `python3 scripts/validate_skill.py --list`.

## 10. Operational runbooks (not inlined — see scripts)

Startup reconciliation, post-crash lease recovery, orphaned-dispatch handling, OI lifecycle, and PR-queue ops are operational recipes, not always-loaded skill content. Use: `vnx queue-status`, `vnx deliverable`, `.claude/skills/t0-orchestrator/scripts/dispatch_guard.sh`, the provider registry under `scripts/lib/providers/` (`wave7_models.yaml` + `routing_policy.yaml`), `scripts/runtime_core_cli.py`, `bin/vnx pool {status,scale,config,reap}` (Wave 6 elastic pool, ADR-018).

## 11. 1.0 transition-flag sunset list

The single-entry-door rollout ships behind transition flags. They are retired in a post-1.0 release (target 1.0.1), after the door has run stably as the default, so it becomes the one and only path (no dual-path branches left to drift). At 1.0.0 the flags below are still live — the `REMOVE` disposition is the plan, not a done deal. Disposition per flag:

| Flag | Disposition at 1.0 |
|---|---|
| `VNX_SINGLE_ENTRY_DISPATCH` | REMOVE — the door becomes the only path; the flag becomes a no-op, then deleted |
| `VNX_DISPATCH_LEGACY` | REMOVE — the legacy lane is deleted after one stable release on the door |
| `VNX_AUTO_ROUTE` | REMOVE — legacy-only smart-route; the door's compile_plan owns routing. `dispatch-agent.sh`'s `--auto-route` path is inert under the door and is removed with it |
| `VNX_USE_CENTRAL_DB` | CUTOVER VERIFIED 2026-07-10 — every consumer resolves state to central; the dual-write mirror is a proven no-op (`primary == central`). `vnx fabric-audit` GREEN. Flag + `dual_writer.py` scaffolding retained as the Phase-6-P6 rollback net; delete after Phase-0 burn-in |
| `VNX_OVERRIDE_CLAUDE_HEADLESS` | KEEP — a real account-safety override, not transition scaffolding |
| `VNX_OVERRIDE_WORKER_PUSH_MAIN` | KEEP — a real governance override |
| `VNX_OVERRIDE_GLM_VIA_HARNESS_ONLY` | KEEP — the benchmark baseline escape for `glm-via-harness-only` |
| `VNX_OVERRIDE_PHANTOM_GUARD` | KEEP — operator escape for a legitimate no-op delivery |

KEEP = a genuine safety/operator override. REMOVE = transition scaffolding that only existed to make the flip reversible. The default-flip itself (`dispatch_flags._DEFAULT_ENABLED`) is the operator-gated cutover; the REMOVE flags are deleted only after it has run stably.

## 12. Autonomous dispatch — the staging flow

Proven end-to-end sequence for a T0 that has no role file loaded (no `.claude/terminals/T0/CLAUDE.md` context) to stage and fire one governed dispatch by hand.

1. **Create/confirm a track** — `python3 scripts/planning_cli.py objective add <track-id> "<title>" "<goal>" --horizon now --plan-scope architecture|light` (the flag is required; `architecture` seeds the plan-gate, `light` does not). A brand-new `architecture` track is born plan-gated/blocked; that does **not** block dispatch — the door's track-link check (`_check_track_link_verdict`, `scripts/lib/dispatch_cli.py:368-431`) only rejects a `track_id` that is nonexistent, already `done`, or (when `VNX_REQUIRE_DISPATCH_TRACK=1`, default OFF) absent without a `no-track:<reason>` tag escape. An absent `track_id` under the default config is advisory-only (warn).
2. **Stage a spec bundle into the CENTRAL pending dir** — either call `dispatch_bridge.stage_spec_bundle(instruction_text=..., dispatch_id=..., role=..., target_slot=..., provider=..., model=..., gate=..., dispatch_paths=..., tags=..., track_id=<track-id-or-None>, data_dir=~/.vnx-data/<project>)` from Python, or (OI-1639) use the stage-only CLI so an operator never has to drop into a Python shell to stage: `python3 scripts/lib/dispatch_bridge.py stage --instruction <instruction-file> --dispatch-id <id> --role <role> --slot T0|T1|T2|T3 [--provider claude] [--model sonnet] [--task-class implementation] [--deadline 7200] [--tag ...] [--track <track-id>] [--data-dir <path>]` (also wired as `vnx dispatch stage ...` in `scripts/commands/dispatch.sh`). It prints the resulting `dispatch-spec.json` path and **never fires** — unlike `dispatch_bridge.bridge_dispatch`/the legacy `dispatch_bridge.py` CLI (no `stage` first token), which stage AND immediately drive the bundle through `run_dispatch`. Either path resolves the data root via the same helper the door uses (`dispatch_cli._resolve_data_dir`) and writes `<data_dir>/dispatches/pending/<dispatch_id>/{instruction.md,dispatch-spec.json}` (`scripts/lib/dispatch_bridge.py:102-198`). Staging into a repo-local pending dir instead of the central one means `vnx dispatch <id>` won't find the bundle at bundle-existence check time (`_d_is_staged_form`, `scripts/commands/dispatch.sh:126-159`) and is classified as a raw form, which under the door default is refused outright (ADR-025, implemented 2026-09-27) — always stage central. **`gate` is validated (#1249)** against `REGISTERED_GATE_NAMES` (`scripts/lib/dispatch_spec.py`: the closed `Gate` enum plus `GATES_OUTSIDE_ENUM`, which has been empty since OI-1984 when `deepseek_gate` joined the enum) — an unrecognized value fails loud instead of silently staging a dispatch that never runs a gate. That one set is what the staging bridge, the door's `validate()` Rule 16, the takeover-chain parser and the review-stack router (`smart_router._primary_review_gate`) all read; `tests/test_gate_name_registry.py` pins it against `gate_recorder.GATE_PROVIDERS`, the gates that can actually run. The FEATURE_PLAN.md phase labels `planning`/`implementation` (§1's example) are not gate names; they normalize to the same "no gate assigned" sentinel an absent `gate` already gets, they are not registered gates. **`dispatch_paths` (B10)** come from the caller when it passes a non-empty tuple, else from the deliverable row's `metadata_json.dispatch_paths` for EXACTLY that dispatch and project (read-only `mode=ro`; only a `"deliverable": true` row counts, and a round/part id never inherits the base deliverable's paths); the staged spec records which in `dispatch_paths_source` (`caller` / `deliverable_metadata` / `none`), and a missing, unreadable or malformed row stages no paths and never fails staging.
3. **Dry-run the door** — `bin/vnx dispatch <dispatch-id> --dry-run`. A bare dispatch-id with an existing bundle at `pending/<id>/dispatch-spec.json` routes to the door, not the legacy lane; `--dry-run` prints the compiled plan + permit fingerprint (lane/model/billing/route_reason) and spawns nothing. **`--track <track-id>` (OI-1639)** stamps `spec.track_id` at fire time — for a bundle staged without one, or to override one — before `validate()`/the TL-D1 check runs, so a nonexistent/done track still rejects loud exactly as it would if the staged spec itself had carried it; the dry-run print shows the resolved `track_id` line so a fire-time stamp is visible before it commits to anything. Any door flag the `dispatch.sh` wrapper does not itself enumerate (`--track`, `--refire`, `--reopen-lane`, `--reopen-reason`, `--override-stop-conditions`) is forwarded to `dispatch_cli.py` verbatim (OI-1639) — the wrapper is not a second flag list the door can drift out of sync with.
4. **Fire** — `bin/vnx dispatch <dispatch-id>`. The single-entry door selects the lane per §5/§8: claude/Opus/Sonnet → headless lane; glm/deepseek → `provider_dispatch.py`; kimi → refused (`lane_unsandboxed`, ADR-100 decision 5).
5. **After merge (usually automatic)** — `stage_spec_bundle` accepts an optional `track_id` (OI-1632), carried onto the staged spec and, at the door, persisted onto the SAME `dispatches.track` column registration already writes (never a second column). When a bridge-staged dispatch declared a `track_id`, the TL-D2 auto-propagation that upserts `tracks.pr_ref` from `dispatch.track` on merge (`reconcile_commit_provenance`, #1034) fires normally. `python3 scripts/planning_cli.py objective link-pr <track-id> <pr-number>` remains the manual fallback for a dispatch staged WITHOUT a `track_id` (advisory-only by default; `VNX_REQUIRE_DISPATCH_TRACK` stays off).

**Promotion by a T0 needs an operator-signed plan-gate pass (ADR-056, OI-2849).** `vnx deliverable promote` lets a T0 promote only on a track with `autonomous_promotion_eligible` whose grant reads `verified`; a plan-gate run writes an unsigned pass (`present_unsigned`), so the T0 can never sign its own grant. The operator signs it once per pass from their own shell: `vnx horizon plan-gate sign <track> --key <private key> --identity <identity>` (exit 2 not the operator, 3 no pass, 4 not verified, nothing written). The trust anchor is the operator's and never committed: one line `<identity> namespaces="vnx-attestation" <public key>` in `<project>/.vnx-attest/allowed_signers` (gitignored; the namespace `attestation.py` signs and verifies with). The signer files are the only source (`delegation_mandate.resolve_allowed_signers_for_runtime`: `.vnx-attest/allowed_signers` at the base branch, else `.vnx-attest/allowed_signers` or `.vnx/allowed_signers` in the working tree); there is no environment override. A newer plan-gate run is a newer unsigned pass and drops the grant back to `present_unsigned` until the operator signs again.

**Standing promote mandate (`VNX_T0_PROMOTION_MANDATE`, B-20261120-4f5d8549).** A per-project key decides which rule above applies to a T0 promote: `off` (the default) keeps the per-track `autonomous_promotion_eligible` opt-in plus a `verified` grant; `signed` drops the opt-in but still needs `verified`; `plan_gate_cleared` drops the opt-in and accepts a `verified` or `present_unsigned` grant for the exact project once the track's `OI-PLAN-<track>` blocker is resolved (`signature_invalid`, `absent` and an open or unreadable plan gate refuse). Only the T0 class benefits; every other agent class is refused under every value, the operator promotes as before, and learning and dreaming outcomes are never promoted by an agent. The value is read from the approved `project_config` row only (no env var, no `VNX_OVERRIDE_*`, no global file), so a T0 cannot grant itself the mandate; an unreadable or unknown value refuses. An allowed promote records `mandate` beside `grant` in the `deliverable_promoted` event. By operator decision vnx-dev runs `plan_gate_cleared`; every other project stays on `off`.

**Writing style for docs dispatches (`VNX_DOC_STYLE_FILE`).** A builder no longer loads the operator's user-level writing rules (see §8, `VNX_BUILDER_SETTING_SOURCES`), so a docs dispatch gets them from staging: when the key names a Markdown file (absolute or `~`-relative; default empty = off), `stage_spec_bundle` appends it to `instruction.md` under `## Writing style (VNX_DOC_STYLE_FILE)` and records `doc_style_file: {path, sha256}` on the spec. A docs dispatch is task class `04_documentation` or `06_design`, or one whose paths outside `changelog.d/` are all `docs/**` or `*.md` (`dispatch_bridge.is_docs_dispatch`); a code dispatch is left byte for byte as it was. A set key whose file is missing, unreadable, not a file or empty refuses staging of a docs dispatch with a `ValueError` and writes nothing.

## 13. Open outcomes — T0 cycle step 0 (fabric-state-herstel D4b)

Receipts are not pushed into the T0 pane by default, and there is no read cursor. **Step 0 of every T0 cycle is the list of open outcomes:**

```bash
python3 scripts/receipt_query.py open-outcomes --state-dir <state-dir> --json
```

- An open outcome is a dispatch of this project without an outcome a T0 decided on. A dispatch is only finished with an outcome, accept or reject (operator decision 29-09-2026): without a decision it stays on the list, never in a silent end state. Four kinds (`kind`, counted in `by_kind`):
  - `receipt_outcome`: its outcome in the ledger (`receipt_outcome`, one per dispatch) is `reject`, `investigate` or `unknown` (only evidence, no outcome line of its own).
  - `active_dispatch` (D4b2): the dispatch has a file in a live bucket and the drain leaves it standing: no receipt past the drain threshold (1h) or no timestamp (`no_receipt`), a receipt without an outcome of its own (`no_outcome`), or a receipt outcome other than accept. A live bucket is `dispatches/active/` and `dispatches/rejected/<reason>/` (below). The active form is an `<id>/` directory (id and timestamp from its `manifest.json`) or the `<id>.md` a failed headless delivery leaves in `active/` — the id is the file stem, the one the daemon delivers and its receipts carry, the timestamp is the file's mtime. A `.md` without a `[[TARGET:...]]` marker (a README, a note) is no dispatch at all: it is not an open point and is only counted in the section's `ignored` count. `open_outcomes.active_destination` is the one rule for the drain and this list. `t0_index.json` carries the same list as `open_outcomes` (at most 10 items, the rest as `more`), built by the same reader (`scripts/lib/open_outcomes.py`).
  - **A failed worker exit does not end the dispatch.** `cleanup_worker_exit.py` (the single post-exit cleanup for both lanes) moves a non-success exit's dispatch file out of `active/` on its own — `failure`/`timeout`/`killed`/`stuck` → `dispatches/rejected/<reason>/` — with no T0 decision behind it, so `rejected/` is storage, never an ending: `open_outcomes.scan_rejected` reads it with the same predicate as `active/`, and the dispatch stays listed as an open point until a T0 records accept or reject for it, receipt or no receipt. A file in `rejected/` with neither a receipt nor a decision is an open point at once (`no_receipt`) — the worker already exited, so the "may still be running" 1h grace does not apply. The reason subdirectory is kept for the storage it gives; a T0 decision closes the open point in the list without moving the file out of `rejected/`. A dispatch id is one item whatever mix of ledger, `active/` and `rejected/` entries it has (`active/` wins over `rejected/`, the ledger wins over both).
  - `abandoned_dispatch` (lv-04): a bundle in `dispatches/abandoned/`, where `dispatch_cleanup.py` moves a `stale-no-receipt` bundle (no receipt, at least 7 days old). The bucket is storage, not an outcome: every bundle there that no outcome decision of this project closes is an open point (`outcome: no_decision`), and a bundle that cannot be read is listed too. A decision (`receipt_query.py decide <id> accept|reject`) closes it; the same id is listed once if it also shows up under another kind.
  - `gate_retry_cap` (R10): a review-gate obligation of this project that the obligation runner parked at the retry cap (§2, "One run per PR head"): its gate ran twice on the PR head without a verdict it can book (`outcome: retry_cap`; `gate`, `pr_number` and `head_sha` on the item, the reason names both ways on). Read from `review_gates/obligations/` in the project's own state dir. It is a point about the gate, not about the dispatch's outcome: it is listed beside a dispatch item of the same id, and `decide` does not close it. It leaves the list when the obligation leaves the cap: the runner reviewed a new head, or an operator ran `--force-rerun --reason`.
- The `receipt_outcome` kind lists only dispatches with a receipt since `OPEN_OUTCOMES_EPOCH` (the per-dispatch reader's epoch, 2026-09-29). The backlog before it stays in the ledger, reachable via `by-dispatch`/`by-pr`/`since`. The `active_dispatch` kind has no epoch: `active/`, `rejected/` and `abandoned/` are the live buckets.
- **The list shows the reading stored at write time.** An item's `outcome` is the decision the ledger holds for it: the reader of the day computed it when the receipt was written, and the ledger is append-only, so a later reader never changes it. `receipt_query.py open-outcomes --state-dir <state-dir> --recount` adds, for each `receipt_outcome` item, a fresh reading: it opens the report again with the reader on this checkout and gives the decision that reading would produce, read-only (no ledger line, no decision, no state file). Output and fields: `docs/core/11_RECEIPT_FORMAT.md`, section "Fresh reading: `open-outcomes --recount`". Use it before naming a cause for an item whose stored outcome looks stale, and still decide with `decide`: `--recount` closes nothing.
- Reading consumes nothing. Two T0 sessions see the same open outcomes; the byte cursor (`receipt_pull_cursor.json`, `receipt_query.py pull`) that let the first reader take a receipt away from every other one is removed.
- **Deciding** removes a dispatch from the list:

  ```bash
  python3 scripts/receipt_query.py decide <dispatch_id> accept|reject --reason "<why>" --state-dir <state-dir>
  ```

  This appends one line (`decision_type: outcome_decision`, `dispatch_id`, `project_id`, `decision`, `timestamp`) to `t0_decision_log.jsonl` in the same state dir, through `t0_decision_log.write_decision` (append under an exclusive `flock`; the only writer, never a read-modify-write). A second decision about the same dispatch is allowed: the last in file order counts. A decision of another project never closes this project's open outcome (ADR-007). The project id comes from `--project-id`, else the state dir, else `VNX_PROJECT_ID`; without one the command refuses.
- `check_active_drain.py` reads the same decisions: a dispatch in `dispatches/active/` with a decision moves in the next drain run, `accept` to `completed/`, `reject` to `dead_letter/`, whatever its receipts say. Without a decision only a receipt outcome `accept` moves it (to `completed/`). **A T0 `reject` is the only way into `dead_letter/`**: a failure, an `investigate`, a receipt without an outcome, and no receipt past the threshold all stay in `active/` as an open point (D4b2; the age rule no longer dead-letters). `active_dispatch_janitor.py` and `dispatch_cleanup.py` (OI-1907) use the same predicate (`open_outcomes.dispatch_receipts`) and send only an accept to `completed/`, filtered on the store's `project_id` (ADR-007).
- Two writers still dead-letter without a T0 decision, both on a measured end of the process and both after a failed receipt, so the dispatch stays an open `reject` on this list until a T0 decides: `crash_recovery_sweep.py` (orchestrator PID dead, a real crash) and the subprocess lane's final failure after its retry budget (`scripts/lib/subprocess_dispatch_internals/recovery.py`). The DB transition to `dead_letter` (`workflow_incident_handler.apply_dead_letter`) runs only from `timed_out`/`failed_delivery`/`recovered` after an exhausted incident budget.
- A dispatch whose worker died before its close-out still gets a report: the cleanup that finds it writes a fallback unified report (`governance_emit.emit_fallback_report`: status failure, reason `killed`/`session_limit`/`deadline`/`receipt_refused`, Dispatch-ID/Model/Provider) unless a contract-valid report exists. `crash_recovery_sweep.py` does this for a dead orchestrator.
- `ledger_health.py` reports an open outcome that waited more than 24h (`--open-outcome-stale-hours`) since its latest receipt as a finding.
- Follow with `python3 scripts/receipt_query.py digest --state-dir <state-dir> --json` for the accept/investigate/reject rollup, and periodically (same cadence, not a separate operational task) `python3 scripts/receipt_query.py reconcile-oi-pending --state-dir <state-dir> --json` to retry any `oi_pending` warnings — see ADR-035 §6.4. An entry that keeps failing past `--max-age-days` (default 7) shows up in both `reconcile-oi-pending`'s own `escalated`/`failed` counts and in `digest`'s `oi_pending_escalated_count`.
- The tmux pane push is deleted (config-een-oppervlak N11): `rp_delivery.sh` keeps only the write-first outbox (`send_receipt_to_t0`, `_retry_pending_receipts`), and the ledger line lands regardless.

See also: `docs/operations/RECEIPT_PIPELINE.md` (pipeline mechanics), ADR-035 §5 (query interface), §6.4 (`oi_pending` lifecycle + escalation).

### 13.1 `live_work` in `t0_index.json` (moved from the T0 role)

What is running now is `live_work`, not the terminals and not `active_work` (both are gone from the index: the headless lane uses no terminals and never writes `dispatches/active/`). It reads this project's `dispatches` rows in an in-flight state (`claimed`, `delivering`, `accepted`, `running`, derived from the state machine) and probes each dispatch's occupancy flock:

- `live`: the flock is held, however long the run already takes.
- `stale`: in flight, no held flock, older than the 2-minute run-up. A zombie row, not a worker.
- `starting`: no flock yet, younger than the run-up.
- `unmeasured`: in flight, but the flock probe itself raised (the index lists the ids; the `lock` field in `t0_state.json` says why). A measurement failure, never "nothing running"; `vnx status` lists it.
- `available: false` with a `reason`: the read failed or a precondition is missing. A lock or a corrupt DB also puts `system_health` on degraded. Never read it as "nothing running".

Open PRs are linked to their dispatch through the branch `dispatch/<id>`. `queue.pending` counts staged spec bundles (`pending/<id>/dispatch-spec.json`) and `pending/<id>.md` files (still moved there by `queue_auto_accept.sh`), one per id.

## 14. `contract_invalid` — meaning and consequences (OI-1638)

§9's report contract is enforced at write time by `envelope_govern.py`'s
`validate_body()` check: when a worker's report is missing a mandatory
heading, the receipt's status is overridden to `contract_invalid` instead of
whatever the worker/adapter claimed. Measured 05-09: this
write side works correctly across every lane (350+ live receipts). Before
OI-1638, nothing turned that recorded fact into a consequence — it sat in
`t0_receipts.ndjson` as one more failure-bucket literal for digests and
routing baselines, invisible at the one moment (SessionStart) a human could
act on it.

**What `contract_invalid` means, stated explicitly:** a dispatch with this
status as its *latest* receipt has NOT delivered a governed report. It is
not merely low-quality — it never satisfied the minimum shape governance
requires to enter the audit trail as a completed unit of work. It must not
be treated as done, closed, or safe to build on until either (a) a later
dispatch attempt for the same `dispatch_id` produces a governed-success
receipt, or (b) an operator explicitly overrides.

**The three consequences OI-1638 wires up** (`scripts/lib/contract_invalid_ledger.py`):

1. **Visible at SessionStart.** `scripts/build_t0_state.py` counts
   contract_invalid receipts (total, last 24h, per provider) into the
   `contract_invalid` key of `t0_state.json`, with a compact
   `{total, last_24h}` form mirrored into the always-loaded `t0_index.json`.
   A dispatch that fails the contract is no longer silent — the count is in
   the file every session reads on arrival.
2. **A list, not a flood.** `write_contract_invalid_open_ledger()` writes a
   single ledger file (default name `contract_invalid_open.json`, one row
   per still-open `dispatch_id` — not one open item per receipt). A dispatch
   is open when its LATEST receipt on record is contract_invalid; a later
   governed-success receipt for the same `dispatch_id` resolves it and drops
   it from the list entirely.
3. **Not silently closeable.** `is_deliverable_acceptable(dispatch_id,
   receipts_path)` returns `(False, reason)` while the latest receipt for
   that dispatch is contract_invalid, `(True, reason)` otherwise (including
   the case where no receipt exists at all — absence is not this function's
   concern, per the same "absence is never a rejection" precedent as
   OI-1624). **Wired (Golf B, B7):** the call site is the merge door itself
   — `pr_merge.py::main()`'s `_run_contract_invalid_gate`, run after the CI
   gate, the review gate, and the ADR-number preflight, before the merge —
   not `closure_verifier.py::verify_pr_closure()` as originally planned here:
   the closure verifier only reads *after* a merge already happened and
   cannot stop one in flight, while the merge door is the one place that
   sees the real `main` at the moment of merge. Given `--dispatch-id`
   (skipped loudly when absent — existing `pr_merge` behaviour, not a new
   hole), a `contract_invalid` latest receipt refuses the merge with the
   dispatch id and the reason on stderr/exit-nonzero. The escape hatch is
   its own flag, `--override-contract-invalid "<reason>"`, separate from
   `--override-reason` (which already drives the CI and review gates): a
   non-empty reason overrides visibly and is stamped onto the `pr_merged`
   receipt as `contract_invalid_override` (`{"flag", "reason"}`); an empty
   reason is refused (no silent bypass).

Staleness windowing (a frozen historical batch should not read as live
churn) is delegated to the existing `contract_invalid_window.py` — not
reimplemented in the ledger module.

## 15. Binding a skill to a dispatch

§4 routes work to a *role*. A skill is not a role: it is a method document bound to one dispatch of an existing role, so it reaches both roles that refactor (`backend-developer`, `quality-engineer`) without a fourth role register. ADR-048 records the decision; this section is the operating half.

**How to bind.** The staged spec carries one optional field, `skill` (`scripts/lib/dispatch_spec.py:242`): a single slug naming a folder under `skills/` or `.claude/skills/`. Set it through the bridge that writes every bundle — `dispatch_bridge.stage_spec_bundle(..., skill="<slug>")`. Resolution at delivery is `skills/<slug>/SKILL.md` first, then `.claude/skills/<slug>/SKILL.md`; both roots are tracked and the two copies of a skill are kept byte-equal. One slug, not a list.

**What staging refuses.** An unknown slug. The bridge is the FIRST writer of a `dispatch-spec.json`, so the refusal lives there, the same boundary that already refuses an out-of-range deadline (`scripts/lib/dispatch_bridge.py:293`): the stage fails loud and nothing is written. `validate()` deliberately leaves skill presence to the plan layer (`scripts/lib/dispatch_spec.py:404`), so a spec written by hand instead of by the bridge is not refused at staging — the delivery measurement below is what catches that case.

The block is additive, never a replacement: the role source (`agents/<role>/CLAUDE.md` or the role prompt under `scripts/lib/prompts/roles/`) still reaches the worker and `role_applied` still measures it. The order the seam produces is fixed (ADR-048 "Relatie tot ADR-022"):

```
<skill block: ## Skill: <slug> + SKILL.md body, frontmatter stripped>
<role block: agents/<role>/CLAUDE.md or scripts/lib/prompts/roles/<role>.md>
<dispatch instruction, with the intelligence section if any>
<report-body-contract directive>
```

**What the receipt shows.** Three optional fields; an absent `skill_applied` reads as "no skill was requested", so every older receipt stays valid.

| Case | `skill_applied` | `skill_source_path` | `skill_unapplied_reason` |
|---|---|---|---|
| spec without `skill` | absent | absent | absent |
| skill resolved, and the bytes of the resolved `SKILL.md` (frontmatter stripped) are literally present in the prompt the lane gave the worker | `true` | absolute path of the resolved `SKILL.md` | absent |
| skill in the spec, resolution fails at delivery time | `false` | absent | `resolution_failed: <reason>` |
| skill in the spec, dispatch bound to a reviewer | `false` | absent | `reviewer_bound` |

`skill_applied: true` is a measurement on the prompt, never a flag the seam sets: the seam compares the bytes of the resolved `SKILL.md` with the prompt the lane actually handed the worker. A delivery route that never passed the seam stamps `false` with `resolution_failed: lane_without_seam`, so a coverage gap shows on the receipt instead of vanishing into a log line. `role_applied` is not stretched to cover skills — a reviewer already carries `role_applied: true` with no source at all (`scripts/lib/role_application.py:234-237`), so reusing it would make the receipt lie about which source proved arrival.

**What it costs per lane.** The skill is prompt text, so the cost is tokens in a prompt the lane already builds — never an extra model call.

| Lane | Where the skill enters | What it costs |
|---|---|---|
| headless envelope (`claude_headless`) | the shared injector (`scripts/lib/envelope_prepare.py:83`) | the skill's bytes in the prompt; subscription tokens, no extra call |
| provider (`provider_dispatch`) | the same injector (`scripts/lib/provider_dispatch.py:369`) | the same bytes at that provider's token price, no extra call |
| pool | spawns `pool_worker_runner` (`scripts/lib/pool_manager.py:100`), i.e. the door, whose lane passes the same injector; the rollback route (`VNX_SINGLE_ENTRY_DISPATCH=0`) spawns `subprocess_dispatch`, which passes it too (`scripts/lib/subprocess_dispatch.py:167`) | nothing extra; no separate plumbing |
| any reviewer seat | nowhere | nothing; `enrichment_allowed` (`scripts/lib/reviewer_roles.py:32`) refuses it and the receipt reads `reviewer_bound` |

**Rollback (ADR-048 §6).** RS-3 (the receipt fields), then RS-2 (the injection), then RS-1 (the staging refusal); RS-5 and the ADR revert independently of those three.

### Where the role's skills land (ADR-059, operating half)

The bound slug above is one skill, delivered as prompt text. The role's declared set is a second, independent axis: the list in `agents/<role>/config.yaml:skills`, copied (never symlinked) into the disposable worktree of the dispatch at the place the provider's CLI discovers on its own. The mechanism, the closed status and reason sets and the record contract live in ADR-059; this is what an operator needs.

| Provider | Skills land in | Evidence |
|---|---|---|
| claude | `<worktree>/.claude/skills/<slug>/` | the session listing contains every declared slug; the rest is counted per origin |
| codex | `<worktree>/.agents/skills/<slug>/` | the placement is exactly the declared set (C3a) and the CLI names the skill (C3b) |
| kimi, gemini, the `--bare` harness lanes | nowhere; kimi and gemini stay prompt-only, `--bare` is unmeasured (cell C2) | none |

**What `VNX_AGENT_LAYOUT` means for a dispatch.**

| Value | Effect |
|---|---|
| `off` (default) | Nothing is copied, no record is written, the receipt is byte-equal to today's. |
| `shadow` | The phase-1 shadow copy under `.vnx-agent-skills/`, which no CLI discovers; observation only. |
| `on` | Works only from R6 of `agent-skill-discovery-binding`. Until then it reads as `off` with one WARNING (`scripts/lib/agent_layout.py:41`). From R6 the declared set is materialised at the native destination above. The flag is set per project, never fleet-wide. |

**What to expect.** In the fabric repo every declared skill is already tracked, so `on` reports `already_native` per slug and copies nothing; the gain there is the measurement. A skill folder is never overwritten and nothing under `.claude/skills` is ever deleted. Codex removes only a folder that carries its own `.vnx-managed.json` marker for this dispatch; a foreign folder stays and the run ends `partial` with `not_owned:<slug>`. The materialiser never refuses a dispatch: it fails open with a WARNING and a `skipped` or `error` record.

**Authoring a skill.** A shared skill is authored in `skills/<slug>/SKILL.md`. A new `.claude/skills/<slug>/SKILL.md` is a generated, ignored path and needs `git add -f` to be tracked (ADR-059 decision 6).

**Where to read the evidence.** The receipt's `context_manifest` pointer (`{schema, status, sha256}`, plus `source` = `session` or `materialized`) resolves to the record at `<state_dir>/agent_skill_materializations/<dispatch_id>/<provider>.attempt-<n>.json`. A missing, unparseable or identity-foreign record never reads as `ok`. The measured outcomes per cell are committed in `docs/investigations/2026-11-09-agent-skill-discovery.md` (R8), run by the T0 and never by a builder.
