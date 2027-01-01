# The fields an agent reads at its start

**Status**: Active
**Last Updated**: 2027-01-01

Per field: who writes it, where the truth is, who reads it, how to compare it, and a proposal. An existing check measures the age of a file, not whether it is true. `scripts/analysis/state_truth_audit.py --project-id <id> --state-dir <dir> [--json]` does every comparison below; it writes nothing and leaves no lock. This page changes nothing: each repair or removal is its own PR.

- Result `true`, `untrue` or `not_measured`, with a code. Exit 0: all true. 1: one or more untrue. 3: nothing untrue, one or more not measured (a learning step counts). 2: arguments refused.
- A source that is absent, empty, unreadable or corrupt is never `true`, so an empty `dispatches/pending` reads `source_empty`, also when the field says 0.
- `source_changed_after_build`: the source is newer than the build, so the field was possibly right when it was built. `mismatch`: no later change explains it.
- `not measured` in the column "How to compare" means that the script has no comparison; the reason is in the last column. It is no reason to remove a field.
- `I` is `scripts/build_t0_state.py`. "T0" as reader is the session that opens the file (`role-orchestrator.md`); no function reads the field then. `P` is `scripts/build_project_status.py::build_project_status`, `H` is `hooks/sessionstart.sh`.

## `t0_index.json` and `t0_state.json`

The state holds the full form of most index fields; such a field has one comparison, on the index.

| Field | Writer | Source of truth | Reader | How to compare | Proposal |
|---|---|---|---|---|---|
| `t0_index.timestamp` | `I::_build_t0_index` | `generated_at` in `t0_state.json` | T0 | both files are of one build | keep |
| `t0_index.queue.pending` | `I::_build_queues` | `dispatches/pending` | `P` | count the bundles | keep |
| `t0_index.queue.blocking_open_items` | `I::_collect_open_items` | `open_items.json` | `P` | count open blockers; the writer reads `open_items_digest.json`, a copy | repair: read the source |
| `t0_index.live_work.counts` | `I::_build_live_work` | `dispatches` in `runtime_coordination.db` | T0, `P` | sum against the rows in flight; not per bucket, that needs the locks | keep |
| `t0_index.pr_chains.counts` | `I::_build_pr_chains` | `pr_carry/*.json` | T0 | count per code | keep |
| `t0_index.stale_staged.count` | `I::_build_stale_staged` | `dispatches/pending`, receipts, worktrees | T0 | more than the old bundles without a receipt is untrue; fewer is `worktrees_not_visible` | keep |
| `t0_index.recent_receipts` | `I::_build_recent_receipts` | `t0_receipts.ndjson` | T0 | time, id and status of the newest three over the whole ledger | keep |
| `t0_index.open_outcomes.total` | `open_outcomes.py::build_open_outcomes` | receipts and `t0_decision_log.jsonl` | T0, `ledger_health.py::check_open_outcomes` | recount; an id of a plan gate, a panel or a tie break is a reading and no outcome | repair: leave plan readings out |
| `t0_index.health.db_initialized` | `I::_init_and_check_db` | `runtime_coordination.db` | `P` | the table `terminal_leases` is there | keep |
| `t0_index.health.uptime_seconds` | `I::_build_system_health` | `panes.json`, a file of the tmux time | `P` | age of that file at the build | remove: it is the age of a file, not an uptime |
| `t0_index.health.beacon_health.overall` | `health_beacon.py::beacon_summary` | `health/*.json` | T0, `P` | read the beacons again | keep |
| `t0_index.health`, `t0_state.system_health` | `I::_build_system_health` | processes, launchd, beacons | T0, `P`, `vnx_status.py` | not measured | keep; `status`, the livenesses and `failing` need the process table |
| `t0_index.track_freshness.tracks` | `I::_reconcile_tracks_fresh` | `tracks` in `runtime_coordination.db` | T0 | count the rows | keep |
| `t0_index.track_freshness.autoclose_degraded` | `I::_autoclose_health` | `reconcile_summary.json` | T0 | the same rule at the time of the build | keep |
| `t0_index.track_freshness.derived_refreshed`, `t0_index.track_freshness.drifted`, `t0_index.track_freshness.plan_gated`, `t0_index.track_freshness.reason`, `t0_index.track_freshness.autoclose_reason` | `I::_reconcile_tracks_fresh` | the reconcile of that build | T0 | not measured | keep; a recount is a reconcile, and that writes |
| `t0_index.contract_invalid.total` | `contract_invalid_ledger.py::build_contract_invalid_summary` | `t0_receipts.ndjson` | `H` | recount | repair: the total only grows, so it asks for nothing |
| `t0_index.contract_invalid.last_24h` | the same | the same | `H` | recount over the day before the build | keep |
| `t0_index.lifecycle.counts` | `I::_lifecycle_count_index_summary` | `health/lifecycle_count.json` | T0; `H` prints `line` | equal to the beacon | keep |
| `t0_index.review_silence.line` | `review_silence.py::refresh` | `review_gates/rounds.ndjson` and receipts | `H` | recount the builds since the last verdict | keep |
| `t0_index.operator_inbox.open_total` | `I::_build_operator_inbox` | `operator_queue.ndjson` | T0; `H` reads the summary itself | count the open points | keep |
| `t0_index.setup_steps.line` | `I::_setup_steps_section` | `setup_steps.ndjson` | `H` | count the steps that are not done | keep |
| `t0_index.permission_proposals.total` | `permission_chain.py::open_view` | `steering_proposal_decisions.ndjson` | T0 | replay the decisions | keep |
| `t0_index.git_branch`, `t0_index.git_head`, `t0_state.git_context` | `I::_build_git_context` | git in the checkout that built | `P` | not measured | repair: name the checkout; a build from a worktree writes its own branch here |
| `t0_index.queue.open_prs`, `t0_index.pr_queue_unavailable`, `t0_state.pr_queue` | `pr_queue_state.py::build_pr_queue_state` | GitHub | `P`, `vnx_status.py` | not measured | keep; needs the network |
| `t0_index.logins.status`, `t0_index.logins.line`, `t0_index.review_silence.status` | `login_notice.py::refresh`, `review_silence.py::refresh` | the Claude CLI; a setting | `H` | not measured | keep |
| `t0_index.besluiten`, `t0_state.besluiten` | `besluiten_adapter.py::state_block` | `daily-log/besluiten.ndjson` in the checkout | T0 | not measured | keep; not in the state dir |
| `t0_index.schema`, `t0_index.last_rebuild_seconds`, `t0_state.schema_version`, `t0_state._build_seconds`, `t0_state.lifecycle_sweep` | `I::build_t0_state` | the build itself | none found | not measured | keep |
| `t0_state.open_items.open_count` | `I::_collect_open_items_per_project` | `open_items.json` | T0 | count the open items | repair, as the blockers |
| `t0_state.queues.conflict_count` | `I::_build_queues` | `dispatches/conflicts` | `vnx_status.py` | count the files | keep |
| `t0_state.queues.completed_last_hour` | `I::_build_queues` | `t0_receipts.ndjson` | `vnx_status.py` | recount over the hour before the build; the writer reads 500 lines | keep |
| `t0_state.tracks.A`, `t0_state.tracks.B`, `t0_state.tracks.C` | `update_progress_state.py::update_track`, copied by `I::_build_tracks` | `progress_state.yaml`, which only the old terminals feed | `build_current_state.py::_render_in_flight` | names work that does not run, or a receipt a day behind the ledger | remove: `live_work` holds what runs |
| `t0_state.quality_digest.total_items` | `build_t0_quality_digest.py`, copied by `I::_build_quality_digest` | `t0_quality_digest.json` | T0 | equal to the digest; not whether the digest is true | repair: an absent digest reads 0 |
| `t0_state.dream_reviews.pending_count` | `dream_liveness.py::read_reviews` | `dream/*-pending-review.json` | T0 | count again | keep |
| `t0_state.memory_ledger.notes` | `I::_memory_ledger_counts` | `memory_ledger.ndjson` | T0 | replay the ledger; not the notes themselves | keep |
| `t0_state.strategic_state` | `I::_build_strategic_state` | `strategy/` beside the state dir | T0 | not measured | keep |
| `t0_state.generated_at`, `t0_state.stale_staged`, `t0_state.track_freshness`, `t0_state.contract_invalid`, `t0_state.live_work`, `t0_state.recent_receipts`, `t0_state.open_outcomes`, `t0_state.permission_proposals`, `t0_state.pr_chains`, `t0_state.lifecycle_count`, `t0_state.review_silence`, `t0_state.logins`, `t0_state.operator_inbox`, `t0_state.setup_steps` | `I::build_t0_state` | as the index field | T0, `vnx_status.py` | not measured | keep; the index row measures them |

## Lines of the SessionStart hooks

Each is read at the start itself, so there is no stored copy to compare: `not measured`. Proposal: keep, unless the last column says otherwise.

| Line | Writer | Source of truth | Remark |
|---|---|---|---|
| role alarm, `T0 ROLE` | `H` with `fleet_role_drift.py`, `sessionstart_t0_probe.py::role_line` | `CLAUDE.md` of the terminal, the actor class | |
| playbook file and body | `H` with `t0_playbook.py::resolve` | the playbook of the fabric | |
| `STATE FRESHNESS`, expired exclusions | `H` with `session_state_freshness.py` | a time in three files; `test_exclusions.txt` | repair: `ok` says young, not true |
| `Open items` and top three | `H` | `open_items.json` | repair: a failed `jq` prints 0 |
| `contract_invalid`, lifecycle, reviews, setup, logins | `H` | the index rows above | repair: an unreadable index prints `contract_invalid: 0` |
| operator inbox | `sessionstart_t0_probe.py::inbox_text` | `operator_inbox_summary.json` | |
| `Beacon health`, `Producer freshness` | `H` with `health_check.py`, `producer_freshness_monitor.py` | `health/*.json`; the last sweep | |
| dead hook path, interpreter parity, silent monitor | `hookpin_check.sh`, `path_parity_check.sh`, `monitor_tripwire.sh` | settings, launchd, the heartbeat | only on a fault |
| doorbell | `agent_message_bell.py` | the agent messages | |
| T1, T2, T3 worker text | `H` | fixed text about the old terminals | remove |

## What the lane puts in a builder prompt from a store

`skill_context.py::_inject_skill_context` is the reader of every item. All are `not measured`: a prompt is no state, and its content may not be shown. A reviewer prompt gets none of these (`reviewer_roles.py::enrichment_allowed`); its own fields are not in this table yet.

| Item | Writer of the store | Selected by | Proposal |
|---|---|---|---|
| repo map | none, built from the checkout | `dispatch_enricher.py::apply_repo_map_layer` | repair: without `networkx` it ranks by position, and the map then says little about the task |
| proven pattern | `pattern_upsert.py::upsert_success_pattern` | `proven_pattern.py::query_proven_patterns` | keep |
| antipattern, prevention rule | `pattern_upsert.py::upsert_antipattern`, `tag_intelligence.py`, `learning_loop.py::_ingest_rule` | `failure_prevention.py::query_failure_prevention` | repair: see the rules route |
| comparable dispatch | `dispatch_metadata_db.py` | `recent_comparable.py::query_recent_comparable` | keep |
| ADR, schema section, code anchor, document | `index_adrs.py`; the checkout | `adr_relevant.py`, `code_anchor.py`, `doc_relevant.py` | keep |
| finding of an earlier round, operator memory, scout sketch | the review gates, the memory folder, `scout_prepass.py` | `code_anchor.py`, `scout_sketch.py` | keep |

## The learning route

Counts come from the script, per project; `learning_stops_at` names the first step without a row. Tables are in `quality_intelligence.db`.

| Route and step | Written by | Read by |
|---|---|---|
| suggestions, captured: `improvement_suggestions` | `runner.py::_store_suggestions`, without a `project_id`, so the default of the column counts; a store that never got the column is counted whole, `counted_without_project` | `intelligence_bridge.py::_bridge_improvement_suggestions` |
| suggestions, proposed: `antipatterns` of type `suggestion` | `intelligence_bridge.py::_bridge_improvement_suggestions` | `failure_prevention.py::query_failure_prevention`, `generate_suggested_edits.py` |
| suggestions, decided: `status` and `acted_on_at` | **none found: the route stops here**, every row stays `new` | none found |
| rules, captured: `prevention_rules` | `tag_intelligence.py::_store_prevention_rule`, without a `project_id`; `learning_loop.py::_ingest_rule` | `failure_prevention.py::query_failure_prevention` |
| rules, proposed: `pending_rules.json` | `prevention_rule_store.py::queue_rules` | `learning_inventory.py::queues_summary` |
| rules, decided: `prevention_rule_decisions.ndjson` | `prevention_rule_store.py::decide` | `learning_loop.py::ingest_approved_rules` |
| rules, used: `pattern_activation` | `pattern_activation.py::record_activation` | `pattern_activation.py::injectable_clause` |
| rules, effect | **none found: the route stops here**; the criterion is stored and nobody measures it | none found |
| patterns, captured: `success_patterns` | `pattern_upsert.py::upsert_success_pattern` | `proven_pattern.py::query_proven_patterns` |
| patterns, proposed: `dispatch_pattern_offered` | `_recording.py::record_pattern_usage` | `intel_effect_secondary.py::week_stats` |
| patterns, used: `pattern_injection_outcome` | `gather_intelligence.py::_record_one_injection_outcome` | `intel_effect_secondary.py::week_stats` |
| patterns, effect: `confidence_events` | `intelligence_persist.py::_insert_confidence_event` | `payload.py`, only to write no event twice; the confidence itself goes back into `success_patterns` |
