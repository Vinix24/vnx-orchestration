"""Publication refuses a commit holding `.vnx/inputs` (ADR-100 amendment A2): real git repos."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import lane_publication as lp

DID = "dlv-inputs0001"
REF = f"dispatch/{DID}"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(origin))
    repo = tmp_path / "repo"
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text(".vnx/\n")
    git(repo, "add", ".gitignore"), git(repo, "commit", "-qm", "base")
    git(repo, "push", "-q", "origin", "HEAD:main")
    base = git(repo, "rev-parse", "HEAD")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", REF, str(wt))
    return {"origin": origin, "repo": repo, "wt": wt, "base": base, "tmp": tmp_path}


def commit_forced(env, path, *, link_to=None):
    """Commit *path* past `.gitignore`, as a regular file or as a symlink to *link_to*."""
    target = env["wt"] / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if link_to is None:
        target.write_text("earlier round report")
    else:
        target.symlink_to(link_to)
    git(env["wt"], "add", "-f", path)
    git(env["wt"], "commit", "-qm", f"add {path}")


def publish(env):
    with patch("lane_publication.ensure_pr",
               return_value={"pr_number": 7, "created": True, "reason": None}) as ensure:
        out = lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"], ref=REF,
                         base_sha=env["base"], remote_url=lp.read_remote_url(env["repo"]))
    return out, ensure


def pushed(env):
    return git(env["origin"], "for-each-ref", "--format=%(objectname)", f"refs/heads/{REF}")


def assert_refused(env, reason):
    out, ensure = publish(env)
    assert not out.ok and out.reason == reason, out
    assert ensure.call_count == 0 and pushed(env) == ""


@pytest.mark.parametrize("path", [".vnx/inputs/x.md", ".vnx/inputs/a/b.md", ".vnx/inputs"],
                         ids=["file_in_dir", "nested", "inputs_is_a_file"])
def test_inputs_in_pinned_tree_are_refused_without_a_push(env, path):
    commit_forced(env, path)
    assert_refused(env, "inputs_in_commit")


@pytest.mark.parametrize("link_to", ["../elsewhere", "/nonexistent/outside"], ids=["relative", "absolute"])
def test_inputs_as_a_symlink_is_refused_without_a_push(env, link_to):
    commit_forced(env, ".vnx/inputs", link_to=link_to)
    assert_refused(env, "inputs_in_commit")


def test_inputs_added_in_an_earlier_commit_still_in_the_tree_is_refused(env):
    commit_forced(env, ".vnx/inputs/x.md")
    (env["wt"] / "work.txt").write_text("work")
    git(env["wt"], "add", "work.txt"), git(env["wt"], "commit", "-qm", "work on top")
    assert_refused(env, "inputs_in_commit")


@pytest.mark.parametrize("path", ["work.txt", ".vnx/inputs_notes.md", ".vnx/inputsx/a.md", "docs/.vnx/inputs/a.md"])
def test_commit_without_vnx_inputs_is_published(env, path):
    commit_forced(env, path)
    out, ensure = publish(env)
    assert out.ok and out.pr_number == 7, out
    assert ensure.call_count == 1 and pushed(env) == out.sha


@pytest.mark.parametrize("path,reason", [(".vnx/report/x.md", "report_in_commit"),
                                         (".vnx/pr/title", "pr_metadata_in_commit")])
def test_other_lane_paths_keep_their_own_reason(env, path, reason):
    commit_forced(env, path)
    assert_refused(env, reason)


def test_unknown_pinned_sha_is_unreadable_not_a_pass(env):
    assert lp.check_pinned_tree(env["wt"], "0" * 40) == "pinned_tree_unreadable"
