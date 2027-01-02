"""Verdict logic of scripts/cleanup_reviewed_worktrees.py (OI-1629 B, W3-W6).

Every test builds a real tmp git repo with a bare origin and a real locked worktree and runs the
real functions; only ``run_gh_pr_list`` and ``run_gh_commit_pulls`` (the network calls) are stubbed.
"""
from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import cleanup_reviewed_worktrees as crw  # noqa: E402
import dispatch_worktree_isolation as dwi  # noqa: E402

REAL_COMMIT_PULLS = crw.run_gh_commit_pulls  # before the fx fixture stubs it

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, env={**os.environ, **GIT_ENV}
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


class Fixture:
    def __init__(self, tmp_path: Path, project_id: str = "alpha") -> None:
        self.tmp = tmp_path
        # The project's central store exists before the first claim is written, so
        # the claim/occupancy registry (resolved through vnx_paths) and the sweep
        # resolve to ONE place for the whole test instead of following whichever
        # directory happens to exist at the moment of each call.
        (Path.home() / ".vnx-data" / project_id / "state").mkdir(parents=True, exist_ok=True)
        self.origin = tmp_path / "origin.git"
        self.repo = tmp_path / "repo"
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(tmp_path, "init", "-q", "-b", "main", str(self.repo))
        git(self.repo, "remote", "add", "origin", str(self.origin))
        (self.repo / ".vnx-project-id").write_text(project_id + "\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text(".vnx-data/\n", encoding="utf-8")
        (self.repo / "a.txt").write_text("a\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "fetch", "-q", "origin")

    def worktree(self, dispatch_id: str, *, commit: bool = True, push: bool = False) -> crw.Candidate:
        path = self.repo / ".vnx-data" / "worktrees" / f"dispatch-{dispatch_id}"
        branch = f"dispatch/{dispatch_id}"
        git(self.repo, "worktree", "add", "-q", "-b", branch, str(path), "main")
        if commit:
            (path / f"{dispatch_id}.txt").write_text("work\n", encoding="utf-8")
            git(path, "add", "-A")
            git(path, "commit", "-q", "-m", "work")
        if push:
            git(path, "push", "-q", "origin", branch)
        # What create_dispatch_worktree leaves behind: a claim naming this path and an
        # existing (unheld) occupancy slot. Without them the guard refuses the removal.
        dwi._write_claim_atomic(dispatch_id, worktree_path=path, project_root=self.repo)
        dwi._acquire_occupancy(dispatch_id, path, self.repo)
        dwi._release_occupancy(path)
        git(self.repo, "worktree", "lock", "--reason", "vnx preserve 2026", str(path))
        found = [w for w in crw.discover_candidates(self.repo) if w.dispatch_dir_id == dispatch_id]
        assert len(found) == 1
        return found[0]

    def branch_exists(self, branch: str) -> bool:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=self.repo, capture_output=True
        )
        return proc.returncode == 0


@pytest.fixture
def fx(tmp_path, monkeypatch) -> Fixture:
    monkeypatch.delenv("VNX_DISPATCH_ID", raising=False)
    monkeypatch.delenv("VNX_CURRENT_DISPATCH_ID", raising=False)
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    # conftest pins the data root; the sweeper resolves the store from the project, so the
    # tests lay the decision log out under a patched home the way a central install has it
    for key in ("VNX_DATA_DIR_EXPLICIT", "VNX_DATA_DIR", "VNX_DATA_HOME", "VNX_STATE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(crw, "run_gh_commit_pulls", lambda slug, sha: "[]")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    # The guard records every removal decision in the receipt ledger before it removes.
    # With VNX_STATE_DIR unset that writer resolves to the checkout that runs the tests:
    # the operator's real ledger, which a sandboxed builder may not write.
    monkeypatch.setenv("VNX_STATE_DIR", str(home / ".vnx-data" / "alpha" / "state"))
    return Fixture(tmp_path)


def recorded_removals(home: Path, wt: Path) -> list[dict]:
    """The removal decisions for *wt* in the temporary receipt ledger."""
    ledger = home / ".vnx-data" / "alpha" / "state" / "t0_receipts.ndjson"
    if not ledger.exists():
        return []
    records = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    return [r for r in records if r.get("event_type") == "state_mutation" and r.get("file") == str(wt)]


def stub_prs(monkeypatch, entries) -> None:
    monkeypatch.setattr(crw, "run_gh_pr_list", lambda slug, branch: json.dumps(entries))


def stub_prs_by_branch(monkeypatch, by_branch) -> list[str]:
    """Answer per looked-up name (default: no PR); a str value is gh's raw reply. Returns the names asked."""
    asked: list[str] = []

    def fake(slug, branch):
        asked.append(branch)
        reply = by_branch.get(branch, [])
        return reply if isinstance(reply, str) else json.dumps(reply)

    monkeypatch.setattr(crw, "run_gh_pr_list", fake)
    return asked


class TestRoundWorktree:
    """dispatch-worktree-levensloop W1: a round pushes to the base branch, so its PR is found there."""

    ROUND, BASE = "dispatch/x-r2", "dispatch/x"

    @staticmethod
    def _pr(state, oid, number=7):
        return {"number": number, "state": state, "headRefOid": oid}

    @pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
    def test_a_base_pr_holding_head_releases_and_names_both_branches(self, fx, monkeypatch, state):
        wt = fx.worktree("x-r2")
        stub_prs_by_branch(monkeypatch, {self.BASE: [self._pr(state, wt.head_sha)]})
        verdict = crw.evaluate_candidate(fx.repo, wt, "o/r")
        assert verdict.safe, verdict.reason
        assert f"{state} PR voor 'dispatch/x' (ronde 'dispatch/x-r2')" in verdict.reason
        assert verdict.delete_branch is (state == "MERGED")

    def test_a_base_pr_not_holding_head_keeps_the_tree(self, fx, monkeypatch):
        wt = fx.worktree("x-r2")
        stub_prs_by_branch(monkeypatch, {self.BASE: [self._pr("MERGED", git(fx.repo, "rev-parse", "main"))]})
        verdict = crw.evaluate_candidate(fx.repo, wt, "o/r")
        assert not verdict.safe and "niet in" in verdict.reason, verdict.reason

    @pytest.mark.parametrize("locked", [True, False])
    @pytest.mark.parametrize("open_on", [ROUND, BASE])
    def test_an_open_pr_on_either_name_keeps_the_tree(self, fx, monkeypatch, locked, open_on):
        wt = fx.worktree("x-r2", push=True)
        if not locked:
            git(fx.repo, "worktree", "unlock", str(wt.path))
            wt = crw.discover_candidates(fx.repo)[0]
        replies = {self.BASE: [self._pr("MERGED", wt.head_sha)]}
        replies[open_on] = replies.get(open_on, []) + [self._pr("OPEN", wt.head_sha, 9)]
        stub_prs_by_branch(monkeypatch, replies)
        verdict = crw.evaluate_candidate(fx.repo, wt, "o/r")
        assert not verdict.safe
        assert verdict.reason.startswith("open_pr") and f"'{open_on}'" in verdict.reason

    def test_an_open_base_pr_keeps_a_head_that_is_already_in_main(self, fx, monkeypatch):
        wt = fx.worktree("x-r2", commit=False)
        stub_prs_by_branch(monkeypatch, {self.BASE: [self._pr("OPEN", wt.head_sha)]})
        verdict = crw.evaluate_candidate(fx.repo, wt, "o/r")
        assert not verdict.safe and verdict.reason.startswith("open_pr"), verdict.reason

    @pytest.mark.parametrize("locked", [True, False])
    @pytest.mark.parametrize("reply", [
        "", "not json", "{}", '["junk"]', '[{"number": 7}]', '[{"state": null}]', '[{"state": "DRAFT"}]',
    ])
    def test_an_unreadable_base_lookup_keeps_the_tree(self, fx, monkeypatch, tmp_path, locked, reply):
        wt = fx.worktree("x-r2", push=True)
        if not locked:
            git(fx.repo, "worktree", "unlock", str(wt.path))
            wt = crw.discover_candidates(fx.repo)[0]
        stub_prs_by_branch(monkeypatch, {self.ROUND: [self._pr("MERGED", wt.head_sha)], self.BASE: reply})
        decisions = {"x-r2": {"decision": "reject"}}
        verdict = crw.evaluate_candidate(fx.repo, wt, "o/r", decisions)
        assert not verdict.safe and verdict.reason.startswith("no_gh"), verdict.reason

    @pytest.mark.parametrize("branch_id, names", [
        ("x", ["dispatch/x"]),
        ("x-r2", ["dispatch/x-r2", "dispatch/x"]),
        ("x-r1-r2", ["dispatch/x-r1-r2", "dispatch/x-r1"]),
    ])
    def test_only_one_round_suffix_is_looked_up(self, fx, monkeypatch, branch_id, names):
        wt = fx.worktree(branch_id)
        asked = stub_prs_by_branch(monkeypatch, {"dispatch/x": [self._pr("MERGED", wt.head_sha)]})
        verdict = crw.evaluate_candidate(fx.repo, wt, "o/r")
        assert asked == names
        assert verdict.safe is ("dispatch/x" in names)
        if branch_id == "x":
            assert verdict.reason.endswith("MERGED PR voor 'dispatch/x'")


def write_decision(home: Path, project_id: str, dispatch_id: str, decision: str, log_project: str) -> None:
    state = home / ".vnx-data" / log_project / "state"
    state.mkdir(parents=True, exist_ok=True)
    record = {
        "decision_type": "outcome_decision", "project_id": project_id,
        "dispatch_id": dispatch_id, "decision": decision,
    }
    with open(state / "t0_decision_log.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


class TestClosedPr:
    """W3."""

    def test_closed_pr_at_head_with_remote_proof_releases_and_deletes_the_branch(self, fx, monkeypatch):
        wt = fx.worktree("x", push=True)
        stub_prs(monkeypatch, [{"number": 7, "state": "CLOSED", "headRefOid": wt.head_sha}])
        verdict = crw.evaluate_worktree(fx.repo, wt, "o/r")
        assert verdict.safe and verdict.delete_branch
        assert "CLOSED" in verdict.reason and "refs/heads/dispatch/x" in verdict.reason

    def test_closed_pr_without_remote_proof_releases_but_keeps_the_branch(self, fx, monkeypatch):
        wt = fx.worktree("x", push=False)
        stub_prs(monkeypatch, [{"number": 7, "state": "CLOSED", "headRefOid": wt.head_sha}])
        verdict = crw.evaluate_worktree(fx.repo, wt, "o/r")
        assert verdict.safe and not verdict.delete_branch
        assert "lokale branch blijft" in verdict.reason

    def test_closed_pr_with_failing_ls_remote_keeps_the_branch_and_says_why(self, fx, monkeypatch):
        wt = fx.worktree("x", push=True)
        stub_prs(monkeypatch, [{"number": 7, "state": "CLOSED", "headRefOid": wt.head_sha}])
        git(fx.repo, "remote", "set-url", "origin", str(fx.tmp / "gone.git"))
        verdict = crw.evaluate_worktree(fx.repo, wt, "o/r")
        assert verdict.safe and not verdict.delete_branch
        assert "ls-remote" in verdict.reason

    def test_closed_pr_whose_head_is_not_head_stays(self, fx, monkeypatch):
        wt = fx.worktree("x", push=True)
        stub_prs(monkeypatch, [{"number": 7, "state": "CLOSED", "headRefOid": git(fx.repo, "rev-parse", "main")}])
        assert not crw.evaluate_worktree(fx.repo, wt, "o/r").safe

    def test_closed_pr_with_uncommitted_work_stays(self, fx, monkeypatch):
        wt = fx.worktree("x", push=True)
        (wt.path / "a.txt").write_text("changed\n", encoding="utf-8")
        stub_prs(monkeypatch, [{"number": 7, "state": "CLOSED", "headRefOid": wt.head_sha}])
        verdict = crw.evaluate_worktree(fx.repo, wt, "o/r")
        assert not verdict.safe and "niet schoon" in verdict.reason

    def test_merged_pr_still_releases_with_branch_delete(self, fx, monkeypatch):
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [{"number": 7, "state": "MERGED", "headRefOid": wt.head_sha}])
        verdict = crw.evaluate_worktree(fx.repo, wt, "o/r")
        assert verdict.safe and verdict.delete_branch and "MERGED" in verdict.reason

    def test_open_pr_does_not_release(self, fx, monkeypatch):
        wt = fx.worktree("x", push=True)
        stub_prs(monkeypatch, [{"number": 7, "state": "OPEN", "headRefOid": wt.head_sha}])
        assert not crw.evaluate_worktree(fx.repo, wt, "o/r").safe


class TestSymlinkIsNotWork:
    """W4."""

    def _merged(self, fx, monkeypatch):
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [{"number": 7, "state": "MERGED", "headRefOid": wt.head_sha}])
        return wt

    def test_untracked_symlink_into_the_repo_releases(self, fx, monkeypatch):
        wt = self._merged(fx, monkeypatch)
        (fx.repo / ".venv").mkdir()
        os.symlink(fx.repo / ".venv", wt.path / ".venv")
        assert crw.evaluate_worktree(fx.repo, wt, "o/r").safe

    def test_symlink_to_a_missing_target_inside_the_repo_releases(self, fx, monkeypatch):
        wt = self._merged(fx, monkeypatch)
        os.symlink(fx.repo / "node_modules", wt.path / "node_modules")
        assert crw.evaluate_worktree(fx.repo, wt, "o/r").safe

    def test_symlink_pointing_outside_the_repo_blocks(self, fx, monkeypatch):
        wt = self._merged(fx, monkeypatch)
        outside = fx.tmp / "outside"
        outside.mkdir()
        os.symlink(outside, wt.path / "link")
        assert not crw.evaluate_worktree(fx.repo, wt, "o/r").safe

    def test_untracked_regular_file_blocks(self, fx, monkeypatch):
        wt = self._merged(fx, monkeypatch)
        (wt.path / "notes.txt").write_text("x\n", encoding="utf-8")
        assert not crw.evaluate_worktree(fx.repo, wt, "o/r").safe

    def test_untracked_directory_blocks(self, fx, monkeypatch):
        wt = self._merged(fx, monkeypatch)
        (wt.path / "dir").mkdir()
        (wt.path / "dir" / "f").write_text("x\n", encoding="utf-8")
        assert not crw.evaluate_worktree(fx.repo, wt, "o/r").safe

    def test_tracked_change_blocks_even_next_to_a_harmless_symlink(self, fx, monkeypatch):
        wt = self._merged(fx, monkeypatch)
        os.symlink(fx.repo / ".venv", wt.path / ".venv")
        (wt.path / "a.txt").write_text("changed\n", encoding="utf-8")
        assert not crw.evaluate_worktree(fx.repo, wt, "o/r").safe

    def test_staged_change_blocks(self, fx, monkeypatch):
        wt = self._merged(fx, monkeypatch)
        (wt.path / "b.txt").write_text("b\n", encoding="utf-8")
        git(wt.path, "add", "b.txt")
        assert not crw.evaluate_worktree(fx.repo, wt, "o/r").safe


class TestCleanCheckReadsBytes:
    """The clean check reads ``git status -z`` as bytes: a name with ``\\r`` or ``\\n`` is the
    name on disk, not a universal-newline rewrite of it."""

    @staticmethod
    def _make(path: Path, *, file: bool = False, link: bool = False, target: Path | None = None,
              name_file: str = "", name_link: str = "") -> None:
        try:
            if file:
                (path / name_file).write_text("work\n", encoding="utf-8")
            if link:
                os.symlink(target, path / name_link)
        except OSError as exc:
            pytest.skip(f"filesystem refuses the filename: {exc}")

    def test_cr_file_next_to_an_internal_symlink_named_with_newline_is_not_clean(self, fx):
        wt = fx.worktree("x")
        (fx.repo / ".venv").mkdir()
        self._make(wt.path, file=True, link=True, target=fx.repo / ".venv",
                   name_file="notes\r", name_link="notes\n")
        assert not crw.is_worktree_clean(wt.path, fx.repo)

    def test_untracked_file_with_a_newline_in_its_name_is_not_clean(self, fx):
        wt = fx.worktree("x")
        self._make(wt.path, file=True, name_file="a\nb")
        assert not crw.is_worktree_clean(wt.path, fx.repo)

    def test_only_an_internal_symlink_is_clean(self, fx):
        wt = fx.worktree("x")
        (fx.repo / ".venv").mkdir()
        os.symlink(fx.repo / ".venv", wt.path / ".venv")
        assert crw.is_worktree_clean(wt.path, fx.repo)

    def test_staged_rename_is_not_clean_and_second_path_is_not_judged_alone(self, fx):
        wt = fx.worktree("x")
        (fx.repo / ".venv").mkdir()
        # the rename source is itself named like an untracked internal symlink record
        git(wt.path, "mv", "a.txt", "renamed.txt")
        os.symlink(fx.repo / ".venv", wt.path / ".venv")
        assert not crw.is_worktree_clean(wt.path, fx.repo)

    def test_failing_git_status_is_not_clean(self, fx, tmp_path):
        assert not crw.is_worktree_clean(tmp_path / "missing", fx.repo)


def run_main(fx: Fixture, *extra: str) -> dict:
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = crw.main(["--repo-root", str(fx.repo), "--apply", "--json", *extra])
    assert rc == 0
    return json.loads(buf.getvalue())


class TestT0Reject:
    """W5."""

    def test_reject_releases_the_worktree_and_keeps_the_branch(self, fx, monkeypatch, tmp_path):
        monkeypatch.setenv("VNX_PROJECT_ID", "alpha")
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [])
        write_decision(tmp_path / "home", "alpha", "x", "reject", "alpha")
        report = run_main(fx)
        assert report["candidates"][0]["released"] is True, report["candidates"][0]["reason"]
        assert not wt.path.exists()
        assert fx.branch_exists("dispatch/x")

    def test_reject_in_another_projects_log_releases_nothing(self, fx, monkeypatch, tmp_path):
        monkeypatch.setenv("VNX_PROJECT_ID", "alpha")
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [])
        write_decision(tmp_path / "home", "beta", "x", "reject", "alpha")
        write_decision(tmp_path / "home", "beta", "x", "reject", "beta")
        report = run_main(fx)
        assert report["candidates"][0]["released"] is False
        assert wt.path.exists()

    def test_reject_followed_by_accept_releases_nothing(self, fx, monkeypatch, tmp_path):
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [])
        write_decision(tmp_path / "home", "alpha", "x", "reject", "alpha")
        write_decision(tmp_path / "home", "alpha", "x", "accept", "alpha")
        run_main(fx)
        assert wt.path.exists()

    def test_reject_with_a_dirty_tree_stays(self, fx, monkeypatch, tmp_path):
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [])
        write_decision(tmp_path / "home", "alpha", "x", "reject", "alpha")
        (wt.path / "a.txt").write_text("changed\n", encoding="utf-8")
        run_main(fx)
        assert wt.path.exists() and fx.branch_exists("dispatch/x")

    def test_project_id_comes_from_the_marker_when_the_env_is_unset(self, fx, monkeypatch, tmp_path):
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [])
        write_decision(tmp_path / "home", "alpha", "x", "reject", "alpha")
        run_main(fx)
        assert not wt.path.exists()

    def test_mismatching_env_project_is_refused_by_name(self, fx, monkeypatch, tmp_path, capsys):
        monkeypatch.setenv("VNX_PROJECT_ID", "beta")
        wt = fx.worktree("x")
        write_decision(tmp_path / "home", "alpha", "x", "reject", "alpha")
        rc = crw.main(["--repo-root", str(fx.repo), "--apply"])
        assert rc == 2
        err = capsys.readouterr().err
        assert "beta" in err and "alpha" in err
        assert wt.path.exists()


class TestRemovalBindsTheEvaluatedHead:
    """PR-4b round 2: the removal is bound to the HEAD ``evaluate_candidate``
    judged. A clean commit made between evaluation and the guard must not be
    removed, and its branch must not be deleted."""

    @staticmethod
    def _merged(fx, monkeypatch):
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [{"number": 7, "state": "MERGED", "headRefOid": wt.head_sha}])
        return wt

    def test_a_commit_after_evaluation_keeps_the_worktree_and_its_branch(self, fx, monkeypatch):
        wt = self._merged(fx, monkeypatch)
        verdict = crw.evaluate_candidate(fx.repo, wt, "o/r")
        assert verdict.safe and verdict.evaluated_head == wt.head_sha

        git(wt.path, "commit", "--allow-empty", "-q", "-m", "commit after evaluation")
        moved = git(wt.path, "rev-parse", "HEAD")
        assert moved != verdict.evaluated_head

        result = crw.remove_candidate(
            fx.repo, wt, expected_head=verdict.evaluated_head,
            delete_branch=verdict.delete_branch, dry_run=False,
        )

        assert result.released is False
        assert result.reason == "head_moved", result.detail
        assert verdict.evaluated_head[:12] in result.detail, result.detail
        assert moved[:12] in result.detail, result.detail
        assert wt.path.exists(), "the worktree must stay"
        assert fx.branch_exists("dispatch/x"), "the branch must stay"

    def test_an_unchanged_head_still_removes_and_deletes_the_branch(self, fx, monkeypatch):
        wt = self._merged(fx, monkeypatch)
        verdict = crw.evaluate_candidate(fx.repo, wt, "o/r")
        assert verdict.safe and verdict.evaluated_head == wt.head_sha

        result = crw.remove_candidate(
            fx.repo, wt, expected_head=verdict.evaluated_head,
            delete_branch=verdict.delete_branch, dry_run=False,
        )

        assert result.released is True, result.detail
        assert result.reason == "removed"
        assert not wt.path.exists()
        assert not fx.branch_exists("dispatch/x")
        assert [r["trigger"] for r in recorded_removals(Path.home(), wt.path)] == ["worktree_remove:x"]


class TestSafety:
    """W6."""

    def test_without_apply_nothing_changes(self, fx, monkeypatch, tmp_path):
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [{"number": 7, "state": "MERGED", "headRefOid": wt.head_sha}])
        rc = crw.main(["--repo-root", str(fx.repo), "--json"])
        assert rc == 0
        assert wt.path.exists() and fx.branch_exists("dispatch/x")
        assert any(w.dispatch_dir_id == "x" for w in crw.discover_candidates(fx.repo))

    def test_current_worktree_stays(self, fx, monkeypatch):
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [{"number": 7, "state": "MERGED", "headRefOid": wt.head_sha}])
        monkeypatch.setenv("VNX_DISPATCH_ID", "x")
        run_main(fx)
        assert wt.path.exists()

    def test_cwd_inside_the_worktree_stays(self, fx, monkeypatch):
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [{"number": 7, "state": "MERGED", "headRefOid": wt.head_sha}])
        monkeypatch.chdir(wt.path)
        run_main(fx)
        assert wt.path.exists()

    def test_a_feature_worktree_in_the_create_root_is_no_candidate(self, fx, monkeypatch):
        """``vnx_worktree_setup.sh create`` puts ``wt-<name>`` there; it belongs to a person, not to the sweep."""
        (fx.tmp / "vol").mkdir()
        monkeypatch.setenv("VNX_WORKTREE_ROOT", f"{fx.tmp}/vol/{{project}}")
        monkeypatch.setattr(crw, "get_repo_slug", lambda _root: "o/r")
        stub_prs(monkeypatch, [])
        path = fx.tmp / "vol" / "alpha" / "wt-fp04"
        git(fx.repo, "worktree", "add", "-q", "-b", "vnx/fp04", str(path), "main")
        report = path / ".vnx-data" / "unified_reports" / "r.md"
        report.parent.mkdir(parents=True)
        report.write_text("unmerged report\n", encoding="utf-8")
        os.utime(path / ".git", (0, 0))  # far older than any age limit, whatever the clock says
        assert run_main(fx)["candidates"] == []
        assert report.read_text(encoding="utf-8") == "unmerged report\n" and fx.branch_exists("vnx/fp04")

    def test_repo_root_is_required(self):
        with pytest.raises(SystemExit):
            crw.main([])

    def test_an_unlocked_worktree_is_a_candidate_too(self, fx, monkeypatch):
        """PR-4b: the sweep's candidates come from the inventory, so dropping the
        preserve lock no longer hides a tree from it. The guard, not the sweep,
        then decides whether it may go."""
        wt = fx.worktree("x")
        git(fx.repo, "worktree", "unlock", str(wt.path))
        candidates = [c for c in crw.discover_candidates(fx.repo) if c.dispatch_dir_id == "x"]
        assert len(candidates) == 1 and candidates[0].lock_reason is None
        assert candidates[0].kind == "dispatch"

    def test_a_guarded_refusal_leaves_the_preserve_lock_in_place(self, fx, monkeypatch):
        """A locked tree the guard keeps must stay LOCKED: the sweep drops the
        lock only inside the guard's removal, never while it is still judging."""
        import dispatch_process_registry as registry

        wt = fx.worktree("x")
        git(fx.repo, "merge", "-q", "--no-ff", "-m", "merge", "dispatch/x")
        git(fx.repo, "push", "-q", "origin", "main")
        git(fx.repo, "fetch", "-q", "origin")
        # The member snapshot runs `ps`, which a sandbox refuses: nothing would be recorded
        # and there would be no holder for the guard to be unsure about.
        monkeypatch.setattr(registry, "_snapshot_group_members", lambda pgid: [os.getpid()])
        registry.record_dispatch_pgids("x", [os.getpgid(0)], repo_root=fx.repo)
        assert registry.load_dispatch_pgids("x", repo_root=fx.repo) == [os.getpgid(0)]

        def _denied(pid):
            raise PermissionError(f"not allowed to inspect {pid}")

        monkeypatch.setattr(os, "getpgid", _denied)
        report = run_main(fx)
        candidate = report["candidates"][0]
        assert candidate["released"] is False
        assert candidate["guard_reason"] == "liveness_unknown", candidate
        assert wt.path.exists()
        assert "locked" in git(fx.repo, "worktree", "list", "--porcelain")


def _lock_line(repo: Path, path: Path) -> str:
    """The ``locked`` line ``git worktree list --porcelain`` prints for *path*."""
    for block in git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        if lines and lines[0] == f"worktree {path}":
            for line in lines[1:]:
                if line == "locked" or line.startswith("locked "):
                    return line
    return ""


def _inject_when_the_repository_lock_is_taken(monkeypatch, action) -> None:
    """Run *action* the moment the guard acquires the repository lock.

    That is the window the guard's under-lock revalidation exists for: the
    tree gets written into or committed to while the guard waits for the lock,
    after its first evidence sample has already passed. The public
    ``before_remove`` hook cannot be used for this any more: it now runs only
    after that revalidation, immediately before the removal.
    """
    import contextlib

    import worktree_removal_guard as guard

    real_lock = guard._worktree_lock

    @contextlib.contextmanager
    def lock_then_inject(root):
        with real_lock(root):
            action()
            yield

    monkeypatch.setattr(guard, "_worktree_lock", lock_then_inject)


class TestAGuardedRefusalKeepsTheLock:
    """OI-2418 / PR-4b round 3: a tree the guard keeps keeps its lock.

    The preserve lock may be dropped only for a removal that happens: the
    guard calls the unlock hook after the under-lock revalidation and after
    the removal decision is written, immediately before ``git worktree
    remove``. Every refusal below fires under that lock, so no lock may be
    gone with the tree still standing.
    """

    def test_dirty_under_the_repository_lock_keeps_the_preserve_lock(self, fx, monkeypatch):
        wt = fx.worktree("x")
        injected = wt.path / "late-write.txt"
        _inject_when_the_repository_lock_is_taken(
            monkeypatch, lambda: injected.write_text("late write\n", encoding="utf-8"),
        )

        result = crw.remove_candidate(
            fx.repo, wt, expected_head=wt.head_sha, delete_branch=True, dry_run=False,
        )

        assert result.released is False
        assert result.reason == "dirty", result.detail
        assert wt.path.exists() and injected.exists(), "a tree made dirty under the lock must survive"
        assert _lock_line(fx.repo, wt.path), "a kept tree must keep its preserve lock"

    def test_head_moved_under_the_repository_lock_keeps_the_preserve_lock(self, fx, monkeypatch):
        wt = fx.worktree("x")

        def late_commit() -> None:
            git(wt.path, "commit", "--allow-empty", "-q", "-m", "late commit under the lock")

        _inject_when_the_repository_lock_is_taken(monkeypatch, late_commit)

        result = crw.remove_candidate(
            fx.repo, wt, expected_head=wt.head_sha, delete_branch=True, dry_run=False,
        )

        assert result.released is False
        assert result.reason == "head_moved", result.detail
        assert wt.path.exists(), "a tree that moved under the lock must survive"
        assert _lock_line(fx.repo, wt.path), "a kept tree must keep its preserve lock"
        assert fx.branch_exists("dispatch/x"), "the branch must stay"

    def test_an_unrecorded_removal_decision_keeps_the_preserve_lock(self, fx, monkeypatch):
        import types

        import state_mutation

        wt = fx.worktree("x")
        monkeypatch.setattr(
            state_mutation, "emit_state_mutation",
            lambda *a, **kw: types.SimpleNamespace(status="skipped"),
        )

        result = crw.remove_candidate(
            fx.repo, wt, expected_head=wt.head_sha, delete_branch=True, dry_run=False,
        )

        assert result.released is False
        assert result.reason == "decision_unrecorded", result.detail
        assert wt.path.exists()
        assert _lock_line(fx.repo, wt.path), "a tree with no recorded decision must keep its preserve lock"

    def test_a_failed_removal_puts_the_preserve_lock_back(self, fx, monkeypatch):
        """Even after the unlock, a removal that does not happen is re-locked."""
        import worktree_removal_guard as guard

        wt = fx.worktree("x")
        real_git = guard._git

        def failing_remove(cwd, args):
            if list(args)[:2] == ["worktree", "remove"]:
                return False, "simulated removal failure"
            return real_git(cwd, args)

        monkeypatch.setattr(guard, "_git", failing_remove)

        result = crw.remove_candidate(
            fx.repo, wt, expected_head=wt.head_sha, delete_branch=True, dry_run=False,
        )

        assert result.released is False
        assert result.reason == "remove_failed", result.detail
        assert wt.path.exists()
        assert _lock_line(fx.repo, wt.path), "a kept tree must be locked again"
        assert result.errors == [], result.errors

    def test_a_passed_removal_unlocks_and_removes(self, fx, monkeypatch):
        """The hook still runs for the removal it was made for."""
        wt = fx.worktree("x")

        result = crw.remove_candidate(
            fx.repo, wt, expected_head=wt.head_sha, delete_branch=True, dry_run=False,
        )

        assert result.released is True, result.detail
        assert result.reason == "removed"
        assert not wt.path.exists()
        assert not fx.branch_exists("dispatch/x")
        assert [r["trigger"] for r in recorded_removals(Path.home(), wt.path)] == ["worktree_remove:x"]


class TestArchiveCompressionSweep:
    """eventarchief-compressie C3: after its own work the sweep compresses the archive, fail-open."""

    @staticmethod
    def _archive(tmp_path: Path, name: str, data: bytes) -> Path:
        directory = tmp_path / "home" / ".vnx-data" / "alpha" / "events" / "archive" / "T1"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.ndjson"
        path.write_bytes(data)
        old = time.time() - 30 * 86400
        os.utime(path, (old, old))
        return path

    def _released(self, fx, monkeypatch, tmp_path, capsys, *extra) -> tuple[dict, str]:
        wt = fx.worktree("x")
        stub_prs(monkeypatch, [])
        write_decision(tmp_path / "home", "alpha", "x", "reject", "alpha")
        report = run_main(fx, *extra)
        assert report["candidates"][0]["released"] is True and not wt.path.exists()
        return report, capsys.readouterr().err

    def test_apply_compresses_old_plain_archives_of_the_store(self, fx, monkeypatch, tmp_path, capsys):
        plain = self._archive(tmp_path, "d1", b'{"a":1}\n')
        _, err = self._released(fx, monkeypatch, tmp_path, capsys)
        assert not plain.exists()
        assert gzip.decompress(plain.with_name("d1.ndjson.gz").read_bytes()) == b'{"a":1}\n'
        assert "archiefcompressie {'compressed': 1} gestopt=done" in err

    def test_a_symlinked_terminal_directory_is_skipped_and_logged(self, fx, monkeypatch, tmp_path, capsys):
        real = self._archive(tmp_path, "d1", b'{"a":1}\n')
        archive = real.parent.parent
        outside = tmp_path / "outside"
        outside.mkdir()
        target = outside / "old.ndjson"
        target.write_bytes(b"keep\n")
        old = time.time() - 30 * 86400
        os.utime(target, (old, old))
        (archive / "T2").symlink_to(outside, target_is_directory=True)
        _, err = self._released(fx, monkeypatch, tmp_path, capsys)
        assert target.read_bytes() == b"keep\n" and not (outside / "old.ndjson.gz").exists()
        assert f"archiefmap overgeslagen: {archive / 'T2'} -> {outside.resolve()}" in err
        assert not real.exists() and real.with_name("d1.ndjson.gz").exists()

    def test_a_symlinked_archive_root_is_refused_and_logged(self, fx, monkeypatch, tmp_path, capsys):
        real = self._archive(tmp_path, "d1", b'{"a":1}\n')
        archive = real.parent.parent
        moved = tmp_path / "moved"
        archive.rename(moved)
        archive.symlink_to(moved, target_is_directory=True)
        _, err = self._released(fx, monkeypatch, tmp_path, capsys)
        assert (moved / "T1" / "d1.ndjson").exists() and not list(moved.rglob("*.gz"))
        assert f"archiefwortel geweigerd: {archive}" in err and "archiefcompressie {" not in err

    def test_dry_run_compresses_nothing(self, fx, tmp_path):
        plain = self._archive(tmp_path, "d1", b'{"a":1}\n')
        assert crw.main(["--repo-root", str(fx.repo), "--json"]) == 0
        assert plain.exists() and not plain.with_name("d1.ndjson.gz").exists()

    def test_a_raising_compressor_keeps_exit_code_and_work_and_logs_one_line(self, fx, monkeypatch, tmp_path, capsys):
        import event_archive_compress

        def boom(*_args, **_kwargs):
            raise PermissionError("archief onleesbaar")

        monkeypatch.setattr(event_archive_compress, "compress_archive_round", boom)
        plain = self._archive(tmp_path, "d1", b'{"a":1}\n')
        _, err = self._released(fx, monkeypatch, tmp_path, capsys)  # asserts rc 0 and the release
        assert "archiefcompressie mislukt: PermissionError: archief onleesbaar" in err
        assert plain.exists()

    def test_a_divergent_pair_is_logged_and_kept(self, fx, monkeypatch, tmp_path, capsys):
        plain = self._archive(tmp_path, "d1", b"one\n")
        gz = plain.with_name("d1.ndjson.gz")
        gz.write_bytes(gzip.compress(b"other\n"))
        _, err = self._released(fx, monkeypatch, tmp_path, capsys)
        assert f"divergent paar blijft staan: {plain} {gz}" in err
        assert plain.read_bytes() == b"one\n" and gzip.decompress(gz.read_bytes()) == b"other\n"


@pytest.mark.parametrize("code, says, rejected", [(1, "[]", True), (0, "", True), (0, "[]", False)])
def test_no_answer_of_gh_keeps_the_worktree_and_the_branch(fx, monkeypatch, tmp_path, code, says, rejected):
    """A ``gh`` that fails or gives no text keeps a rejected tree too, which goes when GitHub knows no pull request."""
    stub = tmp_path / "gh"
    stub.write_text(f"#!/bin/sh\necho \"$1\" >> '{stub}.asked'\nprintf '%s' '{says}'\nexit {code}\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("VNX_PROJECT_ID", "alpha")
    monkeypatch.setattr(crw, "run_gh_commit_pulls", REAL_COMMIT_PULLS)
    monkeypatch.setattr(crw, "get_repo_slug", lambda root: "o/r")
    wt = fx.worktree("x")
    if rejected:
        write_decision(tmp_path / "home", "alpha", "x", "reject", "alpha")
    (entry,) = run_main(fx)["candidates"]
    assert (entry["released"], wt.path.exists(), fx.branch_exists("dispatch/x")) == (False, True, True)
    assert entry["reason"].startswith(crw.REASON_NO_GH) is rejected, entry["reason"]
    assert set(Path(f"{stub}.asked").read_text(encoding="utf-8").split()) == ({"pr"} if rejected else {"pr", "api"})
