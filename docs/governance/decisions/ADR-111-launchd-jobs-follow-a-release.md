# ADR-111 - A launchd job follows a release without a reload

**Status:** Proposed 2026-12-22 (track `launchd-zonder-herlaad`, L0, dispatches `dlv-c074102161e8` and `fix-20261231-adr111-fresh-branch`). Accepted when this ADR merges. Implemented by L1 to L8; L1 and the first part of L2 are on main. The operator approved the design (plan version 3, OI-2976).
**Date:** 2026-12-22, revised 2026-12-31
**Supersedes:** three parts of ADR-051, named in decision 11.
**Cross-refs:** OI-2976 (this design), OI-2975 (the interpreter of a job), OI-1663 (`PATH` order), ADR-005 (a ledger line before the effect; decision 3). ADR-007 does not apply: no database table.

Statements about current code are to `origin/main` at `02bf60f0d`, by file and function. "Filled in here" marks a detail this ADR chose itself. The plan was measured on 17 November on `9a398d84`.

## Context

ADR-051 made every pinned job resolve its engine at start. The plist still names the launcher by a version path: `reload_plist.sh` and `vnx init` replace `${VNX_HOME}` with the tree they run from (`_render_plist_template` in `vnx_cli/commands/init_cmd.py` for `vnx init`). A new launcher or a new engine for an unpinned job therefore needs one reload per job per release. Measured on 17 November at 22:35Z: 14 of 49 `com.vnx.*` plists carried a version path, one of them still `v1.7.1`.

A project without a pin starts on the declared home without a word (`_resolve_pinned` in `scripts/lib/pinned_engine.py`), so a lost `.vnx-version` is silent.

## Decision

Every launchd job starts through one frozen stub outside the release trees, and the stub reads at each start which release supplies the launcher.

### 1. Build without activating

Until the migration (L6b), no release changes an existing plist or what an existing job does. A plist that calls the version launcher gets the same tree and the same interpreter in every release in between as on `9a398d84`. The one deliberate exception is L2, on main since #3897: a `*.sh` job also gets `VNX_PYTHON`, the interpreter `vnx_python.sh` picks, and refuses with exit 78 when that pick fails. For a `*.py` job the choice does not change. L1 (`--require-pin`, #3898) changes no start, because no caller passes the flag.

### 2. The stub contract (frozen)

`~/.vnx-system/bin/vnx_pinned_launcher.sh` is a bash stub of at most 60 lines, called as `<project_id> <relative-script> [args...]`. This contract does not change:

1. **Tree.** It reads `~/.vnx-system/bin/launcher-tree`: one line with the name of a release under `~/.vnx-system/versions/`.
2. **Canary.** It reads `~/.vnx-system/bin/launcher-canary` when that file exists. When the file is valid and names the stub's own pair `<project_id> <relative-script>`, it picks the candidate tree.
3. **Refusal.** It exits 78 with one stderr line when `launcher-tree` is missing, empty or has more than one line, when a tree name holds `..` or `/`, and when a tree leaves `versions/` through a symlink. For an invalid candidate tree in a valid canary file it refuses the canary pair only.
4. **Start.** It does `exec` on `<tree>/scripts/launchd/vnx_pinned_launcher.sh "$@"` with `VNX_STORE=~/.vnx-system` and `VNX_VIA_STUB=1`. For the canary pair it also passes `VNX_CANARY_STAGING_ID` and `VNX_CANARY_TREE`.
5. **Explain.** With `VNX_LAUNCHER_EXPLAIN=1` it does the same up to and including the choice. The launcher then prints what it would start (tree, engine, interpreter, or the refusal) and does not start the script.

**The canary file.** `launcher-canary` is plain text: per line one key, `=` and its value, with no spaces around the `=`. Bash reads it without Python and without `source` or `eval`.

| Key | Value |
|---|---|
| `staging_id` | random, new for each staging |
| `tree` | release name of the candidate |
| `staged_at` | time of staging |
| `project_id`, `script` | the canary pair |
| `kind` | `release` or `migration` |

A missing, unknown or repeated key makes the file malformed, and so does an empty value or another `kind`. **A malformed file never stops a job:** every job runs on `launcher-tree`, with one stderr line that says the canary was ignored. That run is no evidence, so `promote` keeps refusing.

**The declared home.** Under the stub the `VNX_HOME` of the plist does not count. The declared home is the tree of the launcher itself, and pins resolve under `$VNX_STORE/versions`.

**The variables between stub and launcher.** The stub sets `VNX_STORE`, `VNX_VIA_STUB` and the two canary values itself and ignores inherited values; only `VNX_LAUNCHER_EXPLAIN` is taken from the environment. The launcher clears all seven, these five and `VNX_ENGINE_MODE` and `VNX_ENGINE_PATH`, before the job script starts, so a job that starts another launcher does not inherit them.

**Installing and changing it.** `install-central.sh` writes the stub only when it does not exist. A stub with other bytes makes it refuse and name the procedure: a changed stub gets a new file name (`vnx_pinned_launcher-2.sh`) and reaches the jobs through a migration round in the canary order of decision 9. A stub change also reaches one job first.

### 3. The launcher life cycle

**Before the migration canary, `launcher-tree` follows each new release.** As long as the history holds no finished promotion of the kind `migration` and no canary of that kind runs, `install-central.sh` writes `launcher-tree` straight to each new release and stages nothing. That write is the action `install`, with the same three steps as every other action (below). Staging would never end: no job uses the stub, so no candidate gets evidence, and `launcher-tree` would stay at a release whose launcher may be too old to write the evidence line. The straight write is safe, because no job reads the file then. There is one exception: after a cancelled migration canary the canary job can already be on the stub. It then takes each new release at its next start, and it is the one job that is meant to go first; the `install` lines in the history say which launcher it got and when. A release reaches a machine through `install-central.sh` or through `vnx release publish`, which calls it with `--materialize-only`: the stub and the launcher step run in both, and `--materialize-only` still changes neither `current` nor the shim (filled in here).

The installer closes an open `intent` before it looks at these two conditions. It touches neither file, and says why, when it cannot read the history or `launcher-canary`, and when the history is missing while `launcher-canary-runs.ndjson` (decision 4) exists: a canary has run then, so the history was lost (filled in here). When `launcher-tree` is missing although the history holds a finished `install`, `promote` or `rollback`, the installer writes nothing, says so and names the new tree of the last such line; operating puts the file back with that name (filled in here).

**From the migration canary on, every new release goes through the canary for a night.** Nothing compares the launcher of two releases, because a comparison can miss a file a start reads. The cost is one `promote` per release by operating, and a `launcher-tree` that runs a night behind. That is harmless: the pin picks the release of the job, and `launcher-tree` only picks the launcher.

| Action | What happens | Stopped before the pointer | Stopped after the pointer | Owner |
|---|---|---|---|---|
| install: first install, and each new release before the migration canary | `install-central.sh` writes `launcher-tree` straight to the installed release, with no canary. L6b refuses to migrate while the file is missing. | no file (first install), or the release before this one still stands: put back, and the install runs again or the next one writes it | `launcher-tree` is the installed release: finish | operating |
| stage: new release after the migration promotion, no canary | `launcher-canary` names the new release as candidate. `launcher-tree` stays. | no canary with the new `staging_id`: put back, the release is not staged and the install runs again | the canary has the new `staging_id`: finish | operating |
| new release while a canary runs | `install-central.sh` touches neither file and says so. Only `--replace-canary` replaces the candidate; that is a staging. It refuses while a canary of the kind `migration` runs: cancel that one first (filled in here). | the old candidate still stands: put back | as for a staging | operating |
| promote | `vnx launcher promote`, only with evidence (decision 4), checked before the intent. `launcher-tree` becomes the candidate, then `launcher-canary` goes. | `launcher-tree` is not the candidate: put back, the canary still runs | `launcher-tree` is the candidate: finish, which removes `launcher-canary` | operating |
| cancel | `vnx launcher cancel`: `launcher-canary` goes. | `launcher-canary` still stands: put back, the canary still runs | `launcher-canary` is gone: finish | operating |
| roll back | `vnx launcher rollback`: `launcher-tree` becomes the tree of the promotion before this one, never a cancelled candidate. No evidence needed: that tree has run. | `launcher-tree` is not the target: put back, the newer tree still runs | `launcher-tree` is the target: finish | operating |
| keep | no cleanup removes a tree named in `launcher-tree`, in `launcher-canary` or by the last three promotions. | - | - | code |

**The order of a write.** Install, stage, promote, cancel and rollback write in one fixed order, so that a write that stopped halfway can always be recognised:

1. a line `intent` in the history, on disk before the next step, with the action, `kind`, `staging_id`, the old tree and the new tree;
2. the pointer file (`launcher-tree` or `launcher-canary`);
3. a line `done` in the history.

An `install` stages nothing, so its `kind` and `staging_id` are `null`. At the first install the old tree is `null` too, which means that there was no `launcher-tree`; a file that is still missing then shows the old value, and putting back leaves it missing (filled in here).

The next of these calls that finds an `intent` without its end first closes it, by what the pointer file says now, and only then does its own work. It writes `finished` or `put_back`, so the history shows which of the two it did. Putting back never changes a pointer, because the pointer was not written yet. With kind `migration` the old and the new tree are equal, so a stopped promote is always finished; its evidence was checked before the intent. The same holds for an `install` of the release that already stands there, which needs no evidence. An action is finished with `done` or `finished`, never with an `intent` alone. A torn last line counts as not written. A pointer that shows neither the old nor the new value was changed by hand: the call refuses and names both values (filled in here).

**Keep counts promotions, not lines,** so cancellations and `install` lines cannot push a tree out. Three is fixed: enough to roll back twice. A promotion that was rolled back no longer counts, for keep and for the next rollback; without an earlier promotion `rollback` refuses (filled in here). An `install` is no promotion and never the target of a rollback, because no canary proved its tree. The last installed tree can still be one: the migration canary promotes it, and that promotion is the target. Before that, the way back from a bad release is to install one with the fix (decision 9).

The history is `~/.vnx-system/state/launcher-history.ndjson` (folder filled in here), and nothing trims it. Every write to a pointer file is atomic, and a whole call runs under one lock, `~/.vnx-system/bin/.launcher.lock`. A cleanup of `versions/` exists: `_prune_old_versions` in `vnx_cli/commands/update.py`. L4b1 puts the keep check there; when a pointer file or the history cannot be read, it removes nothing, as that function already does for pins. It holds the lock of the launcher files from its first reading to its last removal, so no write names a release that is on its way out (filled in here).

**The canary job** is `cleanup-reviewed-worktrees.vnx-dev`: daily at 04:00 local time, bound to a project, touches no ledger. A release can therefore be promoted only after a night. That is intended.

### 4. The evidence of the canary

When the stub picks the tree of `launcher-canary`, the launcher does not `exec`. It starts the script as a child, waits, and writes one line to `~/.vnx-system/state/launcher-canary-runs.ndjson`: `staging_id`, tree, pair, `started_at`, `ended_at`, the exit code and `end_line`, all of this run. It then exits with the child's exit code. Every other job keeps `exec`. A run without both canary values, or on another tree than the candidate, starts as any other job and leaves no line (filled in here). `TERM`, `INT` and `HUP` go on to the child, whose end by a signal gives exit code 128 plus that signal, and a child that cannot be started is exit 78 with a line (filled in here).

**The job's own end line.** Exit code 0 does not show that the job did its work, so `end_line` says whether the last line of this run in the job's log is the job's own end line. `main` in `scripts/cleanup_reviewed_worktrees.py` prints one with `--apply`, as its last line on stdout:

`cleanup_reviewed_worktrees: <number> worktree(s) vrijgegeven`

The launcher notes the size of its stdout file before the child starts and reads only what came after. `end_line` is `true` only when the last line there matches that form as a whole; a log that is no file or cannot be read gives `false`. A test in L4c holds the form against the script, so a changed text turns red (filled in here). The line proves the sweep. The health beacon and the archive round run after it and write their failures to stderr only, without changing the exit code, so the canary does not prove those two.

`vnx launcher promote` promotes only on a line whose `staging_id`, tree and pair equal the current `launcher-canary`, whose `started_at` is after `staged_at`, whose exit code is 0 and whose `end_line` is `true`. A missing or unknown value is a refusal. A run from before the staging, on another tree, from a replaced or cancelled staging, or through the old plist does not count. A missing or unreadable ledger is a refusal with the reason.

### 5. No silent fallback: `--require-pin`

`pinned_engine.py --require-pin` is on main (`resolve_engine` and `_engine_named_by_the_job`), guarded by `tests/test_pinned_engine.py`. A pin always wins, and a broken pin refuses. For a project without `.vnx-version`:

- `VNX_ENGINE_MODE` is exactly `declared` and `VNX_ENGINE_PATH` is an absolute path: that path, when it is a directory that holds the requested script. Otherwise exit 78.
- Anything else: exit 78 with one line that names the project and the missing pin.

The vnx-dev jobs get `declared` with the vnx-dev checkout: the source repo carries no pin. The fleet jobs without a project get `declared` with `~/.vnx-system/current`. Both stand in the plist, with the home directory written out, and preflight shows them.

**Activation is only through the stub.** The launcher passes the flag only when `VNX_VIA_STUB=1` (L4a), no other caller does, and a test guards that, so a plist that calls the version launcher directly keeps the old behaviour. A job becomes a stub job in the same plist write that gives it a pin or `declared`: in the migration (L6b) or in a render by `reload_plist.sh` (L8a) or `vnx init` (L8c), each after the readiness test. A render for a project with neither refuses at install, not at the start of the job. The refusal can therefore never fire for a job that was not yet given one. A migrated project that later loses its `.vnx-version` does refuse.

### 6. The VNX Python in every job

The launcher sets `VNX_PYTHON` with `vnx_python.sh "$ENGINE_ROOT"` for every job, `*.sh` included, and exports it over an inherited value. A failed choice is exit 78. This is on main, guarded by the `test_sh_job_*` tests in `tests/test_launchd_interpreter_pin.py`.

**The rule for the scripts:** a `.sh` that a plist starts, and every shell file it sources or starts, calls the interpreter of the launcher and never a bare `python3`, because the `python3` on `PATH` can lack a module. `PATH` stays as it is (OI-1663).

| Script | On main | Guard |
|---|---|---|
| `receipt_processor.sh`, its supervisor, its sourced files and `generate_t0_brief.sh` | follow the rule. The processor takes `VNX_PYTHON` first and picks one itself only without it (`vnx_hook_python`). | `test_the_receipt_processor_files_hold_no_bare_python3` |
| `generate_valid_dashboard.sh` | still calls a bare `python3` | the rest of L2 |
| `conversation_analyzer_nightly.sh` | sets `VNX_PYTHON` itself and overwrites an inherited value | the rest of L2 |

The rest of L2 is in another pull request, open at this revision. It has to bring the last two under the rule, with a test that reads all templates and follows every `.sh` they start.

### 7. From merge to start

1. **The merge on `.vnx-version` is the control point.** The gate approves the pin there, and for this series the operator does.
2. **The pin becomes active when the registered checkout of the project has that commit** (`scripts/lib/launchd_project_root.py`). For vnx-dev that is the operator's `ff_main_safe.sh`, for another project the fast-forward by its own T0 after the merge.
3. **The next start of each job of that project reads the new pin.** A run in progress ends on its old tree (ADR-051 §2, still valid).

A `declared` job of vnx-dev follows its checkout at every fast-forward. A fleet job on `~/.vnx-system/current` follows whatever moves `current`, such as `vnx release publish --set-current`. The gate rule of L8b names steps 1 and 2 separately, so that approval and activation do not read as one event.

### 8. Installing a job

**Two render paths write plists, and both go to the stub:** `reload_plist.sh` (L8a) and `_install_launchd_agent` in `vnx_cli/commands/init_cmd.py` (L8c), which `vnx init` and `vnx daily-metrics install` share. Otherwise a reinstall would write a version path again. Both follow three rules:

1. **Readiness test before every plist replacement.** The stub stands in its place with the bytes of the contract, `launcher-tree` is valid, the installed release knows `vnx launcher` (L4d), and the history holds a finished promotion of the kind `migration`. When one fails or cannot be read, the writer writes the old plist with a version path and says why. Without the fourth condition the test would pass right after the first install, with no evidence at all. Only the migration (L6b) may put a job on the stub earlier, and only the canary pair.
2. **A pin or `declared`.** `declared` for vnx-dev and the fleet jobs; a project with neither refuses at install.
3. **Deliberately disabled.** Such a label gets the plist on disk and no `bootstrap`.

**One lock per label.** `reload_plist.sh`, `vnx init` (with `vnx daily-metrics install`) and the migration take the same lock for a label before they read its plist, and hold it until `launchctl print` has answered. Otherwise two writers could each load the plist of the other; the lock of the launcher files does not cover this. The lock is `~/.vnx-system/state/launchd-locks/<label>.lock`. It ends with the process that holds it, and a writer that cannot get it stops before it writes and names the label (filled in here).

The three templates that start a `.sh` outside the launcher go through the stub (L8a): `com.vnx.conversation-analyzer`, `com.vnx.dashboard-generator`, `com.vnx.nightly-intelligence-pipeline`.

**`reload_plist.sh` fails hard.** This part is already on main: it stops on a disabled or unreadable label before it writes and names `launchctl enable` as the operator step, loads with `bootout` and `bootstrap`, passes on a failed exit code, and prints `Loaded:` only after `launchctl print` succeeds. Its Python comes from `vnx_reload_python.sh`: the first of the tree's venv, `vnx_python.sh` and the `python3` on `PATH` that can import yaml. Still to build: its own message, with the reason and a non-zero exit, for a label that is recorded as deliberately disabled.

**Deliberately disabled jobs.** The record is `~/.vnx-data/<project>/state/launchd_deliberate_disabled.json`: label, reason, decided by, date. Only `vnx launchd disabled set <label> --reason ...` writes it, never a job. `com.vnx.gate-obligation-runner.vnx-dev` stays installed and stays disabled. L8c must drop `launchctl load -w` (in `_install_launchd_agent`): `-w` clears the disabled state.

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
| `launchctl print-disabled` fails or its answer cannot be read | `disabled_unreadable` (with the exit code) | yes |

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

**A label that is already right is left alone.** Under the lock of the label (decision 8) the migration first compares the plist and `launchctl print` with what it wants. When both are right, the outcome is `already_migrated` and nothing is written or loaded, so a round that stopped can simply run again.

**No value on a screen or in a loose copy.** An environment variable can hold a secret. The dry run shows its value only for the names on a fixed list: `PATH`, `VNX_HOME`, `VNX_PROJECT_ID`, `VNX_PROJECT_ROOT`, `VNX_ENGINE_MODE` and `VNX_ENGINE_PATH` (list filled in here). For any other name it shows the name and "changed". Copies of old plists get mode 0600 in a directory with mode 0700, from the moment they are created.

**The migration canary.** At the first rollout nothing has proved the stub or `launcher-tree`. Before it changes the first plist, L6b stages a `launcher-canary` of kind `migration` with the tree of `launcher-tree` and the canary pair. That tree is the newest installed release, because each install before this moment wrote it there (decision 3), so its launcher can write the evidence line. No release candidate can wait there, because nothing was staged before. L6b changes the canary job and waits for a ledger line that meets the rule of decision 4. Only then does it run `vnx launcher promote` (the tree stays the same, the history gets its finished promotion of kind `migration`) and change the rest. A round that runs again after that promotion skips this step (filled in here). When the candidate itself is at fault, operating cancels the canary, installs a release with the fix, which goes straight to `launcher-tree`, and runs the round again. The first migrated job thus proves the stub, with the mechanism of every later release.

### 10. What is deterministic

All of it: file reads, comparisons, a fixed line form, exit codes. No part needs a model. The only free text is the reason of a disabled job; it is stored and shown, never interpreted.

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
- **The interpreter outside the tree is not in a release.** `vnx_python.sh` prefers Homebrew 3.12 and else searches `PATH`; an upgrade there changes a job without a canary.
- **A pin is not active at the merge.** A checkout that is not fast-forwarded keeps the old pin, and nothing here reports that.
- **Other installers.** `reload_conversation_analyzer.sh`, `reload_receipt_classifier.sh`, `install-nightly-pipeline.sh` and `scripts/dream/scheduler.py` write plists themselves and are not covered by decision 8.
- **Which project a fleet job names is decided (L4a):** a registered project that the installer chooses and that stands in the plist; the stub and the launcher know no special case, and a job without a registered project refuses with 78. The render (L8a) asks for that project and refuses without one.

## What goes away

- **The version paths in the plists of the group:** with the migration (L6b).
- **The three templates that start a `.sh` outside the launcher:** L8a, decision 8.
- **The old render path with a version path:** in its own pull request after the migration, once every label is over.

## Alternatives refused

- **A hash that says whether a release changes the launcher.** It needs a list of every file a start reads, and a missed file would let a change through without a canary.
- **A plist path through `~/.vnx-system/current`.** Every job would take a new launcher at the same moment, with no canary and no rollback of the launcher alone.
- **A stub that a release may overwrite.** A fault in it would stop all jobs at once.
- **Refuse without a pin in the resolver itself.** That would stop jobs that never got a pin or `declared`.

## Rollback

Before the migration there is nothing to undo but a revert, because no job uses the stub. After it, `vnx launcher rollback` returns the launcher to its previous tree without a reload. A single job returns to a direct call when its previous plist is put back and loaded, under the lock of its label.
