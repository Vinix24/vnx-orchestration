"""The lane reads the builder's pre-push record as data: red on the pinned sha stops the push (ADR-105)."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))
import lane_publication  # noqa: E402
from dispatch_envelope import _lane_publish  # noqa: E402

ID = "dlv-test0001"
CANARY = "ghp_" + "a1B2c3D4e5F6" * 3


def _git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def lane(tmp_path):
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    (wt / "a.txt").write_text("a\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "base")
    base = _git(wt, "rev-parse", "HEAD")
    return wt, remote, base


def _commit(wt, name="b.txt", add_all=False):
    (wt / name).write_text(name)
    _git(wt, "add", "-A" if add_all else name)
    _git(wt, "commit", "-qm", "work")
    return _git(wt, "rev-parse", "HEAD")


def _record(wt, **fields):
    path = wt / ".vnx" / "report" / f"{ID}.pre-push.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields) if fields else "")
    return path


def _publish(wt, remote, base):
    return lane_publication.publish(dispatch_id=ID, wt_path=wt, repo_root=wt, ref="dispatch/x", base_sha=base,
                                    remote_url=str(remote), skip_pr=True)


def _remote_ref(remote):
    out = subprocess.run(["git", "-C", str(remote), "rev-parse", "--verify", "-q", "refs/heads/dispatch/x"],
                         capture_output=True, text=True)
    return out.stdout.strip() or None


def _good(wt, sha, verdict="green", **extra):
    return _record(wt, head_sha=sha, tree=_git(wt, "rev-parse", f"{sha}^{{tree}}"), verdict=verdict, **extra)


def test_red_record_on_pinned_sha_stops_the_push(lane):
    wt, remote, base = lane
    sha = _commit(wt)
    _record(wt, head_sha=sha, tree="x", verdict="red", lines=["[RED] tests: pytest exit 1", f"token {CANARY}"])
    out = _publish(wt, remote, base)
    assert _remote_ref(remote) is None
    assert (out.ok, out.reason, out.pre_push) == (False, "pre_push_red", "red")
    assert "[RED] tests: pytest exit 1" in out.detail
    assert CANARY not in out.detail


def test_red_lines_reach_receipt_error_and_report(lane, tmp_path):
    wt, remote, base = lane
    sha = _commit(wt)
    _record(wt, head_sha=sha, tree="x", verdict="red", lines=["[RED] ratchet", f"token {CANARY}"])
    data = tmp_path / "data"
    (data / "unified_reports").mkdir(parents=True)
    (data / "unified_reports" / f"{ID}.md").write_text("## Summary\nbody\n")
    result = dataclasses.make_dataclass("R", ["returncode", "status", "error", "completion_text"])(0, "success", None, "")
    receipts = tmp_path / "receipts.ndjson"
    res, state = _lane_publish("committed", ID, wt, wt, "dispatch/x", base, result, data,
                               remote_url=str(remote), skip_pr=True, receipts_file=receipts)
    assert state is None and res.status == "failure" and res.error.startswith("pre_push_red: ")
    report = (data / "unified_reports" / f"{ID}.md").read_text()
    assert "## Pre-push check (lane)" in report and "[RED] ratchet" in report
    assert CANARY not in report + res.error + (receipts.read_text() if receipts.exists() else "")
    assert _remote_ref(remote) is None


def test_green_record_after_a_fix_commit_publishes_exactly_that_sha(lane):
    wt, remote, base = lane
    red_sha = _commit(wt)
    _record(wt, head_sha=red_sha, tree="x", verdict="red", lines=["[RED] tests"])
    assert _publish(wt, remote, base).reason == "pre_push_red"
    fixed = _commit(wt, "fix.txt")
    _good(wt, fixed)
    out = _publish(wt, remote, base)
    assert out.ok and out.pre_push == "green" and out.sha == fixed
    assert _remote_ref(remote) == fixed != red_sha


@pytest.mark.parametrize("verdict", ["green", "no_command"])
def test_green_and_no_command_publish(lane, verdict):
    wt, remote, base = lane
    sha = _commit(wt)
    _good(wt, sha, verdict)
    out = _publish(wt, remote, base)
    assert out.ok and out.pre_push == verdict and _remote_ref(remote) == sha


def test_red_record_for_another_sha_publishes_as_stale(lane):
    wt, remote, base = lane
    sha = _commit(wt)
    _record(wt, head_sha="0" * 40, tree="x", verdict="red", lines=["[RED] old"])
    out = _publish(wt, remote, base)
    assert out.ok and out.pre_push == "stale" and _remote_ref(remote) == sha


def test_green_for_another_tree_or_sha_is_stale_never_green(lane):
    wt, remote, base = lane
    sha = _commit(wt)
    _record(wt, head_sha=sha, tree="f" * 40, verdict="green")
    assert _publish(wt, remote, base).pre_push == "stale"
    _record(wt, head_sha=base, tree="f" * 40, verdict="green")
    assert _publish(wt, remote, base).pre_push == "stale"


def test_dirty_record_publishes_but_is_not_green(lane):
    wt, remote, base = lane
    sha = _commit(wt)
    _good(wt, sha, "dirty")
    out = _publish(wt, remote, base)
    assert out.ok and out.pre_push == "dirty" and _remote_ref(remote) == sha


def test_missing_record_is_not_run(lane):
    wt, remote, base = lane
    sha = _commit(wt)
    out = _publish(wt, remote, base)
    assert out.ok and out.pre_push == "not_run" and _remote_ref(remote) == sha


def test_symlinked_record_is_never_followed(lane, tmp_path):
    wt, remote, base = lane
    sha = _commit(wt)
    secret = tmp_path / "outside.json"
    secret.write_text(json.dumps({"head_sha": sha, "verdict": "red", "lines": ["from outside"]}))
    link = wt / ".vnx" / "report" / f"{ID}.pre-push.json"
    link.parent.mkdir(parents=True)
    link.symlink_to(secret)
    out = _publish(wt, remote, base)
    assert out.ok and out.pre_push == "not_run" and "from outside" not in out.detail


@pytest.mark.parametrize("raw", [
    "", "{", "[]", "null", '{"verdict": "green"}', '{"head_sha": "%s"}', '{"head_sha": "%s", "verdict": "yellow"}',
    '{"head_sha": "%s", "verdict": null}', '{"head_sha": 5, "verdict": "red"}', '{"head_sha": "%s", "verdict": NaN}',
])
def test_broken_record_is_not_run_never_green_never_blocking(lane, raw):
    wt, remote, base = lane
    sha = _commit(wt)
    path = _record(wt)
    path.write_text(raw.replace("%s", sha))
    out = _publish(wt, remote, base)
    assert out.ok and out.pre_push == "not_run"


def test_record_in_the_commit_is_refused(lane):
    wt, remote, base = lane
    _record(wt, head_sha="x", verdict="green")
    sha = _commit(wt, "c.txt", add_all=True)
    assert lane_publication.check_pinned_tree(wt, sha) == "report_in_commit"
    out = _publish(wt, remote, base)
    assert (out.ok, out.reason) == (False, "report_in_commit") and _remote_ref(remote) is None
