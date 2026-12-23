#!/usr/bin/env python3
"""A commit that arrived in a merge train finds its PR number (real git repositories)."""

import logging
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import receipt_provenance as rp  # noqa: E402
from test_provenance_registry_population import _REGISTRY_SCHEMA  # noqa: E402


@pytest.fixture
def git(tmp_path, monkeypatch):
    for key, value in {"HOME": str(tmp_path), "GIT_CONFIG_GLOBAL": "/dev/null",
                       "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t",
                       "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                       "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(key, value)

    def run(*args):
        return subprocess.run(["git", "-C", str(tmp_path / "repo"), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    (tmp_path / "repo").mkdir()
    run("init", "-q", "-b", "main")
    _commit(run, "base")
    run.repo = tmp_path / "repo"
    return run


def _commit(git, message):
    git("commit", "-q", "--allow-empty", "-m", message)


def _branch(git, name, start, *dispatch_ids):
    git("checkout", "-q", "-b", name, start)
    for dispatch_id in dispatch_ids:
        _commit(git, f"feat: work\n\nDispatch-ID: {dispatch_id}")


def _merge(git, into, message, *branches):
    git("checkout", "-q", into)
    git("merge", "-q", "--no-ff", "-m", message, *branches)


def _train(git, train, member, pr, extra=""):
    head = git("rev-parse", member)[:12]
    _merge(git, train, f"train: #{pr} at {head}{extra}", member)


def _scan(git):
    conn = sqlite3.connect(":memory:")
    conn.executescript(_REGISTRY_SCHEMA)
    rp.reconcile_commit_provenance(git.repo, conn, project_id="train-test")
    return dict(conn.execute("SELECT dispatch_id, pr_number FROM provenance_registry"))


def _two_members(git):
    git("branch", "train")
    _branch(git, "a", "main", "A1", "A2")
    _branch(git, "b", "main", "B1", "B2")
    _train(git, "train", "a", 11, "\n\nDispatch-ID: TRAIN-ROW")
    _train(git, "train", "b", 12)
    _merge(git, "main", "Merge the train", "train")


def test_train_members_get_their_own_pr_and_the_train_merge_no_row(git):
    _two_members(git)
    _commit(git, "feat: squash (#13)\n\nDispatch-ID: S")
    assert _scan(git) == {"A1": 11, "A2": 11, "B1": 12, "B2": 12, "S": 13}


def test_train_number_beats_suffix_of_member_commit(git):
    git("branch", "train")
    _branch(git, "a", "main")
    _commit(git, "fix: follow-up (#999)\n\nDispatch-ID: A1")
    _train(git, "train", "a", 11)
    _merge(git, "main", "Merge the train", "train")
    assert _scan(git) == {"A1": 11}


def test_title_with_another_head_gives_no_number_and_one_warning(git, caplog):
    _branch(git, "a", "main", "A1")
    _merge(git, "main", "train: #11 at 000000000000", "a")
    assert _scan(git) == {"A1": None}
    assert [r.levelno for r in caplog.records if r.name == rp.logger.name] == [logging.WARNING]


@pytest.mark.parametrize("title", ["x train: #11 at {}", "train: #11 at {} x",
                                   'Revert "train: #11 at {}"'])
def test_title_outside_the_pattern_gives_no_number(git, title):
    _branch(git, "a", "main", "A1")
    _merge(git, "main", title.format(git("rev-parse", "a")[:12]), "a")
    assert _scan(git) == {"A1": None}


@pytest.mark.parametrize("parent_count", [1, 3])
def test_wrong_parent_count_gives_no_number(git, parent_count):
    _branch(git, "a", "main", "A1")
    title = f"train: #11 at {git('rev-parse', 'a')[:12]}"
    if parent_count == 3:
        _branch(git, "c", "main", "C1")
        _merge(git, "main", title, "a", "c")
    else:
        git("checkout", "-q", "a")
        _commit(git, title)
    assert set(_scan(git).values()) == {None}


def test_member_behind_main_does_not_claim_main_commits(git):
    _branch(git, "a", "main", "A1")
    git("checkout", "-q", "main")
    _commit(git, "feat: direct\n\nDispatch-ID: M")
    git("branch", "train")
    _train(git, "train", "a", 11)
    _merge(git, "main", "Merge the train", "train")
    assert _scan(git) == {"A1": 11, "M": None}


def test_squash_commit_under_a_rebased_member_keeps_its_number(git):
    git("branch", "train")
    _commit(git, "feat: squash (#50)\n\nDispatch-ID: S")
    _branch(git, "a", "main", "A1")
    _train(git, "train", "a", 11)
    _merge(git, "main", "Merge the train", "train")
    assert _scan(git) == {"A1": 11, "S": 50}


def test_second_train_leaves_the_first_train_its_numbers(git):
    git("branch", "train2")
    _two_members(git)
    _branch(git, "c", "train2", "C1")
    _merge(git, "c", "Merge branch 'main' into c", "main")
    _train(git, "train2", "c", 14)
    _merge(git, "main", "Merge the second train", "train2")
    assert _scan(git) == {"A1": 11, "A2": 11, "B1": 12, "B2": 12, "C1": 14}


def test_ordinary_merge_of_main_into_the_train_changes_nothing(git):
    git("branch", "train")
    _branch(git, "a", "main", "A1")
    _train(git, "train", "a", 11)
    git("checkout", "-q", "main")
    _commit(git, "feat: direct\n\nDispatch-ID: M")
    _merge(git, "train", "Merge branch 'main' into train", "main")
    _merge(git, "main", "Merge the train", "train")
    assert _scan(git) == {"A1": 11, "M": None}


@pytest.mark.parametrize("failing, expected_b", [("one-merge", 12), ("first-parent", None)])
def test_rev_list_failure_is_logged_and_the_scan_goes_on(git, monkeypatch, caplog, failing, expected_b):
    _two_members(git)
    head_a = git("rev-parse", "a")
    broken = head_a if failing == "one-merge" else "--first-parent"
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if "rev-list" in cmd and broken in cmd:
            raise subprocess.TimeoutExpired(cmd, 20)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(rp.subprocess, "run", run)
    assert _scan(git) == {"A1": None, "A2": None, "B1": expected_b, "B2": expected_b}
    assert [r.levelno for r in caplog.records if r.name == rp.logger.name] == [logging.WARNING]


def test_scan_without_train_merges_starts_one_extra_git_process(git, monkeypatch):
    _branch(git, "a", "main", "A1")
    _merge(git, "main", "Merge branch 'a'", "a")
    calls, real_run = [], subprocess.run
    monkeypatch.setattr(rp.subprocess, "run",
                        lambda cmd, *a, **k: calls.append(cmd) or real_run(cmd, *a, **k))
    assert rp._train_pr_numbers(git.repo, 300) == {}
    assert len(calls) == 1
