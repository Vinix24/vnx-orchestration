# pool

Manages worker-pool membership and scaling per project and pool.
Each tick reaps dead workers before deciding and executing a scaling action, then records the decision and updates pool size after membership changes.
Background: [parallel execution contract](../contracts/MULTI_TRACK_PARALLEL_EXECUTION_CONTRACT.md).

## Bundle provider and model

[`scripts/lib/pool_worker_runner.py::run`](../../scripts/lib/pool_worker_runner.py)
uses both `target_profile.provider` and `target_profile.model` when the bundle
supplies a whole pair. Neither `--model` nor `VNX_DISPATCH_MODEL` overrides it.
The existing `Executing` delivery log records `bundle_pair: whole`.

Without any pair, AG-2b resolves through `worker_registry.resolve_worker`:
`target_profile.pool_id`, otherwise `--pool-id` (default `default`), selects the
pool. An explicit `--model` is the resolver's spec source. The log records
`bundle_pair: absent`. Null and empty values count as absent. The runner does
not independently read `VNX_DISPATCH_MODEL`. A half pair (only
`target_profile.provider` or only `target_profile.model`) is refused (AG-2s):
the runner logs ERROR `Worker resolution refused for dispatch '<id>': dispatch
'<id>' has target_profile.<present> but no target_profile.<missing>:
bundle_pair_incomplete; re-stage it` and returns delivery failure (exit code 1).
Nothing is filled from the registry; the dispatch must be re-staged with a whole
pair. Other registry errors also log ERROR and return delivery failure.

The same resolver supplies T1–T3 in `vnx_start_runtime` and the selected terminal
in `headless_dispatch_daemon`, including reroutes. Stored/env terminal overrides
keep resolver precedence. The shipped registry gives these builders and the
pool `claude`/`sonnet`. Missing or invalid registry data refuses startup instead
of selecting a provider in code. `dispatch_prepare.prepare` requires its caller
to supply the resolved model; the subprocess delivery caller already does so.
If the daemon cannot import a worker-resolution dependency, it logs the terminal
and import error and returns delivery failure while retaining the original lease identity.

Inventory the actual broker bundles before that transition with
`python3 scripts/bundle_pair_inventory.py --project-id vnx-dev --json` (omit
`--json` for text). The existing project-store resolver selects the store; the
command reads its broker rows and the same `bundle.json` paths as the consumer.
It includes queued/ready, claimed/delivering, recovered, timed-out and failed
deliveries, with per-bundle `whole`, `partial` or `absent` states and totals.
Missing, corrupt or unsafe bundles are reported as `error` and cause exit 1;
unreadable stores or unknown broker states also fail. It never rewrites bundles
or broker state. Null and empty pair fields count as absent, matching AG-2p.

## Failure it prevents

Without the pool manager, dead workers would stay counted as members and scaling would act on a stale size. Each `PoolManager.tick` reaps dead workers first, then decides and executes the scaling action, records the decision and updates the pool size. A dispatch bundle with only half a provider/model pair is refused (`bundle_pair_incomplete`) instead of being filled from the registry. No catalogue row yet.

## Entry points

- [`scripts/lib/pool_manager.py::PoolManager.tick`](../../scripts/lib/pool_manager.py)
- [`vnx_cli/commands/pool.py::main`](../../vnx_cli/commands/pool.py)

## Tests

- [tests/test_pool_tick_reap_decide_execute.py](../../tests/test_pool_tick_reap_decide_execute.py)
- [tests/test_pool_manager_door_route.py](../../tests/test_pool_manager_door_route.py)
- [tests/test_pool_worker_runner.py](../../tests/test_pool_worker_runner.py)

## Decisions

[ADR-018](../governance/decisions/ADR-018-elastic-worker-pool.md), [ADR-042](../governance/decisions/ADR-042-harness-contract.md)

## Flag

—
