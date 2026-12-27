"""The lane commits what a codex builder left (ADR-100): real git, a linked worktree, no mock of git."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import lane_commit as lc  # noqa: E402

DID = "dlv-commit01"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def wt(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo, tree = tmp_path / "repo", tmp_path / "wt"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    git(repo, "config", "user.name", "Project Owner"), git(repo, "config", "user.email", "owner@example.com")
    (repo / "src").mkdir(), (repo / ".vnx").mkdir()
    for name in ("src/a.py", "src/gone.py", "src/run.sh", "other.txt", ".vnx/policy.yaml"):
        (repo / name).write_text(name)
    git(repo, "add", "."), git(repo, "commit", "-qm", "base"), git(repo, "worktree", "add", "-qb", f"dispatch/{DID}", str(tree))
    return tree


def commit(wt, scope=None, base="main", text="intro\n# feat(x): the title\n# second\n"):
    repo = wt.parent / "repo"
    inputs = lc.read_inputs(project_root=repo, wt_path=wt, instruction=text, dispatch_id=DID)
    return lc.commit_builder_work(
        inputs=inputs, project_root=repo, wt_path=wt, scope=scope, dispatch_id=DID, provider="codex", model="gpt-x",
        base_sha=base and git(repo, "rev-parse", base).strip())


def state(wt):
    files = {p: p.read_bytes() for p in wt.rglob("*") if p.is_file()}
    return git(wt, "rev-parse", "HEAD"), git(wt, "ls-files", "-s"), files


def test_one_commit_holds_the_work_and_no_hook_or_filter_ran(wt):
    repo, ran = wt.parent / "repo", wt.parent / "ran"
    for hook in ("pre-commit", "post-commit", "reference-transaction", "post-index-change"):
        path = repo / ".git" / "hooks" / hook
        path.parent.mkdir(exist_ok=True), path.write_text(f"#!/bin/sh\necho {hook} >> '{ran}'\n"), path.chmod(0o755)
    git(repo, "config", "filter.spy.clean", f"echo filter >> '{ran}'; cat")
    (wt / ".gitattributes").write_text("* filter=spy\n")
    (wt / "src/a.py").write_text("changed"), (wt / "src/gone.py").unlink(), (wt / "src/run.sh").chmod(0o755)
    odd = ["src/a b.py", "src/*", "src/line\nbreak"]
    for name in [*odd, "stray.txt", ".vnx/new"]:
        (wt / name).write_text("new")
    assert commit(wt, ["src/", ".gitattributes"]) == ["stray.txt"]
    assert not ran.exists()
    rows = git(wt, "diff-tree", "-r", "--name-status", "-z", "main", "HEAD").split("\0")[:-1]
    assert dict(zip(rows[1::2], rows[::2])) == {
        ".gitattributes": "A", "src/a.py": "M", "src/gone.py": "D", "src/run.sh": "M", **dict.fromkeys(odd, "A")}
    assert git(wt, "ls-tree", "HEAD", "src/run.sh").startswith("100755") and git(wt, "show", "HEAD:src/a.py") == "changed"
    assert git(wt, "log", "-1", "--format=%P|%an <%ae>|%cn <%ce>|%B").strip() == (
        git(wt, "rev-parse", "main").strip() + "|Project Owner <owner@example.com>" * 2
        + f"|feat(x): the title\n\nProvider: codex, model: gpt-x\n\nDispatch-ID: {DID}")
    git(repo, "config", "--unset", "filter.spy.clean")
    assert git(wt, "status", "--porcelain").splitlines() == ["?? .vnx/new", "?? stray.txt"]
    assert git(wt, "symbolic-ref", "HEAD").strip() == f"refs/heads/dispatch/{DID}"


def nested(wt):
    git(wt.parent, "clone", "-q", "repo", str(wt / "src/inner"))


@pytest.mark.parametrize("act,scope,why", [
    (lambda wt: (wt / "other.txt").write_text("x"), ["src"], "outside_scope: 'other.txt'"),
    (lambda wt: (wt / "other.txt").unlink(), ["other"], "outside_scope: 'other.txt'"),
    (lambda wt: (wt / ".vnx/policy.yaml").write_text("x"), None, "outside_scope: '.vnx/policy.yaml'"),
    (nested, None, "nested_repository: 'src/inner/'"),
    (lambda wt: git(wt, "commit", "-q", "--allow-empty", "-m", "other"), None, "head_moved"),
    (lambda wt: None, None, "no_changes"),
    (lambda wt: (wt / "src/new").write_text("x"), [], "no_changes: left out: 'src/new'"),
    (lambda wt: ((wt / "src/new").write_text("x"), Path(git(wt, "rev-parse", "--git-dir").strip(), "index.lock").touch()),
     None, "commit_git_failed: git read-tree"),
])
def test_a_refusal_changes_nothing(wt, act, scope, why):
    act(wt)
    before = state(wt)
    with pytest.raises(lc.LaneCommitRefused, match=f"^{why}"):
        commit(wt, scope)
    assert state(wt) == before


def test_a_filled_submodule_is_refused_without_running_its_git(wt):
    repo = wt.parent / "repo"
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{git(repo, 'rev-parse', 'HEAD').strip()},sub")
    git(repo, "commit", "-qm", "sub"), git(wt, "reset", "-q", "--hard", "main")
    (wt / "src/a.py").write_text("x")
    assert commit(wt) == []
    git(wt, "reset", "-q", "--hard", "main"), (wt / "sub/file").write_text("x")
    with pytest.raises(lc.LaneCommitRefused, match="nested_repository: 'sub'"):
        commit(wt)


def test_no_identity_is_refused_and_a_missing_title_falls_back(wt):
    (wt / "src/a.py").write_text("x"), commit(wt, text="no title")
    assert git(wt, "log", "-1", "--format=%s").strip() == f"dispatch({DID})"
    git(wt, "config", "--unset", "user.email")
    with pytest.raises(lc.LaneCommitRefused, match="no_identity"):
        commit(wt)


@pytest.mark.parametrize("base", [None, ""])
def test_an_unknown_base_is_refused(wt, base):
    (wt / "src/a.py").write_text("x")
    with pytest.raises(lc.LaneCommitRefused, match="base_unknown"):
        commit(wt, base=base)


def test_a_file_that_changes_during_the_commit_is_refused(wt, monkeypatch):
    real = lc._select

    def select_then_restore(*args):
        chosen = real(*args)
        (wt / "src/a.py").write_text("src/a.py")
        return chosen

    monkeypatch.setattr(lc, "_select", select_then_restore)
    (wt / "src/a.py").write_text("x")
    with pytest.raises(lc.LaneCommitRefused, match="worktree_changed"):
        commit(wt)
    assert git(wt, "rev-parse", "HEAD") == git(wt, "rev-parse", "main")
