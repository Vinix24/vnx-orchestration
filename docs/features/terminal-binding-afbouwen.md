# terminal-binding-afbouwen: Live work replaces terminal state

The state view fills its terminals block from lease rows instead of tmux, and the receipt no longer carries `terminal_snapshot`. The worker terminals lose their adapter selector, the legacy `.md` promote flow is retired, and the pool worker starts through the dispatch door. Provider-aware pane injection moved into a library of its own, which tmux-laag-opruimen C7 removed with the dispatcher.

## How

No new command: read what is running with `vnx status` (see `vnx status --help`) and the [pool operations runbook](../operations/POOL_OPERATIONS.md). Remaining tmux rollback code is described in [TMUX spawn lane](../operations/TMUX_SPAWN_LANE.md).

## Modules

- [State aggregator](../modules/state-aggregator.md)
- [Pool](../modules/pool.md)
- [Headless dispatch routing](../modules/headless-dispatch-routing.md)

## Pull requests

Track closed: 2026-11-05 (UTC).

[#2294](https://github.com/Vinix24/vnx-orchestration/pull/2294), [#2296](https://github.com/Vinix24/vnx-orchestration/pull/2296), [#2312](https://github.com/Vinix24/vnx-orchestration/pull/2312), [#2297](https://github.com/Vinix24/vnx-orchestration/pull/2297), [#2298](https://github.com/Vinix24/vnx-orchestration/pull/2298), [#2309](https://github.com/Vinix24/vnx-orchestration/pull/2309), [#2330](https://github.com/Vinix24/vnx-orchestration/pull/2330), [#2343](https://github.com/Vinix24/vnx-orchestration/pull/2343).
