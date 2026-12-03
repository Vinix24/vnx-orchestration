"""Size ratchet for the always-loaded T0 instructions, plus the settled contradictions."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Maximum bytes per file. Later diet PRs lower these; never raise them without an operator decision.
MAX_BYTES = {
    ".claude/terminals/T0/role-orchestrator.md": 11664,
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


# Lossless check of the role cut (diet PR 3): every section moved out of the role lands under
# this heading in this file. Copy of the "moved:" rows of the inventory's Lossless check table.
MOVED_TO = [
    ("docs/core/DISPATCH_RULES.md", "### 2.6 The seven review invariants"),
    ("docs/core/DISPATCH_RULES.md", "## 13. Open outcomes"),
    ("docs/core/DISPATCH_RULES.md", "### 13.1 `live_work` in `t0_index.json`"),
    ("skills/fabric-reference/SKILL.md", "### T0 state files"),
    ("skills/fabric-reference/SKILL.md", "### Store (ADR-026)"),
    ("skills/fabric-reference/SKILL.md", "### Elastic worker pool (ADR-018)"),
    ("skills/fabric-reference/SKILL.md", "### Horizon object model, rollup and seeding"),
    ("skills/fabric-reference/SKILL.md", "## Runbook: stale leases"),
    ("skills/fabric-reference/SKILL.md", "## Runbook: crash recovery and the role-file load check"),
    ("docs/operations/T0_RUNBOOKS.md", "### 10.1 Cluster naming convention"),
    ("docs/operations/T0_RUNBOOKS.md", "### 10.2 Convergence patterns"),
    ("docs/operations/T0_RUNBOOKS.md", "7. Intelligence pipeline opt-in flags"),
]


@pytest.mark.parametrize("rel,heading", MOVED_TO)
def test_moved_role_section_has_a_home(rel, heading):
    lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()
    assert any(line.startswith(heading) for line in lines), f"{rel} lost {heading!r}"


@pytest.mark.parametrize("pointer", ["DISPATCH_RULES §2.6", "DISPATCH_RULES §13.1", "`docs/operations/T0_RUNBOOKS.md` §10", "`fabric-reference`"])
def test_role_points_at_the_moved_text(pointer):
    assert pointer in ROLE.read_text()
