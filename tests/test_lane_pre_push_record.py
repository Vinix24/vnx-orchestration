"""The lane reads the builder's pre-push record as data: red on the pinned sha stops the push."""

import dataclasses
import json

import pytest

from test_lane_trusted_publication import DID, env, git, remote_sha, run  # noqa: F401  (real bare remote)
from dispatch_envelope import _lane_publish
from lane_publication import pre_push_state


def _commit(wt, name):
    (wt / name).write_text(name)
    git(wt, "add", name)
    git(wt, "commit", "-qm", name)
    return git(wt, "rev-parse", "HEAD")


def _record(env, text):
    (env["wt"] / ".vnx" / "report").mkdir(parents=True, exist_ok=True)
    (env["wt"] / ".vnx" / "report" / f"{DID}.pre-push.json").write_text(text)


def test_red_stops_the_push_and_a_green_fix_commit_publishes_that_sha(env):
    sha = git(env["wt"], "rev-parse", "HEAD")
    _record(env, json.dumps({"head_sha": sha, "verdict": "red", "lines": ["[RED] tests"]}))
    out = run(env, skip_pr=True)
    assert (out.ok, out.reason, out.detail, remote_sha(env)) == (False, "pre_push_red", "cause: unknown\n[RED] tests", "")
    fixed = _commit(env["wt"], "fix")
    _record(env, json.dumps({"head_sha": fixed, "tree": git(env["wt"], "rev-parse", "HEAD^{tree}"), "verdict": "green"}))
    out = run(env, skip_pr=True)
    assert (out.ok, out.pre_push, remote_sha(env)) == (True, "green", fixed)


@pytest.mark.parametrize("extra, cause", [
    ({"cause": "sandbox_refused"}, "sandbox_refused"), ({"cause": "test_failure"}, "test_failure"),
    ({"cause": "unknown"}, "unknown"), ({}, "unknown"), ({"cause": None}, "unknown"),
    ({"cause": "other"}, "unknown"), ({"cause": ["sandbox_refused"]}, "unknown"),
])
def test_cause_is_read_as_data_and_red_blocks_whatever_it_says(env, extra, cause):
    sha = git(env["wt"], "rev-parse", "HEAD")
    _record(env, json.dumps({"head_sha": sha, "verdict": "red", "lines": ["[RED] tests"], **extra}))
    assert pre_push_state(env["wt"], DID, sha) == ("red", ("[RED] tests",), cause)
    out = run(env, skip_pr=True)
    assert (out.ok, out.reason, remote_sha(env)) == (False, "pre_push_red", "")
    assert out.detail == f"cause: {cause}\n[RED] tests" and out.pre_push_lines[0] == f"cause: {cause}"


@pytest.mark.parametrize("report", [b"## Summary\n", b"\xff", None], ids=["text", "undecodable", "absent"])
def test_red_stays_a_failure_and_secrets_stay_masked(env, tmp_path, report):
    sha = git(env["wt"], "rev-parse", "HEAD")
    canary = "ghp_" + "a1B2c3D4e5F6" * 3
    _record(env, json.dumps({"head_sha": sha, "verdict": "red", "lines": ["[RED] ratchet", canary]}))
    path = tmp_path / "data" / "unified_reports" / f"{DID}.md"
    path.parent.mkdir(parents=True)
    if report is not None:
        path.write_bytes(report)
    ok = dataclasses.make_dataclass("R", ["returncode", "status", "error", "completion_text"])(0, "success", None, "")
    res, state = _lane_publish("committed", DID, env["wt"], env["repo"], f"dispatch/{DID}", env["base"], ok,
                               tmp_path / "data", remote_url=str(env["origin"]), skip_pr=True)
    assert (state, res.status, remote_sha(env)) == (None, "failure", "")
    assert "[RED] ratchet" in res.error and canary not in res.error
    assert path.exists() == (report is not None)
    if report == b"## Summary\n":
        assert "[RED] ratchet" in path.read_text() and canary not in path.read_text()


@pytest.mark.parametrize("raw, state", [
    (None, "not_run"), ("", "not_run"), ("{", "not_run"), ("[]", "not_run"), ("[" * 100000, "not_run"),
    ('{"verdict": "green"}', "not_run"), ('{"head_sha": 5, "verdict": "red"}', "not_run"), ('{"head_sha": "SHA"}', "not_run"),
    ('{"head_sha": "SHA", "verdict": null}', "not_run"), ('{"head_sha": "SHA", "verdict": "yellow"}', "not_run"),
    ('{"head_sha": "SHA", "verdict": NaN}', "not_run"), ('{"head_sha": "0", "verdict": "red"}', "stale"), ('{"head_sha": "SHA", "verdict": "green"}', "stale"),
    ('{"head_sha": "SHA", "tree": "f", "verdict": "green"}', "stale"), ("SYMLINK", "not_run"),
    ('{"head_sha": "SHA", "tree": "TREE", "verdict": "dirty"}', "dirty"),
    ('{"head_sha": "SHA", "tree": "TREE", "verdict": "no_command"}', "no_command"),
], ids=lambda v: str(v)[:60])  # one case is 100k brackets
def test_other_records_publish_under_their_own_state(env, tmp_path, raw, state):
    wt, sha = env["wt"], git(env["wt"], "rev-parse", "HEAD")
    if raw == "SYMLINK":  # a red record outside the worktree is never followed
        (tmp_path / "outside.json").write_text(json.dumps({"head_sha": sha, "verdict": "red"}))
        (wt / ".vnx" / "report").mkdir(parents=True)
        (wt / ".vnx" / "report" / f"{DID}.pre-push.json").symlink_to(tmp_path / "outside.json")
    elif raw is not None:
        _record(env, raw.replace("SHA", sha).replace("TREE", git(wt, "rev-parse", "HEAD^{tree}")))
    out = run(env, skip_pr=True)
    assert (out.ok, out.pre_push, remote_sha(env)) == (True, state, sha)
