# ADR-105 - A red pre-push record gates the lane's push

**Status:** Proposed 2026-12-09 (track `ci-red-rounds-prevented`, R3, dispatch `dlv-346eaf437c27`).
**Date:** 2026-12-09
**Cross-refs:** ADR-100 decisions 1 and 3, R1 (#3156, defines `pre_push_command` in `.vnx/config.yml`), OI-3217 to OI-3222.

## Context

`scripts/ci/pre_push_check.py` runs what CI runs, but nothing called it, so red PRs still reached CI. The lane publishes outside the builder sandbox with the operator's credentials and must never execute anything from the worktree (not pytest, not a conftest, not `pre_push_command`, which the builder can edit).

## Decision

1. The builder runs the check inside the sandbox with `--record .vnx/report/<dispatch_id>.pre-push.json` (the footer names the fabric's absolute script path). The record holds `head_sha`, `tree`, `verdict` and, for red, the masked and capped (60 lines, 8 KB) output tail. The check removes any old record first and writes the new one atomically at the end, so a run that dies leaves none.
2. The lane reads the record as data, like the report (regular file, no symlink, fixed name, its own dispatch id). Only `red` on the pinned sha blocks: no push, no PR, reason `pre_push_red`, the red lines in the receipt and the report.
3. Missing, unreadable, malformed or unknown record is `not_run`; another sha or tree is `stale`; a worktree with uncommitted changes is `dirty`. These publish and are recorded, never counted as green. `green` and `no_command` publish.
4. Outside the fabric repo the default steps do not run: only `pre_push_command`, else `no_command`.

## Consequences

- A forged green costs no more than today: CI still runs on every PR. A forged red only stops the builder's own push.
- The share of `not_run`/`stale`/`dirty` measures whether builders follow the footer rule.
