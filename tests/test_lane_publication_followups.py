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
