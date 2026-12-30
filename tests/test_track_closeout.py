"""`vnx objective closeout` (CG-1): four read-only checks, one real store per case.

Only the GitHub calls are replaced (``objective_reconcile._gh_pr_view``, ``_gh_json``,
``_detect_gh``); the store, the open-items file and the code under test are real.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_ROOT = Path(__file__).resolve().parent.parent
for _p in (_ROOT / "scripts" / "lib", _ROOT / "scripts", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import objective_reconcile  # noqa: E402
import planning_cli  # noqa: E402
import track_closeout  # noqa: E402
import tracks as tracks_lib  # noqa: E402
from fixtures.closure_track_fixture import build_tracks_db  # noqa: E402
from test_track_done_when import repo  # noqa: E402,F401

PROJECT = "proj-a"
TRACK = "trk"
SHA = "a" * 12 + "0001"
LATER = "b" * 12 + "0002"


def _build_state(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    build_tracks_db(state_dir)
    return state_dir


def _sql(state_dir: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute("PRAGMA ignore_check_constraints = ON")  # the 0022 CHECK predates `withdrawn`
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def _dispatch(state_dir: Path, dispatch_id: str, state: str, *, output_ref: Optional[str] = None,
              project: str = PROJECT, track: str = TRACK) -> None:
    _sql(state_dir,
         "INSERT INTO dispatches (dispatch_id, project_id, state, track, output_ref, output_kind) "
         "VALUES (?, ?, ?, ?, ?, ?)",
         (dispatch_id, project, state, track, output_ref, "pr" if output_ref else None))


def _event(state_dir: Path, dispatch_id: str, reason: Optional[str], project: str = PROJECT) -> None:
    _sql(state_dir,
         "INSERT INTO coordination_events (event_id, event_type, entity_id, reason, occurred_at, project_id) "
         "VALUES (?, 'deliverable_withdrawn', ?, ?, '2026-01-01T00:00:00Z', ?)",
         (f"e-{dispatch_id}-{reason}", dispatch_id, reason, project))


def _items(state_dir: Path, items: List[Dict[str, Any]]) -> None:
    (state_dir / "open_items.json").write_text(
        json.dumps({"schema_version": "1.0", "items": items, "next_id": 99}), encoding="utf-8")


def _track(state_dir: Path, track_id: str = TRACK, project: str = PROJECT, pr_ref: Optional[str] = "#10",
           phase: str = "queued") -> None:
    tracks_lib.create_track(state_dir, track_id, project, title=track_id, goal_state="g", phase=phase,
                            horizon="now")
    if pr_ref:
        _sql(state_dir, "UPDATE tracks SET pr_ref = ? WHERE track_id = ? AND project_id = ?",
             (pr_ref, track_id, project))


class FakeGithub:
    """Replaces only the gh calls; ``pr`` maps number -> reply, ``runs`` is the run list."""

    def __init__(self, monkeypatch, *, pr: Dict[int, Any], runs: Any, health: str = "ok",
                 compare: Optional[Dict[str, str]] = None) -> None:
        self.pr, self.runs, self.compare = pr, runs, compare or {}
        self.files, self.parents = {10: [[{"filename": "docs/a.md"}]]}, {SHA: [{"sha": "d" * 16}]}
        self.pulls: Any = {}
        monkeypatch.setattr(objective_reconcile, "_resolve_gh_binary", lambda: "/fake/gh")
        monkeypatch.setattr(objective_reconcile, "_detect_gh", lambda *a, **k: health)
        monkeypatch.setattr(objective_reconcile, "_resolve_effective_repo_root", lambda: Path("."))
        monkeypatch.setattr(objective_reconcile, "_gh_pr_view", self._pr_view)
        monkeypatch.setattr(objective_reconcile, "_gh_json", self._json)

    def _pr_view(self, number, repo_root, timeout=15, gh_binary=None, fields="state,mergedAt"):
        return self.pr.get(number)

    def _json(self, args, repo_root, timeout=20, gh_binary=None):
        if args[0] == "run":
            return self.runs
        if "/pulls/" in args[1]:
            return self.files.get(int(args[1].split("/pulls/")[1].split("/")[0]))
        if "/pulls?" in args[1]:
            return self.pulls.get(args[1].split("/")[-2], [])
        if "/commits/" in args[1]:
            return {"parents": self.parents.get(args[1].rsplit("/", 1)[1])}
        if args[0] == "api":
            pair = args[1].rsplit("/compare/", 1)[1]
            return {"status": self.compare[pair]} if pair in self.compare else None
        return None


def _merged(sha: str = SHA, at: str = "2026-01-02T00:00:00Z") -> Dict[str, Any]:
    return {"state": "MERGED", "mergedAt": at, "mergeCommit": {"oid": sha}, "changedFiles": 1, "commits": [{}]}


def _run(sha: str, conclusion: Optional[str] = "success", rid: int = 777, at: str = "2026-01-03T00:00:00Z"):
    return {"databaseId": rid, "headSha": sha, "conclusion": conclusion, "status": "completed", "createdAt": at}


def _good_gh(monkeypatch, **kw) -> FakeGithub:
    return FakeGithub(monkeypatch, pr=kw.pop("pr", {10: _merged()}), runs=kw.pop("runs", [_run(SHA)]), **kw)


@pytest.fixture()
def state(tmp_path: Path, monkeypatch) -> Path:
    """A clean, complete track: one completed deliverable, one merged PR with green CI, one done item."""
    _good_gh(monkeypatch)
    sd = _build_state(tmp_path)
    _track(sd)
    _dispatch(sd, "dlv-1", "completed", output_ref="pr:dlv-1")
    _items(sd, [{"id": "OI-1", "status": "done", "origin_dispatch_id": "dlv-1"}])
    return sd


def _closeout(sd: Path, track: str = TRACK, project: str = PROJECT) -> Dict[str, Any]:
    return track_closeout.run_closeout(sd, project, track)


def _by_name(result: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {c["name"]: c for c in result["checks"]}


def _detail(check: Dict[str, Any]) -> str:
    return " | ".join(f"{f['status']} {f['id']} {f['detail']}" for f in check["findings"])


def test_clean_track_passes_with_exit_0(state, monkeypatch):
    _good_gh(monkeypatch)
    result = _closeout(state)
    assert [c["status"] for c in result["checks"]] == ["pass"] * 4 + ["unmeasured", "pass"]
    assert result["exit_code"] == 2


def test_ci_pass_names_the_commit_used(state, monkeypatch):
    _good_gh(monkeypatch)
    assert SHA[:10] in _detail(_by_name(_closeout(state))["ci_on_main"])


def test_ci_on_later_main_commit_that_contains_the_merge_passes(state, monkeypatch):
    _good_gh(monkeypatch, runs=[_run(SHA, "failure", 5), _run(LATER, "success", 6, "2026-01-04T00:00:00Z")],
             compare={f"{SHA}...{LATER}": "ahead"})
    ci = _by_name(_closeout(state))["ci_on_main"]
    assert ci["status"] == "pass" and LATER[:10] in _detail(ci) and "run 6" in _detail(ci)


def test_ci_success_on_a_commit_that_does_not_contain_the_merge_does_not_pass(state, monkeypatch):
    _good_gh(monkeypatch, runs=[_run(SHA, "failure", 5), _run(LATER, "success", 6)],
             compare={f"{SHA}...{LATER}": "behind"})
    ci = _by_name(_closeout(state))["ci_on_main"]
    assert ci["status"] == "fail" and "run 5" in _detail(ci)


OLDER = "c" * 12 + "0003"


def test_ci_exact_merge_success_passes_after_an_older_unavailable_comparison(state, monkeypatch):
    _good_gh(monkeypatch, runs=[_run(OLDER, "success", 4, "2026-01-01T00:00:00Z"),
                                _run(SHA, "success", 5, "2026-01-03T00:00:00Z")])
    ci = _by_name(_closeout(state))["ci_on_main"]
    assert ci["status"] == "pass" and "run 5" in _detail(ci)
    assert _closeout(state)["exit_code"] == 2


def test_ci_only_a_later_success_with_unavailable_comparison_is_unmeasured(state, monkeypatch):
    _good_gh(monkeypatch, runs=[_run(LATER, "success", 6)])
    assert _by_name(_closeout(state))["ci_on_main"]["status"] == "unmeasured"


def test_ci_later_success_not_containing_the_merge_and_no_other_success_is_not_a_pass(state, monkeypatch):
    _good_gh(monkeypatch, runs=[_run(SHA, "failure", 5), _run(LATER, "success", 6)],
             compare={f"{SHA}...{LATER}": "diverged"})
    ci = _by_name(_closeout(state))["ci_on_main"]
    assert ci["status"] == "fail" and "run 5" in _detail(ci)


def test_ci_failure_on_merge_commit_fails(state, monkeypatch):
    _good_gh(monkeypatch, runs=[_run(SHA, "failure", 5)])
    ci = _by_name(_closeout(state))["ci_on_main"]
    assert ci["status"] == "fail"
    assert _closeout(state)["exit_code"] == 1


@pytest.mark.parametrize("runs", [[], None, [_run(SHA, None, 5)], [{"headSha": SHA}], "junk"])
def test_ci_missing_or_unfinished_evidence_is_never_a_pass(state, monkeypatch, runs):
    _good_gh(monkeypatch, runs=runs)
    assert _by_name(_closeout(state))["ci_on_main"]["status"] == "unmeasured"


def test_ci_merged_pr_without_merge_commit_is_unmeasured(state, monkeypatch):
    _good_gh(monkeypatch, pr={10: {"state": "MERGED", "mergedAt": "2026-01-02T00:00:00Z"}})
    assert _by_name(_closeout(state))["ci_on_main"]["status"] == "unmeasured"


def test_unmerged_pr_fails_and_names_the_number(state, monkeypatch):
    _good_gh(monkeypatch, pr={10: {"state": "OPEN", "mergedAt": None}})
    result = _closeout(state)
    prs = _by_name(result)["pull_requests"]
    assert prs["status"] == "fail" and "#10" in _detail(prs)
    assert result["exit_code"] == 1


@pytest.mark.parametrize("reply", [None, {}, {"state": "WEIRD"}, {"state": "MERGED", "mergedAt": None}])
def test_pr_unreadable_malformed_or_unknown_is_unmeasured(state, monkeypatch, reply):
    _good_gh(monkeypatch, pr={10: reply})
    assert _by_name(_closeout(state))["pull_requests"]["status"] == "unmeasured"


def test_every_linked_pr_must_be_merged(state, monkeypatch):
    _sql(state, "UPDATE tracks SET pr_ref = '#10,#11' WHERE track_id = ?", (TRACK,))
    _good_gh(monkeypatch, pr={10: _merged(), 11: {"state": "CLOSED", "mergedAt": None}})
    prs = _by_name(_closeout(state))["pull_requests"]
    assert prs["status"] == "fail" and "#11" in _detail(prs)


def test_deliverable_not_completed_fails_naming_the_id(state):
    _dispatch(state, "dlv-2", "ready", output_ref="pr:dlv-2")
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "fail" and "dlv-2" in _detail(check)


@pytest.mark.parametrize("round_id", ["dlv-2-r2", "dlv-2-a"])
def test_failed_row_with_completed_later_round_passes_and_names_it(state, round_id):
    _dispatch(state, "dlv-2", "failed", output_ref="pr:dlv-2")
    _dispatch(state, round_id, "completed")
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "pass" and round_id in _detail(check)


@pytest.mark.parametrize("old_state", ["failed", "timed_out", "dead_letter"])
def test_failed_row_without_a_completed_round_fails(state, old_state):
    _dispatch(state, "dlv-2", old_state, output_ref="pr:dlv-2")
    _dispatch(state, "dlv-2-r2", "failed")
    _dispatch(state, "dlv-3-r2", "completed")  # a round of another deliverable
    _dispatch(state, "dlv-2-r0", "completed")  # not a round shape
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "fail" and "dlv-2" in _detail(check)


def test_withdrawn_with_reason_passes_and_without_reason_fails(state):
    _dispatch(state, "dlv-2", "withdrawn", output_ref="pr:dlv-2")
    assert _by_name(_closeout(state))["deliverables"]["status"] == "fail"
    _event(state, "dlv-2", "   ")
    _event(state, "dlv-2", "scope moved", project="other")
    assert _by_name(_closeout(state))["deliverables"]["status"] == "fail"
    _event(state, "dlv-2", "scope moved")
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "pass" and "scope moved" in _detail(check)


def test_open_item_linked_to_track_fails_and_names_it(state):
    _items(state, [{"id": "OI-7", "status": "open"}])
    _sql(state, "INSERT INTO track_open_items (track_id, project_id, oi_id, link_type, link_source) "
                "VALUES (?, ?, 'OI-7', 'related', 'manual')", (TRACK, PROJECT))
    check = _by_name(_closeout(state))["open_items"]
    assert check["status"] == "fail" and "OI-7" in _detail(check)


def test_open_item_created_by_a_track_dispatch_fails(state):
    _items(state, [{"id": "OI-8", "status": "open", "origin_dispatch_id": "dlv-1"},
                   {"id": "OI-9", "status": "open", "origin_dispatch_id": "unrelated"}])
    check = _by_name(_closeout(state))["open_items"]
    assert check["status"] == "fail" and "OI-8" in _detail(check) and "OI-9" not in _detail(check)


def test_open_item_linked_to_another_open_track_passes_but_not_to_a_done_one(state):
    _track(state, "other", pr_ref=None, phase="active")
    _track(state, "finished", pr_ref=None, phase="done")
    _items(state, [{"id": "OI-8", "status": "open", "origin_dispatch_id": "dlv-1"}])
    link = ("INSERT INTO track_open_items (track_id, project_id, oi_id, link_type, link_source) "
            "VALUES (?, ?, 'OI-8', 'related', 'manual')")
    _sql(state, link, ("finished", PROJECT))
    assert _by_name(_closeout(state))["open_items"]["status"] == "fail"
    _sql(state, link, ("other", PROJECT))
    check = _by_name(_closeout(state))["open_items"]
    assert check["status"] == "pass" and "other" in _detail(check)


@pytest.mark.parametrize("item,expected", [
    ({"status": "deferred", "closed_reason": "later track"}, "pass"),
    ({"status": "wontfix"}, "pass"),
    ({"status": "deferred"}, "fail"),
    ({"status": "deferred", "closed_reason": "  "}, "fail"),
    ({"status": "deferred", "closed_reason": None}, "fail"),
    ({"status": None}, "fail"),
    ({}, "fail"),
    ({"status": "mystery"}, "fail"),
])
def test_open_item_status_vocabulary(state, item, expected):
    _items(state, [{"id": "OI-5", "origin_dispatch_id": "dlv-1", **item}])
    assert _by_name(_closeout(state))["open_items"]["status"] == expected


def test_open_items_file_absent_or_corrupt_is_unmeasured(state):
    (state / "open_items.json").unlink()
    assert _by_name(_closeout(state))["open_items"]["status"] == "unmeasured"
    (state / "open_items.json").write_text("{not json", encoding="utf-8")
    assert _by_name(_closeout(state))["open_items"]["status"] == "unmeasured"


def test_open_item_of_another_project_is_not_read(state):
    _items(state, [{"id": "OI-2", "status": "open", "origin_dispatch_id": "dlv-1", "project_id": "other"}])
    assert _by_name(_closeout(state))["open_items"]["status"] == "pass"


@pytest.mark.parametrize("health", ["absent", "auth_failed", "timeout"])
def test_github_unreachable_is_unmeasured_exit_2_although_the_rest_passes(state, monkeypatch, health):
    _good_gh(monkeypatch, health=health)
    result = _closeout(state)
    by = _by_name(result)
    assert by["pull_requests"]["status"] == by["ci_on_main"]["status"] == "unmeasured"
    assert by["deliverables"]["status"] == by["open_items"]["status"] == "pass"
    assert result["exit_code"] == 2


def test_a_fail_outranks_unmeasured(state, monkeypatch):
    _dispatch(state, "dlv-2", "ready", output_ref="pr:dlv-2")
    _good_gh(monkeypatch, health="absent")
    assert _closeout(state)["exit_code"] == 1


def test_unknown_track_exits_3(state):
    assert _closeout(state, track="nope")["exit_code"] == 3


def test_same_track_id_in_another_project_does_not_leak(state):
    _track(state, TRACK, project="proj-b", pr_ref="#99")
    _dispatch(state, "dlv-x", "failed", output_ref="pr:dlv-x", project="proj-b")
    _items(state, [{"id": "OI-1", "status": "done", "origin_dispatch_id": "dlv-1"},
                   {"id": "OI-3", "status": "open", "origin_dispatch_id": "dlv-x"}])
    assert [c["status"] for c in _closeout(state)["checks"]] == ["pass"] * 4 + ["unmeasured", "pass"]
    assert _closeout(state, project="proj-c")["exit_code"] == 3


def test_track_with_nothing_recorded_is_not_a_pass(tmp_path, monkeypatch):
    _good_gh(monkeypatch)
    sd = _build_state(tmp_path)
    _track(sd, pr_ref=None)
    _items(sd, [])
    result = _closeout(sd)
    by = _by_name(result)
    assert by["deliverables"]["status"] == "unmeasured" and "nothing was recorded" in _detail(by["deliverables"])
    assert by["pull_requests"]["status"] == "unmeasured"
    assert result["exit_code"] == 2


def test_missing_store_raises_instead_of_reading_as_empty(tmp_path):
    with pytest.raises(track_closeout.CloseoutError):
        track_closeout.run_closeout(tmp_path / "nowhere", PROJECT, TRACK)


def _fingerprint(sd: Path) -> Dict[str, str]:
    return {str(p.relative_to(sd.parent)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(sd.parent.rglob("*")) if p.is_file()}


def test_store_is_byte_identical_after_a_run(state):
    before = _fingerprint(state)
    _closeout(state)
    after = _fingerprint(state)
    assert {k: v for k, v in after.items() if v != before.get(k)} == {}
    assert after.keys() == before.keys()


def test_store_with_a_live_wal_is_not_touched(state):
    holder = sqlite3.connect(str(state / "runtime_coordination.db"))
    holder.execute("PRAGMA journal_mode = WAL")
    holder.execute("INSERT INTO dispatches (dispatch_id, project_id, state, track) VALUES ('w', ?, 'queued', ?)",
                   (PROJECT, TRACK))
    holder.commit()
    try:
        def stable():  # the -shm index is shared memory every reader marks; db and wal bytes are the store
            return {k: v for k, v in _fingerprint(state).items() if not k.endswith("-shm")}

        before = stable()
        result = _closeout(state)
        assert stable() == before
        assert "w" not in _detail(_by_name(result)["deliverables"])  # no output_ref: not a deliverable
    finally:
        holder.close()


def test_cli_text_json_and_exit_codes(state, capsys):
    base = ["objective", "closeout", TRACK, "--project-id", PROJECT, "--state-dir", str(state)]
    assert planning_cli.main(base) == 2
    out = capsys.readouterr().out
    assert "deliverables" in out and "dlv-1" in out and "exit 2" in out
    assert planning_cli.main(base + ["--json"]) == 2
    assert json.loads(capsys.readouterr().out)["exit_code"] == 2
    assert planning_cli.main(["objective", "closeout", "nope", "--project-id", PROJECT,
                              "--state-dir", str(state)]) == 3
    assert planning_cli.main(["objective", "closeout", TRACK, "--project-id", PROJECT,
                              "--state-dir", str(state.parent / "missing")]) == 2
    assert "nothing measured" in capsys.readouterr().err


# the plan point: a row of track_open_items, never a line of open_items.json (OI-3584)

PLAN = f"OI-PLAN-{TRACK}"


def _plan_link(sd: Path, track: str = TRACK, oi_id: str = PLAN) -> None:
    _sql(sd, "INSERT INTO track_open_items (track_id, project_id, oi_id, link_type, link_source) "
             "VALUES (?, ?, ?, 'blocks', 'manual')", (track, PROJECT, oi_id))


def _plan_resolve(sd: Path, track: str = TRACK) -> None:
    tracks_lib.unlink_open_item(sd, track, PROJECT, f"OI-PLAN-{track}", "blocks", reason="read by one seat")


def _open_items(sd: Path) -> Dict[str, Any]:
    return _by_name(_closeout(sd))["open_items"]


@pytest.mark.parametrize("resolved,code,expected", [
    (True, 0, "pass OI-PLAN-trk read by one seat"), (False, 1, "fail OI-PLAN-trk plan not read")])
def test_the_plan_point_decides_the_exit_code_of_a_complete_track(state, repo, monkeypatch, resolved, code, expected):
    _sql(state, "UPDATE tracks SET goal_state = ?, metadata_json = ?",
         ("check: `git --version`", '{"plan_scope": "light"}'))
    _plan_link(state)
    if resolved:
        _plan_resolve(state)
    result = track_closeout.run_closeout(state, PROJECT, TRACK, repo_root=repo, run_commands=True)
    assert expected in _detail(_by_name(result)["open_items"])
    assert result["exit_code"] == code, result["checks"]


@pytest.mark.parametrize("oi_id", ["OI-404", "OI-PLAN-other"])
def test_a_linked_id_that_is_not_in_the_file_stays_unmeasured(state, oi_id):
    _plan_link(state, oi_id=oi_id)
    assert f"unmeasured {oi_id} linked to the track but not in open_items.json" in _detail(_open_items(state))


def test_the_plan_row_of_another_track_does_not_count(state):
    _track(state, "other", pr_ref=None)
    _plan_link(state, track="other")
    _plan_link(state)
    _plan_resolve(state)
    assert _open_items(state)["status"] == "pass"
    _sql(state, "UPDATE track_open_items SET resolved_at = NULL WHERE track_id = ?", (TRACK,))
    _sql(state, "UPDATE track_open_items SET resolved_at = '2026-01-01T00:00:00Z' WHERE track_id = 'other'")
    assert _open_items(state)["status"] == "fail"


@pytest.mark.parametrize("damage", [
    "UPDATE track_open_items SET link_type = 'warns'",
    "UPDATE track_open_items SET resolved_at = ''",
    "ALTER TABLE track_open_items RENAME COLUMN resolved_at TO closed_at"])
def test_a_plan_row_that_cannot_be_judged_is_unmeasured(state, damage):
    _plan_link(state)
    _sql(state, damage)
    found = _open_items(state)
    assert found["status"] == "unmeasured" and PLAN in _detail(found)


PHANTOM = "gate:phantom_guard:dlv-9"


def _phantom_resolve(sd: Path, track: str = TRACK, project: str = PROJECT) -> None:
    tracks_lib.unlink_open_item(sd, track, project, PHANTOM, "blocks", reason="merged later")


@pytest.mark.parametrize("resolved,code,expected", [
    (True, 0, f"pass {PHANTOM} merged later"), (False, 1, f"fail {PHANTOM} finding still open")])
def test_a_phantom_finding_is_judged_from_its_link_row(state, repo, resolved, code, expected):
    _sql(state, "UPDATE tracks SET goal_state = ?, metadata_json = ?",
         ("check: `git --version`", '{"plan_scope": "light"}'))
    _plan_link(state, oi_id=PHANTOM)
    if resolved:
        _phantom_resolve(state)
    result = track_closeout.run_closeout(state, PROJECT, TRACK, repo_root=repo, run_commands=True)
    assert expected in _detail(_by_name(result)["open_items"])
    assert result["exit_code"] == code, result["checks"]


@pytest.mark.parametrize("track,project", [("other", PROJECT), (TRACK, "proj-b")])
def test_the_closed_finding_row_of_another_track_or_project_does_not_count(state, track, project):
    _track(state, track, project=project, pr_ref=None)
    _plan_link(state, oi_id=PHANTOM)
    _sql(state, "INSERT INTO track_open_items (track_id, project_id, oi_id, link_type, link_source) "
                "VALUES (?, ?, ?, 'blocks', 'manual')", (track, project, PHANTOM))
    _phantom_resolve(state, track, project)
    assert f"fail {PHANTOM} finding still open" in _detail(_open_items(state))


def test_another_gate_id_stays_unmeasured(state):
    _plan_link(state, oi_id="gate:something_else:x")
    assert "unmeasured gate:something_else:x linked to the track but not in" in _detail(_open_items(state))
