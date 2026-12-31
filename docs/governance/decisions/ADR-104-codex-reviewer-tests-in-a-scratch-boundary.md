# ADR-104 - The codex review seat runs the PR's tests in a per-run scratch boundary

**Status:** Accepted 2026-12-09 (track `bouwer-sandbox`, OI-3215, dispatch `dlv-817443c9aa78`). **Amends:** ADR-100 decision 4, for the codex review seat only; ADR-100 is not edited. **Cross-refs:** ADR-100, ADR-101 decision 4.

## Context
Since S5 (#3286) every codex review starts with `codex exec --json --sandbox read-only`. The review prompt still tells codex to run the PR's tests (OI-2591). Under read-only no directory is writable, so pytest dies in conftest's `mkdtemp` with `FileNotFoundError: No usable temporary directory found`. On 2026-12-09 the seat passed four times with `rerun_required: true` and "Tests remain unverified" (OI-3215, PR #3322). ADR-100 decision 4 refused `workspace-write` for reviewers because, under the operator's `~/.codex/config.toml`, it had network and `gh` (Q10).

With `exclude_tmpdir_env_var=false` the operator's own `$TMPDIR` is writable, so `true` is required. The command-line `network_access=false` wins over `network_access = true` in the operator's file, which is never edited. Measured 2026-12-09, codex-cli 0.175.0, no model call, `codex sandbox -c ... -- <cmd>`:

| Policy | mkdtemp in scratch | write `$HOME` / repo / `/tmp` / operator `$TMPDIR` | network (curl github.com) | `gh auth token` | read `~/.codex/auth.json` |
|---|---|---|---|---|---|
| read-only (before this ADR) | fails (OI-3215) | refused | refused | refused | readable |
| workspace-write, cwd = per-run scratch, `network_access=false`, `exclude_slash_tmp=true`, `exclude_tmpdir_env_var=true` | OK | refused / refused / refused / refused | refused | refused | readable |
| the same three keys, cwd = a git checkout (writable, its `.git` refused), `writable_roots=["<scratch>"]` | OK | refused / main checkout refused / refused / not measured | refused | refused | not measured |

## Decision
1. **The codex review seat may run the PR's tests**, inside one per-run scratch directory. Reviewers other than the codex gate seat, and `codex_wrapper.codex_exec`, keep `--sandbox read-only` and do not run tests.
2. **One function builds the argv.** `codex_review_argv.codex_review_argv_prefix(scratch)` is the only way to get `workspace-write`. It returns `--sandbox workspace-write -c sandbox_workspace_write.writable_roots=["<scratch>"] -c sandbox_workspace_write.network_access=false -c sandbox_workspace_write.exclude_slash_tmp=true -c sandbox_workspace_write.exclude_tmpdir_env_var=true`. The cwd stays the gate worktree, so codex reads the PR head and runs its tests there; without a gate worktree (no cwd, or the main checkout) the review does not start. No scratch means `--sandbox read-only`. A scratch that is relative, missing, a symlink or not a directory raises `ValueError`.
3. **The scratch directory is fresh per run:** mode 0700, created under the ADR-101 `VNX_DISPATCH_TMP_ROOT` (`<root>/<project>/review-scratch`) when configured, else `~/.vnx-review-scratch`. It is refused when inside the PR worktree or the main checkout, and never under the operator's `$TMPDIR`. It is removed when the run ends, on success, non-zero exit, timeout and spawn error. A failed removal is retried after making the tree writable (a directory without owner read is repaired only where the platform has a chmod that does not follow symlinks); if that fails too the run log names `scratch_left: <path>` and the review's result stands. If it cannot be made, the review does not start (`subprocess_error`); it does not fall back silently.
4. **Spawn env:** `TMPDIR=<scratch>` and `PYTHONDONTWRITEBYTECODE=1`, next to `VNX_REVIEW_PYTHON`. The prompt's pytest command already has `-p no:cacheprovider`.

## Consequences
Compared with read-only the reviewer gains writing in the scratch and in the gate's own throwaway checkout of the PR head; its `.git`, the main checkout, `$HOME` and `/tmp` stay refused. Reading is not wider. **Still open:** `~/.codex/auth.json` stays readable, as under read-only. The PR's tests are now executed code on the operator's account; an escape from the sandbox inherits everything. They can rewrite the checkout, including the gate's `AGENTS.md`, and the ADR-102 re-ask runs in that same checkout. Since OI-3226 the gate records a sha256 (or absence) of each instruction file and does not re-ask when one differs: the calibration books `refused:instructions_changed` and the first run's result stands. The argv has not started a real review yet. OI-3215 closes only when a real codex review after the merge shows a report that runs pytest without "No usable temporary directory".

## Amendment 23 December 2026: read deny for restricted roots
When the content boundary file names roots, a codex review starts with a permission profile instead of `--sandbox`. The write boundary is the same, the network stays off, and every root of the file is on `deny`. With no root to deny the argv is unchanged.

- **Proof before each start.** `codex_review_argv.require_read_deny` does one `codex sandbox` run with that profile, right before the start, with the same cwd and environment. A deny that cannot be built or is not proven starts nothing: the run ends as `read_deny_unavailable`, without a verdict.
- **Why the profile is on the command line with `-c`.** In codex 0.177.0 `default_permissions` from `-c` wins over a `sandbox_mode` in the user's config file, while a profile in a config file loses to it. Next to `--sandbox` a profile is ignored, so the two are never combined.
- **Not covered.** The project files of `review_read_deny` are denied in the checkout under review, the main checkout and every linked worktree (ADR-100), but git objects of the checkout itself stay readable: a file that must not be read has to leave the repository. MCP servers and connectors have their own controls.

Decision 2 is unchanged.

## Amendment 23 December 2026 (2): no MCP servers, apps and plugins
An MCP server is a process that codex starts beside its sandbox, so neither the write boundary nor the read deny binds it. A reviewer needs none, so every codex review start carries `--disable plugins`, `--disable apps`, a `projects` override that marks the checkout untrusted, and `mcp_servers.<name>.enabled=false` for each server codex lists.

- **Proof before each start.** `codex_review_argv.closed_review_argv` reads the names with `codex mcp list --json`, lists again with the exact options of the start, and then calls `require_read_deny`. An enabled server or an unusable listing starts nothing: `connectors_not_closed`, without a verdict. The built argv holds a key codex refuses to start on; only this function removes it.
- **Measured, codex-cli 0.177.0, no model call, in a temporary `CODEX_HOME`.** The options leave no server enabled, also not one from the checkout's `.codex/config.toml`, in a linked worktree and in a subdirectory. The user's `hooks.json` stays loaded and keeps its trust; hooks of the checkout and of plugins do not load.
- **What the review loses.** codex loads no `AGENTS.md` from an untrusted checkout, so the gate's own file is not read, and neither is one from the pull request. The review prompt carries the same rules.
- **Limit.** This covers a review start, not a codex session a person opens. `codex mcp list` does not show app connectors: for those the proof is the option itself. No real review has run with these options yet.

## Amendment 23 December 2026 (3): private folders and the shared temp folder
A codex review that starts with the profile also may not read the private paths of `claude_sandbox.deny_read_paths()` (one list, shared with the builder and the text-rule seats) and the shared temp folder `/private/tmp/claude-<uid>`. The checkout, its git common dir and the scratch keep their rows below a private folder; a checkout in the shared temp folder is refused with `read_deny_unavailable`. A private folder that is absent or cannot be listed stays denied and stops nothing. Measured 23 December 2026 with `codex sandbox`, no model call: with these rows `git log`, `git diff`, `rg` and 224 tests passed in the checkout, and the denied folders gave `Operation not permitted`. Added later that day, not part of that measurement: a seat is also denied the private-names list, which that list leaves open for a builder (`claude_sandbox.seat_deny_read_paths()`).
**Still open:** this is a deny list, so every other file of the home directory stays readable. When the boundary file is absent or denies nothing, codex still starts with `--sandbox` and none of these rows.
