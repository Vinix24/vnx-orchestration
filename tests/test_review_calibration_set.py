"""review_calibration_set: verify and build, through the real command (ADR-103)."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import review_calibration_set as rcs  # noqa: E402

SET = "benchmarks/reviewer_calibration"


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@e.x", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def commit_base(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")


CASES = [{"id": f"A{i}", "group": "A", "pr": 2340 + i, "sha": "a" * 40} for i in (1, 2, 3)]


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    write_version(tmp_path, 1, CASES)
    (tmp_path / SET / "CURRENT").write_text("v1\n")
    return tmp_path


def run(repo, capsys):
    code = rcs.main(["verify", "--root", str(repo)])
    cap = capsys.readouterr()
    return code, cap.out + cap.err


def write_version(repo, n, cases, lock=True):
    d = repo / SET / f"v{n}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "cases.json").write_text(json.dumps(cases, separators=(",", ":")))
    if lock:
        (d / "lock.json").write_text(json.dumps(rcs.make_lock(n, cases)))


def test_committed_set_verifies_alone_and_against_a_base(repo, capsys):
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    code, out = run(repo, capsys)  # no set on origin/main yet: version 1 accepted
    assert code == 0 and "v1 valid: 3 cases" in out, out
    commit_base(repo)
    assert run(repo, capsys)[0] == 0


def test_set_not_on_base_refuses_a_version_above_one(repo, capsys):
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    cases = json.loads((repo / SET / "v1" / "cases.json").read_text())
    write_version(repo, 2, cases)
    (repo / SET / "CURRENT").write_text("v2")
    code, out = run(repo, capsys)
    assert code == 1 and "only version 1" in out


def test_case_edit_without_bump_is_refused(repo, capsys):
    commit_base(repo)
    p = repo / SET / "v1" / "cases.json"
    p.write_text(p.read_text().replace('"pr":2341', '"pr":9999', 1))
    code, out = run(repo, capsys)
    assert code == 1 and "case hash differs" in out


def test_rehash_of_edited_cases_at_same_version_is_refused(repo, capsys):
    commit_base(repo)
    cases = json.loads((repo / SET / "v1" / "cases.json").read_text())
    cases[0]["pr"] = 1
    write_version(repo, 1, cases)  # consistent lock, same version
    code, out = run(repo, capsys)
    assert code == 1 and "changed at the same version" in out


def test_proper_bump_passes_and_skipped_or_lower_version_is_refused(repo, capsys):
    commit_base(repo)
    cases = json.loads((repo / SET / "v1" / "cases.json").read_text())
    cases[0]["pr"] = 1
    write_version(repo, 2, cases)
    (repo / SET / "CURRENT").write_text("v2")
    assert run(repo, capsys)[0] == 0
    write_version(repo, 3, cases)
    write_version(repo, 4, cases)
    (repo / SET / "CURRENT").write_text("v4")
    code, out = run(repo, capsys)
    assert code == 1 and "skips v2" in out
    (repo / SET / "CURRENT").write_text("v2")
    shutil.rmtree(repo / SET / "v3")
    shutil.rmtree(repo / SET / "v4")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "v2")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / SET / "CURRENT").write_text("v1")
    code, out = run(repo, capsys)
    assert code == 1 and "lower than v2" in out


def test_lock_changed_without_cases_is_refused(repo, capsys):
    commit_base(repo)
    p = repo / SET / "v1" / "lock.json"
    lock = json.loads(p.read_text())
    lock["set_digest"] = "0" * 64
    p.write_text(json.dumps(lock))
    code, out = run(repo, capsys)
    assert code == 1 and "set digest differs" in out


def test_cases_changed_with_stale_lock_is_refused(repo, capsys):
    commit_base(repo)
    cases = json.loads((repo / SET / "v1" / "cases.json").read_text())
    cases[0]["pr"] = 1
    write_version(repo, 1, cases, lock=False)
    code, out = run(repo, capsys)
    assert code == 1 and "case hash differs" in out


def test_current_naming_a_missing_directory_is_refused(repo, capsys):
    (repo / SET / "CURRENT").write_text("v3")
    code, out = run(repo, capsys)
    assert code == 1 and "does not exist" in out
    (repo / SET / "CURRENT").write_text("../v1")
    assert run(repo, capsys)[0] == 1


def test_corrupt_and_non_finite_cases_are_refused(repo, capsys):
    commit_base(repo)
    p = repo / SET / "v1" / "cases.json"
    p.write_text('[{"id": "A1", "pr": NaN}]')
    code, out = run(repo, capsys)
    assert code == 1 and "non-finite" in out


def bumped_base(repo):
    write_version(repo, 2, CASES)
    (repo / SET / "CURRENT").write_text("v2")
    commit_base(repo)


def test_older_version_edited_after_a_bump_is_refused(repo, capsys):
    bumped_base(repo)
    write_version(repo, 1, [{**CASES[0], "pr": 1}, *CASES[1:]])  # consistent lock, v1 rewritten
    code, out = run(repo, capsys)
    assert code == 1 and "older version v1 changed" in out


def test_older_version_removed_after_a_bump_is_refused(repo, capsys):
    bumped_base(repo)
    shutil.rmtree(repo / SET / "v1")
    code, out = run(repo, capsys)
    assert code == 1 and "older version v1 was removed" in out


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q")
    (src / "a.py").write_text("x = 1\n")
    git(src, "add", "-A")
    git(src, "commit", "-qm", "one")
    (src / "a.py").write_text("x = 1\ny = 2\nz = 3\n")
    git(src, "commit", "-qam", "two")
    return src


def entry(sha):
    return {"id": "A1", "group": "A", "pr": 1, "sha": sha, "fault": "the y value is wrong here",
            "fault_files": ["a.py"]}


def test_build_resolves_prefix_and_lines(source):
    full = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    case = rcs.build_case(source, entry(full[:8]), ["y value", "wrong"])
    assert case["sha"] == full and case["fault_lines"] == {"a.py": [[2, 3]]}


@pytest.mark.parametrize("prefix", ["deadbeef", "zzzzzzzz", "abc", ""])
def test_build_refuses_unknown_or_malformed_prefix(source, prefix):
    with pytest.raises(rcs.SetError):
        rcs.build_case(source, entry(prefix), ["y value", "wrong"])


def test_build_refuses_ambiguous_prefix(source):
    tree = subprocess.run(["git", "-C", str(source), "write-tree"], capture_output=True, text=True).stdout.strip()
    seen = {}
    for i in range(3000):  # commit-tree only: cheap, until two commits share a 4-char prefix
        sha = subprocess.run(["git", "-C", str(source), "commit-tree", tree, "-m", f"c{i}"],
                             capture_output=True, text=True).stdout.strip()
        if sha[:4] in seen:
            git(source, "update-ref", "refs/heads/x1", seen[sha[:4]])
            git(source, "update-ref", "refs/heads/x2", sha)
            with pytest.raises(rcs.SetError, match="ambiguous"):
                rcs.resolve_sha(source, sha[:4])
            return
        seen[sha[:4]] = sha
    pytest.fail("no shared 4-char prefix found")


def test_build_refuses_terms_not_in_the_sentence(source):
    full = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    with pytest.raises(rcs.SetError):
        rcs.build_case(source, entry(full), ["y value"])
    with pytest.raises(rcs.SetError):
        rcs.build_case(source, entry(full), ["y value", "absent"])
