# cost-ledger

Validates, prices and records provider runs in a cost ledger, using a spool when the ledger write fails. Totals use the last record per run and expose pending spool data as incomplete accounting.

Cost writers use caller identity (argument, store layout or marker), never an ambient project id. Unresolved runs go to `$VNX_DATA_HOME/provider_costs.unattributed.ndjson` (default `~/.vnx-data/`), under its own persistent sidecar lock. They retain run details, `reason` and `cwd`, log an ERROR and increment the project-id refusal counter. Doctor shows the last 24 hours' count, known amount and unreadable lines; these runs enter no project total ([ADR-094](../governance/decisions/ADR-094-unattributed-cost-ledger.md)).

The spool is replayed by the per-project launchd job `com.vnx.cost-ledger-replay.<project_id>` (`scripts/cost_ledger_replay_job.py`, every 300 s, killed after 20 s); a failing replay writes a `fail` or `stale` `cost-ledger` beacon.

Background: [cost tracking](../intelligence/COST_TRACKING_GUIDE.md).

## Failure it prevents

Without a ledger, spend is guessed from memory and a budget can be exceeded by concurrent runs. `record_run` validates and prices each run and refuses a line that claims what it cannot know (an amount without a source, a correction without `supersedes`); `aggregate_runs` totals the last record per run and exposes pending spool data as incomplete accounting rather than a clean total. A write that cannot reach the ledger goes to a spool (open for the write, closed for the replay), and an unattributable run goes to the unattributed file and enters no project total. Rows: [D-111](../core/safeguards/dispatch.md#d-111), [D-112](../core/safeguards/dispatch.md#d-112), [D-113](../core/safeguards/dispatch.md#d-113), [D-114](../core/safeguards/dispatch.md#d-114), [D-115](../core/safeguards/dispatch.md#d-115), [D-116](../core/safeguards/dispatch.md#d-116), [D-117](../core/safeguards/dispatch.md#d-117).

## Entry points

[`scripts/lib/cost_ledger.py::record_run`](../../scripts/lib/cost_ledger.py), [`scripts/lib/cost_ledger.py::aggregate_runs`](../../scripts/lib/cost_ledger.py).

## Tests

[tests/test_cost_ledger.py](../../tests/test_cost_ledger.py), [tests/test_cost_ledger_one_lock.py](../../tests/test_cost_ledger_one_lock.py).

## Decisions

[ADR-005](../governance/decisions/ADR-005-ndjson-audit-ledger-primary.md), [ADR-043](../governance/decisions/ADR-043-het-kostengrootboek.md).

## Flag

—
