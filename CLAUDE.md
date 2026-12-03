<!-- VNX:BEGIN BOOTSTRAP -->
## VNX Governance

This repository is governed by **VNX Glass Box Governance**: multi-agent orchestration with a human gate at every step and an append-only NDJSON receipt per dispatch.

The mechanism is not duplicated here. How the fabric works — the single-entry dispatch door and its lanes, review gates, the horizon planning layer, state resolution, and the report contract — lives in one canonical place so it can never drift out of a project file:

- **How the fabric works:** the canonical orchestrator role, `.claude/terminals/T0/role-orchestrator.md`, kept in sync fleet-wide by `vnx role sync`.
- **Runbooks + gotchas:** the `fabric-reference` skill.
- **Dispatch mechanics (lanes, provider routing, failure modes):** `docs/core/DISPATCH_RULES.md`.

Everything above this block describes *this project*. Everything the fabric does lives in the canonical role — never copy fabric mechanism back into this file, or the copy drifts the moment the fabric changes.
<!-- VNX:END BOOTSTRAP -->

<!-- The sections below live here because this repo IS the fabric. In a consumer
     project they do NOT belong in CLAUDE.md: the report contract reaches workers
     operationally via build_directive() at dispatch time, and lane detail lives in
     the canonical role + docs/core/DISPATCH_RULES.md. They stay outside the bootstrap
     block so `vnx role sync` / re-init never propagates them into consumer files. -->

## Build rules

- No `TODO` / `FIXME` comments: finish the implementation or leave it out.
- No mock objects, placeholder data or stub implementations in shipped code. Tests patch external processes and services as the test rules require; that stays allowed and stays inside `tests/`.
- Tests go in `tests/`, never next to the source. Scripts go in `scripts/`.
- Never create `_v2`, `_fixed` or `_new` duplicate files: edit the original.
- Everything a user or another agent reads or types in this repo is English: code identifiers, file and directory names, ledger and schema fields, reason codes, CLI commands, flags and output, headings written into agent files, docs and new ADRs. Existing ADRs stay as they are (ADR-079 § 83). The Dutch fields of the inbox ledger (ADR-076) move to English in their own migration track. Operator decision 2026-11-19.

## Mandatory Report Contract

Every agent and worker writes a report when it finishes; without one the work has no receipt (report on disk → receipt processor → `t0_receipts.ndjson`). Write to the path your prompt gives you (a builder: `.vnx/report/<dispatch-id>.md`; the lane collects it). The headings are fixed by `scripts/lib/report_body_contract.py` and appended to every worker prompt.

**A dispatch report also needs an identity block, or its receipt never lands.** `validate_body()` does not require Model or Provider, but the receipt converter does (`scripts/lib/append_receipt_internals/validation.py::_validate_model_present`): a dispatch-lane report without a real Model is REFUSED at receipt-write time, even when `validate_body()` passes. Include `**Dispatch-ID**:`, `**Model**:` and `**Provider**:` bold fields (or frontmatter). The refusal is logged by `scripts/lib/report_to_receipt_converter.py` and surfaced in `health/report_to_receipt_converter.json`.

## Dispatch lanes

Everything dispatches through the single-entry door (`vnx dispatch`); calling a lane script directly is a side door. The door resolves every `claude` dispatch to `claude_headless` (`resolve_claude_lane` in `scripts/lib/dispatch_plan.py`, unconditional); `kimi`/`glm`/`deepseek` go to `provider_dispatch.py`, which refuses claude. `scripts/lib/subprocess_dispatch.py` is the terminal-pinned path of the legacy delivery route (T1-T3 always, T0 only with `VNX_ADAPTER_T0=subprocess`) and the parked rollback; it is not a door lane. Lane rule, provider strings, concurrency and failure modes: `docs/core/DISPATCH_RULES.md` §5 and §8.

<important if="working on schemas/migrations">
ADR-007 binding: every new central-DB table requires composite UNIQUE/PK over project_id.
See `docs/governance/decisions/ADR-007-multitenant-project-id-stamping.md`.
T0 must cite this explicitly in review-gate prompts.
</important>

<important if="working on review-gates or codex/kimi review providers">
Cross-vendor review split (operator decision, 2026-05-29): codex for strict diff-mode, kimi for synthesis/operational angle.
</important>

<important if="working on dispatch infrastructure or subprocess adapter">
Pool: `bin/vnx pool {status,scale,config,reap}`. No T0 role file loaded (autonomous/project-root T0)? The staging flow for a governed dispatch is `docs/core/DISPATCH_RULES.md` §12.
</important>

<important if="working on tmux delivery or session hooks">
Hard rule: Enter ALWAYS as a separate tmux keystroke — combined send-keys misses delivery.
</important>

## Path Resolution

All scripts must resolve project root via helper libraries — never hardcode paths or rely solely on env vars. Python: `scripts/lib/project_root.py`. Bash: `scripts/lib/vnx_resolve_root.sh`.

`.vnx-data/` is runtime state — never commit it. `.vnx-data/events/T{n}.ndjson` is a per-dispatch ring buffer: if the live file is empty, look in `.vnx-data/events/archive/{terminal}/` (open archives via `scripts/lib/event_store.py`). Supervisor mode: `docs/operations/UNIFIED_SUPERVISOR.md`.

<!-- Local maintainer overrides (optional, gitignored): machine-specific VNX notes live in
     ~/.claude/vnx-local.md; repo-local private notes in CLAUDE.local.md. Both load after this
     file and win on conflict. Keep secrets and absolute local paths out of this tracked file. -->
@~/.claude/vnx-local.md
