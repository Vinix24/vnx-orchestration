"""Only a builder of the fabric gets the rules about the fabric's code (OI-3690, part b)."""

from pathlib import Path

import pytest

import dispatch_worktree_isolation
import skill_context

REPO = Path(__file__).resolve().parents[1]
FABRIC_ONLY = ["atomic_io", "kimi_gate", "codex_gate", "VNX_STATE_DIR"]
GENERAL = [
    "a file that others read is written atomically",
    "repair it in every place that has it",
    "a test that fails before the fix and passes after",
    "for malformed/missing/error input",
    "a Python test runs the actual function",
    'if docstring says "raises X on invalid"',
    "**No TODO/FIXME**",
    "**Null guards on string ops**",
    "retry, wait for a person, or final",
    "shows the rest and names what is missing",
    "perform exactly that action on a clean state and put the proof in the report",
    "without a reason it is an open item and not a test",
]
# The opening words of the introduction and of every rule of the checklist before the split,
# each long enough to hold the rule's own requirement.
OLD_RULES = [
    "These patterns recur in codex_gate findings. Apply preemptively.",
    "MUST use `atomic_io.atomic_write_text` / `atomic_write_json`. Never `open(path, 'w')` directly",
    "MUST acquire `fcntl.flock(fd, fcntl.LOCK_EX)` on the same lock the appenders use. Hold through atomic rename.",
    "except BrokenPipeError: return AdapterResult(status='failed', ...)`. Provider startup-failures must surface",
    "must not default to \"nothing wrong\": follow the \"Fail-closed on evidence\" block",
    "parse-and-validate functions auto-validate. If parse-only mode is needed, add `strict=True`",
    "`if v != EXPECTED: raise UnsupportedVersionError`. No silent accept.",
    "(e.g. `codex_gate`) and apply the same fix. Don't ship asymmetric handlers.",
    "(e.g. `_get_project_id()`), grep for ALL inline equivalents and replace them. Partial migration",
    "make sure code actually raises X with a test asserting it. Drift between contract and implementation",
    "check `if primary_path.resolve() != secondary_path.resolve()`. Required for any dual-write pattern.",
    "NOT ambient env (`VNX_STATE_DIR`, `_central_state_dir()`). Tests/migrations/debugging must be able",
    "per-event idempotency keys (e.g. `event_id` + `target_store`). Re-runs must not double-write.",
    "a Bash test runs the actual Bash via subprocess; a Python test runs the actual function.",
    "every bug fixed by this PR has a test that fails before the fix and passes after. Not just unit tests",
    "every new function has at least one test for malformed/missing/error input. Crashing > silently-succeeding.",
    "`pytest <test files> -x` succeeds. Don't commit if any test red.",
    "every modified `.sh` file must pass syntax check.",
    "full implementation only. If something's not done, escalate, don't comment.",
]


def _prompt(monkeypatch, root: Path) -> str:
    monkeypatch.setattr(dispatch_worktree_isolation, "resolve_consumer_project_root", lambda: root)
    monkeypatch.setattr("subprocess_dispatch._build_intelligence_section", lambda *a, **k: "")
    return skill_context._inject_skill_context("T1", "Do the work.", "backend-developer")


def test_other_project_gets_the_general_rules_and_none_of_the_fabric(monkeypatch, tmp_path):
    prompt = _prompt(monkeypatch, tmp_path)
    # The prompt names scripts by resolved absolute path, and that folder name is not a rule.
    rules = prompt.replace(str(REPO), "")
    assert [word for word in FABRIC_ONLY if word in rules] == []
    assert [rule for rule in GENERAL if rule not in prompt] == []


def test_fabric_keeps_every_old_rule(monkeypatch):
    prompt = _prompt(monkeypatch, REPO)
    assert [rule for rule in OLD_RULES if rule not in prompt] == []
    assert [rule for rule in GENERAL if rule not in prompt] == []
