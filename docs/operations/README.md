# Operations

**Status**: Active
**Last Updated**: 2026-11-25
**Owner**: T-MANAGER
**Purpose**: Entry point for running, monitoring, and troubleshooting the VNX system.

---

## Canonical Docs

**Dispatch, receipts, and lanes**
- Receipt pipeline: `RECEIPT_PIPELINE.md`
- Event streams: `EVENT_STREAMS.md`
- Subprocess adapter flag (T1-T3 always take the subprocess lane, only T0 opts in with `VNX_ADAPTER_T0=subprocess`; `scripts/lib/terminal_lane.py`): `SUBPROCESS_ADAPTER_FEATURE_FLAG.md` (archived stub)
- tmux-spawn lane (removed 2026-09-18, kept as history): `TMUX_SPAWN_LANE.md`
- Provider API keys (non-Claude lanes via the LiteLLM bridge, ADR-015): `PROVIDER_API_KEYS.md`
- Forge gate runbook (gate-enforcement-to-forge; GitHub refuses a merge to `main` without a published gate verdict on the PR head): `FORGE_GATE.md`

**T0 and worker operations**
- T0 runbooks (operational recipes for the `t0-orchestrator` role): `T0_RUNBOOKS.md`
- What `vnx handoff show` reads: `CONTEXT_ROTATION.md`
- T0 context rotation enforced at 500K (guard hook, spawner, handoff contract): `T0_CONTEXT_ROTATION.md`
- Worker permissions (scoped worker-mode default, `VNX_WORKER_SCOPED=0` opt-out): `WORKER_PERMISSIONS.md`
- Worker stash posture by lane: [WORKER_LANE_STASH_POSTURE.md](WORKER_LANE_STASH_POSTURE.md).
- Control Centre (one interactive session supervises N per-project T0s): `CONTROL_CENTRE.md`
- Elastic worker pool management (`vnx pool`): `POOL_OPERATIONS.md`
- Scratch volume rollout per project (worktrees and dispatch TMPDIR off the backed-up volume, ADR-101): `SCRATCH_VOLUME.md`
- Producer freshness monitor (silent-failure detection): `PRODUCER_FRESHNESS_MONITOR.md`
- Intelligence corpus quarantine (move, never delete; permit, seal, restore, exit codes): `INTELLIGENCE_CORPUS_QUARANTINE.md`

**State and reconciliation**
- State fields (writer, source, reader and truth check of every field an agent reads at its start): [STATE_FIELDS.md](STATE_FIELDS.md)
- State aggregator (write-path for multi-project state, per-project facet files): `STATE_AGGREGATOR.md`
- Objective reconcile (`vnx objective reconcile`, batch git-grounded auto-close loop): `OBJECTIVE_RECONCILE.md`
- Daily metrics (opt-in daily lead-time measurement, `report --check`, the zero-for-unknown scanner, ADR-063): `DAILY_METRICS.md`
- Review calibration (run the locked set, compare one vendor with seat 2, the bar of ADR-131): `REVIEW_CALIBRATION.md`
- Dream scheduling, review and liveness: [DREAMING.md](../intelligence/DREAMING.md).
- Claude CLI measurement inventory: [CLAUDE_CLI_MEASUREMENTS.md](CLAUDE_CLI_MEASUREMENTS.md).
- Deltareview shadow-round measurement and thresholds: [DELTAREVIEW_METING.md](DELTAREVIEW_METING.md).

**Install, build, and migration**
- Central install runbook (multi-project shared system install): `install-central-runbook.md`
- Package build (local dev builds, editable installs, packaging smoke tests): `PACKAGE_BUILD.md`
- Migration rollback runbook (Wave 2a rollback chain, migrations 0010+): `migration-rollback-runbook.md`
- Legacy XDG store migration (copy a pre-#1437 store into `~/.vnx-data/<project_id>` with `vnx migrate --relocate-legacy`): `LEGACY-XDG-STORE-MIGRATION.md`

> **Note**: `MONITORING_GUIDE.md` was retired. Runtime health is available through
> `scripts/health_check.py` and `vnx subsystems`.
> `MULTI_MODEL_GUIDE.md`, `AUTONOMOUS_PRODUCTION_GUIDE.md`, and `RECEIPT_PROCESSING_FLOW.md`
> were archived 2026-09-27 (docs-verversing sweep) — see `../_archive/ARCHIVED_MANIFEST.md`.

## Public Operations Scope

Dispatch policy, queue behavior, and governance flow are documented in:

- `../DISPATCH_GUIDE.md`
- `../core/00_VNX_ARCHITECTURE.md`
- `../core/DISPATCH_RULES.md`
- `../contracts/`

## Archive

Historical operational notes and one-off fix reports are archived under `../_archive/`.
