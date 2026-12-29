# daily-metrics

Collects per-project day documents from discovered metric sources, retaining unknown records for missing required metrics. The daily command collects the catch-up window, runs ordered command steps and writes a health beacon.

Background: [daily metrics operations](../operations/DAILY_METRICS.md).

The nightly `daily` command also collects [ADR-097](../governance/decisions/ADR-097-ci-run-record.md)
GitHub attempt records into the central project's `state/ci_runs.ndjson` (`--state-dir`
overrides that destination). One `VNX_CI_RECORD_MAX_CALLS` budget covers the entire
14-day settled window, including repository discovery and all pages. Discovery starts
at the later of repository creation and `from_day - RERUN_HORIZON_DAYS` (30 days,
[GitHub's rerun eligibility limit](https://docs.github.com/en/actions/managing-workflow-runs-and-deployments/managing-workflow-runs/re-running-workflows-and-jobs)).
Creation bounds end on the last settled day. Searches over GitHub's 1,000-result
ceiling split by time, newest half first. Repository lookup and discovery use at most
one third of the call budget (rounded down, minimum two calls, never exceeding the
budget); the rest is reserved for attempt/job/PR reads. Each attempt's jobs are read
before the next attempt. The PR of a commit is asked once per night; a failed lookup is
not kept, so the next attempt of that commit asks again. Unread ranges still make coverage incomplete, even when
all identified window attempts were collected. `VNX_CI_WORKFLOWS` is a
comma-separated exact-name filter; empty selects all PR workflows. Each earlier
attempt is read separately. A stopped read cannot establish an earlier attempt's
timestamp/status: these unresolved attempts are named in the beacon, never guessed.
An attempt GitHub answers with something the writer cannot use (`source_invalid`: no JSON
object, a contradictory identity, an invalid timestamp, job list or PR association) is listed
once in `skipped_attempts` with run, attempt, reason and `detail`, and in `unreadable_count`
and `unreadable_attempts`. The beacon stays `ok` with `reason: null` up to
`VNX_CI_RUNS_MAX_UNREADABLE` of them (default 5) and fails above it. Coverage stays
`incomplete` either way, so the attempt metrics of that window stay unknown. A run list that
is not proven, a rate limit, a spent budget, a failed read (`source_missing`) and a stored
head that contradicts the run always fail.
A rerun of failed jobs carries the other jobs into the new attempt with their old times
(created at or after the attempt's start, completed at or before it). They count for neither
`queue_seconds` nor `critical_path_job` and do not make the attempt unreadable; when no job
with a time is left, both are `source_missing`.
`health/ci_runs.json` under the data root (the parent of `--state-dir` when overridden)
and a stderr JSON line report coverage, calls, skipped
attempts and failures. Incomplete coverage has `population_total: null`. Writer
failure leaves the other daily metrics running. The existing merged-PR metric is unchanged.
Both `ci_runs` and `daily_metrics` beacons are opt-in: absence alone is not a failure
on projects that never ran the nightly command. Existing beacons still report failures.
The top-level reason is the strongest actual blocking cause, in descending order:
`rate_limited`, `call_budget_exhausted`, `source_invalid`, `source_missing`.
A rate-limited initial repository lookup also reports `rate_limited` in the failing beacon.

Each validated line has six field wrappers. Test fields are `junit_not_configured`
without `VNX_CI_JUNIT_ARTIFACT`. With it, `sources/ci_junit.py` reads the artifact with
that exact name for each attempt, on the same call budget. GitHub lists artifacts per run
without an attempt number, so one belongs to an attempt only when run id and head match
and it was created between that attempt's `run_started_at` and `updated_at`. No artifact
of that name is `junit_artifact_missing`; none, several or a doubtful one for this attempt
is `junit_attempt_unverified`; a failed download, expired artifact, broken zip or
unsupported XML is `junit_unreadable`. Every `*.xml` in the zip is read. A DOCTYPE, a
suite-level failure, an unknown testcase child or a zip without testcases is unreadable.
Every declared `tests`, `failures`, `errors` and `skipped` count of a `testsuite` must
equal what its own direct testcases show; a `testsuites` total must equal the sum of its
suites. A mismatch is unreadable and the source names both numbers. Only for `tests`,
pytest's teardown error is accounted for: after a passed or skipped call one element
counts as two, and after a failed call its two elements count as one. Rerun markers do
not count as a failure. Test ids are `classname::name` (`file::name` without
a classname). `retry_pass_tests` joins tests that failed in an earlier attempt and passed
here with passing testcases carrying `flakyFailure`, `flakyError`, `rerunFailure` or
`rerunError`; retry attributes or properties are not recognised. Earlier results come
from the ledger or are read again; if any is unavailable the field is
`retry_history_unavailable` and its source lists the ids already observed. `junit_unknown`
in the beacon details names each unknown test field written or rebuilt that night. A budget/rate stop makes all six fields unknown for
identified completed attempts, including when the stop occurs during the PR lookup
after the attempt and its jobs were read. Unresolved Actions fields (including transient read
failures and records written by the earlier writer) are retried inside the catch-up
window; they remain issues/skipped attempts until resolved, with a failing beacon unless
they are unreadable attempts within the limit above.
Lines remain immutable, but one complete Actions observation may supersede an
unresolved observation with the same repository/project/run/attempt identity. The test
reasons `source_missing`, `source_invalid`, `junit_unreadable` and
`retry_history_unavailable` are retried too; `junit_not_configured`,
`junit_artifact_missing` and `junit_attempt_unverified` are final. A successor never
loses a known field; one that is itself unresolved must have complete Actions fields and
resolve more than the line it replaces. Readers must use `existing_records`, which
applies this rule and counts an identity once. Ledger readers must hold a shared `flock`;
writers hold its exclusive lock across validation, deduplication and append, including
short writes. A corrupt/partial existing line blocks further appends visibly.
When GitHub omits a PR association, the writer paginates the commit-associated PR
endpoint and accepts only one exact head-SHA match. This also covers fork and deleted
branches without guessing from branch names. Failed lookups remain blocking; malformed or
ambiguous ones make the attempt unreadable. Both are retried. A complete lookup without a match records `pr_id: null`
with `pr_id_unknown_reason: source_missing` once; that unknown alone does not fail
coverage because the four-part attempt identity is proven. A malformed association
makes the attempt unreadable. Unknown observations outside the catch-up window remain unknown;
collecting their settled window explicitly is required to retry them.

## CI attempt metrics (ADR-097 section 4)

`sources/ci.py` publishes six ids next to the unchanged merged-PR `ci_duration_seconds_median`;
`sources/ci_attempts.py` computes them. They are attempt metrics, a different population.
Population: the attempts of `state/ci_runs.ndjson` whose UTC `day` is the collected day
(`pull_request`, `completed`). Each record has `source`, `sample_size` and the population and
its unknown coverage in `details`. A field an attempt does not know, which the metric needs,
makes the value `None` with a reason; the partial figures stay in `details`.

| Id | Definition | Unknown reasons |
|---|---|---|
| `ci_attempt_wall_seconds_p50`, `_p90` | `wall_seconds` over green first attempts (`success`, `run_attempt == 1`) | `wall_unknown_for_<n>_attempts`, `no_green_first_attempts` |
| `ci_critical_path_job_share` | share of the job most often the critical path (tie: the name that sorts first, in `details.job`) | `critical_path_unknown_for_<n>_attempts` |
| `ci_red_share` | `failure` and `timed_out` over completed attempts; other conclusions in `details.other_conclusions` | `conclusion_unknown_for_<n>_attempts` (any unknown conclusion) |
| `ci_retry_pass_share` | attempts with a confirmed `retry_pass_tests` id over completed attempts | `retry_pass_unknown_for_<n>_attempts` |
| `ci_red_repair_rounds_per_merged_pr` | dispatches `<dlv>-rN` of the day's merged PRs fired after a red head with every review seat present and none FAIL, per merged PR | `repair_round_unattributed_<n>`, `dispatch_records_missing`, `dispatch_records_unreadable` |

Every id also gives `ci_runs_missing`, `ci_runs_unreadable`, `ci_runs_incomplete` (the
`ci_runs` beacon marks the day incomplete) or `no_ci_attempts_on_day`; the repair metric
also the merged-PR population reasons. A repair round is tied to the latest head of its
PR whose attempts had completed before the fire time (dispatch receipt `dispatch_started`,
else `dispatches.created_at`); a round without such a head, or without complete seat
evidence, is listed in `details.unknown_rounds`. A round whose PR no dispatch record names
is listed in `details.rounds_without_pr` and does not block. `baseline_7d` uses the
existing 7-day window: pooled quantiles for the wall times, the mean of day values for the
rest.

## CI proposal rules (ADR-097 section 4, M4b)

Rows of `proposal_rules.RULES` for the M4a metrics. Thresholds are the T0's starting values.

| metric | direction | trigger | day minimum |
|---|---|---|---|
| `ci_attempt_wall_seconds_p50` | lower | ratio 1.25 and difference 120 s | 8 attempts |
| `ci_attempt_wall_seconds_p90` | lower | ratio 1.25 and difference 300 s | 8 attempts |
| `ci_red_share` | lower | difference 0.15 | 8 attempts |
| `ci_retry_pass_share` | lower | difference 0.10 | 8 attempts |
| `ci_red_repair_rounds_per_merged_pr` | lower | ratio 1.5 and difference 0.25 | 5 merged PRs |

`ci_critical_path_job_share` has no row: it names a job, not better or worse. Its `details.job`
goes into the deliverable title of the two wall-time rules.

- **Seven full days.** `Rule.min_full_days = 7` on these rows only: each of the 7 UTC days before
  the metric day needs a `final` day file with a numeric value for the metric, else the key is
  skipped with `baseline_not_full`. `baseline.MIN_FINAL_DAYS` (4) is unchanged.
- **Shared cap.** Still `proposal_ledger.SLOTS_PER_DAY = 3` per project per day, across all rules.
- **Deliverable.** Track `ci-cost-and-merge-cadence`, `output_kind` `pr`, `task_class`
  `01_code_generation`; the title names the metric, the day value against the baseline and, for
  wall times, the critical-path job. The `proposed` event also carries `expected_effect`. The
  older rows write neither field.

## Failure it prevents

Without it, a decision about a project's throughput, CI cost or review quality rests on stale or missing numbers, or on a gap that reads as zero. `collect_day` gathers per-project day documents and keeps a record unknown, with a reason, when a required metric is missing; `_run_daily` collects the catch-up window and writes a health beacon, and an unresolved or incomplete read keeps the beacon failing instead of guessing a value. It is a measurement module and has no refusal of its own. No catalogue row yet.

## Entry points

[`scripts/lib/daily_metrics/collect.py::collect_day`](../../scripts/lib/daily_metrics/collect.py), [`scripts/daily_metrics.py::_run_daily`](../../scripts/daily_metrics.py).

## Tests

[tests/test_daily_metrics/test_collect.py](../../tests/test_daily_metrics/test_collect.py), [tests/test_daily_metrics/test_cli.py](../../tests/test_daily_metrics/test_cli.py).

## Decisions

[ADR-063](../governance/decisions/ADR-063-dagelijkse-doorloopmeting.md).

## Flag

—
