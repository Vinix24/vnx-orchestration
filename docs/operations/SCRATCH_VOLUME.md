# Scratch volume rollout

Move a project's dispatch, gate and pool worktrees, and its per-dispatch TMPDIR, to a volume
that Time Machine excludes. This runbook carries out
[ADR-101](../governance/decisions/ADR-101-worktree-and-scratch-location.md). Run it once per
project, in order. `<project>` is the project id.

## What removes a per-dispatch TMPDIR

- The lane's close removes the dir it created and marked as its own, after report and receipt
  (SV-4b, `7e5e689f9`, #3401; `close_dispatch_tmp` in `scripts/lib/worktree_location.py`, called
  from `scripts/lib/dispatch_envelope.py`, `scripts/lib/provider_dispatch.py`,
  `scripts/lib/claude_gate_lane.py` and, for a claude panel seat, `scripts/lib/plan_gate_panel.py`).
- When the panel kills a provider lane child (timeout), the child's close never runs. The parent
  that reaps the child's worktree removes the dir too (OI-3796); a tree that is kept, skipped or
  unresolved keeps it.
- A dir left by a crashed close is removed by `orphan_sweep` kind 4, only with proven ownership.
  The decision is written to the register (`dispatch_tmp_removed`) before the removal (SV-4c,
  `a94dfac96`, #3412; `scripts/lib/orphan_sweep.py`). A failed register write keeps the dir.
  One run removes the worktree and the dir of a crashed dispatch without a receipt (OI-3740); a
  preserved dirty worktree keeps that dir, and so does a process record that is already gone.
- The sandbox gives a claude spawn's tool commands `TMPDIR=/tmp/claude-<uid>`; neither of the two
  above removes that dir. The lane moves that `TMPDIR` to the dispatch TMPDIR with a small file,
  `<state dir>/claude_env/<dispatch-id>.sh`, passed as `CLAUDE_ENV_FILE` (OI-3506); the lane's close
  removes the file, and one that stays after a crash does no harm. `CLAUDE_CODE_TMPDIR`
  moves Claude Code's own temp dir into the dispatch TMPDIR, and `PYTEST_DEBUG_TEMPROOT` moves
  pytest's `tmp_path` trees there, which were the bulk of `/tmp/claude-<uid>` (18 GB on 2026-12-11).
  A claude builder (SV-4d) and a claude gate seat (SV-4e) get all three; a panel seat with an
  explicit write list gets none.

## 1. Preconditions

- The project's fabric contains SV-1 to SV-6. Their merge commits on `main`:

  | Step | Commit |
  |---|---|
  | SV-1 resolver | `1949220cc` (#3262) |
  | SV-1c git-derived repo checks | `2c637ac80` (#3294) |
  | SV-2 and SV-2b creators | `4746b02c2` (#3282), `3c88ed8d0` (#3304) |
  | SV-3a readers | `62784df7f` (#3284) |
  | SV-3b cleaners | `ebc7ca1dd` (#3306) |
  | SV-4 TMPDIR | `cf97b57fc` (#3305) |
| SV-3c discovery roots keep every root with a worktree or claim | `ba2ab6a0f` (#3397) |
| SV-6 upward walks resolve through git and the resolver | `f09e31184` (#3396) |
| SV-4b TMPDIR removed at close | `7e5e689f9` (#3401) |
| SV-3d one unusable claim no longer stops discovery | `98f327b49` (#3410) |
| SV-4c crash sweep for TMPDIRs | `a94dfac96` (#3412) |

  In a git checkout, `git merge-base --is-ancestor <commit> HEAD` exits 0 for each. A release
  install has no history: use a release cut after all of them.
- The engine that runs the project's nightly cleanup (`com.vnx.cleanup-reviewed-worktrees.<project>`)
  is 1.12.0 or newer, the first release with SV-3a and SV-3b. An older engine does not look at
  `VNX_WORKTREE_ROOT`, so finished worktrees on the volume are never removed, and the volume
  shares its free space with the Data volume. The launcher
  `scripts/launchd/vnx_pinned_launcher.sh` takes the engine from the project's `.vnx-version`
  pin (`scripts/lib/pinned_engine.py`); without a pin it uses the `VNX_HOME` in the job's plist.
  Show both:

  ```bash
  cat <repo>/.vnx-version
  plutil -extract EnvironmentVariables.VNX_HOME raw ~/Library/LaunchAgents/com.vnx.cleanup-reviewed-worktrees.<project>.plist
  ```

  Reloading the job is done by the `operating` role.
- The volume is mounted: `/Volumes/Werkruimte/worktrees` and `/Volumes/Werkruimte/tmp` exist.
- No dispatch, review gate, harness gate or build runs for the project (`vnx doctor`, row
  `drain:active`; confirm builds and harness gates with the project's orchestrator).

## 2. Upward-walk test

A worktree under `/Volumes/Werkruimte` never reaches the main checkout by walking up. Search the
project's own scripts and tests first:

```bash
git grep -nE 'resolve\(\)\.parents|__file__.*parents\[|\.parents\[[0-9]+\]|\.parents\b'
git grep -nE 'find_dotenv\(|load_dotenv\(\)'
git grep -nE '\.vnx-data/worktrees|dirname "\$(dir|root)"'
```

Judge every hit:

- **Harmless:** the walk stays inside the worktree. A worktree is a full checkout, so tracked
  files are there. For a file `k` path components deep, `parents[k-1]` is the repo root.
- **Breaking:** the walk leaves the worktree to reach the main checkout, its `.env`, its
  `.vnx-data` or a sibling directory. This includes a search for an untracked file (`.env`,
  `.vnx-version`, `.vnx/bin/vnx`) and a check that recognises a worktree by the path name
  `.vnx-data/worktrees`.

A project with a breaking hit is switched only after its fix (find the main checkout with
`git rev-parse --git-common-dir`) is merged. Record the outcome in the status table.

## 3. Switch

Run from the project root. Keep the single quotes: `{project}` is filled in by the resolver.

```bash
vnx config set VNX_WORKTREE_ROOT '/Volumes/Werkruimte/worktrees/{project}' --project-id <project> --reason "scratch volume rollout"
vnx config set VNX_DISPATCH_TMP_ROOT '/Volumes/Werkruimte/tmp/{project}' --project-id <project> --reason "scratch volume rollout"
vnx config get VNX_WORKTREE_ROOT --project-id <project>
vnx config get VNX_DISPATCH_TMP_ROOT --project-id <project>
```

Both reads must show the value just set. The resolver never falls back when a set key cannot be
honoured:

| Reason code | Meaning | Action |
|---|---|---|
| `worktree_root_parent_missing` | The part before `{project}` does not exist | Mount the volume |
| `worktree_root_unreadable` | Configuration unreadable, value not absolute, or an invalid id | Fix the configuration |

## 4. First proof

1. Fire one dispatch. While it runs, `git worktree list` shows its worktree under
   `/Volumes/Werkruimte/worktrees/<project>/`.
2. Run one review gate. While it runs, its worktree shows under the same root.
3. While the dispatch runs, `/Volumes/Werkruimte/tmp/<project>/<dispatch-id>` exists.
4. After its report and receipt, the lane's close has removed the directory. After a crash,
   `orphan_sweep` can remove it (see "What removes a per-dispatch TMPDIR"), but it does not run by
   itself: somebody has to start `scripts/orphan_sweep.py`.
5. Before the nightly run, list the dispatch worktrees on the volume:
   `git -C <repo> worktree list | grep <volume worktree root>`. After the run, every one of them is
   named in the last run of `/tmp/vnx-cleanup-reviewed-worktrees-<project>.log` (launchd appends each
   run), on a line `[SAFE_TO_RELEASE] <dispatch-id> (...)` or `[BLIJFT_STAAN] <dispatch-id> (...)`.
   A worktree on the volume that the last run does not name means the job's engine does not see the
   volume. With no worktree on the volume at run time, the check says nothing: repeat it after the
   next build. Do not compare the `N worktree(s) uit de inventaris gevonden` count with a dry run:
   the job runs with `--apply` and logs N before it removes anything.

## 5. Before and after measurement

Done by the `operating` role. Measure before the switch and again after a Time Machine backup has
thinned the older snapshot:

```bash
df -k /System/Volumes/Data
diskutil info /System/Volumes/Data | grep 'Container Free Space'
```

Compare `df` or Container Free Space. Never use the purgeable value: it understated the effect by
more than half. Baseline of 2026-11-21/22: data used 437.3 GB to 365.5 GB, container free
22.2 GB to 94.2 GB.

vnx-dev, measured by `operating`: Container Free Space 18.6 GB before (2026-12-11T21:48:40Z) and
37.4 GB after (2026-12-12T03:18:13Z). Nearly all of it is the thinned Time Machine snapshot of
2026-12-11 (19.0 GB), so this does not isolate the effect of the switch. Next project: take the
"after" value only when the older snapshot is gone (`tmutil listlocalsnapshots /`), and note what
else was deleted in between.

## Rollback

First let running work finish and cleanup remove the finished worktrees on the volume. Then:

```bash
vnx config unset VNX_WORKTREE_ROOT --project-id <project> --reason "scratch volume rollback"
vnx config unset VNX_DISPATCH_TMP_ROOT --project-id <project> --reason "scratch volume rollback"
```

New worktrees go to `<repo>/.vnx-data/worktrees` again and builders inherit TMPDIR. Worktrees
still on the volume stay on disk and in `git worktree list`. Since SV-3c, `discovery_roots`
(`resolve_worktree_location` in `scripts/lib/worktree_location.py`) keeps the create root, the
repo default and every other root that still holds a registered worktree or a claim, so readers
and cleaners still find them and drain them in place. A root that is or contains the main checkout
refuses. One unusable claim file does not stop discovery; it is listed and its worktree stays
protected (SV-3d). Once a root holds no worktree and no claim it drops out; `vnx doctor`, row
`worktrees:roots`, shows when.

Dispatch teardown follows the `worktree_path` in the dispatch claim when the root of now gives
another path (OI-3738). Outside that root, `delete_refusal` must allow the delete and the folder
must be named `dispatch-<id>`; otherwise the tree and the claim stay, with one warning. The same
holds when the folder that held the tree cannot be read (volume not mounted).

The `wt-<name>` trees of `scripts/vnx_worktree_setup.sh` are found the same way: `path`, `list`,
`remove`, `vnx merge-preflight` and `vnx finish-worktree` ask `git worktree list`, so a tree under an
old root is still found. The setting only decides where a new tree goes. A name registered in two
places is refused, with both paths; a registered tree without its folder is not found, and `list`
marks it `(folder is gone)`.

**Never use `mv` or `git worktree move` across the volume boundary.** Existing worktrees drain in
place.

## When an old root may drop out

`vnx doctor`, row `worktrees:roots` (SV-3a), counts worktrees and claims per old root. A root may
drop only when it reads `may drop`: zero worktrees and zero claims. A failed row is not a zero.

## Status per project

| Project | State | Upward-walk test |
|---|---|---|
| vnx-dev | Switched 2026-12-11 (SV-5b); measured 2026-12-12; cleanup job reload open (OI-3346) | 9 breaking lines fixed by SV-6 (#3396); rescan at `a94dfac96`: none breaking |
| mission-control | Not switched | Not run yet |
| sales-copilot | Not switched | Not run yet |
| SEOcrawler_v2 | Waits for its OI-658 fix | Two known breaking walks (OI-658) |

### vnx-dev scan (`scripts/`, `bin/`, `vnx_cli/`, `tests/`, at `91cb90441`)

History: SV-6 (#3396) fixed every breaking hit below.

- `resolve().parents` or `parents[...]` on `__file__`: 734 lines, 1 breaking.
- `find_dotenv(` and `load_dotenv(`: no calls in code that runs (only benchmark task text).
- Walks through a variable (`TESTS_DIR.parents[n]`): 5 breaking lines.
- Ancestor loops: they look for tracked entries (`.git`, `.vnx-project-id`, `.vnx`,
  `pyproject.toml`) or start outside a worktree, except `load_dispatch.py` (2 breaking lines).
  `.vnx/bin/vnx` and `.vnx-version` searches are harmless here: the main checkout has neither.
- Path-name checks on `.vnx-data/worktrees`: 1 breaking line. The hook shim and the T0 guard are
  covered by the git-based second check in `hook_coverage`.

Files that held the breaking hits:

- `tests/test_dashboard_sync.py`
- `tests/test_report_parser_dispatch_identity.py`
- `tests/test_error_contracts.py`
- `tests/test_result_contract_as06.py`
- `tests/test_cli_json_output.py`
- `tests/test_generate_t0_brief_error_contracts.py`
- `scripts/load_dispatch.py` (two lines)
- `scripts/commands/t0_role_audit.sh`
