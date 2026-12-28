"""The contract of the project-questions skill that other steps lean on."""

from __future__ import annotations

from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "skills" / "project-questions" / "SKILL.md"


def test_skill_names_the_limit_the_open_block_and_the_blind_mode() -> None:
    assert SKILL.is_file(), f"{SKILL} is missing"
    text = " ".join(SKILL.read_text(encoding="utf-8").split())
    assert "**ten**" in text
    assert "plan-gate while a question is `open`" in text
    assert "Mode: questions only" in text
