# ADR-104 - The codex review seat runs the PR's tests in a per-run scratch boundary

**Status:** Accepted 2026-12-09 (track `bouwer-sandbox`, OI-3215, dispatch `dlv-817443c9aa78`).

**Amends:** ADR-100 decision 4, for the codex review seat only. ADR-100 is not edited.

**Cross-refs:** ADR-100, ADR-101 decision 4.

## Context

Since S5 (#3286) every codex review starts with `codex exec --json --sandbox read-only`. The review prompt still tells codex to run the PR's tests (OI-2591). Under read-only no directory is writable, so pytest dies in conftest's `mkdtemp` with `FileNotFoundError: No usable temporary directory found`. On 2026-12-09 the seat passed four times with `rerun_required: true` and "Tests remain unverified" (OI-3215, PR #3322).

ADR-100 decision 4 refused `workspace-write` for reviewers because, under the operator's `~/.codex/config.toml`, it had network and `gh` (Q10).

Measured 2026-12-09, codex-cli 0.175.0, no model call, `codex sandbox -c ... -- <cmd>`:

| Policy | mkdtemp in scratch | write `$HOME` / repo / `/tmp` / operator `$TMPDIR` | network (curl github.com) | `gh auth token` | read `~/.codex/auth.json` |
|---|---|---|---|---|---|
| read-only (before this ADR) | fails (OI-3215) | refused | refused | refused | readable |
| workspace-write, cwd = per-run scratch, `network_access=false`, `exclude_slash_tmp=true`, `exclude_tmpdir_env_var=true` | OK | refused / refused / refused / refused | refused | refused | readable |

With `exclude_tmpdir_env_var=false` the operator's own `$TMPDIR` is writable, so `true` is required. The command-line `network_access=false` wins over `network_access = true` in the operator's file, which is never edited.

## Decision

1. **The codex review seat may run the PR's tests**, inside one per-run scratch directory. Reviewers other than the codex gate seat, and `codex_wrapper.codex_exec`, keep `--sandbox read-only` and do not run tests.
2. **One function builds the argv.** `codex_review_argv.codex_review_argv_prefix(scratch)` is the only way to get `workspace-write`. It returns `--sandbox workspace-write --cd <scratch> --skip-git-repo-check -c sandbox_workspace_write.network_access=false -c sandbox_workspace_write.exclude_slash_tmp=true -c sandbox_workspace_write.exclude_tmpdir_env_var=true`. The scratch is no git repository, and codex-cli 0.175.0 then refuses to start (`Not inside a trusted directory and --skip-git-repo-check was not specified.`). No scratch means `--sandbox read-only`, without that flag. A scratch that is relative, missing, a symlink or not a directory raises `ValueError`.
3. **The scratch directory is fresh per run:** mode 0700, created under the ADR-101 `VNX_DISPATCH_TMP_ROOT` (`<root>/<project>/review-scratch`) when configured, else `~/.vnx-review-scratch`. It is refused when inside the PR worktree or the main checkout, and never under the operator's `$TMPDIR`. It is removed when the run ends, on success, non-zero exit, timeout and spawn error. If it cannot be made, the review does not start (`subprocess_error`); it does not fall back silently.
4. **Spawn env:** `TMPDIR=<scratch>` and `PYTHONDONTWRITEBYTECODE=1`, next to `VNX_REVIEW_PYTHON`. The prompt's pytest command already has `-p no:cacheprovider`. The worktree is not writable; codex runs tests from it.

## Consequences

- Compared with read-only the reviewer gains one capability: writing in its own scratch. Reading is not wider.
- **Still open:** `~/.codex/auth.json` stays readable, as under read-only. The PR's tests are now executed code on the operator's account, inside this boundary; an escape from the sandbox inherits everything. `--cd`, `-c key=value`, `skip-git-repo-check` and the refusal text were checked with `strings` on the codex-cli 0.175.0 binary; the argv has not started a real review yet.
- OI-3215 closes only when a real codex review after the merge shows a report that runs pytest without "No usable temporary directory".
