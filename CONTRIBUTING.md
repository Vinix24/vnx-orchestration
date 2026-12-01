# Contributing to VNX

VNX is MIT-licensed. See [LICENSE](./LICENSE).

## Ways to contribute

You do not need to write code. Pick what fits.

- **A reproducible bug.** Open an issue with the VNX version (the `VERSION` file, or `pip show vnx-orchestration`), your OS and Python version, the exact commands, what you expected and what happened. Paste the receipt or report if the run produced one. A failure I can reproduce gets fixed first.
- **Architecture criticism.** Open a discussion or an issue. Name the claim you doubt, the file or ADR it comes from, and the evidence or the case that breaks it. [docs/MATURITY.md](docs/MATURITY.md) says which parts are shipped, opt-in or only designed.
- **A benchmark or an independent evaluation.** Describe the setup, the commands, the data and the result, so I can rerun it. Negative results are welcome.
- **A documentation fix.** Send a pull request. Docs under `docs/` follow the code ([ADR-079](docs/governance/decisions/ADR-079-documentatie-volgt-de-code.md)): if a document and the code disagree, say which one is wrong.
- **A code change.** Bug fixes with a reproduction, new tests for existing behaviour, and small improvements are welcome as pull requests. For anything larger (new features, architecture changes, provider adapters), open an issue first. This keeps scope discussions out of code review.
- **A security report.** Report it privately. See [SECURITY.md](SECURITY.md). Never open a public issue for an unpatched vulnerability.

Questions and open-ended ideas go to [GitHub Discussions](https://github.com/Vinix24/vnx-orchestration/discussions). No open issue carries the `good first issue` or `help wanted` label today. I will add them when a fitting issue exists.

## VNX coding standards

These patterns have caused real production incidents. CI enforces them.

### Atomic file writes

Write state files via a tmp-then-rename pattern, never directly:

```python
# Correct
with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False, suffix=".tmp") as f:
    json.dump(data, f)
    tmp = f.name
os.replace(tmp, target)

# Also correct: state_writer handles this
state_writer.append_locked(target, record)

# Wrong: data corruption on crash
with open(target, "w") as f:
    json.dump(data, f)
```

Reference: PR #483-486 (state_writer.append_locked), which fixed a race condition in production.

### No silent exceptions

Catching every exception and passing silently hides bugs:

```python
# Wrong: hides every error including programming mistakes
try:
    process(item)
except Exception:
    pass

# Correct: narrow the exception or log + re-raise
try:
    process(item)
except ValueError as e:
    logger.warning("Skipping invalid item: %s", e)
    raise
```

Reference: PR #479 (gate reviewer fail-loud).

To suppress the lint on a specific line where silent handling is genuinely correct, use the bare marker comment (Ruff rejects the `# noqa:` prefix form, so the lint scanner uses its own marker):

```python
except Exception:  # vnx-silent-except: <one-line reason>
    pass
```

### No Anthropic SDK imports

Claude is invoked via the CLI binary only:

```python
# Correct
subprocess.Popen(["claude", "-p", "--output-format", "stream-json"], ...)

# Wrong: violates ADR-003, risks account ban
import anthropic
client = anthropic.Anthropic()
```

Reference: ADR-003 in `docs/governance/decisions/ADR-003-oauth-only-claude-routing.md` and CI gate from PR #439.

### No TODO/FIXME in committed code

Either implement it or don't start it. Incomplete work stays on a branch.

## PR checklist

Before requesting review:

- [ ] Tests added or updated: `python3 -m pytest tests/<related>`
- [ ] `gh pr checks` shows VNX CI workflow conclusion = success
- [ ] No new TODO/FIXME in committed files
- [ ] No new `except Exception: pass` (or justified with a plain `# vnx-silent-except: <reason>` marker: NOT the `# noqa:` form, which the scanner rejects)
- [ ] No new direct `open(..., "w")` for state files without tmp-then-rename

## Run the tests locally

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install pytest pyyaml
python3 -m pytest tests/<related-file>.py -x
python3 scripts/ci/pre_push_check.py     # targeted tests plus the CI steps
```

Run the tests for the files you touched and their direct neighbours. CI sweeps the whole tree on every pull request, except the files listed in `scripts/ci/test_exclusions.txt`, so you do not need to run it all. If your change touches one of those excluded files, run that file yourself.

## CI gates

Your PR triggers the GitHub Actions in `.github/workflows/`: the pytest profiles, the ADR-003 "no Anthropic SDK" block, the lint-patterns (silent-except / atomic-write) gate, the dispatch-ID slug-match and trace-token gates, and a secret scan. Make those green.

A pull request must pass these governance checks: the ADR-003 block, the lint-patterns gate, the dispatch-ID gates, the secret scan and the pytest profiles. A change to behaviour that a document under `docs/` describes updates that document in the same pull request.

Separately, maintainer review uses adversarial LLM review gates (a codex/kimi diff-gate) as part of the local dispatch flow before merge. Those are **not** GitHub Actions that run on your PR: they are a maintainer-side step. Expect review feedback derived from them; respond by amending the PR.

**First-time contributors:** CI requires maintainer approval before running on external PRs. This is a GitHub security policy for public repos, not a manual delay.

## Development workflow

```bash
# Create a worktree for your branch
./bin/vnx new-worktree my-feature --branch feature/my-feature
cd ../your-project-wt-my-feature

# Start VNX session
./bin/vnx start

# All changes go through dispatches
# T0 creates dispatches, workers execute scoped tasks

# Pre-merge validation
./bin/vnx merge-preflight my-feature
./bin/vnx gate-check --pr PR-X

# Close worktree when done
./bin/vnx finish-worktree my-feature --delete-branch
```

All shell changes must pass `bash -n`. PRs should be 300-450 changed lines (hard cap 450, 300 or less on security, permission and auth paths).

## Where to ask

Open a GitHub issue or comment on an existing PR. Issues are the right place for design questions before writing code.
