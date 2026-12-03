"""The backend-developer skill carries current repo rules, not the superseded ones.

Context diet PR 7 (diet-20261203-pr7): the skill no longer states the 300-450 PR limit,
the hand-made `<path>.tmp` atomic write or the activation announcement, and it names
the function-size ratchet that two repair rounds on 2026-12-03 missed.
"""
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills" / "backend-developer" / "SKILL.md"


@pytest.mark.parametrize("stale", ["300-450", "<path>.tmp", "Skill actief"])
def test_skill_drops_superseded_rule(stale):
    assert stale not in SKILL.read_text(encoding="utf-8")


def test_skill_names_the_function_size_ratchet():
    text = SKILL.read_text(encoding="utf-8")
    assert "check_function_size_ratchet" in text
    assert (REPO / "scripts" / "ci" / "check_function_size_ratchet.py").is_file()


def test_skill_frontmatter_keeps_required_keys():
    text = SKILL.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    front = text.split("---\n", 2)[1]
    for key in ("name: backend-developer", "description:", "allowed-tools:", "paths:"):
        assert key in front
