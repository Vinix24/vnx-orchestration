# ADR-129: The merge door asks for a green Test stability on the exact head

**Status:** accepted
**Date:** 2026-12-29

## Decision

The merge door refuses a pull request without a green `Test stability` from GitHub Actions on the exact head it pinned. The operator decided this on 29 December (`B-20261229-7298cfe3`): on 28 December the job was right about a test on #3782, nobody had to read it, and that test turned main red the night after.

The gate `test_stability` looks once, directly after `merge_result`. A verdict never moves along to a new head. A cancelled run does not count beside another one; two others that differ are red. Every attempt on the head counts: a red job that is started again until it is green stays red, and only a new commit clears it. A job that was red because GitHub had a fault, and green after that, is what the way out below is for. GitHub shows only the last attempt unless it is asked for all of them. `VNX_TEST_STABILITY_MODE`, per project and with approval, is one of three. `off` (default) reads nothing and leaves no record, because another project has no such workflow. `warn` merges, prints the message with `WARN` and keeps the code on the record. `require` refuses; an unknown value, or one that cannot be read, counts as this.

The codes: `stability_red` (completed with anything but `success`, also `skipped` and `neutral`), `stability_running` (not completed, or its run is still alive), `stability_missing` (no such check, and nothing that can still make it) and `stability_unreadable` (the checks cannot be read, or an unknown state). **The way out** is `--override-stability "<reason>"`: this gate only, never with an empty reason, and the reason and the code stand on the merge receipt. No other flag opens it. **The way back** is the value `warn`.

**Evidence and limits.** 182 results on 122 pull requests: 171 stable, 8 broken, 1 unstable, 1 partial, 1 not measured. So false alarms are rare; the numbers say nothing about how often an unstable verdict is right. Six runs do not find a test that fails once in a few hundred. A pull request that changes the workflow or `scripts/ci/test_stability.py` is judged by its own version of it, so there the reviewers decide.
