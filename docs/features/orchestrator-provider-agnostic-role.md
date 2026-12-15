# orchestrator-provider-agnostic-role: The same T0 role across provider CLIs

Operators can synchronize the canonical orchestrator role into the project’s T0 folder for Claude, Codex, Gemini and Kimi. Synchronization refreshes the role file and marked role blocks in that folder’s AGENTS.md and GEMINI.md; the default is a preview, and applying changes makes backups.

## How

Preview with `vnx role sync --project-dir /path/to/project`, then apply with `vnx role sync --apply --project-dir /path/to/project`. See `vnx role sync --help` for flags; the target project must already have its T0 folder.

## Project rules in the root AGENTS.md

The same command also renders the block `<!-- VNX:BEGIN PROJECT-RULES -->` … `<!-- VNX:END PROJECT-RULES -->` into the project’s root AGENTS.md from its root CLAUDE.md. A line that is only `@<path>` is inlined when the path resolves inside the repo and becomes `(not inlined: <path> is outside the repo)` otherwise. A match in `scripts/lib/secret_patterns.py`, an unreadable source or malformed markers refuse the write. Text outside the markers is kept; on the first apply to an AGENTS.md without the block, text outside other VNX blocks moves into the timestamped backup.

`vnx role drift` reports the block as `current`, `stale`, `missing` or `refused`; anything but `current` counts the project as behind.

## Modules

- [Related provider routing](../modules/provider-routing.md)
- [Related agent layout](../modules/agent-layout.md)

## Pull requests

Track closed: 2026-10-27 (UTC).

[#1057](https://github.com/Vinix24/vnx-orchestration/pull/1057).
