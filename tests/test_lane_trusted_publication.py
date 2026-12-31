"""Lane trusted publication (ADR-100 decision 3): real git repos, `gh` patched."""
from __future__ import annotations

import json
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
    # S11: the publication record needs a project id and the lane's occupancy claim.
    monkeypatch.setenv("VNX_PROJECT_ID", "lane-pub-test")
    import dispatch_worktree_isolation as dwi
    dwi._acquire_occupancy(DID, wt, repo)
    yield {"origin": origin, "repo": repo, "wt": wt, "base": base, "tmp": tmp_path}
    dwi._release_occupancy(wt)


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
    if "remote_url" not in kw:
        kw["remote_url"] = lp.read_remote_url(env["repo"])
    return lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"],
                      ref=f"dispatch/{DID}", base_sha=env["base"], **kw)


AUTO_TITLE = f"dispatch({DID}): auto-created by VNX envelope lane"
CHILD = """
import builtins, json, os, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import lane_publication as lp
import dispatch_worktree_isolation as dwi
wt = Path(sys.argv[2]); opened = []
dwi._acquire_occupancy(sys.argv[3], wt, Path(sys.argv[4]))  # the child is the lane: it holds the claim
real_open, real_osopen = builtins.open, os.open
def spy_open(f, *a, **k):
    opened.append(str(f)); return real_open(f, *a, **k)
def spy_osopen(f, *a, **k):
    opened.append(str(f)); return real_osopen(f, *a, **k)
seen = {}
def fake_ensure(ref, root, **k):
    seen.update(k); return {"pr_number": 7, "created": True, "reason": None}
builtins.open, os.open = spy_open, spy_osopen
with patch("lane_publication.ensure_pr", side_effect=fake_ensure):
    out = lp.publish(dispatch_id=sys.argv[3], wt_path=wt, repo_root=Path(sys.argv[4]),
                     ref="dispatch/" + sys.argv[3], base_sha=sys.argv[5],
                     remote_url=lp.read_remote_url(Path(sys.argv[4])))
builtins.open, os.open = real_open, real_osopen
print(json.dumps({"why": [out.reason, out.detail], "ok": out.ok, "pr": out.pr_number, "title": seen.get("title"), "body": seen.get("body"),
                  "kwargs": sorted(seen), "touched": [p for p in opened if "/.vnx/pr" in p]}))
"""


def _plant_regular(env, d):
    (d / "title").write_text("worker title")
    (d / "body.md").write_text("worker body")


def _plant_symlink(env, d):
    outside = env["tmp"] / "outside.txt"
    outside.write_text("SECRET")
    (d / "title").symlink_to(outside)
    (d / "body.md").symlink_to(outside)


def _plant_fifo(env, d):
    os.mkfifo(d / "title")
    os.mkfifo(d / "body.md")


def _plant_dir_symlink(env, d):
    outside = env["tmp"] / "outdir"
    outside.mkdir()
    (outside / "title").write_text("SECRET")
    (outside / "body.md").write_text("SECRET")
    d.rmdir()
    d.symlink_to(outside)


@pytest.mark.parametrize("plant", [_plant_regular, _plant_symlink, _plant_fifo, _plant_dir_symlink])
def test_worker_pr_metadata_is_never_read_the_lane_owns_title_and_body(env, plant):
    d = env["wt"] / ".vnx" / "pr"
    d.mkdir(parents=True)
    plant(env, d)
    import dispatch_worktree_isolation as dwi
    dwi._release_occupancy(env["wt"])  # handed to the child, which publishes as the lane
    proc = subprocess.run(
        [sys.executable, "-c", CHILD, str(Path(lp.__file__).parent), str(env["wt"]), DID,
         str(env["repo"]), env["base"]],
        capture_output=True, text=True, timeout=5,  # a FIFO hang is a failure, not a skip
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    assert got["ok"] and got["pr"] == 7, got["why"]
    assert got["title"] == "work"  # the pinned commit's subject, never the planted metadata
    assert DID in got["body"] and "SECRET" not in got["body"] and "worker" not in got["body"]
    assert "body_file" not in got["kwargs"]
    assert got["touched"] == []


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


def test_rerun_after_lost_gh_response_finds_the_same_pr(env):
    seen = []

    def fake_run(cmd):
        seen.append(cmd)
        if cmd[:3] == ["gh", "api", "-i"]:
            row = {"number": 5, "state": "open", "head": {"ref": f"dispatch/{DID}", "repo": {"full_name": "r"}}, "base": {"repo": {"full_name": "r"}}}
            return subprocess.CompletedProcess(cmd, 0, f"HTTP/2.0 200 OK\n\n{json.dumps([row][:len(seen) - 1])}", "")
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


def test_push_failure_and_bad_ref_stay_visible(env):
    git(env["repo"], "config", "remote.origin.url", str(env["tmp"] / "missing.git"))
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = run(env)
    assert not out.ok and out.reason == "pushed_range_unknown" and m.call_count == 0  # no remote to prove the range
    hook = env["origin"] / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n"), hook.chmod(0o755)
    out = run(env, remote_url=str(env["origin"]))
    assert not out.ok and out.reason == "lane_push_failed" and remote_sha(env) == ""
    assert lp.trusted_push(wt_path=env["wt"], sha="0" * 40, ref="../x", remote_url="x")


def test_nothing_ahead_of_base_is_not_published(env):
    out = lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"],
                     ref=f"dispatch/{DID}", base_sha=git(env["wt"], "rev-parse", "HEAD"),
                     remote_url=lp.read_remote_url(env["repo"]))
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
    there = (True, git(env["wt"], "rev-parse", "HEAD"), "")  # the patched publish pushes nothing itself
    with patch("publication_outcome.remote_head", return_value=there):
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
    url = lp.read_remote_url(env["repo"])
    with patch("lane_publication._git", side_effect=error):
        out = run(env, remote_url=url)
    assert not out.ok and out.reason == reason
    res, enforce_mock, push_mock = enforce(env, git_error=error)  # the url is captured before the patch
    assert res.status == "failure" and reason in res.error
    assert enforce_mock.call_count == 0 and push_mock.call_count == 0


# ── The outcome of a round: on the remote, or failed with its reason ─────────


def finish(env, *, work_ref=None, **kwargs):
    """Run _enforce_push_pr for real (git, ledger, report); only the claim and `gh` are patched."""
    from dispatch_envelope import _enforce_push_pr
    from envelope_types import _AdapterResult
    report = env["tmp"] / "data" / "unified_reports" / f"{DID}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("# report")
    done = _AdapterResult(returncode=0, completion_text="done", status="success")
    with patch("dispatch_worktree_isolation.read_worktree_base_sha", return_value=(env["base"], None)), \
         patch("lane_publication.ensure_pr", side_effect=ok_pr), patch("gh_pr_ensure.ensure_pr", side_effect=ok_pr):
        result = _enforce_push_pr(
            dispatch_id=DID, branch=f"dispatch/{DID}", wt_path=env["wt"], repo_root=env["repo"],
            receipts_file=env["tmp"] / "r.ndjson", result=done, work_ref=work_ref,
            data_dir=env["tmp"] / "data", terminal="T1", remote_url=lp.read_remote_url(env["repo"]), **kwargs)
    ledger = env["tmp"] / "r.ndjson"
    receipts = [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []
    return result, receipts, report.read_text()


def events(env):
    return "".join(p.read_text() for p in (env["tmp"] / "data" / "events").rglob("*.ndjson"))


def test_a_normal_round_is_published_and_says_so(env):
    result, receipts, report = finish(env)
    head = git(env["wt"], "rev-parse", "HEAD")
    assert result.status == "success" and remote_sha(env) == head and receipts == []
    assert f"publication: published {head[:12]}" in report and f"published {head[:12]}" in result.completion_text


def test_a_round_without_a_commit_has_nothing_to_publish(env):
    git(env["wt"], "reset", "-q", "--soft", env["base"])
    git(env["wt"], "rm", "-q", "--cached", "b.txt")
    result, receipts, report = finish(env)
    assert result.status == "success" and receipts == [] and "publication: nothing to publish" in report


def test_a_fix_round_with_a_file_left_behind_is_not_a_success(env):
    """OI-3722: a delivery branch and a changed file; the lane pushed nothing and booked success."""
    ref = f"dispatch/{DID}"
    git(env["wt"], "push", "-q", "origin", f"{env['base']}:refs/heads/{ref}")
    (env["wt"] / "a.txt").write_text("the builder could not undo this")
    result, receipts, report = finish(env, work_ref=ref)
    assert result.status == "failure" and result.error.startswith("lane_not_published: ")
    assert "uncommitted: a.txt" in result.error and remote_sha(env) == env["base"]
    assert receipts[-1]["failure_reason"] == result.error and receipts[-1]["status"] == "failed"
    assert "publication: not published: lane_not_published" in report and "lane_not_published" in events(env)


def test_a_publication_step_that_breaks_is_not_a_success(env):
    """OI-3860: the round is not published and the reason stood nowhere."""
    with patch("tmux_worktree.classify_path", side_effect=RuntimeError("not allowed")):
        result, receipts, report = finish(env)
    assert result.status == "failure" and "lane_not_published" in result.error
    assert "no such branch" in receipts[-1]["failure_reason"] and "not published" in report


def test_a_failed_push_keeps_its_reason(env):
    hook = env["origin"] / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    result, receipts, report = finish(env)
    assert result.status == "failure" and result.error.startswith("lane_push_failed")
    assert receipts[-1]["autopr_kind"] == "lane_push_failed" and "not published: lane_push_failed" in report
    assert "lane_push_failed" in events(env)


def test_an_unreadable_remote_after_the_push_is_an_unknown_outcome(env):
    real = lp._ls_remote

    def gone_after_the_push(*args):
        return (None, "ls_remote_timeout") if remote_sha(env) else real(*args)

    with patch("lane_publication._ls_remote", side_effect=gone_after_the_push):
        result, receipts, report = finish(env)
    assert result.status == "failure" and result.error.startswith("publication_outcome_unknown: ")
    assert "ls_remote_timeout" in receipts[-1]["failure_reason"]
    assert "not published: publication_outcome_unknown" in report


@pytest.mark.parametrize("error,kept", [("publication_outcome_unknown: x", True), ("lane_push_failed: x", False)])
def test_the_lane_exit_keeps_the_tree_of_an_unknown_outcome(env, error, kept):
    from dispatch_envelope import _LaneExit
    from envelope_types import _AdapterResult
    failed = _AdapterResult(returncode=1, completion_text="", status="failure", error=error)
    lane_exit = _LaneExit(None, state_dir=env["tmp"], wt_path=env["wt"], dispatch_id=DID,
                          project_root=env["repo"], terminal_id="")
    with patch("dispatch_worktree_isolation.remove_dispatch_worktree") as remove:
        lane_exit.close(failed)
    assert ("keep" in remove.call_args.kwargs) is kept


def test_a_kept_tree_is_not_removed(env):
    import dispatch_worktree_isolation as dwi
    other = "dlv-test0002"
    tree = dwi.create_dispatch_worktree(other, project_root=env["repo"], base_ref="origin/main")
    dwi.remove_dispatch_worktree(other, project_root=env["repo"], keep="publication_outcome_unknown")
    assert tree.is_dir()


def test_inputs_that_cannot_be_read_are_judged_as_unproven(env):
    with patch("tmux_worktree.resolve_effective_branch", side_effect=RuntimeError("unreadable")):
        result, _receipts, _report = finish(env)
    assert result.status == "failure" and "lane_not_published" in result.error


@pytest.mark.parametrize("error", [OSError("gone"), subprocess.TimeoutExpired("git", 1)])
def test_a_git_that_fails_is_an_unknown_outcome(env, error):
    import publication_outcome as po
    with patch("lane_publication._git", side_effect=error):
        assert po.judge(env["wt"], env["base"], str(env["origin"]), "main")[1] == po.OUTCOME_UNKNOWN
    assert po.remote_head(env["wt"], "--upload-pack=x", "main") == (False, "", "remote_url_unresolved")


@pytest.mark.parametrize("pushed,kept", [(None, True), (True, True), (False, False)])
def test_a_failed_push_that_may_have_landed_keeps_the_tree(env, pushed, kept):
    import publication_outcome as po
    from envelope_types import _AdapterResult
    failed = _AdapterResult(returncode=1, completion_text="", status="failure", error="lane_push_failed", pushed=pushed)
    with patch("publication_outcome.judge", return_value=("not published", po.OUTCOME_UNKNOWN, "x")):
        done = po.settle(failed, wt_path=env["wt"], base_sha=env["base"], remote_url="u", ref="r", dispatch_id=DID,
                         receipts_file=env["tmp"] / "r.ndjson")
    assert done.error.startswith("lane_push_failed") and po.keeps_tree(done) is kept


def test_at_most_five_changed_paths_are_named(env):
    import publication_outcome as po
    for i in range(7):
        (env["wt"] / f"f{i}").write_text("x")
    git(env["wt"], "add", ".")
    assert po._left_uncommitted(env["wt"]) == "uncommitted: f0, f1, f2, f3, f4 (+2 more)"
