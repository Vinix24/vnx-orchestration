# ADR-108 - The codex T0 layer is generated from one source, and a codex T0 rotates through the spawner

**Status:** Accepted 2026-12-15 (track `harness-bewijs`, HB-7, dispatch `dlv-a5088135939a`). Decisions 1 to 7 record the plan the operator released on 15-12 (B-20261215-a5bfcbfc); decision 8, the rotation, is made here and is accepted with this ADR's merge. Implemented by HB-1 to HB-6, HB-8 and HB-7b.
**Date:** 2026-12-15
**Cross-refs:** ADR-042 (the harness contract; this ADR applies its point 4 to the codex T0 by cross-reference, ADR-042 is not edited, ADR-079 § 83), ADR-005 (ledger first), ADR-007 (does not apply, decision 6), ADR-063 (an unreadable source is unknown), ADR-087 (global config scope), plan `claudedocs/specs/harness-bewijs/plan.md` version 2, inventory `claudedocs/2026-12-04-codex-t0-pariteit/inventaris.md`.

Line references are to `origin/main` at `e1c54efcc`.

## Context

ADR-042 lists what a harness must deliver for the T0 role: a session that loads the canonical role at start, a start injection of the state, an enforceable permission boundary, and a context measure so rotation can happen (ADR-042 point 2, last three rows). The fabric work itself is harness-neutral: door, gates, merge door, inbox, open items, horizon and receipts are CLI calls a codex T0 can already run.

The layer around it is missing for codex. Measured on 15-12 on main `64aef3cd`, codex-cli 0.177.0 (plan § Problem):

- the project rules reach codex through a hand-written root `AGENTS.md` without the Build rules or the Report Contract;
- `~/.codex/AGENTS.md` is empty, and codex does not resolve `@`-imports;
- two codex skills are copies from 19-02 that differ from the canon, eight are missing;
- no SessionStart, no PreToolUse guard; `~/.codex/config.toml` runs `danger-full-access` with `approval_policy = "never"`, so a codex T0 can write anywhere and commit on main;
- no context guard, and the rotation spawner starts only claude (`scripts/t0_rotate_spawn.sh:479`, the launch check `FOOTER_PATTERN="auto mode"` at `:104`);
- a codex T0 shares the weekly codex quota with the `codex_gate` review seat (`scripts/lib/provider_usage.py:142`, `probe_codex`).

The `vnx start` codex case exists (`scripts/commands/start.sh:202-205`) and starts `codex -m <model>` with no layer at all.

Two facts shape every decision. First, everything a codex T0 reads goes to OpenAI on each turn: instructions, inlined rules and every memory file it opens. Second, two hand-kept copies drift: on 04-12 the codex T0 role was 493 lines against the canonical 107 (inventory row 1). The track exists to stop that drift.

## Decision

### 1. One source, generated targets, five states

The Claude-side files are the only source. Every codex artifact is generated and never edited by hand:

| Source (edited by people) | Generated target | Owner |
|---|---|---|
| `.claude/terminals/T0/role-orchestrator.md` | T0 `AGENTS.md` role block | `vnx role sync` (exists) |
| root `CLAUDE.md`, repo-internal imports only | root `AGENTS.md` block | `vnx role sync`, extended (HB-1) |
| `~/.claude/CLAUDE.md` and its imports, filtered by the allow-list of decision 2 | `~/.codex/AGENTS.md` block | `scripts/codex_instructions_sync.py` (HB-2, HB-3) |
| repo `skills/`, repo `.claude/skills/`, `~/.claude/skills/` | symlinks in `~/.codex/skills/` | `scripts/codex_skills_sync.py` (HB-4) |
| the PreToolUse entries of `.claude/settings.json` and the guard scripts they name | `~/.codex/hooks.json` entries | `scripts/lib/adapters/codex_hooks_install.py` (HB-5b) |

Each generated artifact carries a header with one sha256 per source and one canary token per source. Each generator has a check that reports exactly one state per target:

| State | Meaning | Exit |
|---|---|---|
| `current` | every source digest in the header equals the source on disk, and the header names the current config dirs | 0 |
| `stale` | a source digest differs, or the header names another `CLAUDE_CONFIG_DIR` / `CODEX_HOME` than the current one | non-zero |
| `missing` | the target or its generated block does not exist | non-zero |
| `refused` | the last generation hit the secret scan or the privacy rule of decision 2 | non-zero |
| `unverified` | a source could not be read (ADR-063: unreadable is unknown, never current) | non-zero |

Only `current` counts as parity. The states are computed, not judged: digest comparison, file existence, a recorded refusal, a read error. No model takes part.

**Why.** A generated copy with a digest per source turns drift from a review finding into a failing check. Canaries prove that a codex session loaded the generated text (HB-9 step 3); a cited rule proves nothing, because a model can paraphrase a rule it never read.

### 2. Privacy per destination

- **Root `AGENTS.md`** inlines only imports that resolve inside the repo. A home-dir import becomes one pointer line, never its content.
- **`~/.codex/AGENTS.md`** inlines only sources on an allow-list: the config-registry key `VNX_CODEX_INSTRUCTION_SOURCES`, global scope (ADR-087), default empty. With an empty list the generator writes a header that says so and exits non-zero. Which operator files may reach OpenAI is the operator's decision, an open inbox question (plan § Open decisions); until it is answered the list stays empty and HB-9 waits.
- **Secret scan before every write.** Generated content passes `scripts/lib/secret_patterns.py`. A hit refuses the write and names the pattern and the source file, never the value. Diagnostics never print source content.
- **Atomic, locked, outside a work tree.** Temp file in the target dir, fsync, rename; a lock file serializes overlapping runs; content outside the generated block markers is kept byte for byte; an interrupted run leaves the previous file complete. A generator refuses a target inside a git work tree, so private content never lands in a repository.
- **Accounts.** Sources resolve from `CLAUDE_CONFIG_DIR` (else `~/.claude`), targets from `CODEX_HOME` (else `~/.codex`); the header records both (decision 1, `stale`).

**Why.** The two `AGENTS.md` targets go to different readers: the root one is read by every codex reviewer and builder in the repo, the home one by a codex T0, and both leave the machine. An allow-list that starts empty makes every file that leaves an explicit choice; a deny-list would let a new import leak by default.

### 3. Hook policy: one policy, one adapter, a generated registration

The guard scripts in `scripts/hooks/` stay the one policy (`pretooluse_block_raw_claude_spawn.sh`, `pretooluse_worker_scope_enforce.sh`, `pretooluse_block_subagent.sh`). Codex gets no second guard logic. One adapter, `scripts/hooks/codex_hook_adapter.py`, translates the codex hook input to the input the scripts read, and their decision to codex's `permissionDecision` / `permissionDecisionReason`. The codex registration in `~/.codex/hooks.json` is generated from the PreToolUse entries of `.claude/settings.json`; nobody writes it by hand. A parity test fails when a Claude PreToolUse guard has no codex registration. Codex reads empty stdout as allow, so the adapter sets `VNX_GUARD_FAIL_CLOSED=1` for every guard run; under that flag a guard wrapper that fails open for Claude (`pretooluse_worker_scope_enforce.sh` with a missing or failing core; `pretooluse_block_raw_claude_spawn.sh` without jq, or with a missing, failing or misanswering detector) exits non-zero, and the adapter turns any non-zero exit, timeout or unparseable output into a deny.

**Why.** Two copies of a guard drift exactly like two copies of a role. A registration generated from `.claude/settings.json` keeps one list of guards, and the parity test turns a guard added on the Claude side only into a red build.

### 4. Activation gate

`vnx start` refuses a codex T0 (`scripts/commands/start.sh`, the codex case) until an activation check passes (HB-5a, `scripts/lib/adapters/codex_t0_activation.py`). The check reads a proof record that binds four facts: the codex CLI version, the `hooks.json` digest, the guard script digests, and the result of a live negative test (three refusals: a raw `claude -p`, a write outside `/tmp` and `claudedocs/`, a subagent spawn; plus one permitted command that succeeds). A different codex version, `hooks.json` or guard script invalidates the record, the same rule as `scripts/lib/harness_sandbox_proof.py`. A missing, malformed or mismatching record refuses. The live test (`scripts/codex_guard_live_test.sh`, HB-5b) runs outside the builder sandbox, by the T0 or the operator. The rotation spawner runs the same check before it opens a window (decision 8).

**The limit, named.** A `codex resume` typed by hand outside `vnx start` and outside the spawner bypasses the start gate. The guards in `hooks.json` still apply in such a session, because codex loads them itself; the start gate covers what VNX starts, not what a person types.

**Why.** Without proven guards a codex T0 may do more than a Claude T0 (inventory row 6). Approval prompts were the interim idea of plan version 1 and are dropped: they were never proven to stop a commit on main.

### 5. Quota stop

A codex `UserPromptSubmit` hook (HB-8) reads `provider_usage.probe_codex` and refuses a new turn when the weekly share is at or above the ceiling, naming share, ceiling and reset. The ceiling and the maximum sample age are two config-registry keys (names set by HB-8), not a table: they are scalars with a default, a scope and an approval flag, which is what the registry holds.

| Sample | Behaviour |
|---|---|
| fresh, under the ceiling | allow |
| fresh, at or above the ceiling | refuse, with share, ceiling, reset |
| no rollout yet in this session (the first turn only) | allow, with a visible warning in the additional context |
| missing, unreadable, older than the maximum age, or from another `CODEX_HOME` than the T0's | refuse, with the reason |

**Why.** The first-turn exception exists because codex writes its first `rate_limits` line only after a turn; refusing it would make a fresh session unstartable. Every other unknown refuses, so a broken probe cannot let the T0 starve the `codex_gate` review seat.

### 6. ADR-007 does not apply

No decision here adds a central-DB table. The states live in file headers, the proof record and the quota sample are files, and the keys of decisions 2 and 5 are config-registry entries. Rotation reuses the run dirs under the per-project state dir (decision 8). A later deliverable that wants a table brings its own ADR-007 check.

### 7. Where codex code lives (ADR-042 point 4)

Codex-specific code lives in `scripts/lib/adapters/` (the existing `codex_adapter.py`, and `codex_instructions.py`, `codex_t0_activation.py`, `codex_hooks_install.py`, and HB-7b's rotation part) and in the codex hook adapter `scripts/hooks/codex_hook_adapter.py` with the codex hook entry scripts of HB-6 and HB-8. The two generator entry points `scripts/codex_instructions_sync.py` and `scripts/codex_skills_sync.py` are thin CLIs over those modules. The ADR-042 grep check of golf 3 (plan § What this plan does not cover, point 3) takes these paths as its allowed set.

The repo's convention is that an ADR amended by a later one stays unchanged (ADR-079 § 83; ADR-098, ADR-104 do the same), so ADR-042 gets no pointer line. This ADR applies ADR-042 point 4 to the codex T0 and names the relation here.

### 8. Rotation: a codex path in the spawner (option A)

A codex T0 rotates through `scripts/t0_rotate_spawn.sh`, with the same handoff, run dir and receipts as a Claude T0. Codex's own compaction (`model_auto_compact_token_limit`) stays only as a backstop above the hard band, as `autoCompactWindow` is for Claude (`scripts/t0_rotate_spawn.sh:471-479`).

#### Why not option B (codex compaction only)

Compaction replaces the transcript with a summary inside the same session. Compared with a handoff, a T0 loses:

- **The build-log wrap.** No `wrap-start` / `wrap-finish`, so no daily log entry, no nuggets in the month bucket and no wrap proof (`verify_wrap_proof`, P-116 in `docs/core/safeguards/planning-state-operator.md`). The day's record of what the T0 decided is gone.
- **`/kickoff` in rotation mode.** The successor of a rotation starts by reading the handoff's first step, the fresh `t0_state.json` and an active `/goal` (`continuation.json`, written at `scripts/lib/t0_rotation_state.py:1346`). A compacted session carries on from a lossy summary and reads none of them again.
- **The receipts.** `t0_context_rotation_pending`, `_started`, `_delivery`, `_kickoff_done` and `_goal_followup` (`docs/operations/T0_CONTEXT_ROTATION.md`, receipts table) are the ADR-005 trail of the rotation. A compaction leaves none.
- **The `/goal` carry-over** through `goal.txt` and the follow-up.

That is not acceptable for a T0. The fabric already decided so for Claude: an automatic compaction on a guarded T0 is treated as FORCE until a rotation latch exists (`scripts/hooks/t0_context_guard.py:344-349`, the rule from the operator decision of 2026-09-25). Option B would make the codex T0 the one T0 for which that rule does not hold, which is the drift this track removes.

*Added 2027-01-01:* the Claude rule named here and in the table row "compaction detection" is replaced by [ADR-132](ADR-132-compaction-with-a-read-brief.md); decision 8 stays as it is for a codex T0, because its compaction has no event that was measured.

#### What option A reuses, unchanged

| Mechanism | Where | Codex path |
|---|---|---|
| handoff `daily-log/handoff.md`, wrap proof, first-step check | `scripts/t0_rotate_spawn.sh:362-375`, `compose` at `scripts/lib/t0_rotation_state.py:1315` | same |
| run dir `rotation-<ts>-<pid>` with `prompt.txt`, `continuation.json`, `goal.txt` | `scripts/t0_rotate_spawn.sh:381-383`, `scripts/lib/t0_rotation_state.py:1346` | same |
| `kickoff-done`, receipt before marker | `scripts/lib/t0_rotation_state.py:1534` | same, called by the codex `kickoff` skill (HB-4 link) |
| pending marker, latch, TTL | `scripts/lib/t0_rotation_state.py:177`, `:240`, `:96` | same files, keyed by pane and by the codex session id |
| the server-side delivery job that closes the old window only on a confirmed delivery | `scripts/t0_rotation_delivery_job.py:118-125` | same job, with the codex rollout as its transcript |

#### A second trigger during a running rotation

What the existing code already does:

1. **The guard records one transition.** `write_pending` reads, decides and writes under `slot_lock` (`scripts/lib/t0_rotation_state.py:195`); a repeat call in the same band writes nothing (P-114). A second crossing during a rotation is not a second pending rotation.
2. **The Stop block fires once per turn and never after the latch.** `scripts/hooks/t0_context_guard.py:386`: `if latched or payload.get("stop_hook_active"): return None`.
3. **The spawn runs inside the old session's turn.** The spawner is a synchronous tool call; the latch is written only after the successor's launch check (`scripts/t0_rotate_spawn.sh:516-526`), and from then on the guard is silent for that session and pane (`is_latched`, `scripts/lib/t0_rotation_state.py:240`).

What it does not do: nothing in the spawner holds an exclusive claim. `compose` reads the wrap's start record and never writes it (`scripts/lib/t0_rotation_state.py:48-49`), so a second explicit `t0_rotate_spawn.sh` run within the wrap's 15-minute age passes `compose`, makes its own run dir (`:382`, a new pid) and opens a second window before the first latch exists. That gap is harness-neutral. HB-7b closes it for both harnesses: before `tmux new-window` (`scripts/t0_rotate_spawn.sh:491`) the spawner takes a per-pane rotation claim under `slot_lock` in the state dir, refuses with exit 5 and opens nothing when a claim younger than `LATCH_TTL_SECONDS` exists, and the claim names its run dir. A claim is released only by its TTL, never by the second caller.

#### A kickoff that never lands

The existing code already keeps the handoff and both sessions:

- The delivery job types nothing and closes nothing on `mismatch` or `timeout` (`scripts/t0_rotation_delivery_job.py:118-121`); the old window is killed only on `confirmed` while the new window exists (`:124-125`).
- The spawner never moves or rewrites the handoff; `continuation.json` names it by absolute path (`scripts/lib/t0_rotation_state.py:1346`), so the operator or a retry reads the same file.
- The latch expires after 30 minutes (`scripts/lib/t0_rotation_state.py:96`, `_fresh` at `:232`), after which the guard re-arms the old session (P-115).

HB-7b's claim uses the same TTL, so a dead successor never blocks the next rotation longer than the latch would.

#### What the codex path changes

| Step | Claude today | Codex path (HB-7b) |
|---|---|---|
| harness choice | implicit | explicit `--harness claude|codex`, default `claude`; any other value exits 2. The codex `rotate` skill passes `--harness codex`. |
| before the window opens | wrap proof | wrap proof, the HB-7b claim, and the activation check of decision 4; a failed check exits 5 and opens nothing, so a rotation cannot start an unproven codex T0 |
| launch line | `claude --model opus --settings '{"autoCompactWindow":N}'` (`:479`) | `codex -m <model> -c model_auto_compact_token_limit` set to `N` with `CODEX_HOME` carried like `CLAUDE_CONFIG_DIR` (`:484-486`), `N` above the hard band from `t0_context_budget.py --compact-window` |
| first message | `/kickoff rotatie <run_id>` as the positional prompt (`:434`, `:489`) | the same text as codex's positional prompt; `run_id` is unique per run |
| launch check | the screen shows `auto mode` (`:104`, `:517`) | a rollout file `$CODEX_HOME/sessions/**/rollout-*.jsonl` (the glob of `scripts/lib/provider_usage.py:69`) modified after the spawn's start time, whose session metadata names the start folder and whose first user record equals the first message (the record shapes are not parsed anywhere in the repo yet; HB-7b measures them on codex 0.177 and tests them on fixture rollouts). No screen pattern: the rollout is positive evidence that the session started in the right folder with the right message; a missing or non-matching rollout within the footer timeout exits 5 |
| delivery transcript | `<config dir>/projects/*/<uuid>.jsonl` | that same matched rollout, handed to the delivery job |
| context count for the guard | last assistant usage block of the transcript (`scripts/lib/t0_context_budget.py:210`) | the last `token_count` event of the rollout, parsed by the existing `_extract_token_count_payload` / `_normalize_token_count` (`scripts/lib/provider_spawns/codex_spawn.py:102`, `:143`); bands from the same registry keys `VNX_T0_ROTATE_{WARN,FORCE,HARD}_TOKENS` |
| compaction detection | `has_auto_compact` (`scripts/lib/t0_context_budget.py:154`) | the rollout record of a codex compaction, treated as FORCE like the Claude rule; HB-7b measures the record on codex 0.177 and, until it is measured, the codex guard does not claim compaction detection |

The launch line, the launch check and the rollout reader are codex code and live in `scripts/lib/adapters/` (decision 7); the spawner calls them. The guard reaches codex through the HB-5b adapter. Which codex hook events carry the guard (a codex `Stop` event for the once-per-turn block, besides `UserPromptSubmit` and `PreToolUse`) is measured by HB-7b against the installer of HB-5b; without a `Stop` event the FORCE band holds through the `PreToolUse` deny and the `UserPromptSubmit` context, and the PR says so.

Deterministic throughout: the claim is a lock plus a TTL, the launch check is a file match on three fields, the token count is a parsed integer against three thresholds. No model judges any step; the wrap text itself is model-written and only its shape, time and bucket are checked, as today.

#### Follow-up

A new deliverable **HB-7b** (implementation of decision 8: the `--harness` flag, the pane claim for both harnesses, the codex launch and launch check in `scripts/lib/adapters/`, the rollout token reader for the guard, tests on fixture rollouts under `tmp_path`) is added to the plan after this ADR merges. It depends on HB-5b (installer and adapter) and HB-4 (the `rotate` and `kickoff` skill links). HB-9 gains a step: one codex rotation run with a confirmed delivery and a `t0_context_rotation_kickoff_done` receipt.

## Consequences

### Accepted

- Every codex artifact has one owner and one check; a hand edit shows up as `stale` on the next check and is overwritten on the next generation.
- Nothing personal reaches OpenAI until the operator fills the allow-list; until then the codex T0 runs without operator rules and HB-9 waits.
- A codex T0 that VNX starts or rotates runs only with proven guards. A hand-typed `codex resume` keeps the guards but skips the gate.
- A codex T0 that hits the quota ceiling stops taking turns; the review seat keeps its share.
- The rotation contract is one contract for two harnesses. HB-7b's pane claim also closes the double-spawn gap for the Claude T0.
- The plan grows by one deliverable, HB-7b.

### Rejected

- **Codex compaction instead of a handoff (option B).** It loses the wrap, the rotation-mode kickoff, the receipts and the `/goal` carry-over, and it breaks the rule that compaction on a T0 counts as FORCE.
- **A hand-maintained `~/.codex/AGENTS.md` plus `on-request` approval, without hooks.** Two hand-kept copies are the drift this track exists for (493 against 107 lines on 04-12), and an approval prompt does not refuse a commit on main.
- **Codex-specific guard logic.** A second policy drifts from the first; one adapter over the Claude scripts keeps one.
- **A screen pattern as the codex launch check.** The codex TUI footer is not measured and changes between versions, as the Claude spinner did (`scripts/t0_rotate_spawn.sh:105-108`); the rollout file is written by codex itself and carries the folder and the first message.
- **A generic "later harness" layer.** Codex code lives in the codex adapter area; a second harness generalizes when it exists.
- **A pointer line in ADR-042.** The repo does not edit an amended ADR (ADR-079 § 83).

## See also

- `claudedocs/specs/harness-bewijs/plan.md` - deliverables HB-1 to HB-9
- `docs/operations/T0_CONTEXT_ROTATION.md` - the rotation contract both harnesses share
- `docs/core/safeguards/planning-state-operator.md` - P-113 to P-122, the rotation safeguards
