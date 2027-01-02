"""A shipped tree with the modes of an installed release, and what a project copy must allow."""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path


def lock(tree: Path) -> None:
    """Folders 555, files 444, ``*.sh`` 555."""
    for path in [*tree.rglob("*"), tree]:
        if not path.is_symlink():
            path.chmod(0o555 if path.is_dir() or path.suffix == ".sh" else 0o444)


def unlock(tree: Path) -> None:
    for path in [tree, *tree.rglob("*")]:
        if not path.is_symlink():
            path.chmod(path.stat().st_mode | stat.S_IWUSR)


def modes(tree: Path) -> dict:
    return {str(p): stat.S_IMODE(os.lstat(p).st_mode) for p in [tree, *tree.rglob("*")]}


def read_only(tree: Path) -> list:
    return [path for path, mode in modes(tree).items() if not mode & stat.S_IWUSR]


def checkout_gives_the_other_text(project: Path, skill_file: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              cwd=project, check=True, capture_output=True, text=True).stdout

    relative = str(skill_file.relative_to(project))
    shipped = skill_file.read_text()
    git("init", "-q", "-b", "one")
    git("add", "-f", relative)
    git("commit", "-qm", "one")
    git("checkout", "-qb", "two")
    skill_file.write_text("other text\n")
    git("commit", "-qam", "two")
    for branch, text in (("one", shipped), ("two", "other text\n")):
        git("checkout", "-q", branch)
        assert skill_file.read_text() == text
        assert git("status", "--porcelain", "--untracked-files=no") == ""
