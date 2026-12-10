"""proportionality_rubric.py — the T1-T8 risk classes, read from the skill.

The builder's footer reads the names here so the markdown never carries a copy.
``gate_prompt`` keeps its own reader for the review prompt; both require the
same T1-T8 / O1-O6 rows in order, so a changed table fails loudly in both.
"""

from __future__ import annotations

import re
from pathlib import Path

# Module-relative: works in the fabric checkout, an installed tree and a worktree.
_SKILL_PATH = Path(__file__).resolve().parents[2] / "skills/proportionality/SKILL.md"


class ProportionalityRubricError(RuntimeError):
    """The rubric cannot be read completely."""


def risk_classes() -> list[tuple[str, str]]:
    """Return the ``(code, name)`` pairs T1-T8; raise on an unreadable or incomplete skill."""
    try:
        source = _SKILL_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ProportionalityRubricError(f"proportionality_rubric_unavailable: {_SKILL_PATH}: {exc}") from exc
    rows = re.findall(r"^\| ([TO]\d+) — ([^|\r\n]+) \|", source, re.MULTILINE)
    names = [(code, name.strip()) for code, name in rows]
    expected = [*(f"T{i}" for i in range(1, 9)), *(f"O{i}" for i in range(1, 7))]
    if [code for code, _ in names] != expected or not all(name for _, name in names):
        raise ProportionalityRubricError(
            f"proportionality_rubric_unavailable: {_SKILL_PATH}: expected unique T1-T8 and O1-O6 names in order"
        )
    return names[:8]
