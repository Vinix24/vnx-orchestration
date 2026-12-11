# retire-feature-plan-second-planning-layer: The tracks database is the only plan

Plan files (`FEATURE_PLAN.md`, `PR_QUEUE.md`) and the modules that parsed and generated them are retired. PR ids, closure stage and routing preflight now come from the tracks database and the dispatch register, and operators use the planning commands.

## How

List the queued work with `vnx horizon queue` (alias `vnx objective queue`; flags `--objective`, `--all`, `--json`, see `vnx horizon --help`). Per-PR closure names its dispatch and needs that dispatch's terminal receipt. See [horizon planning](../modules/horizon-planning.md).

## Modules

- [Horizon planning](../modules/horizon-planning.md)
- [State aggregator](../modules/state-aggregator.md)

## Pull requests

Track closed: 2026-10-27 (UTC).

[#2202](https://github.com/Vinix24/vnx-orchestration/pull/2202), [#2201](https://github.com/Vinix24/vnx-orchestration/pull/2201), [#2217](https://github.com/Vinix24/vnx-orchestration/pull/2217), [#2204](https://github.com/Vinix24/vnx-orchestration/pull/2204), [#2220](https://github.com/Vinix24/vnx-orchestration/pull/2220), [#2239](https://github.com/Vinix24/vnx-orchestration/pull/2239), [#2240](https://github.com/Vinix24/vnx-orchestration/pull/2240), [#2242](https://github.com/Vinix24/vnx-orchestration/pull/2242), [#2257](https://github.com/Vinix24/vnx-orchestration/pull/2257), [#2256](https://github.com/Vinix24/vnx-orchestration/pull/2256), [#2263](https://github.com/Vinix24/vnx-orchestration/pull/2263), [#2261](https://github.com/Vinix24/vnx-orchestration/pull/2261), [#2267](https://github.com/Vinix24/vnx-orchestration/pull/2267), [#2275](https://github.com/Vinix24/vnx-orchestration/pull/2275).
