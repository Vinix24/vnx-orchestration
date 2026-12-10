# ADR-106 - The door's rollback keys are retired and refuse visibly

**Status:** Accepted 2026-12-10 (track `opruimronde-voor-2-0`, O4a, dispatch `dlv-a85afe3e33aa`). Implemented by O4 (`dlv-eab1ca946858`) and O4b (`dlv-65bbc21e44fa`).
**Date:** 2026-12-10
**Supersedes:** the rollback parts of ADR-024 (Decision, Reasoning 3, Consequences "Rollback is ...") and of ADR-025 (the rollback exemption and the 2026-09-27 amendment's rollback hatch).
**Cross-refs:** ADR-024, ADR-025, ADR-042 (pool route), ADR-010.

Line references are to `origin/main` at `a570088f4`, before O4.

## Context

ADR-024 made the single-entry door the default lane and kept two keys as a rollback to the legacy lane; ADR-025 kept the raw `vnx dispatch <file.md>` form reachable behind the same keys:

- `VNX_DISPATCH_LEGACY=1` - always wins, door off (`scripts/lib/dispatch_flags.py:35`, read at `:45`).
- `VNX_SINGLE_ENTRY_DISPATCH=0` - door off when the legacy key is unset (`scripts/lib/dispatch_flags.py:36`, read at `:47-50`).

Both are read through one predicate, `single_entry_enabled` (`scripts/lib/dispatch_flags.py:39`), and its bash twin `vnx_single_entry_enabled` (`scripts/lib/vnx_dispatch_flags.sh:16`). The predicate decides the three entry points:

| Entry point | Door branch | Rollback branch |
|---|---|---|
| `vnx dispatch` | `scripts/commands/dispatch.sh:357-360` | raw form reaches the legacy lane, `scripts/commands/dispatch.sh:362-369` and `:624` |
| `vnx dispatch-agent` | `scripts/commands/dispatch-agent.sh:120-126` | `subprocess_dispatch.py`, `scripts/commands/dispatch-agent.sh:127-128` |
| pool path | `scripts/lib/pool_manager.py:96-104` (`pool_worker_runner`) | `python -m scripts.lib.subprocess_dispatch`, `scripts/lib/pool_manager.py:105-112` |

The O0 inventory of this track measured that neither key is set anywhere on the only host: no shell rc, no project settings, no `.env`, no plist, no `project_config` row. The rollback window of ADR-024 has expired without a single use, while every route behind it still costs work in the running tracks (sandboxing, agnostic defaults, the threat model). A key that is simply deleted would be worse than the route: whoever still sets it would get the door with no sign that the key did nothing.

## Decision

1. **Both keys are retired.** `VNX_DISPATCH_LEGACY` and `VNX_SINGLE_ENTRY_DISPATCH` no longer select a lane. The door is the only route at all three entry points; there is no compiled-in default to flip (`_DEFAULT_ENABLED`, `scripts/lib/dispatch_flags.py:33`, goes with its module).
2. **A set key refuses with `retired_key`.** When either key is present in the environment with a non-empty value, each of the three entry points (`vnx dispatch`, `vnx dispatch-agent`, the pool path) exits non-zero with reason code `retired_key`, names the key and cites this ADR. Deterministic rule: presence plus non-empty value, matched by exact name; the value is not interpreted, so `VNX_SINGLE_ENTRY_DISPATCH=1` refuses too, because a key that cannot change anything must not look as if it did.
3. **No fallback and no worker.** The refusal fires before the door takes its claim. It chooses no other lane, starts no worker process, writes no `claimed` dispatch row and takes no occupancy lock. O4 names the claim points and proves this with a test per entry point.
4. **What stays.** This ADR retires keys, not files:
   - The `__main__` entry of `scripts/lib/subprocess_dispatch.py` (`:459`) and `_pool_heartbeat_loop` (`:440`). It has six callers outside tests, so it is not only a rollback route:
     1. `scripts/commands/dispatch-agent.sh:128` (rollback branch; removed in O4b)
     2. `scripts/commands/dispatch.sh:624` (raw-file delivery script; the branch reaching it is removed in O4b)
     3. `scripts/lib/dispatch_deliver.sh:347` (door-off branch; the file belongs to track `tmux-laag-opruimen` C7, untouched here)
     4. `scripts/lib/pool_manager.py:107` (rollback branch; removed in O4b)
     5. `scripts/benchmark/field-tests/runners/lane_adapter.py:34`, run at `:109` (benchmark, unconditional)
     6. `templates/terminals/T0.md:59` (shipped T0 template)
   - `VNX_ADAPTER_T0=subprocess` (`scripts/lib/terminal_lane.py:7` and `:29`). Removing it fixes T0 on the tmux adapter, a decision that belongs to no running track. It stays, unproven, and is named in the O5 closeout.
5. **Order.** O4 adds the refusal and removes the flag readers (`dispatch_flags.py`, `vnx_dispatch_flags.sh`). O4b removes the door-off else-branches in `dispatch-agent.sh`, `dispatch.sh` and `pool_manager.py`. After O4b the two key names appear in `scripts/` only in the refusal.

## Recovery

The recovery replaces the env-var rollback of ADR-024. Each step is shown working in O4 and O4b, not here.

| State | Recovery |
|---|---|
| Only O4 merged | `git revert` the O4 merge commit. The flag readers come back and the keys work again. |
| O4 and O4b merged | `git revert` O4b first, then O4. Reverting O4 alone leaves no else-branch for the keys to reach. |
| A host without a working door (no revert can be built or shipped through it) | Operating re-pins `~/.vnx-system/current` to `v1.11.0` (`docs/operations/install-central-runbook.md:373-389`), where both keys still work (`v1.11.0:scripts/lib/dispatch_flags.py:35-36`). A project with a `.vnx-version` pin needs that pin moved too. v1.11.0 to v1.12.0 migrates no store (`docs/operations/install-central-runbook.md:322-324`). |

## Consequences

### Accepted

- The rollback promise of ADR-024 and ADR-025 for these two keys disappears. The fallback when the door breaks is a revert or a re-pin, both operator actions, not an environment variable a worker or script can set.
- The raw `vnx dispatch <file.md>` form has no sanctioned path left; ADR-025's removal is complete.
- A host or project that sets a key fails loudly on its next dispatch instead of silently taking the door.

### Rejected

- **Delete the readers without a refusal.** A set key would do nothing and say nothing.
- **Warn and continue on the door.** A warning on stderr is lost in headless runs; the caller asked for another lane and must learn it does not exist.
- **Remove `subprocess_dispatch` `__main__` and `VNX_ADAPTER_T0` in the same round.** Six live callers and an open T0 transport decision; both need their own track.

## See also

- `scripts/lib/dispatch_flags.py`, `scripts/lib/vnx_dispatch_flags.sh` - the readers O4 removes
- `docs/operations/install-central-runbook.md` - "System-level rollback (all projects)"
- `docs/core/DISPATCH_RULES.md` - door lanes
