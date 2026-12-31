"""The lane takes one test file from a finding-verifier and publishes nothing (ADR-126, RP-1)."""
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import dispatch_enricher  # noqa: E402
import dispatch_envelope as de  # noqa: E402
import dispatch_worktree_isolation as dwi  # noqa: E402
import lane_reproduction  # noqa: E402
import phantom_guard  # noqa: E402
from dispatch_spec import Provider  # noqa: E402
from worker_permissions import PermissionProfile, match_bash_deny  # noqa: E402

DID, ROLE, NAME = "rp1-verifier", "finding-verifier", "test_independent_reproduction.py"
BYTES = b"def test_x():\r\n    assert 1 == 2  # \xff\n"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def lane(tmp_path, monkeypatch):
    """The lane's work block and its real exit, on a real repository with a bare origin."""
    for key, value in (("GIT_CONFIG_GLOBAL", "/dev/null"), ("GIT_CONFIG_NOSYSTEM", "1"), ("VNX_PROJECT_ID", "rp1-test")):
        monkeypatch.setenv(key, value)
    origin, repo, state = tmp_path / "origin.git", tmp_path / "repo", tmp_path / "state"
    git(tmp_path, "init", "--bare", "-q", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    git(repo, "config", "user.email", "t@example.com"), git(repo, "config", "user.name", "t")
    (repo / "a.py").write_text("old\n"), state.mkdir()
    git(repo, "add", "."), git(repo, "commit", "-qm", "base"), git(repo, "push", "-q", "origin", "HEAD:main")
    wt = dwi.create_dispatch_worktree(DID, project_root=repo)
    pr, enforce = MagicMock(return_value={"pr_number": 7, "created": True, "reason": None}), MagicMock()

    def run(work, role=ROLE, status="success"):
        def worker():
            (wt / "tests").mkdir(), (wt / ".vnx" / "report").mkdir(parents=True)
            (wt / ".vnx" / "report" / f"{DID}.md").write_text(f"role: {ROLE}\n")
            work(wt)
            return de._AdapterResult(returncode=0, completion_text="done", status=status)

        plan = NS(dispatch_id=DID, work_ref=None, provider=Provider.CODEX if role == ROLE else "claude", role=role)
        spec = NS(role=role, data_dir=tmp_path / "data", provider="claude", terminal_id="T1")
        lane_exit = de._LaneExit(NS(is_v3=False), state_dir=state, wt_path=wt, dispatch_id=DID, project_root=repo, terminal_id="T1")
        with patch.object(de, "_govern", return_value=(None, state / "r")) as govern, patch.object(de, "finalize_lane_exit"), \
                patch("lane_publication.ensure_pr", pr), patch("pr_enforcement.enforce_pr_exists", enforce):
            de._work_then_govern(lane_exit, plan, spec, worker, lane_word="headless", state_dir=state, wt_path=wt,
                                 project_root=repo, base_ref="origin/main", target_branch=f"dispatch/{DID}",
                                 target_remote_head=None, skip_pr=False, integrity=None)
        return govern.call_args.args[1]

    def nothing_left():
        assert git(origin, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
        assert not pr.called and not enforce.called and not wt.exists()
        assert git(repo, "branch", "--list", "dispatch/*") == ""
        assert (tmp_path / "data" / "unified_reports" / f"{DID}.md").exists()

    yield NS(run=run, wt=wt, nothing_left=nothing_left, origin=origin, pr=pr, stored=state / "reproductions" / DID, state=state)
    dwi._release_occupancy(wt)


def write_test(wt, data=BYTES):
    (wt / "tests" / NAME).write_bytes(data)


def change_code(wt, commit=True):
    (wt / "a.py").write_text("repaired\n"), (wt / "new.py").write_text("x\n")
    if commit:
        git(wt, "add", ".", ":!.vnx"), git(wt, "commit", "-qm", "repair")


@pytest.mark.parametrize("commit", [True, False])
def test_a_repair_is_dropped_and_the_test_file_arrives(lane, commit):
    result = lane.run(lambda wt: (write_test(wt), change_code(wt, commit)))
    lane.nothing_left()
    assert [(p.name, p.read_bytes()) for p in lane.stored.iterdir()] == [(NAME, BYTES)]
    assert result.status == "success" and "other paths dropped: 2" in result.completion_text
    assert "publication: not published: publication_skipped_report_only" in result.completion_text


@pytest.mark.parametrize("work,reason", [
    (change_code, "reproduction_missing: no tests/"),
    (lambda wt: (wt / "tests" / NAME).symlink_to(__file__), "symbolic links"),
    (lambda wt: (wt / "tests" / NAME).mkdir(), "not_a_regular_file"),
    (lambda wt: write_test(wt, b"#" * (2 * 1024 * 1024 + 1)), "too_large"),
    (lambda wt: write_test(wt, b""), "empty"),
    (lambda wt: (write_test(wt), os.utime(wt / "tests" / NAME, (10**9, 10**9))), "before_attempt")])
def test_without_a_usable_test_file_the_run_fails(lane, work, reason):
    result = lane.run(work)
    assert (result.status, result.returncode) == ("failure", 1) and reason in result.error
    assert result.error.startswith(("reproduction_missing: ", "reproduction_refused: ")) and not lane.stored.exists()
    lane.nothing_left()


@pytest.mark.parametrize("status,error", [("success", "reproduction_store_failed: "), ("failure", "")])
def test_a_failed_store_or_worker_keeps_the_tree_and_publishes_nothing(lane, status, error):
    if error:  # the store of a failed worker works: only the worker is the reason to keep its tree
        (lane.state / "reproductions").write_text("a file")
    result = lane.run(lambda wt: (change_code(wt), write_test(wt)), status=status)
    assert result.status == "failure" and (result.error or "").startswith(error)
    assert (lane.wt / "tests" / NAME).read_bytes() == BYTES and not lane.pr.called
    assert git(lane.origin, "for-each-ref", "--format=%(refname)") == "refs/heads/main"


def test_a_failed_store_with_the_file_committed_keeps_the_tree(lane):  # OI-3779: its head is on no remote branch
    (lane.state / "reproductions").write_text("a file")
    lane.run(lambda wt: (write_test(wt), (wt / ".gitignore").write_text(".vnx/\n"), git(wt, "add", "."), git(wt, "commit", "-qm", "the test")))
    assert git(lane.wt, "status", "--porcelain") == "" and (lane.wt / "tests" / NAME).read_bytes() == BYTES


@pytest.mark.parametrize("work,status,left", [
    (lambda wt: write_test(wt, b""), "success", None), (lambda wt: None, "success", None), (write_test, "failure", None),
    (write_test, "success", BYTES), (lambda wt: write_test(wt, b"earlier"), "success", b"earlier")])
def test_a_second_attempt_leaves_no_old_file_in_place(lane, work, status, left):
    lane.stored.mkdir(parents=True), (lane.stored / NAME).write_bytes(b"earlier")
    lane.run(work, status=status)
    aside = {} if left == b"earlier" else {f"superseded-{hashlib.sha256(b'earlier').hexdigest()[:12]}.py": b"earlier"}
    assert {p.name: p.read_bytes() for p in lane.stored.iterdir()} == {**aside, **({NAME: left} if left else {})}


def test_an_id_outside_the_store_writes_nothing(lane):
    real = lane_reproduction.take_reproduction
    with patch.object(de, "take_reproduction", lambda *a, **kw: real(*a, **{**kw, "dispatch_id": "../out"})):
        result = lane.run(write_test)
    assert "invalid dispatch id" in (result.error or "") and not list(lane.state.rglob(NAME))


def test_an_unknown_base_is_never_counted_as_zero(lane):
    with patch.object(dwi, "read_worktree_base_sha", return_value=(None, "no claim")):
        result = lane.run(lambda wt: (write_test(wt), change_code(wt)))
    assert "other paths dropped: unknown" in result.completion_text and not lane.pr.called


@pytest.mark.parametrize("status", ["success", "failure"])
def test_a_verifier_is_recorded_as_not_pushed(lane, status):
    assert lane.run(write_test, status=status).pushed is False


def test_a_builder_with_the_same_tree_still_publishes(lane):
    result = lane.run(lambda wt: (write_test(wt), change_code(wt)), role="backend-developer")
    assert result.status == "success" and lane.pr.called and not lane.stored.exists()
    assert "a.py" in git(lane.origin, "diff", "--name-only", "main", f"dispatch/{DID}")


@pytest.mark.parametrize("path", [".vnx/worker_permissions.yaml", "templates/worker_permissions.yaml.tmpl"])
def test_the_role_reviews_and_its_profile_refuses_edit_commit_and_push(path):
    raw = yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))["profiles"].get(ROLE)
    assert raw and {"Edit", "MultiEdit"} <= set(raw["denied_tools"]) and "Edit" not in raw["allowed_tools"]
    profile = PermissionProfile(role=ROLE, bash_deny_patterns=raw["bash_deny_patterns"])
    assert all(match_bash_deny(c, profile) for c in ("git add a", "git commit -m x", "git push origin x"))
    assert ROLE in phantom_guard.REVIEW_ROLES and ROLE in dispatch_enricher._REVIEW_ROLES
