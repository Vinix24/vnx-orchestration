# VNX in 5 Minutes

This is the condensed pip-CLI happy path. For the full guide, including the
operator bash CLI (`./bin/vnx`), the two-binary split, and troubleshooting,
see [`docs/onboarding/ONBOARDING_GUIDE.md`](onboarding/ONBOARDING_GUIDE.md).

## Prerequisites

VNX does not run models itself. It drives existing coding CLIs as subprocesses
and governs the result. You need Python 3.11 to 3.13.
You need macOS: a builder runs in a sandbox, and that sandbox exists on macOS only today.
A dispatch that builds needs an installed and authenticated `claude` CLI on your
PATH, and using it incurs that provider's subscription or credit usage. No other
CLI builds unless you switch Codex on (`VNX_CODEX_BUILDER`, off by default). The
door refuses `kimi`, and refuses `gemini` for a role that may write. `codex` is the
default first reviewer. `vnx dispatch-agent` fails at spawn if no worker CLI is present.
`vnx doctor` flags this with a `tool:worker-cli` warning. A zero-key exploration
of the governance flow is not shipped, and the old replay demo was retired.

## Two binaries

There are two binaries on purpose. The pip `vnx` covers the essentials: `init`,
`migrate`, `doctor`, `status`, `dispatch-agent`, `track`, `pool`, `dream`,
`gate-check` (the same deterministic pre-merge GO/HOLD check the fabric's own CI
runs, usable without a checkout), `horizon` and `objective`, `deliverable`,
`attest`, `handoff`, `role`, `update`, `release`, `learning`, `fabric-audit`,
`subsystems`, `version`, `pr-ready`, `review`, `worktree-release`, `providers`,
`costs`, `guard`, `preflight`, `daily-metrics`, `msg`, `agents`, `action` and
`receipt`. Checkout-only operator commands live behind `./bin/vnx`: `config`,
`dispatch` (with `dispatch cancel`), `pr-carry`, `merge-result`, `grant`, `ci`,
`align`, `inbox`, `new-worktree` and the rest of the operator surface (worktree
lifecycle, snapshot and restore, staging). For those, clone the repository and run
`pip install -e .` from the checkout.

For a shared central install, measure a rollout before it happens. The
[install-central runbook](operations/install-central-runbook.md), section "Before
a rollout", covers the read-only preflight and the four classes it blocks on,
release verification, the `release:main-drift` doctor check, and the three steps
that stay manual: the release itself, the `current` flip and reloading the
launchd jobs.

## Step 1: Install

`pip install vnx-orchestration` can start a dispatch from the first version after 1.16.0;
up to and including 1.16.0 it never does. The route that works today is a checkout:

```bash
git clone https://github.com/Vinix24/vnx-orchestration.git
pip install -e ./vnx-orchestration
vnx version
```

With a checkout, run `export VNX_PROJECT_ROOT="$PWD"` in your project folder before each
`vnx dispatch-agent` session. Without it the worker gets a worktree of the VNX checkout.

## Step 2: Initialize

```bash
mkdir -p my-vnx-project
cd my-vnx-project
vnx init
vnx doctor
```

`vnx init` writes `.vnx/project.yml` once, with empty values. Fill it in and commit it, without a secret in it.
`vnx doctor` starts with four stages (`installed`, `project-ready`, `plan-ready`, `dispatch-ready`): what is missing, and
the command that goes on. The checks for a maintainer stand below them and hold no stage back. Then make the first track:
`vnx horizon add first-track 'First track' 'What is true when it is done' --plan-scope light`.

`vnx init` creates the tracked project scaffold (`.vnx/`, `.vnx-project-id`,
and `agents/`), a resolved runtime state directory and both runtime databases. Both pip and source
init reuse an existing project marker, otherwise slugify the directory basename
(or use a deterministic `vnx-<8 hex>` path hash if no valid slug exists). Source
init anchors `<data-root>/.vnx-project-id` before initializing its store; it needs
no pre-created marker or `VNX_PROJECT_ID`. An existing data marker wins over a
renamed directory. Conflicting project/data markers or store layouts refuse.
`vnx init` also writes the T0 files, skills and settings under `.claude/`, a `.vnx-version`
pin, an attestation scaffold (`.vnx-attest/`, `CODEOWNERS`) and a CI workflow under
`.github/workflows/`. On macOS it loads background jobs with launchd for this project:
the receipt processor, the review obligation runner, a ledger health check and the
cleanup of reviewed worktrees. It prepares the daily-metrics job and prints the command
that installs it. From a temporary folder or a linked worktree the jobs are skipped, with the reason.

In a new project both write `.vnx-project-id` in the project root; commit that file, so every command uses the same store.
Source init takes the id from `VNX_PROJECT_ID`, else from the registry or git remote (both may join an existing store), else from the folder name,
which it refuses when that is already a store id; then choose one with `VNX_PROJECT_ID=<id> vnx init`.
Direct store initialization still requires a project id from the database layout, a `.vnx-project-id` marker, or
`VNX_PROJECT_ID`; present sources must agree. Without a source it refuses and
asks you to run `vnx init` in the project. A failed QI tenant reconciliation
also fails initialization; correct the reported error before retrying.

## Step 3: Prepare the Project and Dispatch

A dispatch needs two things `vnx init` does not create. A fresh project trips
over both.

**A git repository.** `vnx init` does not run `git init`; outside a repository it
lists the commands as step 0 of `Next steps`. `vnx dispatch-agent` refuses a folder
without a repository, a commit or a resolvable base and names the commands, and
`vnx doctor` reports it as `project:git`.

**A GitHub-hosted `origin` remote, with `gh` authenticated.** Worktree isolation
is unconditional on the default lane, and that path calls `gh pr create` before
it records the dispatch as done. A local-only remote is not enough. The worker
still does real work, but the receipt reads `failed`.

It also needs an authenticated `claude` CLI on your PATH. `vnx doctor` flags a
missing worker CLI, and the door refuses with `claude-login-ended` when it sees no
login that works; `claude auth login` renews it.

```bash
git init -q -b main && git add -A && git commit -q -m "initial scaffold"
git remote add origin git@github.com:<you>/<repo>.git && git push -u origin main
```

You only need `vnx migrate` after an upgrade, or when `vnx init` tells you to run it.

Then dispatch one of the built-in roles. The single-entry door checks the role
against the `agents/` registry, so use a role name from it (`research-analyst`
here), not `examples/hello-world`:

```bash
vnx dispatch-agent --agent research-analyst \
  --instruction "Quick depth research: what does 'orchestration' mean in software systems? 3 bullet points."
```

No time limit ends a Claude builder. It is stopped when it has been silent for
`VNX_BUILDER_STALL_SECONDS` (default 1800) and is proven to hang, or when you run
`./bin/vnx dispatch cancel <dispatch-id> --reason "<text>"`.

Before a builder's work goes to GitHub, VNX reads it for secrets. Private names are
read from `~/.config/vnx/private-names.txt` and `~/.config/vnx/private-names.d/`,
by default for a push to a public repository (`VNX_PUBLICATION_NAME_CHECK`). A hit
stops the push.

## Step 4: Read the Result

The worker's report lands in the store's `unified_reports/<dispatch-id>.md` and
its receipt in `state/t0_receipts.ndjson`, one JSON line per dispatch. `vnx doctor`
prints this project's store root on its `state:location` line, so derive `$DATA`
from it and use that path in every command you copy.

Read the receipt from your project directory:

```bash
vnx receipt show <dispatch-id>
```

It prints one line per receipt (time, event, status) with the provider, model,
commit, branch, PR, report path and, when the status is not a success, the
reason. A field the receipt does not carry is left out. `--json` prints the
receipts unchanged. The exit code is 0 when a receipt was found, 1 when the
ledger holds none for this id, and 2 when the project or the ledger cannot be
read.

A receipt that reads `[failed]` can be correct. If `origin` is a local bare
repository and not a real GitHub remote, `gh pr create` has nothing to talk to
and the receipt records exactly that. The report and the commit are real, and the
receipt still refuses to call the dispatch done without a PR in front of it.
Point `origin` at a real GitHub remote and the same sequence ends with
`status: done`.

After a dispatch the orchestrator still records whether the outcome is accepted.
`receipt_query.py open-outcomes` lists the dispatches whose outcome still needs a
decision, and `receipt_query.py decide <dispatch-id> accept|reject --reason ...
--state-dir <state-dir>` records it. Before merging, `vnx pr-ready <PR>` shows what
the merge door will check on the PR head, and the merge itself goes through
`scripts/pr_merge.py` ([DISPATCH_RULES.md](core/DISPATCH_RULES.md) §2.1 and §13).

## Step 5: Check Status

```bash
vnx status
```

Use `vnx status --json` when you need machine-readable project state.

## Step 6: Operator Gate Check

Quality gates and the rest of the operator surface run through the
repo-local `./bin/vnx` bash CLI, from a cloned `vnx-orchestration` checkout:

```bash
./bin/vnx gate-check --pr 1
```

Before a merge, `vnx pr-ready <PR>` (also in the pip CLI) lists the required
contexts and the gate evidence on the PR's current head.

See [Onboarding Guide, Part 2](onboarding/ONBOARDING_GUIDE.md#part-2-operator-path-repo-local-bash-cli)
and [Appendix A](onboarding/ONBOARDING_GUIDE.md#appendix-a-two-binaries-and-the-full-pip-cli-surface)
for the full operator workflow and command list.

## What's Next?

- Full onboarding walkthrough: [Onboarding Guide](onboarding/ONBOARDING_GUIDE.md)
- Create your own agent: [Agent Creation Guide](guides/AGENT_CREATION_GUIDE.md)
- Full documentation: [README](../README.md)
- Architecture: [docs/manifesto/ARCHITECTURE.md](manifesto/ARCHITECTURE.md)
