# ADR-131 - From an install to a first result: contract, setup, intake and one vendor

**Status:** Proposed 2026-12-31 (track `onboarding-and-project-start`, O2, dispatch `dlv-eef64034e91e`). Accepted when it merges.
**Date:** 2026-12-31
**Decided by:** the T0, on the decisions of the operator about a simple install, one or more vendors, and two kinds of project. Where this ADR fills a gap, the text says "filled in here".
**Amends:** ADR-060 and ADR-008, for a project with one vendor (decisions 7 and 8). Each has an amendment that points here.
**Cross-refs:** ADR-003 (Claude through its CLI), ADR-005 (ledger first), ADR-007 (keys over `project_id`), ADR-030 (plan-gate), ADR-041 (review cap), ADR-047 (the tracks DB), ADR-063 (unknown is never zero), ADR-087 (configuration), ADR-089 (WSL2), ADR-100 (builder sandbox), ADR-103 (calibration set), ADR-117 (content boundary), ADR-118 (approval box), ADR-124 (local merge).

**Deterministic or model.** The steps, the contract, the stages, the ledger, the scan, the digest, the publication, the choice of seats and the package fetch are deterministic: schemas, hashes, fixed rows and fixed codes. A model does two things. It turns free text into proposed tracks, because requirements and notes are open language; a schema check, the plan-gate and a person stand behind it. It reads plans and diffs as a reviewer, as today; a missing or unreadable answer is `no-verdict`. A roadmap file that already has the form of the bundle needs no model.

## Context

A new user installs VNX and has no road to a first result. The parts exist and do not fit together. Checked in the code of 2026-12-31:

- **Setup.** `bin/vnx` has `setup`, which runs `scripts/vnx_setup.py`. The pip command (`vnx_cli/main.py`) has none, while `install.sh` recommends it. There are two inits: `scripts/vnx_init.py` and `vnx_cli/commands/init_cmd.py`.
- **Doctor.** `vnx_doctor` in `vnx_cli/commands/doctor.py` gives one flat list. Checks for a user and for a maintainer stand side by side, and nothing says how far a project is.
- **Sync.** `seed()` in `scripts/seed_tracks_from_roadmap.py` overwrites the goal of a track that exists (`update_authored_fields`). `_seed_dependencies` skips a dependency on a track that comes later in the file.
- **The plan-gate.** `run_plan_gate_for_track` in `scripts/planning_cli.py` refuses an unknown track. Its round record holds `plan_sha256`, the hash of the text that the seat read. So a published file and the text that was read can differ, and nobody sees it.
- **One store.** Tracks, dependencies and deliverables share `runtime_coordination.db`. A deliverable is a row in `dispatches`. One transaction over all of them is possible.
- **One vendor does not work today.** In `scripts/lib/plan_gate_panel.py`, `load_seat_roles` refuses one seat in both roles and `_refuse_shared_families` refuses two seats of one vendor. A review gate has one name and one model (`gate_model` in `scripts/lib/gate_lane_contract.py`), and `NEVER_REVIEWS_ITSELF_VENDORS` in `scripts/lib/review_vendor.py` passes OpenAI over for every build of its own.

## Decision

**1. One engine, more faces.** `vnx setup` is the engine: a fixed row of steps that can stop and go on. A skill, a screen and the terminal call it and hold no logic, because three copies of a step would drift. The engine lives in the package, `bin/vnx setup` calls the same engine, and `scripts/vnx_setup.py` goes.

| Step of `scripts/vnx_setup.py` | In the new engine |
|---|---|
| `prereq-check` (`vnx_install.py --check`) | taken over, as the checks of stage `installed` |
| `init` (`scripts/vnx_init.py`) | taken over, through the init of the pip command. The bootstraps for skills, terminals and hooks become a step of their own and keep their functions |
| `mode` (`--starter`, `--operator`) | dropped. It asks a new user about tmux. Without `mode.json` no command is gated. `vnx init --operator` stays in `bin/vnx` |
| `doctor` | taken over, as the four stages of decision 3 |
| `register` | taken over, as a step that is visible when it fails |
| next steps, shell helper | dropped. Setup ends with one command |
| `--json` | stays. `--skip-doctor` and `--skip-register` go, because a skipped step looked like a finished one |

The row is: `platform`, `prerequisites`, `init`, `bootstraps`, `contract`, `providers`, `vendors`, `approval_box`, `register`, `stages`, `project_start`, `source`, `bundle`, `gate`, `approval`, `publish`, `orchestrator`.

**2. The project contract.** `.vnx/project.yml` says what a project needs before its first dispatch, because nothing says it today. `vnx init` writes it once and never overwrites it, also not with `--force`. `vnx doctor` checks it.

| Key | Type | Allowed | Required |
|---|---|---|---|
| `schema` | text | `vnx-project/1` | yes |
| `goal` | text | 1 to 500 characters | yes |
| `done_when` | list of text | 1 to 10 lines of 1 to 300 characters, each a thing one can check | yes |
| `kind` | text | `code`, `business` | yes |
| `test_command` | text or `null` | 1 to 500 characters; `null` only with `business` | yes |
| `ends_in` | text | with `code`: `pull_request`, `local_merge`; with `business`: `document`, `approval_box` | yes |
| `shown` | mapping of text | `vendors`, `single_vendor`, `governance_profile` | no |

- It is a file of the user. VNX shows configuration under `shown` and never reads a permission or a vendor from it. When `shown` differs from the configuration, the configuration wins and doctor names the difference.
- `test_command` is text for a brief. The door never runs it: the command of the merge-result run stays the approved key `VNX_MERGE_RESULT_COMMAND` (filled in here).
- An unknown key, a double key or another type is refused. Without answers `vnx init` writes empty values, and those are refused too, so an unfinished contract never reads as a finished one.

**3. Four stages, no single green.** A user can plan long before a dispatch is possible, and one green light would hide which of the two holds. Each stage needs the one before it.

| Stage | Checks that exist | Checks that are missing | What the user reads when it fails |
|---|---|---|---|
| `installed` | `tool:python3`, `tool:git`, `install:mode`, `install:dual` | the platform; on Windows only WSL2 | "VNX is not complete on this computer." and the one command that repairs it |
| `project-ready` | `dir:.vnx`, `dir:data-root`, `state:location`, `schema:*`, `skills:coverage`, `hooks:path-resolution` | the contract; the folder of the T0 (decision 12) | "This project has no goal yet." or the name of the field that is wrong |
| `plan-ready` | `tool:worker-cli`, `claude:login` | a probe that answered for each plan-gate seat; `vendors` readable; the approval box ready | "No model can read your plan yet." with the vendor and the cause |
| `dispatch-ready` | `project:git`, `worktrees:roots` | `origin` on GitHub; `gh` logged in; the CI workflow that the merge door asks for; a probe for the builder and for each review seat | "Planning works. Building does not yet." with the cause |

- A `FAIL` always holds a stage back. `project:git` and `tool:worker-cli` only warn today; for a stage that warning holds back too. A login that ends soon does not. A check that could not measure warns today as well; `readiness.measure` tells the two apart and gives `unknown`, and `unknown` is not reached.
- Every other check stays in doctor under "for a maintainer" and never holds a stage back: `tool:jq`, `tool:shellcheck`, launchd, dream, beacons, drift, embedded paths.
- **A route that is not built is not offered,** and doctor says why. Today that is: work without GitHub (ADR-124), one vendor other than Claude (the door refuses codex as a builder, ADR-100), and building on in one go.

**4. The step ledger.** One append-only NDJSON file per project, `setup_steps.ndjson` in its state folder. A line is on disk before the step acts (ADR-005), so a crash is visible.

| State | Meaning | What the next run does |
|---|---|---|
| `stored` | written before the step acts | when no run holds the lock, it reads as `unknown` |
| `done` | measured after the step | nothing, as long as the input is the same and the step still measures as done |
| `failed` | it certainly did not happen | runs it again, once |
| `unknown` | nobody knows | measures first, and acts only when the measurement says that it did not happen |

After the second failure, or an `unknown` that stays unknown, the step waits for a person. `platform`, `prerequisites`, `init` and `stages` have no line: the state folder exists only after `init`, and `stages` only measures, so each run measures them again (filled in here). A line that cannot be read stops every step.

**5. One run at a time, and a list of what stands still.** Two faces can start the same setup. One OS lock (`flock`) per project on `setup.lock` ends with the process, so nothing goes stale. The file also names the face and the start time; that text counts only while the lock is held. A second run says which face holds it and since when, and stops.

`vnx setup status` shows each step that is not `done`: the cause in plain words, since when, and the one command that goes on. `vnx doctor` and the start text of the T0 (`scripts/build_t0_state.py`) show the same list from the same function. The owner is the operator of the project.

**6. The intake publishes exactly what was read and approved.** The first form gated one file and published another.

- **Before any model.** A source is a requirements document, notes, a roadmap file, an existing repository or the answers of an interview. It first passes `secret_patterns.find`, `publication_names.refusal` and `content_class.work_refusal` (all in `scripts/lib/`), and a size limit per destination. A hit stops the intake with the place and the name of the pattern, never the value.
- **One bundle.** `intake/<digest>/` in the state folder holds `plan.md`, `tracks.json` and `manifest.json`. Each track has `track_id`, `title`, `goal`, `plan_scope`, `plan_question`, `horizon`, `priority`, `depends_on` and one first deliverable with `title`, `task_class`, `output_kind` and `dispatch_paths`. The bundle is input; the tracks DB stays the only source of the plan (ADR-047).
- **The canonical form.** One JSON object with exactly `schema`, `project_id`, `read_digest`, `sources`, `plan` and `tracks`. Keys are sorted, separators are `,` and `:`, UTF-8 without ASCII escaping, no newline at the end. Every text is NFC with `\n` as line end. `tracks` keeps its order, because that is the order on the horizon; `sources`, `depends_on` and `dispatch_paths` are sorted without doubles. A number, a double key or an unknown field is refused. The digest is the sha256 of those bytes. It stands beside them in the manifest and is not part of them.
- **What the gate reads.** One text, rendered by code from every field of the canonical form except `read_digest`. The round record holds its sha256, as today. The text names no digest: otherwise a plan with a BLOCK would get a new reading by changing `read_digest` alone. `publish` renders the text again and compares.
- **The track of the gate.** `vnx setup` creates one track, `project-start`, with scope `architecture` and the goal "the project plan is approved and published". The gate runs on it with `--doc`. A second mode of the gate would be a second truth about what a pass is.
- **After REVISE** the gate is clear, as today. The corrected bundle has a new digest, and `read_digest` names the one that was read. The approval shows the findings and the difference. A track or deliverable that was not in the version that was read needs a new reading. **After BLOCK** a new reading is always needed. `read_digest` points at a bundle that was read itself, never at a chain.
- **The approval** is a proposal in the approval box, `plan.publish`, over content that names the digest, the sha256 of the gate text, the findings and the difference. The box already ties an approval to exact bytes. `publish` reads the approval and does not claim it (filled in here): a claim asks for a probe of a bound account, which a code project does not have, and creating twice does nothing. The mode `shadow` of `VNX_BUSINESS` is therefore enough, and it opens no action to the outside.
- **The step `approval_box`** asks the operator for that mode and a content folder. The box refuses without a boundary file, so the step offers to write an empty one. It never changes a file that exists.

**Publication** is a new command, `vnx horizon publish <bundle>`, that only creates. `vnx horizon sync --apply` is not used, for the two faults in the context.

1. It recomputes the digest and compares it with the folder, the round and the approval. When the finished set of this digest is already there, it changes nothing and says so. That answer needs no approval that is still valid.
2. It refuses before the first write when one of them differs, or when a track id exists with another goal. A track with the same goal stays as it is.
3. It writes one line `plan_publish_intended` to `track_events.ndjson`, with the digest and every id.
4. It writes all tracks, then all dependencies, then the `proposed` deliverables in one `BEGIN IMMEDIATE`. The check of step 2 runs again inside it. After the commit it writes the events of the rows and `plan_published`. A next run adds a line that a crash left out.

An `architecture` track is still born with its own plan blocker, in the same transaction: the reading of the bundle saw one paragraph about it, not its plan (filled in here). A deliverable gets the id `dlv-` plus the first 12 hex of the sha256 over the canonical list `[digest, project_id, track_id]`, so a second run finds the same row.

These functions open their own connection today and cannot be called inside that transaction: `create_track`, `add_dependency` and `get_track` in `scripts/lib/tracks.py`; `cmd_deliverable_add` in `scripts/planning_cli.py`; `seed_plan_blocker` in `scripts/lib/plan_scope.py`. O7 takes the insert out of each into a function that gets the connection, and the old one calls it. `depend` in `scripts/lib/deliverable_dependencies.py` and `_append_coordination_event` already take one.

**7. `vendors` is `multi` or `single`, and lives in one place.** `VNX_VENDORS` in `scripts/lib/config_registry.py`: enum, scope project, approval required, default `multi`. `VNX_SINGLE_VENDOR` names the vendor: enum, the same scope and approval, `anthropic` or `openai`, empty by default. Both are read with `config_store_db.read_approved`, so an environment variable never changes a vendor. No row is `multi`. A row that cannot be read, or `single` without a vendor, refuses.

Under `single` every seat comes from that vendor, and no other vendor is ever started. The vendor is the maker of the model, as `review_vendor.py` says, not the program that carries the call. A missing or unreadable result is `no-verdict` and never a pass. `provider_switch.decide` cannot be the guard: it always allows Claude and Codex. A guard of its own therefore stands at every start, the Claude ones included.

| Where a vendor is named today | Under `single` | Build |
|---|---|---|
| `configs/plan_gate_panel.yaml` (`default_seat`, `escalation_seat`, `seats`) and the roster in `plan_gate_panel.py` | seats from the policy. The two refusals of a shared vendor stay for `multi` | O3 |
| Builders: `routing.tier_map` in `scripts/lib/providers/wave7_models.yaml`, `routing_policy.yaml` beside it, `worker_registry.py`, the fallback `sonnet` in `dispatch_cli.py`, `vnx_cli/commands/dispatch_agent.py` | another vendor is refused at the start | O3 |
| Beside the work: `VNX_SCOUT_PROVIDER`, `VNX_TAGGER_PROVIDER`, `VNX_DREAM_PROVIDER`, `VNX_RECEIPT_CLASSIFIER_PROVIDER`, `VNX_ANALYZER_LLM`, `deliberation_panel.py` | not started; the job says that it was left out | O3 |
| `VNX_DEFAULT_REVIEW_STACK`, `VNX_REVIEW_GATE_TAKEOVER_CHAIN`, `PROFILE_TABLE` in `gate_profile.py`, the default chain in `gate_request_handler.py` | the gates of the one vendor. The profile keeps the number of seats and the round cap | O4 |
| `GATE_LANE_ROWS` in `gate_lane_rows.py`, `Gate` in `dispatch_spec.py` | a second gate per vendor, because one gate name is one model | O4 |
| `NEVER_REVIEWS_ITSELF_VENDORS` in `review_vendor.py` | holds for `multi`; under `single` only the rule about the same model holds | O4 |
| `_GATE_BASELINE` in `smart_router.py`; `codex_gate_required` and `deepseek_gate_required` in `.vnx/governance_enforcement.yaml` with `governance_enforcer.py`; `enforce_codex_gate` in `scripts/codex_final_gate.py` | each asks for the seat, not for a name | O4 |
| `review_cap_tiebreaker` in `configs/plan_gate_panel.yaml` | the vendor's other model; with one model that model, under the key of decision 8 | O4 |

**8. What a second reading is under `single`, and its bar.** One vendor has the same blind spots twice, so the second reading must differ in what it can, and a measurement must say whether that is enough.

- **Two models or more:** the other model, in a fresh context. A model that did not build is taken first. When only the model that built is left, the next rule holds (filled in here).
- **One model:** the same model in a fresh context, only when the approved key `VNX_REVIEW_SAME_MODEL_GATES` names that gate. Without the key there is no second reading, and the seat stays open. The key names review gates only, so for the plan-gate the first gate of the vendor counts (filled in here).
- **One model, and a security path, a schema change or the plan-gate:** both readings go to the operator in the approval box, as `reading.accept`. The proposal names the exact head or the sha256 of the plan text. The second reading never passes by itself.
- Each record and receipt says `single_vendor`, the vendor, and `other_model` or `same_model`.
- **The bar.** On the set of ADR-103 the single-vendor stack catches at least as many known faults as seat 2 of today (`deepseek_gate` on `deepseek-v4-pro`) on the same cases. The set has 15 cases, nine of them with a fault. Only faults that a person confirmed count, as ADR-103 says. Less than 80% of the cases completed is no result. Only repeat 1 of each seat counts, so that a seat with more repeats gets no more chances (filled in here). A seat 2 that caught nothing is no bar, and the comparison then has no result (filled in here).
- **Below the bar, or without a result,** `single` works for ordinary paths, every merge on a security path asks the operator, and `vnx setup` says so before the user chooses. The Claude reviewer failed an earlier calibration; that is the reason for the bar.
- **No run changes a rule.** A person writes the numbers into `configs/single_vendor_bar.json` through a pull request, so decision 7 of ADR-103 holds. A vendor without an entry, or with the digest of another set, is below the bar. An entry holds for its `models` only: a measurement of one model says nothing about another (filled in here).

**9. Providers.** `VNX_PROVIDER_ACCESS` (JSON text, scope project, approval required) says per vendor `subscription` through the login of its CLI, `own_key`, or `not_used`. With `own_key` it holds the name of the secret and never a value, because configuration is copied and shown. For Claude an own key also goes through the CLI (ADR-003). A probe is one real, minimal call per model over the lane that the work takes. A list of models proves nothing: such a list has answered while the call after it was refused for lack of credit. The probe records which models answered, because decision 8 depends on it. A probe older than 168 hours counts as not measured (filled in here).

**10. Every output path guards its own secrets,** in the first pull request that writes it and with a made-up secret in its test, on the error path too. A check that comes later leaves a time in which a secret is already on disk.

| Path | Check | Build |
|---|---|---|
| probe errors | a fixed code; the text of the provider is masked and never stored whole | O6 |
| the project contract, doctor | the contract is refused on a hit; doctor prints names of fields, not values | O5 |
| the step ledger, `vnx setup status` | codes, hashes and ids only; no free text | O5a |
| the setup log and the terminal | each value goes through `secret_patterns.mask`, apart | O8 |
| the prompt of the intake | the scan of decision 6, before the call | O7 |
| the bundle | the scan again over the answer of the model, before the folder exists | O7 |
| the gate text | the scan over the rendered text, before the gate | O7 |
| the approval text | the box refuses a secret and an approval over a masked place (ADR-118) | O7 |
| the pages and the address of a screen | the name of a secret, never its value; loopback only; a token that works once and stands in no log | the build of the screen |
| the result of a business project | the box for an action; the scan for a document, before it is written | the build of the business kind |

**11. How a builder gets a package.** A builder has no network by design (ADR-100). The door fetches before the builder starts, because it already has the network and the builder stays closed.

- The door reads a lock file with hashes from the base commit, never from the work of the builder. It fetches into a folder per project, named after the digest of that lock file. The folder is outside every write root of the builder. It cannot be in the data folder, which a builder may not read.
- The door checks each hash and runs no code of a package. A package that must be built during the fetch is refused (filled in here). The builder reads the folder and installs offline.
- Without a fetch the reason is fixed: `package_fetch_off`, `lock_missing`, `lock_form_unknown`, `lock_without_hashes`, `package_hash_differs`, `package_needs_build` or `package_fetch_failed`.
- A new package is a change of the lock file and goes through review. The fetch is off until the project turns it on. This is a build of its own after this ADR.

**12. The T0 has its own folder.** The orchestrator starts from `.claude/terminals/T0/`, and a user starts an agent in the project folder and gets an ordinary one. Setup does not make the project folder an orchestrator, because every other agent there would then get that role too. The step `orchestrator` checks the folder and its `CLAUDE.md`, and setup ends with this text, with the real path and the CLI of the chosen vendor:

> Your orchestrator has its own folder. Start it there: `cd <project>/.claude/terminals/T0 && claude`. It knows your plan and starts the builders. An agent that you start in the project folder is an ordinary agent: it does not know the plan and starts no builders.

The root `CLAUDE.md` that `vnx init` writes for a new project says the same, with the path from the project folder, because that file is committed. In a file that exists setup changes nothing and shows the lines.

## Build contract

Everything in the tables below is new, unless the row says "exists". Tests stand in `tests/` and use `tmp_path`. Each branch that lets something through has a case with the evidence missing, `None`, malformed and unknown, and stays closed. No build adds a table: the ledgers are files, and the rows go into `tracks`, `track_dependencies`, `track_open_items` and `dispatches`, which have `project_id` in their keys (ADR-007).

| Build | Modules it owns | After |
|---|---|---|
| O3. Plan-gate under `single` | `scripts/lib/vendor_policy.py`, `second_reading.py`; the two keys; the guard at every start; the action `reading.accept` with content `second-reading/1` in `action_classes.json` and `action_content.py` (exist) | O2 |
| O4. Reviews under `single` | `scripts/lib/single_vendor_bar.py`; `configs/single_vendor_bar.json`; the gates `claude_second_gate` and `codex_second_gate`; the seats of the comparison in `scripts/review_calibration_run.py` (exists, knows only `deepseek-flash` and stubs) | O3 |
| O5. Contract and stages | `scripts/lib/project_contract.py`, `readiness.py`; `init_cmd.py`, `doctor.py` (exist) | O2 |
| O5a. Ledger, lock, status | `scripts/lib/setup_steps.py`; `vnx setup status`; its lines in doctor and in `build_t0_state.py` | O2 |
| O6. Providers | `scripts/lib/provider_access.py`; the key `VNX_PROVIDER_ACCESS` | O2 |
| O7. Publication, then intake | `scripts/lib/plan_bundle.py`, `plan_publish.py`, `deliverable_rows.py`; then `intake.py`, `intake_steps.py`; the key `VNX_INTAKE_LIMITS`; the action `plan.publish` with content `plan-approval/1` | O3, O5, O5a |
| O8. The engine | `scripts/lib/setup_engine.py`; `vnx_cli/commands/setup_cmd.py`; `setup` in `bin/vnx` (exists); `scripts/vnx_setup.py` goes | O5, O5a, O6 |

O7 and O8 meet in `Step` and `StepContext` of O5a and in the name `intake_steps.STEPS`, and in nothing else. O5 reads the two vendor keys and the probe ledger by the fields below, so it does not wait for O3 or O6.

### Functions

`now` is an aware UTC `datetime`, `clock` a function that gives one. `state_dir` and `project_dir` are `Path`. A refusal is `SetupRefused(code: str, field: str | None)`, from `setup_steps.py`; O3, O4, O5 and O6 raise the same shape as `VendorRefused`, `ContractRefused` and `ProviderRefused` in their own module.

```python
vendor_policy.read(project_id: str, state_dir) -> VendorPolicy                       # O3: mode, vendor (None with multi)
vendor_policy.require_vendor(identifier: str, *, project_id: str, state_dir) -> None # O3: the guard
vendor_policy.models_reached(vendor: str, *, project_id: str, state_dir, now) -> tuple[str, ...]           # O3
vendor_policy.seats(policy, models: Sequence[str], *, builder_model: str | None) -> Seats                  # O3: first, second (None), second_is
second_reading.offer(project_id: str, *, subject: Subject, readings: Sequence[Reading], state_dir, now) -> str     # O3: proposal id
second_reading.accepted(project_id: str, *, subject: Subject, readings: Sequence[Reading], state_dir, now) -> bool # O3
single_vendor_bar.read(vendor: str, *, set_digest: str, config: Path) -> Bar          # O4: met, reason, models
single_vendor_bar.compare(state_dir, root: Path, month: str, *, stack: Sequence[str], seat2: str) -> Comparison    # O4
project_contract.read(project_dir) -> Contract                                       # O5: the keys of decision 2
project_contract.write_new(project_dir, values: Mapping[str, object]) -> bool        # O5: False when the file exists
readiness.measure(project_dir, data_root: Path, *, now) -> tuple[Stage, ...]          # O5: name, state, missing
readiness.routes(project_dir, data_root: Path) -> tuple[Route, ...]                  # O5: name, offered, reason
setup_steps.held(state_dir, project_id: str, *, face: str, clock) -> ContextManager[Run]                   # O5a
setup_steps.Run.do(step: Step, ctx: StepContext) -> StepRow                          # O5a: the rules of decision 4
setup_steps.open_steps(state_dir, project_id: str, *, now) -> tuple[OpenStep, ...]    # O5a: step, state, reason, since, command
provider_access.configured(project_id: str, state_dir) -> Mapping[str, Access]        # O6: access, secret_name
provider_access.probe(vendor: str, model: str, *, project_id: str, state_dir, now) -> Probe                # O6: result, reason
plan_bundle.digest(bundle: Bundle) -> str                                            # O7: over canonical(bundle) -> bytes
plan_bundle.load(folder: Path, project_id: str) -> Bundle                            # O7: recomputes the digest
plan_bundle.gate_text(bundle: Bundle) -> str                                         # O7
plan_bundle.difference(read: Bundle, corrected: Bundle) -> str                       # O7
plan_publish.publish(folder: Path, *, project_id: str, state_dir, repo_root: Path, now) -> Published       # O7: digest, tracks, deliverables, repeated
tracks.insert_track(conn, *, event_sink: list, **fields) -> None                     # O7: also insert_dependency; plan_scope.insert_plan_blocker
deliverable_rows.insert_proposed(conn, *, dispatch_id: str, project_id: str, track_id: str, metadata: Mapping, now) -> None  # O7
intake.prepare(sources: Sequence[Path], *, project_id: str, project_dir, state_dir, provider: str) -> Prepared             # O7: scan and limits
intake.build(prepared: Prepared, answers: Mapping[str, str], *, state_dir, read_digest: str | None) -> Path                # O7: the bundle folder
intake_steps.STEPS: tuple[Step, ...]    # O7: project_start, source, bundle, gate, approval, publish
setup_engine.run(project_dir, *, face: str, answers: Mapping[str, str], retry: str | None, clock, say=print) -> SetupResult # O8: stages, open_steps, command
setup_engine.questions(project_dir, answers: Mapping[str, str]) -> tuple[Question, ...]                     # O8: name, step, text, choices
```

`Step` has `id`, `act(ctx) -> StepResult` and `measure(ctx) -> StepResult`. `StepResult` has `state` (`done`, `failed` or `unknown`), `reason` and `result_ref`. `StepContext` has `project_dir`, `project_id`, `state_dir`, `face`, `answers` and `clock`. `Subject` has `kind` (`plan` or `head`) and `sha`; `Reading` has `model`, `verdict`, `report_sha256` and `findings`.

### Files and keys

| File or key | Fields |
|---|---|
| `setup_steps.ndjson`, `setup_step/1` | `schema`, `seq`, `ts`, `project_id`, `run_id`, `step`, `state`, `attempt` (1 or 2; back to 1 after `vnx setup --retry <step>`), `face` (`terminal`, `skill`, `screen`), `reason` (a code or `null`), `input_sha256`, `result_ref` (an id or `null`) |
| `setup.lock` | `run_id`, `face`, `since`, `pid` |
| `provider_probes.ndjson`, `provider_probe/1` | `schema`, `ts`, `project_id`, `vendor`, `access`, `secret_name` (the name, or `null`), `lane`, `model`, `result` (`answered`, `refused`, `unreadable`), `reason` |
| `manifest.json`, `plan-bundle/1` | `schema`, `project_id`, `read_digest` (or `null`), `sources` (each `name`, `sha256`), `digest`, `gate_text_sha256` |
| `plan-approval/1` | `content_schema`, `bundle_digest`, `gate_text_sha256`, `read_digest`, `plan_text`, `findings`, `difference`, `single_vendor` |
| `second-reading/1` | `content_schema`, `subject_kind`, `subject_sha`, `vendor`, `first`, `second` (each reading as one text) |
| `configs/single_vendor_bar.json` | per vendor `set_digest`, `cases`, `stack_caught`, `seat2_caught`, `models`, `decision` |
| `VNX_INTAKE_LIMITS` | JSON: the largest number of characters for `prompt`, `bundle`, `gate_text` and `approval`; approval required; a value that cannot be read refuses |

### Codes

| Build | Codes |
|---|---|
| O3 | `vendors_unreadable`, `vendor_unnamed`, `vendor_unknown`, `vendor_not_configured`, `models_unmeasured`, `same_model_not_allowed`, `reading_not_accepted` |
| O4 | `bar_missing`, `bar_unreadable`, `bar_other_set`, `bar_not_met`, `operator_reading_needed` |
| O5 | `contract_missing`, `contract_unreadable`, `contract_unknown_key`, `contract_key_missing`, `contract_bad_value`, `contract_holds_secret`; `t0_folder_missing`, `origin_missing`, `gh_not_logged_in`, `ci_workflow_missing`, `seat_unmeasured`, `builder_unmeasured`; for a route `not_built` |
| O5a | `run_active`, `ledger_unreadable`, `ledger_newer`, `write_failed`, `run_ended`, `needs_person`, `step_unknown` |
| O6 | `access_unreadable`, `secret_name_invalid`, `secret_absent`, `cli_missing`, `login_missing`, `credit_empty`, `model_not_reached`, `answer_unreadable`, `probe_timeout`, `probe_stale` |
| O7 | `source_unreadable`, `source_holds_secret`, `source_name_refused`, `source_class_refused`, `source_too_large`, `answer_invalid`; `bundle_unreadable`, `bundle_invalid`, `project_differs`, `digest_differs`, `round_missing`, `round_blocked`, `round_incomplete`, `new_reading_needed`, `approval_missing`, `approval_not_given`, `approval_differs`, `track_goal_differs`, `deliverable_differs`, `dependency_unknown`, `dependency_cycle`, `store_unreadable`, `store_locked` |
| O8 | `platform_not_supported`, `prerequisite_missing`, `init_failed`, `answer_missing`, `box_not_ready`, `boundary_missing`, `route_not_offered`; as the `reason` of a step `skills_failed`, `terminals_failed`, `hooks_failed` and `tri_files_failed` |

`vnx setup` ends with 0 when every step is `done`, 1 on a failure, 2 on a wrong argument, 3 when it waits for a person, and 4 when another run holds the lock. `vnx horizon publish` ends with 0, also for a set that was already there, and 2 on a refusal.

## Consequences

- A user with one subscription can plan and build. It costs more steps by hand on a security path until the bar is met.
- The two new actions of the approval box need a decision id of the operator in their rows: the guard on `action_classes.json` is red without one (ADR-118).
- `publish` does not claim, so a used approval lapses and shows as open once more until the proposal expires.
- The calibration needs new seats, a paid run and a person who confirms findings. O4 can be ready before its bar is.
- ADR-003, ADR-030, ADR-047 and ADR-103 do not change. In a project with `multi` nothing changes at all.
- **The way back:** `VNX_VENDORS` to `multi`; the open steps stay in the ledger. A published plan has no undo, which is why `plan.publish` is of the class `outward`.

## Alternatives

- **A separate store for the intake:** a second truth beside the tracks DB, with a migration and a key of its own. A folder with one digest gives the same guarantee.
- **A second mode of the plan-gate, without a track:** every reader of a round would have to know both. One small track costs nothing.
- **`vendors` in the project file:** a builder can write a file in the repository, and could then choose who judges its work.
- **One green light for ready:** it would be red for a user who can already plan, or green for one who cannot yet build.
- **`vnx horizon sync --apply` with a check in front:** it would still overwrite, and commit per track.
- **A builder with a network list for packages:** each listed host is also a way out for data.
