"""Size ratchet for the always-loaded T0 instructions, plus the settled contradictions."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Maximum bytes per file. Later diet PRs lower these; never raise them without an operator decision.
MAX_BYTES = {
    ".claude/terminals/T0/role-orchestrator.md": 34593,
    "CLAUDE.md": 10903,
    ".claude/terminals/T0/CLAUDE.md": 1428,
    "skills/t0-orchestrator/SKILL.md": 8108,
}

ROLE = ROOT / ".claude/terminals/T0/role-orchestrator.md"


@pytest.mark.parametrize("rel,limit", sorted(MAX_BYTES.items()))
def test_instruction_file_stays_within_budget(rel, limit):
    size = (ROOT / rel).stat().st_size
    assert size <= limit, f"{rel} is {size} bytes, limit {limit}"


def test_role_has_no_kimi_default_wording():
    assert "kimi-k3 fills in" not in ROLE.read_text()


def test_role_does_not_tell_workers_to_push_or_open_the_pr():
    text = ROLE.read_text()
    assert "PUSH to" not in text
    assert "CREATE the PR with that title yourself" not in text


def test_base_worker_leaves_the_push_to_the_lane():
    text = (ROOT / "scripts/lib/prompts/base_worker.md").read_text()
    assert "Push to branch (unless dispatch says otherwise)" not in text
    assert "the lane pushes" in text


def test_report_path_text_matches_the_lane():
    assert "Write to: `$VNX_DATA_DIR/unified_reports/<dispatch-id>.md`" not in (ROOT / "CLAUDE.md").read_text()
    t1 = (ROOT / ".claude/terminals/T1/CLAUDE.md").read_text()
    assert ".vnx-data/unified_reports/" not in t1
    assert "7. Push to the branch" not in t1


def test_decision_rules_live_in_the_skill_only():
    assert "1. risk ≤ 0.3 + success + work pending" not in ROLE.read_text()
    assert "DEFAULT     receipt valid AND work pending" in (ROOT / "skills/t0-orchestrator/SKILL.md").read_text()
