"""S11: the durable publication record before the push (ADR-100 A5, OI-3242)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import dispatch_worktree_isolation as dwi
import lane_publication as lp
import publication_record as pr
from test_lane_trusted_publication import DID, env, ok_pr, remote_sha  # noqa: F401  (fixture: holds the claim)

PID, REF = "lane-pub-test", f"dispatch/{DID}"  # the env fixture's project id


def publish(env, **kw):
    return lp.publish(dispatch_id=DID, wt_path=env["wt"], repo_root=env["repo"], ref=REF,
                      base_sha=env["base"], remote_url=lp.read_remote_url(env["repo"]), **kw)


def read(env):
    return pr.read_record(pr.record_dir(env["repo"], env["wt"]), dispatch_id=DID, project_id=PID)


def test_normal_publish_writes_pending_before_push_and_published_after_ensure_pr(env):
    calls, real_push = [], lp.trusted_push

    def push(**kw):
        calls.append(("push", read(env)[0]))
        return real_push(**kw)

    def ensure(*a, **kw):
        calls.append(("ensure_pr", read(env)[0]))
        return ok_pr(*a, **kw)

    with patch("lane_publication.trusted_push", side_effect=push), \
         patch("lane_publication.ensure_pr", side_effect=ensure):
        out = publish(env)
    assert out.ok and calls == [("push", "pending"), ("ensure_pr", "pending")]
    state, record = read(env)
    assert state == "published" and record["sha"] == out.sha and record["ref"] == REF and record["updated_at"]
    assert env["wt"].resolve() not in pr.record_dir(env["repo"], env["wt"]).parents
    with patch("vnx_paths.resolve_data_root", return_value=env["wt"] / ".vnx-data"), \
         pytest.raises(pr.RecordUnavailable):
        pr.record_dir(env["repo"], env["wt"])


def test_failing_push_or_ensure_pr_leaves_failed(env):
    with patch("lane_publication.trusted_push", return_value="push_failed rc=1: nope"), \
         patch("lane_publication.ensure_pr", side_effect=ok_pr) as m:
        out = publish(env)
    assert out.reason == "lane_push_failed" and m.call_count == 0 and read(env)[0] == "failed"
    with patch("lane_publication.ensure_pr", return_value={"pr_number": None, "reason": "gh down"}):
        out = publish(env)
    assert out.reason == "lane_pr_failed" and read(env)[0] == "failed"


def test_crash_between_pending_and_push_is_retried_with_the_same_sha(env):
    with patch("lane_publication.trusted_push", side_effect=KeyboardInterrupt("killed")), \
         pytest.raises(KeyboardInterrupt):
        publish(env)
    state, record = read(env)
    assert state == "pending" and remote_sha(env) == ""
    pushed, refs, real_push = [], [], lp.trusted_push
    with patch("lane_publication.trusted_push", side_effect=lambda **kw: pushed.append(kw["sha"]) or real_push(**kw)), \
         patch("lane_publication.ensure_pr", side_effect=lambda ref, *a, **kw: refs.append(ref) or ok_pr(ref, *a, **kw)):
        out = publish(env)
    assert out.ok and pushed == [record["sha"]] and refs == [record["ref"]]
    assert remote_sha(env) == record["sha"] and read(env)[0] == "published"


@pytest.mark.parametrize("state", ["pending", "published"])
def test_record_with_a_different_sha_refuses_without_a_push(env, state):
    other = "f" * 40
    pr.write_record(pr.record_dir(env["repo"], env["wt"]), dispatch_id=DID, project_id=PID, sha=other, ref=REF,
                    state=state)
    with patch("lane_publication.trusted_push") as push, patch("lane_publication.ensure_pr") as ensure:
        out = publish(env)
    assert not out.ok and out.reason == "publication_record_conflict"
    assert other[:12] in out.detail and out.sha[:12] in out.detail
    assert push.call_count == 0 and ensure.call_count == 0 and read(env)[1]["sha"] == other


def test_publication_outside_the_occupancy_claim_is_refused(env):
    dwi._release_occupancy(env["wt"])
    with patch("lane_publication.trusted_push") as push:
        out = publish(env)
    assert out.reason == "publication_outside_occupancy" and push.call_count == 0 and read(env) == ("unknown", None)


def test_unresolvable_project_id_refuses_before_the_push(env):
    with patch("vnx_paths._resolve_state_project_id", return_value=None), \
         patch("lane_publication.trusted_push") as push:
        out = publish(env)
    assert out.reason == "publication_record_unavailable" and push.call_count == 0


def test_failed_published_write_is_a_failure_not_a_success(env):
    real = pr.write_record
    def write(directory, **kw):
        if kw["state"] == "published":
            raise OSError("disk full")
        return real(directory, **kw)

    with patch("publication_record.write_record", side_effect=write), \
         patch("lane_publication.ensure_pr", side_effect=ok_pr):
        out = publish(env)
    assert not out.ok and out.reason == "publication_record_unavailable" and "disk full" in out.detail
    assert read(env)[0] == "pending"  # a restart retries the same sha; never read as published


def _good(**over):
    return {"dispatch_id": DID, "project_id": PID, "sha": "a" * 40, "ref": "r", "state": "published",
            "updated_at": "2026-12-11T00:00:00+00:00", **over}


@pytest.mark.parametrize("content", [
    None, "{not json", json.dumps([1, 2]),                            # missing, malformed, not an object
    json.dumps({k: v for k, v in _good().items() if k != "sha"}),    # missing field
    json.dumps(_good(sha=None)), json.dumps(_good(project_id="other-proj")),
    json.dumps(_good(dispatch_id=f"{DID}x")), json.dumps(_good(state="done")), json.dumps(_good(state="unknown")),
])
def test_anything_but_a_valid_record_reads_unknown(tmp_path, content):
    if content is not None:
        (tmp_path / f"{DID}.json").write_text(content)
    assert pr.read_record(tmp_path, dispatch_id=DID, project_id=PID) == ("unknown", None)
    (tmp_path / f"{DID}.json").write_text(json.dumps(_good()))
    assert pr.read_record(tmp_path, dispatch_id=DID, project_id=PID)[0] == "published"


@pytest.mark.parametrize("bad_id,state", [("../x", "pending"), ("/abs", "pending"), ("", "pending"), (DID, "unknown")])
def test_invalid_id_or_state_is_never_written(tmp_path, bad_id, state):
    with pytest.raises(pr.RecordUnavailable):
        pr.write_record(tmp_path, dispatch_id=bad_id, project_id=PID, sha="a", ref="r", state=state)
    assert pr.read_record(tmp_path, dispatch_id=bad_id, project_id=PID) == ("unknown", None)


def test_crash_before_replace_keeps_the_previous_record(tmp_path):
    d = tmp_path / "records"
    pr.write_record(d, dispatch_id=DID, project_id=PID, sha="a" * 40, ref="r", state="pending")
    with patch("atomic_io.os.replace", side_effect=OSError("crash")), pytest.raises(OSError):
        pr.write_record(d, dispatch_id=DID, project_id=PID, sha="a" * 40, ref="r", state="published")
    assert pr.read_record(d, dispatch_id=DID, project_id=PID)[0] == "pending"
    assert [p.name for p in d.iterdir()] == [f"{DID}.json"]
