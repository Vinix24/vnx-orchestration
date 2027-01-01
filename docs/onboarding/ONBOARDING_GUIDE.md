# VNX Onboarding Guide

> From a fresh pip install to your first dispatched task, then onward to the
> repo-local operator workflow.

This guide separates the two supported command surfaces. Plain `vnx` is the
pip-installed Python CLI for user-facing essentials. Repo-local automation,
tmux orchestration, worktrees, gates, recovery, and cost reports run through
`./bin/vnx` from a cloned `vnx-orchestration` repository.

---

## Part 1: Starter Path (Pip CLI)

### Step 1: Install

Install from a checkout; [docs/QUICKSTART.md](../QUICKSTART.md#step-1-install) says why.

```bash
git clone https://github.com/Vinix24/vnx-orchestration.git
pip install -e ./vnx-orchestration
vnx version
```

The checkout also holds the repo-local operator surface of Part 2.

**Prerequisites.** VNX drives existing coding CLIs as subprocesses — it does not run models itself.
The default dispatch lane needs an **installed + authenticated `claude` CLI** on your PATH, and using
it incurs that provider's subscription/credit usage.

**Which CLI builds.** By default only `claude` builds. Codex builds too after you turn on
`VNX_CODEX_BUILDER` for your project, from a checkout of VNX:
`./bin/vnx config set VNX_CODEX_BUILDER 1 --project-id <id> --approval-id <id> --reason "<why>"`.
The dispatch door refuses `kimi` as a builder.

`vnx dispatch-agent` (Step 3) fails at spawn without one; `vnx doctor` flags this as a
`tool:worker-cli` warning.

### Step 2: Initialize a Project

```bash
mkdir -p my-vnx-project
cd my-vnx-project
vnx init
vnx doctor
vnx status
```

`vnx init` creates `.vnx/`, `.vnx-project-id`, an `agents/` scaffold, and a
resolved runtime state directory.

### Step 3: Dispatch a Built-In Role

The single-entry door checks the role against the `agents/` registry, so use a
role name from it (`research-analyst` here), not `examples/hello-world`.

```bash
export VNX_PROJECT_ROOT="$PWD"   # in your project folder, or the worker gets a worktree of the VNX checkout
vnx dispatch-agent --agent research-analyst \
  --instruction "Quick depth research: what does 'orchestration' mean in software systems? 3 bullet points."
vnx status
```

This is the literal pip happy path: install, initialize, and dispatch a
built-in role through the stable Python CLI. To define your own agent, see the
[Agent Creation Guide](../guides/AGENT_CREATION_GUIDE.md).

### Step 5: Learn the Pip Surface

```bash
vnx --help
vnx doctor --strict
vnx status --json
vnx pool --help
vnx update --dry-run
```

The full pip command set is listed once, in [Appendix A](#appendix-a-two-binaries-and-the-full-pip-cli-surface) below.

---

## Part 2: Operator Path (Repo-Local Bash CLI)

Use this path when you need the full VNX operator surface: tmux sessions,
queue promotion, gate checks, worktrees, recovery, and cost reports.

### Step 1: Clone and Install Operator Prerequisites

```bash
git clone https://github.com/Vinix24/vnx-orchestration.git
cd vnx-orchestration
brew install jq tmux fswatch
```

### Step 2: Initialize Operator Mode

```bash
./bin/vnx init --operator
./bin/vnx doctor
```

`./bin/vnx init --help` (or `-h`) prints help without changing `mode.json`,
creating runtime directories or config, or running bootstrap, including with
the legacy Bash fallback. The central-install guard still applies: run from
your project directory, not the immutable central code tree. Without help,
`init` defaults to operator mode; `--starter` and `--operator` select the mode.

### Step 3: Launch T0

```bash
./bin/vnx start
```

This opens a tmux session with a single T0 orchestrator pane, not a fixed T1-T3
grid. T1/T2/T3 workers are dispatched as ephemeral per-dispatch processes
through the single-entry door (`./bin/vnx dispatch`, the `claude_headless` lane
for claude/Opus/Sonnet), not as pre-opened panes. A terminal can opt into a
terminal-pinned worker instead with `VNX_ADAPTER_T{n}=subprocess`. See
`docs/core/DISPATCH_RULES.md` §8 for the lane mechanics.

Four settings shape the terminals. `VNX_T1_SKIP_PERMISSIONS` and `VNX_T2_SKIP_PERMISSIONS` (default
`0`): set to `1`, that terminal starts without the permission prompts of its CLI, so it acts without
asking you. `VNX_T2_PROVIDER` and `VNX_T3_PROVIDER` name the provider of terminal T2 or T3; left
empty, the worker registry decides.

### Step 4: Queue and Gate Workflow

```bash
./bin/vnx staging-list
./bin/vnx dispatch <dispatch-id>
./bin/vnx gate-check --pr <PR-ID>
```

`vnx start` binds no popup key: review and fire dispatches with the commands above.

### Step 5: Feature Worktrees

```bash
./bin/vnx new-worktree my-feature --base main
cd ../vnx-orchestration-wt-my-feature
./bin/vnx start
./bin/vnx merge-preflight my-feature
./bin/vnx finish-worktree my-feature --delete-branch
```

Worktrees get isolated runtime state so feature sessions do not overwrite the
main session.

### Step 6: Daily Operator Commands

```bash
./bin/vnx status
./bin/vnx ps
./bin/vnx cost-report
./bin/vnx recover
./bin/vnx stop
```

### Step 7: Session Intelligence

```bash
./bin/vnx analyze-sessions
./bin/vnx suggest review
./bin/vnx suggest accept 1,3,5
./bin/vnx suggest accept <ids>   # stages a dispatch with the exact diff; the T0 fires it
```

---

## Troubleshooting

### Pip CLI command not found

```bash
python3 -m pip install --upgrade vnx-orchestration
vnx version
```

A project with a `.vnx-version` pin that differs from the installed package
prints one `[vnx] this project pins VNX ...` line on stderr, with the command
that moves the pin to the package. `vnx` never writes the pin file itself.

### Operator command not found

Make sure you are in the cloned `vnx-orchestration` repository root and use the
bash entrypoint:

```bash
./bin/vnx --help
```

### `vnx doctor` reports failures

Doctor output is actionable. Common fixes:
- Missing `tmux`: `brew install tmux` (operator mode only)
- Missing `jq`: `brew install jq`
- Missing `fswatch`: `brew install fswatch` (operator mode only)

### Stale Operator State

```bash
./bin/vnx recover
./bin/vnx ps
```

---

## Next Steps

- **Example flows**: See [docs/examples/](../examples/) for realistic walkthroughs
- **Architecture**: [docs/manifesto/ARCHITECTURE.md](../manifesto/ARCHITECTURE.md)
- **Dispatch guide**: [docs/DISPATCH_GUIDE.md](../DISPATCH_GUIDE.md)
- **Limitations**: [docs/manifesto/LIMITATIONS.md](../manifesto/LIMITATIONS.md)
- **Comparisons**: [VNX vs Claude Code](../_archive/comparisons/vnx_vs_claude_code.md) | [VNX vs Frameworks](../_archive/comparisons/vnx_vs_frameworks.md)

## Appendix A: Two binaries and the full pip CLI surface

VNX ships TWO `vnx` entry-points with different scopes. This is the single
source for the pip surface; other docs link here instead of repeating the
list.

- **`vnx`** (the pip-installed Python CLI, `vnx_cli/main.py`). Full command
  set: `init`, `doctor`, `fabric-audit`, `status`, `subsystems`,
  `dispatch-agent`, `track`, `pool`, `role`, `update`, `release`, `migrate`,
  `attest`, `horizon` (alias `objective`), `deliverable`, `handoff`,
  `learning`, `dream`, `gate-check`, `pr-ready`, `worktree-release`, `version`,
  `review`, `providers`, `costs`, `guard`, `preflight`, `daily-metrics`, `msg`,
  `agents`, `action`, `receipt`.
  Run `vnx --help` for the authoritative, versioned list.
- **`./bin/vnx`** (the bash CLI in a cloned repo checkout). Operator +
  automation surface: `start`, `stop`, `new-worktree`, `finish-worktree`,
  `merge-preflight`, `staging-list`, `promote`, `gate-check`, `pr-ready`,
  `cost-report`, `recover`, `ps`, `analyze-sessions`, `regen-settings`,
  `install-shell-helper`, and more. Run from the repo root; `./bin/vnx --help`
  lists the full set.

`gate-check`, `pr-ready`, and `worktree-release` exist on **both** binaries:
same underlying machinery (`scripts/pre_merge_gate.py`, `scripts/pr_ready.py`,
`scripts/lib/worktree_release.py`), exposed on the pip CLI too (OI-1135,
OI-1389) so a consumer repo without a `bin/` directory (Mission Control,
SEOcrawler_v2, sales-copilot) can still gate and release.

This split is intentional: the pip surface is stable + minimal; the bash surface is rich + repo-local.
