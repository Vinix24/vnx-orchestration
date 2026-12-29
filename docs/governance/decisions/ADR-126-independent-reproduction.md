# ADR-126 - An independent reproduction of a finding

**Status:** Proposed 2026-12-28 (track `worker-verification-layers`, WV-2, dispatch `fix-20261228-adr-reproduction`). Accepted when it merges.
**Date:** 2026-12-28
**Decided by:** the T0. RP-1 to RP-3 build these decisions and cite them by number.
**Cross-refs:** ADR-005 (ledger first), ADR-007 (project id in every key; no table here), ADR-035 (the receipt, and red-on-base in section 12), ADR-063 (unknown is never zero), ADR-087 (configuration layers), ADR-100 (the builder sandbox, and which providers may build).

**Deterministic or model.** One part needs a model: turning the text of a finding into a test, because that text is open language. Everything around it is deterministic: what the model is given, the two runs, the verdict, the independence check, the limit and the ledger.

## Context

A PR that repairs a bug brings its own test. `red_on_base` runs that test on the old and the new code, so a builder cannot claim a red that was not there. The builder still chooses what the test proves: a test can be red on the old code, green on the new code, and miss the finding. Checked in the code of 2026-12-28:

- **A worktree hides nothing.** `create_dispatch_worktree` accepts a full commit id as base, but the worktree shares objects and refs with the repository. The claude sandbox denies secrets and stores for reading, not the main checkout or the worktree of the builder.
- **The lane publishes what a worker commits.** `_lane_publish` pushes commits and opens a PR. No role is excepted.
- **The door starts only claude as a worker with a sandbox.** `_provider_reject` refuses kimi, codex and the harness lanes. The switch that admits codex is part 4 of the ADR-100 amendment of 2026-12-27, and is not built.
- **The receipt is written before a program could give a verdict**, and a ledger line is never rewritten.

## Decision

**1. The verifier gets the text of the finding, the old commit as its worktree, and the two paths it may write.** Not the PR number, the branch, the diff, the report of the builder, the new commit or the new test.

- The T0 writes the finding as a symptom: what goes wrong, with which input. A text that names the repair would lead the verifier to the test of the builder.
- The old commit is the commit the finding was made on, or the merge base of the PR. It must be an ancestor of the new commit; otherwise the program refuses, because the two sides then differ by more than the PR.
- The dispatch gets an id of its own, never `<build>-rN`: `lane_inputs` copies the earlier reports of the same delivery into the worktree.

| Kept from the verifier | Can the lane withhold it today? |
|---|---|
| PR number, branch, diff, new commit id | from the prompt, yes; from the shared refs and objects, no |
| Report of the builder | yes: the sandbox denies the store, and the id of its own keeps it out of `.vnx/inputs/` |
| New test | from the prompt, yes; in the shared objects, the main checkout and the worktree of the builder, no |

**2. A record and a check of the transcript are enough; a clone is not made.** A clone without the other refs does not help while the original repository stays readable on the same disk, and it needs a second kind of worktree in every lane.

- **The record** is the stored final prompt with its hash (`final_prompt_path` and `final_prompt_sha256`). Before the start it is searched for the identifiers of the repair: the new commit id from seven characters, the PR number, and the branch or dispatch id of a build. A hit, or a prompt that was not stored, refuses the start.
- **The check** reads the archived events of the run (`events_path`), for the same identifiers in calls and results. In the calls it also looks for a path in the main checkout or in another worktree, and for a git command that reads other refs (`--all`, `origin/`, `refs/`, `fetch`).
- A hit in the transcript gives `tainted`. A missing, empty or unreadable archive gives `unmeasured`. Both make the verdict `unusable`; only `clean` lets it count.
- **What stays unproven:** `clean` means that no known trace was found. A command that builds a ref name from pieces, or reads the object files itself, is not seen. The check catches a verifier that looks around, not one that hides it.

**3. The verifier writes one test file and a report, in a new role `finding-verifier`.** The file is `tests/test_independent_reproduction.py`; the report is the normal one.

- **Why a new role:** `quality-engineer` must commit, and `code-reviewer` writes only a report and has a text about reading a diff. Changing either would change its other work.
- The profile denies `Edit`, `MultiEdit`, `git add`, `git commit` and `git push`, and its write scope is the two paths. That scope is no boundary today: `VNX_ENFORCE_WORKER_PERMISSIONS` is off by default, and the sandbox lets a worker write in its whole worktree.
- **The boundary is what the lane takes.** For this role it copies the one test file to the store, with `lane_publication._read_regular` (no symlink, a size limit), and collects the report. It pushes nothing, opens no PR, does no salvage, and removes the tree as disposable. A change to code is lost with the tree.
- The role joins `phantom_guard.REVIEW_ROLES`, because it leaves no diff, and `_REVIEW_ROLES` of the enricher, so it gets no repo map.

**4. The file holds one test, and a plain `assert` decides it.** One finding then has one result, and no rule is needed to add up several.

- Exactly one collected test, without parameters. It imports no helper from `tests/`.
- `is_assertion_failure` accepts only an `AssertionError`. `pytest.fail` and a `pytest.raises` that sees no exception give another exception, so they are `unusable`. When the symptom is an exception, the test catches it and asserts on it. The role text says this.

**5. The machine gives the verdict; the opinion of the model in its report is never read.** A new program, `scripts/reproduce_finding.py`, makes a tree of the old and a tree of the new commit, puts the stored file in both, and runs it on both.

| Function of `red_on_base` | Use |
|---|---|
| `read_side`, `read_junit`, `read_manifest`, `outcome_for`, `is_assertion_failure` | as they are |
| `run_side` | gains two optional arguments, an environment and a command in front of pytest; without them nothing changes for CI |
| `copy_head_tests` | as it is, with the trees the other way round: source is the old tree, target the new one |
| `changed_helpers` | as it is, called in both directions, for the files below `tests/` that differ |
| `verify` | not used: it takes the tests from the new commit |
| `compare`, `classify_verdict` | not used: every red on the new side becomes `fails_on_head`, and whether that red was an assertion is lost |

- **The test surroundings come from the old commit.** The program writes the file in the old tree. The new tree gets the whole of `tests/`, the root conftest and the pytest settings (`pytest.ini`, `pyproject.toml` and the other files pytest reads them from) of the old one. One of these that only the new commit has is deleted there. A conftest or a setting of the builder can then not turn the test green. When the new code needs its own, the result can be a false red, not a false `confirmed`.
- **The file is code from a model, so it runs in a sandbox.** It gets no network, writes in each run only in the tree and the folder of that run, reads no secrets or stores, and has an environment without keys (`env_scrub_patterns.scrub_env`) and an empty `HOME`. Without that sandbox the program refuses, as ADR-100 does for a lane.
- **Each side runs twice.** Two outcomes that differ are `unusable`: a test that depends on the clock would otherwise confirm by chance.

**6. Five verdicts, a closed set.** "Red" is an assertion failure and nothing else.

| Verdict | Old | New | What the T0 does next |
|---|---|---|---|
| `confirmed` | red | green | Reads whether the test asserts the symptom of the finding. If so, the repair is shown for this input, and the review goes on |
| `not_reproduced` | green | green | Keeps the finding open. It asks once more with a sharper text, or decides on the reading of the reviewer |
| `not_repaired` | red | red | Sends the builder back with the test file and both outputs |
| `wrong_way_round` | green | red | Treats it as a possible regression: reads the test, and sends the builder back when the asserted behaviour is right |
| `unusable` | anything else | anything else | Reads the reason and draws no conclusion about the finding |

- `unusable` holds: an error that is no assertion, a collection error, a skip, a timeout, a missing side, more or fewer than one test, two runs that differ, and `tainted` or `unmeasured`. The line names which.
- **A finding that cannot be reproduced is no proof that it was wrong.** No code closes, lowers or rejects a finding on `not_reproduced`.
- **`confirmed` does not say that the test fits the finding.** The machine shows that one asserted behaviour changed; a person or the T0 reads whether it is the right one.
- **Without a repair there is no verdict.** For a blocker that the builder calls wrong, the program runs the old side only and records `old_side` with `red`, `green` or `unusable`. The five verdicts follow when a new commit exists, with the same file and no second model run.

**7. The evidence has a ledger of its own: `reproductions.ndjson` in the state directory of the project.** The receipt of the verifier exists before the program runs, ADR-005 forbids to rewrite it, and ADR-035 has no field for two commits and a verdict. The receipt stays an ordinary one; the two are joined on `project_id` and `dispatch_id`.

- **`asked`**, written before the dispatch starts: project, dispatch, finding id, hash of the finding text, old commit, provider and model, and the builds it was held against.
- **`result`**, one per run of the program: the same keys, plus the new commit (`null` for `old_side`), the sha256 of the test file, the outcome per side, the independence, the verdict, the reason and the path of the evidence.
- The evidence is the folder `reproductions/<dispatch-id>/` beside the ledger: the test file, and per run the JUnit files and the manifests. The files are durable before the line that names them. A run whose line cannot be written has no verdict.
- **A verdict holds for the two commits in its line.** When the head of the PR moves on, a reader compares it with the new commit and shows `stale`, never the old verdict. The program runs the stored file again on the new head: no model, a new line.

**8. The reproduction stays evidence; the T0 may add it to the PR as a test.** By default it does not enter the repository. The test of the builder normally covers the same behaviour, and each extra test costs time in every later CI run and in every later change of that code.

- The T0 adds it when it proves something the test of the builder misses. A builder then commits it under a normal name in the normal test file, and it is reviewed like any test.
- From then on it is a test of the PR and no longer independent. The stored file and its hash remain the evidence.

**9. It runs only when the T0 asks, and one key holds the switch and the limit.** Each request costs a build slot and a model run. The key is `VNX_REPRODUCTION_PER_DAY` in `scripts/lib/config_registry.py`: an integer with scope `project`, minimum 0 and default 0. Zero is off, a higher number is the limit per project and day.

- **The T0 asks for:** a blocker that the builder calls wrong; a repaired bug on a path of permissions, secrets or data loss; a finding that came back after a round that said it was repaired.
- **The T0 does not ask for** a finding about style, documents or design, or one without an input that shows it.
- The command counts the `asked` lines of the day under the lock of the ledger, so two requests cannot both take the last place. An unreadable key or ledger refuses. A new run on a moved head has no model and does not count.

**10. Provider and model are a free choice per dispatch, but never a model that built the repair.** A model that repeats its own reading of the finding is no second opinion.

- `review_vendor.py` holds this rule for reviewers. `resolve_builder_vendor` and the comparison with `comparable_model_name` fit as they are. `vendor_match_hop` does not: it takes a review gate and not a dispatch, lets a reviewer through when the builder is unknown, and follows `VNX_REVIEW_SAME_MODEL_GATES`.
- Here every build of the PR counts, read from the `Dispatch-ID` lines of the commits between old and new. An unknown builder, an unknown model or a spec without a model refuses. There is no exception list.
- The same vendor with another model is allowed, as for a review.
- **Free within what the door admits.** Today that means claude for a verifier that writes and runs a test. This ADR opens no lane: a verifier that is not claude waits for part 4 of ADR-100. Codex then fits well, because its boundary also closes the main checkout and the other worktrees; the shared objects and refs stay readable.

**11. What this does not do.** It blocks no merge in this version: no gate, no required check and no merge door reads the ledger. It replaces no review and no `red_on_base` run, and it judges no design. It covers findings that a pytest test can show.

The parts that build these decisions, each below 300 changed lines:

| Part | Builds | Proves |
|---|---|---|
| RP-1 | the role `finding-verifier`, and what the lane takes from it (decisions 3 and 4) | a verifier that commits or changes code leaves no push, no PR and no code; its test file arrives byte for byte |
| RP-2 | `scripts/reproduce_finding.py` with the sandbox, the verdicts and the `result` line (decisions 5 to 7) | each verdict on a small repository; every missing or malformed piece of evidence is `unusable`; a conftest of the new commit changes nothing |
| RP-3 | the request with its key, the model rule and the independence check (decisions 1, 2, 9 and 10), and the proof on two real findings | a full request with a claude verifier and one that is not claude |

The two findings for RP-3. Both old commits showed the symptom and both new ones did not, in a direct call on 2026-12-28:

| PR | Finding | Old | New | Verifier |
|---|---|---|---|---|
| #3751 | the rotation of a ledger cuts a record in two at a U+2028 inside a string | `78912ba15` | `3440ea25b` | claude, not the sonnet model that built it |
| #3487 | an advisory message that quotes `[BLOCKING]` counts as a rejection | `bbf4c4a62` | `6511fdf52` | not claude, once the door admits one |

RP-3 can merge with the first proof. The track stays open until the second one exists; a second claude run does not replace it.

## Consequences

- A `confirmed` costs the T0 one test to read, instead of a round to find out that the test of the builder missed the finding.
- A verifier that looks around the machine makes its own work `unusable`. RP-3 counts how often that happens on honest runs, before anyone raises the limit.
- Until the door admits a second provider, independence means another claude model.
- The sandbox of RP-2 is macOS only, as in ADR-100. On Linux the program refuses.

## The way back

Set the key to 0: no new request starts, and nothing else reads the ledger. A revert of the parts leaves the ledger and its evidence as history.

## Alternatives

- **The verifier reads the diff and judges it.** Rejected: that is a review, which exists, and its verdict is again the opinion of a model.
- **The builder writes two tests.** Rejected: both come from the same reading of the finding, so they miss the same thing.
- **Mutation testing on the changed lines.** Rejected: it shows that tests notice changes in the new code, not that the new code repairs the finding.
