# worktree-opruiming-structureel: Finished worktrees are removed safely

One read-only inventory lists every fabric worktree, and every removal goes through one guard that holds the slot and rechecks HEAD and a clean status. Dirty or unpushed work is salvaged and verified before removal, only when asked. A gate seat's provider worktree is reaped when its child is killed, and merged local dispatch branches can be removed.

## How

Dry-run by default: `python3 scripts/cleanup_reviewed_worktrees.py --repo-root <repo>`; add `--apply` to release, `--max-age-days N`, `--include-dirty` to salvage first, `--all` for the inventory. Branches: `python3 scripts/lib/branch_gc.py [--apply]`. Flags: `--help` on each. See [scratch volume](../operations/SCRATCH_VOLUME.md).

## Rules of the nightly sweep

- The pull requests that contain HEAD are looked up by commit, next to the branch name (not for gate trees). An open one keeps the tree, as does a failed or unreadable reply; a merged one is proof; an empty reply is no proof. On commit proof the local branch is deleted only when the remote provably holds HEAD.
- Untracked and ignored regular files directly in `.vnx/report/` or `.vnx/pr/` do not make a tree dirty. They are archived to `<data root>/salvage/lane-files/<tree>/` (unless the same bytes are in `unified_reports/`) and the tree is removed without `--force`. A failed archive or an unmeasurable file list keeps the tree, as does any untracked or ignored file that the last measurement, taken right before `git worktree remove`, finds in those two directories. Limit: a process can still write an ignored file between that measurement and git's own delete, and git deletes it; against that the guard has only the liveness check and the held occupancy slot.
- An untracked symlink that resolves inside the repo (such as `frontend/node_modules -> <checkout>/frontend/node_modules`) does not make a tree dirty. It is unlinked right before `git worktree remove` (without `--force`); the target is never touched, and nothing is archived. The report names each removed link with its link text (`removed_links`), and a failed removal puts it back. A link that points outside the repo, that changed or became a file or directory after the evaluation, or that sits directly in `.vnx/report/` or `.vnx/pr/`, keeps the tree.
- The sweep takes only trees the fabric made: the bench trees, and in a worktree root the names `dispatch-*`, `gate-*` and `pool-*`. Any other name there, such as the `wt-<name>` feature worktree of `vnx_worktree_setup.sh`, is listed by `--all` as `[other/external]` and never released.
- The guard keeps its own rule for a tree of inventory kind `other`, which the sweep no longer hands it: a tree whose directory names no dispatch uses the id of its `dispatch/<id>` branch for the occupancy slot. Without such a branch it is removed only when it is older than `VNX_WORKTREE_UNOWNED_MIN_AGE_DAYS` (default 3) and `lsof` finds no working directory or open file inside it, measured again under the repository lock. An unmeasurable age, a missing `lsof`, a timeout, text on stderr or another exit code than the plain "nothing found" keeps the tree. Limit: without root `lsof` sees only processes of the current user. Pool, bench and gate trees do not take this route.
- A full `--apply` run writes the health beacon `worktree_cleanup`; `fail` means nothing was released while the number of trees that belong to no open PR grew (a worktree of an open PR does not count), or the run could not measure.

## Modules

- [Git-grounded reconcile](../modules/git-grounded-reconcile.md)
- [Pool](../modules/pool.md)

## Pull requests

Track closed: 2026-11-05 (UTC).

[#2213](https://github.com/Vinix24/vnx-orchestration/pull/2213), [#2212](https://github.com/Vinix24/vnx-orchestration/pull/2212), [#2280](https://github.com/Vinix24/vnx-orchestration/pull/2280), [#2311](https://github.com/Vinix24/vnx-orchestration/pull/2311), [#2299](https://github.com/Vinix24/vnx-orchestration/pull/2299), [#2320](https://github.com/Vinix24/vnx-orchestration/pull/2320), [#2331](https://github.com/Vinix24/vnx-orchestration/pull/2331), [#2341](https://github.com/Vinix24/vnx-orchestration/pull/2341), [#2349](https://github.com/Vinix24/vnx-orchestration/pull/2349), [#2354](https://github.com/Vinix24/vnx-orchestration/pull/2354).
