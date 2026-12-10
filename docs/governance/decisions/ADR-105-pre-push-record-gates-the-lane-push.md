# ADR-105 - A red pre-push record gates the lane's push

**Status:** Accepted 2026-12-09 (track `ci-red-rounds-prevented`, R3, dispatches `dlv-346eaf437c27` and `dlv-c510baa8f64d`).
**Date:** 2026-12-09
**Cross-refs:** ADR-100 decisions 1 and 3; R1 (#3156), which defined the `pre_push_command` key in `.vnx/config.yml` (not ADR-079); #3332; OI-3217 to OI-3222.

## Context

`scripts/ci/pre_push_check.py` runs what CI runs, but nothing called it, so red PRs still reached CI. The lane publishes outside the builder sandbox with the operator's credentials and must never execute anything from the worktree (not pytest, not a conftest, not `pre_push_command`, which the builder can edit).

## Decision

1. The builder runs the check inside the sandbox with `--record .vnx/report/<dispatch_id>.pre-push.json`. The worker footer renders the whole command: the fabric's absolute script path, and an interpreter that has pytest (the check runs pytest with its own `sys.executable`). That is the project's review interpreter as `gate_runner.resolve_review_interpreter` resolves it, else the interpreter the lane runs with. The record holds `head_sha`, `tree`, `verdict` and, for red, the masked and capped (60 lines, 8 KB) output tail. The check removes any old record first and writes the new one atomically at the end, so a run that dies leaves none.
2. The record is authored by the builder and accepted as data. The lane reads it like the report (regular file, no symlink, fixed name, its own dispatch id). Only `red` on the pinned sha blocks: no push, no PR, reason `pre_push_red`, the red lines in the receipt and the report.
3. A missing, unreadable, malformed or unknown record is `not_run`; another sha or tree is `stale`; a worktree with uncommitted changes is `dirty`. These publish and are counted, never as green. `green` and `no_command` publish.
4. Outside the fabric repo the default steps do not run: only `pre_push_command`, else `no_command`.
5. The check's own run leaves no pytest cache: the default test step runs with `-p no:cacheprovider`, and `pre_push_command` gets the same through `PYTEST_ADDOPTS`, plus `PYTHONDONTWRITEBYTECODE=1`.

## Consequences

- A forged green costs no more than today: CI still runs on every PR. A forged red only stops the builder's own push. Blocking on `not_run`, `stale` or `dirty` would add no protection against a forger and would stop work on a builder that merely skipped the step.
- The share of `not_run`/`stale`/`dirty` measures whether builders follow the footer rule.
- Other files a project's `pre_push_command` leaves untracked still record `dirty`.

## Amendment 2026-12-10: red only for failures new on the head (R5, OI-3266)

The builder sandbox refuses things CI allows, so tests that are red on the base as well blocked the push.

- When pytest is red, the default `tests` step reads the failing node ids from a junit XML and reruns only those in a `git clone --shared` at the merge base of `--base` and HEAD, with the same interpreter and `ci_env()`. Paths into the head worktree are moved to the clone. The temp directory is removed on every outcome.
- A failure is `pre_existing` only when the same node id also fails on the base. With only such failures the step is green. The record lists them in `pre_existing` (masked, capped like `lines`), so a base-red test stays visible. `pre_push_command` is unchanged.
- Red, with the reason in the lines: a node id that passes, is skipped or does not exist on the base; a collection error; a crashed worker; a missing or unreadable junit XML; a pytest exit other than 1 on the head; a base copy that cannot be built; a base run that times out or exits outside 0, 1 or 5.
- Limit: the match is on the node id, not on the failure text. A test that is red on the base and now fails for a second reason is `pre_existing`; CI still runs on every PR.
