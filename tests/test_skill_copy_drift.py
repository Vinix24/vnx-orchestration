"""OI-2221: the skill a session loads (.claude/skills) may not fall behind its source (skills) unseen."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BEHIND_LIST = "scripts/ci/skill_copy_behind.txt"


def _raise(error: OSError) -> None:
    raise error


def _is_behind(source: Path, copy: Path) -> bool:
    """True when SKILL.md is missing from *copy*, or a file that stands in both differs. A read that fails raises.

    The other files of a copy are generated and ignored by git (.gitignore): a fresh checkout has none of
    them, a folder in use has them all. So a missing one says nothing, and the list would differ per folder.
    """
    if not (copy / "SKILL.md").is_file():
        return True
    for folder, dirs, files in os.walk(source, onerror=_raise, followlinks=True):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            mine = Path(folder) / name
            theirs = copy / mine.relative_to(source)
            if theirs.is_file() and theirs.read_bytes() != mine.read_bytes():
                return True
    return False


def _drift(root: Path, listed: set[str]) -> str:
    """The message for each name the list is wrong about; empty when the list is true."""
    sources = {p.name for p in (root / "skills").iterdir() if p.is_dir() and p.name != "__pycache__"}
    # lexists: a dangling link is a copy that is behind, not a name without a copy.
    both = {n for n in sources if os.path.lexists(root / ".claude" / "skills" / n)}
    behind = {n for n in both if _is_behind(root / "skills" / n, root / ".claude" / "skills" / n)}
    problems = [
        f"{n}: .claude/skills/{n} is behind skills/{n}. Add '{n}' to {BEHIND_LIST} in the same "
        "pull request; the T0 brings the copy up to date."
        for n in sorted(behind - listed)
    ] + [f"{n}: listed, but no copy of it is behind. Take '{n}' out of {BEHIND_LIST}." for n in sorted(listed - behind)]
    if problems:
        problems.append(f"({len(sources - both)} name(s) stand only in skills/, which is no error)")
    return "\n".join(problems)


def _listed(path: Path) -> set[str]:
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line and not line.startswith("#")}


def test_the_list_says_which_copies_are_behind():
    problems = _drift(ROOT, _listed(ROOT / BEHIND_LIST))
    assert not problems, "\n" + problems


def _tree(tmp_path: Path, source: dict[str, str], copy: dict[str, str]) -> Path:
    for base, files in (("skills/a", source), (".claude/skills/a", copy)):
        for name, text in files.items():
            path = tmp_path / base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    return tmp_path


SAME = {"SKILL.md": "x"}


@pytest.mark.parametrize(
    "source, copy, listed, expected",
    [
        (SAME, SAME, set(), ""),
        (SAME, {"SKILL.md": "y"}, set(), "Add 'a' to"),
        (SAME, {"SKILL.md": "y"}, {"a"}, ""),
        (SAME, SAME, {"a"}, "Take 'a' out"),
        ({**SAME, "references/new.md": "n"}, SAME, set(), ""),
        ({**SAME, "references/r.md": "n"}, {**SAME, "references/r.md": "o"}, set(), "Add 'a' to"),
        ({**SAME, "references/r.md": "n"}, {"references/r.md": "n"}, set(), "Add 'a' to"),
        (SAME, {**SAME, "own.md": "o"}, set(), ""),
        (SAME, SAME, {"gone"}, "Take 'gone' out"),
    ],
    ids=["equal", "differs", "differs-listed", "equal-listed", "only-in-source", "reference-differs", "no-skill-file",
         "extra-in-copy", "unknown-name"],
)
def test_drift(tmp_path, source, copy, listed, expected):
    problems = _drift(_tree(tmp_path, source, copy), listed)
    assert expected in problems if expected else problems == ""


@pytest.mark.parametrize("target, behind", [("../../skills/a", False), ("../../skills/nowhere", True)])
def test_symlinked_copy(tmp_path, target, behind):
    root = _tree(tmp_path, SAME, {})
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / ".claude" / "skills" / "a").symlink_to(target)
    assert bool(_drift(root, set())) is behind


def test_names_in_one_folder_only_are_counted_not_refused(tmp_path):
    root = _tree(tmp_path, SAME, {"SKILL.md": "y"})
    (root / "skills" / "source-only").mkdir()
    (root / ".claude" / "skills" / "copy-only").mkdir()
    assert _drift(root, {"a"}) == ""
    assert "(1 name(s) stand only in skills/" in _drift(root, set())
