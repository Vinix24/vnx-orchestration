"""Every assembled builder prompt gives one instruction for commit, push, tests and state writes."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import subprocess_dispatch  # noqa: E402
from skill_context import _inject_skill_context  # noqa: E402
from worker_footer import render_footer  # noqa: E402

BUILD_ROLES = (
    "backend-developer",
    "frontend-developer",
    "quality-engineer",
    "security-engineer",
    "system-architect",
)
DISPATCH_ID = "consistency-check"

# Mentions that agree with the footer. They are removed before the scan.
AGREEING = (
    r"(which )?the lane pushes( and opens the PR)?",
    r"do not push( yourself)?",
    r"not force push",
    r"pre-push check",
    r"git push (--force|-f)\*",
    r"not the full suite",
    r"If this dispatch creates or updates a pull request",
)
CONTRADICTIONS = {
    "push": r"\bpush",
    "open a PR": r"\b(open|create)s?\b[^.\n]*\b(PR|pull request)\b",
    "full suite": r"\b(full|existing|entire|whole)\b[^.\n]*\bsuite\b|\ball (existing )?tests\b",
    "hand-made tmp file": r"\.tmp\b",
}
FORBIDS_REMEDIATION = (
    r"do not commit anything|do not modify source|do NOT write production code|commit to source"
    r"|no code modifications|read-only role|findings report only"
)


def assemble(role: str) -> str:
    return _inject_skill_context(
        "T1", "Do the task.", role=role, dispatch_metadata={"dispatch_id": DISPATCH_ID}
    )


def violations(prompt: str) -> list[str]:
    text = prompt.replace(render_footer(DISPATCH_ID), "")
    for phrase in AGREEING:
        text = re.sub(phrase, "", text, flags=re.IGNORECASE)
    return [
        f"{name}: {line.strip()}"
        for name, pattern in CONTRADICTIONS.items()
        for line in text.splitlines()
        if re.search(pattern, line, flags=re.IGNORECASE)
    ]


@pytest.fixture(autouse=True)
def _no_intelligence(monkeypatch):
    monkeypatch.setattr(subprocess_dispatch, "_build_intelligence_section", lambda *a, **k: "")


@pytest.mark.parametrize("role", BUILD_ROLES)
def test_build_prompt_has_no_contradiction(role):
    prompt = assemble(role)
    assert render_footer(DISPATCH_ID) in prompt
    assert violations(prompt) == []


@pytest.mark.parametrize(
    "planted",
    [
        "7. Push to the branch",
        "- A branch, pushed to origin.",
        "8. Create GitHub PR if instructed",
        "- Run all existing tests before committing",
        "- Run the project's existing test suite before committing.",
        "- Write to `<path>.tmp` then `os.replace(tmp, path)`.",
    ],
)
def test_planted_contradiction_is_reported(planted):
    assert violations(f"{assemble('backend-developer')}\n{planted}")


def test_security_prompt_asks_for_a_fix_a_test_and_a_commit():
    prompt = assemble("security-engineer")
    role = prompt.split("# Role: Security Engineer", 1)[1]
    for asked in (r"\bremediate\b", r"\bregression test\b", r"\bcommit\b"):
        assert re.search(asked, role, flags=re.IGNORECASE), asked
    assert re.findall(FORBIDS_REMEDIATION, prompt, flags=re.IGNORECASE) == []


def test_security_permissions_match_worker_permissions_yaml():
    data = yaml.safe_load((ROOT / ".vnx" / "worker_permissions.yaml").read_text())
    profile = data["profiles"]["security-engineer"]
    section = assemble("security-engineer").split("## Permission Profile", 1)[1].split("\n## ", 1)[0]
    for label, key in (("Allowed tools", "allowed_tools"), ("Denied tools", "denied_tools")):
        line = re.search(rf"\*\*{label}:\*\* (.+)", section).group(1)
        assert line.split(", ") == profile[key]
    scope = section.split("**File write scope:**", 1)[1]
    assert re.findall(r"^- `(.+)`$", scope, flags=re.MULTILINE) == profile["file_write_scope"]
