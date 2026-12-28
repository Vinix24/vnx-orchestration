# Consumer pre-push command

How a project outside the VNX repository plugs its own check into the lane. Decision: `docs/governance/decisions/ADR-105-pre-push-record-gates-the-lane-push.md`. Code: `scripts/ci/pre_push_check.py`.

## What happens

1. The worker footer tells the builder to run the fabric's `pre_push_check.py` (an absolute path, so the project needs no `scripts/` of its own) with `--record .vnx/report/<dispatch-id>.pre-push.json`, after the last commit and in the background.
2. The check runs your `pre_push_command` and nothing else. The VNX default steps (compile, lint patterns, ratchet, tests) run only in the VNX repository.
3. The lane reads the record as data and never runs anything from the worktree.

| Record | Lane |
|---|---|
| `red` on the commit being published | no push, no PR, reason `pre_push_red`; the red lines go into the receipt and the report |
| `green` | publishes |
| `no_command` | publishes. No `pre_push_command` was found, so **nothing was checked** |
| `dirty` (uncommitted or untracked files after the run) | publishes, counted, not green |
| `stale` (another commit) or `not_run` (no readable record) | publishes, counted, not green |

A red record also names a `cause` (ADR-100 A6), shown as the first red line: `sandbox_refused` (every red step, and every new test failure, shows an explicit sandbox refusal), `test_failure` (a pytest failure and no mention of a refusal) or `unknown` (all else, including a missing value). It is information for the T0 and the report reader. Every `red` blocks, whatever the cause.

CI still runs on every PR. This check only saves a red round that you could have seen before the push.

## The key

`.vnx/config.yml`, one flat line:

```yaml
pre_push_command: "<shell command>"
```

- **The file must be committed.** A builder works in a fresh git worktree, which holds only tracked files. An ignored or untracked `config.yml` gives `no_command`. If `.gitignore` ignores `.vnx/`, replace that line with `.vnx/*` followed by a negation line for `.vnx/config.yml` (the same name with a leading `!`), and commit the file.
- `pre_push_check.py --command "<shell command>"` runs that command in the place of this key; an empty value is no option.
- One line, no trailing comment. One pair of surrounding quotes is removed.
- The command runs with `/bin/sh` from the repository root.

## How the command runs

- **Inside the builder sandbox:** no network and no access to the VNX store. A test that needs either goes red for a reason CI would not show; leave it out of the command.
- **The exit code decides.** 0 is green, anything else is red. A command that runs past `VNX_PRE_PUSH_STEP_TIMEOUT` seconds (default 1800) is red with reason `timeout`.
- **Output:** stdout and stderr are shown when the command ends. A red record keeps the last 60 lines, at most 8 KB, with secrets masked. Print the failure last: `pytest` does this in its short summary.
- **Environment:** `PYTEST_ADDOPTS` gets `-p no:cacheprovider` and `PYTHONDONTWRITEBYTECODE=1` is set, so the run leaves no caches. Any other file the command leaves untracked makes the record `dirty`.
- **Interpreter:** the command does not inherit the interpreter that runs the check. Name one that has your test dependencies. A worktree has no `.venv` of its own, so use an absolute path when `python3` on `PATH` has no pytest.

## Example: sales-copilot (`src/` layout)

```yaml
pre_push_command: "PYTHONPATH=src python3 -m pytest -q -x -p no:cacheprovider tests"
```

`PYTHONPATH=src` makes the package under `src/` of this worktree importable. When `python3` has no pytest, write the project's interpreter instead, for example `PYTHONPATH=src /abs/path/to/sales-copilot/.venv/bin/python -m pytest ...`. `PYTHONPATH` comes first on `sys.path`, so the worktree's code wins over an installed copy of the main checkout.

Keeping it fast:

- `-x` stops at the first failure.
- Name a narrower path (`tests/unit`) or deselect slow markers (`-m "not slow"`) when the full run takes more than a few minutes. CI keeps running everything.
- Leave out tests that need the network, a running service or the store.

## The codex review seat

The review gate runs the PR's tests itself and does not read `pre_push_command`. For a `src/` layout set `VNX_REVIEW_PYTHONPATH` in `project_config` to the relative path, otherwise its first test run fails on the import:

```bash
vnx config set VNX_REVIEW_PYTHONPATH src --reason "src layout" --approval-id <approval-id>
```

Entries are comma-separated and relative to the gate worktree root. `VNX_REVIEW_PYTHON` names the interpreter for that seat.

## Try it

From a clean checkout of the project, with `<vnx>` the VNX install (`~/.vnx-system/current`):

```bash
python3 <vnx>/scripts/ci/pre_push_check.py --record .vnx/report/try.pre-push.json
```

The first line must read `pre-push check: running pre_push_command: ...`. `no command configured` means the key was not found.
