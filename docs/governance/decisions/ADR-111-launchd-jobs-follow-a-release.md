# ADR-111 - A launchd job follows a release without a reload

**Status:** Proposed 2026-12-22 (track `launchd-zonder-herlaad`, L0, dispatch `dlv-c074102161e8`). Accepted when this ADR merges. Implemented by L1 to L8. The operator approved the design (plan version 3, OI-2976).
**Date:** 2026-12-22
**Supersedes:** three parts of ADR-051, named in decision 11.
**Cross-refs:** OI-2976 (this design), OI-2975 (the interpreter of a job), OI-1663 (`PATH` order). ADR-007 does not apply: no database table.

Line references and statements about current code are to `origin/main` at `c503912f4`. The plan was measured on 17 November on `9a398d84`.

## Context

ADR-051 made every pinned job resolve its engine at start. The plist still names the launcher by a version path: `reload_plist.sh` and `vnx init` replace `${VNX_HOME}` with the tree they run from (`scripts/launchd/reload_plist.sh:122`, `vnx_cli/commands/init_cmd.py:787`). A new launcher or a new engine for an unpinned job therefore needs one reload per job per release. Measured on 17 November at 22:35Z: 14 of 49 `com.vnx.*` plists carried a version path, one of them still `v1.7.1`.

A project without a pin starts on the declared home without a word (`scripts/lib/pinned_engine.py:116-117`), so a lost `.vnx-version` is silent.

## Decision

Every launchd job starts through one frozen stub outside the release trees, and the stub reads at each start which release supplies the launcher.

### 1. Build without activating

Until the migration (L6b), no release changes an existing plist or what an existing job does. A plist that calls the version launcher gets the same tree and the same interpreter in every release in between as on `9a398d84`. The one deliberate exception is L2: a `*.sh` job then gets `VNX_PYTHON`, and its scripts use the interpreter `vnx_python.sh` picks instead of the one on `PATH`. For a `*.py` job the choice does not change.

### 2. The stub contract (frozen)

`~/.vnx-system/bin/vnx_pinned_launcher.sh` is a bash stub of at most 60 lines, called as `<project_id> <relative-script> [args...]`. This contract does not change:

1. **Tree.** It reads `~/.vnx-system/bin/launcher-tree`: one line with the name of a release under `~/.vnx-system/versions/`.
2. **Canary.** It reads `~/.vnx-system/bin/launcher-canary` when that file exists. When the file is valid and names the stub's own pair `<project_id> <relative-script>`, it picks the candidate tree.
3. **Refusal.** It exits 78 with one stderr line when `launcher-tree` is missing, empty or has more than one line, when a tree name holds `..` or `/`, and when a tree leaves `versions/` through a symlink. For an invalid candidate tree in a valid canary file it refuses the canary pair only.
4. **Start.** It does `exec` on `<tree>/scripts/launchd/vnx_pinned_launcher.sh "$@"` with `VNX_STORE=~/.vnx-system` and `VNX_VIA_STUB=1`. For the canary pair it also passes `VNX_CANARY_STAGING_ID`, `VNX_CANARY_TREE` and `VNX_CANARY_HASH`.
5. **Explain.** With `VNX_LAUNCHER_EXPLAIN=1` it does the same up to and including the choice. The launcher then prints what it would start (tree, engine, interpreter, or the refusal) and does not start the script.

**The canary file.** `launcher-canary` is plain text: per line one key, `=` and its value, with no spaces around the `=`. Bash reads it without Python and without `source` or `eval`.

| Key | Value |
|---|---|
| `staging_id` | random, new for each staging |
| `tree` | release name of the candidate |
| `hash` | launcher hash of the candidate (decision 3) |
| `staged_at` | time of staging |
| `project_id`, `script` | the canary pair |
| `kind` | `release` or `migration` |

A missing, unknown or repeated key makes the file malformed, and so does an empty value or another `kind`. **A malformed file never stops a job:** every job runs on `launcher-tree`, with one stderr line that says the canary was ignored. That run is no evidence, so `promote` keeps refusing.

**The declared home.** Under the stub the `VNX_HOME` of the plist does not count. The declared home is the tree of the launcher itself, and pins resolve under `$VNX_STORE/versions`.

**The variables between stub and launcher.** The stub sets `VNX_STORE`, `VNX_VIA_STUB` and the three canary values itself and ignores inherited values; only `VNX_LAUNCHER_EXPLAIN` is taken from the environment. The launcher clears all eight, these six and `VNX_ENGINE_MODE` and `VNX_ENGINE_PATH`, before the job script starts, so a job that starts another launcher does not inherit them.

**Installing and changing it.** `install-central.sh` writes the stub only when it does not exist. A stub with other bytes makes it refuse and name the procedure: a changed stub gets a new file name (`vnx_pinned_launcher-2.sh`) and reaches the jobs through a migration round in the canary order of decision 9. A stub change also reaches one job first.

### 3. The launcher life cycle

**The hash.** A sha256 says whether a release changes the launcher. It covers the launcher, `vnx_python.sh`, `pinned_engine.py`, every module `pinned_engine.py` imports inside the repo (transitively), and every other tree input of a start. Today that last group is the `requires-python` line of the tree's `pyproject.toml` and whether `<tree>/.venv/bin/python` exists (`scripts/launchd/vnx_python.sh:10-13`). The list follows from the imports and from what `vnx_python.sh` reads; a test fails when an import or a read file falls outside it. A list that cannot be established (an import that cannot be parsed, a missing file) counts as a different hash: the change goes through the canary, never silently to `launcher-tree`.

| State or action | What happens | Owner |
|---|---|---|
| first install, no `launcher-tree` | `install-central.sh` writes `launcher-tree` to the installed release. No job uses the stub yet; L6b refuses to migrate while the file is missing. | operating |
| new release, same hash, no canary | `launcher-tree` points at the new release. The launcher behaves the same. | operating |
| new release, other hash | `launcher-canary` is written. `launcher-tree` stays. | operating |
| new release while a canary runs | `install-central.sh` touches neither file and says so. Only `--replace-canary` replaces the candidate, with a history line. | operating |
| promote | `vnx launcher promote`, only with evidence (decision 4). `launcher-tree` becomes the candidate, `launcher-canary` goes, a history line. | operating |
| cancel | `vnx launcher cancel`: `launcher-canary` goes, a history line. | operating |
| roll back after a promotion | `vnx launcher rollback`: `launcher-tree` becomes the previous tree from the history, a history line. No evidence needed: that tree has run. | operating |
| keep | no cleanup removes a tree named in `launcher-tree`, `launcher-canary` or the last three history lines. Three is fixed: enough to roll back twice. | code |

The history is `launcher-history.ndjson`. Every write to these files is atomic and runs under one lock, `~/.vnx-system/bin/.launcher.lock`. A cleanup of `versions/` exists: `_prune_old_versions` (`vnx_cli/commands/update.py:1159`). L4b1 puts the keep check there.

**The canary job** is `cleanup-reviewed-worktrees.vnx-dev`: daily at 04:00 local time, bound to a project, touches no ledger. A launcher change can therefore be promoted only after a night. That is intended.

### 4. The evidence of the canary

When the stub picks the tree of `launcher-canary`, the launcher does not `exec`. It starts the script as a child, waits, and writes one line to `~/.vnx-system/state/launcher-canary-runs.ndjson`: `staging_id`, tree, hash, pair, `started_at`, `ended_at` and the exit code, all as chosen for this run. It then exits with the child's exit code. Every other job keeps `exec`.

`vnx launcher promote` promotes only on a line whose `staging_id`, tree, hash and pair equal the current `launcher-canary`, whose `started_at` is after `staged_at`, and whose exit code is 0. A run from before the staging, on another tree, from a replaced or cancelled staging, or through the old plist does not count. A missing or unreadable ledger is a refusal with the reason.

### 5. No silent fallback: `--require-pin`

`pinned_engine.py --require-pin` for a project without `.vnx-version`:

- `VNX_ENGINE_MODE=declared` with `VNX_ENGINE_PATH=<absolute path>`: that path, when it is a directory that holds the requested script. Otherwise exit 78.
- Anything else: exit 78 with one line that names the project and the missing pin.

The vnx-dev jobs get `declared` with the vnx-dev checkout: the source repo carries no pin. The fleet jobs without a project get `declared` with `~/.vnx-system/current`. Both stand in the plist, with the home directory written out, and preflight shows them.

**Activation is only through the stub.** L1 delivers the flag and no caller passes it. The launcher passes it only when `VNX_VIA_STUB=1` (L4a), so a plist that calls the version launcher directly keeps the old behaviour. A job becomes a stub job in the same plist write that gives it a pin or `declared`: in the migration (L6b) or in a render by `reload_plist.sh` (L8a) or `vnx init` (L8c), each after the readiness test. A render for a project with neither refuses at install, not at the start of the job. The refusal can therefore never fire for a job that was not yet given one. A migrated project that later loses its `.vnx-version` does refuse.

### 6. The VNX Python in every job

The launcher sets `VNX_PYTHON` with `vnx_python.sh "$ENGINE_ROOT"` for every job, `*.sh` included, and exports it. A failed choice is exit 78. Today only a `*.py` job gets that interpreter (`scripts/launchd/vnx_pinned_launcher.sh:90-96`). Every `.sh` a plist starts calls `"${VNX_PYTHON:-python3}"`, and an inherited value wins. A test reads all templates, follows every started `.sh` and fails on a bare `python3` call. `PATH` stays as it is (OI-1663).

Bare `python3` lines outside comments today: `receipt_processor.sh` 13, `generate_valid_dashboard.sh` 4. `receipt_processor_supervisor.sh` has none but starts `receipt_processor.sh`, so the variable must pass through it. `conversation_analyzer_nightly.sh` uses `VNX_PYTHON` but assigns it itself and overwrites an inherited value (lines 45-51); its one bare `python3` is the last fallback there.

### 7. From merge to start

1. **The merge on `.vnx-version` is the control point.** The gate approves the pin there, and for this series the operator does.
2. **The pin becomes active when the registered checkout of the project has that commit** (`scripts/lib/launchd_project_root.py`). For vnx-dev that is the operator's `ff_main_safe.sh`, for another project the fast-forward by its own T0 after the merge.
3. **The next start of each job of that project reads the new pin.** A run in progress ends on its old tree (ADR-051 §2, still valid).

A `declared` job of vnx-dev follows its checkout at every fast-forward. A fleet job on `~/.vnx-system/current` follows whatever moves `current`, such as `vnx release publish --set-current`. The gate rule of L8b names steps 1 and 2 separately, so that approval and activation do not read as one event.

### 8. Installing a job

**Two render paths write plists, and both go to the stub:** `reload_plist.sh` (L8a) and `_install_launchd_agent` in `vnx_cli/commands/init_cmd.py` (L8c), which `vnx init` and `vnx daily-metrics install` share. Otherwise a reinstall would write a version path again. Both follow three rules:

1. **Readiness test before every plist replacement.** The stub stands in its place with the bytes of the contract, `launcher-tree` is valid, and the installed release knows `vnx launcher` (L4d). When one fails, the writer writes the old plist with a version path and says why. No job reaches the stub before the whole life cycle exists.
2. **A pin or `declared`.** `declared` for vnx-dev and the fleet jobs; a project with neither refuses at install.
3. **Deliberately disabled.** Such a label gets the plist on disk and no `bootstrap`.

The three templates that start a `.sh` outside the launcher go through the stub: `com.vnx.conversation-analyzer`, `com.vnx.dashboard-generator`, `com.vnx.nightly-intelligence-pipeline`.

**`reload_plist.sh` fails hard.** This part is already on main: it stops on a disabled or unreadable label before it writes and names `launchctl enable` as the operator step, loads with `bootout` and `bootstrap`, passes on a failed exit code, and prints `Loaded:` only after `launchctl print` succeeds. Its Python comes from `vnx_reload_python.sh`: the first of the tree's venv, `vnx_python.sh` and the `python3` on `PATH` that can import yaml. Still to build: its own message, with the reason and a non-zero exit, for a label that is recorded as deliberately disabled.

**Deliberately disabled jobs.** The record is `~/.vnx-data/<project>/state/launchd_deliberate_disabled.json`: label, reason, decided by, date. Only `vnx launchd disabled set <label> --reason ...` writes it, never a job. `com.vnx.gate-obligation-runner.vnx-dev` stays installed and stays disabled. L8c must drop `launchctl load -w` (`vnx_cli/commands/init_cmd.py:895`): `-w` clears the disabled state.

**Preflight runs the stub itself.** For a plist whose program is a stub, preflight starts it with `VNX_LAUNCHER_EXPLAIN=1` and the environment of the plist, so the code of a real start makes the choice.

| Measurement | Outcome | Violation |
|---|---|---|
| explain gives the tree of the pin | `pin_follows_next_start` | no |
| explain gives a `declared` path that exists | `declared_explicit` (with the path) | no |
| explain refuses, also on an invalid `launcher-tree` or a missing launcher | `next_start_refused` (with the line) | yes |
| no stub, but a version path in the plist | `pin_hardcoded` | yes |
| recorded as disabled, `print-disabled` says disabled | `disabled_deliberate` (with the reason) | no |
| recorded as disabled, `print-disabled` says enabled | `disabled_record_but_enabled` | yes |
| disabled without a record | `disabled_unrecorded` | yes |

An outcome that fits no row, or that cannot be read, is a violation.

### 9. The migration group and its canary

The group is fixed: the 14 plists with a version path, measured on 17 November at 22:35Z and not measured again for this ADR.

| Label (`com.vnx.` left out) | Version path | Start |
|---|---|---|
| `cleanup-reviewed-worktrees.mission-control` | `v1.9.1` | launcher |
| `cleanup-reviewed-worktrees.sales-copilot` | `v1.9.1` | launcher |
| `cleanup-reviewed-worktrees.seocrawler-v2` | `v1.9.1` | launcher |
| `cleanup-reviewed-worktrees.vnx-dev` | `v1.9.1` | launcher (canary job) |
| `fleet-role-drift` | `v1.9.1` | direct |
| `gate-obligation-runner.mission-control` | `v1.9.1` | launcher |
| `gate-obligation-runner.vnx-dev` | `v1.9.1` | launcher (deliberately disabled) |
| `ledger-health.mission-control` | `v1.9.1` | launcher |
| `ledger-health.<private project>` | `v1.7.1` | direct |
| `ledger-health.sales-copilot` | `v1.9.1` | launcher |
| `ledger-health.seocrawler-v2` | `v1.9.1` | launcher |
| `ledger-health.vnx-dev` | `v1.9.1` | launcher |
| `receipt-processor.vnx-dev` | `v1.9.1` | launcher |
| `subsystem-probe` | `v1.9.1` | direct |

The full label of the `<private project>` row stands in the operator's plan, and L6a measures the group again anyway.

L6a measures again and names each difference from these 14. The round migrates this group plus the labels operating adds explicitly. The three `.sh` templates of decision 8 are not in the round: they move at their next install. A deliberately disabled label gets the new plist and no `bootstrap`. Its outcome is `disabled_kept`, with `print-disabled` and the record as evidence; that counts as done and does not stop the round.

**The migration canary.** At the first rollout there is no candidate, because `launcher-tree` was just written. Before it changes the first plist, L6b stages a `launcher-canary` of kind `migration` with the tree of `launcher-tree` and the canary pair. It changes the canary job and waits for a ledger line that meets the rule of decision 4. Only then does it run `vnx launcher promote` (the tree stays the same, the history gets its line) and change the rest. The first migrated job thus proves the stub, with the mechanism of every later launcher change.

### 10. What is deterministic

All of it: file reads, comparisons, a hash, exit codes. No part needs a model. The only free text is the reason of a disabled job; it is stored and shown, never interpreted.

### 11. What this replaces in ADR-051

| ADR-051 | Replaced | Still valid |
|---|---|---|
| §1, "Geen pin: de gedeclareerde boom", and the table row "geen pin" | for stub jobs: decision 5 | for a direct call of the version launcher |
| §1, first paragraph, and the §2 contract rows "omgeving" and "uitvoering" | the `${VNX_HOME}` launcher path in the plist, the plist's `VNX_HOME` as declared home, `VNX_PYTHON` for every job, and the canary run as a child: decisions 2, 4 and 6 | arguments, exit 78, `PATH` order, and a running job is never switched |
| §4 point 4, the reload per family per project, and its last paragraph | for stub jobs: no reload per release (decisions 2 and 7) | a reload to install a job or change its schedule |

## What stays unsolved

- **The first round is still work per job.** The migration rewrites 14 plists once. A change to a template (schedule, environment, arguments) still needs a reload.
- **A stub change needs a migration round.** That is the price of a frozen stub.
- **The canary proves one job.** It is a `*.py` job with a project. A fault that hits only `*.sh` jobs or fleet jobs passes it.
- **The interpreter outside the tree is not in the hash.** `vnx_python.sh` prefers Homebrew 3.12 and else searches `PATH`; an upgrade there changes a job without a canary.
- **A pin is not active at the merge.** A checkout that is not fast-forwarded keeps the old pin, and nothing here reports that.
- **Other installers.** `reload_conversation_analyzer.sh`, `reload_receipt_classifier.sh`, `install-nightly-pipeline.sh` and `scripts/dream/scheduler.py` write plists themselves and are not covered by decision 8.

## Alternatives refused

- **A plist path through `~/.vnx-system/current`.** Every job would take a new launcher at the same moment, with no canary and no rollback of the launcher alone.
- **A stub that a release may overwrite.** A fault in it would stop all jobs at once.
- **Refuse without a pin in the resolver itself.** That would stop jobs that never got a pin or `declared`.

## Rollback

Before the migration there is nothing to undo but a revert, because no job uses the stub. After it, `vnx launcher rollback` returns the launcher to its previous tree without a reload. A single job returns to a direct call when its previous plist is put back and loaded.
