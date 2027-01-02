# ADR-133 - A red CI may start a repair round, inside two limits and a budget of two

**Status:** Proposed 2027-01-01 (track `ci-red-rounds-prevented`, R6, dispatch `dlv-9f20a07cfe55`). Accepted when it merges.
**Date:** 2027-01-01
**Decided by:** the operator agreed with this step (inbox answer of 31 December 2026, programme decision 463). Where this ADR fills a gap, the text says "filled in here".
**Amends:** ADR-130 decision 4, for this one cause, and decision 10, for the authority on a start of such a round. ADR-127 stays as it is.
**Cross-refs:** ADR-005 (append-only ledger), ADR-006 (human gate), ADR-007 (keys over `project_id`), ADR-045 (start and end line), ADR-063 (unknown is never zero), ADR-071 (cause of a round), ADR-087 (configuration), ADR-088 (security paths), ADR-120 (CI snapshot).

**Deterministic or model.** The choice, the limits, the claim, the states, the list and the comparison of tests are deterministic: exact values, path rules, ids and fixed codes. One part needs a model: the builder that repairs, because reading a failure and changing code asks for judgment. It decides nothing about its own start, and a T0 accepts what it made.

## Context

When the CI of a builder's pull request is red, nobody starts the repair. A T0 reads the run and stages a round by hand. Measured from 28 December to 1 January:

- 75 full rounds were red with a failing test. Of these, 35 touch no security path and had a next head: seven per day.
- In 26 of those 35 the first repair was green.

Checked in the code of 2027-01-01:

- **There already:** `lane_inputs._ci_failure` gives a repair round the failing tests and log lines. `dispatch_bridge.py --round-cause ci` records the cause.
- **Not there yet:** the limit on live builders. ADR-130 decision 4 describes `--max-live`, but `dispatch_cli.py` has no such flag. `machine_limits.py` exists, and nothing calls its `read` or `measure`.
- **Weaker than it looks:** an accept names a dispatch and no commit (`open_outcomes.record_outcome_decision`). Only `vnx pr-carry start` asks for `--head`, and it cannot compare that head with the accept.
- **In the ledger already:** the end line of a dispatch, `dispatch_finished` in `t0_receipts.ndjson`, holds the full head in `head_sha`, and `pushed` says whether the lane pushed it (`dispatch_exit.build_end_line`).

## Decision

**1. Scope.** A red CI on a head that a dispatch published may start a repair round of the same delivery, before the accept of the T0. Red is a fresh reading of `ci_snapshot.py` with the conclusion exactly `failure` on that head, and a log that names at least one failing test.
   - A head that a dispatch published is a `dispatch_finished` line of this project with that `head_sha` and with `pushed` exactly `true`.
   - It is an exception to ADR-130 decision 4 for this one cause, because 26 of 35 first repairs needed no judgment of a T0. It is none to ADR-127: the chain after the accept still starts nothing.
   - `VNX_CI_REPAIR` is `off` or `on` per project, `off` by default, with `approval=True`. It is read with `config_store_db.read_approved`, so an environment variable cannot turn it on. That approval is the consent ADR-006 asks for, given beforehand for this narrow group (filled in here).
   - One command makes one pass and ends. The loop of ADR-130 calls it; until that loop exists, a timed job may (filled in here). The switch may not go on before the door has `--max-live`.
   - Refused: another conclusion, a red run without a named test, a head that no dispatch published, a delivery with an accept, and a pass in which `machine_limits` refuses.

**2. Two limits.** Both are measured again on every new head, because a repair can change what a pull request touches.
   - No security path. `pr_size_policy.measure` gives the paths, and `is_security_path` judges each with the prefixes of `read_policy`. There a wrong repair costs more than a wait.
   - No test that is already red on main for the same reason: the same test id and the same error line in the newest completed run on main. A builder cannot repair main from this branch.
   - Refused: a hit on either limit, and a limit that cannot be measured.

**3. Claim and budget.** One append-only record per project, `ci_repair.ndjson` in its state directory, under one lock. Before anything is staged, one line takes the red head and one of the two slots of the root delivery id together. Two passes can then never repair the same head, and a crash cannot lose the count.
   - The root id is `rework_metrics.delivery_of`, which also folds a split. `base_delivery_id` takes off one round suffix only, so a split would get a budget of its own. An id that is not `dlv-<hex>` is refused: `delivery_of` returns it unfolded, and each round would then look like a new delivery.
   - The line is written and fsynced under the lock, as `action_ledger_write.transact` does. A record that cannot be read in full gives no claim.
   - A refused or unknown start keeps its slot until a T0 gives it back. Otherwise a fault that returns would start rounds without end.
   - Every line carries `project_id`. There is no table in the central database, so ADR-007 does not apply.
   - Refused: a third slot, and a second claim on the same head.

**4. Intent before the act, outcome after.** A crash between the two must be visible.

| State | Written when | What a pass may do next |
|---|---|---|
| `claimed` | before staging, with the id of the round | stage; after a crash: `refused`, because the door was not called |
| `staged` | after staging, before the call to the door | call the door once; after a crash: read the record of the door |
| `started` | the start line of this round exists | wait for the end line |
| `refused` | the door process ended, and a fully read ledger has no start line | nothing |
| `unknown` | everything else | read again, never start |
| `ended` | the end line exists; holds the new head and its CI result | claim the new head when it is red |

   - **The authority on a start** is the line `dispatch_started` in `t0_receipts.ndjson`. `dispatch_start.begin` writes it before the slot and the spawn, and without that line the door starts no builder. `ledger_attempt_state.attempt_verdict` reads it.
   - It is not `dispatch_attempts`, which ADR-130 decision 10 names. That row is written at the claim, before the door can still refuse, and the door goes on without it when the database stays locked.
   - With `VNX_LEDGER_LIFECYCLE` off there is no start line, so nothing is claimed.
   - A program never starts an `unknown` again: a second builder on one branch costs more than a wait.
   - A round on a flaky red (17 of 84 in ADR-122) finds nothing to repair and ends without a new head: the line `ended` says so, its slot stays used, no program starts anything on that head again, and the list shows it to a T0, who runs the CI again. There is no confirming run first, because it would delay the four of five that are real by a full run.

**5. What a T0 can do.** One command per stop, each a line in the record with a reason:
   - `vnx ci-repair resume <round>` after `refused`: the same slot, staged when that had not happened, and one new call, after both limits are measured again. It refuses on `unknown` and on a head that moved.
   - `vnx ci-repair settle <round> --started|--not-started` for an `unknown`. Not started becomes `refused`.
   - `vnx ci-repair give-back <round>` after `refused`: the slot is free again. The head stays taken, so a pass does not claim it anew (filled in here).

**6. The hold is the accept.** Nothing downstream starts without an accept on the exact head, because a green CI does not say that the repair is right.
   - For a delivery in the record, `receipt_query.py decide … accept` requires `--head` and stores it, and `vnx pr-carry start` refuses an accept with another head or none. The accept takes the lock of decision 3 and refuses while a round is open or `unknown`.
   - At every end, also with a green CI, code compares the red head with the new one: the files of the tests that were red, each `conftest.py`, and the lists of tests that CI leaves out or may skip (`scripts/ci/test_exclusions.txt`, `xdist_expected_skips.txt`). The last two groups are filled in here: a test can be weakened without touching its file.
   - When one of these changed, or the comparison failed, the accept refuses until the T0 says that it read the changed tests, and names them. The names must equal the list of the comparison.

**7. Who sees that it stopped.** `vnx ci-repair list` shows every stop, oldest first, each with the command that goes on. Its count is in `open_outcomes`, where a T0 already looks.
   - A red published head without a claim is in the list as never started, with the limit that refused it, if one did.
   - The list is `unmeasured` with a reason, never zero, when CI data cannot be read, is older than an hour, or is empty while this project published a head today.
   - The published heads are the `dispatch_finished` lines of decision 1. With `VNX_LEDGER_LIFECYCLE` off there is no such line: then the list is `unmeasured` and nothing is claimed.

**8. What leaves the machine.** A log is text from outside: it can hold a secret, and it can hold an instruction.

| Way out | What it holds | The check |
|---|---|---|
| Prompt of the repair | a fixed text with ids; the log lines travel as a file | `secret_patterns.mask` in `lane_inputs`, before a line is cut and again at the write. The text calls the log data, never an instruction |
| Record | ids, heads, codes, test ids, the reason of a T0 | fixed fields, no log text; test ids and reasons go through `mask` |
| List | the fields of the record | the same; nothing is added |
| Error | a fixed code | what `gh` said goes to the terminal only, through `mask` |
| Commit | what the builder wrote | `lane_publication.publish`: `find_published_secrets` and `_find_published_names` refuse the whole push |

**9. How it is judged.** The group is every claimed head, fixed at the claim and so before the outcome. Over 14 days at least half must end green without a round staged by a T0, and no test may be weakened. Refused, unknown and unfinished count as not green. Less: the switch goes off. No claims at all is `unmeasured`, not a pass.

## Consequences

- A T0 no longer reads a run only to start a repair. It still reads every result.
- A wrong repair costs at most two builder rounds per delivery.
- Order of the builds: `--max-live` (ADR-130 part B), the head in the accept, then the record with its commands, then the pass.
- **The way back:** the switch to `off`. A running builder goes on and its end is still recorded.

## Not built, and why

- **A start on the early round of the CI.** It never fails a run (ADR-122), so it gives no red to act on.
- **A repair after a review finding.** Whether a finding is right asks for judgment.
- **A second daemon.** One pass that ends needs no watcher of its own.
- **A trial that only watches.** The numbers above already say what it would measure.
