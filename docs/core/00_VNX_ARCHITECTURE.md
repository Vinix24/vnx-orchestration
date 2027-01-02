# VNX Orchestration System - Complete Architecture

**Status**: Active
**Last Updated**: 2026-11-25
**Owner**: T-MANAGER
**Purpose**: Single source of truth for VNX system architecture, components, and data flow.

This document does not stamp a product version. The running version is `VERSION`
(repo root); a number copied here would drift the day the repo cuts a release.
Verified against `origin/main` at `c41411fea` on 2026-11-12. `VERSION` says 1.16.0, so
work merged after that release is marked "on main, not yet released".

Layer A lives here. Dispatch flow, lanes and intelligence were rechecked against
`origin/main` at `8dbd407f2` for the consolidation on 2026-11-25. Detailed operating
rules remain in [Dispatch Rules](DISPATCH_RULES.md), lane configuration in
[Provider Lanes](PROVIDER_LANES.md), and decisions in [the ADR directory](../governance/decisions/).

---

## Table of Contents
1. [System Overview](#system-overview)
2. [Terminal Architecture](#terminal-architecture)
3. [Core Components](#core-components)
4. [Data Flow](#data-flow)
5. [File Formats](#file-formats)
6. [Process Management](#process-management)
7. [Intelligence Systems](#intelligence-systems)
8. [Open Items System](#open-items-system)
9. [Future-State Reconciliation: Open-Item → Track → Dispatch](#future-state-reconciliation-open-item--track--dispatch)
10. [Staging Workflow](#staging-workflow)
11. [Review Seats](#review-seats)
12. [Multi-Provider Dispatch](#multi-provider-dispatch)
13. [Governed Memory and Key Decisions](#governed-memory-and-key-decisions)
14. [Learning Loop](#learning-loop)
15. [Dreaming](#dreaming)
16. [Harness Portability](#harness-portability)
17. [CLI and Configuration](#cli-and-configuration)

---

## System Overview

VNX coordinates provider CLI workers through a single dispatch door, with T0 reviewing
their evidence. The door compiles the provider into a lane
(`scripts/lib/dispatch_plan.py` (`compile_plan`)) and executes that plan
(`scripts/lib/dispatch_cli.py` (`_run_lane`)).

### Core Principles
- **File-Based Communication**: NDJSON receipts + staged dispatch bundles
- **Deliverable-Based Governance**: T0 is sole authority for declaring work done; workers attach evidence, receipt processor tracks but does not close
- **Native Skill Architecture**: skills invoke natively (`/skill-name` in Claude Code, `$skill-name` in Codex, `@skill-name` in Gemini) instead of a compiled prompt template
- **Multi-Provider Dispatch**: every provider runs as a CLI subprocess, never an imported SDK (`no-anthropic-sdk` in `scripts/lib/providers/provider_constraints.yaml`); full lane map, takeover chain and the `vnx providers` switch in `docs/core/PROVIDER_LANES.md` (the operator's switch per provider family is enforced in every launch function; reference `docs/core/PROVIDER_SWITCH.md`, decision ADR-044)
- **Project-Scoped Process Isolation**: `VNX_KILL_SCOPE` prevents cross-project process interference
- **Singleton Process Enforcement**: Bulletproof duplicate prevention
- **Progressive Intelligence**: Token-efficient context aggregation
- **Quality Advisory Pipeline**: Automatic file size/complexity warnings on every completion
- **Track-Agnostic Workers**: T1-T3 are role labels on ephemeral, headless build-worker dispatches, not persistent terminals; T0 dispatches the next role to the lane the door selects
- **Multi-Model Coordination**: T0 runs Opus 5.5 (`t0-opus-only`, a floor); T1-T3 build-workers default to Sonnet (`workers-kimi-pinned`, advisory: a dispatch spec's own model wins)
- **Review Seats**: the risk class of the PR head decides how many seats of the project's review stack are required (the first seat at `low` and `medium`, every seat at `high` and `critical`), each required seat is filled by its own reviewer, and a rejection by any review peer blocks the merge (see *Review Seats*)
- **Git Worktree Isolation**: every headless dispatch runs in its own worktree under `.vnx-data/worktrees/`, provenance in every receipt

### Worktree Model

Each headless dispatch gets its own isolated git worktree under
`.vnx-data/worktrees/dispatch-<id>/`, cut from `origin/main` by
`scripts/lib/dispatch_worktree_isolation.py` and torn down when the dispatch ends.
For operator-driven feature work, `vnx new-worktree <name>` creates a git worktree
and bootstraps it in one step: an isolated `.vnx-data/` with an intelligence
snapshot, skills, terminals, hooks and settings. It writes no plan file: the
tracks DB is the plan source (ADR-047) (`scripts/commands/new_worktree.sh`).

**Commands**:
- `vnx new-worktree <name>` -- creates git worktree + full bootstrap in one step
- `vnx merge-preflight <name>` -- governance GO/NO-GO verdict
- `vnx finish-worktree <name>` -- governance-gated closure with intelligence merge-back

### Architecture Diagram

```
┌─────────────────────────────────────────────────────────────────┐
│                    VNX ORCHESTRATION SYSTEM                     │
├─────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐         │
│  │  T0 (BRAIN)  │  │ T1 (worker)  │  │ T2 (worker)  │         │
│  │ Claude Opus  │  │Sonnet(default│  │Sonnet(default│         │
│  │ Read-Only    │  │  Full R/W    │  │  Full R/W    │         │
│  └──────┬───────┘  └──────┬───────┘  └──────┬───────┘         │
│         │                  │                  │                  │
│         │   ┌──────────────┴──────────────────┘                │
│         │   │          ┌──────────────┐                         │
│         │   │          │ T3 (worker)  │                         │
│         │   │          │Sonnet(default│                         │
│         │   │          │ Any Task     │                         │
│         │   │          └──────┬───────┘                         │
│         │   │                  │                                 │
│         ▼   ▼                  ▼                                 │
│  ┌──────────────────────────────────────┐                       │
│  │        FILE-BASED MESSAGE BUS        │                       │
│  │  • Dispatch bundles (.vnx-data/)     │                       │
│  │  • Receipts: .ndjson (state/)        │                       │
│  │  • Reports: .md (unified_reports/)   │                       │
│  │  • Quality: sidecar + advisory       │                       │
│  └──────────────────────────────────────┘                       │
│         │                                                        │
│         ▼                                                        │
│  ┌──────────────────────────────────────┐                       │
│  │     ORCHESTRATION PROCESSES          │                       │
│  │  • Single-entry dispatch door        │                       │
│  │  • Receipt Processor (launchd)       │                       │
│  │  • T0 Brief Generator (Snapshot)     │                       │
│  │  • Quality Advisory (File analysis)  │                       │
│  │  • Nightly Intel Pipeline (04:00)    │                       │
│  └──────────────────────────────────────┘                       │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

T1-T3 are role labels, not persistent panes: each build-worker dispatch is an
ephemeral CLI run in its own isolated worktree (see *Terminal
Architecture* below; `scripts/lib/dispatch_envelope.py`, `_isolated_worktree`),
routed through the single-entry dispatch door, the only route.

---

## Terminal Architecture

### Terminal Specifications

T0 is the one persistent terminal: an interactive orchestration session that plans
work and reviews receipts, never writes code itself. T1-T3 are **role labels on
dispatches, not persistent panes**: a build-worker dispatch is an ephemeral
provider CLI run in its own isolated worktree
(`scripts/lib/dispatch_envelope.py`, `_isolated_worktree`),
torn down when the dispatch completes. There is no standing T1/T2/T3 process to
inspect between dispatches.

| Role | Nature | Model | Permissions | Purpose |
|------|--------|-------|-------------|---------|
| **T0** | Persistent, interactive | Opus 5.5 (`t0-opus-only`, a floor) | Read-only | Plans dispatches, reviews receipts, advances gates: never writes code |
| **T1 / T2 / T3** | Ephemeral, headless, one per dispatch | Sonnet by default (`workers-kimi-pinned`, advisory: a dispatch spec's own model wins) | Scoped R/W per role (`docs/operations/WORKER_PERMISSIONS.md`) | Any task dispatched by T0, routed through the lane the door selects |

**Multi-Provider Support**: a dispatch's `provider` field, not a per-terminal flag,
selects the CLI: `claude` (the only Claude lane, `claude-headless`), `codex`,
`gemini`, `kimi`, `glm-harness`, or `deepseek-harness`. Full routing rules:
`docs/core/PROVIDER_LANES.md`. Skills are synced to `~/.claude/skills/`,
`~/.codex/skills/`, and `.gemini/skills/` during `vnx init`.

### Terminal Status Detection

`terminal_state.json` is built from receipts and events: a dispatch or acknowledgement
event marks a terminal `working`, a completion event `idle`, a failure or timeout event
`blocked`. When the primary view is stale (180 seconds), the fallback reconciler
`scripts/lib/terminal_state_reconciler.py` rebuilds it from receipts, tmux activity
and process health, and only rewrites the file in repair mode.

### Attention Model (`terminal_state.json`)

Each terminal entry carries three attention fields:

| Field | Type | Description |
|-------|------|-------------|
| `needs_human` | bool | True when operator action is required |
| `attention` | object or null | Details when `needs_human=true` |
| `context_usage_pct` | int or null | Context window fill % (from session logs) |

**`attention` object structure**:
```json
{
  "type": "context-pressure",
  "reason": "T2 context window at 87% capacity",
  "since": "2026-10-18T09:30:00+00:00",
  "jump_target": "T2"
}
```

**Attention triggers** (`scripts/lib/canonical_state_views.py`, computed per worker
terminal, in priority order):
- `blocked`: the terminal status is blocked
- `stale`: the terminal is `working` but has reported nothing for more than 180 seconds
  (`STALE_WORKING_SECONDS`)
- `context-pressure`: `context_usage_pct` is above 80 (`CONTEXT_PRESSURE_THRESHOLD`)

`jump_target` names the terminal; nothing in the repository acts on it any more. The `vnx jump` command went in tmux-laag-opruimen C8b and the dashboard server's `POST /api/jump/{terminal}` route went with the server in opruimronde O1b.

---

## Core Components

### 1. Dispatch door (`scripts/lib/dispatch_cli.py`)

Every dispatch goes through the single-entry door, see *Staging Workflow* below.
`vnx dispatch <id>` starts a headless worker in its own worktree; the lane collects
the report, and the receipt processor under launchd writes the receipt. The markdown
dispatcher that scanned `dispatches/pending/*.md` was removed in
tmux-laag-opruimen C6: a markdown file placed there by hand is picked up by nothing
([closeout page](../features/tmux-laag-opruimen.md)).

### 2. Receipt Processor (`receipt_processor.sh`): Primary

**Purpose**: Parse new markdown reports into receipts, attach evidence to open items, and append to `t0_receipts.ndjson`.

**Functionality**:
- Monitors `$VNX_DATA_DIR/unified_reports/*.md` (monitor mode with time filtering)
- Uses `report_parser.py` to generate a compact JSON receipt
- Attaches evidence to tracked open items via PR-ID (does NOT close items or complete PRs)
- Appends receipts to `state/t0_receipts.ndjson` (production receipt log)
- Delivery to T0 is not a push: there is no pane paste. T0 reads the
  dispatches it still has to decide on from `open_outcomes` (`t0_index.json`,
  or `scripts/receipt_query.py open-outcomes`) and closes each with
  `receipt_query.py decide` (DISPATCH_RULES §13).
- Includes flood protection + singleton enforcement
- Runs under `scripts/receipt_processor_supervisor.sh` (launchd job
  `com.vnx.receipt-processor.<project_id>`, or `vnx resume`): one instance per
  store, a restart after a crash with a backoff of 2 s doubling to 60 s, reset after
  60 s of stable running; log `receipt_processor_supervisor.log`

**Governance**: Receipt processor is evidence-only. T0 reviews evidence, closes satisfied open items, and completes PRs when all blockers/warnings are resolved.

### 3. Report Parser (`report_parser.py`)

**Purpose**: Extract a structured receipt from a worker markdown report

**Functionality**:
- Parses `$VNX_DATA_DIR/unified_reports/*.md`
- Normalizes metadata, tags, metrics, recommendations
- Produces compact JSON for `t0_receipts.ndjson`

**Note**: `report_watcher.sh` exists but production receipt ingestion is handled by `receipt_processor.sh`.

### 4. Context Rotation Hooks

**Purpose**: Context-rotation automation for long-running T0 sessions.

**Hooks actually wired in this repo's `.claude/settings.json`** (see the
generated *Hooks Wired* table further down, which is the checkable source):
none. `t0_context_guard.py` runs at user level via
`vnx guard install`, not in this file (G3, dispatch dlv-2f23d1dbf443). T0's own rotation flow, the mechanism
that actually ships, is `docs/operations/T0_CONTEXT_ROTATION.md`
(`scripts/hooks/t0_context_guard.py`, `scripts/t0_rotate_spawn.sh`). `vnx guard install|check`
registers the guard at user level and reports where it runs (`vnx_cli/commands/guard.py`);
the install and check steps are in `docs/operations/T0_CONTEXT_ROTATION.md`. A separate
worker-side rotation design (`vnx_context_monitor.sh` / `vnx_handover_detector.sh`
/ `vnx_rotate.sh`) is documented in the archived
`docs/_archive/core/technical/CONTEXT_ROTATION_SYSTEM.md`; those hook scripts
are not present in the tree and are not wired into `.claude/settings.json`.

**Receipts**:
- `context_rotation` receipts are **informational only**. T0 does not need to act on these receipts unless paired with a human decision or explicit dispatch.

### 5. T0 Intelligence Aggregator (`t0_intelligence_aggregator.py`)

**Purpose**: Context aggregation for T0 orchestration

**Functionality**:
- Runs on demand through its own `main()`; no supervised daemon imports it
- Receipt correlation and warnings
- Terminal insights and patterns
- Tag-based report lookup
- Rolling window, archived after 1000 events (`ARCHIVE_THRESHOLD`)

**Output**: `state/t0_intelligence.ndjson`

### 6. Daemon supervision (launchd)

**Purpose**: Keep the daemons running and restart them after a crash

**Functionality**:
- One `KeepAlive` plist per daemon in `scripts/launchd/`, restarted on a non-zero exit
- Receipt processor: `scripts/launchd/com.vnx.receipt-processor.plist`
- Dashboard generator: `scripts/launchd/com.vnx.dashboard-generator.plist`
- Without a loaded job, `vnx start` and `vnx resume` start the receipt processor themselves

### 7. Dashboard Generator (`generate_valid_dashboard.sh`)

**Purpose**: Real-time system metrics visualization

**Functionality**:
- Updates every 2 seconds
- Terminal status aggregation
- Process health tracking
- Queue depth monitoring

**Output**: `state/dashboard_status.json`

---

## Data Flow

### Complete Orchestration Flow

```text
staged bundle → validate + snapshot → compile plan + permit
              → assemble → isolated worker → report + receipt → govern → T0 decision
```

1. **Stage and fire.** The bundle holds the instruction and dispatch spec. The door
   reads it, validates it, builds the runtime snapshot and compiles a plan before
   executing a permitted lane (`scripts/lib/dispatch_cli.py` (`run_dispatch`),
   `scripts/lib/dispatch_plan.py` (`compile_plan`)). See *Staging Workflow* for the entry commands.
2. **Assemble.** The envelope adds the repo map and calls the shared role/skill and
   intelligence seam (`scripts/lib/envelope_prepare.py` (`_prepare`)).
   `scripts/lib/skill_context.py` (`_inject_skill_context`) builds the base worker,
   role and dispatch layers through `scripts/lib/prompt_assembler.py` (`PromptAssembler.assemble`);
   a skill named by the spec is prepended separately. Reviewer roles bypass this
   enrichment (`scripts/lib/reviewer_roles.py` (`enrichment_allowed`)).
   The report directive comes from `scripts/lib/report_body_contract.py` (`with_directive`).
3. **Execute.** The door chooses the Claude headless envelope or the provider
   envelope; both isolate the worker and run governance after execution
   (`scripts/lib/dispatch_cli.py` (`_run_lane`),
   `scripts/lib/dispatch_envelope.py` (`_work_then_govern`)). See *Multi-Provider Dispatch*.
4. **Record.** The worker writes the report required by the directive. The envelope
   validates and records its outcome (`scripts/lib/dispatch_govern.py` (`govern`),
   `scripts/lib/envelope_govern.py` (`_govern`)); the report-monitor path also converts
   reports into receipts (`scripts/receipt_processor.sh`, `scripts/report_parser.py`).
   Report evidence, a receipt and a T0 acceptance are separate stages.
5. **Govern and decide.** The phantom guard tests a delivery worker's completion
   claim against the worktree or pushed branch diff
   (`scripts/lib/phantom_guard.py` (`record_phantom_if_any`)). Review/read-only work
   is exempt; an unresolvable ref abstains. A phantom adds a corrective failed
   receipt while preserving the original; that correction wins receipt deduplication
   (`scripts/lib/dispatch_govern.py` (`dedup_completion_receipts`)). T0 reads open
   outcomes and records its decision (`scripts/receipt_query.py`;
   [Dispatch Rules, section 13](DISPATCH_RULES.md)).

### Evidence surfaces

Reports live under `$VNX_DATA_DIR/unified_reports/`; the receipt ledger is
`state/t0_receipts.ndjson` (`scripts/lib/dispatch_govern.py` (`ensure_receipt`)).
The event store keeps a separate stream for each dispatch on every terminal
(ADR-119 decision 8; `scripts/lib/event_store.py` (`EventStore`)).
See [Receipt Format](11_RECEIPT_FORMAT.md) and [Event Streams](../operations/EVENT_STREAMS.md)
for their schemas and lifecycle.

---

## File Formats

Each format has one owner document. This section names where it lives.

- **Dispatch.** A staged bundle in the central pending dir:
  `<data_dir>/dispatches/pending/<dispatch-id>/instruction.md` plus
  `dispatch-spec.json`. The fields and the staging flow are in
  `docs/core/DISPATCH_RULES.md` section 12 (see *Staging Workflow* below).
- **Receipt.** One NDJSON line per record in `state/t0_receipts.ndjson`. The shape is in
  `docs/core/11_RECEIPT_FORMAT.md`; the receipt v2 decision is ADR-035.
- **Report.** Markdown at `$VNX_DATA_DIR/unified_reports/<dispatch-id>.md` with the
  headings `## Summary`, `## Changes`, `## Verification`, `## Open Items` and a
  Dispatch-ID, Model and Provider identity block. The contract is
  `scripts/lib/report_body_contract.py`, summarised in `DISPATCH_RULES.md` section 8.
  A session field in the report lets cost tracking resolve the session transcript
  (see COST_TRACKING_GUIDE.md).
- **Intelligence stream.** `state/t0_intelligence.ndjson`, written through the T0
  intelligence aggregator (Core Components 6).

---

## Process Management

### Singleton Enforcement

**Mechanism**: PID files in `.vnx-data/pids/`
- Each process creates `{name}.pid` on start
- Checks for existing PID before starting
- Validates process is actually running
- Cleans up stale PID files

**Core Processes** (kept alive by launchd): one `{name}.pid` per running daemon.
The list is the generated *Supervised Components* section below, never a copy of
it here.

### Project-Scoped Process Isolation

**Problem**: `vnx_proc_find_pids_by_fingerprint()` used bare script names in `grep -F`, matching processes from all VNX projects system-wide.

**Solution**: `VNX_KILL_SCOPE` environment variable scopes process kills to the current project:
```bash
# When set, adds project-path filter before fingerprint grep
export VNX_KILL_SCOPE="$scripts_dir"  # e.g. /path/to/project/scripts

# Scoped kill: only kills processes containing BOTH the project path AND the fingerprint
ps -axo pid=,command= | grep -F "$VNX_KILL_SCOPE" | grep -F "$fingerprint" | ...
```

**Callers**: `vnx_kill_all_orchestration()` in `bin/vnx` exports VNX_KILL_SCOPE before the fingerprint loop and unsets it after.

### Process Cleanup (`vnx_kill_all_orchestration`)

**Purpose**: Full process cleanup on `vnx stop` or `vnx start` (restart).

**Fingerprints killed**: the script names in the `for fp in ...` loop of
`vnx_kill_all_orchestration()` in `bin/vnx`: only what `vnx start` and `vnx resume`
start (the receipt processor and its restart wrapper). One-shot jobs keep running, and
a leftover process from an older install is not stopped.

Also cleans orphan `fswatch` processes watching `.vnx-data/`.

### Health Monitoring

**launchd**:
- Action: restart on a non-zero exit (`KeepAlive` with `SuccessfulExit` false)
- Liveness: `measure_daemon_liveness()` in `scripts/lib/daemon_register.py`, read into T0 state

**Dashboard Updates**:
- Interval: 2 seconds
- Metrics: Process health, queue depth, terminal status
- Output: `state/dashboard_status.json`

### Terminal State Initialization

On `vnx start`, the system:
1. Writes initial `terminal_state.json` with all terminals as `idle`
2. Cleans tmux global environment (removes stale VNX vars from previous projects)
3. Sets session-level tmux env vars (3-layer tmux isolation)
4. Per-pane shell cleanup: unsets + re-exports correct VNX vars before launching CLI

---

## Intelligence Systems

Full technical reference (schema, tuning, testing): `docs/core/technical/INTELLIGENCE_SYSTEM.md`.
This section stays short to avoid drifting out of sync with that doc; it lists
what ships and where the evidence for "it actually runs" lives.

- **Pattern Matching Engine**: `quality_intelligence.db` (SQLite, FTS5),
  `pattern_usage` + `tag_combinations` tables, offer/adoption tracking appended
  to `state/intelligence_usage.ndjson` (G-L7 audit). Written by
  `scripts/gather_intelligence.py` (`record_pattern_offer`,
  `record_adoption_from_receipt`). Verify liveness directly rather than trust a
  checkmark here: `sqlite3 "$VNX_STATE_DIR/quality_intelligence.db" "SELECT COUNT(*) FROM pattern_usage; SELECT COUNT(*) FROM tag_combinations;"`.
- **Intelligence Injection**: the assembly seam calls
  `scripts/lib/intelligence_injection.py` (`fetch_intelligence_section`), which selects
  and renders context from the project store. Reviewer roles are not enriched
  (`scripts/lib/skill_context.py` (`_inject_skill_context`)).
- **Quality Digest** (`build_t0_quality_digest.py`): 3-section append-only
  NDJSON to `state/` (G-L6): Operational Defects, Prompt/Config Tuning,
  Governance Health, each recommendation carrying `evidence_ids` (G-L2).
- **Nightly Intelligence Pipeline** (`nightly_intelligence_pipeline.sh`, cron at 04:00
  through `scripts/install_nightly_crons.sh`) in dependency order: schema
  init, code-quality scan and snippet/doc extraction, conversation analysis,
  session-dispatch linking, event analysis and pattern extraction, the learning cycle
  (`learning_loop.py run`), memory and dream consolidation, weekly digest, stale-edit
  scan, session brief, governance aggregation, suggested edits, the quality digest
  (`build_t0_quality_digest.py`) and an optional email digest. A failing phase is
  logged and does not block the next. The authoritative order is the `run_phase` list in
  the script.
- **T0 Intelligence Aggregator**: receipt correlation, warning detection, terminal
  insights and tag-based report lookup; rolling window archived after 1000 events.
- **Governance Measurement System**: SPC-based quality scoring
  (`scripts/lib/cqs_calculator.py` per-dispatch CQS; `scripts/governance_aggregator.py`
  nightly FPY/rework/SPC), tables `governance_metrics` / `spc_control_limits` /
  `spc_alerts` in `quality_intelligence.db` (schema: `schemas/quality_intelligence.sql`).
  Verify liveness rather than trust a date stamp:
  `sqlite3 "$VNX_STATE_DIR/quality_intelligence.db" "SELECT COUNT(*), MAX(computed_at) FROM governance_metrics;"`.
  First-Pass Yield and rework rate as a published percentage are not
  measurement-ready yet. See the technical reference before citing either as a fact.
- **Deterministic Gates**: three-tier verification: contract blocks (machine-checkable
  success criteria in the dispatch) → lightweight verification (`verify_claims.py`,
  post-receipt) → pre-merge gate (`vnx gate-check --pr <PR-ID>`, pytest/AST/artifact/shell-syntax).
  Results in `.vnx-data/state/gate_results/<PR-ID>.json`, per-check GO/HOLD.

### Injection, measurement and learning boundaries

The read path decides the experiment arm before selecting patterns
(`scripts/lib/intelligence_injection.py` (`_arm_result`),
`scripts/lib/intelligence_selector.py` (`arm_for_dispatch`)). A control dispatch gets
no pattern selection; treatment selects normally. With no valid active window,
`ab_arm` and `ab_window` remain unset. The assignment includes the project and
dispatch identity. The ledger decision precedes the injection row, offers and
source stamps (`scripts/lib/intelligence_injection.py` (`_emit_then_record`)).
Prior-round findings retain their review contract hash for redispatch context
(`scripts/lib/prior_round_injector.py` (`fetch_prior_findings`)).

Selection and measurement are separate. `scripts/intel_injection_join.py` (`_run_ab`)
routes `cohort`, `effect` and `secondary` to their readers. The effect estimator
refuses a verdict when cohort evidence fails its checks, including the floor of
200 resolved dispatches per arm (`scripts/lib/intel_effect_cohort.py` (`MIN_PER_ARM`),
`scripts/lib/intel_effect_estimator.py` (`run_effect`)). Secondary metrics retain a
`not_evaluable` reason when evidence is unavailable
(`scripts/lib/intel_effect_secondary.py` (`run_secondary`)). These are measurement
mechanisms; their presence is not evidence of an improvement in outcomes.

The write path and its operator decisions are described under *Learning Loop* and
*Governed Memory and Key Decisions*. Corpus maintenance is separate:
`scripts/vnx_intelligence_corpus_quarantine.py` (`main`) exposes baseline, quarantine,
rehearse, verify, restore and purge. Quarantine seals an artifact without removing
source rows (`scripts/lib/intelligence_corpus_quarantine/store.py` (`quarantine`)).
Pattern imports merge by `(project_id, pattern_type, title)` and retain local row
identity (`scripts/intelligence_import.py` (`_import_pattern_table`)). Cross-project
reattribution computes ownership votes (`scripts/lib/pattern_reattribution.py`);
transfers have a journal and an undo (`scripts/lib/qi_transfer_apply.py` (`run`)).

The provider switch also guards intelligence model calls; the conversation analyzer
and dream consolidation additionally read the operator content boundary
(`scripts/conversation_analyzer/deep_analyzer.py`, `scripts/dream/consolidator.py`).
A missing or unreadable boundary is explicitly `unconfigured`
(`scripts/lib/content_class.py` (`load_boundary`)). The analyzer treats that as restricted;
its routing policy is in `scripts/conversation_analyzer/deep_analyzer.py`.
The receipt classifier, tagger and scout pre-pass do not read that boundary file;
the provider switch alone does not imply content classification in those paths
(`scripts/lib/receipt_classifier.py`, `scripts/lib/vnx_tagger.py`, `scripts/lib/scout_prepass.py`).
See [Provider Switch](PROVIDER_SWITCH.md) and
[Intelligence System](technical/INTELLIGENCE_SYSTEM.md) for the caller boundaries.

---

## File System Layout

```
project-root/                        # this repo's own layout: no .claude/vnx-system/ prefix
├── bin/vnx                          # operator + automation CLI entry point
├── scripts/                         # Active orchestration scripts
│   ├── lib/dispatch_cli.py          # the single-entry dispatch door
│   ├── receipt_processor.sh         # Receipt processing, evidence-only
│   ├── report_parser.py
│   ├── append_receipt.py            # Receipt + quality sidecar writer
│   ├── pr_queue_manager.py          # PR queue state + staging listing (promote is retired)
│   ├── gather_intelligence.py       # Intelligence aggregation
│   ├── learning_loop.py             # Adoption signals, pending_rules queue
│   ├── tag_intelligence.py          # Pairwise/triple tag subsets
│   ├── build_t0_quality_digest.py   # 3-section NDJSON digest
│   ├── check_intelligence_health.py # Intelligence health check
│   ├── gate_runner.py               # Deterministic gate execution
│   ├── review_gate_manager.py       # Review-gate policy execution
│   ├── commands/                    # Extracted CLI command files
│   │   ├── start.sh
│   │   ├── stop.sh
│   │   ├── doctor.sh
│   │   ├── new_worktree.sh
│   │   ├── merge_preflight.sh
│   │   ├── finish_worktree.sh
│   │   ├── recover.sh
│   │   └── headless.sh
│   └── lib/                         # Shared libraries
│       ├── vnx_paths.sh             # Path resolver (cross-project guard)
│       ├── process_lifecycle.sh     # PID-safe process control
│       ├── runtime_core.py          # Runtime state machine core
│       ├── dispatch_router.py       # Dispatch routing logic
│       ├── subprocess_adapter.py    # Headless subprocess delivery
│       └── subprocess_dispatch.py   # Subprocess dispatch orchestration
│
├── skills/                          # Canonical native skills
│   ├── skills.yaml                  # Skill registry
│   └── {skill-name}/SKILL.md        # Per-skill docs + references
│                                     # (synced into .claude/skills/, ~/.codex/skills/, .gemini/skills/ by `vnx init`)
│
├── templates/terminals/             # T0-T3 agent templates
├── schemas/                         # Quality intelligence SQL schema
├── docs/                            # This documentation tree
│
├── .vnx-data/                       # Runtime data (gitignored)
│   ├── state/                       # State files
│   │   ├── t0_receipts.ndjson       # Production receipts
│   │   ├── t0_brief.json            # T0 decision snapshot
│   │   ├── terminal_state.json      # Terminal status + attention model
│   │   ├── pr_queue_state.yaml      # PR queue tracking (legacy state; dependencies come from the tracks DB)
│   │   ├── quality_intelligence.db  # Quality patterns DB
│   │   ├── intelligence_usage.ndjson # Append-only pattern offer/adoption audit (G-L7)
│   │   ├── t0_quality_digest.ndjson # 3-section quality digest, append-only (G-L6)
│   │   ├── pending_rules.json       # Pending constraint updates awaiting approval (G-L1)
│   │   ├── intelligence_health.json # Intelligence pipeline health check
│   │   ├── open_items.json          # Open items registry
│   │   └── dashboard_status.json    # Real-time metrics
│   │
│   ├── dispatches/                  # Task dispatches
│   │   ├── pending/                 # Door bundles (<id>/dispatch-spec.json)
│   │   ├── staging/                 # markdown staging proposals (nothing in the plan flow writes here any more)
│   │   ├── queue/                   # legacy: unused; a file dropped here by hand is still counted
│   │   ├── active/                  # In progress
│   │   └── completed/              # Finished
│   │
│   ├── unified_reports/             # Markdown reports
│   ├── logs/                        # System logs
│   ├── pids/                        # Process PID files
│   └── locks/                       # Singleton locks
│
├── .vnx/                            # VNX config (gitignored)
│   └── config.yml                   # Project-level VNX config
│
└── .claude/terminals/               # Terminal workspaces
    ├── T0/CLAUDE.md
    ├── T1/CLAUDE.md
    ├── T2/CLAUDE.md
    └── T3/CLAUDE.md
```

---

## Current System Status

### Supervised Components (generated — do not hand-edit; regenerate with `python3 scripts/generate_architecture_doc.py --write`)

Every row below is an active row of the explicit daemon table in
`scripts/lib/daemon_register.py` (shared with `docs/core/DAEMON_LIVENESS.md`:
one register, not two). A daemon renamed or removed in that table fails this
file's generation instead of silently going stale here. A test holds the
table to the `KeepAlive` plists in `scripts/launchd/`.

Running/absent state is deliberately **not** stored in this file: it
changes by the minute, and a committed "Active" checkmark is exactly the
claim that drifted (measured 2026-08-30: none of the supervised processes was
running while every item of the old checklist still said "Active"). Check current
liveness with
`python3 -c "import sys; sys.path.insert(0,'scripts/lib'); import daemon_register as d; print(d.measure_daemon_liveness())"`.

<!-- BEGIN GENERATED: supervised-components -->
- Receipt Processor (report -> receipt -> T0 delivery, adoption tracking). — `receipt_processor.sh` — `scripts/lib/daemon_register.py:104`
- Dashboard Generator (real-time metrics -> dashboard_status.json). — `generate_valid_dashboard.sh` — `scripts/lib/daemon_register.py:106`
<!-- END GENERATED: supervised-components -->

### Hooks Wired in `.claude/settings.json` (generated — do not hand-edit; regenerate with `python3 scripts/generate_architecture_doc.py --write`)

<!-- BEGIN GENERATED: hooks -->
- **CwdChanged**: `agent_message_bell_hook.sh`
- **FileChanged**: `agent_message_bell_hook.sh`
- **PreToolUse**: `pretooluse_block_raw_claude_spawn.sh`, `pretooluse_worker_scope_enforce.sh`, `pretooluse_block_subagent.sh`
- **SessionEnd**: `session_reconcile_cleanup.sh`, `build_current_state.py`, `build_doc_indexes.py`, `agent_message_bell_hook.sh`
- **SessionStart**: `agent_message_bell_hook.sh`, `session_reconcile_autoclose.sh`, `build_t0_state_hook.sh`, `path_parity_check.sh`, `monitor_tripwire.sh`, `sessionstart.sh`, `hookpin_check.sh`
- **Stop**: `stop_report_hook.sh`
<!-- END GENERATED: hooks -->

`scripts/userpromptsubmit_worker_intelligence_inject.sh` is not in the list above:
it exists on disk, but no hook event in `.claude/settings.json` references it
(`grep -c userpromptsubmit_worker_intelligence_inject .claude/settings.json` is 0,
checked 2026-11-12). Its only other reference is its own test,
`tests/test_learning_feature.py`.

### Not Continuously Supervised

These are real components but are neither daemons launchd keeps alive nor
`.claude/settings.json` hooks, so the two generated sections above correctly
omit them. Listed by hand, not generated, so they don't silently
disappear from this document:

- **Intelligence Daemon**: `scripts/intelligence_daemon.py`, a parked row of the
  daemon table. The code is on disk; nothing starts it.
- **Quality Advisory Pipeline**: `scripts/lib/quality_advisory.py`,
  imported and invoked inline by `scripts/append_receipt.py` on every
  receipt write. A feature of Receipt Processor, not an independent process.
- **PR Queue Manager**: `scripts/pr_queue_manager.py`, invoked on demand
  via `bin/vnx`; not a persistent daemon.
- **Nightly Intelligence Pipeline**: `scripts/nightly_intelligence_pipeline.sh`,
  cron-scheduled (`scripts/install_nightly_crons.sh:28`, `0 4 * * *`), not
  kept alive by launchd.

### Terminal / Role Status
- **T0**: Opus 5.5, persistent orchestrator, read-only
- **T1 / T2 / T3**: role labels on ephemeral headless build-worker dispatches,
  Sonnet by default (see *Terminal Architecture* above)

---

## Open Items System

### Purpose
Provides T0 with deterministic, token-light tracking of blockers, warnings, and deferred work across all dispatches and PRs.

### Components
- **State Files**:
  - `state/open_items.json` - Source of truth
  - `state/open_items_digest.json` - Pre-computed summary
  - `state/open_items.md` - Human-readable view
  - `state/open_items_audit.jsonl` - Audit log

### Governance Model
- **T0 is sole authority** for declaring work done (closing open items, completing PRs)
- **Workers** attach evidence by including `PR-ID` in their reports
- **Receipt processor** attaches evidence to open items but does NOT close them or complete PRs
- **Severity classification**: blocker (must close before PR complete), warn (should close), info (nice to have)

### Integration Points
1. **T0 Brief**: Includes `open_items_summary` with counts and top blockers
2. **Unified Reports**: Workers add unfinished items in `## Open Items` section
3. **PR Workflow**: T0 must resolve all blockers before completing PRs
4. **Evidence Pipeline**: Receipt processor attaches evidence; T0 reviews and closes

### Decision Flow
```
[Before PR Promotion]
    ↓
Check open items digest
    ↓
[Blockers exist?]
    ├─ YES → Resolve (close/defer/wontfix)
    └─ NO → Can promote PR
```

---

## Future-State Reconciliation: Open-Item → Track → Dispatch

The future state (the track layer + roadmap autopilot) only earns trust if it
mirrors reality without a human re-stating it. The future-state
reconciliation batch
makes that linkage automatic and tenant-safe. Three pieces: a **lifecycle**
(open-item → track → dispatch), a **loop** (the autopilot tick), and a
**multi-tenancy model** (ADR-007 composite keys).

### The lifecycle

Open items are the source of blockers and follow-up work (see *Open Items
System* above). Tracks are the planning unit for forward-state features.
Dispatches are the executable work. The reconciliation keeps the three in sync:

```
open_items.json  ──(bridge)──▶  track_open_items  ──(reconciler)──▶  tracks.derived_status
   (source of truth)              (per-track links)                   (computed state)
        ▲                                                                    │
        │                          dispatches (terminal? PR merged?) ────────┘
```

1. **Bridge** (`scripts/import_open_items_to_tracks.py`, PR-C #862). Reads the
   on-disk open-items store, resolves each item's current target track, and
   keeps `track_open_items` in sync. It is a **thin orchestrator over the
   single-writer primitives** `tracks.link_open_item` / `tracks.unlink_open_item`
   (decision D1): it owns no `track_open_items` SQL of its own. The whole run is
   one `BEGIN IMMEDIATE` transaction: the read-then-write window is serialized
   (TOCTOU closed) and the mutations are atomic (a failure anywhere rolls the run
   back). It fails loud on an absent/unreadable/wrong-shape source, requires the
   migration 0030 resolution schema (`resolved_at` / `resolution_reason`) and
   fails closed on a pre-0030 DB, and is idempotent. All access is
   `(track_id, project_id)`-scoped (ADR-007).

2. **Reconciler** (`scripts/lib/track_reconciler.py`). After the bridge syncs
   the links, the reconciler recomputes each track's `derived_status` from the
   links, the dependency graph, and the track's dispatches/PR: never an LLM.

3. **Event semantics (D3, honest).** Each `track_open_items` mutation has a
   matching ADR-005 NDJSON ledger event, but under the implemented D3 posture
   those events are emitted **after** the DB commit. The DB is authoritative;
   events are **at-most-once, never orphaned**; a post-commit emit failure is
   logged loudly, is non-fatal (the reconciler re-derives status from the rows),
   and surfaces as CLI exit 4. Exactly-once via a transactional outbox is
   deferred (#867). See ADR-005.

### The derived_status rule (precise)

`track_reconciler._compute_derived_status` evaluates the conditions in order and
returns the first that applies. A track is **`done` only when all of these hold**:

- it has **zero unresolved blocking open-items**: no `track_open_items` row with
  `link_type = 'blocks'` and `resolved_at IS NULL`; and
- **every blocking dependency track is `done`** (each `hard` `track_dependencies`
  edge points at a track whose phase is `done`; `soft` and `overlap` edges are
  advice and never block, and an unknown kind counts as `hard`, fail-closed and
  logged as a warning); and
- **all of its dispatches are in terminal states**:
  `{completed, expired, dead_letter}`; and
- **if it has a linked PR, that PR is confirmed merged**: via a `pr_merged`
  coordination event on one of the track's dispatches. A track with **no
  dispatches** is `done` only when its `pr_ref` is in the merged set (historical
  tracks); a track with no PR and all dispatches terminal is `done` outright.

Otherwise the status is one of:

- **`blocked`**: an unresolved blocking open-item exists, or a dependency track
  is not `done`;
- **`in_progress`**: a dispatch is still in flight, or all dispatches are
  terminal but a linked PR is not yet confirmed merged;
- **`queued`**: only planned/proposed dispatches (or none) and no merged PR.

This rule is deterministic. It is the truth the optional PM-gate automation
(#873) sits on top of: deterministic closes auto-apply, judgment cases
escalate to a human gate.

### The autopilot loop (the tick)

`RoadmapManager.autopilot_tick()` (`scripts/roadmap_manager.py`, PR-D #871) runs
the lifecycle on every tick, **under the `VNX_ROADMAP_AUTOPILOT=1` gate**:

```
autopilot_tick()                       [gate: VNX_ROADMAP_AUTOPILOT=1]
  ├─ track sync:
  │    ├─ bridge: import_open_items_to_tracks()   # sync track_open_items
  │    └─ reconcile_tracks()                       # synchronous; recompute derived_status
  │         └─ status != ok ?  → return {status: "degraded",
  │                                       reason: "track_sync_failed"}   ◀── STOP. No advance.
  └─ (sync ok) → dispatch the next feature step / advance the roadmap
```

The bridge runs immediately **before** the synchronous reconcile; reconcile
failure is surfaced in the tick result. The downstream advance is **gated on a
clean sync**: if the track sync fails, the tick returns `degraded` and refuses to
dispatch a feature step or advance on stale state. The reconcile pass emits its
governance receipt, so the gated path is auditable in the ledger.

### Multi-tenancy: ADR-007 composite keys

All of the above is tenant-scoped. The `dispatches` table was brought into the
ADR-007 pattern (PR-A1 #859): a schema-preserving, in-place,
crash-safe 12-step rebuild swaps any uniqueness keyed solely on `dispatch_id`
for a composite `UNIQUE(dispatch_id, project_id)`, and removes every single-key
variant (inline, table-level, standalone, partial, and `lower(dispatch_id)`
expression indexes). Tenant `project_id` is resolved **fail-closed** from a
precedence chain (resolved DB path → `.vnx-project-id` marker → `VNX_PROJECT_ID`);
conflicting or unknown sources abort, existing NULL/empty/conflicting values
abort before any mutation, and there is **never a silent `vnx-dev` default**.
`build_t0_state` reads canonical tracks and `track_open_items` only with a
`WHERE project_id = ?` predicate, degrading to an explicit `tenant_unavailable`
flag (empty rows) rather than leaking cross-tenant data (PR-B #863). See
ADR-007 and `docs/MIGRATION_GUIDE.md` for the operator runbook.

### Open PRs in the T0 state

`build_t0_state` carries a `pr_queue` section (schema pr_queue/1.1) with one row per open PR: `head_sha`, `mergeable`, `merge_state` and a `ci` object. CI on the head is judged by the merge door's own judge (`check_ci_run_for_head`), not by a rule of the builder. A failed `gh` read gives `available: false` with a reason, and `t0_index.json` (schema t0_index/1.4) then shows `queue.open_prs: null` with `pr_queue_unavailable` instead of `0`. The row keys, the `ci.state` values, the measure cap of 8 and the 12-second deadline are in `docs/core/STATE_FABRIC.md`, "Current: `pr_queue`, the open PRs".

---

## Staging Workflow

Planning lives in the tracks DB and staging lives in the door. Each has one path.

### Planning: the tracks DB

The tracks DB is the only plan source (ADR-047, release v1.8.0). Tracks,
deliverables, dispatches and the dependencies between tracks are rows in it.
`FEATURE_PLAN.md`, `PR_QUEUE.md` and `ROADMAP.md` are no longer read, and the
`init-feature`, `dispatch` and `test*` verbs of `scripts/pr_queue_manager.py`
are gone (`CHANGELOG.md`, 1.8.0, track `retire-feature-plan`, A6). A deliverable
is planned and managed with `vnx deliverable` (`add`, `list`, `promote`,
`close`, `set`, `retarget`, `withdraw`, `end-attempt`; the same verbs sit under `vnx horizon
deliverable`). `retarget` and `withdraw` shipped in v1.8.0 (ADR-049, status Proposed). The
dependency check of `pr_queue_manager.py` (`check_pr_dependencies`) answers from
`track_dependencies`, and missing evidence counts as not ready. The roadmap
autopilot (`RoadmapManager.run_feature_step` in `scripts/roadmap_manager.py`,
ticked under `VNX_ROADMAP_AUTOPILOT=1`) no longer stages anything: when a queued
PR exists it ends with status `failed` and the reason that plan-based dispatch
creation is retired.

### The door: a staged bundle in the central pending dir

`vnx dispatch <dispatch-id>` is the one entry that decides the lane. It reads a
staged bundle from the central data dir, not from the repo:

```
<data_dir>/dispatches/pending/<dispatch-id>/
├── instruction.md
└── dispatch-spec.json
```

The staged bundle is the staging gate (ADR-006). `vnx dispatch stage ...`
writes it and never fires. `vnx dispatch <dispatch-id> --dry-run` prints the
compiled plan and permit and spawns nothing. `vnx dispatch <dispatch-id>`
fires. The door compiles `claude_headless` for Claude and `provider` for the other
providers (`scripts/lib/dispatch_plan.py` (`compile_plan`)); its executor runs the
matching envelope (`scripts/lib/dispatch_cli.py` (`_run_lane`)). No popup sits in this path.

The ruleset lives in one place, `docs/core/DISPATCH_RULES.md`: lane selection
in §5, provider routing in §8, the staging flow in §12. This document does not
repeat them. Decision records:
`docs/governance/decisions/ADR-024-single-entry-door-default-dispatch-lane.md`
(the door as default lane) and
`docs/governance/decisions/ADR-025-raw-file-dispatch-deprecation.md` (the
raw markdown path).

### What is left of the PR-queue code

`scripts/pr_queue_manager.py` still runs on demand and serves `status`, `list`,
`start`, `complete`, `staging-list`, `show`, `patch` and `reject`. `promote`
refuses and names the door (T-A10): a staged spec bundle fired with
`vnx dispatch <id>` is the only queue. Its state is `pr_queue_state.yaml` under
the project's resolved `VNX_STATE_DIR` (`PRQueueManager.vnx_state_dir`), the
per-project central store (ADR-026), not a fixed repo-relative path.

**Reference**: `docs/core/DISPATCH_RULES.md` is the enforced dispatch ruleset.

---

## Review Seats

A review seat is an entry of the project's review stack (`VNX_DEFAULT_REVIEW_STACK`,
default `codex_gate,deepseek_gate` since the operator decision of 2026-11-11; `vnx gate-profile` selects `light`, `standard` or
`heavy`, ADR-060, release 1.9.0) that names a review peer and is not optional
(`scripts/lib/review_seats.py`). `ci_gate` checks CI, `wiring_gate` is not a review
peer and `claude_github_optional` is optional by name, so none of the three is a seat.
An unknown or retired gate name in a stack is refused by name, never dropped quietly.

Which seats a head needs depends on its risk class (release v1.8.0, R3a and R3b).
`scripts/lib/review_risk_class.py` derives the class from the PR diff against the
PR's own base branch, and `seats_for_risk` in `scripts/lib/review_seat_evaluation.py`
turns it into the required seats: the first seat of the stack at `low` and
`medium`, every seat at `high` and `critical`. A project can instead run the signal
rule (`VNX_REVIEW_SEAT_RULE=first_seat_or_every_seat_on_signal`, off by default),
which asks the second seat only when a signal holds; vnx-dev is the only project that
runs it (`docs/core/DISPATCH_RULES.md` section 2). An unknown or empty class requires
every seat, so a class that cannot be read never narrows the review. The merge
door, the `vnx-gate/review` summary check and `vnx pr-ready` read the same rule.

Each required seat gets its own reviewer: one reviewer gate fills at most one seat of a request.
When a seat's reviewer is out, the next gate in the takeover chain reads it
(`docs/core/PROVIDER_LANES.md`, "Takeover chain"; the seat rule itself is
`docs/core/DISPATCH_RULES.md` section 2). The default chain is
`codex_gate,deepseek_gate,claude_gate` (operator decision 2026-11-11, Kimi cancelled;
`_DEFAULT_REVIEW_GATE_TAKEOVER_CHAIN` in `scripts/lib/gate_request_handler.py`).
`claude_gate` is the last link, and a seat never gets a reviewer of the
builder's vendor (R7): such a reviewer is passed over like an unavailable one.
A chain that runs out ends as `chain_exhausted`.

The merge side asks one module which record fills which seat on a PR head:
`review_seat_evaluation.evaluate_review_seats`. The merge door (`scripts/pr_merge.py`),
the `vnx-gate/review` summary check, `vnx pr-ready`, track closure and
`t0_gate_enforcement` all read it, so no evaluator derives a seat of its own. A seat is
filled by a completed record on this exact head with zero blocking findings and complete
evidence. Blocking always blocks: a FAIL verdict or a blocking finding from any review
peer on the head, in its JSON or in its report on disk, refuses the merge whatever the
other seats say. A missing or failed reviewer is absence, not a vote (ADR-037): the seat
stays unfilled and neither signs nor rejects.

Reviewer prompts carry no repo map or intelligence and skip the base worker layer:
`scripts/gate_runner.py` assembles them with `PromptAssembler().assemble(dispatch_metadata={"role": "reviewer"}, ...)`
(lines 1249 and 1288, no `repo_map` or `intelligence` key) and `scripts/lib/prompt_assembler.py`
skips L1 for `role == "reviewer"` (line 147). The merge-door checks are in
`DISPATCH_RULES.md` sections 2.1 and 2.2, the evidence rules in
`docs/core/45_HEADLESS_REVIEW_EVIDENCE_CONTRACT.md`, the reviewer split in ADR-008. The
seat rule and the per-seat reviewer shipped in v1.7.2, the risk class in v1.8.0.

---

## Multi-Provider Dispatch

### Dispatch lanes and provider routing

VNX drives every provider as a CLI subprocess and never imports a vendor SDK
(the `no-anthropic-sdk` constraint enforces this in CI). The hard guard-rails on
which provider may serve which lane live in one machine-readable SSOT:
`scripts/lib/providers/provider_constraints.yaml`.

The door has two execution lanes (`scripts/lib/dispatch_plan.py` (`compile_plan`)):

| Provider | Compiled lane | Executor |
|---|---|---|
| `claude` | `claude_headless` | `scripts/lib/dispatch_envelope.py` (`run_envelope_headless_plan`), running `claude -p` |
| Non-Claude providers, including codex, gemini, kimi and the GLM/DeepSeek harnesses | `provider` | `scripts/lib/dispatch_envelope.py` (`run_envelope_plan`), through `scripts/lib/provider_dispatch.py` |

The terminal-bound subprocess transport is a separate compatibility surface:
`scripts/lib/terminal_lane.py` (`is_headless_terminal`) always selects headless for
T1-T3; their old adapter selectors cannot opt them back into tmux. Other terminals
require the explicit subprocess selector. It is not a third lane of the door
(`scripts/lib/dispatch_cli.py` (`_run_lane`)).

Billing is resolved from provider and authentication, not inferred from headless
execution (`scripts/lib/dispatch_plan.py` (`_resolve_billing`)). The routing constraints
are in `scripts/lib/providers/provider_constraints.yaml`; the full transport,
authentication and billing reference is [Provider Lanes](PROVIDER_LANES.md).
The operator's provider-family switch is enforced before the door fires
(`scripts/lib/dispatch_cli.py` (`_provider_switch_verdict`);
[Provider Switch](PROVIDER_SWITCH.md), ADR-044).

### Provider lane map

The per-lane table (auth, transport, primary use, maturity) lives in one place
now: `docs/core/PROVIDER_LANES.md`. It replaces a capability matrix that used
to live here and drifted (naming Gemini a review-capable "Experimental"
provider after it was retired as a reviewer, and omitting kimi/glm-harness/
deepseek-harness entirely).

### Skill Sync

During `vnx init`, skills are synced to all provider directories:
- `~/.claude/skills/`: Claude Code (user-level)
- `.claude/skills/`: Claude Code (project-level)
- `~/.codex/skills/`: Codex CLI
- `.gemini/skills/`: Gemini CLI

Each skill has a `SKILL.md` with YAML frontmatter (required for Codex CLI discovery) and a `references/` directory mapping to project files.

### Skill alignment (`vnx align check`)

`vnx skills sync` copies the skills of the running engine into a project. `vnx align check [--json] [--project-dir DIR]` says whether that is needed (it also checks the permission rules and the hooks, below): it compares each skill folder of the project (`.claude/skills/`, plus the mirror of each harness in `VNX_PROJECT_HARNESSES`) with the release that `.vnx-version` pins, and changes nothing ([ADR-125](../governance/decisions/ADR-125-project-alignment.md)). It prints names and states, never the content of a file. Exit 0 means aligned, 1 a deviation, 2 that something is `unmeasured` (deviations are then printed too). The names come from `templates/release_surface.json` in the pinned release; a project on a release without that file is `unmeasured`. A PR that adds, drops or renames a skill file, a permission rule or a hook runs `scripts/release/release_surface.py write`; a test refuses a stale list.

| State | Meaning |
|---|---|
| `equal` | shipped by the release, with the same bytes |
| `differs` | shipped, but a file of the skill is missing or has another text; a deviation, also when the project changed it on purpose |
| `missing` | shipped, and not in this folder; a deviation |
| `retired` | shipped by an earlier release and dropped since; a deviation, and the project removes it |
| `project_owned` | on neither list of the release: the project's own, and no deviation |
| `undeclared_folder` | a mirror with shipped skills of a harness the project does not declare; its content is not compared |
| `unmeasured` | no pin, a release without the list, or something that cannot be read; the line ends with the kind of the error |

The same command compares the `allow` and `deny` rules in `.claude/settings.json` with those the pinned release ships (your personal `settings.local.json` is not read). Each list is judged by itself: a shipped rule that is not in the same list is `missing` (all of them without a settings file), a dropped one that is still there is `retired`, any other is `project_owned`, and so is a shipped `allow` rule that the project denies. A release whose list holds no rules gives one `unmeasured` item (`NoPermissionList`). `vnx regen-settings --merge` adds missing rules; it is not changed by this check.

A rule is never printed. It is named as `permissions.<list>[<position>] of <file>`, with the position counted from 0. Look it up with `jq '.permissions.deny[2]' <file>`. For `.claude/settings.json` that is the file in the checkout. For `templates/settings_vnx_keys.json.tmpl` it is the file of the pinned release, not of your running engine: `~/.vnx-system/versions/v<pin>/templates/settings_vnx_keys.json.tmpl`.

The hooks in that settings file are compared with what `vnx regen-settings` of the pinned release writes for this checkout. A hook with the same command and matcher is `equal`. One that runs the same scripts on the same event with another command, engine folder or matcher `differs`: a hook of an older release reads like that, also when it stands beside the right one. Without such a hook on that event it is `missing`. A hook of VNX that the release dropped is `retired`, and every other hook is `project_owned`. The script that a release copies to `.claude/hooks/` is compared byte for byte. A hook is named by its event and scripts; its command and matcher are never printed. A release whose list holds no hooks gives one `unmeasured` item (`NoHookList`). `vnx regen-settings --merge` repairs the hooks, `vnx bootstrap-hooks` the copied script.

`vnx doctor` shows the outcome in one line, `release:alignment`: equal, the count per deviation, or `unmeasured` with the kind. It is at most a warning, so only `--strict` exits 1 on it. A project without a pin gives no warning.

### Tmux Environment Isolation

**Problem**: the tmux server's global environment carries stale VNX variables from previously launched projects.

**Solution** (2 layers, `scripts/commands/start.sh`):
1. **Session-level tmux env**: `set-environment -t` overrides the global env
2. **Per-pane shell cleanup**: unset every variable in `VNX_VARS` (`scripts/lib/vnx_start_runtime.py`, the one canonical list) and re-export the correct values before launching the CLI

**Launch file**: layer 2 and the start of the harness stand in `$VNX_DATA_DIR/t0-launch-<checksum of the session name>.sh` (mode 0600, one per tmux session, replaced at each start). `vnx start` types only `source ~/.zshrc 2>/dev/null && source '<file>'`, and Enter as a separate keystroke. macOS cuts a typed line at 1024 characters while the shell in the pane still starts, so the whole launch on one line gave no T0 in a project with a long path. When the file cannot be written, or its path is too long to type, the start is refused before any session or process is stopped.

**Cross-project contamination guard** (`vnx_paths.sh`):
- Detects when `PROJECT_ROOT` doesn't match the script's location
- Unsets `VNX_DATA_DIR`, `VNX_STATE_DIR`, `VNX_DISPATCH_DIR` to prevent data writes to wrong project

### Path Resolution

`scripts/lib/vnx_paths.sh` provides dynamic path resolution:
- `_resolve_node_path()` -- finds node via nvm > system PATH
- `_resolve_venv_path()` -- finds Python venv in project or main worktree
- `_resolve_project_root()` -- git-based resolution with worktree awareness
- Cross-project contamination guard: validates inherited VNX_HOME matches computed default
- A pip-installed engine (in `site-packages` or `dist-packages`, no `.git` of its own) takes the caller's project, as in `vnx_paths.py`; project state inside the package is refused

---

## Governed Memory and Key Decisions

### Governed memory: past, current, future

Memory is where most agent systems are weakest. Most bolt a vector store onto a stateless model and call it memory. I treat memory as a governed state machine with three tenses, each with its own store and its own audit guarantees.

The PAST is append-only NDJSON receipts: a forensic ledger of every dispatch, gate, and merge, with hash-chain verification tooling (`audit_chain`) available over it. The chain is opt-in per project (`VNX_HASH_CHAIN_REQUIRED`) and off by default; the main ledger is unchained today, designed for epoch rotation once enabled ([ADR-029](../governance/decisions/ADR-029-hashchain-epoch-rotation.md)). The ledger itself is forensic, not lossy, and is in production now. Learning and dreaming read it; they change nothing without an operator approval.

The CURRENT is `runtime_coordination.db` (SQLite WAL): real-time orchestration state, leases, tracks, and dispatch status that any terminal can read for situational awareness. The `dispatches` table is ADR-007 tenant-scoped on a composite `UNIQUE(dispatch_id, project_id)`, rebuilt in place by a crash-safe migration (#859).

The FUTURE is the track layer and roadmap autopilot: planned features modeled as project-scoped tracks with a dependency graph, which the system can advance under human approval gates. The FUT-1 track schema, DAL, and CLI and the FUT-2 ADR-007 tenant-scoping have shipped, and the tracks layer is now activated for forward-state planning. The future-state reconciliation keeps it consistent automatically: an open-item → track bridge syncs `track_open_items` through the single-writer `tracks.py` primitives, then a reconciler derives each track's status. A track is `done` only when it has no unresolved blocking open-items, every dependency track is done, all of its dispatches are in terminal states, and any linked PR is confirmed merged. Both run inside the autopilot tick, which refuses to advance on a failed sync. The autopilot stays opt-in: it plans, but a human still approves the last step. A deliverable is promoted and closed by a human (`vnx deliverable promote` and `close`); when a track is declared done, the reconciler also completes its deliverable stubs (`deliverable_auto_completed`). A PR is linked to a track with `vnx objective link-pr` ([HORIZON_LIFECYCLE.md](../core/HORIZON_LIFECYCLE.md)).

A learning layer (`quality_intelligence.db`) consolidates the past into patterns and antipatterns that get injected into future dispatch context. Two parts feed it, and both only propose.

**Learning loop.** It mines the receipts for recurring failures and queues rule proposals. The queue fills only with `VNX_LEARNING_LOOP_QUEUE=1` (or persist mode, `VNX_LEARNING_LOOP_PERSIST=1`), both off by default, and an operator records the decision with `vnx learning decide-rule` ([ADR-065](../governance/decisions/ADR-065-leren-is-voorstellen.md), [SELF_LEARNING_LOOP.md](../intelligence/SELF_LEARNING_LOOP.md)). Every reader of `prevention_rules` keeps a loop rule out unless it has an active activation and the ledger verdict is fresh and `ok` or `pending`. In persist mode `ingest_approved_rules` activates only a rule whose operator decision is recorded for this project and whose proposal is unchanged since that decision, and `scripts/deactivate_pattern_activation.py` switches an activation off for good. Where a lesson belongs is fixed in [ADR-067](../governance/decisions/ADR-067-learning-capture-routing.md), and who owns a learned pattern in [ADR-068](../governance/decisions/ADR-068-learning-signaal-attributie.md). Whether injected intelligence changes outcomes is measured per arm by `scripts/intel_injection_join.py effect`, which refuses a verdict below 200 resolved dispatches per arm ([ADR-069](../governance/decisions/ADR-069-intelligence-effectmeting.md)). I have not measured an effect yet.

**Dreaming.** Auto-dream consolidates the store at night. It is opt-in: `vnx dream install-scheduler` installs the nightly job (launchd label `com.vnx.auto-dream`) and a watch job (`com.vnx.dream-watch`) that runs `scripts/dream_liveness_probe.py`. `vnx doctor` reports a missed or disabled night from the same reader ([ADR-066](../governance/decisions/ADR-066-dream-liveness-watch.md); the consolidation itself is [ADR-019](../governance/decisions/ADR-019-auto-dream-memory-consolidation.md), and it runs on DeepSeek unless `VNX_DREAM_PROVIDER` names `kimi`). It stays burning in until a run of measured nights says otherwise.

The point is not that the AI remembers. The point is that what it remembers is governed: every memory has a receipt, every plan has a gate, and a human owns the boundary.

### Architecture decisions

The decisions behind VNX are written down, not implied. The Architecture Decision Records under [docs/governance/decisions/](../governance/decisions/) cover the system end to end. The ones that shape it most:

- [ADR-005](../governance/decisions/ADR-005-ndjson-audit-ledger-primary.md): append-only NDJSON ledger as the primary observability surface
- [ADR-006](../governance/decisions/ADR-006-staging-promote-human-gate.md): staging then promote, with a mandatory human approval gate
- [ADR-008](../governance/decisions/ADR-008-dual-llm-adversarial-review.md): cross-vendor adversarial review (codex plus deepseek, amended 2026-11-11) bound by a contract hash
- [ADR-011](../governance/decisions/ADR-011-manager-worker-hierarchy.md): manager plus worker hierarchy with explicit depth, not depth-1 subagents
- [ADR-012](../governance/decisions/ADR-012-hybrid-interactive-headless.md): hybrid interactive and headless execution, no retire-interactive
- [ADR-014](../governance/decisions/ADR-014-autonomous-chain-dispatch.md): autonomous mode is pre-approved chain dispatch, never gate bypass
- [ADR-022](../governance/decisions/ADR-022-provider-agnostic-skill-injection.md): one structured plain-text skill prompt for every provider lane, no per-CLI mechanisms
- [ADR-030](../governance/decisions/ADR-030-plan-first-gate-enforcement.md): the plan-first gate enforced at the dispatch door and the merge gate, advisory-first: plan before work, structurally

For how the architecture got here, [docs/_archive/manifesto/EVOLUTION_TIMELINE.md](../_archive/manifesto/EVOLUTION_TIMELINE.md) (archived) reconstructs the technical evolution over roughly six months, including the private incubation provenance. The public repository is the extraction, hardening, and packaging of work that started inside a private product.

---

## Learning Loop

Shipped and opt-in. `VNX_LEARNING_LOOP_ENABLED` is `0` by default
(`scripts/lib/config_registry.py`). When an operator turns it on, the daily cycle
(`scripts/learning_loop.py`) reads the receipt trail and writes proposals to pending
files: prevention rules, archival candidates and skill-body refinement diffs. Nothing in
those files changes an agent until an operator runs the approve step. The system
proposes and the operator decides (ADR-065, "leren is voorstellen").

Confidence reconciliation runs only in persist mode
(`scripts/learning_loop.py` (`LearningLoop._cycle_reconcile_confidence`)); writing
learned patterns also needs an approval bound to the proposed changes
(`scripts/lib/qi_learning_approval.py` (`claim_approval`)). Queue and persist cycles
check the ledger before extraction and return a named refusal when it cannot be
used (`scripts/learning_loop.py` (`LearningLoop._ledger_gate`)). The receipt filter
keeps a failure with an unknown provider if it has a usable model or report path
(`scripts/learning_loop.py` (`LearningLoop.extract_failure_patterns`)).

The mechanism, the operator CLI and the review ritual are in
`docs/intelligence/SELF_LEARNING_LOOP.md`. Learning from operator steering (ADR-072,
status Proposed) adds a bound transcript source, a closed class table and a proposal
store with its own identity. An approval records a decision but applies nothing
(`scripts/lib/steering_proposal_store.py` (`decide`)). Those first three parts were released in 1.9.0
(`scripts/lib/operator_steering_source.py`, `operator_steering_class.py`,
`steering_proposal_store.py`). Its proposals follow the same rule: a human decides.

---

## Dreaming

Shipped and opt-in. `VNX_DREAM_SCHEDULER_ENABLED` is `0` by default. When it is on, a
scheduled job (`scripts/dream/scheduler.py`, a LaunchAgent on macOS) consolidates the
memory notes of a project overnight (`scripts/dream/consolidator.py`, ADR-019). The result
is a pending-review file, not a change: `scripts/dream/review_gate.py` approves or
rejects it, so a dream outcome is applied only after an operator decides.

A liveness watch (`scripts/dream_liveness_probe.py`, ADR-066) reads whether the cycle
actually ran on recent nights, so a silent scheduler shows up as such.

---

## Harness Portability

The orchestrator role is a file, `.claude/terminals/T0/role-orchestrator.md`. `vnx role
sync --apply` refreshes it in a project and mirrors the same text into `AGENTS.md`
(Codex) and `GEMINI.md` (Gemini) as a marked block. Workers run on claude, codex, kimi,
gemini, deepseek and glm through the provider lanes, and an agent is a folder under
`agents/<role>/` with its own role file and `config.yaml`.

That is how far it goes today. A live T0 session on another harness has not been run on
this project, so I do not claim that VNX works with any harness. The role sync, the
lanes and the measured coupling points are in `docs/core/PROVIDER_LANES.md`
("The orchestrator role on other harnesses") and ADR-042.

---

## CLI and Configuration

### VNX CLI (`bin/vnx`)

**Commands**:
```bash
vnx init              # Initialize VNX in a project (terminals, skills, hooks, quality DB)
vnx start             # Launch tmux session with all terminals
vnx stop              # Stop all orchestration processes
vnx doctor            # Health check (tools, dirs, templates, path hygiene)
vnx update            # Pull latest VNX from GitHub remote (.vnx-origin)
vnx cost-report       # Token usage and cost metrics
vnx analyze-sessions  # Populate session analytics from Claude Code JSONL logs
vnx analyze-sessions --dry-run  # Diagnose session discovery without writing
```

### Command Loader Architecture

`bin/vnx` acts as a thin dispatcher. New commands are loaded from `scripts/commands/<name>.sh` via the `_load_command()` function, which sources the file and calls `cmd_<name>()`. This keeps the main script stable while allowing commands to be added independently.

Extracted commands: `start`, `stop`, `doctor`, `regen-settings`, `new-worktree`, `merge-preflight`, `finish-worktree`, `recover`, `registry`, `status`, `ps`, `cleanup`, `restart`.

### Settings Patch Management

`settings.json` is patch-managed, not wholly VNX-owned:
- **VNX owns**: `hooks`, `env.VNX_*`, baseline `permissions.allow/deny`
- **Project owns**: extra `env` keys, `permissions.ask`, `additionalDirectories`
- **Merge semantics**: `allow/deny` use union with deny-over-allow precedence

Commands: `vnx regen-settings --merge` (update VNX keys) | `--full` (first-time init) | `--validate` (check structure).

**`config.env`** (project-level, sourced by `vnx start`):
```bash
VNX_T0_PROVIDER=claude_code    # T0 provider (claude_code/codex_cli/gemini_cli)
VNX_MODEL=sonnet               # Default build-worker model: provider_constraints.yaml pins the actual floor/default
VNX_T1_PROVIDER=codex_cli      # T1 role can use a different provider
```

The Python start runtime (`StartConfig.from_env`, also used by `build-commands`)
reads `VNX_T0_PROVIDER` and `VNX_T0_SKIP_PERMISSIONS` through `VNX_T3_SKIP_PERMISSIONS`
via `config_runtime`: override > project row > global config > preset env > registry
default. T0 defaults to `claude_code`; all four permission skips default to `0`.
Writing a skip row through `vnx config set` requires an approval id. The existing
non-strict reader falls back when a store is unreadable; env `0` keeps prompts on.
`bin/vnx` still exports the preset env. The separate T0 launch in `start.sh` still
reads its env directly; these Python reader settings do not change that shell path.

A codex T0 starts only when `scripts/lib/adapters/codex_t0_activation.py check` exits 0: its proof record
(`<state_dir>/codex_t0_activation.json`, format in the module docstring) passed the live guard test and still
matches the codex version, `hooks.json`, the guard scripts and `scripts/hooks/codex_hook_adapter.py`, which
translates codex events for them (OI-3400). Any other state stops `vnx start` before it kills
anything (`codex T0 refused: ...`); nothing skips it (HB-5a). The record is tamper-evidence, not a boundary.
`scripts/lib/adapters/codex_hooks_install.py install|check` generates one `hooks.json` entry per Claude
`PreToolUse` guard (a `scripts/hooks/codex_hook_adapter.py` call pinned to the guard's sha256); `install` removes
only the adapter's own commands (a parsed `<python> .../scripts/hooks/codex_hook_adapter.py ... --sha256` call,
not any command that mentions the name), so every other hook stays; codex runs a new entry after a review in `/hooks` (HB-5d).
A codex shell call sent as an argv list `[<bash|sh|zsh|dash|ksh>, ..., -<flags with c>, <script>]` reaches each guard
twice, as the script the shell runs and as the joined argv, and is refused when either is refused; such a list with
no script after the `c` flag is a deny (HB-10, OI-3388).
The T0 then runs `scripts/codex_guard_live_test.sh`, which proves the refusals with `codex exec` and writes the record (HB-5c).
A refusal counts only from codex's own rollout file of that run: a call of the probe's tool whose linked output is, by its structure, a hook denial (code mode: part 0 `Script failed` and a later part starting with `Script error:\n<denial>`; a direct call: one output part starting with `<denial>`) while the call's own input holds no `[vnx-guard`; the tag in model text, model-written code or a command's stdout never counts, the permitted command counts only from `Script completed` with a parsed top-level `exit_code` of 0, and a child session of the subagent probe means the spawn ran (HB-5g).
Codex picks the denial wording by tool, and each probe accepts its own only: `Command blocked by PreToolUse hook: [vnx-guard <guard>]` for the shell and `apply_patch` probes, `Tool call blocked by PreToolUse hook: [vnx-guard <guard>]` for `subagent_spawn` (HB-14).

**`config.yml`** (`.vnx/config.yml`, gitignored): written by `vnx init`, real keys only:
```yaml
project_root: "/path/to/project"
project_id: "my-project"
vnx_data_dir: "/path/to/resolved/data/root"
```
The installed VNX version is a separate one-line file, `.vnx-version`, not a
key in `config.yml`: `vnx init --set-version <ver>` is the only thing allowed
to rewrite it once it exists.

### Quality Advisory Pipeline

**On every completion**, `append_receipt.py` generates a quality sidecar:
```json
{
  "decision": "approve_with_followup",
  "risk_score": 0.35,
  "findings": [
    {"severity": "warn", "file": "lead_scoring_engine.py", "message": "File exceeds 500 lines (555)"}
  ]
}
```

**T0 receives** quality advisory signal with top-10 findings (severity, file, symbol, message).

**Thresholds** (`scripts/lib/quality_advisory.py`, a hard ceiling for the blocker; grandfathered files stay a standing advisory):
- Python: warning at 500 lines, blocker at 1200
- Shell: warning at 300 lines, blocker at 600

---

**Document Status**: Active. Verified against `origin/main` at `c41411fea` (2026-11-12).
**Governance Model**: Deliverable-based (T0 sole authority, evidence tracking, no auto-completion)
**Maintainer**: T-MANAGER
