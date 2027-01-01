<div align="center">

# VNX Orchestration

### Governed agentic coding

AI agents implement. Deterministic gates, evidence and a human decide what reaches `main`.<br/>
VNX runs Claude Code, Codex and other coding CLIs in parallel, has a second model review each change on the exact commit, and writes a receipt for every dispatch.

[![Release](https://img.shields.io/github/v/tag/Vinix24/vnx-orchestration?label=release&color=1f6feb)](CHANGELOG.md)
&nbsp;[![PyPI](https://img.shields.io/pypi/v/vnx-orchestration?color=1f6feb)](https://pypi.org/project/vnx-orchestration/)
&nbsp;[![License: MIT](https://img.shields.io/github/license/Vinix24/vnx-orchestration?color=2ea043)](LICENSE)
&nbsp;[![Stars](https://img.shields.io/github/stars/Vinix24/vnx-orchestration?logo=github)](https://github.com/Vinix24/vnx-orchestration/stargazers)

**[Quickstart](#quickstart) · [Architecture](#architecture) · [Contribute](#contribute) · [Docs](docs/) · [Blog](https://vincentvandeth.nl) · [Changelog](CHANGELOG.md)**

</div>

## The problem

AI coding agents write code fast. Fast code is not the same as good software.

Once several agents work in one codebase, nobody coordinates them. Nobody checks that a task is really done. Two agents can change the same code in conflicting ways. Reviewing all of it by hand makes you the bottleneck. Skipping review means the agents decide what ships.

VNX takes a different route. I do not ask the agents to govern themselves. I put an engineering system around them. The models reason, plan and write code. Deterministic checks enforce the rules. A human approves what runs.

## Why VNX

<table>
<tr><td width="34%"><b>Uses the CLIs you already have</b></td><td>VNX drives <code>claude</code>, <code>codex</code>, <code>gemini</code> and <code>kimi</code> as they are. No vendor SDK. Claude Code and Codex run on the subscriptions logged in on your machine, not on per-call API credit.</td></tr>
<tr><td><b>A second opinion by default</b></td><td>Before a change merges, a second model reads the diff and CI runs. The default reviewers are Codex and DeepSeek. A high-risk change needs both to pass on the exact commit. By default no reviewer reads a build of its own model.</td></tr>
<tr><td><b>Read before it leaves</b></td><td>What VNX sends to GitHub is read for secrets first. With your own list of private names, names are checked too, by default before a push to a public repository.</td></tr>
<tr><td><b>A receipt for every dispatch</b></td><td>Each dispatch leaves an append-only receipt: what was asked, which model did it and how it ended. The central ledger of my projects held 74,898 receipts on 22 November 2026. The hash chain exists but is off by default per project, so the ledger is a trail you can read back, not a tamper-proof record.</td></tr>
<tr><td><b>Each worker gets its own branch</b></td><td>Every worker runs in its own git worktree and branch, so several can run at once. Unfinished work is kept, not wiped. No time limit ends a Claude builder: it is stopped when it is proven to hang, or when you cancel it.</td></tr>
<tr><td><b>You decide what runs</b></td><td>A plan can be reviewed by several models before anything is built. That review is advisory by default and blocking when you switch it on. More autonomy is a per-project setting.</td></tr>
<tr><td><b>The right model per task</b></td><td>For example: Sonnet builds, Opus takes the harder builds, Codex reviews. The build model is one line in the dispatch.</td></tr>
</table>

## Works with

| CLI or model | Builds | Reviews | Billing |
|---|:---:|:---:|---|
| **Claude Code** (Opus, Sonnet) | yes | yes | your Claude subscription |
| **Codex CLI** | off by default, you switch it on | yes, default first reviewer | your ChatGPT subscription |
| **Gemini CLI** | no, analysis only | no | your Google plan or credits |
| **Kimi CLI** (K2, K3) | no | no, plan reviews only | your Kimi subscription |
| **DeepSeek V4 family**, inside Claude Code with your own key | no | yes, default second reviewer | your DeepSeek key |
| **GLM 5 family**, via OpenRouter | no | when you pick it | API credit |
| **Any other model on OpenRouter** | no, text calls only | no | OpenRouter credit |
| **Ollama**, local | no, local text tasks only | no | free, inference stays on your machine |

A builder runs in a sandbox, and that sandbox exists on macOS only today.

Details per provider: [docs/core/PROVIDER_LANES.md](docs/core/PROVIDER_LANES.md).

## Quickstart

You need macOS, because the sandbox a builder runs in exists only there today. You also need Python 3.11 to 3.13, a git repo with a GitHub remote, `gh` logged in, and a logged-in `claude` CLI, the builder unless you switch Codex on.

`pip install vnx-orchestration` can start a dispatch from the first version after 1.16.0. Until that version is out, install from a checkout.

```bash
git clone https://github.com/Vinix24/vnx-orchestration.git
pip install -e ./vnx-orchestration
cd /path/to/your/repo       # your own project, not the checkout
export VNX_PROJECT_ROOT="$PWD"   # or the worker gets a worktree of the VNX checkout
vnx init                    # inside your repo; `vnx migrate` only after an upgrade, or when init says so
vnx doctor                  # says what is missing and which command goes on
vnx dispatch-agent --agent research-analyst \
  --instruction "Summarise what this repo does in three bullets."
```

The worker runs in its own worktree and opens a pull request. It leaves a report and a receipt you can read back. Without a visible Claude login no builder starts, and the refusal names the command that renews it.

## Day to day

`vnx` is the pip CLI. `./bin/vnx` is the operator CLI in a checkout of this repository; run it from your project folder by its full path.

| You want to | Command |
|---|---|
| See what runs | `vnx status` |
| Read how a dispatch ended | `vnx receipt show <dispatch-id>` |
| Check a pull request before merging | `vnx pr-ready <pr>` |
| Stop a running Claude builder | `./bin/vnx dispatch cancel <id> --reason "<text>"` |
| Let an accepted pull request wait for CI and reviews by itself | `./bin/vnx pr-carry start <pr> --dispatch-id <id> --head <commit>` |
| Test a pull request together with the newest main | `./bin/vnx merge-result run <pr>` |
| See which agents wait for you | `vnx agents` |
| Send a message to another agent role (off until you turn it on) | `vnx msg send --help` |

`pr-carry` does not merge unless you turn that on. The merge door asks for a merge-result test only after you set it to do so. Both settings are in [docs/DOCS_INDEX.md](docs/DOCS_INDEX.md#for-users).

[docs/QUICKSTART.md](docs/QUICKSTART.md) shows how to read both, plus the two things that trip up a fresh project.

## Architecture

The direction is an engineering control plane around the models:

```mermaid
flowchart TD
    H[Human authority<br/>Intent, strategy, approval] --> T[Orchestration<br/>Planning and decomposition]
    T --> CP
    subgraph CP[Control plane: architectural direction]
      D[Dispatch contracts] --- R[Model routing]
      G[Review gates] --- E[Evidence and receipts]
      M[Merge enforcement] --- S[State management]
    end
    CP --> C[Claude Code]
    CP --> X[Codex]
    CP --> O[Other models]
```

*This is a direction, not a finished system. Some scheduling and coordination still live in the T0 orchestrator and in operator scripts, not in the fabric. [docs/MATURITY.md](docs/MATURITY.md) lists what works today.*

### How a goal becomes a merge

```mermaid
flowchart LR
    you([You]) -->|goal| plan[Orchestrator<br/>plans the work]
    plan --> pgate{Plan review<br/>optional}
    pgate --> door[One entry point<br/>picks the model]
    you -.->|decide what runs| door
    door --> w1[Worker<br/>own worktree]
    door --> w2[Worker<br/>own worktree]
    w1 --> pr[Pull request<br/>+ report]
    w2 --> pr
    pr --> review{Review<br/>second model + CI}
    review -->|changes needed| door
    review -->|pass| merge{Merge check}
    merge --> main[(main)]
    door -.-> ledger[(Receipts)]
    review -.-> ledger
    merge -.-> ledger
```

1. **You set a goal.** The orchestrator breaks it into small pull requests.
2. **A plan can be reviewed** by several models before anything is built.
3. **One entry point hands out the work.** It picks the model, checks the rules, and gives each worker its own worktree.
4. **A second model reviews the result**, by default from another vendor, and CI runs. A failed review goes back as a new round.
5. **Before the merge, VNX checks** that every required reviewer passed on that exact commit. Every step writes a receipt.

The architecture in depth: [docs/core/00_VNX_ARCHITECTURE.md](docs/core/00_VNX_ARCHITECTURE.md).

## Built with VNX

I use VNX to build VNX. Measured on 2026-12-01 with the commands in the block below:

| Measure | Value |
|---|---:|
| Pull requests merged since 2026-02-01 | 3,028 |
| Pull requests merged in November 2026 | 868 |
| Test files in git | 2,132 |
| Test functions in git | 36,363 |
| Architecture decision records | 98 |

These numbers show throughput and traceability. They do not show that AI-written code is correct, or that VNX is more productive than a simpler workflow.

<details>
<summary>How I measured these</summary>

```bash
gh api -X GET search/issues -f q="repo:Vinix24/vnx-orchestration is:pr is:merged merged:>=2026-02-01" --jq .total_count
gh api -X GET search/issues -f q="repo:Vinix24/vnx-orchestration is:pr is:merged merged:2026-11-01..2026-11-30" --jq .total_count
git ls-files | grep -E '(^|/)(test_[^/]*\.py|[^/]*_test\.py)$' | wc -l
git ls-files | grep -E '(^|/)(test_[^/]*\.py|[^/]*_test\.py)$' | xargs grep -hE '^\s*(async )?def test_' | wc -l
git ls-files docs/governance/decisions | grep -c '\.md$'
```

</details>

## Open engineering problems

These are open. Some are built, some are experiments, some are planned:

- Persistent scheduling and a deterministic dispatch lifecycle.
- Worker isolation with stronger security boundaries.
- Measuring how well AI reviewers catch real defects.
- Fewer orchestration paths and less legacy code.
- Learning from operational failures with evidence.
- Measuring human effort per validated outcome.

[docs/MATURITY.md](docs/MATURITY.md) has the status per feature.

## Is VNX for you?

- You already use Claude Code and want more than one session working at once.
- You want a second model to check AI-written code before it reaches `main`.
- You need to show afterwards what an agent did and which model did it, for a client or an audit.
- You want to pick the model per task, not per tool.

## What VNX is not

| | |
|---|---|
| **Not an agent SDK** | You don't write agents in Python. VNX runs the coding CLIs you already use. |
| **Not a full security boundary** | The builder sandbox limits the commands a worker runs. The CLI itself runs as your own user. |
| **Not a compliance certificate** | You get a local, append-only trail. Certification is still your auditor's call. |
| **Not proof of correctness** | Review gates enforce process. They do not prove the code is right. |
| **Not hands-off by default** | It is built for human-gated work. You switch on more autonomy per project. |

## Status

I have used VNX every day since February 2025 to build this repo and my other products. The current release is in [`VERSION`](VERSION). What is stable, opt-in or still on paper is listed per feature in [docs/MATURITY.md](docs/MATURITY.md).

## Contribute

The open question: what should software engineering look like when agents write most of the code and humans stay accountable for the result?

You do not need to write code to help. I welcome:

- criticism of the architecture;
- failure cases I can reproduce;
- benchmarks and independent evaluations;
- alternative designs;
- documentation fixes.

Start in [GitHub Discussions](https://github.com/Vinix24/vnx-orchestration/discussions) or open an issue. [CONTRIBUTING.md](CONTRIBUTING.md) explains each kind of contribution, the local test workflow and the checks a pull request must pass. Report security problems privately, as [SECURITY.md](SECURITY.md) describes.

## Read more

- [Glass-box governance for multi-agent AI](https://vincentvandeth.nl/blog/glass-box-governance-multi-agent-ai)
- [The receipt ledger behind every AI decision](https://vincentvandeth.nl/blog/ndjson-receipt-ledger-ai-audit-trail)
- [Multi-model orchestration from a single terminal](https://vincentvandeth.nl/blog/multi-model-ai-orchestration-single-terminal)
- [Async quality gates for AI agent workflows](https://vincentvandeth.nl/blog/async-quality-gates-ai-agent-workflows)

All articles: [vincentvandeth.nl](https://vincentvandeth.nl). The full list is in [docs/README.md](docs/README.md#writing).

## License

MIT. Built on Anthropic's Claude Code. VNX adds the review gates, receipts, model routing and worktree isolation around it.
