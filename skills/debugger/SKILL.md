---
name: debugger
description: Root-cause debugging for VNX, with the repo's ADR check and its test and CI failure patterns
allowed-tools: [Read, Grep, Glob, Bash, TodoWrite, Edit]
paths: ["claudedocs/**", "scripts/**"]
---

# Debugger

Report format: `@.claude/skills/debugger/template.md`. A fix ships with a regression test.

## Before proposing a fix

Name the ADRs in `docs/governance/decisions/` that constrain it, at least ADR-005 (NDJSON ledger), ADR-007 (composite keys over `project_id` on central tables) and ADR-024 (the door decides the lane), and check `claudedocs/` for an analogous incident. Reason: the FUT-1 chain (2026-05-28) took six codex rounds because ADR-007 was not read at design time. Do not read or quote user-global Claude memory.

## Test and CI failures

Pick by symptom; each ends in a fix, not a rerun.

- **Order dependency** (green alone, red in its CI shard; duration-based sharding shifts when a file is added): reproduce with the shard's file list in CI order, bisect with the failing file last, name the polluter and line, and restore what it changed (`sys.path`, `sys.modules`, env, cwd, module globals) in its own teardown. Regression test: the minimal pair in a subprocess.
- **Flake or deterministic**: the same test failing twice at the same run position is deterministic. When an aggregation step checks completeness, rerun the whole workflow, not only the failed jobs.
- **Interpreter mismatch**: run `py_compile` with the CI Python (a PEP 701 f-string passes 3.12, fails 3.11).
- **macOS green, Linux red**: fd numbers in a mock collide with real pipes (use high numbers); path case. A platform skip is not measured, not green.
- **Cancelled**: compare job duration with its timeout before calling it noise.
- **Writes into the checkout** (`build/`, caches) collide between tests: use `tmp_path`; when cleanup fails, name the foreign entries, do not delete them.
- **A real external CLI starts** because an env override is ignored: check the process list or the stub's log, not only the exit code.
