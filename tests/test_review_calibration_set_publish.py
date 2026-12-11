"""review_calibration_set: propose, approve and publish through the real command (ADR-103, I3)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_review_calibration_set import CASES, SET, commit_base, git, rcs, write_version

SCRIPT = Path(rcs.__file__)
NAME = "Zorblatt"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    names = tmp_path / "names.txt"
    names.write_text(NAME + "\n")
    monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(names))
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    write_version(root, 1, CASES)
    (root / SET / "CURRENT").write_text("v1\n")
    (root / "a.py").write_text("x = 1\n")
    commit_base(root)
    (root / "a.py").write_text("x = 1\ny = 2\n")
    git(root, "commit", "-qam", "head")
    return root


def head(repo):
    return git(repo, "rev-parse", "HEAD")


def record(repo, gate="codex_gate", message="the cache key drops the tenant id", **over):
    results = repo.parent / "state" / "review_gates" / "results"
    results.mkdir(parents=True, exist_ok=True)
    body = {"pr_number": 7, "commit_sha": head(repo), "status": "completed",
            "blocking_findings": [{"severity": "error", "message": message, "file_path": "a.py"}], **over}
    (results / f"pr-7-{gate}.json").write_text(json.dumps(body))


def run(repo, capsys, *argv):
    code = rcs.main([*argv, "--root", str(repo)])
    cap = capsys.readouterr()
    return code, cap.out + cap.err


def propose(repo, capsys):
    return run(repo, capsys, "propose", "--pr", "7", "--head", head(repo),
               "--state-dir", str(repo.parent / "state"))


def drafts(repo):
    return sorted((repo / SET / "drafts").glob("*.json"))


def edit(path, **changes):
    case = {**json.loads(path.read_text()), "mechanism_terms": ["cache key", "tenant"], **changes}
    path.write_text(json.dumps(case))
    return rcs.digest(case)


def approved(repo, capsys, **changes):
    record(repo)
    assert propose(repo, capsys)[0] == 0
    new = edit(drafts(repo)[0], **changes)
    code, out = run(repo, capsys, "approve", new, "--by", "operator")
    assert code == 0, out
    return drafts(repo)[0]


def current(repo):
    return (repo / SET / "CURRENT").read_text().strip()


def test_confirmed_round_becomes_a_draft_and_publishes(repo, capsys):
    approved(repo, capsys)
    assert current(repo) == "v1"  # a draft is next to the set, never in it
    code, out = run(repo, capsys, "publish")
    assert code == 0 and current(repo) == "v2", out
    new = [c for c in json.loads((repo / SET / "v2" / "cases.json").read_text()) if c["pr"] == 7]
    assert new[0]["group"] == "A" and new[0]["sha"] == head(repo) and new[0]["fault_lines"] == {"a.py": [[2, 2]]}
    assert run(repo, capsys, "verify")[0] == 0
    saved = json.loads(next((repo / SET / "approvals").glob("*.json")).read_text())
    assert saved["approved_by"] == "operator" and saved["approved_at"] and saved["digest"] == rcs.digest(new[0])
    code, out = run(repo, capsys, "publish")
    assert code == 1 and "no approved draft" in out


def test_a_second_seat_blocker_is_a_group_b_draft(repo, capsys):
    record(repo, gate="deepseek_gate")
    assert propose(repo, capsys)[0] == 0
    assert json.loads(drafts(repo)[0].read_text())["group"] == "B"


@pytest.mark.parametrize("over", [
    {"commit_sha": "b" * 40}, {"commit_sha": None}, {"pr_number": 70}, {"status": None},
    {"status": "unavailable"}, {"status": "mystery"}, {"blocking_findings": []}, {"blocking_findings": None},
    {"blocking_findings": "x"}, {"blocking_findings": [{"message": "m"}]},
    {"blocking_findings": [{"severity": "warning", "message": "m"}]},
    {"blocking_findings": [{"severity": "error", "message": None}]},
    {"calibration": {"reask_result": "confirmed_advisory"}}, {"calibration": {}}, {"calibration": "x"},
])
def test_head_without_a_confirmed_blocker_is_refused(repo, capsys, over):
    record(repo, **over)
    code, out = propose(repo, capsys)
    assert code == 1 and "no confirmed blocker" in out and not drafts(repo), out


def test_missing_and_corrupt_results_are_refused_apart(repo, capsys):
    code, out = propose(repo, capsys)
    assert code == 1 and "no review-gate result" in out
    record(repo)
    (repo.parent / "state" / "review_gates" / "results" / "pr-7-deepseek_gate.json").write_text("{")
    code, out = propose(repo, capsys)
    assert code == 1 and "not valid JSON" in out and not drafts(repo)


@pytest.mark.parametrize("bad,guard", [("sk-" + "a1" * 12, "secret_patterns"), (NAME, "private_names")])
def test_import_is_refused_by_guard_name_without_the_match(repo, capsys, bad, guard):
    record(repo, message=f"leaks {bad} here")
    code, out = propose(repo, capsys)
    assert code == 1 and guard in out and bad not in out and not drafts(repo)


def test_unavailable_guard_refuses(repo, capsys, monkeypatch):
    record(repo)
    monkeypatch.setenv("VNX_PRIVATE_NAMES_FILE", str(repo / "absent.txt"))
    code, out = propose(repo, capsys)
    assert code == 1 and "guard unavailable" in out and not drafts(repo)


def test_approval_does_not_cover_an_edited_draft(repo, capsys):
    path = approved(repo, capsys)
    old = rcs.digest(json.loads(path.read_text()))
    new = edit(path, fault_mechanism="the cache key drops the tenant id again")
    code, out = run(repo, capsys, "publish")
    assert code == 1 and "edited after approval" in out and current(repo) == "v1"
    assert new in out  # the refusal names the digest a human has to read and approve
    code, out = run(repo, capsys, "approve", old)  # the old content no longer exists
    assert code == 1 and "no draft has this digest" in out
    code, out = run(repo, capsys, "approve", path.stem)  # the proposed name of an edited draft
    assert code == 1 and new in out
    assert run(repo, capsys, "approve", "../x")[0] == 1


@pytest.mark.parametrize("changes,check", [
    ({"fault_mechanism": "cache key tenant sk-" + "b2" * 12}, "secret_patterns"),
    ({"fault_mechanism": f"cache key tenant {NAME}"}, "private_names"),
    ({"fault_mechanism": "cache key tenant /Users/" + "someone/x"}, "path check"),
    ({"fault_files": ["../a.py"], "fault_lines": {"../a.py": [[1, 1]]}}, "path check"),
    ({"fault_files": ["/etc/hosts"], "fault_lines": {"/etc/hosts": [[1, 1]]}}, "path check"),
    ({"fault_files": ["gone.py"], "fault_lines": {"gone.py": [[1, 1]]}}, "path check"),
    ({"mechanism_terms": ["absent", "tenant"]}, "mechanism_terms"),
    ({"fault_lines": {"a.py": []}}, "fault_lines"),
    ({"id": "A1"}, "already in the set"),
])
def test_publish_checks_the_approved_draft_as_edited(repo, capsys, changes, check):
    approved(repo, capsys, **changes)
    code, out = run(repo, capsys, "publish")
    assert code == 1 and check in out and current(repo) == "v1" and not (repo / SET / "v2").exists(), out
    assert NAME not in out and "b2b2" not in out


def test_two_concurrent_publishes_have_one_winner(repo, capsys):
    approved(repo, capsys)
    argv = [sys.executable, str(SCRIPT), "publish", "--root", str(repo)]
    procs = [subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ))
             for _ in range(2)]
    for p in procs:
        p.communicate(timeout=60)
    assert sorted(p.returncode for p in procs) == [0, 1]
    assert current(repo) == "v2" and not (repo / SET / "v3").exists()


def test_interrupted_publish_keeps_the_old_version_and_is_cleaned_up(repo, capsys):
    approved(repo, capsys)
    code = ("import os, sys; sys.path.insert(0, sys.argv[1]); import review_calibration_set as r\n"
            "real = r.atomic_write_text\n"
            "r.atomic_write_text = lambda p, t: os._exit(9) if p.name == 'CURRENT' else real(p, t)\n"
            "r.main(['publish', '--root', sys.argv[2]])")
    proc = subprocess.run([sys.executable, "-c", code, str(SCRIPT.parent), str(repo)], capture_output=True)
    assert proc.returncode == 9 and current(repo) == "v1" and (repo / SET / "v2" / "lock.json").is_file()
    assert run(repo, capsys, "verify")[0] == 0
    (repo / SET / "v2" / "lock.json").unlink()  # half a snapshot
    (repo / SET / "CURRENT").write_text("v2")
    assert run(repo, capsys, "verify")[0] == 1  # a pointer to an incomplete version is detected
    (repo / SET / "CURRENT").write_text("v1")
    code, out = run(repo, capsys, "publish")
    assert code == 0 and current(repo) == "v2" and run(repo, capsys, "verify")[0] == 0, out


def test_foreign_content_in_the_next_version_is_not_removed(repo, capsys):
    approved(repo, capsys)
    (repo / SET / "v2").mkdir()
    (repo / SET / "v2" / "notes.txt").write_text("keep")
    code, out = run(repo, capsys, "publish")
    assert code == 1 and "v2" in out and (repo / SET / "v2" / "notes.txt").read_text() == "keep"


@pytest.mark.parametrize("folder", ["drafts", "approvals"])
def test_unreviewed_calibration_files_are_ignored_by_git(folder):
    path = f"{SET}/{folder}/{'a' * 64}.json"
    proc = subprocess.run(["git", "-C", str(SCRIPT.parents[1]), "check-ignore", "-v", path],
                          capture_output=True, text=True)
    assert proc.returncode == 0, f"{path} is not ignored: {proc.stderr}"
    assert proc.stdout.startswith(".gitignore:"), proc.stdout  # not a rule local to this machine
