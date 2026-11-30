"""Real Git regressions for project-scoped operator memory discovery (OI-3119)."""

import logging
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import operator_memory_indexer as omi


@pytest.fixture
def home(tmp_path, monkeypatch):
    directory = tmp_path.resolve() / "home"
    directory.mkdir()
    monkeypatch.setenv("HOME", str(directory))
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    return directory


@pytest.fixture
def project(tmp_path, home):
    root = tmp_path.resolve() / "main"
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    subprocess.run([
        "git", "-C", str(root), "-c", "user.name=Memory test",
        "-c", "user.email=memory@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "--quiet", "--allow-empty", "-m", "Initial commit",
    ], check=True)
    worktree = tmp_path.resolve() / "linked"
    subprocess.run([
        "git", "-C", str(root), "worktree", "add", "--quiet", "--detach", str(worktree),
    ], check=True)
    return root, worktree


def _memory_dir(home, root):
    directory = home / ".claude" / "projects" / root.as_posix().replace("/", "-") / "memory"
    directory.mkdir(parents=True)
    return directory


@pytest.mark.parametrize("implicit_cwd", [False, True])
@pytest.mark.parametrize("competing_bucket", [False, True])
def test_linked_worktree_uses_main_checkout(project, home, monkeypatch, implicit_cwd, competing_bucket):
    root, worktree = project
    expected = _memory_dir(home, root)
    # A competing worktree bucket must not win over the project's memories.
    if competing_bucket:
        _memory_dir(home, worktree)
    monkeypatch.chdir(worktree)
    result = omi._project_memory_dir() if implicit_cwd else omi._project_memory_dir(worktree)
    assert result == expected


@pytest.mark.parametrize("subfolder", ["", ".claude/terminals/T0"])
def test_main_checkout_and_terminal_share_memories(project, home, monkeypatch, subfolder):
    root, _ = project
    expected = _memory_dir(home, root)
    cwd = root / subfolder
    cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(cwd)
    assert omi._project_memory_dir() == expected


def test_explicit_cwd_wins_over_process_cwd(project, home, tmp_path, monkeypatch):
    root, worktree = project
    expected = _memory_dir(home, root)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VNX_CANONICAL_ROOT", str(tmp_path))
    assert omi._project_memory_dir(worktree) == expected


def test_outside_git_preserves_cwd_slug(home, tmp_path):
    cwd = tmp_path.resolve() / "outside"
    cwd.mkdir()
    expected = _memory_dir(home, cwd)
    assert omi._project_memory_dir(cwd) == expected


@pytest.mark.parametrize("failure", ["missing_git", "git_error"])
def test_git_failure_preserves_cwd_slug(project, home, monkeypatch, caplog, failure):
    _, worktree = project
    expected = _memory_dir(home, worktree)
    if failure == "missing_git":
        monkeypatch.setenv("PATH", str(home))
    else:
        monkeypatch.setenv("GIT_DIR", str(home / "missing.git"))
    with caplog.at_level(logging.DEBUG, logger=omi.__name__):
        assert omi._project_memory_dir(worktree) == expected
    assert "using cwd" in caplog.text
    assert str(worktree) in caplog.text


@pytest.mark.parametrize("concurrent", [False, True])
def test_missing_memory_warns_once_per_process(project, home, monkeypatch, caplog, concurrent):
    root, worktree = project
    expected = home / ".claude" / "projects" / root.as_posix().replace("/", "-") / "memory"
    monkeypatch.setattr(omi, "_MISSING_MEMORY_WARNED", False)
    with caplog.at_level(logging.WARNING, logger=omi.__name__):
        if concurrent:
            with ThreadPoolExecutor(max_workers=8) as pool:
                assert list(pool.map(omi._project_memory_dir, [worktree] * 16)) == [None] * 16
        else:
            assert omi._project_memory_dir(worktree) is None
            assert omi._project_memory_dir(root) is None
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.WARNING
    for path in (worktree, root, expected):
        assert str(path) in record.getMessage()
    # Warning suppression must never cache a miss: memories can appear later.
    _memory_dir(home, root)
    assert omi._project_memory_dir(worktree) == expected


def test_fetch_without_override_finds_worktree_memories(project, home, monkeypatch):
    root, worktree = project
    memory_dir = _memory_dir(home, root)
    (memory_dir / "backend.md").write_text(
        "---\nname: Backend lesson\ndescription: Backend dispatch guidance\n"
        "type: feedback\n---\nValidate subprocess exit codes before recording success.\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(worktree)
    memories = omi.fetch_relevant_memories("backend-developer", [], "backend dispatch")
    assert [memory.name for memory in memories] == ["Backend lesson"]


def test_fetch_without_memories_keeps_injection_available(project, monkeypatch, caplog):
    _, worktree = project
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(omi, "_MISSING_MEMORY_WARNED", False)
    with caplog.at_level(logging.WARNING, logger=omi.__name__):
        assert omi.fetch_relevant_memories("backend-developer", [], "backend dispatch") == []
        assert omi.fetch_relevant_memories("backend-developer", [], "backend dispatch") == []
    assert len(caplog.records) == 1
