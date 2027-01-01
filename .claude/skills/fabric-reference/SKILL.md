---
name: fabric-reference
description: Read-only runbook for how the VNX fabric actually works — state resolution, the single-entry dispatch door, gate invocation, the horizon planning layer, the plan-gate panel, and the hard gotchas that repeatedly bite (PATH-break, dual-CLI, codex-cert, classifier-protected actions). Use when you need to look up a fabric operation instead of rediscovering it, or when a fabric command behaves unexpectedly. Companion to the t0-orchestrator skill (judgment) and vnx-manager (infra maintenance); this one is pure reference.
allowed-tools: [Read, Grep, Glob, Bash]
---

# VNX Fabric Reference

How the fabric works, as runbooks. This is lookup, not judgment — the `t0-orchestrator` skill owns orchestration decisions; `vnx-manager` owns infra maintenance. When a T0 rediscovers the same mechanism a third time, it belongs here.

Master-rule ("File-layout discipline" below): project files describe the project; the fabric describes itself. Fabric mechanism lives in the canonical role and here, never copied into a consumer's `CLAUDE.md`.

## Runbook: state resolution

Tracks, objectives, receipts, and coordination state live in the **central** store, never repo-local.

- Central store: `~/.vnx-data/<project_id>/state/` (resolved by the vnx runtime, not hardcoded).
- Never pin `VNX_STATE_DIR` to a repo-local `.vnx-data/state` path in a role or script — a repo-local pin forks state from central = split-brain.
- Resolution helpers: Python `scripts/lib/project_root.py`; Bash `scripts/lib/vnx_resolve_root.sh`.
- `project_id` never silently defaults to `vnx-dev` (ADR-007) — it resolves from `VNX_PROJECT_ID` / `.vnx-project-id` / git remote, else it rejects.

```bash
vnx status                 # situational awareness from central state
cat .vnx-data/state/t0_state.json | python3 -m json.tool   # SessionStart projection
vnx fabric-audit           # store-hygiene: split-brain stores, per-project ledgers, hash-chain
```

### T0 state files (moved from the T0 role)

The SessionStart hook builds `t0_index.json` (cheap orientation) and `t0_state.json` (the compact snapshot behind it, held under 80 KB by a test) in the resolved central state dir. The snapshot holds terminals, queues, tracks, open items, live work, recent receipts, git context, system health and the open-PR queue. It carries no track list, no human-gate queue and no dispatch history: ask `vnx objective list|show`, `vnx deliverable list` and `scripts/receipt_query.py` (`by-dispatch`, `by-track`, `since`). Meaning of `live_work` and `open_outcomes`: `docs/core/DISPATCH_RULES.md` §13.

Read-only sources, all relative to the central state dir (`VNX_STATE_DIR`), never to the cwd: `t0_index.json`, `t0_state.json` (refresh both with `scripts/build_t0_state.py`), `open_items_digest.json`, `review_gates/requests/`, `review_gates/results/`, and `$VNX_DATA_DIR/unified_reports/`. The plan source is the tracks DB (ADR-047; `scripts/planning_cli.py horizon queue`); the repo `FEATURE_PLAN.md` is a generated generic example.

### Store (ADR-026)

State is per project under `~/.vnx-data/<project_id>/` (dev repo = `vnx-dev`), resolved via `resolve_central_data_dir`. Repo-relative `.vnx-data/state/` paths in older docs are illustrative; the resolved central dir is the SSOT. The old shared `~/.vnx-data/state` store is frozen: do not write to it (`docs/governance/decisions/ADR-026-per-project-store-with-governance-federation.md`). Intelligence opt-in flags: `docs/operations/T0_RUNBOOKS.md` §6.

## Runbook: the single-entry dispatch door

Every dispatch goes through the one door, which decides the lane. Calling a lane script directly is a side door.

```bash
vnx dispatch <pending-id>          # the door; decides lane, runs phantom-guard
vnx dispatch cancel <id> --reason "<text>"  # stop a running claude builder (DISPATCH_RULES.md §5.4)
```

- **Provider→lane (hard):** `claude`/Opus/Sonnet route via the headless lane (`dispatch_envelope.run_envelope_headless_plan`, `claude -p`, subscription-preserving); the tmux-spawn lane was removed on 2026-09-18 — NEVER `provider_dispatch`. `kimi`/`glm`/`deepseek` route via `provider_dispatch.py`.
- Default build-worker model: sonnet (`workers-kimi-pinned`, pin_semantics=default; operator decision 2026-09-23). kimi-k3 is an explicit per-dispatch choice, not the default. A spec that names its own model or provider wins. `VNX_OVERRIDE_WORKERS_KIMI_PINNED=1` only downgrades the warning, it does not change routing.
- No environment key leads around the door. The way back is an operator action: `git revert` the change, or re-pin the install (ADR-106, "Recovery").
- Autonomous staging flow (no template): track → central `stage_spec_bundle` → dry-run → fire → post-merge `link-pr`. Full rule: `docs/core/DISPATCH_RULES.md` (§12 for autonomous).
- No Claude Code subagents (Task tool) for dispatch work — governed lanes only.
- **Source vs. consumer:** `bin/vnx dispatch <id>` is the fabric source repo's form. A pip-installed consumer (no `bin/`) uses `vnx dispatch-agent --agent <name>`, which routes through the same `deliver_via_door` bridge; `vnx pool` replaces `bin/vnx pool`.
- **The headless lane, dated:** opened 2026-08-11 (dispatch-20260811c-b), default since A2 on 2026-08-26, the only claude lane since 2026-09-18. `--allow-headless` + `--headless-reason` add one audit line (`HEADLESS lane opted-in`) and change nothing else, so `allow_headless=False` in a staged spec means "no opt-in stated", not "not headless" (on 17/18-09 such specs were mistaken for tmux dispatches). The `claude-headless` constraint is `audit_severity: warn` in `provider_constraints.yaml`: it blocks nothing and keeps the lane visible in the audit trail.
- **Claude build-worker gate:** `provider=claude` for a build-worker needs `VNX_OVERRIDE_WORKER_CLAUDE=1` plus an audit reason in `VNX_OVERRIDE_WORKER_CLAUDE_REASON`; track `worker-provider-free-choice` aims to remove that lock.

### Elastic worker pool (ADR-018)

`bin/vnx pool {status,scale,config,reap}`. Use the pool for several independent dispatches, burn-in or batch hardening, and role-scoped work; use a terminal pin (`subprocess_dispatch.py`) when terminal-specific state is required or for a single dispatch that benefits from prior-round context. The pool is additive: terminal routing keeps working. Full rule: `docs/governance/decisions/ADR-018-elastic-worker-pool.md`.

## Runbook: gate invocation

Three gates decide what merges: codex + deepseek (adversarial review, seat 2 on API credit since 2026-11-11) + deterministic CI.

- Provider gates WRITE to the working tree. After a gate: stage the good changes, `git checkout --` any stray edits.
- codex = strict diff-mode; deepseek_gate (`deepseek-v4-pro`) = seat 2 of the default stack. kimi (synthesis/operational angle, proven 3x parallel) is an explicit choice only: the subscription is cancelled and no default names it.
- Phantom-guard (`scripts/lib/phantom_guard.py`) rejects evidence-free GATE-GREEN receipts. Read-only review roles (`REVIEW_ROLES`) are exempt — a verdict, not a diff, is expected.
- Required headless review gate is not complete until BOTH the result record and the normalized headless report exist.
- Self-merge rule: allowed when local CI is green AND the codex-gate passed — but confirm the FULL GitHub CI is green first, not just the gate (a literal in a CHANGELOG once tripped the state-pin gate and broke main).

## Runbook: horizon (planning / future-state)

```bash
vnx horizon list                    # actionable-by-default: done hidden
vnx horizon list --all              # include done tracks
vnx horizon list --horizon now --phase queued   # the real open NOW work
vnx horizon show <track_id>
vnx horizon queue [--objective <track_id>] [--all]   # queued deliverables: state, PR, deps
vnx horizon reconcile               # git-grounded auto-close CHECK (no writes)
vnx horizon reconcile --apply       # close CONFIRMED tracks (PR merge verified via gh)
vnx horizon close <track_id> --apply --approval-id <token>   # human-gated single close
vnx horizon drift                   # advisory declared-vs-derived divergence
```

- `bin/vnx` exposes the same verbs under the older `objective` name (`bin/vnx objective list`). pip `vnx` uses `horizon`.
- A track is `done` when reconcile confirms its PR merged. Done tracks stay in their band + the ledger; `list` hides them by default so a reconciled-but-unarchived track does not read as live drift.
- `VNX_AUTO_CLOSE` gates whether the SessionStart tick auto-closes; when unset, reconcile is manual.

### Horizon object model, rollup and seeding (moved from the T0 role)

- `ROADMAP.yaml` is the authored input (human-only). Tracks are its queryable projection, seeded by `scripts/seed_tracks_from_roadmap.py` (idempotent, dry-run by default, `--apply` writes). The planning kanban lives at `/operator/planning`.
- OBJECTIVE = a roadmap feature, one track row, horizon now|next|later. Each maps to DISPATCH, the execution leaf (`output_ref`/`output_kind`: pr|post|deal|doc), which produces output + receipt.
- DELIVERABLE = a proposed dispatch, created with `vnx deliverable add --objective X --output-kind ... --title "..."`. An ISSUE/OI is separate (open-items plane, not a deliverable).
- Human gate: a deliverable stays `proposed` until `vnx deliverable promote <id>` (proposed -> ready); an unpromoted deliverable is not dispatchable. T0 proposes, the human promotes; T0 promotes itself only on a track with `autonomous_promotion_eligible` and a VERIFIED plan-gate grant (ADR-056).
- Rollup (advisory): `scripts/lib/track_reconciler.py` computes `tracks.derived_status` from merged PRs and receipts. It never writes `ROADMAP.yaml` or the authoritative phase; T0 surfaces declared-vs-derived divergence as a planning signal.

## Runbook: the plan-first gate (panel)

```bash
vnx horizon plan-gate ...           # multi-model panel reviews a plan before any build
```

- Panel = Opus + Kimi + GLM-5.2-via-harness (three families → real disagreement).
- One flaky panelist (unparseable JSON, empty output) must not force a REVISE — quorum/abstain handles it (#910). Never treat a codex/glm flake as PASS; retry works.
- The panel has no closeout mode — Tier-2 closeouts can get category-error REVISEs; judge accordingly.

## Runbook: staging and firing a dispatch from a script

`dispatch_bridge.stage_spec_bundle` (`scripts/lib/dispatch_bridge.py:229`) writes `<data_dir>/dispatches/pending/<dispatch_id>/{instruction.md,dispatch-spec.json}` and never fires; `bridge_dispatch` (`scripts/lib/dispatch_bridge.py:498`) stages and drives the door in one call.

- **`data_dir` is a `Path`, never a string** (`scripts/lib/dispatch_bridge.py:253`); the stage CLI's `--data-dir` is `type=Path` for the same reason (`scripts/lib/dispatch_bridge.py:710`).
- **The stage-only CLI has no `--gate`** — `--gate`, `--pr-id`, `--work-ref` and `--base-ref` are not in its flag list at all (`scripts/lib/dispatch_bridge.py:689-710`). Stage from Python when the round needs any of those: `gate=` is `scripts/lib/dispatch_bridge.py:238`, validated against `REGISTERED_GATE_NAMES` (`scripts/lib/dispatch_spec.py:87`). The legacy bridge CLI does have `--gate/--pr-id/--work-ref` (`scripts/lib/dispatch_bridge.py:770-772`) but it fires on staging, so it cannot be dry-run first.
- **A follow-up round** stages `pr_id=`, `work_ref=<branch>` and `base_ref="origin/<branch>"` (`scripts/lib/dispatch_bridge.py:241,248,251`). `pr_id` is the PR join key: the obligation is written with `pr_number`/`pr_id` (`scripts/lib/gate_obligations.py:346-347`) and `obligation_matches_pr` joins on exactly those (`scripts/lib/gate_obligations.py:224-239`) — without `pr_id` the round reads as owing no gate for that PR. `work_ref=dispatch/<parent>` also derives `parent_dispatch` (`scripts/lib/dispatch_bridge.py:178-200`).
- **Fire through the door in its own tmux window.** The door holds its caller for the lane's whole run (`deadline_seconds`, default 3600 — `scripts/lib/dispatch_bridge.py:240`), so keep it out of the T0 pane. Dry-run in the pane first (`vnx dispatch <dispatch-id> --dry-run` prints the compiled lane/model/billing plan and spawns nothing), then:

```bash
tmux new-window -d -n "dlv-<dispatch-id>" \
  "cd '${VNX_HOME:-$(git rev-parse --show-toplevel)}' && bin/vnx dispatch <dispatch-id>"
```

  A bare dispatch-id whose bundle sits at `pending/<id>/dispatch-spec.json` routes to the door, never the legacy lane (`docs/core/DISPATCH_RULES.md:258-259`).

## Runbook: context rotation

A T0 rotates at 500K context (`scripts/hooks/t0_context_guard.py:2-5`). Measurement, enforcement and execution are three pieces: `scripts/lib/t0_context_budget.py` measures, `scripts/hooks/t0_context_guard.py` enforces, `scripts/t0_rotate_spawn.sh` spawns the successor.

- **The bands** (`scripts/lib/t0_context_budget.py:39-44`, operator decision 2026-09-25): WARN 400K = prepare the rotation; FORCE 500K = start nothing new, rotate at the next boundary; HARD 600K = rotate now, work in flight included. Read the current band with `python3 scripts/lib/t0_context_budget.py <transcript>`; unmeasurable context is always `ok` (`scripts/lib/t0_context_budget.py:207-210`).
- **Enforcement**: at FORCE and above, PreToolUse denies starting new work (a dispatch, a new `/goal`, `gh pr create`) and UserPromptSubmit refuses a new `/goal`; at HARD the Stop hook demands the rotation now, work in flight included (`scripts/hooks/t0_context_guard.py:33-43`).
- **The rotation**: `/build-log wrap` writes `daily-log/handoff.md` — numbered next steps, plus a `## Actief /goal` section with the directive and the remainder when a `/goal` is running (`docs/operations/T0_CONTEXT_ROTATION.md:331-350`; writer `scripts/lib/context_rotation.py:208`). Then `scripts/t0_rotate_spawn.sh` opens the successor in a new tmux window (`scripts/t0_rotate_spawn.sh:460`) in the T0 folder when that folder is healthy (`scripts/t0_rotate_spawn.sh:418-442`).
- **A `/goal` directive longer than about 650 characters arrives as a pasted block after a rotation and is not executed (OI-2314).** The follow-up accepts only a real `<command-name>/goal</command-name>` user record; a prompt that carries the directive as pasted `<pasted_content>` text is no arrival (`scripts/lib/t0_rotation_delivery.py:181-187`; `docs/operations/T0_CONTEXT_ROTATION.md:593-595`). Keep the handed-over `/goal` under that length or the successor starts without a goal.

## Runbook: stale leases

The dispatcher fails closed on an expired-but-uncleaned lease in `runtime_coordination.db`. Before the first dispatch of a new feature chain on a pinned terminal, check each target terminal (paths resolve centrally; never hardcode `.vnx-data/` literals):

```bash
for T in T1 T2 T3; do
  python3 "${VNX_HOME:-$(git rev-parse --show-toplevel)}/scripts/runtime_core_cli.py" check-terminal --terminal $T --dispatch-id <new-dispatch-id>
done
# On lease_expired_not_cleaned: find the generation and release it
sqlite3 "$VNX_STATE_DIR/runtime_coordination.db" "SELECT * FROM terminal_leases WHERE terminal_id='<T>';"
python3 "${VNX_HOME:-$(git rev-parse --show-toplevel)}/scripts/runtime_core_cli.py" release-on-failure --terminal <T> --dispatch-id <old-dispatch> --generation <gen> --reason "stale_lease_cleanup"
```

## Runbook: crash recovery and the role-file load check

- Crash recovery (on demand): validate schema → repair stale leases → reconcile queue → check orphaned dispatches → check incidents. Full procedure: the t0-orchestrator playbook §7 and `docs/core/DISPATCH_RULES.md` §10.
- Role-file load check: Claude Code finds `role-orchestrator.md` only by walking up from a cwd under `.claude/terminals/T0`. A tmux restart, `tmux-resurrect`/`continuum` auto-restore or a manual re-attach that drops the cwd to the project root silently loses the role (the session runs the generic project `CLAUDE.md`). `vnx start` self-heals a stale session on the next launch but never touches a live CLI. Check the fleet without disturbing anything: `bash "${VNX_HOME:-$(git rev-parse --show-toplevel)}/scripts/commands/t0_role_audit.sh"`.
- File-layout discipline: a repo's `CLAUDE.md` and `project-context.md` cover only that repo (stack, domain, local conventions). How the fabric works lives in the canonical role and this skill and propagates via `vnx role sync`; a copied mechanism drifts the moment the fabric changes.

## Gotchas (the ones that repeatedly bite)

- **Merge only through `scripts/pr_merge.py --pr <n> --dispatch-id <id>`:** the door demands a fully-evidenced PASS on the exact head from the seats the risk class requires of the project's review stack (`VNX_DEFAULT_REVIEW_STACK`: first seat at low/medium, every seat at high/critical, fail-closed to high), so a PR reviewed by codex alone can still be refused (`scripts/pr_merge.py:14-25`, `scripts/lib/review_seats.py:70`).
- **Bash starts every call in the session's start folder, not where the last one ended:** the cwd resets after each call, and a T0 starts in `.claude/terminals/T0`, so write every command from `${VNX_HOME:-$(git rev-parse --show-toplevel)}` or an absolute path — never from a relative path.
- **Do not "fix" that by moving the T0's start folder to the project root:** role-file discovery walks up from cwd, so a root start silently drops `role-orchestrator.md` with no error ("Runbook: crash recovery and the role-file load check" above); the rotation's start-folder logic is `scripts/t0_rotate_spawn.sh:418-442`.
- **PATH-break in a bash loop:** do not run `head`/`cmp`/`git` right after `vnx` in the same loop iteration — split into separate calls.
- **Dual-CLI:** the real `vnx` is the pip `vnx_cli` editable install (`vnx_cli/commands/*`), NOT the bash `bin/vnx` (`scripts/*`). Verify operator/cutover claims against `vnx_cli`, or you check the wrong code path. New commands go in BOTH.
- **codex-cert:** a dead codex-gate is usually a macOS cert-revoke → Trash the binary; fix with `npm i -g @openai/codex@latest` (node v22). `glm-harness` needs the local proxy on :4141 (restart per session, not persistent).
- **kimi-gate edits the working tree:** stage the good, revert the stray.
- **classifier-protected actions:** "fully autonomous" does NOT cover `.claude/settings.json` self-modification, git tag-push, or PyPI-publish — those stay human-gated.
- **Avoidable permission prompts on a T0:** measured 2026-12-16 over 30 days of T0 transcripts, ~60,000 tool calls gave 316 prompts, all approved. Scratch cleanup causes ~145 of the 316 (the `ask` rule on `rm -rf` and SEOcrawler's `rm`/`chmod` rules): clean scratch with `~/.claude/scripts/scratch-rm <path>` in its own call. Memory writes from a session on a second config dir raise `safetyCheck` because its `projects` is a symlink to `~/.claude/projects`, not because of a wrong path: in the SEOcrawler T0, 78 of 87 went to exactly the path the harness named (9 outside it), so a write-at-the-harness-path rule does not reduce them. Re-measure: `python3 scripts/permission_prompt_report.py --days 7`.
- **`vnx start --help` runs start:** it spawns the daemon set (footgun); SIGKILL the supervisor root if triggered.
- **Central-mode paths:** embedded-layout path assumptions can break central-mode resolution (fleet burn-in) — resolve via the helpers, never hardcode `.vnx-data/` literals.

### Known issues (tracked, active)

- **An empty provider completion is usually a TRANSIENT lane issue, not a structural door bug:** if `bin/vnx dispatch <id>` for a provider lane (kimi/glm/deepseek) lands an empty completion, check the lane's health FIRST — kimi OAuth/quota, glm proxy on `:4141` — not the envelope. The door's provider path works end-to-end; a blank completion is now downgraded to a loud `failure` (embedding the raw spawn result) for ALL provider spawns as of #1107, and the door surfaces `EnvelopeResult.error` instead of a bare exit code, so the real cause is visible.
- **The plan-gate runs one seat (P2, 2026-10-17):** in `plan_gate_panel.py` (NOT the `/panel` skill) a run has the default seat (codex), plus opus only when codex returns BLOCK (`configs/plan_gate_panel.yaml`). A codex seat that abstains on unparseable verdict JSON or never delivers leaves zero readable verdicts, which is `INFRA_FAIL`, not a REVISE; the version stays unread and the next run gives it its seat round again. A readable PASS or REVISE clears the gate, a BLOCK holds it until the plan changes. **Read the scoring-seat count in the log before trusting a plan-gate PASS/REVISE**.

## Where the source of truth lives

- Dispatch mechanics, lanes, failure modes: `docs/core/DISPATCH_RULES.md`
- Architecture + data flow: `docs/core/00_VNX_ARCHITECTURE.md`, `docs/core/DISPATCH_AND_INTELLIGENCE_ARCHITECTURE.md`
- State fabric: `docs/core/STATE_FABRIC.md`
- Provider constraints (machine-readable SSOT): `scripts/lib/providers/provider_constraints.yaml`
- ADRs: `docs/governance/decisions/`
