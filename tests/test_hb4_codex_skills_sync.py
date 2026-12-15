"""HB-4: the T0 skills are linked into the codex skills dir from their sources."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import codex_skills_sync as css

REPO_SKILLS = ("t0-orchestrator", "planner", "fabric-reference", "horizon")
CONFIG_SKILLS = ("kickoff", "rotate", "build-log", "daily-log", "goal-prompting")


def _skill(parent: Path, name: str) -> Path:
    path = parent / name
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(f"canon {name}\n")
    return path


@pytest.fixture
def world(tmp_path):
    repo = tmp_path / "repo"
    config = tmp_path / "claude-config"
    codex = tmp_path / "codex-home"
    sources = {n: _skill(repo / "skills", n) for n in REPO_SKILLS}
    sources["panel"] = _skill(repo / ".claude" / "skills", "panel")
    sources.update({n: _skill(config / "skills", n) for n in CONFIG_SKILLS})
    env = {
        "CODEX_HOME": str(codex),
        "CLAUDE_CONFIG_DIR": str(config),
        "HOME": str(tmp_path / "home"),
    }

    def run(command: str) -> int:
        return css.main([command], env=env, repo_root=repo)

    return {"repo": repo, "config": config, "codex": codex,
            "skills": codex / "skills", "sources": sources, "env": env, "run": run}


@pytest.fixture
def synced(world):
    assert world["run"]("sync") == 0
    return world


def _relink(path: Path, destination: Path) -> None:
    path.unlink()
    path.symlink_to(destination)


def test_skill_set_is_the_ten_names(world):
    assert sorted(css.T0_SKILLS) == sorted(world["sources"])


def test_all_three_source_kinds_get_an_absolute_link(synced):
    for name, source in synced["sources"].items():
        link = synced["skills"] / name
        assert link.is_symlink()
        assert os.readlink(link) == str(source)
        assert os.path.isabs(os.readlink(link))


def test_source_precedence(world):
    _skill(world["repo"] / ".claude" / "skills", "planner")
    _skill(world["config"] / "skills", "planner")
    assert world["run"]("sync") == 0
    assert os.readlink(world["skills"] / "planner") == str(world["sources"]["planner"])


def test_home_fallbacks(world, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude").symlink_to(world["config"])
    assert css.main(["sync"], env={"HOME": str(home)}, repo_root=world["repo"]) == 0
    assert (home / ".codex" / "skills" / "kickoff" / "SKILL.md").is_file()


def test_no_home_and_no_override_fails(world, capsys):
    assert css.main(["check"], env={}, repo_root=world["repo"]) == 2
    assert "nor HOME" in capsys.readouterr().err


def test_stale_copy_dir_moves_to_backup(world):
    stale = world["skills"] / "planner"
    (stale / "refs").mkdir(parents=True)
    (stale / "SKILL.md").write_text("old copy\n")
    (stale / "refs" / "note.md").write_text("kept\n")
    assert world["run"]("sync") == 0
    backups = list(world["codex"].glob("skills-backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "planner" / "SKILL.md").read_text() == "old copy\n"
    assert (backups[0] / "planner" / "refs" / "note.md").read_text() == "kept\n"
    assert stale.is_symlink()
    assert (stale / "SKILL.md").read_text() == "canon planner\n"


def test_stale_plain_file_moves_to_backup(world):
    world["skills"].mkdir(parents=True)
    (world["skills"] / "horizon").write_text("a file\n")
    assert world["run"]("sync") == 0
    (backup,) = world["codex"].glob("skills-backup-*")
    assert (backup / "horizon").read_text() == "a file\n"


def test_existing_backup_dir_is_not_reused(world, monkeypatch):
    class Frozen:
        @staticmethod
        def now(tz):
            from datetime import datetime
            return datetime(2026, 1, 2, 3, 4, 5, tzinfo=tz)

    monkeypatch.setattr(css, "datetime", Frozen)
    earlier = world["codex"] / "skills-backup-20260102T030405Z"
    (earlier / "planner").mkdir(parents=True)
    (world["skills"] / "planner").mkdir(parents=True)
    assert world["run"]("sync") == 0
    assert list((earlier / "planner").iterdir()) == []
    assert (world["codex"] / "skills-backup-20260102T030405Z-2" / "planner").is_dir()


def test_wrong_target_is_replaced_and_unrelated_entries_survive(synced, tmp_path):
    other = _skill(tmp_path, "elsewhere")
    _relink(synced["skills"] / "rotate", other)
    (synced["skills"] / "my-own").mkdir()
    (synced["skills"] / "my-link").symlink_to(tmp_path / "nowhere")
    assert synced["run"]("sync") == 0
    assert os.readlink(synced["skills"] / "rotate") == str(synced["sources"]["rotate"])
    assert (other / "SKILL.md").read_text() == "canon elsewhere\n"
    assert (synced["skills"] / "my-own").is_dir()
    assert os.readlink(synced["skills"] / "my-link") == str(tmp_path / "nowhere")


def test_dangling_link_is_replaced(synced, tmp_path):
    _relink(synced["skills"] / "panel", tmp_path / "gone")
    assert synced["run"]("sync") == 0
    assert os.readlink(synced["skills"] / "panel") == str(synced["sources"]["panel"])


def test_second_sync_is_a_noop(synced):
    def snapshot():
        return {p.name: (os.lstat(p).st_ino, os.readlink(p))
                for p in synced["skills"].iterdir()}

    before = snapshot()
    assert synced["run"]("sync") == 0
    assert snapshot() == before
    assert list(synced["codex"].glob("skills-backup-*")) == []


def test_relative_link_to_the_right_source_is_left_alone(synced):
    link = synced["skills"] / "horizon"
    relative = os.path.relpath(synced["sources"]["horizon"], synced["skills"])
    _relink(link, Path(relative))
    assert synced["run"]("sync") == 0
    assert os.readlink(link) == relative


def test_check_all_current(synced, capsys):
    capsys.readouterr()
    assert synced["run"]("check") == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{n}: current" for n in css.T0_SKILLS
    ]


@pytest.mark.parametrize(
    "state", ["missing", "stale-copy", "wrong-target", "dangling", "missing-source"]
)
def test_check_states_exit_nonzero(synced, tmp_path, capsys, state):
    link = synced["skills"] / "kickoff"
    if state == "missing":
        link.unlink()
    elif state == "stale-copy":
        link.unlink()
        link.mkdir()
    elif state == "wrong-target":
        _relink(link, _skill(tmp_path, "other"))
    elif state == "dangling":
        _relink(link, tmp_path / "gone")
    else:
        (synced["sources"]["kickoff"] / "SKILL.md").unlink()
    capsys.readouterr()
    assert synced["run"]("check") == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 10
    assert f"kickoff: {state}" in lines
    assert sum(line.endswith(": current") for line in lines) == 9


def test_check_writes_nothing(world):
    assert world["run"]("check") == 1
    assert not world["codex"].exists()


def test_sync_with_missing_source_fails_and_leaves_the_target(world):
    (world["sources"]["rotate"] / "SKILL.md").unlink()
    stale = world["skills"] / "rotate"
    stale.mkdir(parents=True)
    assert world["run"]("sync") == 1
    assert stale.is_dir() and not stale.is_symlink()


def test_unreadable_source_is_an_error_not_missing_source(synced, monkeypatch, capsys):
    real_stat = os.stat

    def denied(path, *args, **kwargs):
        if str(path).endswith("kickoff/SKILL.md"):
            raise PermissionError(13, "denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(css.os, "stat", denied)
    capsys.readouterr()
    assert synced["run"]("check") == 1
    captured = capsys.readouterr()
    assert "kickoff: error:" in captured.err
    assert "missing-source" not in captured.out
    assert synced["run"]("sync") == 1


def test_failed_replace_restores_the_copy(world, monkeypatch, capsys):
    stale = world["skills"] / "planner"
    stale.mkdir(parents=True)
    (stale / "SKILL.md").write_text("old copy\n")
    real_replace = os.replace

    def failing(src, dst, *args, **kwargs):
        if Path(dst) == stale:
            raise OSError("replace failed")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(css.os, "replace", failing)
    assert world["run"]("sync") == 1
    assert "planner: error: replace failed" in capsys.readouterr().err
    assert not stale.is_symlink()
    assert (stale / "SKILL.md").read_text() == "old copy\n"
    assert not list(world["skills"].glob("*.tmp-*"))


def test_skills_dir_that_is_a_source_dir_is_not_moved(world):
    world["codex"].mkdir()
    world["skills"].symlink_to(world["config"] / "skills")
    assert world["run"]("sync") == 1
    source = world["sources"]["kickoff"]
    assert source.is_dir() and not source.is_symlink()
    assert (source / "SKILL.md").read_text() == "canon kickoff\n"
