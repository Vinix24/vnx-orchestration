# tmux-laag-opruimen: The tmux layer is gone

VNX once ran workers in tmux panes. A markdown dispatcher scanned `dispatches/pending/*.md` and typed each dispatch into a pane, and a set of shell daemons around it watched the queue, the panes and each other. That layer is removed. `vnx dispatch` starts a headless worker in its own worktree, the lane collects the report, and the receipt processor under launchd writes the receipt.

## What took over

| Job | Now |
|---|---|
| Deliver a dispatch | the door, `vnx dispatch` (`scripts/lib/dispatch_cli.py`, `run_dispatch`) |
| Run a worker | a headless lane in its own worktree (`scripts/lib/dispatch_envelope.py`) |
| Approve before a run | the staged bundle (`vnx dispatch stage`, ADR-006) |
| Keep daemons alive | launchd (`scripts/launchd/`, register in `scripts/lib/daemon_register.py`) |
| Replay the cost-ledger spool | `com.vnx.cost-ledger-replay.<project_id>` (`scripts/cost_ledger_replay_job.py`) |
| Report to receipt | `scripts/receipt_processor.sh` under `com.vnx.receipt-processor.<project_id>` |
| Tell T0 what needs a decision | pull: `scripts/receipt_query.py open-outcomes` |

## What stays, and why

- `scripts/commands/start.sh`: `vnx start` opens the tmux session with the T0 pane only.
- `scripts/commands/stop.sh`: `vnx stop` ends that session and the processes `vnx start` started.
- The T0 rotation (`scripts/t0_rotate_spawn.sh`): it hands the T0 over to a new tmux window.
- The count of `dispatches/queue/` in `scripts/generate_valid_dashboard.sh` and `scripts/generate_t0_brief.sh`: nothing writes to or reads work from that folder any more (the queue watcher script and its register row are removed), so a file dropped there by hand stays visible.
- `scripts/lib/tmux_session_profile.py`: `start.sh` saves the session profile with it and `vnx recover` reads it (`scripts/lib/vnx_recovery_phases.py`).

## Pull requests and proof

Results measured on 2026-12-12. `python3 scripts/ci/check_retired_paths.py` also returns rc=0: none of the 211 retired entries is present or referenced.

| Row | PR | What went | Command | Result |
|---|---|---|---|---|
| C0 | [#3283](https://github.com/Vinix24/vnx-orchestration/pull/3283) | daemon register parsed out of the supervisor script | `git grep -nP 'vnx_supervisor_simple' -- scripts/lib/daemon_register.py ':!scripts/ci/retired_paths.d'` | 0 lines |
| C1 | [#3287](https://github.com/Vinix24/vnx-orchestration/pull/3287) | cost-ledger replay tick in the dispatcher prelude, now its own launchd job | `git grep -nP '^_maybe_cost_ledger_replay' -- scripts ':!scripts/ci/retired_paths.d'` | 0 lines |
| D2 | [#3288](https://github.com/Vinix24/vnx-orchestration/pull/3288) | receipt processor's use of `pane_manager.sh`; flood alerts go to log and heartbeat | `git grep -nP 'pane_manager' -- scripts/receipt_processor.sh scripts/lib/receipt_processor ':!scripts/ci/retired_paths.d'` | 0 lines |
| D1 | [#3290](https://github.com/Vinix24/vnx-orchestration/pull/3290) | `toolcall_signals.py` and its readers | `git grep -nP 'toolcall_signals' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |
| D3 | [#3285](https://github.com/Vinix24/vnx-orchestration/pull/3285) | the tmux session kinds of the orphan sweep | `git grep -nP '_sweep_tmux_sessions\|_sweep_completed_candidate' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |
| C8a | [#3293](https://github.com/Vinix24/vnx-orchestration/pull/3293) | supervisor launch and popup keybindings in `start.sh` | `git grep -nP 'vnx_supervisor_simple\|VNX_QUEUE_POPUP' -- scripts/commands/start.sh ':!scripts/ci/retired_paths.d'` | 0 lines |
| C8b | [#3352](https://github.com/Vinix24/vnx-orchestration/pull/3352) | `vnx jump`; pause and resume need only the receipt processor | `git grep -nP 'commands/jump\.sh\|cmd_jump' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |
| C2 | [#3372](https://github.com/Vinix24/vnx-orchestration/pull/3372) | the smart_tap pane daemon | `git grep -nP 'smart_tap' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |
| C3 | [#3393](https://github.com/Vinix24/vnx-orchestration/pull/3393) | the queue popup and `VNX_QUEUE_POPUP_ENABLED` | `git grep -nP 'queue_popup_watcher\|queue_ui_enhanced\|VNX_QUEUE_POPUP_ENABLED' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |
| P14 | [#3399](https://github.com/Vinix24/vnx-orchestration/pull/3399) | the ACK monitor and its daemon | `git grep -nP 'heartbeat_ack_monitor' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |
| C5 | [#3402](https://github.com/Vinix24/vnx-orchestration/pull/3402) | the state manager and `t0_query.py` | `git grep -nP 'unified_state_manager\.py\|t0_query\.py' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |
| C6 | [#3430](https://github.com/Vinix24/vnx-orchestration/pull/3430) | the markdown dispatcher, its supervisor and the tick host | `git grep -nP 'dispatcher_minimal\|dispatcher_supervisor\|VNX_SUPERVISOR_MODE' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |
| C7, D4 | [#3432](https://github.com/Vinix24/vnx-orchestration/pull/3432) | the dispatcher-private libraries and `pane_manager.sh` | `git grep -nP 'pane_injection\|dispatch_deliver\.sh\|dispatch_lifecycle\.sh\|input_mode_guard\|pane_manager' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |
| C9 | [#3433](https://github.com/Vinix24/vnx-orchestration/pull/3433) | the process supervisor and `notify_dispatch.py` | `git grep -nP 'vnx_supervisor_simple\|notify_dispatch' -- bin scripts vnx_cli dashboard ':!scripts/ci/retired_paths.d'` | 0 lines |

## How

No new command. See the [dispatch guide](../DISPATCH_GUIDE.md) and [T0 context rotation](../operations/T0_CONTEXT_ROTATION.md).

## Modules

- [Dispatch plan](../modules/dispatch-plan.md)
