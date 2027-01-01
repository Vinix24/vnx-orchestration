# install-central.sh Operator Runbook

Central VNX install for operators running multiple projects from a shared system install.
Distinct from `install.sh` (per-project embedded install for open-source users).

## When to use which installer

| Scenario | Script |
|---|---|
| Open-source user, one project, self-contained | `install.sh` |
| Operator with multiple projects, shared binary, project pinning | `install-central.sh` |
| CI/CD environment needing reproducible version pin | `install-central.sh --version <pin>` |

`install.sh` needs PyYAML in every Python it uses. It names each one that lacks it, with the command that works there: `<python> -m pip install pyyaml` where pip works; `sudo apt install python3-yaml` for a system Python below `/usr/bin` that refuses pip (PEP 668) on a machine with `apt-get`; for any other Python that refuses pip, two lines that build a venv named `.venv` in the VNX install folder (`VNX_HOME`) with every package VNX needs, because the venv starts empty, and put its `bin` first on PATH. In a central install that venv belongs to one version, so build it again after an upgrade.

`install.sh` copies VNX into `.vnx/` inside the project. `install-central.sh` installs VNX once to `~/.vnx-system/versions/<version>/` and exposes a shim (`~/.vnx-system/bin/vnx`) that reads `.vnx-version` from the project root.

## Two-path model: VNX_HOME vs PROJECT_ROOT

This is the most important concept for central install operators to understand.

| Variable | Central install | Embedded install |
|---|---|---|
| `VNX_HOME` | `~/.vnx-system/versions/<ver>/` — read-only code | `<project>/.vnx/` — bundled with project |
| `PROJECT_ROOT` | CWD's git root (detected per-invocation) | Parent of `.vnx/` |
| `VNX_DATA_DIR` | `<project>/.vnx-data/` | `<project>/.vnx-data/` |
| `VNX_CANONICAL_ROOT` | Project's git root | Project's git root |

**Hard rule**: `VNX_HOME` is read-only code. No script may write files under `VNX_HOME`. All runtime state goes under `PROJECT_ROOT/.vnx-data/`.

Detection hierarchy (highest priority first):

1. Embedded layout: `VNX_HOME` path contains `/.vnx/` → embedded mode
2. `VNX_PROJECT_ROOT` env var exported by shim → overrides detection
3. `.vnx-install-mode` marker file in `VNX_HOME` containing "central"
4. Git heuristic: CWD git root differs from `VNX_HOME` → central mode

This means running `vnx` from inside `~/.vnx-system/...` is a misuse and will trigger a guard error. Always run `vnx` from your project directory.

## Pre-flight checklist

Before running `install-central.sh`:

- [ ] Python >= 3.11 and < 3.14 available: `python3 --version`
- [ ] git available: `git --version`
- [ ] sqlite3 available: `sqlite3 --version`
- [ ] At least 500MB free disk in target parent: `df -h ~`
- [ ] Network access to `github.com` (for clone) unless `--source` points to a local mirror
- [ ] Target directory (`~/.vnx-system` by default) is writable
- [ ] Check for pre-fix contamination (important for upgrades from rc3/rc4):

```bash
ls ~/.vnx-system/versions/*/.vnx-data/ 2>/dev/null && echo "CONTAMINATION FOUND" || echo "clean"
```

If contamination found, see [Pre-fix contamination cleanup](#pre-fix-contamination-cleanup) before proceeding.

Run `--dry-run` first to validate without side effects:

```bash
bash install-central.sh --dry-run
```

## Installation

```bash
# Default: latest stable to ~/.vnx-system
bash install-central.sh

# Pin a specific version
bash install-central.sh --version v1.8.0

# Custom install root
bash install-central.sh --target /opt/vnx-system --version v1.8.0

# Internal mirror
bash install-central.sh --source https://internal.git/vnx-orchestration --version v1.8.0
```

After install, add the shim to PATH:

```bash
export PATH="${PATH}:${HOME}/.vnx-system/bin"
```

Add to `~/.zshrc` or `~/.bashrc` to persist.

## Project pinning via .vnx-version

Each project can pin a specific installed version:

```bash
echo 'v1.8.0' > /path/to/project/.vnx-version
```

The shim reads `.vnx-version` by traversing up from `cwd`. When no pin is found, it falls back to `~/.vnx-system/current` (the last installed version).

Installing a new version does NOT break pinned projects. Old versions remain at `~/.vnx-system/versions/`.

## Per-project cutover procedure

After installing a new version, each project needs a switchover. This is a three-step process: symlink update, version pin, and doctor verification.

### Step 1: Pre-switchover checks

```bash
# Verify the new version is installed
ls ~/.vnx-system/versions/

# Confirm install-mode marker is present
cat ~/.vnx-system/versions/<version>/.vnx-install-mode  # must print "central"

# Confirm no .vnx-data contamination in the new version dir
ls ~/.vnx-system/versions/<version>/.vnx-data 2>/dev/null && echo "FAIL: contaminated" || echo "clean"
```

### Step 2: Update project pin

```bash
cd /path/to/your-project

# Pin to new version
echo '<version>' > .vnx-version

# Verify shim picks up the new version
vnx --version
```

### Step 3: Verify doctor PASS

Run `vnx doctor` from the project directory and confirm all checks pass:

```bash
cd /path/to/your-project
vnx doctor
```

Expected output after successful cutover:

```
  [PASS] tool: Required: bash
  [PASS] tool: Required: python3
  [PASS] path: Runtime root: /path/to/your-project
  [PASS] path: Canonical root: /path/to/your-project
  [PASS] dir: VNX config: /path/to/your-project/.vnx
  [PASS] dir: Runtime data: /path/to/your-project/.vnx-data
  [PASS] file: Config: /path/to/your-project/.vnx/config.yml
  [PASS] settings: Valid JSON
  [PASS] hooks: SessionStart hook present
─────────────────────────────────────────────
PASSED — N checks OK
```

If you see any FAIL mentioning `~/.vnx-system/` paths, the PROJECT_ROOT resolver is pointing at VNX_HOME instead of your project. See [Troubleshooting](#troubleshooting).

### Step 4: Re-initialize if needed

If the project has never been initialized with the new version, or if `.vnx/` is missing:

```bash
cd /path/to/your-project
vnx init
vnx regen-settings --merge --dry-run   # review what changes, nothing written yet
vnx regen-settings --merge
vnx bootstrap-hooks
vnx doctor  # re-verify
```

`regen-settings` and `bootstrap-hooks` are fabric commands: the central shim
`~/.vnx-system/bin/vnx` and `./bin/vnx` from a checkout both carry them, while the pip
`vnx` at v1.7.6 answers `invalid choice: 'regen-settings'`. Check which binary answers
before you run them: `command -v vnx` prints the path, and `vnx --help` lists
`regen-settings` only when the fabric CLI is the one running (call the shim by its path
if it does not).

`vnx regen-settings --merge` refreshes the VNX-owned keys and keeps the project's own
hooks. `--full` renders the whole `settings.json` from the template and stays for the
first-init case only: a project that has no `.claude/settings.json` yet. On an existing
project it drops every project hook. `--replace-hooks` (with `--merge`) is the explicit
way to get that replace-everything behaviour and drop the project hooks on purpose.

### Step 5: Confirm runtime isolation

Verify that runtime data goes to the project, not to VNX_HOME:

```bash
# After running any vnx command:
ls /path/to/your-project/.vnx-data/   # should exist
ls ~/.vnx-system/versions/<version>/.vnx-data/ 2>/dev/null && echo "FAIL: leaked" || echo "ok"
```

## Upgrading

```bash
# Install new version (keeps old versions)
bash install-central.sh --version <version>

# Update project pin
echo '<version>' > /path/to/project/.vnx-version
```

The `current` symlink points to the newly installed version after each successful run.

## The launchd stub and launcher-tree

Every install, `--materialize-only` and `vnx release publish` included, also keeps two files in
`~/.vnx-system/bin` (ADR-111). No job reads them before the migration of the launchd jobs; from then on a
third file, `launcher-canary`, names the release that is being tried.

- `vnx_pinned_launcher.sh`: the frozen stub, written once (`Launchd stub installed`, later
  `Launchd stub already stands at`).
- `launcher-tree`: the release that supplies the launcher. Before the migration it follows each
  installed release (`launcher-tree names <version>`), after it only `vnx launcher promote` and
  `vnx launcher rollback` change it. `~/.vnx-system/state/launcher-history.ndjson` holds every write.

| The installer prints | Exit | What operating does |
|---|---|---|
| `vnx_pinned_launcher.sh is a link`, `is not a file` or `cannot be read or has other bytes` | 78, nothing installed | Find out who changed it. Damaged, and no job starts through it: move it away and install again. A wanted change gets a new file name and a migration round. |
| `<version> is not staged` with a canary of the kind `release` | 0 | Another release waits for its night. Promote that one first, or replace it: see below. |
| `<version> is not staged` with a canary of the kind `migration` | 0 | Finish the migration round, or end its canary with `vnx launcher cancel`. `--replace-canary` does not replace it. |
| `is still held by another process` | 0 | Let the other install or cleanup end, then run the command below. |
| `is missing although the history says that it holds '<version>'` | 0 | Put the file back as one line with that version, then run the command below. |
| `the history was lost` | 0 | Put `launcher-history.ndjson` back from a backup. Do not start a new one. |
| `was changed by hand`, or a file that `cannot be read`, `cannot be used` or `holds an unknown key` | 0 | Repair the file that the line names; for `changed by hand` the line also names the old and the new value. |
| `is no release with scripts/launchd/vnx_pinned_launcher.sh` | 0 | The release is too old to supply the launcher; the next one is taken again. |

With exit 0 the release itself is installed. This runs only the skipped step again:
`bash install-central.sh --version <version> --materialize-only`.

### After the migration: a night for each release

From the migration of the launchd jobs on. Run `vnx launcher` from a folder without a pin: a pin picks the release that runs it, and an older one does not know it.

1. **The release.** The installer prints `staged <version> in launcher-canary`. `launcher-tree` stays, so every
   job keeps its launcher; only `cleanup-reviewed-worktrees.vnx-dev` takes the new one, at 04:00.
2. **The morning after.** Run `vnx launcher status`. With `can be promoted`, run `vnx launcher promote`: every job
   takes the new launcher at its next start. Otherwise the table below says what to do; until then the other jobs
   run on the old launcher. No flag skips the evidence. `--dry-run` shows what an action would do.
3. **A release that came while another one waited** is not staged later by itself. After the promote or the cancel,
   run the command above for it. To try it at once, add `--replace-canary` to that command: the waiting
   candidate is dropped and the new one needs its own night. `vnx release publish` takes the flag too, for a version
   that is not installed yet.

| `vnx launcher` says (exit 1) | What operating does |
|---|---|
| `no canary has run yet`, `holds no run of <version>`, or `is no evidence:` with a tree, a pair or a time | No run belongs to this staging. Wait for the next night. After two nights, look whether launchd starts the canary job, and at the clock. |
| `is no evidence: exit_code ...` or `end_line ...` | Find the cause in the log of the job. A fault of the release: `vnx launcher cancel`, and publish one with the fix. Another cause: repair it and wait a night. |
| `launcher-canary-runs.ndjson cannot be used: line <n>` or `cannot be read` | Look at that line: it may say that the run failed. Repair the file, or move it away and wait a night. |
| `rollback needs a promotion before the last one` | There is no proven tree to go back to: install a release with the fix. |
| `still held by another process`, `changed by hand`, or another file that cannot be used | As in the table of the installer above. |

`vnx launcher rollback` needs no night. An action that stopped halfway is closed by the next one; `status` names it.
An install of an older version is staged too. Cancel that canary when the version is only there for a pin.
The launcher is not the engine: the pin of a project picks its release, also during this night.

## Before a rollout

`preflight` is a verb of the pip `vnx` (`vnx_cli`), and the central shim
`~/.vnx-system/bin/vnx` delegates it to that same parser from the release that
carries this runbook: `bin/vnx preflight` runs the release tree's own `vnx_cli`,
exactly as `bin/vnx release` does, and the shim's mode gate lists `preflight`
with the other read-only commands (`regen-settings`, `providers`). An install
from before that release carries neither: measured 28-10, the pip CLI at v1.7.6
answers `invalid choice: 'preflight'`, and its shim refuses the same name
(`Error: 'preflight' requires a different mode`). On such an install run this
section from a checkout at main with its pip CLI installed (`pip install -e .`
from the repository root); `vnx release verify` is main-only there too, and
`./bin/vnx` reaches it from that same checkout. Confirm which binary answers with
`command -v vnx` and `vnx --help` — `preflight` appears in that list only on an
install that carries it.

Measure first. `vnx preflight` is read-only: it installs nothing, reloads no launchd job
and writes no settings file. Run it from the project, or scope it with `--project <id>`
(repeatable; an unknown id exits `2`). Add `--json` for a machine-readable report.

```bash
vnx preflight
vnx preflight --project <project-id> --json
```

Exit codes: `0` no blocking finding, `1` at least one blocking finding, `2` a measurement
itself failed (an unreadable store, a raising check). Exit `2` is never a pass.

It measures four blocking classes per project:

| Class | What a finding means |
|---|---|
| `pin` | The project's `.vnx-version` names no installed release dir (a dead pin, or an engine link that dangles), or the pinned dir fails `vnx release verify`. |
| `launchd` | An installed plist violates the pin alignment check. The healthy state is `pin_followed`; every other state is a violation: `pin_ignored_current` (the job follows the rolling `current` while the project pins a version), `pin_ignored_other_version` (another release, a missing dir or no release), `pin_dead` (the pinned release dir does not exist) and `pin_unmeasurable` (the command line assigns `VNX_HOME` through a variable, so no release can be measured). |
| `hooks` | A `vnx regen-settings --merge --dry-run` render would change a hook command. Both the old and the new command are named. A dry-run that fails is itself a finding. |
| `main_drift` | The doctor check `release:main-drift` fails: the running release lacks commits the local main ref already has. |

A blocking finding in any class exits `1`. A class reported as `unmeasured` was never
measured — a project without a pin reports `pin`, `launchd` and `hooks` as unmeasured (no pin to render from) — so it is
never a pass. Treat it as a stop and measure the class before rolling out. The exit code
alone stays `0` for that case, so read the report, not only the exit code.

Then verify the release dir itself:

```bash
vnx release verify <version>
```

Every file in the tag must be byte-identical on disk and no extra file may exist, apart
from the stripped `.vnx-project-id` and the written install-mode marker. It exits `1` and
names every differing path. A missing dir, a dir that is not a git checkout, an
unresolvable tag and an unreadable tag tree all fail closed.

Then the doctor check on the running release:

```bash
vnx doctor
```

`release:main-drift` is `FAIL` while the running release lags the local main ref; it names
the commits it is missing and fails closed when it cannot measure. Only a release that
cannot be compared at all — no release, not a git checkout, no local main ref — reports
`skipped: <reason>` and leaves doctor green.

Then the pin audit for the whole fleet:

```bash
python3 scripts/fleet_pin_audit.py
python3 scripts/fleet_pin_audit.py --project-dir <path> --json
```

It is read-only and gives one verdict per registered project over the `.vnx-version`
pin and the `.claude/vnx-system` link. `dead` (the pinned release is absent or the link
dangles) exits `1`. `lagging`, `pin-without-link` and `link-without-pin` are warnings
and keep exit `0`, except a pin more than `VNX_FLEET_PIN_MAX_LAG_RELEASES` releases
behind (default 3), which is a finding. `--scan-root <path>` (repeatable) also lists pin
directories the registry does not cover as `unregistered`. The report's `store` section
flags a release dir whose `VERSION` names another release (`mislabeled`) or whose write
bit is still set (`writable`) as findings (exit `1`). The audit first ships in release v1.8.0;
an install on v1.7.6 does not have it.

Four steps stay operator actions. VNX does not do them for you:

1. **The release itself.** `vnx release publish --tag <tag>` materializes the tag into
   `~/.vnx-system/versions/<tag>/`. Publishing is refused for a tag outside the default
   branch unless `--allow-unmerged-tag "<reason>"` names a non-empty reason.
   After the tag is pushed, create the GitHub Release page:
   `gh release create v<X.Y.Z> --title "VNX <X.Y.Z>" --notes-file <notes> --latest`.
   The notes are the intro paragraphs of that version's section in `CHANGELOG.md`, plus a
   link to the full section. Releases 1.1.0 to 1.8.0 were tagged without a release page;
   their notes live in [CHANGELOG.md](../../CHANGELOG.md).
2. **The `current` flip.** Publishing does not flip `current` by default. The flip is
   `--set-current` on publish, or `vnx update`. Consumers with a tracked `.vnx-version`
   pin do not follow `current`; they need their pin updated.
3. **Reloading the launchd jobs.** `bash scripts/launchd/reload_plist.sh <template>
   [project_id]` per family and per project. A running job keeps the tree it started
   from; only the next start resolves the pin again, through
   `scripts/launchd/vnx_pinned_launcher.sh`. Since release 1.8.0 (#2449, OI-2564)
   the launcher starts the job with an interpreter picked by
   `scripts/launchd/vnx_python.sh` (the engine venv, else Homebrew 3.12, else the first
   of `python3.13`, `python3.12` and `python3.11` on `PATH`, else `python3`). It exits
   `78` when that interpreter is outside the `requires-python` of the pinned release
   (`>=3.11,<3.14`), so a relinked system `python3` cannot fail a job in the background.
   At reload time, `reload_plist.sh` and `reload_receipt_classifier.sh` use the shared
   `scripts/launchd/vnx_reload_python.sh` selector: `$VNX_HOME/.venv/bin/python`, then
   the interpreter returned by `vnx_python.sh "$VNX_HOME"`, then `python3` on `PATH`.
   The first executable that passes `-c 'import yaml'` runs every reload Python call.
   If none works, reload exits before writing a plist or calling `launchctl`, with
   one error line naming every rejected candidate and its reason.
   `reload_plist.sh` replaces the job with `launchctl bootout` and `launchctl bootstrap`
   and prints `Loaded:` only when `launchctl print` then finds it. A job with `KeepAlive`
   must also show `state = running` with the same pid on two reads at least 3 seconds
   apart, within 30 seconds; otherwise the script exits 1 and names the last exit code and
   the log files (for the receipt processor also a live pid that may hold the lock, which
   the script never stops). A paused project therefore fails here. A disabled label (run
   `launchctl enable gui/<uid>/<label>` first) or an unreadable `print-disabled` stops it
   before anything is written. When the load fails after the plist was replaced, the script
   names the plist and does not restore it. The shell-only
   `reload_conversation_analyzer.sh` needs no Python selection.
4. **The T0 context guard at user level.** `vnx guard install --dry-run` lists the
   Claude accounts and prints the diff per settings file; `vnx guard install` registers
   the guard in every account. `vnx guard check --require-user` (#2245) then counts only the
   user-level registration: an event that a project's own settings answer is a failure. The registration and the hook entries are described in
   `docs/operations/T0_CONTEXT_ROTATION.md`.

## When launchd jobs follow a release without a reload

A changed `.vnx-version` takes effect in three steps
([ADR-111](../governance/decisions/ADR-111-launchd-jobs-follow-a-release.md), section 7):

1. **The merge is the approval.** The gate judges the new pin in the PR.
2. **The pin becomes active** when the registered checkout of the project is fast-forwarded to
   that merge.
3. **Each job follows at its next start.** A run in progress ends on its old tree.

`vnx gate` names this as its last line on a PR that changes the `.vnx-version` in the repo root.

A job whose plist carries a version path still needs a reload (step 3 of the operator actions
above). That changes only after the migration round that ADR-111 describes.

## Rollback procedure

### Migrations in release v1.16.0

Release 1.16.0 has no migration to run: no new migration file and no `user_version` change
(`runtime_coordination.db` stays at 39, `quality_intelligence.db` at 37). The first `vnx merge-result run`
makes one new table, `merge_result_runs`. Release 1.15.1 in between had no migration either. The steps are
under "What you may have to do" in the [1.16.0 section of the CHANGELOG](../../CHANGELOG.md): the lists of
names, the reviewers, loading the receipt processor again, Codex and Gemini, proposed deliverables, the end
of a builder, your own scripts, the name of a new project, and the two checks. Going back is there too.

### Migrations in release v1.15.0

Release 1.15.0 migrates no store: no new migration file, no `user_version` change
(`runtime_coordination.db` stays at 39, `quality_intelligence.db` at 37) and no table or
column change. What a re-pin to 1.14.0 does to the approval ledger, the ledger of agent turns
and the nightly analysis is in the "Migrations and rollback" paragraphs of the
[1.15.0 section of the CHANGELOG](../../CHANGELOG.md); those paragraphs are the source
and are not copied here.

### Migrations in release v1.14.0

Release 1.14.0 migrates no store: no new migration file, no `user_version` change
(`runtime_coordination.db` stays at 39, `quality_intelligence.db` at 37) and no table or
column change. Do not re-pin to 1.13.2 once a chained receipts ledger was rotated per epoch:
1.13.2 does not read the archives. What a re-pin does to the message ledger and the standing
grants ledger is in the "Migrations and rollback" paragraphs of the
[1.14.0 section of the CHANGELOG](../../CHANGELOG.md); those paragraphs are the source
and are not copied here.

### Migrations in release v1.13.0

Release 1.13.0 migrates no store: no new migration file, no `user_version` change
(`runtime_coordination.db` stays at 39, `quality_intelligence.db` at 37) and no table or
column change. What a re-pin to 1.12.0 does is in the "Migrations and rollback" paragraph
of the [1.13.0 section of the CHANGELOG](../../CHANGELOG.md); that paragraph is the source
and is not copied here.

### Migrations in release v1.12.0

Release 1.12.0 migrates no store: no new migration file, no `user_version` change
(`runtime_coordination.db` stays at 39, `quality_intelligence.db` at 37) and no table or
column change. What a re-pin to 1.11.0 does is in the "Migrations and rollback" paragraph
of the [1.12.0 section of the CHANGELOG](../../CHANGELOG.md); that paragraph is the source
and is not copied here.

### Migrations in release v1.11.0

Release 1.11.0 migrates no store: no migration file, no `user_version` change
(`runtime_coordination.db` stays at 39, `quality_intelligence.db` at 37) and no table or
column change. What a re-pin to 1.10.1 does is in the "Migrations and rollback" paragraph
of the [1.11.0 section of the CHANGELOG](../../CHANGELOG.md); that paragraph is the source
and is not copied here.

### Migrations in release v1.10.0

Release 1.10.0 migrates one store, `runtime_coordination.db`: migration 0039 adds the table
`deliverable_dependencies` (user_version 38 to 39), and the config store adds two audit
columns without a version stamp. What a re-pin to 1.9.1 leaves behind is in the "Migrations
and rollback" paragraph of the [1.10.0 section of the CHANGELOG](../../CHANGELOG.md); that
paragraph is the source and is not copied here.

### Migrations in release v1.9.0

Release 1.9.0 migrates two stores: `runtime_coordination.db` (migration 0038) and
`quality_intelligence.db`. The migrations, the way back and what is not established as safe
when a pin moves back to 1.8.0 are in the "Migrations and rollback" paragraph of the
[1.9.0 section of the CHANGELOG](../../CHANGELOG.md). That paragraph is the source; it is not
copied here.

### Migrations 0036 and 0037 (release v1.8.0)

Release 1.8.0 ships two migrations on the `deliverables` view of
`runtime_coordination.db`, neither with a data change on the way up. `0036`
(`scripts/lib/migrations/apply_0036.py`) makes `withdrawn` a terminal derived status and
stamps `user_version` 36. `0037` (`apply_0037.py`) makes a base whose own row ended
`expired` derive `done` when the round named in `metadata_json.superseded_by` is
`completed`, and stamps `user_version` 37.

Moving a project's pin back from 1.8.0 to 1.7.6 is not established as safe on a store
that already sits at 36 or 37. Release 1.7.6 knows no `withdrawn` state, and its
`schema_manifest` holds one deliverables view for every version up to 35. Revert with the
1.8.0 tree before the pin goes back: `apply_0037.revert_migration(db_path)` (v37 to v36,
no row changes), then `apply_0036.revert_migration(db_path)` (v36 to v35; each
`withdrawn` dispatch becomes `expired` with a `deliverable_withdrawn_reverted` event,
after a `state_mutation` receipt in the `t0_receipts.ndjson` beside the database). Expect
a `superseded` base to read `failed` again after the 0037 revert. What 1.7.6 does with a store at 36 or
37 is read from its code, not run.

### System-level rollback (all projects)

Re-point the `current` symlink to a previous version:

```bash
# List installed versions
ls ~/.vnx-system/versions/

# Re-point current to a previous version
ln -sfn ~/.vnx-system/versions/<previous-version> ~/.vnx-system/current
```

Or re-run the installer with the previous version:

```bash
bash install-central.sh --version <previous-version>
```

Projects without a `.vnx-version` pin will automatically use the rolled-back `current`.

### Per-project rollback

If only one project has issues after cutover, roll back its pin without touching other projects:

```bash
cd /path/to/your-project

# Revert to previous version pin
echo '<previous-version>' > .vnx-version

# Verify doctor passes on the old version
vnx doctor
```

This leaves all other projects on their current pins unaffected.

### Emergency unblock (without new install)

If you need to unblock a project immediately and can't wait for a code fix:

```bash
# Manually write the install-mode marker (triggers central detection)
echo "central" > ~/.vnx-system/versions/<version>/.vnx-install-mode

# Then run doctor from project dir — should detect project root correctly
cd /path/to/your-project && vnx doctor
```

This is a historical workaround for installs that predate the automatic marker
write in `clone_version()` (pre-1.0.0-rc5); every version currently installable
writes the marker automatically.

## Pre-fix contamination cleanup

Historical: applies only to installs from before the path resolver fix
(pre-1.0.0-rc5). If you ran `vnx init` on one of those, runtime data may have
been written to `~/.vnx-system/versions/<version>/.vnx-data/` instead of your
project.

**Check:**

```bash
ls ~/.vnx-system/versions/*/'.vnx-data/' 2>/dev/null
```

**Clean:**

```bash
# Back up contaminated data (receipts, DB snapshots) before removing
VERSION_DIR=~/.vnx-system/versions/<version>  # adjust to your version

cp -r "$VERSION_DIR/.vnx-data" /tmp/central-vnx-data-backup-$(date +%Y%m%d)

# Remove the contamination
rm -rf "$VERSION_DIR/.vnx-data"
rm -rf "$VERSION_DIR/.claude"
rm -rf "$VERSION_DIR/.vnx-intelligence"

# Verify clean
ls "$VERSION_DIR/.vnx-data" 2>/dev/null && echo "FAIL: still contaminated" || echo "clean"
```

After cleanup, run `vnx init` from each project directory to initialize clean runtime state in the correct location.

## Troubleshooting

### Doctor FAIL: Runtime root missing or points to VNX_HOME

**Symptom:**

```
[FAIL] path: Runtime root missing: /Users/you/.vnx-system/versions/<version>
[FAIL] dir: Missing: VNX config (/Users/you/.vnx-system/versions/<version>/.vnx)
[FAIL] file: Missing config: /Users/you/.vnx-system/versions/<version>/.vnx/config.yml
        Fix: Run: vnx init
```

**Cause:** PROJECT_ROOT resolver is using VNX_HOME as the project root. This means either (a) the `.vnx-install-mode` marker is missing from the version dir, or (b) you're running `vnx` from inside `~/.vnx-system/...` instead of from your project directory.

**Fix:**

```bash
# Check the marker
cat ~/.vnx-system/versions/<version>/.vnx-install-mode  # must print "central"

# If missing: write it manually
echo "central" > ~/.vnx-system/versions/<version>/.vnx-install-mode

# Then run from your project dir
cd /path/to/your-project && vnx doctor
```

If the marker is present but doctor still fails, re-run `install-central.sh` to reinstall the shim (which exports `VNX_PROJECT_ROOT`):

```bash
bash install-central.sh --version <version>
```

### Doctor FAIL: Missing .claude/settings.json

**Symptom:**

```
[FAIL] settings: Missing .claude/settings.json
        Fix: Run: vnx regen-settings --full
```

The `--full` in that line is the first-init case: it applies only when there is no
`.claude/settings.json` at all. The fix below uses `--merge`, which also creates the file
when it is absent and keeps any project hooks that are present.

**Cause:** Either the project was never initialized, or a previous run wrote settings to VNX_HOME (contamination).

**Fix:**

```bash
cd /path/to/your-project

# Check if settings landed in wrong place
ls ~/.vnx-system/versions/<version>/.claude/settings.json 2>/dev/null && echo "CONTAMINATION"

# Clean up contamination if found
rm -rf ~/.vnx-system/versions/<version>/.claude

# Generate settings in correct location
vnx regen-settings --merge --dry-run
vnx regen-settings --merge
ls .claude/settings.json  # should now exist
```

### Doctor FAIL: Missing hook

**Symptom:**

```
[FAIL] hooks: Missing hook: /Users/you/.vnx-system/.../hooks/sessionstart.sh
        Fix: Run: vnx bootstrap-hooks
```

**Cause:** Same as settings — resolver pointed at VNX_HOME. After fixing the marker, hooks need to be regenerated in the project.

**Fix:**

```bash
cd /path/to/your-project && vnx bootstrap-hooks && vnx doctor
```

### regen-settings ABORT: PROJECT_ROOT equals VNX_HOME

**Symptom:**

```
[regen-settings] ABORT: PROJECT_ROOT equals VNX_HOME (/Users/you/.vnx-system/versions/...)
[regen-settings] Run from your project directory or re-run install-central.sh
```

**Cause:** You're running `vnx regen-settings` from inside `VNX_HOME` or the resolver mis-detected. This is a safety guard added in PR-4.

**Fix:**

```bash
cd /path/to/your-project && vnx regen-settings --merge
```

### Dead pin: the launchd job refuses to start, or regen-settings refuses to render

**Symptom:** A launchd job exits `78` (EX_CONFIG) with ONE stderr line, and nothing else:

```
project 'my-project' pins '1.0.9', but nothing under /Users/you/.vnx-system/versions answers it (not installed, or it escapes the versions root)
```

`vnx regen-settings` makes the same resolution and prints the same line through `ERROR:`,
then exits `1`:

```
ERROR: checkout '/path/to/your-project' pins '1.0.9', but nothing under /Users/you/.vnx-system/versions answers it (not installed, or it escapes the versions root)
```

An unregistered project, a pin that is malformed or escapes the versions root, and a
pinned tree without the script the job needs also exit `78` from the launcher, each with
one line naming what was missing. There is no fallback to another tree.

One render needs no install: when nothing under the versions root has the name of the pin,
and `vnx` runs from a git checkout whose own `VERSION` is the pinned version,
`vnx regen-settings` (and so `vnx init --operator`) renders from it and says so in one line.

**Cause:** `.vnx-version` names a version that is not installed under
`~/.vnx-system/versions/`, or the pin is not usable.

**Fix:** install the pinned version, or change the pin to an installed one:

```bash
# Install the pinned version: the release tag, so v1.0.9 for the pin 1.0.9
bash install-central.sh --version <tag>

# Or change the pin to an installed version
ls ~/.vnx-system/versions/
echo '<installed-version>' > /path/to/your-project/.vnx-version
```

The next start (launchd) or render (`regen-settings`) resolves again; a run already in
progress is not switched.

### PROJECT_ROOT mis-detection after shell env contamination

If you previously exported `VNX_PROJECT_ROOT` in your shell and it persists:

```bash
# Clear stale env var
unset VNX_PROJECT_ROOT

# The shim re-detects on each invocation and will set it correctly
cd /path/to/your-project && vnx doctor
```

### `git clone failed`

- Verify network access to the source URL
- Check the version tag exists: `git ls-remote --tags https://github.com/Vinix24/vnx-orchestration`
- Use `--source` to point to a local clone: `--source /path/to/local/vnx-orchestration`

### `Pinned version X not installed`

The shim found `.vnx-version` but that version is not in `~/.vnx-system/versions/`. Run:

```bash
bash install-central.sh --version <pin>
```

### `Insufficient disk space`

Free at least 500MB in the target parent directory. Each version install is roughly 50-100MB.

### `Python version check failed`

Install or activate Python 3.11-3.13. With pyenv:

```bash
pyenv install 3.11.9
pyenv global 3.11.9
```

### Schema bootstrap check non-zero

The install succeeded, but the new version could not build an empty store in a temporary folder.
The warning ends with the error line of that check. It is a fault in the schema (or the Python setup)
of this version, not in the store of a project: report the line, or install another version.

### Idempotency: re-running with the same version

Re-running `install-central.sh` with the same `--version` skips the clone (`already installed` message) and re-runs symlink swap and shim install. Safe to run multiple times. This is the correct way to refresh the shim after a VNX update that changes shim behavior.
