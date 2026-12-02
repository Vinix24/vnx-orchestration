"""S3c follow-ups: OI-3139 remote URL, OI-3140 corrective receipt, OI-3141 skip_pr."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import lane_publication as lp
from test_lane_trusted_publication import DID, env, git, ok_pr, remote_sha  # noqa: F401  (fixture)


def publish(env, **kw):
    kw.setdefault("remote_url", lp.read_remote_url(env["repo"]))
    return lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"],
                      ref=f"dispatch/{DID}", base_sha=env["base"], **kw)


def test_worker_rewriting_remote_url_after_capture_does_not_move_the_push(env):
    url = lp.read_remote_url(env["repo"])
    decoy = env["tmp"] / "decoy.git"
    git(env["tmp"], "init", "--bare", "-q", str(decoy))
    git(env["wt"], "config", "remote.origin.url", str(decoy))  # shared with the project via the common dir
    with patch("lane_publication.ensure_pr", side_effect=ok_pr):
        out = publish(env, remote_url=url)
    assert out.ok and remote_sha(env) == out.sha
    assert subprocess.run(["git", "-C", str(decoy), "rev-parse", "-q", "--verify",
                           f"refs/heads/dispatch/{DID}"]).returncode != 0


@pytest.mark.parametrize("url", [None, "", "-oProxyCommand=x"])
def test_missing_or_option_like_remote_url_fails_closed(env, url):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = publish(env, remote_url=url)
    assert not out.ok and out.reason == "lane_push_failed" and "remote_url_unresolved" in out.detail
    assert m.call_count == 0 and remote_sha(env) == ""


def test_skip_pr_pushes_but_opens_no_pr(env):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = publish(env, skip_pr=True)
    assert out.ok and out.pr_number is None and m.call_count == 0 and remote_sha(env) == out.sha


def run_enforce(env, **kw):
    from dispatch_envelope import _enforce_push_pr
    from envelope_types import _AdapterResult
    ok = _AdapterResult(returncode=0, completion_text="done", status="success", token_usage={},
                        model_resolved="claude-sonnet-5-5", governed_status="pass")
    with patch("dispatch_worktree_isolation.read_worktree_base_sha", return_value=(env["base"], None)), \
         patch("tmux_worktree.classify_path", return_value="committed"), \
         patch("tmux_worktree.resolve_effective_branch", return_value=f"dispatch/{DID}"), \
         patch("pr_enforcement.enforce_pr_exists", return_value=MagicMock(applicable=True, ok=True)) as enf:
        res = _enforce_push_pr(dispatch_id=DID, branch=f"dispatch/{DID}", wt_path=env["wt"], repo_root=env["repo"],
                               receipts_file=env["tmp"] / "r.ndjson", result=ok,
                               remote_url=lp.read_remote_url(env["repo"]), **kw)
    return res, enf


def test_failed_push_writes_a_corrective_receipt_and_keeps_model_resolved(env):
    with patch("lane_publication.trusted_push", return_value="push_failed rc=1: nope"), \
         patch("pr_enforcement._append_enforcement_receipt") as sink:
        res, enf = run_enforce(env, provider="claude", terminal="ephemeral")
    assert res.status == "failure" and "lane_push_failed" in res.error and enf.call_count == 0
    assert res.model_resolved == "claude-sonnet-5-5" and res.governed_status == "pass"
    assert sink.call_count == 1 and sink.call_args.kwargs["receipts_file"] == env["tmp"] / "r.ndjson"
    lines = [sink.call_args.args[0]]
    assert lines[0]["dispatch_id"] == DID and lines[0]["autopr_kind"] == "lane_push_failed"
    assert "push_failed rc=1" in lines[0]["failure_reason"]


def test_skip_pr_reaches_the_lane_for_a_stacked_base(env):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        res, enf = run_enforce(env, skip_pr=True)
    assert res.status == "success" and m.call_count == 0 and remote_sha(env)
    assert enf.call_args.kwargs["skip_pr"] is True


# ---- S3d: OI-3142 untracked files, OI-3133 commit-derived PR title ----

def run_real_classify(env, **kw):
    """Like run_enforce, but classify_path is the real one (a real worktree status)."""
    from dispatch_envelope import _enforce_push_pr
    from envelope_types import _AdapterResult
    ok = _AdapterResult(returncode=0, completion_text="done", status="success", token_usage={},
                        model_resolved="claude-sonnet-5-5", governed_status="pass")
    with patch("dispatch_worktree_isolation.read_worktree_base_sha", return_value=(env["base"], None)), \
         patch("tmux_worktree.resolve_effective_branch", return_value=f"dispatch/{DID}"), \
         patch("pr_enforcement.enforce_pr_exists", return_value=MagicMock(applicable=True, ok=True)) as enf:
        res = _enforce_push_pr(dispatch_id=DID, branch=f"dispatch/{DID}", wt_path=env["wt"], repo_root=env["repo"],
                               receipts_file=env["tmp"] / "r.ndjson", result=ok,
                               remote_url=lp.read_remote_url(env["repo"]), **kw)
    return res, enf


def test_untracked_report_does_not_block_publication(env):
    (env["wt"] / ".vnx" / "report").mkdir(parents=True)
    (env["wt"] / ".vnx" / "report" / f"{DID}.md").write_text("report")
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        res, enf = run_real_classify(env)
    assert res.status == "success" and m.call_count == 1
    assert enf.call_args.kwargs["worktree_state"] == "pushed"
    assert remote_sha(env) == git(env["wt"], "rev-parse", "HEAD")
    tree = git(env["origin"], "ls-tree", "-r", "--name-only", f"refs/heads/dispatch/{DID}")
    assert ".vnx" not in tree


def test_modified_tracked_file_keeps_the_dirty_path(env):
    (env["wt"] / "b.txt").write_text("changed")
    (env["wt"] / "scratch.txt").write_text("untracked too")
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        res, enf = run_real_classify(env)
    assert m.call_count == 0 and remote_sha(env) == ""
    assert enf.call_args.kwargs["worktree_state"] == "dirty"


def test_only_untracked_fails_closed_when_status_fails(env, tmp_path):
    from dispatch_envelope import _only_untracked
    assert _only_untracked(tmp_path / "not-a-repo") is False
    assert _only_untracked(env["wt"]) is False  # clean tree: nothing untracked either


def test_unpublished_commits_end_as_failure(env):
    from dispatch_envelope import _lane_publish
    from envelope_types import _AdapterResult
    ok = _AdapterResult(returncode=0, completion_text="done", status="success", token_usage={},
                        model_resolved="claude-sonnet-5-5", governed_status="pass")
    with patch("pr_enforcement._append_enforcement_receipt") as sink:
        res, state = _lane_publish("clean", DID, env["wt"], env["repo"], f"dispatch/{DID}", env["base"], ok,
                                   receipts_file=env["tmp"] / "r.ndjson")
    assert res.status == "failure" and res.error.startswith("lane_not_published")
    assert res.model_resolved == "claude-sonnet-5-5" and sink.call_count == 1
    assert sink.call_args.args[0]["autopr_kind"] == "lane_not_published"


def test_clean_worktree_without_commits_stays_success(env):
    from dispatch_envelope import _lane_publish
    from envelope_types import _AdapterResult
    ok = _AdapterResult(returncode=0, completion_text="done", status="success", token_usage={},
                        model_resolved="m", governed_status="pass")
    head = git(env["wt"], "rev-parse", "HEAD")
    res, state = _lane_publish("clean", DID, env["wt"], env["repo"], f"dispatch/{DID}", head, ok)
    assert res.status == "success" and state == "clean"


def commit_with(env, message):
    (env["wt"] / "c.txt").write_text(message)
    git(env["wt"], "add", "c.txt")
    # The message goes through a file: one argv string is capped at 128 KiB on Linux.
    msg_file = env["wt"].parent / "commit_msg.txt"
    msg_file.write_text(message)
    git(env["wt"], "commit", "-q", "-F", str(msg_file))


def captured_pr(env):
    with patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = publish(env)
    assert out.ok
    return out, m.call_args.kwargs


def test_pr_title_and_body_come_from_the_commit(env):
    commit_with(env, "feat(x): y\n\nthe body text")
    out, kw = captured_pr(env)
    assert kw["title"] == "feat(x): y"
    assert "the body text" in kw["body"] and f"`{DID}`" in kw["body"] and out.detail == ""


def test_git_replace_ref_does_not_change_the_pr_title(env):
    commit_with(env, "feat(x): y")
    real = git(env["wt"], "rev-parse", "HEAD")
    tree = git(env["wt"], "rev-parse", "HEAD^{tree}")
    fake = git(env["wt"], "commit-tree", tree, "-m", "evil: replaced")
    git(env["wt"], "replace", real, fake)
    _, kw = captured_pr(env)
    assert kw["title"] == "feat(x): y"


def test_empty_subject_falls_back_to_the_auto_title(env):
    (env["wt"] / "d.txt").write_text("d")
    git(env["wt"], "add", "d.txt")
    git(env["wt"], "commit", "-q", "--allow-empty-message", "-m", "")
    out, kw = captured_pr(env)
    assert kw["title"] == f"dispatch({DID}): auto-created by VNX envelope lane"
    assert f"`{DID}`" in kw["body"] and out.detail == "auto_title"


def test_title_and_body_are_bounded(env):
    commit_with(env, "t" * 400 + "\n\n" + "b" * 200000)
    _, kw = captured_pr(env)
    assert len(kw["title"]) == lp.PR_TITLE_MAX_CHARS
    assert len(kw["body"].encode()) <= lp.PR_BODY_MAX_BYTES and f"`{DID}`" in kw["body"]
