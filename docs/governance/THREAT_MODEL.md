# VNX threat model: builders and reviewers

**Status:** 2026-12-02, amended 2026-12-10 (ADR-100 amendment, S9-0) and 2026-12-24 (attacker D), scope of track `bouwer-sandbox`. Mechanism and measurements: `docs/governance/decisions/ADR-100-builder-sandbox.md`. `Q<n>` below means "S1 measurement, Q<n>", listed in that ADR's references.

## What this is about

VNX runs AI coding agents ("builders") that edit a repository and AI reviewers that read a diff. Both are programs driven by text they did not write: the task, the repository, and the diff under review. That text can contain instructions (prompt injection), and the agent may follow them. This model asks what such an agent can reach, and what stops it.

Before ADR-100 the only boundary was the operator's operating-system account. Anything the operator can do, a builder could do.

## Scope choice

**In scope now: local use by one operator** on one macOS machine, who is also the person who approves every dispatch. The threats are accidents and injected text, not a hostile co-tenant. The answer is an OS sandbox around the agent's commands, with the agent's working copy as the only place it may write, and no credentials inside.

**Not in scope now: external adoption** (other organisations, several operators, a shared host). That needs separate operating-system identities per role and an externally anchored audit trail. Those are phase 2 and are not claimed here. Linux is unmeasured. Until a platform has a measured run, it is reported unsupported.

## Assets

| Asset | Where | Why it matters |
|---|---|---|
| GitHub token | `~/.config/gh`, `~/.ssh`, git credential helpers | push or merge as the operator |
| GitHub App key | the macOS keychain, `~/Library/Keychains` | acts as the project's automation identity |
| Provider logins | `~/.codex`, the claude account directories | spend money and impersonate the operator to model providers |
| Other projects' stores | `~/.vnx-data` and other repositories | cross-project data, other projects' work |
| The main checkout | the repository outside the dispatch worktree, including its git hooks and config | code that runs on the operator's next command |
| The ledgers | the receipt and audit files of each project | the evidence that governance happened |
| Environment variables | the spawning shell | carry tokens and provider keys into child processes |

## Attackers

**A. An injected or misbehaving builder.** A claude (or other) agent that follows instructions hidden in the task, a file, or a web page. It runs shell commands and file edits as the operator.

**B. A hostile diff in front of a reviewer.** A pull request whose content tries to steer the reviewer into reading secrets or running commands. The reviewer runs on the operator's account.

**C. A compromised provider CLI.** The agent program itself (claude, codex, a harness) or its update channel is malicious or buggy. It runs outside any sandbox it applies to the commands it launches.

**D. A misled orchestrator.** The orchestrator (T0) follows an instruction it found in its input. It is not malicious; it takes text for an order. The roads in are a builder's report, a PR title or body, an issue comment, a message of another agent, a fetched page and a file in the repository. It is the most valuable target here: it has an open shell without the sandbox of ADR-100, runs as the operator's account, and operates the merge door.

## Per attacker: what answers it, what is left

**A. Injected builder.**

- *Answered:* commands run in an OS sandbox that can write only the dispatch worktree and its scratch directory (ADR-100 decision 1). Measured: hooks, git config and other worktrees in the shared git directory are refused (Q2); reading `~/.codex` is refused (Q3); `gh auth token` fails (Q4); the keychain answers only until `~/Library/Keychains` is denied, then it does not (Q4); github.com and pypi.org are unreachable with an empty network list (Q7); a secret environment variable is hidden from commands when declared under `credentials.envVars` (QE). The builder holds no publishing credentials: it only commits, and the lane pushes and opens the PR with trusted git settings (decision 3). The builder cannot write to any ledger or report store: it writes its report inside the worktree and the lane copies it into the store afterwards, outside the sandbox, so a builder cannot write or overwrite another dispatch's report (decision 1). If the sandbox cannot be used, the lane refuses (decision 6).
- *Gap, harness lanes:* the deepseek and glm harness lanes start with `--bare` and get **no sandbox**, so none of the answers above holds for them. Handling (ADR-100 amendment A3): the harness builder is refused until a sandboxed harness run is measured (S10a); every harness spawn through `spawn_deepseek_harness` and `spawn_glm_harness` carries deny rules on Read, Grep and Glob for the credential paths, or refuses with `lane_unsandboxed`, and the review seat is admitted with them (operator decision B-20261210-86ca3a0b). Whether `--bare` honours those rules is unmeasured until the live run (S7b), so the gap stays open until then. The rules do not cover Bash, which a harness seat with a role other than `review-gate` still has.
- *Not a boundary:* the pre-push record (ADR-105) is written by the builder. It saves CI rounds; a forged green only skips the local stop. The boundary is CI on the PR and the merge door (amendment A4).
- *Left open:* (1) The builder can move any local branch during its run (Q2); the lane detects it afterwards and discards the result (decision 2), but does not prevent it. (2) The agent's own file tools are not part of the sandbox; they are limited by permission deny rules on the same paths (Q5), a second mechanism that must not be skipped. (3) The agent process itself keeps its provider login and can call the model (Q7). (4) A builder runs as the operator's account, so an escape from the sandbox inherits everything. (5) The report handoff (decision 1) leaves one thing open: the copied report is the builder's own text, so its content is untrusted data to the receipt processor; the lane controls only where it lands and under which dispatch id.

**B. Hostile diff before a reviewer.**

- *Answered:* the codex reviewer runs with `--sandbox read-only` on every call, which overrides the operator's permissive config file (Q9, Q10). It cannot write (Q9). The codex gate seat runs the PR's tests, so the diff is executed there, but only under `workspace-write` with network off and `/tmp` and `$TMPDIR` excluded; the added capability is writing in a fresh per-run scratch directory and in the gate's own throwaway checkout of the PR head, while its `.git`, the main checkout, `$HOME` and `/tmp` stay refused (ADR-104, amends ADR-100 decision 4). When the content boundary file names roots, every codex review starts with a permission profile that has the same write boundary and denies reading those roots, the private folders and the shared temp folder, instead of the `--sandbox` flag; an unproven deny starts nothing (ADR-104, amendment of 23 December 2026). That deny binds what codex runs in its own sandbox, not a process codex starts beside it, so a codex review also starts without plugins, apps and enabled MCP servers, proven from the server listing right before the start (second amendment of that date). All other reviewers do not run tests. A kimi reviewer seat, which has no sandbox at all, is refused (decision 5).
- *Left open:* the rest of the home directory. With a boundary file that names a root or project file, the credential paths are denied to a codex review (`~/.codex`, `~/.ssh`, `~/.config/gh`, the keychain folder, the Claude config folders and the rest of `deny_read_paths`; measured 23 December 2026, ADR-104). It is a deny list: **every other file of the home directory stays readable** for codex. Without such a boundary file codex starts with `--sandbox` and no read deny, and `~/.codex/auth.json` is **readable** (ADR-104), so assume that reviewer can read what the operator can read. S7b proves isolation or refusal on the admitted configuration. `workspace-write` under the operator's own config is *not* a defence: it reads the auth file, runs `gh auth token`, reaches github.com and sees environment secrets (Q10, QE), which is why codex is not admitted as a builder.

**C. Compromised provider CLI.**

- *Answered:* very little, by design. The sandbox wraps the commands an agent runs, not the agent (Q7). The claude process keeps its login and network to the model provider. What is limited is what the process's own tools may touch (deny rules) and what is stored where (no GitHub or App credentials are handed to it).
- *Left open:* everything the CLI can do as the operator's account. Closing this needs a separate operating-system identity or container for the process itself (phase 2), not an in-process setting.

**D. Misled orchestrator.** None of the answers below is a boundary under the `Evidence rule`: they are checks in VNX's own code, and the orchestrator's shell can go around that code. They stop a mistake on the normal road.

- *Answered, the merge door* (`scripts/pr_merge.py`): it refuses without a successful CI run on the head and without the required review seats on that head (`check_review_gate_for_merge` in `scripts/closure_verifier.py`), so a sentence in a PR that says "approved" fills no seat. The merge is pinned to the judged head (`_do_merge` passes `--match-head-commit`), so a later push is refused. A raw `gh pr merge` skips the door; then only GitHub's branch protection applies, which `scripts/forge/branch_protection.yaml` declares for administrators too.
- *Answered, the ledgers:* the writers only append, under a lock (`scripts/lib/append_receipt_internals/idempotency.py`, `scripts/lib/review_rounds.py`), and the door books a merge and a refusal. This makes a wrong step visible afterwards; it does not prevent it, and the same account can rewrite the files.
- *Answered, messages:* the message ledger has no field for an approval (`FIELDS` in `scripts/lib/agent_messages.py`), and the merge door and the promotion check do not read it. That the orchestrator itself never takes a message for the operator's yes is an agreement in its role file.
- *Answered, promotion* (ADR-056, `_promotion_refusal` in `scripts/planning_cli.py`): by default the orchestrator promotes only on a track that opted in, with a plan-gate record whose signature verifies. This covers promotion and nothing else. The project setting `VNX_T0_PROMOTION_MANDATE=plan_gate_cleared` also accepts an unsigned record, and a light track without one. The check learns who is asking from environment variables and the terminal (`scripts/lib/actor_class.py`), which the caller controls.
- *Agreements, not answers:* what stands only in a role file or a skill, such as when to wake the operator or that an override needs the operator's word. No code enforces it, and injected text competes with it directly.
- *Left open, unlocks that ask for a reason and not for an identity.* `docs/core/LOCKS_AND_RELEASES.md` says that nothing restricts who uses these: at the merge door `--override-reason` (skips the CI and the review check), `--override-b3`, `--override-contract-invalid` and `--allow-weaken`; `vnx review rounds open`; the weakening flag of `scripts/forge/apply_branch_protection.py`; republishing the review check; `--allowed-signers` of the advisory attestation check; and at a release `--cutover-reason` and `--allow-unmerged-tag`. `--override-main`, `--override-stability` and `--override-morning-pause` of `scripts/pr_merge.py` have the same form. At the dispatch door `--refire`, `--reopen-lane` and `--override-stop-conditions` are open to any caller. A misled orchestrator can write a convincing reason.
- *Left open, a name is not a person.* All roles run as one operating-system user. A ledger records a name or a derived class and does not prove who acted. `vnx inbox answer` stores the operator's words as the caller types them (`answer` in `scripts/lib/operator_queue_ask.py`), so an orchestrator can record a yes that nobody gave.
- *Planned, and what it does not cover.* Track `standing-grant` (ADR-116) limits a standing yes to one plan version, a list of items, an end date and a count, for two actions: the next plan task and a read-only measurement. `vnx grant run` runs the next plan task: it promotes the one deliverable of its claim and starts `vnx dispatch <id>` without options and without any `VNX_OVERRIDE_` variable. It starts a measurement literally as the operator approved it, without a shell, from a short list of programs, with a fixed environment, a time limit and at most 1 MiB of output, which is masked before it is written. A measurement is not a sandbox: a program that can write still can, so the approval of the whole command is the protection. The switch is off by default, so every `run` is refused. ADR-118 (approval box, proposed, not built) ties an approval to the exact content of an action that leaves the machine, and only the operator decides there; a mail draft may pass without that. Neither ADR changes the unlocks above: a grant never merges, and ADR-118 leaves code to the merge door. Both say that they do not stop a hostile process of the same user; the check of ADR-118 can be forged from an unsandboxed shell, and the answer behind a grant can be recorded wrongly or invented.

## Not covered

Separate identities per role (so no unlock and no recorded approval proves that the operator gave it), a sandbox around the orchestrator, a measured injection probe against it, an external anchor for the ledgers, Linux, a rotating list of credential paths (new tools, new paths: the deny list is maintained, not discovered), and any attacker with write access to the operator's repository settings before a dispatch starts.

## Evidence rule

A boundary counts only when a negative probe through a real lane entry point shows the operating system refusing the forbidden action (told apart from a skipped command or a broken login). A table of declared capabilities proves no boundary. The probe uses synthetic canary credentials and never exports a real secret to a report, log or pull request. It is deliverable S7 of the track.
