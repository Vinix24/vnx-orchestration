# Claude CLI measurements

Behaviour of the `claude` CLI that the dispatch lanes depend on, measured per CLI version.

## Code mode

OI-3227: what `CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1` does to the PreToolUse hooks, the Bash sandbox and token use. Only the T0/operator measures: `scripts/probe_claude_code_mode.sh --append`. Each question runs as a control and with the variable (n=1). `niet gemeten: control failed` means the probe is broken and says nothing about code mode. A code-mode row that saw only a plain `Bash` call is not counted as a refusal or a block. A token row counts only when all three files have a non-error `Read` or `Bash` result (code mode: also a call with the path in `command` or `code`).

| Date | claude --version | Mode | Question | Outcome | Probe output sha256 |
|---|---|---|---|---|---|

## Lane guard

OI-3810: does a real `claude` run the spawn guard that the lane passes in `--settings`, in a project without `.claude` and in one that sets `disableAllHooks: true`? Only the T0/operator measures: `scripts/probe_lane_guard.sh --append`. Good is `blocked`, `blocked` and, for `harmless`, `not blocked`.

| Date | claude --version | Question | Outcome | Probe output sha256 |
|---|---|---|---|---|
| 2026-12-30 | 2.1.357 | no-project-settings | blocked | c86ebde5b1008f02ec4fbced9f0e830d8e0ce06254d5dec5d41d48721d031c34 |
| 2026-12-30 | 2.1.357 | project-disables-hooks | blocked | d32eae1be636327472f831e68aab9fb12885b10ed71e0466c82777ca48fd3768 |
| 2026-12-30 | 2.1.357 | harmless | not blocked | 7ef60db84ffadf14c0cd4c2282e577f89e1e120c3b5039fa28e65f559aa36a40 |

## Cell B

Cell B (track `agents-als-map-fase-1`, point 5): does `claude -p` WITHOUT `--bare` still authenticate through OAuth on the own account, or did `--bare` become the default? The subscription lane (`claude_headless`) starts `claude -p` without `--bare` and breaks if that changes.

Only the T0/operator measures: a builder cannot start `claude -p` (`scripts/hooks/pretooluse_block_raw_claude_spawn.sh`). Run `scripts/probe_claude_cli.sh --append` after every CLI update. It appends one row below.

A row counts as a measurement only when the outcome is `ja` or `nee` AND the last column holds the 64-hex sha256 of the probe output. `vnx doctor` (check `claude-cli`) WARNs when the newest row is not for the installed `claude --version`, and when that row is not a measurement. It names `scripts/probe_claude_cli.sh` as the script that re-measures.

| Date | claude --version | Cell B outcome | Probe output sha256 |
|---|---|---|---|
