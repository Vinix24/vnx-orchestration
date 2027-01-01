"""OI-2221: the skill a session loads (.claude/skills) may not fall behind its source (skills) unseen."""

from __future__ import annotations

import posixpath
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BEHIND_LIST = "scripts/ci/skill_copy_behind.txt"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def _in_git(root: Path, base: str) -> dict[str, dict[str, str]]:
    """Per name under *base*: the blob id of each file, as git has it. A name that is itself a file or a link has the key "".

    Git and not the disk: the CI copies skills/ over .claude/skills before the tests run (profile-a-prelude),
    so on disk no copy is behind there. What is not in git (generated files, __pycache__) says nothing.
    """
    found: dict[str, dict[str, str]] = {}
    for entry in filter(None, _git(root, "ls-files", "-s", "-z", "--", base).split("\0")):
        meta, path = entry.split("\t", 1)
        name, _, rest = path.removeprefix(f"{base}/").partition("/")
        found.setdefault(name, {})[rest] = meta.split()[1]
    return found


def _is_behind(root: Path, name: str, source: dict[str, str], copy: dict[str, str]) -> bool:
    """True when SKILL.md is missing from *copy*, or a file that stands in both differs. A link to the source is never behind."""
    if "" in copy:
        target = _git(root, "cat-file", "blob", copy[""])
        return posixpath.normpath(posixpath.join(".claude/skills", target)) != f"skills/{name}"
    return "SKILL.md" not in copy or any(copy.get(path, blob) != blob for path, blob in source.items())


def _drift(root: Path, listed: set[str]) -> str:
    """The message for each name the list is wrong about; empty when the list is true."""
    sources = {name: files for name, files in _in_git(root, "skills").items() if "" not in files}
    copies = _in_git(root, ".claude/skills")
    both = sources.keys() & copies.keys()
    behind = {n for n in both if _is_behind(root, n, sources[n], copies[n])}
    problems = [
        f"{n}: .claude/skills/{n} is behind skills/{n}. Add '{n}' to {BEHIND_LIST} in the same "
        "pull request; the T0 brings the copy up to date."
        for n in sorted(behind - listed)
    ] + [f"{n}: listed, but no copy of it is behind. Take '{n}' out of {BEHIND_LIST}." for n in sorted(listed - behind)]
    if problems:
        problems.append(f"({len(sources.keys() - both)} name(s) stand only in skills/, which is no error)")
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
    _git(tmp_path, "init", "-q")
    return _added(tmp_path)


def _added(root: Path) -> Path:
    _git(root, "add", "-A", "-f")
    return root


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
    assert bool(_drift(_added(root), set())) is behind


def test_names_in_one_folder_only_are_counted_not_refused(tmp_path):
    root = _tree(tmp_path, SAME, {"SKILL.md": "y"})
    for base in ("skills/source-only", ".claude/skills/copy-only"):
        (root / base).mkdir()
        (root / base / "SKILL.md").write_text("x", encoding="utf-8")
    (root / "skills" / "skills.yaml").write_text("x", encoding="utf-8")
    assert _drift(_added(root), {"a"}) == ""
    assert "(1 name(s) stand only in skills/" in _drift(root, set())


def test_a_copy_that_only_the_disk_brought_up_to_date_is_still_behind(tmp_path):
    """The CI does this to the real tree before the tests run."""
    root = _tree(tmp_path, SAME, {"SKILL.md": "y"})
    (root / ".claude/skills/a/SKILL.md").write_text("x", encoding="utf-8")
    assert "Add 'a' to" in _drift(root, set())
