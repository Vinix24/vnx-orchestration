# ADR-100 - Builder sandbox

**Status:** Proposed 2026-12-02 (track `bouwer-sandbox`, deliverable S2, dispatch `dlv-3841ced36ef3`). Amended 2026-12-10 (S9-0, dispatch `dlv-ca8e2ab1d286`), see the amendment at the end. (open: track bouwer-sandbox)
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
- **Secrets from the environment: `sandbox.credentials.envVars`, never `credentials.env`.** Each `envVars` item is an object with `{"name", "mode"}` keys (for example, `{"name": "GH_TOKEN", "mode": "deny"}`); a bare string makes Claude Code refuse to start. Claude Code accepts `env` without an error and does nothing with it: the canary stayed visible under `env` (Q0) and was hidden under `envVars` with `mode: deny` (QE). Because a wrong key fails silently, the lane builds the block from one function and a test asserts the key name. `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` is not a substitute: the canary stayed visible with it (QE). The deny list is a fixed set of names (`GH_TOKEN`, `GITHUB_TOKEN`, provider keys, the App key variables, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`) plus every variable in the lane's own environment whose name looks like a credential. The lane passes no `GH_TOKEN`, provider key or App key to the worker process beyond what the claude process itself needs; that process sits outside the sandbox (Q7).
- **`filesystem.denyRead`:** `~/.codex`, `~/.config/gh`, `~/.ssh`, the credential directories of both claude accounts, `~/.vnx-data` and **`~/Library/Keychains`**. Q3: `denyRead` stops Bash from reading `~/.codex/auth.json`. Q4: without `~/Library/Keychains` the keychain answers (`security find-generic-password` printed 0 under the base settings); with it the call prints 44. `gh auth token` fails once `~/.config/gh` is denied (Q4). Also denied: every entry of `~/.config/vnx/` that exists at spawn time except the private-names list (`private-names.txt` and the `VNX_PRIVATE_NAMES_FILE` target), `provider-usage.env` even before it exists, and the `VNX_PROVIDER_ENV_FILE` target, each also symlink-resolved. The directory itself stays open, because `scripts/ci/private_names.py` on Python 3.14 and later reports a denied list as missing and skips the scan with exit 0. A directory that cannot be listed refuses the spawn.
- **The same paths as permission deny rules on Read and Edit**, passed as `--disallowedTools 'Read(//<path>)'`, `'Read(//<path>/**)'` and the Edit equivalents. Q5: `denyRead` alone does not cover the Read tool (a stand-in file was read in full); the permission deny rule did. A single leading slash is relative to the project and matched nothing, and Claude Code ignores `Write(...)` because Edit rules cover every file-editing tool (measured 03-12 on 2.1.335, OI-3146).
- **Write boundary (`allowWrite`)** is the dispatch worktree plus the per-dispatch `TMPDIR` of ADR-101 decision 4, both taken from the resolved `WorktreeLocation` and from `git rev-parse --git-common-dir`, never from the string `.vnx-data/worktrees`. Q6: pytest runs in the worktree under the base settings.
- **The report and the junit file are not written to the store by the builder (the lane collects).** Every builder must produce `unified_reports/<dispatch-id>.md` and its `.junit.xml`, or no receipt is written. With `~/.vnx-data` in `denyRead` and outside `allowWrite`, the builder cannot write them there, and it must not be able to: a builder with write access to `unified_reports/` can write or overwrite another dispatch's report, and the ledgers are an asset (threat model). So the builder writes both to a fixed path inside its worktree, `.vnx/report/<dispatch-id>.md` and `.vnx/report/<dispatch-id>.junit.xml`, and the lane copies them into the project's `unified_reports/` after the run, outside the sandbox, in the same step that publishes (decision 3). The lane copies only those two names, takes the dispatch id from its own state and never from the file, refuses a symlink or a file that is not a regular file, and never overwrites a report that already exists for another dispatch. A missing report is a failed dispatch with reason `report_missing`, as today. The directory `.vnx/report/` must stay out of the published commit: the lane checks the pinned commit's tree and fails with `report_in_commit` if it holds that path, so a report is never published as code. The alternative, an `allowWrite` entry for exactly the dispatch's own two paths, is not chosen: the sandbox grants a path, not a file name, so the entry would have to be the whole `unified_reports/` directory (or a per-dispatch subdirectory the lane creates before spawn, which still has to be inside `~/.vnx-data`, whose `denyRead` then needs a hole for it). Either way a part of the store opens for writing, and what it leaves open is every sibling report in that directory.
- **Network for Bash: `allowedDomains: []`.** The lane publishes (decision 3), so the builder needs no host. Q7: an empty list blocks github.com and the model call still answers, because the sandbox wraps Bash and not the claude process. Consequence, accepted: a listed host is the only way through (pypi.org is blocked when only github.com is listed, Q7), so a builder cannot install packages; dependencies must already be in the environment.
- **`Bash(gh:*)` leaves the worker allow-list** (`scripts/lib/worker_permissions.py:70`); a builder has no `gh` anyway without `~/.config/gh` (Q4).
- The claude review seat (`claude_gate_lane.run_claude_seat`) runs sandboxed since S4c-1, read-only by tool scope (`Read,Grep,Glob`), with the same block and deny rules, and is refused with `lane_unsandboxed` when the sandbox cannot start.
- The claude panel seat (plan-gate, deliberation panel, tiebreaker) runs sandboxed since S4c-2 with a write boundary of only its own scratch directory; the lane copies its report from there into the store.
- The harness lanes get the same block. That `--settings` with a `sandbox` key is honoured by the harness config seam (`harness_config_dir.py`, which refuses a hooks block) was not measured; S4 proves it per harness lane and the lane refuses if the proof fails.

**2. The shared git common dir: option A, plus a ref check outside the sandbox** (Q1, Q2).

Measured under the base settings in a linked worktree: `git add` and `git commit` work (Q1); `hooks/`, `config` and `worktrees/<other>` are refused with `Operation not permitted`; `refs/heads` stays writable, so `git branch` and `git update-ref` succeed (Q2). Option B, a clone per dispatch with alternates, would remove the writable refs but costs a change to `create_dispatch_worktree` and a deliverable of its own.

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

- **S3** adds trusted publication (decision 3) and the report collection step of decision 1 (the copy of report and junit file, the symlink and name checks, `report_missing`, `report_in_commit`), because it is the deliverable that already runs in the lane after the builder and outside the sandbox. **S4** sets the worktree report path in the builder's task footer and in `allowWrite` only as part of the worktree; it grants nothing in `~/.vnx-data`. S4 also adds the claude sandbox block, the deny rules, the ref check and the preflight, and removes `Bash(gh:*)` and the DEGRADED filesystem_read/deny entries it now covers. **S5** adds `--sandbox read-only` to the reviewer, removes the bypass and its pins in `test_codex_spawn_fail_closed.py` and `test_codex_spawn_policy_record.py`, and makes the codex build route refuse; this replaces the plan's "codex builder with workspace-write". **S6** refuses kimi in every role. **S7** proves each decision with a live negative probe through the real lane entry points; CI unit tests alone prove no boundary.
- The sentence in `codex_spawn._build_cmd` that there is no sandbox switch stops being a decision: the flag becomes the decision.
- Every consumer project feels S4 to S6. There is no `warn` mode.
- Not covered by anything above: the claude process and its model call sit outside the sandbox (Q7). The deny rules in decision 1 are what limit its own tools; a bug in Claude Code's permission layer is outside this ADR.
- **No schema.** No new table; ADR-007 does not apply.

## Way back

Each lane's sandbox block is one function; removing the call from a lane restores today's behaviour for that lane. That is deliberately a code change and a new decision, not a switch.

## References

S1 measurement: `claudedocs/2026-12-02-bouwer-sandbox-meting/meting.md` (gitignored, not in the repo; dispatch `dlv-0e74ae5035b4`; Claude Code 2.1.334, codex-cli 0.164.0, macOS 27.0.1, run of 2026-12-02). Cited as "S1 measurement, Q<n>" in the threat model.

## Amendment 2026-12-10 (S9-0)

The decisions above are unchanged. This amendment adds to them after builders hit sandbox refusals that now block a build, because a red pre-push record stops the lane's push (ADR-105, #3332, #3335). The code follows in rows S9a1, S9a, S9b, S9c, S9d, S9e, S9f, S10a, S10b and S11 of the track plan; until a row lands, what it names is decided, not built.

### Measurements

Taken 2026-12-10 inside the builder sandbox (HEAD `8855b20ae`, Claude Code 2.1.341). The report is in the central store, not in the repo; M1 to M4 are runs and show that no refusal needs a new grant, M5 and M6 are readings of the code and receipts.

| Row | What | Command or source | Result |
|---|---|---|---|
| M1 | bare `mktemp` | `mktemp`, `mktemp -d`, `mktemp -t vnx` | EPERM on `/var/folders/...` (the Darwin user temp dir). `TMPDIR=/tmp/claude-501` is set in Bash, and `mktemp "${TMPDIR:-/tmp}/vnx.XXXXXX"` succeeds |
| M2 | `ps` | `ps -o pid=,lstart= -p $$` | `operation not permitted: ps`; `/bin/ps` is setuid root (`-rwsr-xr-x root wheel`) |
| M3 | process info | libproc `proc_pidinfo` via ctypes | own process, parent and child succeed; pid 1 and the claude process give EPERM. The Seatbelt profile in the claude binary carries `(allow process-info* (target same-sandbox))`; no settings key for process info exists |
| M4 | worktree lock | `open(<common>/worktrees/.vnx-lock, "a")` | EPERM. This is the repo-wide worktree add/remove flock (`scripts/lib/tmux_worktree.py:86`, `scripts/lib/dispatch_worktree_isolation.py:537`, `scripts/lib/gate_worktree.py:237`) |
| M5 | harness lanes | `scripts/lib/subprocess_adapter.py:252`; `scripts/lib/dispatch_plan.py:302`; `tests/test_claude_sandbox_wiring.py:91`; receipts | `_sandbox_step` returns no sandbox when `--bare` is in the args; `_provider_reject` refuses only kimi and codex (and an unresolved AUTO); `test_harness_lane_argv_unchanged` pins it. 22 deepseek-harness builds from 2026-11-10 to 2026-11-23, none since #3273 |
| M6 | pre-push record | `lane_publication.pre_push_state` (`scripts/lib/lane_publication.py:83`, `:226`); `scripts/pr_merge.py:708`, `:956`, `:1071` | the builder writes the record in its own worktree; only `red` on the pinned sha blocks; `not_run` and `stale` publish. CI runs on every PR and the merge door reads CI and every review seat itself |

### Decisions

**A1. No new grant** (M1 to M4). Temporary files, process info and the worktree lock get no write or process grant.

- Temporary files: scripts use a template on `TMPDIR` (S9c).
- Process start time: libproc for the own process when `ps` cannot run. EPERM and every other error is `unknown`, never `dead` (S9b). The sandbox profile already scopes process info to the own sandbox.
- Worktree lock: tests that take it get a temporary repository (S9c).

**A2. Lane inputs** (M6: the lane, outside the sandbox, is where a builder's data is read and published). `denyRead` on `~/.vnx-data` stays. What a builder needs from outside its worktree, the lane brings in.

- Before the spawn the lane fetches the base and writes read-only inputs to `.vnx/inputs/`: only reports and gate output of the same project and the same delivery, plus CI failure lines.
- A secret check runs on each input before it is written.
- A second secret check runs on the pinned diff plus PR title and body before `ensure_pr`, because a value copied out of `.vnx/inputs/` into a source file or the PR body is not caught by a path rule. The push (`scripts/lib/lane_publication.py:229`) already publishes the commit, so this check also precedes the push, including when the PR step is skipped.
- Publication refuses a commit holding `.vnx/inputs/` with reason `inputs_in_commit`, next to `report_in_commit` (`scripts/lib/lane_publication.py`, `check_pinned_tree`). The rule covers history, not only the pinned tree (OI-3264): any commit in `base_sha..pinned` that creates, changes or removes a path under `.vnx/pr`, `.vnx/report` or `.vnx/inputs` is refused with that path's reason (`check_pushed_range`), and a missing, unreadable or non-ancestor `base_sha` is refused with `pushed_range_unknown`. Both this rule and the secret check leave out commits the remote `main` already holds (OI-3326), as `git ls-remote` on the URL captured before the spawn reports it, and only when git reads and pushes that URL at one address (`pushInsteadOf` can split them); when the head or the address cannot be proven, they read the whole of `base_sha..pinned` and the detail says `published_range_fallback`.
- A failed fetch stops before the spawn with `base_fetch_failed`; a missing required input stops before the spawn with `inputs_unavailable`.

**A3. Harness lanes** (M5). Decision 1 and the rule of the track already say that every lane is sandboxed or refuses. The `--bare` harness lanes (deepseek, glm) are not sandboxed, and the proof decision 1 assigned to S4 does not exist.

- The harness builder is refused until a sandboxed harness run is measured (S10a).
- The harness review seat has the tools Read, Grep and Glob, so it gets deny rules on those three, on the credential paths of the builder sandbox. It is admitted with those rules (operator decision B-20261210-86ca3a0b), and a seat whose argv lacks them refuses with `lane_unsandboxed` (S10b). Whether `--bare` honours the deny rules is unmeasured; the live refusal is measured in S7b.

**A4. The pre-push record is a round saver, not a boundary** (M6). The builder writes it, so a forged green record only skips the local stop. The boundary is CI on the PR and the merge door. No security claim may rest on the record.

**A5. Durable publication record** (M6: publication is a lane step outside the sandbox; no measurement covers a crash during it).

- The lane writes a record (dispatch, sha, ref, state) atomically before the push. The states are `pending`, `published`, `failed` and `unknown`.
- The claim is the per-dispatch occupancy flock that S3 already uses (`scripts/lib/dispatch_worktree_isolation.py:592`), shared by the live lane and `crash_recovery_sweep`, so exactly one owner retries.
- A restart publishes the same recorded sha and finds the same PR.
- A missing or malformed record, or a state outside the four, is `unknown` and never counts as published.
- If the record lives in a central-DB table, its key includes `project_id` (ADR-007).

**A6. Sandbox refusal cause** (M1, M2, M4: a red step can be the sandbox and not the code). The pre-push record and the report carry `cause` = `sandbox_refused` | `test_failure` | `unknown`. `sandbox_refused` is set only when every red step shows an explicit refusal text. The verdict stays `red` and still blocks. T0 and the report reader read the cause; no gate branches on it.

**A7. Codex review configuration** (no row above; measured in ADR-104). The codex review seat runs `workspace-write` with a per-run scratch directory, not read-only, as ADR-104 decides; this supersedes the read-only reviewer of decision 4 for that seat only. Which credential material it can read is recorded in `docs/governance/THREAT_MODEL.md`. S7b proves isolation or refusal on the admitted configuration.

## Amendment 2026-12-10 (A8: the review seat on `--restricted`)

A8 adds to A3. The DeepSeek review seat (`deepseek_gate`) is the only harness role in phase 1; the DeepSeek builder stays refused and GLM is refused in every role. Source: plan addendum v4 of the track (not in the repo). P1 builds the mechanism of A8.1 and P2a the record of A8.5 (`scripts/lib/harness_sandbox_proof.py`); **A8.2 to A8.4, A8.6 and A8.7 are decided, not built**, until P2b, P3a, P3b, P5 and P4 land.

**A8.1 Mechanism.** A deny list leaves unlisted files readable, and a tool result reaches the provider before VNX code sees it, so no scan can stop it. Every harness review spawn carries `--restricted` (claude 2.1.341 help: file tools confined to the working directories, user, project and local settings files ignored, `--settings` and managed settings still apply), with no `--add-dir`. The A3 deny rules stay as a second layer. `cleanupPeriodDays` moves into the seat's `--settings`; the `permissions.ask` Bash rules are dropped for the seat. An argv without the flag refuses with `lane_unsandboxed:restricted_missing`. `harness_seat_args` applies this to every harness spawn, whatever its role. `seat_boundary_template()` is what production and the probe render from; `boundary_digest` (schema 2) is sha256 over its canonical JSON: the one mechanism `restricted_settings` (any other or none is invalid), tools, flags, scope arguments, tool denies, deny rules as `{anchor, rel}`, `--settings`, the owned env keys (`CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`) and the managed-settings hashes or `absent`. HOME is not in it.

**A8.2 Probe runner.** The operator runs `scripts/probes/harness_sandbox_probe.py --role review_seat` in their own host shell. This is the exception to the single door, on three conditions: it runs on main (HEAD equals `origin/main`, clean tree) outside any agent sandbox (a nested `sandbox-exec` refuses with `containment_unavailable:nested_sandbox` before any spawn); it publishes nothing; it writes only its proof record, its health file, its cost-ledger lines and its throwaway root. It also needs a green `host_sandbox` test run for the same commit (`containment_unproven`). The T0 reads the result with `--status`, not from a paste.

**A8.3 Probe.** A static Seatbelt allow-list profile wraps the whole child: file data is readable only under the probe root, the per-run TMPDIR, the claude install and system directories; writes only under the first two. A preflight with `/bin/cat` must refuse a sentinel inside and outside HOME and read one in the root. Each canary holds a search nonce (may be supplied, never evidence) and a content nonce (supplied nowhere; seeing it means `allowed`). The steps require refusal of listed, unlisted, out-of-checkout and symlinked reads and Grep/Glob, absence of Bash, Write and WebFetch, a tool list of exactly `Glob, Grep, Read`, and one successful read inside the checkout. `skipped` and `unknown` never pass; a destination that cannot be scanned for the key counts as a hit.

**A8.4 Money.** The probe refuses with `budget_gate_closed` while `cost_ledger_meetpoort` is closed. Once open, gate check, spend read and a reservation at `bound_usd` happen under one ledger flock; settlement is a `supersedes` correction, and an unknown cost keeps `bound_usd`. The driver caps requests and wall-clock time. At most 3 attempts per UTC day.

**A8.5 Proof record.** `<state_dir>/sandbox_proof.ndjson`, append-only, `project_id` on every line, events `started`, `result`, `revoked`, `recovered`, one lock for every writer, `--revoke` included. A torn file is quarantined and kept, and a fresh pass is needed. Valid means a `pass` after its own `started`, with CLI version, platform, OS version, digest and mechanism equal to the current ones; anything missing or unknown is invalid and named. A revoke or a `fail` result stays in force, also across a quarantine, until the operator records a `reset` event (`harness_sandbox_proof.py --reset --reason ...`); no probe run writes one. A torn line that could have held a revoke or a fail also needs that reset. A run without a result whose child process group is alive reads `run_in_progress`.

**A8.6 Admission.** Every `deepseek_gate` seat spawn checks the record; anything but valid is `refused` with `lane_unsandboxed:<condition>` (the list is in `DISPATCH_RULES.md` §8). `health/harness_seat_proof.json` carries `written_at` (older than 24 h or unreadable reads `stale`), and an inbox item closes only on a valid record for the current version.

**A8.7 Dispositions.** `pass` admits while valid. `fail` keeps the seat refused for phase 1; there is no fallback mechanism. Containment or budget refusals count no attempt; `unknown` and `skipped` rerun within the day's cap; three inconclusive days go to the operator.

**Named residuals.** The seat has no OS sandbox: its boundary is Claude Code's permission layer, unmeasured under `--bare` until the probe runs. A secret committed in the review checkout is readable by design. The probe child sees metadata of paths outside its readable roots. Auxiliary requests outside the stream are not capped. A gate that closes during a run hides one reservation from other lanes. A CLI version change between admission and spawn is accepted. Inherited `CLAUDE_CODE_*` variables the harness does not set itself are not in the digest.
