# ADR-100 - Builder sandbox

**Status:** Proposed 2026-12-02 (track `bouwer-sandbox`, deliverable S2, dispatch `dlv-3841ced36ef3`).
**Date:** 2026-12-02
**Decided by:** plan v2 of track `bouwer-sandbox` (gitignored, not in the repo), section "Approach" and "Versie 2", and the S1 measurement (see References). Every statement below about what a sandbox does cites a question of that measurement as `Q<n>`; nothing rests on documentation alone.
**Cross-refs:** ADR-101 (worktree and scratch location; it fixes that the write boundary comes from the resolved `WorktreeLocation`, not from a path name), ADR-087 (one configuration surface), ADR-063 (unknown is never zero). Threat model: `docs/governance/THREAT_MODEL.md`.

## Context

The boundary around a builder today is the operator's OS user, not the dispatch worktree. A builder that acts outside its task, through prompt injection or a defect, can do what the operator can do.

- **Claude lanes** (`claude_headless`, `claude_subprocess`, the deepseek and glm harness lanes) have no OS sandbox. They run with `--permission-mode acceptEdits`, a tool allow-list that holds `Bash`, `Bash(git:*)` and `Bash(gh:*)` (`scripts/lib/worker_permissions.py:70`) and a PreToolUse scope hook. `scripts/lib/permission_harness_map.py:30-48` marks filesystem read and deny DEGRADED and, for the harness lanes, hooks UNSUPPORTED.
- **codex** builds with `--dangerously-bypass-approvals-and-sandbox` (`scripts/lib/provider_spawns/codex_spawn.py`, `_build_cmd`). Its docstring assumes read-only is the default without a flag, but the operator's `~/.codex/config.toml` sets `sandbox_mode = "danger-full-access"`, so the gate reviewer runs unsandboxed too.
- **kimi** runs with `--yolo` and has no path scope (`permission_harness_map.py`, `_KIMI`).
- **The builder publishes.** The dispatch footer says "PUSH and CREATE PR", so the builder needs the operator's GitHub credentials. The lane can already publish without it: `pr_enforcement._push_branch` (`scripts/lib/pr_enforcement.py:1202`) and `gh_pr_ensure.ensure_pr` (`scripts/lib/gh_pr_ensure.py:91`), called from the envelope (`scripts/lib/dispatch_envelope.py:256`).

Claude Code 2.1.334 ships an OS sandbox for Bash (`sandbox-exec` on macOS), switchable through `--settings`, the seam `autoCompactWindow` already uses. codex has `--sandbox read-only|workspace-write`. The S1 measurement ran both on this machine. Rule of the track: **every builder and reviewer lane runs in an OS sandbox whose write boundary is the dispatch worktree, or the lane refuses. There is no `warn` mode.**

## Decision

**1. Claude lanes: one sandbox configuration, passed with `--settings` on every claude spawn** (Q0, Q3, Q4, Q5, Q7, QE).

- `sandbox.enabled: true`, `sandbox.failIfUnavailable: true`, `sandbox.allowUnsandboxedCommands: false`.
- **Secrets from the environment: `sandbox.credentials.envVars`, never `credentials.env`.** Claude Code accepts `env` without an error and does nothing with it: the canary stayed visible under `env` (Q0) and was hidden under `envVars` with `mode: deny` (QE). Because a wrong key fails silently, the lane builds the block from one function and a test asserts the key name. `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` is not a substitute: the canary stayed visible with it (QE). The deny list is a fixed set of names (`GH_TOKEN`, `GITHUB_TOKEN`, provider keys, the App key variables) plus every variable in the lane's own environment whose name looks like a credential. The lane passes no `GH_TOKEN`, provider key or App key to the worker process beyond what the claude process itself needs; that process sits outside the sandbox (Q7).
- **`filesystem.denyRead`:** `~/.codex`, `~/.config/gh`, `~/.ssh`, the credential directories of both claude accounts, `~/.vnx-data` and **`~/Library/Keychains`**. Q3: `denyRead` stops Bash from reading `~/.codex/auth.json`. Q4: without `~/Library/Keychains` the keychain answers (`security find-generic-password` printed 0 under the base settings); with it the call prints 44. `gh auth token` fails once `~/.config/gh` is denied (Q4).
- **The same paths as permission deny rules on Read, Edit and Write**, passed as `--disallowedTools 'Read(<path>/**)'` and the Edit and Write equivalents. Q5: `denyRead` alone does not cover the Read tool (a stand-in file was read in full); the permission deny rule did. Q5 measured the Read tool only; the Edit and Write rules use the same mechanism and S7 must prove them.
- **Write boundary (`allowWrite`)** is the dispatch worktree plus the per-dispatch `TMPDIR` of ADR-101 decision 4, both taken from the resolved `WorktreeLocation` and from `git rev-parse --git-common-dir`, never from the string `.vnx-data/worktrees`. Q6: pytest runs in the worktree under the base settings.
- **Network for Bash: `allowedDomains: []`.** The lane publishes (decision 3), so the builder needs no host. Q7: an empty list blocks github.com and the model call still answers, because the sandbox wraps Bash and not the claude process. Consequence, accepted: a listed host is the only way through (pypi.org is blocked when only github.com is listed, Q7), so a builder cannot install packages; dependencies must already be in the environment.
- **`Bash(gh:*)` leaves the worker allow-list** (`scripts/lib/worker_permissions.py:70`); a builder has no `gh` anyway without `~/.config/gh` (Q4).
- The harness lanes get the same block. That `--settings` with a `sandbox` key is honoured by the harness config seam (`harness_config_dir.py`, which refuses a hooks block) was not measured; S4 proves it per harness lane and the lane refuses if the proof fails.

**2. The shared git common dir: option A, plus a ref check outside the sandbox** (Q1, Q2).

Measured under the base settings in a linked worktree: `git add` and `git commit` work (Q1); `hooks/`, `config` and `worktrees/<other>` are refused with `Operation not permitted`; `refs/heads` stays writable, so `git branch` and `git update-ref` succeed (Q2). Option B, a clone per dispatch with alternates, would remove the writable refs but costs a change to `create_dispatch_worktree` and its own deliverable (S3b).

Decision: **option A**. The refused parts are the ones that run code or redirect git (hooks, config), and the measurement shows the sandbox already protects them. The writable part is refs. The lane closes that gap after the run, outside the sandbox:

- before spawn it records every ref (`git for-each-ref`) and the worktree HEAD;
- after the run, before any publish, it compares: only `refs/heads/dispatch/<id>` may differ, and the commit it publishes is the pinned one (S3);
- any other moved, created or deleted ref fails the dispatch with reason `refs_tampered`, nothing is published, and the recorded values are restored by the lane.

**Residual risk of A, named:** during the run a builder can move or create any local ref, including `main`, and the lane notices only afterwards. The sandbox does not limit which ref (Q2; a throwaway ref was moved). What the check cannot cover: another process that acts on the moved ref during the run. The trigger to move to option B is a probe result (S7) that shows a moved ref escaping the check, or a worktree root under ADR-101 that makes the common-dir grant of A unreachable (Q1 and Q2 were measured in a throwaway worktree of this repo, not under an ADR-101 root outside it; S4 repeats them there).

**3. The lane pushes and opens the PR; the builder only commits** (Q4, Q7).

A sandboxed builder has no `gh` (Q4) and no network to github.com (Q7), and under `~/Library/Keychains` in `denyRead` also no credential helper. Publishing therefore moves into the lane (S3): the envelope pushes the pinned commit with an explicit refspec `<sha>:refs/heads/dispatch/<id>`, with `core.hooksPath` set to an empty trusted directory and without `credential.helper` or `url.*.insteadOf` read from worktree or common-dir config, then opens or updates the PR through `gh_pr_ensure.ensure_pr`. Title and body come from a fixed file in the worktree and are untrusted data: passed to `gh` as files, never through a shell. `ensure_pr` is idempotent, so a rerun after a lost response finds the same PR. The footer changes from "PUSH and CREATE PR" to "COMMIT; the lane pushes". S3 lands before any sandboxed builder lane (S4, S5).

**4. codex** (Q9, Q10, QE).

- **Reviewer: `--sandbox read-only` on every invocation**, in `gate_runner.py` and `codex_spawn.py`. Q9 and Q10: the command-line flag wins over `sandbox_mode = "danger-full-access"` in `~/.codex/config.toml` (read-only refused `touch`; workspace-write refused the commit). The operator's file is never edited.
- **Reviewers do not run tests.** Q9: under read-only `touch` is refused and pytest stops inside pytest's own configuration step, before any test runs (no deny text was printed, so the exact cause is not established). A review is a reading of the diff; the test verdict is CI's. A reviewer that must run code would need workspace-write, which Q10 shows exposes credentials (below); that mode is not granted to reviewers. What read-only does not stop is **not measured**: reading `~/.codex/auth.json`, the keychain and the network under read-only were not probed (Q9 covers pytest and `touch` only). S5 measures them before the reviewer lane is called sandboxed against a hostile diff; until then the threat model treats a read-only reviewer as able to read.
- **Builder: not admitted. `--dangerously-bypass-approvals-and-sandbox` is removed and the codex build route refuses with `lane_unsandboxed`.** Q10: `--sandbox workspace-write` cannot commit in a linked worktree (`index.lock` under `.git/worktrees/<wt>` is refused), also with `--add-dir <git-common-dir>`. Worse, under the operator's configuration workspace-write is not a credential boundary: `~/.codex/auth.json` is readable, `gh auth token` works, github.com answers 200 (`[sandbox_workspace_write] network_access = true`) and the environment canary is visible (Q10, QE). The default builder is claude sonnet, so refusing costs no capacity. **Condition to re-admit codex as builder:** a configuration, proven by the S7 probe, in which workspace-write has the network off, the auth file and `gh` unreadable, and the commit made by the lane after the run (the same trusted-git step as decision 3) instead of by the sandboxed process. Whether `-c sandbox_workspace_write.network_access=false` on the command line overrides the file was not measured and is the first thing S5 tries.

**5. kimi is refused as a builder and as an executable reviewer seat, reason `lane_unsandboxed`** (S6). kimi runs with `--yolo`, has no path scope and no sandbox (`permission_harness_map.py`, `_KIMI`), and was cancelled on 2026-11-11. The door refuses a kimi build spec and a stack naming `kimi_gate`; nothing is left to `warn`.

**6. `failIfUnavailable: true`, and what is known about it** (Q8).

Q8 could not reproduce "the sandbox cannot start". Without `/usr/bin` on PATH claude does not start at all (it reads its login through `/usr/bin/security`: a 401 before any sandbox decision). With only `security` on PATH the sandbox wrapper itself failed (`env: command not found`) under both `true` and `false`, and the command did not run unsandboxed in either case. With `security` and `env` on PATH only `sandbox-exec` was missing and the sandbox was active under both values, because Claude Code calls `sandbox-exec` by absolute path. So: the measurement shows no case in which a command ran unsandboxed, and it shows no difference between `true` and `false`. It does not show that `true` fails closed when `sandbox-exec` is truly unavailable. We keep `true` (the documented behaviour of `false` is to run unsandboxed) and add what we can prove ourselves: the lane preflights that the platform is a measured one (macOS) and that `/usr/bin/sandbox-exec` exists, and refuses with `lane_unsandboxed` otherwise. **Open decision:** whether `failIfUnavailable` alone is a sufficient guard; settled by a run in which `sandbox-exec` refuses a profile rather than being absent, owned by S7. A platform without a measured run is reported unsupported.

**7. Outside this track** (phase 2 of the architecture response): separate identities for builder, reviewer and merger (today all run as the operator's OS user, so a sandbox escape inherits that user), and an external anchor for the ledgers. Linux (bubblewrap) is not measured here and stays open until the platform ADR.

## Consequences

- **S3** adds trusted publication (decision 3). **S4** adds the claude sandbox block, the deny rules, the ref check and the preflight, and removes `Bash(gh:*)` and the DEGRADED filesystem_read/deny entries it now covers. **S5** adds `--sandbox read-only` to the reviewer, removes the bypass and its pins in `test_codex_spawn_fail_closed.py` and `test_codex_spawn_policy_record.py`, and makes the codex build route refuse; this replaces the plan's "codex builder with workspace-write". **S6** refuses kimi in every role. **S7** proves each decision with a live negative probe through the real lane entry points; CI unit tests alone prove no boundary.
- The sentence in `codex_spawn._build_cmd` that there is no sandbox switch stops being a decision: the flag becomes the decision.
- Every consumer project feels S4 to S6. There is no `warn` mode.
- Not covered by anything above: the claude process and its model call sit outside the sandbox (Q7). The deny rules in decision 1 are what limit its own tools; a bug in Claude Code's permission layer is outside this ADR.
- **No schema.** No new table; ADR-007 does not apply.

## Way back

Each lane's sandbox block is one function; removing the call from a lane restores today's behaviour for that lane. That is deliberately a code change and a new decision, not a switch.

## References

S1 measurement: `claudedocs/2026-12-02-bouwer-sandbox-meting/meting.md` (gitignored, not in the repo; dispatch `dlv-0e74ae5035b4`; Claude Code 2.1.334, codex-cli 0.164.0, macOS 27.0.1, run of 2026-12-02). Cited as "S1 measurement, Q<n>" in the threat model.
