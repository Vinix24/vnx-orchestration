# ADR-125 - A project carries the skills, hooks and permission rules of its own release

**Status:** Proposed 2026-12-27 (track `fleet-check-skills-hooks-permissions`, FC-0, dispatch `dlv-1e43b17611e7`). Accepted when it merges.
**Date:** 2026-12-27
**Decided by:** the T0, on the measurement of 2026-12-22 over the consumer projects. FC-1a to FC-4 build these decisions and cite them by number.
**Cross-refs:** ADR-005 (append-only ledger), ADR-007 (project id in every central table; no table here), ADR-026 (one store per project), ADR-032 (`.claude/skills` is a mixed folder, `skills.yaml` a mixed file), ADR-051 (the pin decides at run time), ADR-059 (the lane puts the skills of a role in the worktree), ADR-063 (unknown is never zero), ADR-087 (configuration layers and scope), ADR-108 (the codex layer of a T0).

**Deterministic or model.** Everything here is deterministic: name lists, byte comparison, a closed set of states, a lock and exit codes. No model judges whether a difference matters.

## Context

A version switch changes the pin of a project and nothing else. Measured on 2026-12-22 against 26 canon skills: three consumer projects each miss 2 to 8 of them per folder, and carry 9 to 18 with another text. Checked in the code of 2026-12-27:

- **Nobody runs the syncs that exist.** `vnx skills sync` and `vnx regen-settings --merge` are separate commands, and no step of a version switch calls them.
- **A mirror follows the machine.** The writers of `.agents/skills` and `.gemini/skills` look whether `codex` or `gemini` is on `PATH`, so one project gets other folders on another machine.
- **Nothing tells a leftover from a project's own skill.** `_refresh_canon_skills` keeps every name that is not canon, and counts a skill that an older release shipped as a project skill.
- **Hook ownership is a guess on a path.** `is_vnx_owned_hook` claims every command with `scripts/hooks/` in it. `merge_hooks` then replaces or drops it, also when it is the project's own script in its own `scripts/hooks/`.
- **The skill sync takes the running tree, not the pin.** `cmd_skills_sync` copies from `$VNX_HOME`. Only `regen-settings` asks `pinned_engine.py`.

## Decision

**1. A project declares its harnesses in `VNX_PROJECT_HARNESSES`.** It is a registry key with scope `project`: a comma-separated list out of `claude`, `codex` and `gemini`, default `claude`, with the normal precedence of ADR-087. It is declared and not derived, because a mirror is needed only for an interactive session of that harness, and only the project knows whether it has those.

- Receipts cannot answer it: they show codex reviews for every project. A door dispatch does not need the mirror: the lane puts the skills of the role in the worktree itself.
- One parser reads the value. An unknown name, an empty list or a list without `claude` is refused, and the message names the allowed names. `claude` is mandatory because `skill_prefix.SKILL_TREES` reads `.claude/skills` for every provider.
- `allowed_values` in the registry compares the whole value, so it cannot check a list. The write path (`config_store_db._coerce`) and every reader call the parser instead.
- Readers are strict: an unreadable store is `unmeasured` for a check and a refusal for a writer, never the default.

**2. Every writer of a mirror reads the key and stops looking at `PATH`.** The machine then no longer decides what a repository holds.

| Place today | Change |
|---|---|
| `scripts/vnx_init.py`, `bootstrap_skills` (its loop over codex and gemini) | the key instead of `shutil.which` |
| `bin/vnx`, `cmd_bootstrap_skills` (the codex and the gemini block) | the key instead of `command -v` |
| `bin/vnx`, `_skills_sync_mirrors` | the key instead of `command -v` and the existing folder; `--for` with an undeclared harness is refused |
| `install.sh`, `bootstrap_provider_skills` | the key instead of `command -v` |
| `scripts/setup_multi_model_skills.sh` | removed, also from the list in `scripts/ci/check_caller_folder.py`: no code calls it, and it links all folders without any check |

- An existing folder of an undeclared harness stays and is reported (decision 4). The fabric cannot know who still uses it.
- Not changed: `agent_skill_materialize.py` writes in a dispatch worktree and not in the project. `_pretrust_gemini` and its twin in `cmd_bootstrap_terminals` prepare the CLI of the machine, so there `PATH` is the right question.

**3. A release carries two lists of names, and they decide ownership.** On `shipped`: canon. On `retired`: a leftover that the project removes itself. On neither: `project_owned`, never touched. Without the second list, a leftover and a project's own skill look the same.

- **Where:** one file in the release tree, `templates/release_surface.json`, beside the settings template that every install already needs.
- **What:** the skills with the relative path of each of their files; the hooks with event, matcher and script path inside the engine, plus the scripts copied into `.claude/hooks/`; the `allow` and `deny` rules. Names only: the content to compare with is the release tree itself.
- **Who writes them:** a generator, in the PR that adds or drops something, and not at the release. A release PR may change only the paths of `is_release_path`, and `vnx release verify` refuses a file that is not in the tag. A check in the CI of the fabric refuses a stale file, and refuses a name that leaves `shipped` without entering `retired`. A name leaves `retired` only when it ships again.
- **The first `retired` list** comes once from the trees of the earlier release tags.
- **A release without the file** gives `unmeasured` for everything, never `equal`. An unreadable or malformed file does the same.
- A name on either list belongs to the fabric. A project that wants its own skill uses another name.
- `skills.yaml` holds the project's own registrations (ADR-032), so only its presence is checked. An extra file inside a canon skill folder is judged by the same two lists.
- A hook is matched on event and script path under an engine root, never on the text `scripts/hooks/` alone. FC-2 gives `is_vnx_owned_hook` this test, so `regen-settings`, the preflight and apply judge a hook the same way.

**4. Seven states, a closed set.** One item has one state, so two readers cannot count differently.

| State | Meaning | Deviation |
|---|---|---|
| `equal` | canon, and the same as in the pinned release | no |
| `differs` | canon, with another content, matcher or engine path | yes |
| `missing` | canon, and not in a folder or settings file that must have it | yes |
| `retired` | shipped by an earlier release, dropped since, still here | yes; the project removes it |
| `project_owned` | on neither list | no |
| `undeclared_folder` | a mirror with canon names of a harness that is not declared; its content is not compared | no, it is reported |
| `unmeasured` | no pin, no list, an unreadable file or store | neither: it is never a pass, and gives exit 2 |

- **A canon skill that a project changed on purpose is a deviation.** The way to keep it is a skill with its own name. A `.vnx-skip-sync` marker in a project folder does not change the state.
- A permission rule is a string, so it is never `differs`. A shipped `allow` rule that the project itself denies is `project_owned`: a project may be stricter than the release.

**5. The comparison is against the release that the pin names, never the newest.** A project is right when it matches what it runs. The tree comes from `pinned_engine.resolve_engine_for_checkout`, on the checkout that is measured, so a branch with a new pin is held against that new pin.

- No pin gives `SOURCE_DECLARED`, which is the running tree: that is `unmeasured`. A `PinnedEngineRefused` is `unmeasured` too.
- The running engine supplies the check, the pinned tree supplies the lists and the content. An older release therefore needs no check of its own.

**6. A check reads, and prints names and states.** It never prints the content of settings, hook commands or role files, also not on an error path, because its output lands in logs and session files.

- An error names the file and the kind of error, not the text of an exception or the stderr of a helper. A hook is shown as event and script name; a permission rule as list and position, because its text can hold a path or a value.
- A diff exists only in the dry run of apply, and goes through `secret_patterns.mask`.
- Exit 0: aligned. Exit 1: at least one deviation. Exit 2: something is `unmeasured`, also when there are deviations as well; those are still printed.
- The check over the fleet writes no file in this version. Its reader is the T0 that runs it.
- `_hook_line` and the JSON of `rollout_preflight.py` print whole hook commands today, and `_drift` in `fleet_role_drift.py` returns lines of a role file. The check takes neither output over, and FC-4 brings the hook output of the preflight under this rule.

**7. Apply writes only in the current project, and never deletes.** A command that reaches into another repository, or removes something, cannot be reviewed by the project that owns the files.

- **Refused:** the repository of the fabric (a root with `bin/vnx`, `scripts/vnx_init.py` and `skills/`), an engine install, a symlink on a path it would write, a settings file it cannot parse, and any `unmeasured` item. `_guard_not_vnx_home` covers only the central install, so FC-3 adds the first refusal.
- **What it writes:** items that are `missing` or `differs`. It leaves `retired` items, extra files, undeclared folders and folders with a `.vnx-skip-sync` marker, and names them. A shipped `deny` rule is added beside a project's `allow` rule, which stays; the harness lets `deny` win.
- **Not through the existing syncs as they are:** `cmd_skills_sync` overwrites `skills.yaml`, `_refresh_canon_skills` can remove a folder first, and `merge_hooks` drops a handler that the template no longer has.
- **Paths in hook commands** are rendered with the registered checkout of the project, not with the directory apply runs in. A command rendered in a worktree would point to a folder that is gone after the merge.
- **One lock per project:** an `flock` in the store of the project (ADR-026). A second apply that finds it taken stops at once, writes nothing and says so.
- **Order:** lock, compare, backup, state record `applying`, replace each file atomically, compare again, state record `applied`. The record names the project, the checkout, the release and the backup. It ends at `applied` only when nothing it had to write still differs. Directly before it replaces the settings, apply reads them again and stops when they changed since the comparison.
- **Backups go to the store of the project**, readable by the owner only. Today they land as `.claude/skills.bak.<time>` and `settings.json.bak.<time>` in the tracked tree, where a commit can publish them.
- **A second apply** on an aligned project writes no project file and makes no backup.
- **A crash halfway** releases the lock and leaves `applying`. A check that finds `applying` for its checkout while the lock is free reports a deviation. The same command finishes the work: it compares again, writes what still differs and keeps the first backup.

**8. A switch is complete when the main checkout is measured, not when a command ended.**

1. The new pin and the result of apply go in one PR of the project itself, so a revert takes both back.
2. After the merge, apply runs in the main checkout for the files that the project's git ignores, such as a mirror or `.claude/hooks/sessionstart.sh`; they cannot be in the PR.
3. `rollout_preflight.py` measures the main checkout. A session of each declared harness lists the skills, and a T0 starts.

- The result is a new class `alignment` in `_project_entry`. It reports and stays out of `BLOCKING_CLASSES` until every consumer project was aligned once. Then a PR adds it, with the exit 0 of each project as evidence; no code derives that moment.
- The class `hooks` blocks a rollout today and keeps doing so. This ADR does not loosen it.

**9. What this does not do.** No hook and no CI step in a consumer repository, and no writing in another project: a consumer decides itself when it changes. The skills that a project keeps in its own rules folder are not compared. Role files stay with `vnx role sync` and `fleet_role_drift.py`; `env` keys and `worker_permissions.yaml` stay with `vnx regen-settings`.

The parts that build these decisions:

| Part | Builds |
|---|---|
| FC-1a | the key `VNX_PROJECT_HARNESSES` with its parser, and every writer of a mirror (decisions 1 and 2) |
| FC-1b | `templates/release_surface.json` with its generator and CI check, and `vnx align check` for the skills of one project (decisions 3 to 6) |
| FC-2 | the hooks and the permission rules in the lists and in the check, the new test in `is_vnx_owned_hook`, and the line in `vnx doctor` (decisions 3, 4 and 6) |
| FC-3 | `vnx align apply`, and the check over the fleet (decisions 6 and 7) |
| FC-4 | the class `alignment` and the hook output in `rollout_preflight.py`, and the procedure of the switch (decisions 6 and 8) |

## Consequences

- The releases of today have no lists, so every project is `unmeasured` until it pins a release with FC-1b in it.
- A project with interactive codex or gemini sessions must set the key before its first apply. Until then its mirror is an `undeclared_folder` and is no longer refreshed.
- The key lives in the store of the project and not in git. A second machine has to declare it again, or set it in the environment.
- A changed canon skill shows as a deviation until the project renames it. That is work for the project, once.
- Every PR that adds or drops a skill, a hook or a rule also regenerates the lists. A change of text does not touch them.

## The way back

FC-1b, FC-2 and FC-4 add no writer, so a plain revert is enough. After a revert of FC-1a the mirrors follow `PATH` again. A project undoes an apply by reverting its own PR, or from the backup.

## Alternatives

- **Derive the harnesses from receipts.** Rejected: every project has codex reviews, so every project would get a codex mirror that nobody opens.
- **A list of exceptions per project.** Rejected: it makes a permanent fork look aligned; a skill with its own name says the same without a list.
- **Only a fleet meter.** Rejected: the syncs exist and were not run, so a number without a safe way to repair it changes nothing.
- **A check in the CI of each project.** Rejected: it puts fabric code and a red build in repositories that did not ask for it, and that CI has neither the store nor the pinned release.
