"""The contract of the project-questions skill that other steps lean on."""

from __future__ import annotations

from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "skills" / "project-questions" / "SKILL.md"


def _skill_text() -> str:
    assert SKILL.is_file(), f"{SKILL} is missing"
    return SKILL.read_text(encoding="utf-8")


def test_skill_names_the_limit_the_open_block_and_the_blind_mode() -> None:
    text = " ".join(_skill_text().split())
    assert "**ten**" in text
    assert "plan-gate while a question is `open`" in text
    assert "Mode: questions only" in text


def test_skill_stays_short_with_at_most_twelve_angles() -> None:
    lines = _skill_text().splitlines()
    assert len(lines) < 150
    table = [line for line in lines if line.startswith("|")]
    assert table[:1] == ["| Angle | Look in the spec for | A missing answer costs |"]
    assert 0 < len(table) - 2 <= 12, "header and separator are not angles"
