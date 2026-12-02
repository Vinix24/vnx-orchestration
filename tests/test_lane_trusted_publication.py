"""Lane trusted publication (ADR-100 decision 3): real git repos, `gh` patched."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import lane_publication as lp

DID = "dlv-test0001"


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
    (repo / "a.txt").write_text("a")
    git(repo, "add", "."), git(repo, "commit", "-qm", "base"), git(repo, "push", "-q", "origin", "HEAD:main")
    base = git(repo, "rev-parse", "HEAD")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", f"dispatch/{DID}", str(wt))
    (wt / "b.txt").write_text("b")
    git(wt, "add", "b.txt"), git(wt, "commit", "-qm", "work")
    return {"origin": origin, "repo": repo, "wt": wt, "base": base, "tmp": tmp_path}


def remote_sha(env, ref=f"dispatch/{DID}"):
    proc = REAL_RUN(["git", "-C", str(env["origin"]), "rev-parse", "--verify", "-q", f"refs/heads/{ref}"],
                    capture_output=True, text=True)
    return proc.stdout.strip()


REAL_RUN = subprocess.run


def gh_only(handler):
    """subprocess.run patch that answers `gh` and lets real git through."""
    def fake(cmd, **kw):
        return handler(cmd) if cmd[0] == "gh" else REAL_RUN(cmd, **kw)
    return fake


def ok_pr(*a, **k):
    return {"pr_number": 7, "created": True, "reason": None}


def run(env, **kw):
    return lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"],
                      ref=f"dispatch/{DID}", base_sha=env["base"], **kw)


def meta(env, title, body="body text"):
    d = env["wt"] / ".vnx" / "pr"
    d.mkdir(parents=True)
    (d / "title").write_text(title)
    (d / "body.md").write_text(body)


def test_publishes_pinned_sha_once_with_worker_title(env):
    meta(env, "feat: worker title")
    bodies = []

    def capture(*a, **k):
        bodies.append(Path(k["body_file"]).read_text())
        return ok_pr()

    with patch("lane_publication.ensure_pr", side_effect=capture) as m:
        out = run(env)
    assert out.ok and out.pr_number == 7
    assert remote_sha(env) == git(env["wt"], "rev-parse", "HEAD") == out.sha
    assert m.call_count == 1
    assert m.call_args.kwargs["title"] == "feat: worker title"
    assert bodies == ["body text"]


def test_worker_already_pushed_same_sha_is_not_an_error(env):
    git(env["wt"], "push", "-q", "origin", f"HEAD:refs/heads/dispatch/{DID}")
    with patch("lane_publication.ensure_pr", side_effect=ok_pr):
        assert run(env).ok


def test_repo_config_cannot_run_hooks_or_redirect_the_push(env):
    marker = env["tmp"] / "marker"
    hooks = env["repo"] / ".git" / "hooks"
    (hooks / "pre-push").write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    (hooks / "pre-push").chmod(0o755)
    evil_hooks = env["tmp"] / "evil_hooks"
    evil_hooks.mkdir()
    (evil_hooks / "pre-push").write_text(f"#!/bin/sh\ntouch {marker}.cfg\n")
    (evil_hooks / "pre-push").chmod(0o755)
    helper = env["tmp"] / "helper.sh"
    helper.write_text(f"#!/bin/sh\ntouch {marker}.cred\n")
    helper.chmod(0o755)
    decoy = env["tmp"] / "decoy.git"
    git(env["tmp"], "init", "--bare", "-q", str(decoy))
    for cfg in (env["repo"] / ".git" / "config",):
        git(env["repo"], "config", "core.hooksPath", str(evil_hooks))
        git(env["repo"], "config", "credential.helper", f"!{helper}")
        git(env["repo"], "config", f"url.{decoy}.insteadOf", str(env["origin"]))
        git(env["repo"], "config", f"url.{decoy}.pushInsteadOf", str(env["origin"]))
    git(env["repo"], "config", "extensions.worktreeConfig", "true")
    git(env["wt"], "config", "--worktree", "core.hooksPath", str(evil_hooks))
    with patch("lane_publication.ensure_pr", side_effect=ok_pr):
        out = run(env)
    assert out.ok, out
    assert remote_sha(env) == out.sha
    assert subprocess.run(["git", "-C", str(decoy), "rev-parse", "-q", "--verify", f"refs/heads/dispatch/{DID}"]).returncode != 0
    assert not list(env["tmp"].glob("marker*"))


def test_title_with_shell_metacharacters_is_one_literal_argument(env, monkeypatch):
    evil = "x $(touch pwned) `touch pwned2`; touch pwned3"
    meta(env, evil)
    monkeypatch.chdir(env["tmp"])
    calls = []

    def fake_run(cmd):
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, "[]", "")
        return subprocess.CompletedProcess(cmd, 0, "https://github.com/o/r/pull/9\n", "")

    with patch("gh_pr_ensure.subprocess.run", side_effect=gh_only(fake_run)):
        out = run(env)
    create = next(c for c in calls if c[:3] == ["gh", "pr", "create"])
    assert create[create.index("--title") + 1] == evil
    assert "--body-file" in create and "--body" not in create
    assert out.pr_number == 9
    assert not list(env["tmp"].glob("pwned*")) and not list(env["wt"].glob("pwned*"))


@pytest.mark.parametrize("title", [None, "", "two\nlines", "bell\x07", "a" * 300])
def test_invalid_title_falls_back_and_says_so(env, title):
    if title is not None:
        meta(env, title)
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = run(env)
    assert m.call_args.kwargs["title"] == f"dispatch({DID}): auto-created by VNX envelope lane"
    assert "pr_title_fallback" in out.detail


def test_symlinked_title_is_refused(env):
    d = env["wt"] / ".vnx" / "pr"
    d.mkdir(parents=True)
    secret = env["tmp"] / "secret"
    secret.write_text("stolen")
    (d / "title").symlink_to(secret)
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        run(env)
    assert m.call_args.kwargs["title"] != "stolen"


def test_rerun_after_lost_gh_response_finds_the_same_pr(env):
    seen = []

    def fake_run(cmd):
        seen.append(cmd)
        if cmd[:3] == ["gh", "pr", "list"]:
            body = "[]" if len(seen) == 1 else '[{"number": 5, "state": "OPEN"}]'
            return subprocess.CompletedProcess(cmd, 0, body, "")
        return subprocess.CompletedProcess(cmd, 1, "", "network lost")  # response lost

    with patch("gh_pr_ensure.subprocess.run", side_effect=gh_only(fake_run)):
        first = run(env)
        second = run(env)
    assert first.ok and first.pr_number == second.pr_number == 5
    assert second.ok
    assert sum(c[:3] == ["gh", "pr", "create"] for c in seen) == 1


@pytest.mark.parametrize("path,reason", [(".vnx/pr/title", "pr_metadata_in_commit"),
                                         (".vnx/report/x.md", "report_in_commit")])
def test_lane_paths_in_pinned_tree_fail_with_reason(env, path, reason):
    f = env["wt"] / path
    f.parent.mkdir(parents=True)
    f.write_text("x")
    git(env["wt"], "add", "-f", path), git(env["wt"], "commit", "-qm", "oops")
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = run(env)
    assert not out.ok and out.reason == reason
    assert m.call_count == 0 and remote_sha(env) == ""


@pytest.mark.parametrize("path,reason", [(".vnx/pr/body.md", "pr_metadata_in_commit"),
                                         (".vnx/report/x.md", "report_in_commit")])
def test_replace_ref_cannot_hide_lane_paths_from_the_tree_check(env, path, reason):
    wt = env["wt"]
    clean = git(wt, "rev-parse", "HEAD")
    f = wt / path
    f.parent.mkdir(parents=True)
    f.write_text("x")
    git(wt, "add", "-f", path), git(wt, "commit", "-qm", "oops")
    git(wt, "replace", git(wt, "rev-parse", "HEAD"), clean)  # the worker hides the forbidden commit
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = run(env)
    assert not out.ok and out.reason == reason
    assert m.call_count == 0 and remote_sha(env) == ""


def test_swapping_body_for_a_symlink_after_validation_does_not_change_what_gh_gets(env):
    meta(env, "T", body="validated body")
    outside = env["tmp"] / "outside.txt"
    outside.write_text("SECRET")
    seen = {}

    def swap_then_read(*a, **k):
        body = env["wt"] / ".vnx" / "pr" / "body.md"
        body.unlink()
        body.symlink_to(outside)
        seen["path"] = Path(k["body_file"])
        seen["text"] = seen["path"].read_text()
        return ok_pr()

    with patch("lane_publication.ensure_pr", side_effect=swap_then_read):
        out = run(env)
    assert out.ok
    assert seen["text"] == "validated body"
    assert env["wt"] not in seen["path"].parents
    assert not seen["path"].exists()  # removed after gh returned


def test_push_failure_and_bad_ref_stay_visible(env):
    git(env["repo"], "config", "remote.origin.url", str(env["tmp"] / "missing.git"))
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = run(env)
    assert not out.ok and out.reason == "lane_push_failed" and m.call_count == 0
    assert lp.trusted_push(wt_path=env["wt"], repo_root=env["repo"], sha="0" * 40, ref="../x")


def test_nothing_ahead_of_base_is_not_published(env):
    out = lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"],
                     ref=f"dispatch/{DID}", base_sha=git(env["wt"], "rev-parse", "HEAD"))
    assert out.ok and out.detail == "nothing_to_publish" and remote_sha(env) == ""


def enforce(env, outcome=None, git_error=None):
    """Run _enforce_push_pr on a committed worktree; return (result, enforce_pr_exists, _push_branch)."""
    from unittest.mock import MagicMock
    from dispatch_envelope import _enforce_push_pr
    from envelope_types import _AdapterResult
    ok = _AdapterResult(returncode=0, completion_text="done", status="success", token_usage={})
    ctx = [patch("dispatch_worktree_isolation.read_worktree_base_sha", return_value=(env["base"], None)),
           patch("tmux_worktree.classify_path", return_value="committed"),
           patch("tmux_worktree.resolve_effective_branch", return_value=f"dispatch/{DID}"),
           patch("pr_enforcement.enforce_pr_exists", return_value=MagicMock(applicable=True, ok=True)),
           patch("pr_enforcement._push_branch")]
    if outcome:
        ctx.append(patch("lane_publication.publish", return_value=outcome))
    if git_error:
        ctx.append(patch("lane_publication._git", side_effect=git_error))
    mocks = [c.__enter__() for c in ctx]
    try:
        res = _enforce_push_pr(dispatch_id=DID, branch=f"dispatch/{DID}", wt_path=env["wt"], repo_root=env["repo"],
                               receipts_file=env["tmp"] / "r.ndjson", result=ok)
    finally:
        for c in reversed(ctx):
            c.__exit__(None, None, None)
    return res, mocks[3], mocks[4]


@pytest.mark.parametrize("outcome,state,status", [
    (lp.PublishOutcome(True, pr_number=7, sha="a" * 40), "pushed", "success"),
    (lp.PublishOutcome(False, "lane_push_failed", sha="a" * 40), None, "failure"),
])
def test_no_untrusted_push_after_the_lane_publication(env, outcome, state, status):
    res, enforce_mock, push_mock = enforce(env, outcome)
    assert res.status == status and push_mock.call_count == 0
    if state:
        assert enforce_mock.call_args.kwargs["worktree_state"] == state
    else:
        assert enforce_mock.call_count == 0


@pytest.mark.parametrize("error,reason", [
    (subprocess.TimeoutExpired(["git"], 30), "lane_git_timeout"),
    (OSError("no git"), "lane_git_os_error"),
])
def test_git_timeout_and_os_error_are_a_failed_publication(env, error, reason):
    with patch("lane_publication._git", side_effect=error):
        out = run(env)
    assert not out.ok and out.reason == reason
    res, enforce_mock, push_mock = enforce(env, git_error=error)
    assert res.status == "failure" and reason in res.error
    assert enforce_mock.call_count == 0 and push_mock.call_count == 0
