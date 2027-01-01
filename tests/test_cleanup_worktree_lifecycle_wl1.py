"""WL-1: PR by commit, lane files, the cleanup beacon. Real git repos;
only the two GitHub calls and the repo slug are stubbed."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import worktree_removal_guard as guard  # noqa: E402
from test_cleanup_reviewed_worktrees import crw, fx, git, run_main, stub_prs  # noqa: E402, F401

REAL_COMMIT_PULLS = crw.run_gh_commit_pulls  # read at import, before the fx fixture stubs it
MERGED = {"number": 8, "state": "closed", "merged_at": "2026-12-01T00:00:00Z"}
OPEN = {"number": 9, "state": "open", "merged_at": None}


def stub(monkeypatch, reply) -> None:
    raw = reply if isinstance(reply, str) else json.dumps(reply)
    stub_prs(monkeypatch, [])
    monkeypatch.setattr(crw, "get_repo_slug", lambda root: "o/r")
    monkeypatch.setattr(crw, "run_gh_commit_pulls", lambda slug, sha: raw, raising=False)


@pytest.mark.parametrize("locked", [True, False])
@pytest.mark.parametrize("reply, released", [
    ([MERGED], True), ([MERGED, OPEN], False), ([], False), ("", False), ("{}", False),
    ([MERGED, {"number": 9, "state": "closed"}], False), ([MERGED, {"number": 9, "merged_at": None}], False),
    ([MERGED, {**OPEN, "state": "unknown"}], False), ([{**MERGED, "merged_at": 5}], False),
])
def test_a_commit_pushed_under_another_name_is_judged_by_its_pull_requests(fx, monkeypatch, locked, reply, released):
    wt = fx.worktree("x")
    git(wt.path, "push", "-q", "origin", "HEAD:refs/heads/other")
    git(fx.repo, "update-ref", "-d", "refs/remotes/origin/other")  # deleted after the squash merge
    if not locked:
        git(fx.repo, "worktree", "unlock", str(wt.path))
    stub(monkeypatch, reply)
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is released, entry
    assert wt.path.exists() is not released
    assert fx.branch_exists("dispatch/x"), "no remote proof of HEAD under its own name or PR ref"


def test_a_detached_locked_tree_with_a_merged_pr_is_released(fx, monkeypatch):
    git((wt := fx.worktree("x")).path, "checkout", "-q", "--detach")
    stub(monkeypatch, [MERGED])
    assert run_main(fx)["candidates"][0]["released"] is True and not wt.path.exists()


LANE = {".vnx/report/x.md": b"report\n", ".vnx/report/x.junit.xml": b"<x/>\n", ".vnx/pr/x.pre-push.json": b"{}\n"}


def lane_tree(fx, monkeypatch):
    wt = fx.worktree("x")
    stub(monkeypatch, [MERGED])
    for rel, data in LANE.items():
        (wt.path / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt.path / rel).write_bytes(data)
    return wt, Path.home() / ".vnx-data" / "alpha" / "salvage" / "lane-files" / wt.path.name


def test_a_tree_with_only_lane_files_is_archived_and_released(fx, monkeypatch):
    wt, archive = lane_tree(fx, monkeypatch)
    reports = Path.home() / ".vnx-data" / "alpha" / "unified_reports"
    reports.mkdir()
    (reports / "collected.md").write_bytes(LANE[".vnx/report/x.md"])
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is True and not wt.path.exists(), entry
    assert not (archive / ".vnx/report/x.md").exists(), "exact bytes in unified_reports are not copied"
    for rel in (".vnx/report/x.junit.xml", ".vnx/pr/x.pre-push.json"):
        assert (archive / rel).read_bytes() == LANE[rel]


@pytest.mark.parametrize("case", ["other-file", "symlink", "nested", "changed"])
def test_anything_more_than_unchanged_lane_files_keeps_the_tree(fx, monkeypatch, case):
    wt, _archive = lane_tree(fx, monkeypatch)
    if case == "other-file":
        (wt.path / "notes.txt").write_text("work\n")
    elif case == "symlink":
        os.symlink(fx.repo / "a.txt", wt.path / ".vnx/report/link")
    elif case == "nested":
        (wt.path / ".vnx/report/sub").mkdir()
        (wt.path / ".vnx/report/sub/f").write_text("work\n")
    else:
        real = guard._worktree_lock
        def late(root):
            (wt.path / ".vnx/report/x.md").write_bytes(b"newer!\n")
            return real(root)
        monkeypatch.setattr(guard, "_worktree_lock", late)
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is False and all((wt.path / rel).exists() for rel in LANE), entry


def test_a_removal_that_fails_after_the_archive_puts_the_lane_files_back(fx, monkeypatch):
    wt, _archive = lane_tree(fx, monkeypatch)
    real, seen = guard._git, []
    def failing(cwd, args):
        if args[:2] != ["worktree", "remove"]:
            return real(cwd, args)
        seen.append((list(args), [(wt.path / rel).exists() for rel in LANE]))
        return False, "simulated removal failure"
    monkeypatch.setattr(guard, "_git", failing)
    assert run_main(fx)["candidates"][0]["guard_reason"] == "remove_failed"
    assert seen == [(["worktree", "remove", str(wt.path)], [False] * 3)], "files out first, no --force"
    assert {rel: (wt.path / rel).read_bytes() for rel in LANE} == LANE


UNKNOWN_SHA = "0" * 39 + "1"


@pytest.mark.parametrize("stderr, released", [
    (f"gh: No commit found for SHA: {UNKNOWN_SHA} (HTTP 422)\n", True),
    ("gh: Bad Gateway (HTTP 502)\n", False),
])
def test_only_the_unknown_commit_reply_reads_as_no_pull_request(fx, monkeypatch, stderr, released):
    wt = fx.worktree("x", commit=False)
    stub(monkeypatch, [])
    real = crw._run
    monkeypatch.setattr(crw, "run_gh_commit_pulls", REAL_COMMIT_PULLS)
    monkeypatch.setattr(crw, "_run", lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 1, "", stderr)
                        if cmd[:2] == ["gh", "api"] else real(cmd, *a, **kw))
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is released and wt.path.exists() is not released, entry


@pytest.mark.parametrize("case", ["archived", "conflict", "ls-files-fails", "appears-late"])
def test_an_ignored_lane_file_is_archived_or_the_tree_stays(fx, monkeypatch, case):
    import worktree_lane_files as lane

    wt = fx.worktree("x")
    (wt.path / ".gitignore").write_text(".vnx/report/\n")
    git(wt.path, "add", ".gitignore")
    git(wt.path, "commit", "-q", "-m", "ignore lane reports")
    stub(monkeypatch, [MERGED])
    report, data = wt.path / ".vnx/report/x.md", b"ignored report\n"
    copy = Path.home() / ".vnx-data/alpha/salvage/lane-files" / wt.path.name / ".vnx/report/x.md"
    write = lambda: (report.parent.mkdir(parents=True, exist_ok=True), report.write_bytes(data))
    if case == "appears-late":
        real = guard._worktree_lock
        monkeypatch.setattr(guard, "_worktree_lock", lambda root: (write(), real(root))[1])
    else:
        write()
    assert git(wt.path, "status", "--porcelain") == "", "the file is invisible to git status"
    if case == "conflict":
        copy.parent.mkdir(parents=True)
        copy.write_bytes(b"other\n")
    elif case == "ls-files-fails":
        monkeypatch.setattr(lane, "_ignored", lambda path: lane._git_names(path, ["ls-files", "--no-such-flag"]))
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is (case == "archived"), entry
    assert (copy if case == "archived" else report).read_bytes() == data
    if case == "conflict":
        assert entry["guard_reason"] == "lane_archive_conflict" and copy.read_bytes() == b"other\n"


@pytest.mark.parametrize("case", ["lane-files", "empty-lane-set", "measurement-fails"])
def test_the_last_measurement_before_git_remove_keeps_the_tree(fx, monkeypatch, case):
    import worktree_lane_files as lane

    wt = fx.worktree("x")
    (wt.path / ".gitignore").write_text(".vnx/report/\n")
    git(wt.path, "add", ".gitignore")
    git(wt.path, "commit", "-q", "-m", "ignore lane reports")
    stub(monkeypatch, [MERGED])
    kept = {} if case == "empty-lane-set" else dict(LANE)
    for rel, data in kept.items():
        (wt.path / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt.path / rel).write_bytes(data)
    if case == "measurement-fails":
        real = lane._git_names
        last = ["ls-files", "-z", "--others", "--"]
        monkeypatch.setattr(lane, "_git_names", lambda path, args: real(
            path, ["ls-files", "--no-such-flag"] if args[:4] == last else args))
        named = "not measurable before the removal"
    else:
        named = ".vnx/report/late.md appeared after the archive"
        kept[".vnx/report/late.md"] = b"late\n"
        under = guard._remove_under_lock
        def late(before):
            def hook(label):
                before(label)
                (wt.path / ".vnx/report").mkdir(parents=True, exist_ok=True)
                (wt.path / ".vnx/report/late.md").write_bytes(b"late\n")
            return hook
        monkeypatch.setattr(guard, "_remove_under_lock", lambda w, r, b, l: under(w, r, late(b), l))
    locks = lambda: [x for x in git(fx.repo, "worktree", "list", "--porcelain").splitlines() if x.startswith("locked")]
    before = locks()
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is False and entry["guard_reason"] == "remove_failed", entry
    assert named in json.dumps(entry), entry
    assert {rel: (wt.path / rel).read_bytes() for rel in kept} == kept
    assert before and locks() == before, "locked again"


@pytest.mark.parametrize("previous, status", [(0, "fail"), (1, "ok"), (None, "ok"), ("corrupt", "fail")])
def test_the_beacon_of_a_run_that_released_nothing(fx, monkeypatch, previous, status):
    fx.worktree("x")
    stub(monkeypatch, [])
    path = Path.home() / ".vnx-data" / "alpha" / "health" / "worktree_cleanup.json"
    if previous is not None:
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"details": {"trees": previous, "keep_reasons": {}}}))
    assert crw.main(["--repo-root", str(fx.repo)]) == 0
    assert path.exists() is (previous is not None), "a dry run writes no beacon"
    run_main(fx)
    beacon = json.loads(path.read_text())
    assert beacon["status"] == status, beacon
    assert beacon["details"]["trees"] == 1 and beacon["details"]["released"] == 0
    assert sum(beacon["details"]["keep_reasons"].values()) == 1
    assert (beacon["details"].get("growth") == "unmeasured") is (previous is None)


def old(trees, open_prs):
    return {"trees": trees, "keep_reasons": {"open_pr": open_prs}}


def unmeasured_run(**numbers):
    return {"trees": None, "keep_reasons": {}, **numbers}


def judge(tmp_path, previous, trees, open_prs, released=0):
    import worktree_cleanup_beacon as beacon

    (path := tmp_path / "beacon.json").write_text(json.dumps({"details": previous}))
    reasons = ["open_pr: PR #9"] * open_prs + ["too_young: 1"] * (trees - open_prs)
    report = [{"released": False, "safe_to_release": False, "guard_reason": "", "reason": r} for r in reasons]
    return beacon._details(path, trees, [dict(e, released=n < released) for n, e in enumerate(reversed(report))])


@pytest.mark.parametrize("previous, trees, open_prs, status, said", [
    (old(27, 21), 29, 23, "ok", None),
    (old(27, 21), 29, 21, "fail", "grew from 6 to 8"),
    (old(29, 23), 29, 22, "fail", "grew from 6 to 7"),
    (unmeasured_run(previous_trees=27, previous_trees_without_open_pr=6), 29, 21, "fail", "grew from 6 to 8"),
    (unmeasured_run(previous_trees=27), 29, 21, "ok", None),
    *[(bad, 29, 21, "fail", "unreadable") for bad in (
        old("27", 21), old(True, 0), old(-1, 0), old(27, "21"), old(27, True), old(27, -1), old(27, 28),
        {"trees": 27}, unmeasured_run(previous_trees="27"),
        unmeasured_run(previous_trees=27, previous_trees_without_open_pr=28),
        unmeasured_run(previous_trees=None, previous_trees_without_open_pr=6))],
])
def test_growth_is_judged_without_the_trees_of_an_open_pr(tmp_path, previous, trees, open_prs, status, said):
    got, details = judge(tmp_path, previous, trees, open_prs)
    assert got == status and details["trees"] == trees, details
    assert details["trees_without_open_pr"] == trees - open_prs
    assert said is None or said in details["reason"], details
    assert judge(tmp_path, previous, trees, open_prs, released=1)[0] == "ok"


def test_the_last_known_numbers_survive_a_run_that_could_not_measure(tmp_path):
    import worktree_cleanup_beacon as beacon

    (path := tmp_path / "beacon.json").write_text(json.dumps({"details": old(27, 21)}))
    for _night in range(2):
        status, details = beacon._details(path, None, [])
        assert status == "fail" and (details["previous_trees"], details["previous_trees_without_open_pr"]) == (27, 6)
        path.write_text(json.dumps({"details": details}))
    assert judge(tmp_path, details, 29, 21)[1]["reason"].endswith("grew from 6 to 8")
    assert judge(tmp_path, unmeasured_run(previous_trees=27), 29, 21)[1]["growth"] == "unmeasured"


@pytest.mark.parametrize("reply, status", [([OPEN], "ok"), ("", "fail")])
def test_only_an_answered_lookup_counts_as_an_open_pr(fx, monkeypatch, reply, status):
    fx.worktree("x"), fx.worktree("y")
    stub(monkeypatch, reply)
    (path := Path.home() / ".vnx-data" / "alpha" / "health" / "worktree_cleanup.json").parent.mkdir(parents=True)
    path.write_text(json.dumps({"details": old(1, 0)}))
    run_main(fx)
    assert json.loads(path.read_text())["status"] == status, path.read_text()


def test_an_unmeasurable_inventory_is_a_failing_beacon(fx, monkeypatch):
    import worktree_inventory as inv

    def boom(root, **kw):
        raise inv.WorktreeInventoryError("git broke")
    monkeypatch.setattr(inv, "inventory", boom)
    assert crw.main(["--repo-root", str(fx.repo), "--apply"]) == 2
    path = Path.home() / ".vnx-data" / "alpha" / "health" / "worktree_cleanup.json"
    assert json.loads(path.read_text())["status"] == "fail"


def test_a_beacon_that_cannot_be_written_is_logged_and_keeps_the_exit_code(fx, monkeypatch, capsys):
    import health_beacon

    def full(self, *a, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(health_beacon.HealthBeacon, "heartbeat_strict", full)
    assert crw.main(["--repo-root", str(fx.repo), "--apply"]) == 0
    assert "health beacon not written: OSError: disk full" in capsys.readouterr().err
