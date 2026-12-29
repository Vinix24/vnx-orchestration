"""The review gate reviews a PR above GitHub's 20,000-line diff limit (OI-3312)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import gate_depth  # noqa: E402
import gate_outcome  # noqa: E402
import gate_run_guard  # noqa: E402
import gate_runner  # noqa: E402
from gate_request_handler import GateRequestHandlerMixin  # noqa: E402
from gate_runner import GateRunner  # noqa: E402

_REAL_RUN = subprocess.run
_TOO_LARGE = (
    "could not find pull request diff: HTTP 406: Sorry, the diff exceeded the maximum "
    "number of lines (20000)\nPullRequest.diff too_large"
)


def _git(cwd, *args):
    return _REAL_RUN(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=str(cwd), capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    """A clone whose origin holds a PR head that deletes one file and adds one."""
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "gone.txt").write_text("removed-content-1\nremoved-content-2\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "base")
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(origin, "checkout", "-qb", "feature")
    (origin / "gone.txt").unlink()
    (origin / "new.txt").write_text("added-line-1\nadded-line-2\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "head")
    head = _git(origin, "rev-parse", "HEAD")
    monkeypatch.chdir(clone)
    return clone, head


def _patch_run(monkeypatch, head, *, stderr=_TOO_LARGE, gh_ok=None, view=None, fail_git=None):
    """Fake only ``gh``; git runs for real unless ``fail_git`` names the subcommand."""
    calls = []

    def fake(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "diff"]:
            if gh_ok is not None:
                return subprocess.CompletedProcess(cmd, 0, gh_ok, "")
            return subprocess.CompletedProcess(cmd, 1, "", stderr)
        if cmd[:3] == ["gh", "pr", "view"]:
            body = view if view is not None else '{"baseRefName":"main","headRefOid":"%s"}' % head
            return subprocess.CompletedProcess(cmd, 0, body, "")
        if fail_git and cmd[:2] == ["git", fail_git]:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: boom")
        return _REAL_RUN(cmd, **kwargs)

    monkeypatch.setattr(gate_runner.subprocess, "run", fake)
    return calls


def test_too_large_builds_the_diff_locally_without_moving_a_branch(repo, monkeypatch):
    clone, head = repo
    _git(clone, "config", "diff.noprefix", "true")
    before = (_git(clone, "rev-parse", "HEAD", "main"), _git(clone, "branch", "--show-current"))
    _patch_run(monkeypatch, head)

    diff = GateRunner._fetch_gh_pr_diff(7)

    assert "diff --git a/gone.txt b/gone.txt\ndeleted file mode" in diff
    assert "removed-content" not in diff
    assert "+added-line-1\n+added-line-2\n" in diff
    assert before == (_git(clone, "rev-parse", "HEAD", "main"), _git(clone, "branch", "--show-current"))


@pytest.mark.parametrize("gate", ["codex_gate", "gemini_review", "deepseek_gate"])
@pytest.mark.parametrize("large", [True, False])
def test_coverage_and_depth_name_the_diff_source(repo, monkeypatch, gate, large):
    _, head = repo
    _patch_run(monkeypatch, head, gh_ok=None if large else "diff --git a/x b/x\n+ok\n")
    payload = {"pr_number": 7, "branch": "feature"}
    if gate == "codex_gate":
        GateRunner._build_codex_prompt(payload)
    elif gate == "gemini_review":
        GateRunner._build_gemini_prompt(payload)
    else:
        GateRunner._build_harness_lane_prompt(gate, payload)

    written = "local_irreversible_delete" if large else None
    assert payload["diff_coverage"].get("diff_source") == written
    assert ("diff_source" in payload["diff_coverage"]) is large
    depth = gate_depth.with_diff_coverage(gate_depth.ExecutionDepth(), payload["diff_coverage"])
    record = depth.to_dict()
    assert record.get("diff_source") == written
    assert ("diff_source" in record) is large
    assert gate_depth.from_dict(record).diff_source == (written or "gh_pr_diff")


@pytest.mark.parametrize("stderr", ["HTTP 401: Bad credentials", "Could not resolve to a PullRequest", ""])
def test_other_gh_failure_raises_and_runs_nothing_local(repo, monkeypatch, stderr):
    _, head = repo
    calls = _patch_run(monkeypatch, head, stderr=stderr)
    with pytest.raises(RuntimeError, match=r"gh pr diff 7 failed \(exit 1\)"):
        GateRunner._fetch_gh_pr_diff(7)
    assert calls == [["gh", "pr", "diff", "7"]]


@pytest.mark.parametrize("step", ["fetch", "merge-base", "diff"])
def test_failing_local_step_raises_with_its_name(repo, monkeypatch, step):
    _, head = repo
    _patch_run(monkeypatch, head, fail_git=step)
    with pytest.raises(RuntimeError, match=f"git {step}.*boom"):
        GateRunner._fetch_gh_pr_diff(7)


def test_empty_local_diff_raises(repo, monkeypatch):
    clone, _ = repo
    _patch_run(monkeypatch, _git(clone, "rev-parse", "HEAD"))
    with pytest.raises(gate_runner.EmptyPrDiff, match="PR #7 has an empty diff"):
        GateRunner._fetch_gh_pr_diff(7)


@pytest.mark.parametrize("view", [
    "not json", "[]", "{}", '{"baseRefName":"main","headRefOid":null}',
    '{"baseRefName":"main:main","headRefOid":"' + "a" * 40 + '"}',
    '{"baseRefName":"-x","headRefOid":"' + "a" * 40 + '"}',
    '{"baseRefName":"main","headRefOid":"feature"}',
])
def test_unusable_pr_view_raises_before_any_git(repo, monkeypatch, view):
    _, head = repo
    calls = _patch_run(monkeypatch, head, view=view)
    with pytest.raises(RuntimeError, match="gh pr view"):
        GateRunner._fetch_gh_pr_diff(7)
    assert not [c for c in calls if c[0] == "git"]


_LIMITED = "HTTP 403: API rate limit exceeded for user ID 1."


def _limit_gh(monkeypatch, head, *, step, said=_LIMITED):
    """``gh`` is refused by the limit at ``step``; its counter is spent and resets in 2100."""
    _patch_run(monkeypatch, head, stderr=said if step == "diff" else _TOO_LARGE)
    inner = gate_runner.subprocess.run
    counter = '{"resources":{"core":{"remaining":0,"reset":4102444800}}}'

    def fake(cmd, **kwargs):
        if cmd[:3] == ["gh", "api", "rate_limit"]:
            return subprocess.CompletedProcess(cmd, 0, counter, "")
        if step == "view" and cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 1, "", said)
        return inner(cmd, **kwargs)

    monkeypatch.setattr(gate_runner.subprocess, "run", fake)


@pytest.mark.parametrize("gate", ["codex_gate", "gemini_review", "deepseek_gate"])
@pytest.mark.parametrize("step", ["diff", "view"])
def test_rate_limit_is_booked_and_the_request_runs_again(repo, tmp_path, monkeypatch, gate, step):
    _, head = repo
    _limit_gh(monkeypatch, head, step=step)
    monkeypatch.setattr(gate_runner.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(GateRunner, "_refuse_if_switched_off", lambda self, gate, **kw: None)
    launched = []
    for path in ("_run_subprocess_path", "_run_harness_lane_path"):
        monkeypatch.setattr(GateRunner, path, lambda self, **kw: launched.append(kw["gate"]) or {})
    runner = GateRunner(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports")
    payload = {"gate": gate, "status": "requested", "pr_number": 7, "branch": "feature", "commit_sha": head}

    record = runner.run(gate=gate, request_payload=payload, pr_number=7)

    assert (record["status"], record["reason"]) == ("unavailable", "github_rate_limited")
    assert "reset at 2100-01-01T00:00:00Z" in record["reason_detail"]
    assert "user ID" not in str(record)
    assert not record["blocking_findings"] and not record["report_path"] and not launched
    assert GateRequestHandlerMixin._classify_review_seat_failure(None, record) == "no_response"
    assert not gate_run_guard.reviewer_ran(record)

    _patch_run(monkeypatch, head)
    runner.run(gate=gate, request_payload=payload, pr_number=7)
    assert launched == [gate]


@pytest.mark.parametrize("gate", ["codex_gate", "gemini_review", "deepseek_gate"])
@pytest.mark.parametrize("diff,large", [("", False), (" \n\t\n", False), ("", True)])
def test_empty_diff_starts_no_reviewer(repo, tmp_path, monkeypatch, gate, diff, large):
    clone, head = repo
    if large:  # the local diff of a head that equals its base
        head = _git(clone, "rev-parse", "main")
    _patch_run(monkeypatch, head, gh_ok=None if large else diff)
    monkeypatch.setattr(gate_runner.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(GateRunner, "_refuse_if_switched_off", lambda self, gate, **kw: None)
    launched = []
    for path in ("_run_subprocess_path", "_run_harness_lane_path"):
        monkeypatch.setattr(GateRunner, path, lambda self, **kw: launched.append(kw["gate"]) or {})
    runner = GateRunner(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports")
    payload = {"gate": gate, "status": "requested", "pr_number": 7, "branch": "feature", "commit_sha": head}

    record = runner.run(gate=gate, request_payload=payload, pr_number=7)

    assert not launched
    assert (record.get("status"), record.get("reason")) == ("unavailable", "empty_pr_diff")
    assert "PR #7" in record["reason_detail"]
    assert "execution_id" not in record and "execution_id" not in payload
    assert GateRequestHandlerMixin._classify_review_seat_failure(None, record) == "no_response"
    assert not gate_run_guard.reviewer_ran(record)
    assert gate_outcome._never_started(record)


@pytest.mark.parametrize("diff", [
    "diff --git a/x b/x\nold mode 100644\nnew mode 100755\n",
    "diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n",
])
def test_mode_change_and_binary_diff_are_not_empty(repo, monkeypatch, diff):
    _patch_run(monkeypatch, repo[1], gh_ok=diff)
    assert GateRunner._fetch_gh_pr_diff(7) == diff


def test_ordinary_pr_view_failure_raises_with_its_text(repo, monkeypatch):
    _, head = repo
    _limit_gh(monkeypatch, head, step="view", said="HTTP 401: Bad credentials")
    with pytest.raises(RuntimeError) as raised:
        GateRunner._fetch_gh_pr_diff(7)
    assert str(raised.value) == "local PR diff: gh pr view failed (exit 1): HTTP 401: Bad credentials"


def test_record_without_diff_source_reads_as_gh_pr_diff():
    assert gate_depth.from_dict({"parsed": True, "diff_chars": 5}).diff_source == "gh_pr_diff"
    assert gate_depth.with_diff_coverage(gate_depth.ExecutionDepth(), {"diff_chars": 5}).diff_source == "gh_pr_diff"


@pytest.mark.parametrize("value", [None, "", "other", 3])
def test_unknown_diff_source_is_not_laundered_into_gh_pr_diff(value):
    assert gate_depth.from_dict({"diff_source": value}).diff_source == "unknown"
    stamped = gate_depth.with_diff_coverage(gate_depth.ExecutionDepth(), {"diff_source": value})
    assert stamped.diff_source == "unknown"
    assert stamped.to_dict()["diff_source"] == "unknown"
