"""The architect skill starts from the generated ADR index, not a hand-kept ADR list."""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL = REPO_ROOT / "skills" / "architect" / "SKILL.md"
MAPPING = REPO_ROOT / "skills" / "architect" / "references" / "_MAPPING.md"
INDEX = "docs/governance/decisions/INDEX.md"


def _step_zero() -> str:
    text = SKILL.read_text(encoding="utf-8")
    _, heading, rest = text.partition("\n## STEP 0")
    assert heading, "SKILL.md has no STEP 0 section"
    return rest.split("\n## ", 1)[0]


def test_step_zero_names_the_adr_index():
    assert INDEX in _step_zero()
    assert (REPO_ROOT / INDEX).is_file()


def test_skill_does_not_name_the_superseded_routing_adr():
    assert "ADR-010" not in SKILL.read_text(encoding="utf-8")


def test_mapping_points_at_this_repo():
    text = MAPPING.read_text(encoding="utf-8")
    assert "crawler-arch.md" not in text
    assert "preview-arch.md" not in text
    for target in (INDEX, "docs/core/DISPATCH_RULES.md"):
        assert target in text
        assert (REPO_ROOT / target).is_file()
