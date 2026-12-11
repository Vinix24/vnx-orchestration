# Scratch volume rollout

Move a project's dispatch, gate and pool worktrees, and its per-dispatch TMPDIR, to a volume
that Time Machine excludes. This runbook carries out
[ADR-101](../governance/decisions/ADR-101-worktree-and-scratch-location.md). Run it once per
project, in order. `<project>` is the project id.

## Known gaps in the current code

Read these before switching.

- **A per-dispatch TMPDIR is created but never removed.** SV-4 shipped creation only. Neither the
  close path nor `orphan_sweep` deletes it (ADR-101 decision 4 asks for both). With
  `VNX_DISPATCH_TMP_ROOT` set, directories pile up until removed by hand.
- **Unsetting `VNX_WORKTREE_ROOT` drops the volume root from `discovery_roots`.** The resolver
  returns only the create root and `<repo>/.vnx-data/worktrees` (ADR-101 "Way back" expects the
  volume root to stay). See "Rollback".

## 1. Preconditions

- The project's fabric contains SV-1 to SV-4. Their merge commits on `main`:

  | Step | Commit |
  |---|---|
  | SV-1 resolver | `1949220cc` (#3262) |
  | SV-1c git-derived repo checks | `2c637ac80` (#3294) |
  | SV-2 and SV-2b creators | `4746b02c2` (#3282), `3c88ed8d0` (#3304) |
  | SV-3a readers | `62784df7f` (#3284) |
  | SV-3b cleaners | `ebc7ca1dd` (#3306) |
  | SV-4 TMPDIR | `cf97b57fc` (#3305) |

  In a git checkout, `git merge-base --is-ancestor <commit> HEAD` exits 0 for each. A release
  install has no history: use a release cut after all of them.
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
4. After its report and receipt, the directory is still there (see "Known gaps"). Remove it by
   hand, only for a dispatch with a receipt and no live process.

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

## Rollback

First let running work finish and cleanup remove the finished worktrees on the volume. Then:

```bash
vnx config unset VNX_WORKTREE_ROOT --project-id <project> --reason "scratch volume rollback"
vnx config unset VNX_DISPATCH_TMP_ROOT --project-id <project> --reason "scratch volume rollback"
```

New worktrees go to `<repo>/.vnx-data/worktrees` again and builders inherit TMPDIR. Worktrees
still on the volume stay on disk and in `git worktree list`, but readers and cleaners that use
`discovery_roots` no longer find them, and `vnx doctor` does not measure that root. List them
with `git worktree list`, salvage uncommitted work, then `git worktree remove` each one.

**Never use `mv` or `git worktree move` across the volume boundary.** Existing worktrees drain in
place.

## When an old root may drop out

`vnx doctor`, row `worktrees:roots` (SV-3a), counts worktrees and claims per old root. A root may
drop only when it reads `may drop`: zero worktrees and zero claims. A failed row is not a zero.

## Status per project

| Project | State | Upward-walk test |
|---|---|---|
| vnx-dev | Waits for a fix of the breaking hits below | 9 breaking lines, see below |
| mission-control | Not switched | Not run yet |
| sales-copilot | Not switched | Not run yet |
| SEOcrawler_v2 | Waits for its OI-658 fix | Two known breaking walks (OI-658) |

### vnx-dev scan (`scripts/`, `bin/`, `vnx_cli/`, `tests/`, at `91cb90441`)

- `resolve().parents` or `parents[...]` on `__file__`: 734 lines, 1 breaking.
- `find_dotenv(` and `load_dotenv(`: no calls in code that runs (only benchmark task text).
- Walks through a variable (`TESTS_DIR.parents[n]`): 5 breaking lines.
- Ancestor loops: they look for tracked entries (`.git`, `.vnx-project-id`, `.vnx`,
  `pyproject.toml`) or start outside a worktree, except `load_dispatch.py` (2 breaking lines).
  `.vnx/bin/vnx` and `.vnx-version` searches are harmless here: the main checkout has neither.
- Path-name checks on `.vnx-data/worktrees`: 1 breaking line. The hook shim and the T0 guard are
  covered by the git-based second check in `hook_coverage`.

| Breaking hit | What it reaches |
|---|---|
| `tests/test_dashboard_sync.py:23` | `parents[3]`: the `.vnx-data` of the main checkout, on the volume the shared `worktrees` directory |
| `tests/test_report_parser_dispatch_identity.py:15` | `TESTS_DIR.parents[3]`: the main checkout, on the volume `/Volumes/Werkruimte` |
| `tests/test_error_contracts.py:15` | same |
| `tests/test_result_contract_as06.py:14` | same |
| `tests/test_cli_json_output.py:12` | same, and reads `.claude/skills` there |
| `tests/test_generate_t0_brief_error_contracts.py:13` | `TESTS_DIR.parents[2]`: above the worktree |
| `scripts/load_dispatch.py:41` | `.vnx-data/state` of the main checkout; on the volume a cwd-relative path |
| `scripts/load_dispatch.py:53` | `.vnx-data/dispatches`, same |
| `scripts/commands/t0_role_audit.sh:536` | a worker pane on the volume is no longer skipped and is listed as a T0 |
