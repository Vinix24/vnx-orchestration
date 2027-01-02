# ADR-124 - Build, review, test and merge without GitHub

**Status:** Proposed 2026-12-27 (track `review-without-github`, LF-1, dispatch `dlv-b8fcb903a2b2`). Accepted when it merges. Decisions 26 to 28 wait for the operator.
**Date:** 2026-12-27
**Decided by:** the T0, on the plan that passed the plan gate on 2026-12-27; the operator for decisions 26 to 28.
**Cross-refs:** ADR-005 (ledger first), ADR-007 (project id in every key), ADR-034 (external anchor), ADR-061 (the door permit), ADR-063 (unknown is never zero), ADR-073 (the `main` window and the admission lock), ADR-100 (the lane publishes, the builder commits), ADR-109 (evidence for the merge result; amended by this ADR), ADR-119 (`verify_ledger` and the ledger segments). Number 123 is promised to another plan.

**Deterministic or model.** Everything here is deterministic: git plumbing, hashes, locks, closed value sets. The only model is the review seat that exists today, and it does not change.

## Context

A project that may not push for a while loses the whole door without a message. No review runs, because every step asks GitHub for the pull request. A direct ref update moves main and passes nothing. The source project works like this, and its main holds local merges that nobody reviewed.

Checked on `origin/main` at 8616b6534, outside `tests/` and `docs/`: 57 files start `gh`, in 99 places. One more file reaches the API of GitHub without `gh`, and one starts it from a line of text. The table at the end holds them all. Nothing of ADR-109 is built yet. Its runner (MR-2) and its evidence (MR-3) stay in their own track; this ADR uses them. `VNX_HASH_CHAIN_REQUIRED` is off by default.

Two parts of GitHub are in use: a git server that holds the branches, and a record per pull request. Both can stand on the machine itself. "Local mode" is the state of a project that uses those two; "GitHub mode" is the state of today, and stays the default.

## Decision

### The local side

**1. The local origin.** A bare git repository in the data directory of the project, outside every write root of a builder. In local mode the remote `origin` points to it. The address of GitHub leaves the git configuration and is kept in the mode record (decision 13), so an ordinary push or fetch, also after a crash, has only the local address.

Its protected branches are guarded by a `reference-transaction` hook, in the bare repository and in the checkout of the project. The hook was tried: it refuses `update-ref`, `branch -f`, `push`, `fetch`, `merge` and `commit`. `git -c core.hooksPath=/dev/null` goes around it. The hook guards against mistakes and is not a lock; decision 12 finds what went around it. `create_gate_worktree` was tried too: it gives a correct review checkout from a branch that exists only in a local bare repository, with number 900000001.

**How the door moves a protected branch.** One function in `forge.py` does it, and nothing else in the repository. It calls `git -c core.hooksPath=<an empty folder that VNX owns> update-ref <ref> <new> <old>`, with the old tip as the condition.

- This is the same way around the hook that anybody has, on purpose. The hook is no lock, so a secret or a marker in the environment would only look like one. What makes a move right is the `merged` line of decision 9 or the `returned` line of decision 12, and decision 12 finds a move without one.
- A test fails on a second place in `scripts/` that turns the hook off for a protected branch. `lane_publication.py`, `export_toolkit_plugin.sh` and `harness_sandbox_probe.py` turn hooks off today for something else and stay.

**Amendment 2027-01-02 (LF-7, part a, dispatch `dlv-289b717e862f-a`): what the hook lets through.** Measured on git 2.50.1 and 2.54.0.

- `git pack-refs --all --prune` and `git gc` delete the loose file of a ref through the same hook, after they wrote the ref to `packed-refs`. A hook that refuses every line about a protected branch makes `gc` end with 128, and the automatic one starts again after each push. So the hook lets a line through that changes nothing (the new value is the tip), and a delete when the old value is the tip, the loose file is there, `packed-refs` holds the same tip and `packed-refs.lock` does not exist.
- That is no way around the hook. After such a prune the branch has the same tip, from `packed-refs`. A real delete has to take the line out of `packed-refs` too, so git holds `packed-refs.lock` while it asks the hook, and the hook refuses.
- Names are compared without case: on a disk that ignores case `refs/heads/MAIN` is the file of `refs/heads/main`. A hook without a readable list refuses every branch.
- `git branch -C <other> <protected>`, a forced copy, starts no hook at all and moves the branch. No hook can refuse it; decision 12 finds it, like `core.hooksPath`. A refused `git branch -M <other> <protected>` leaves the protected branch, but git has then deleted `<other>`; its commits stay.

**2. The change number.** A change is the local form of a pull request. Its number comes from the same row of integers as a PR, starts at 900000001 and is shown as `L-1`, so `L-12` is 900000012. Requests, results, rounds, obligations and takeover keep their keys, and a verdict stays bound to the exact head. One function learns to read `L-1`: `pr_number_from_pr_id` in `scripts/lib/gate_obligations.py`. See "Readers of the number".

**3. One home per change.** Only the home of a change can answer about it. Nobody asks the other side when the first says nothing, because the lighter answer would then win by accident.

| Situation | What happens |
|---|---|
| GitHub fails in GitHub mode | as today: unknown, so nothing merges. The message names `vnx forge local` as a choice for the operator |
| GitHub comes back in local mode | nothing; local mode goes on until `vnx forge github` |
| The mode says local and `origin` has a network address, or the other way round | every lane refuses before the builder starts; `vnx doctor` names the difference |
| A review was running at the switch | its verdict counts for the head it read; the number is linked, not copied |
| A builder was running at the switch | it finishes and publishes to the new home (decision 13) |

**4. One module answers about a change: `scripts/lib/forge.py`.** It answers base, head, state, files, diff, tests and merge, and has two sides, GitHub and local. LF-2 to LF-4 move the callers to the GitHub side without a change in behaviour.

**5. `gh` refuses in local mode.** Every caller that does not move goes through one guarded start that answers `local_mode` without starting `gh`. The table below gives each caller its choice. A test fails on a new caller that is not in the table.

**6. The commands.** Without `vnx forge local` nothing changes, and a project never changes mode by itself.

- `vnx forge local --check` says, without a change, whether the project can switch and names each reason why not. `vnx forge local --reason "..."` switches. `vnx forge github` goes back. `vnx forge restore` puts a copy back.
- Dispatches, reviews, rounds and takeover run as always. The lane pushes to the local origin and opens a change; report and receipt name `L-12`.
- `vnx change list`, `show`, `merge`, `verify` and `adopt`. `vnx change merge L-12` is the same door and refuses with the same reasons.

### The door

**7. What the door checks in local mode.** A check that cannot be read is a refusal, as today.

| Check today | In local mode |
|---|---|
| A PASS of every required seat on the exact head | the same code |
| A green `VNX CI` run on the head | a green run of the project's test command on the **merge result** of head and newest main: the evidence pair of ADR-109 |
| Branch protection | the protected branches of the local origin and the hook that guards them |
| The door permit as a check on GitHub | the door itself merges in the local origin; permit and merge are one step under the lock that exists |
| Size, ADR, `contract_invalid`, pause, `main` window, dispatch target | the same code |
| The merge | a squash commit made from the tested tree, moved with a compare-and-set on the old main |

**8. The test check has four outcomes, and no reader folds them together.** `pass`; `partial`: green, with approved jobs that did not run; `failed`; `unreadable`. Only `pass` and `partial` merge. A CI job without a local form may wait only when the operator approved it for this project, with a reason (decision 27). A job that is neither covered nor on the list gives `unreadable`. Receipts and reports say `partial` and name the jobs. The return to GitHub runs them.

### The proof

**9. Three lines in the hash-chained ledger prove a merge.** No line holds something that is made after it, so there is no circle. They are written in this order:

| Line | Written | Holds |
|---|---|---|
| `evidence` | before the commit exists | change, `base_sha`, `head_sha`, `result_tree`; per seat the reviewer, verdict, round and digest of the report; per test run the command digest, exit code and log digest; the jobs that did not run; the version of VNX |
| `bound` | after the commit object is made, before the branch moves | the sha of the merge commit and the digest of `evidence` |
| `merged` | after the branch moved | the old and the new tip |

The merge commit carries `VNX-Change: L-12` and the digest of `evidence`.

**10. After a crash the next start reads the last line of the change.**

| Last line | What the next start does |
|---|---|
| none | nothing happened; the merge starts from the beginning |
| `evidence` | the branch did not move; the merge starts again |
| `bound`, and the commit is on the branch | it adds the `merged` line |
| `bound`, and the commit is not on the branch | the change is open again |
| `merged` | the merge is complete |

The last line can be in an archived part of the ledger (ADR-119). Every reader of these lines, and of `baseline` and `returned`, here and in decisions 11 and 12, goes through `ledger_segments` and `verify_ledger` in `scripts/lib/ndjson_hash_chain.py`, never through the live file alone. A part that cannot be read is a refusal, never "no line".

**11. Local mode needs a verified chain, and anybody can check a merge.** The switch refuses while the chain is off or does not verify, because the way back leans on it. `vnx change verify <change>`, or `<from>..<to>`, checks without a model and without a network:

- the tree, computed again from base and head, is the tree of the commit, and the commit carries the digest;
- every required seat has a PASS on that head;
- the test ran on that tree. Somebody who does not trust the ledger can run the tests again, because the tree is exact.

**12. A merge outside the door is found by comparing two places.** The tip of a protected branch in the local origin has to equal the last `merged` line. Until the first merge after the switch, the `baseline` of decision 16 counts as that line, here and for the command below. The same branch in the checkout of the project has to be equal to that tip or behind it, because a `git update-ref` in the checkout is what the source project did.

- When one of the two differs, the next merge is refused, `vnx doctor` is red and one open item is made.
- The way out is `vnx change adopt <from>..<to>`: the commits become a change and get the review and the tests that they missed. When that change is refused, the commits stay in the change and the branch goes back to the last `merged` line.
- The way back needs the yes of the operator. It goes through the function of decision 1 and writes a ledger line `returned`, with the branch, the tip it left and the tip it went to. From then on that line is the last line of the branch, for the comparison too.

**The checkout of the project moves by one command only.** In local mode it fetches from the local origin and moves the protected branch through the function of decision 1. It does so only when the target is the tip of the last line of the branch, the move is a fast-forward and no tracked file is changed. One move may be no fast-forward: the last line is `returned`, the checkout stands on the tip that was left, and the target is the tip it went to. The hook keeps refusing everything else. The steps, with the git commands tried in a throwaway repository:

1. The clean check ignores untracked files, as `scripts/update_main_cli.py` does today. Then `git read-tree -n -m -u <old> <new>` tries the move. It refuses when an untracked or a changed file is in the way, and nothing has changed.
2. The command writes old and new in a file in the state of VNX, moves the ref, moves the files with `git read-tree -m -u <old> <new>`, and removes that file. It does not use `git merge --ff-only`: the hook refuses that, and it leaves changed files behind.

**After a crash halfway** the command finds that file at the start and finishes that move first, before the clean check. The ref moves when it still stands on old. After a crash in the middle of the files `read-tree -m` refuses ("Entry 'a' not uptodate"), so the command compares the files itself:

- Every path that old or new tracks is as in old or as in new, and absent counts where one of them lacks it: `git read-tree --reset -u <new>` finishes the move, and the tree is clean.
- A path is neither: somebody changed or made it after the crash. The command names it and changes nothing, because `--reset` would overwrite it without a message, an untracked file too.

### The switch to local mode

**13. The mode record holds a turn number that goes up with each switch.** A publication and a merge take the shared lock of the mode, read the turn and hold the lock until they are done. The switch takes the same lock alone. So a publication is completely before the switch or completely after it, and then it goes to the new home. A lane that started under an older turn reads the address again and never uses the one it read before the builder started.

The switch is a list of steps with one ledger line for each. Until the last line both sides refuse to publish and to merge. The same command goes on where it stopped.

**14. The switch refuses, with a reason per line, when:**

- the project id resolves only from the address of `origin`. The project then needs its id in its own configuration first; see "Readers of the address";
- the chain is off or does not verify;
- the project's test command is absent, or the list of CI jobs is not approved;
- a `core.hooksPath` in the system, global or local git configuration of the machine takes the hook of the bare repository or of the checkout out of use. A global value was tried: a push then goes through without a message. LF-7 sets `core.hooksPath` in the bare repository itself, which wins over a global value; the check stays for the checkout. `vnx doctor` checks the same while local mode is on;
- no backup folder is set, or a restore of a trial backup fails;
- GitHub is known not to allow a merge commit for this repository. When that cannot be read, the switch says so and the operator decides.

**15. The import works without a network.** The open PRs come from what is on the machine: number, branch and head in the review requests, and the fetched `origin/*` branches. When the two agree, the PR becomes a change with the same head and its verdicts count. When they differ or one is absent, it becomes a change in state `unresolved`, which cannot be reviewed or merged until somebody links it to a head.

**16. The switch writes the tip of each protected branch as `baseline`.** When main already holds unreviewed local merges, the baseline is the last commit that GitHub had, and the commits after it go through `vnx change adopt` before the first new merge. `adopt` takes a part of the range at a time, so that a reviewer gets a diff that can be read. The source project starts here.

**17. A copy elsewhere after each merge.** In local mode the bare repository and the ledger are the only place with the merged work. After each merge a git bundle and the new ledger lines go to the backup folder, outside the data directory. When that fails, the next merge is refused. `vnx forge restore` puts both back and runs `verify` over the range; its test restores into an empty folder.

### Back to GitHub

**18. The return is one pull request, merged with a merge commit and never with a squash.** A squash would take the `VNX-Change` lines out of the history, and each open change would show all merged files again in its diff. The steps of `vnx forge github`:

1. Fetch GitHub's main. When it moved, one change merges it into the local main with **both parents**, with review and tests like any other. This is the only local merge that is not a squash.
2. Open one pull request from the local main to GitHub's main, with a table of changes and evidence digests in its text. The full CI of GitHub runs here, with the jobs that had no local form. Red is a refusal, and the repair is a normal local change.
3. Merge it with a merge commit, under the conditions of decision 19.
4. Check after the merge: the local main is an ancestor of GitHub's main and both trees are equal. When somebody else was faster, this fails: the project stays in local mode, the `main` gate is closed and the operator hears it.
5. Give each open change a PR with the same head. The number stays linked, so a PASS on that head and the count of rounds go along.
6. Only then move `origin` back.

One PR and not one per change, because the CI budget was the reason to leave GitHub. The price: a red run at the end can belong to any of the changes. The ledger gives the order to search in.

**19. That pull request needs no new review only when all of this is true under the merge lock** (and after the answer to decision 26):

- `vnx change verify` is green for the whole range from the baseline;
- the head of the PR is the local main;
- GitHub's main is the commit that step 1 merged, so the merge result has the tree that was tested. When it moved since, the exemption is gone and step 1 runs again;
- the CI on that head is green, without `partial`.

**20. A call to GitHub without an answer is `unknown`, not `failed`.** Each operation has an id that is in the branch name and in the text of the PR. Before a retry the command looks for that id: a push, a PR or a merge that did arrive is taken over and not done twice.

**21. Everything that leaves the machine is checked first.** That is the text of the PR, the messages and the added lines of the whole range, adopted commits included. The checks are those of the lane: secrets, private names and the content boundary. One hit stops the return and names the change, not the text. Logs and reports are never sent, only their digests.

### Rules for every part

**22. Ledger first, then the branch (ADR-005).** The order of decision 9 is this rule, and a table is only an index on the ledger.

**23. `project_id` is part of every key (ADR-007).** Changes: `PRIMARY KEY (project_id, change_number)`. One open change per branch: a unique index on `(project_id, branch)` for rows in state `open`. Links between a change and a PR: `PRIMARY KEY (project_id, change_number, pr_number)` and `UNIQUE (project_id, pr_number)`.

The tables are made by their own module with `CREATE TABLE IF NOT EXISTS`, never by a numbered schema file: a database whose `user_version` is already higher skips such a file without a message. The docstring of `scripts/lib/config_store_db.py` gives the reason in full.

**24. A builder can move no ref in the local origin and write no line in the ledger.** Both lie outside every write root of a builder, and the sandbox test proves it. Every new text of ours that is stored or shown (change text, test log, CLI output) goes through the secret check of the receipts first. Client names in a branch or a title follow the content boundary.

**25. What reads GitHub for a number says `not measured` for a local change, never zero** (ADR-063).

### Decisions of the operator

These are recorded here and never in a setting of the T0. The exemption of decision 26 also covers the size rule.

**26. One large pull request may bring the project back without a new review per change, when every change has its evidence.** Status: `waits for the operator`. Advice: yes; every change was reviewed and tested by itself, and `verify` proves it again. LF-16 may not merge before the answer.

**27. The list of CI jobs that may wait until the return.** Status: `waits for the operator`. Advice: only jobs that need another operating system or a paid service, named one by one, never the tests of the project itself. LF-14 may not merge before the answer. The list itself is set per project.

**28. Only the operator turns local mode on.** Status: `waits for the operator`. Advice: yes; it replaces the CI of GitHub, and a session that is stuck must not choose the lighter way by itself. Turning it off is the operator's too. LF-14 may not merge before the answer.

### Limits

**29. What the mode does not promise.** A process that brings its own address or its own program can still reach the network. That is the task of the sandbox of the builder. Left out on purpose: running `ci.yml` locally (the project's own test command is the local test, the rest waits for the return); a web page for changes and comments on a change (`vnx change show` and the reports are enough); more than one machine on the same local origin; and an automatic switch when GitHub fails (a machine that chooses the lighter side by itself is the fault we repair here).

## Which part builds what

At most 300 changed lines per part.

| Part | Builds | Decisions | Needs |
|---|---|---|---|
| LF-2 | `forge.py` with the GitHub side; the review chain asks it. No change in behaviour | 4 | LF-1 |
| LF-3 | the merge door asks `forge.py`. No change in behaviour | 4 | LF-2 |
| LF-4 | the obligation runner, the recorder and the lane ask `forge.py`. No change in behaviour | 4 | LF-2 |
| LF-5 | the guarded start of `gh` and the test on new callers | 5, 25 | LF-1 |
| LF-6 | the change table, links and ledger; `vnx change list` and `show`; `L-12` is read as a number | 2, 23, 24 | LF-1 |
| LF-7 | the local origin, the hook in both places, the local side of `forge.py` for reading; the function that moves a protected branch, the command that moves the checkout, with its way back and its recovery after a crash, the check on `core.hooksPath` | 1, 4, 12, 14, 24 | LF-2, LF-6 |
| LF-8 | the mode record with its turn and lock; the lane publishes to the home of that moment | 3, 13 | LF-7 |
| LF-9 | the three lines and the local merge as a function, with recovery after a crash at each point; it moves the branch with the function of LF-7 | 9, 10, 22 | LF-3, LF-7, MR-2 and MR-3 of ADR-109 |
| LF-10 | `vnx change merge` through the door, with the four outcomes | 7, 8 | LF-8, LF-9 |
| LF-11 | `vnx change verify`, the check on merges outside the door, `vnx doctor` | 11, 12 | LF-9 |
| LF-12 | `vnx change adopt`, the baseline and the line `returned` | 12, 16 | LF-10, LF-11 |
| LF-13 | the copy after each merge, `vnx forge restore` | 17 | LF-9 |
| LF-14 | `vnx forge local --check` and the switch, with the import without a network | 6, 13 to 16, 27, 28 | LF-5, LF-8, LF-11, LF-12, LF-13 |
| LF-15 | the return, first half: taking in GitHub's main, the outgoing checks, the one PR, operations with an id | 18 (1, 2), 20, 21 | LF-14 |
| LF-16 | the return, second half: the rule in the door, the checks after the merge, moving open changes | 18 (3 to 6), 19, 26 | LF-15 |
| LF-17 | the proof run: from dispatch to merge without a network, and the return, as a script that anybody can repeat | all | LF-16 |

LF-3 did not fit in 300 lines and was split into three parts, along the rows of the table of callers; the third part is `lib/forge_protection_drift.py`. LF-4 may be split into two parts in the same way.

## The callers of GitHub

Paths are under `scripts/`. **moved**: the answer decides about a change, so `forge.py` gives it. **not measured**: a metric, a history or a forecast. **refused**: ends with the reason `local_mode`. **does not run**: exists only on GitHub.

| File | What it asks | Choice | Part |
|---|---|---|---|
| `gate_runner.py`, `gate_reanchor_cli.py`, `lib/governed_lane.py`, `lib/wiring_gate.py`, `lib/review_cap_tiebreaker.py`, `commands/gate.sh` | diff, files, base, head and branch of the change under review | moved | LF-2 |
| `lib/gate_executor.py`, `lib/governance_enforcer.py` | the tests of a change; its head; whether it exists | moved | LF-2 |
| `lib/gate_request_handler.py` | a comment that calls a reviewer on GitHub | moved; the local side answers `local_mode` (decision 29) | LF-4 |
| `pr_merge.py`, `pre_merge_gate.py`, `closure_verifier.py`, `lib/pr_readiness.py`, `lib/pr_queue_state.py`, `lib/operator_queue_grant.py` | state, head, base, tests and the merge | moved | LF-3 |
| `lib/ci_contexts.py`, `lib/merge_preflight_ci_check.py`, `lib/main_window.py` | the tests on a head and on main; commits of main | moved | LF-3 |
| `lib/merge_preflight_adr_check.py`, `lib/file_scope_overlap.py`, `lib/merge_target.py` | files of the change and of main; merged branches; which repository | moved | LF-3 |
| `lib/forge_protection_drift.py`, `lib/forge_gate_publisher.py` | the protection of a branch, a file at a ref; base, head and state before a verdict is published | moved | LF-3 |
| `gate_obligation_runner.py`, `lib/gate_recorder.py`, `lib/report_to_receipt_converter.py`, `lib/phantom_guard.py` | state, head, branch and comments; closing | moved | LF-4 |
| `lib/gh_pr_ensure.py`, `lib/lane_inputs.py`, `lib/blast_radius_gate.py` | the lane: find and open a change, the log of its red test, the files of open changes | moved | LF-4 |
| `lib/objective_reconcile.py`, `lib/track_reconciler.py`, `lib/operator_queue_ask.py` | whether a change merged, before a track or a question closes | moved | LF-4 |
| `cleanup_reviewed_worktrees.py`, `lib/branch_gc.py` | whether a change merged, before a branch or worktree goes | moved | LF-4 |
| `build_current_state.py`, `traceability_audit.py`, `backfill_pr_merged_receipts.py`, `merge_replay_inputs.py` | lists and history of PRs and refusals | not measured | LF-5 |
| `lib/daily_metrics/github_fetch.py`, `lib/daily_metrics/sources/ci.py`, `lib/daily_metrics/sources/silence.py` | metrics on PRs and runs | not measured | LF-5 |
| `lib/impact_ledger.py`, `lib/impact_backtest.py`, `ci/test_shard_plan.py`, `ci/xdist_parity_history.py`, `lib/ci_snapshot.py` | history and state of the runs of GitHub's CI | not measured | LF-5 |
| `lib/stop_conditions.py` | whether the login and quota of `gh` still work | not measured | LF-5 |
| `lib/readiness.py` | whether the login of `gh` works, for a stage of `vnx doctor` | not measured | later |
| `commands/protect_branch.sh`, `forge/apply_branch_protection.py` | sets the protection of a branch | refused | LF-5 |
| `lib/chain_origin_anchor.py` | the protection and the PR of the external anchor | refused | LF-5 |
| `lib/review_scope.py` | the last CI run on main, before `delta` review goes on | refused | LF-5 |
| `probes/builder_round2_probe.py`, `probes/builder_sandbox_live.py` | a live probe that opens or looks for a PR | refused | LF-5 |
| `lib/track_done_when.py` | runs a `check:` line of a track, and `gh` is an allowed program | refused | LF-5 |
| `lib/forge_check_run.py` | writes and reads check runs, over HTTP and **without `gh`** (`_api_request`); the guarded start has to cover it too | refused | LF-5 |
| `ci/test_stability_memory.py` | CI job logs: history only, decides no change | not measured | later |
| `lib/forge.py` | the GitHub side of the one module itself | moved | later |
| `lib/gh_failure.py` | rate limit, only to time a retry | not measured | later |
| `lib/merge_result_gate.py` | head, base and state decide about a change | moved | later |
| `lib/pr_carry_merge.py` | whether a change merged on its head | moved | later |
| `lib/pr_carry_seats.py` | head, base and state of a change | moved | later |
| `lib/publication_names.py` | repo visibility; no answer keeps the check on | refused | later |
| `pr_carry_cli.py` | the head of the change it carries | moved | later |
| `.github/workflows/`: `early-round.yml`, `vnx-ci.yml`, `vnx-ci-serial-truth.yml` and every other | runs, artifacts and issues | does not run | - |

`stage_origin.py`, `track_closeout.py`, `objective_reconcile_steps.py`, `review_cap_aftermath.py` and `blast_radius_sources.py` ask through a file above. `merge_replay_door.py` starts a stand-in for `gh`, never the real one.

### Readers of the number (LF-6)

`pr_number_from_pr_id` reads `L-1`; these go through it:

- **The join:** `normalise_pr_id` in the same file, and `_canonical_pr_id` in `closure_verifier.py`. Today they leave `L-1` as text, so an obligation would not find its number.
- **References to a PR:** `track_reconciler.py`, `report_to_receipt_converter.py`, `receipt_provenance.py`, `review_contract.py`, `receipt_outcome.py`, `deliverable_predecessor_gate.py`, `ci_attempts.py`, `backfill_track_dispatch_linkage.py`, `build_strategy_projection.py`, `planning_cli.py`, `pr_ready.py`.
- **Digits only:** `stage_origin.py`, `dispatch_cli.py`, `governed_lane.py`, `gate_register_emit.py`, `review_seat_evaluation.py`, `rework_metrics.py`, `_is_round_on_head` in `pr_merge.py`, the first argument of `commands/gate.sh`, and every `--pr` with `type=int`.
- **Numbers in text:** `PR_NUMBER` in `operator_steering_match.py` stops at six digits; `headless_dispatch_daemon.py`, `pr_discovery.py`, `gate_report_recovery.py`, `local_gate_runs.py`.
- **The end of a squash subject, `(#N)`:** `receipt_provenance.py` and `rework_blame_edges.py`. A local merge names its change in `VNX-Change`.
- **A ref or link:** `refs/pull/<n>/head` in `review_risk_class.py` and `cleanup_reviewed_worktrees.py` does not exist in a local origin, so they take the branch of the change; `gh_pr_ensure.py` reads the number from a link with `/pull/`.

Outside `scripts/` nothing builds a link with `/pull/`; `dashboard/` no longer exists. `packages/vnx-mods/voortgang/hooks/view.ts` shows any number as `PR #<n>`.

### Readers of the address of `origin`

- **They derive the project id, so the switch refuses on them:** `resolve_project_id` in `project_root.py` and `_project_id_from_git_remote` in `vnx_paths.py`. Both ignore a local path, so after the switch the id would be gone.
- **They only need an address or an owner and name:** `objective_reconcile.py` (the key of its cache), `ci_snapshot.py`, `chain_origin_anchor.py` (also for `forge_check_run.py` and `forge_project_target.py`), `gate_obligation_runner.py`, `cleanup_reviewed_worktrees.py` and `lane_publication.py` (the push).
- **Not about the project:** `vnx_cli/commands/update.py` and `release.py` read the address of the VNX install.

## Consequences

- LF-3 touches the door of every project. LF-2 to LF-13 do nothing for a project that is not in local mode.
- Nobody can switch before the safeguards exist: `vnx forge local` arrives in LF-14, after verify, adopt and the copy.
- When `vnx forge github` itself is broken, the branches are ordinary git branches in the bare repository and can be pushed by hand; the address of GitHub is in the mode record.
- A repository that allows no merge commit cannot return in this way. The switch says so before it starts.

## Alternatives

| Alternative | Why not |
|---|---|
| Only a review on a sha, without a merge command | a local merge still passes nothing, and that let a red test through |
| Key everything on base plus head | 128 files, 1,976 lines, and the rounds of one change fall apart at each new head |
| A local Forgejo or Gitea | a real server with its own API, accounts and updates; `gh` does not speak it, so the module is needed all the same |
| One GitHub PR per night, without a local mode | needs a push each night, and the source project may not push |
