"""OI-3797: a ``wt-<name>`` tree is found where git says it is, whatever VNX_WORKTREE_ROOT says now."""
import shutil

import pytest

from test_sv2_worktree_makers import _command, _git, _setup_sh, repo  # noqa: F401  (repo: fixture)


def _root(tmp_path, name):
    parent = tmp_path / name
    parent.mkdir()
    return {"VNX_WORKTREE_ROOT": f"{parent}/{{project}}"}, parent / "sv2-test"


@pytest.fixture
def made_under_a(repo, tmp_path):
    """A tree made under root A, whose path holds a space."""
    env, root = _root(tmp_path, "root a")
    res = _setup_sh(repo, env, "create", "fp1", "main")
    assert res.returncode == 0, res.stderr
    return root.resolve() / "wt-fp1"


@pytest.fixture(params=["unset", "root_b"])
def later(request, tmp_path):
    return {} if request.param == "unset" else _root(tmp_path, "root b")[0]


def test_path_and_list_find_the_old_tree(repo, made_under_a, later):
    res = _setup_sh(repo, later, "path", "fp1")
    assert res.stdout.strip() == str(made_under_a), res.stderr
    assert f"{made_under_a}  " in _setup_sh(repo, later, "list").stdout


def test_merge_preflight_finds_the_old_tree(repo, made_under_a, later):
    res = _command(repo, later, "merge_preflight", "fp1", "--json")
    assert '"branch": "vnx/fp1"' in res.stdout, res.stderr


def test_finish_worktree_finds_the_old_tree(repo, made_under_a, later):
    res = _command(repo, later, "finish_worktree", "fp1")
    assert "Running merge preflight" in res.stdout, res.stderr
    assert "Worktree not found" not in res.stderr


def test_name_in_two_places_is_refused(repo, made_under_a, tmp_path):
    env, root_b = _root(tmp_path, "root b")
    second = root_b.resolve() / "wt-fp1"
    _git(repo, "worktree", "add", "-q", "-b", "other", str(second), "main")
    res = _setup_sh(repo, env, "path", "fp1")
    assert res.returncode != 0 and res.stdout == ""
    assert str(made_under_a) in res.stderr and str(second) in res.stderr


def test_tree_without_folder_is_no_hit(repo, made_under_a):
    shutil.rmtree(made_under_a)
    res = _setup_sh(repo, {}, "path", "fp1")
    assert res.returncode == 0 and res.stdout.strip() == f"{repo}-wt-fp1", res.stderr
    row = [line for line in _setup_sh(repo, {}, "list").stdout.splitlines() if str(made_under_a) in line]
    assert len(row) == 1 and row[0].endswith("(folder is gone)")


def test_git_failure_is_no_path(repo, tmp_path):
    (tmp_path / "not-a-repo").mkdir()
    res = _setup_sh(tmp_path / "not-a-repo", {}, "path", "fp1")
    assert res.returncode != 0 and res.stdout == ""
