"""check_no_tracked_claudedocs.py: a tracked claudedocs/ path fails the check."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "check_no_tracked_claudedocs.py"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / ".gitignore").write_text("claudedocs/\n")
    return tmp_path


def _run(repo: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(repo)], capture_output=True, text=True
    )


def test_tracked_file_fails_and_names_the_path(repo: Path) -> None:
    (repo / "claudedocs").mkdir()
    (repo / "claudedocs" / "note.md").write_text("x\n")
    _git(repo, "add", "-f", "claudedocs/note.md")
    res = _run(repo)
    assert res.returncode == 1
    assert "claudedocs/note.md" in res.stdout
    assert "docs/investigations/" in res.stdout


def test_ignored_untracked_file_passes(repo: Path) -> None:
    (repo / "claudedocs").mkdir()
    (repo / "claudedocs" / "note.md").write_text("x\n")
    assert _run(repo).returncode == 0


def test_nothing_there_passes(repo: Path) -> None:
    assert _run(repo).returncode == 0


def test_not_a_git_repo_is_a_failure_not_a_pass(tmp_path: Path) -> None:
    res = _run(tmp_path)
    assert res.returncode == 2
    assert "git ls-files failed" in res.stderr
