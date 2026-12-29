# ADR-101 - Worktree and scratch location

**Status:** Proposed 2026-12-02 (track `scratch-volume`, deliverable SV-0, dispatch `dlv-fe2915c2b7fb`). (open: track scratch-volume)
**Date:** 2026-12-02
**Amended:** 2026-12-25, decisions 2 and 3: the third reason code `worktree_root_contains_checkout` and the two readings of "unreadable" (dispatch fix-20261225-closeout-plan-point, OI-3334)
**Decided by:** plan v3 `claudedocs/specs/scratch-volume/plan.md` (gitignored, not in the repo), sections "Approach", "Herziening v3 (plan-gate 21-11)", "Nulmeting (operating, 21-11)", "Symlink getoetst" and "Uitrol per project (SV-5), voorwaarden". Plan-gate 2026-11-21: codex REVISE (seven points), tiebreaker deepseek-v4-pro START with one required change; v3 takes the stricter form of that change (no move). This ADR records those decisions; it does not reopen them.
**Cross-refs:** ADR-087 (one configuration surface; decision 2 scope, decision 3 precedence chain, decision 5 two-phase bootstrap), ADR-063 (unknown is never zero), ADR-100 (builder sandbox, reserved for track `bouwer-sandbox` S2; this ADR decides nothing that belongs there).

## Context

Every Time Machine backup takes a local APFS snapshot of the whole data volume. Everything a builder or gate throws away after that snapshot (worktrees, `node_modules`, pytest and tmp directories, builds) stays pinned until the next backup thins it. On 2026-11-21 that pinned more than 40 GB and free disk fell under the 20 GB floor of the fire loop three times; two fires waited 10 to 15 minutes. The baseline measured the effect exactly: when the snapshot of 15:48 was thinned after the nightly backup, data-volume usage dropped by 71.8 GB and container free space rose by 72.0 GB (plan, "Nulmeting"). The measurement rule for later comparison is the `df` / container-free-space difference before and after thinning, not the purgeable estimate, which understated the effect by more than half.

A separate APFS volume in the same container, excluded from Time Machine and without snapshots, releases deleted data at once. On the reference machine it exists with `worktrees/` (mode 755) and `tmp/` (mode 700), both verified excluded and writable.

Today the worktree location is hard-coded: `.vnx-data/worktrees` appears in 36 lines in `scripts/lib` and in 9 more files under `scripts/`, `bin/` and `vnx_cli/`. The TMPDIR of a dispatched builder or gate is whatever the parent shell passes on. One precursor key exists: `VNX_BENCH_WORKTREE_ROOT` (`scripts/lib/dispatch_worktree_isolation.py:129-135`), read straight from the environment.

A symlink from `.vnx-data/worktrees` to the other volume was tested on 2026-11-21 (plan, "Symlink getoetst") and rejected: git and VNX record the resolved path, and three checks that derive the repo from the resolved path's name fail silently. The worst one is the liveness guard: `subprocess_adapter._record_worktree_pgid` skips process-group registration when the resolved path does not end in `.vnx-data/worktrees/dispatch-*`, after which `worktree_removal_guard.liveness_refusal` returns `('', '')` instead of `liveness_alive` for a live worker, so a clean worktree under a running worker may be removed. The same three checks break for any root outside `<repo>/.vnx-data/worktrees`, symlinked or configured.

## Decision

**1. Two configuration keys, read in phase 2 of ADR-087 decision 5** (plan, "Approach": "Een instelbare root, geen symlink" and "Twee fasen"; Herziening v3 point 3).

- `VNX_WORKTREE_ROOT`: where new dispatch, gate and pool worktrees are created. Scope `project` (ADR-087 decision 2), so a global value is the default for every project on the machine and a project row wins. The value may contain the placeholder `{project}`, filled with the project id. Unset means today's location, `<repo>/.vnx-data/worktrees`, so a framework user who sets nothing notices nothing.
- `VNX_DISPATCH_TMP_ROOT`: root of the per-dispatch TMPDIR. Scope `project`. Unset means off: builders inherit TMPDIR as they do today. Set, every dispatch gets `<root>/{project}/<dispatch-id>`.
- Both keys are registry rows resolved through the five-layer chain of ADR-087 decision 3, read only via `config_runtime.get()`.
- **When they are read.** The path resolvers (`vnx_paths.py`, `vnx_paths.sh`, `project_root.py`, `vnx_resolve_root.sh`) never read them (ADR-087 decision 5). Phase 1 is the existing path resolution, unchanged: project id, repo and store. Phase 2 is one new module, `scripts/lib/worktree_location.py`, called after phase 1 by every creator, reader and cleaner. It reads the key, fills `{project}` and returns one `WorktreeLocation` value. Shell callers obtain it with a single Python call, never with their own bash logic. `VNX_BENCH_WORKTREE_ROOT` becomes an ordinary caller of the same resolver instead of a second environment read.

**2. Failure semantics: refuse, never fall back silently** (plan, "Approach": the three outcomes and "Inrichten bij eerste gebruik"; Herziening v3 points 3 and 4; Open question 1).

The resolver has exactly three outcomes for each key:

| Configuration state | Result |
|---|---|
| Key unset (no layer gives a value) | The default: `<repo>/.vnx-data/worktrees`, or for `VNX_DISPATCH_TMP_ROOT` no per-dispatch TMPDIR |
| Key set and readable | That value, with `{project}` filled in |
| A configuration layer is unreadable (strict read) | Refusal with reason code `worktree_root_unreadable` |
| A registered or claimed worktree would add a discovery root that is or contains the main checkout | Refusal with reason code `worktree_root_contains_checkout` |

The last row is raised by `resolve_worktree_location` while it collects `discovery_roots` (decision 3), not while it reads a key: such a root would count everything beside the repo as a worktree.

- An unreadable configuration is not an unset key. It is read with `strict_resolver=True` and never resolves to the default, because the default is the old root and writing there would hide the fault (ADR-063).
- The part of the value before `{project}` is the **storage parent** (on the reference machine the `worktrees/` directory on the separate volume). If the storage parent does not exist, the resolver refuses with `worktree_root_parent_missing`: the volume is not mounted, and that is no licence to fall back. This holds on another machine and in CI too: a key that is set but points at a missing parent refuses.
- If the storage parent exists and the project directory `<parent>/<project>` does not, the resolver creates it (mode 755 for worktrees) on first use. Missing parent and missing project directory are separate cases with separate outcomes.
- The same rules apply to `VNX_DISPATCH_TMP_ROOT` and its storage parent, under the same two reason codes.
- **What refuses:** every creator that asks for `create_root` (dispatch, gate and pool worktree creation, the provider lanes, the plan-gate panel) stops before spawning and records the reason code; the dispatch fails with that code instead of starting in the wrong place. **What falls back:** only the unset key, to the documented default. Nothing writes to the old root because the new one is unavailable.

**3. One create root, several discovery roots** (plan, "Approach": "Eén aanmaakroot, meerdere vindroots"; Herziening v3 point 5).

`WorktreeLocation` carries two fields:

- `create_root`: the single root where new worktrees are created;
- `discovery_roots`: where readers and cleaners look. It holds the create root plus every old root that still carries a worktree or a claim.

- Every creator uses only `create_root`. Every reader (inventory, T0 state, doctor, audits, scope and path checks) and every cleaner uses all of `discovery_roots`.
- An old root drops out of `discovery_roots` only when a measurement shows it holds no worktree listed by `git worktree list` and no claim in the claims directory. `vnx doctor` shows that measurement (SV-3a). An unreadable measurement keeps the root in the list. That is a different reading from an unreadable configuration: an unreadable measurement of one old root only keeps that root listed, while an unreadable configuration makes `resolve_worktree_location` refuse the whole resolution with `worktree_root_unreadable`.
- The end of an old root is therefore not tied to the rollout (SV-5): kept or dirty worktrees can outlive the switch, and their root stays a discovery root until it is measured empty.
- Repo identity is derived through git, never from the path name. The three name-based checks (`subprocess_adapter._record_worktree_pgid`, the rmtree fallback of `gate_worktree.remove_gate_worktree`, `dispatch_worktree_isolation._repo_root_from_worktree_path`) use `git rev-parse --git-common-dir` from the worktree. The rmtree fallback then checks containment against `discovery_roots` instead of the parent directory's name.

**4. Ownership and recovery of the per-dispatch TMPDIR** (plan, "Approach": "TMPDIR per dispatch"; Herziening v3 point 6).

- **Created before spawn.** When `VNX_DISPATCH_TMP_ROOT` is set, the dispatch path creates `<root>/{project}/<dispatch-id>` before the worker process exists and passes it as `TMPDIR` in `extra_env` to the claude headless lane, the provider lanes and the gate runners. If creation fails, the dispatch refuses under decision 2; it does not start with the inherited TMPDIR. The sandbox gives a claude spawn's tool commands `TMPDIR=/tmp/claude-<uid>`, whatever the lane passes (measured 2026-12-11). `CLAUDE_CODE_TMPDIR` moves Claude Code's own temp dir into the dispatch TMPDIR, and `PYTEST_DEBUG_TEMPROOT` moves pytest's `tmp_path` trees there, which were the bulk of `/tmp/claude-<uid>` (18 GB on 2026-12-11); other temp files of tool commands still land in `/tmp/claude-<uid>`. Claude builders (SV-4d) and claude gate seats (SV-4e) get both keys; a panel seat with an explicit write list gets neither, since the keys would widen its boundary. Since 2026-12-28 those other temp files follow too, through `CLAUDE_ENV_FILE` (OI-3506; ADR-100, row M1).
- **Write access.** The scope hook `scripts/hooks/pretooluse_worker_scope_enforce.py` accepts the TMPDIR of the worker's own dispatch as a second allowed write root next to `realpath(cwd)`, with the same realpath containment. Only the own dispatch's directory, never the tmp root or a sibling. Today the hook has no TMPDIR exception, and the delete rule in `scripts/lib/prompts/base_worker.md` grants no write access.
- **Normal cleanup.** The dispatch close path removes the directory after the report and the receipt are written, not before.
- **Recovery after a crash.** `orphan_sweep` owns recovery. It removes a tmp directory only when all four conditions hold:
  1. the dispatch has a terminal receipt, or is older than 24 hours without one;
  2. `live_process_groups` (`scripts/lib/dispatch_process_registry.py`) reports no live and no unmeasurable process group;
  3. the directory lies inside the resolved tmp root;
  4. the directory is not a symlink.

  An unmeasurable liveness, an unreadable receipt state or an unresolvable root is not a pass: the directory stays. Every removal is reported in the sweep result together with the evidence for each condition.

**5. Existing worktrees are not moved** (plan, "Approach": "Geen verhuizing van bestaande worktrees"; Herziening v3 points 1 and 2, and the tiebreaker's required change).

- `git worktree move` uses `rename()` and fails across the volume boundary with `EXDEV` (git 2.50.1), also within one APFS container. A move would further require rewriting every claim with its absolute `worktree_path`, a quiet window without a live worker, and a recovery path after a half-finished move.
- The tiebreaker asked for a move of clean worktrees with `git worktree add` plus `repair`, claim reconciliation, a quiet window and a rollback path. The stricter form is chosen: no move at all. No claim changes path, no quiet window is needed, and no half state can exist.
- New worktrees go to `create_root`; old ones drain in place. A clean worktree of a finished dispatch is already removed by the existing cleanup within about a day. Dirty and kept worktrees stay until their salvage, and their root stays a discovery root (decision 3) until it is empty.
- `mv` and `git worktree move` across the volume boundary are forbidden in the runbook (SV-5).

**6. Cleaners delete only inside a resolved root and only what git lists** (plan, "Symlink getoetst" and deliverable SV-3b).

- A cleaner (`orphan_sweep`, `branch_gc`, `cleanup_reviewed_worktrees`, `worktree_release`, `git_target_guard`) deletes a worktree only when both hold: its path resolves inside one of `discovery_roots`, and it appears in `git worktree list` of the project's repo.
- The existing removal guards stay in front of every delete: project identity, liveness (now fed by the git-derived registration of decision 3) and salvage.
- Symlinks are excluded: a path that is a symlink, or whose resolution leaves the root it was found under, is never followed and never deleted. Containment is checked on the resolved path. This follows the 2026-11-21 measurement, where git and VNX recorded resolved paths and the name-based checks failed silently through a symlink, and an earlier incident of 2026-11-17 in which an `--apply` cleanup deleted outside its store through a symlinked directory.
- A path that cannot be resolved, or a `git worktree list` that cannot be read, deletes nothing.

## Consequences

- **SV-1** builds `scripts/lib/worktree_location.py` (phase 2), the registry rows `VNX_WORKTREE_ROOT` and `VNX_DISPATCH_TMP_ROOT`, the storage-parent and first-use rules with both reason codes, the git-based root derivation as a helper, and `VNX_BENCH_WORKTREE_ROOT` as a caller (decisions 1 and 2). Tests: key unset, set, unreadable, storage parent missing, project directory missing.
- **SV-1c** moves the three name-based checks to the git helper (decision 3), with a test that a live worker in a worktree outside the repo gives `liveness_alive`, red on the old code.
- **SV-2** moves the creators to `create_root` (decisions 1 to 3).
- **SV-3a** moves the readers to `discovery_roots` and adds the `vnx doctor` measurement that decides when an old root drops out (decision 3).
- **SV-3b** moves the cleaners to `discovery_roots` with the rules of decision 6 and a symlink test.
- **SV-4** builds the per-dispatch TMPDIR: creation before spawn, `TMPDIR` in `extra_env`, the scope-hook write root, cleanup at close and recovery in `orphan_sweep` (decision 4).
- **SV-5** writes the runbook and activates per project (decision 5's prohibition on moves; the before/after measurement against the baseline). Before switching a project, its own scripts and tests are checked for code that walks up from a resolved worktree to the main checkout (`resolve().parents`, `parents[<n>]` on `__file__`, `find_dotenv()` / `load_dotenv()` without a path). Where such code exists, the switch waits until a fix using `git rev-parse --git-common-dir` is merged in that project. One downstream project has two such places today, tracked by its own T0. vnx-dev switches first, after SV-0 to SV-4.
- **Accepted trade-off.** Uncommitted work in a worktree on the separate volume is outside Time Machine. Two existing rules cover it: every builder commits and pushes before anything slow, and salvage of aborted work (patch, bundle, tarball) lands in the project store's `salvage` directory on the data volume, which is backed up.
- **Shared free space.** The volume sits in the same container, so the disk does not grow; the gain is that discarded work no longer stays pinned in snapshots. The 20 GB fire floor stays.
- **No schema.** No new table; ADR-007 does not apply.
- **Interaction with the builder sandbox (ADR-100, not decided here).** Track `bouwer-sandbox` makes the dispatch worktree the write boundary of an OS sandbox, and a linked worktree must also reach the shared git common dir to commit. With this ADR:
  - a worktree under `create_root` outside the repo still has its git common dir inside the main checkout's `.git`. Whatever ADR-100 grants there (its option A, `allowWrite` on objects plus the own worktree entry and ref, or option B, a per-dispatch clone) must name that path explicitly; it can no longer be reached as a subdirectory of the repo next to the worktree. The sandbox write boundary is computed from the resolved `WorktreeLocation` and git, never from `.vnx-data/worktrees`;
  - the per-dispatch TMPDIR is outside the worktree. Under a sandbox it is a second write root that has to appear in `allowWrite`, mirroring the scope-hook rule of decision 4 (own dispatch only). With `VNX_DISPATCH_TMP_ROOT` unset, temporary files go to the sandbox's own per-user temp directory instead, which outlives the dispatch and is not swept by `orphan_sweep`;
  - which of these ADR-100 adopts, and whether the sandbox overrides `TMPDIR`, is ADR-100's decision. This ADR only fixes that both locations come from the resolver and refuse instead of falling back.

## Way back

Unset `VNX_WORKTREE_ROOT` and `VNX_DISPATCH_TMP_ROOT` for the project (`vnx config unset`). New worktrees are created under `<repo>/.vnx-data/worktrees` again and builders inherit TMPDIR. The separate-volume root stays in `discovery_roots` until the doctor measurement shows it empty, so no worktree or claim there is lost.
