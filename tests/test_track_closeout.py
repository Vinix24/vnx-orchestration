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
_MIGRATIONS = _ROOT / "schemas" / "migrations"
for _p in (_ROOT / "scripts" / "lib", _ROOT / "scripts", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import objective_reconcile  # noqa: E402
import planning_cli  # noqa: E402
import schema_migration  # noqa: E402
import track_closeout  # noqa: E402
import tracks as tracks_lib  # noqa: E402
from fixtures.dispatches_schema_fixture import ensure_dispatches_columns  # noqa: E402

PROJECT = "proj-a"
TRACK = "trk"
SHA = "a" * 12 + "0001"
LATER = "b" * 12 + "0002"


def _build_state(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute(
        """CREATE TABLE dispatches (
            id INTEGER PRIMARY KEY AUTOINCREMENT, dispatch_id TEXT NOT NULL,
            project_id TEXT NOT NULL DEFAULT 'vnx-dev', state TEXT NOT NULL DEFAULT 'queued',
            terminal_id TEXT, track TEXT, priority TEXT DEFAULT 'P2', pr_ref TEXT, gate TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0, bundle_path TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            expires_after TEXT, metadata_json TEXT DEFAULT '{}', UNIQUE(dispatch_id, project_id))"""
    )
    conn.execute(
        """CREATE TABLE coordination_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, event_type TEXT NOT NULL,
            entity_type TEXT NOT NULL DEFAULT 'dispatch', entity_id TEXT NOT NULL, from_state TEXT,
            to_state TEXT, actor TEXT NOT NULL DEFAULT 'runtime', reason TEXT,
            metadata_json TEXT DEFAULT '{}', occurred_at TEXT NOT NULL, project_id TEXT)"""
    )
    conn.commit()
    for ver, name in ((22, "0022_track_layer.sql"), (24, "0024_tracks_tenant_scoping.sql")):
        schema_migration.apply_script_if_below(conn, ver, (_MIGRATIONS / name).read_text(encoding="utf-8"))
        conn.commit()
    ensure_dispatches_columns(conn)
    conn.execute("PRAGMA user_version = 26")
    conn.commit()
    schema_migration.apply_script_if_below(
        conn, 27, (_MIGRATIONS / "0027_planning_horizon_and_deliverable_view.sql").read_text(encoding="utf-8"))
    conn.commit()
    conn.close()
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
        if args[0] == "api":
            pair = args[1].rsplit("/compare/", 1)[1]
            return {"status": self.compare[pair]} if pair in self.compare else None
        return None


def _merged(sha: str = SHA, at: str = "2026-01-02T00:00:00Z") -> Dict[str, Any]:
    return {"state": "MERGED", "mergedAt": at, "mergeCommit": {"oid": sha}}


def _run(sha: str, conclusion: Optional[str] = "success", rid: int = 777, at: str = "2026-01-03T00:00:00Z"):
    return {"databaseId": rid, "headSha": sha, "conclusion": conclusion, "status": "completed", "createdAt": at}


def _good_gh(monkeypatch, **kw) -> FakeGithub:
    return FakeGithub(monkeypatch, pr=kw.pop("pr", {10: _merged()}), runs=kw.pop("runs", [_run(SHA)]), **kw)


@pytest.fixture()
def state(tmp_path: Path) -> Path:
    """A clean, complete track: one completed deliverable, one merged PR, one done item."""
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
    assert [c["status"] for c in result["checks"]] == ["pass"] * 4
    assert result["exit_code"] == 0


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


def test_deliverable_not_completed_fails_naming_the_id(state, monkeypatch):
    _dispatch(state, "dlv-2", "ready", output_ref="pr:dlv-2")
    _good_gh(monkeypatch)
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "fail" and "dlv-2" in _detail(check)


@pytest.mark.parametrize("round_id", ["dlv-2-r2", "dlv-2-a"])
def test_failed_row_with_completed_later_round_passes_and_names_it(state, monkeypatch, round_id):
    _dispatch(state, "dlv-2", "failed", output_ref="pr:dlv-2")
    _dispatch(state, round_id, "completed")
    _good_gh(monkeypatch)
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "pass" and round_id in _detail(check)


@pytest.mark.parametrize("old_state", ["failed", "timed_out", "dead_letter"])
def test_failed_row_without_a_completed_round_fails(state, monkeypatch, old_state):
    _dispatch(state, "dlv-2", old_state, output_ref="pr:dlv-2")
    _dispatch(state, "dlv-2-r2", "failed")
    _dispatch(state, "dlv-3-r2", "completed")  # a round of another deliverable
    _dispatch(state, "dlv-2-r0", "completed")  # not a round shape
    _good_gh(monkeypatch)
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "fail" and "dlv-2" in _detail(check)


def test_withdrawn_with_reason_passes_and_without_reason_fails(state, monkeypatch):
    _dispatch(state, "dlv-2", "withdrawn", output_ref="pr:dlv-2")
    _good_gh(monkeypatch)
    assert _by_name(_closeout(state))["deliverables"]["status"] == "fail"
    _event(state, "dlv-2", "   ")
    assert _by_name(_closeout(state))["deliverables"]["status"] == "fail"
    _event(state, "dlv-2", "scope moved", project="other")
    assert _by_name(_closeout(state))["deliverables"]["status"] == "fail"
    _event(state, "dlv-2", "scope moved")
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "pass" and "scope moved" in _detail(check)


def test_open_item_linked_to_track_fails_and_names_it(state, monkeypatch):
    _items(state, [{"id": "OI-7", "status": "open"}])
    _sql(state, "INSERT INTO track_open_items (track_id, project_id, oi_id, link_type, link_source) "
                "VALUES (?, ?, 'OI-7', 'related', 'manual')", (TRACK, PROJECT))
    _good_gh(monkeypatch)
    check = _by_name(_closeout(state))["open_items"]
    assert check["status"] == "fail" and "OI-7" in _detail(check)


def test_open_item_created_by_a_track_dispatch_fails(state, monkeypatch):
    _items(state, [{"id": "OI-8", "status": "open", "origin_dispatch_id": "dlv-1"},
                   {"id": "OI-9", "status": "open", "origin_dispatch_id": "unrelated"}])
    _good_gh(monkeypatch)
    check = _by_name(_closeout(state))["open_items"]
    assert check["status"] == "fail" and "OI-8" in _detail(check) and "OI-9" not in _detail(check)


def test_open_item_linked_to_another_open_track_passes_but_not_to_a_done_one(state, monkeypatch):
    _track(state, "other", pr_ref=None, phase="active")
    _track(state, "finished", pr_ref=None, phase="done")
    _items(state, [{"id": "OI-8", "status": "open", "origin_dispatch_id": "dlv-1"}])
    _good_gh(monkeypatch)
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
def test_open_item_status_vocabulary(state, monkeypatch, item, expected):
    _items(state, [{"id": "OI-5", "origin_dispatch_id": "dlv-1", **item}])
    _good_gh(monkeypatch)
    assert _by_name(_closeout(state))["open_items"]["status"] == expected


def test_open_items_file_absent_or_corrupt_is_unmeasured(state, monkeypatch):
    _good_gh(monkeypatch)
    (state / "open_items.json").unlink()
    assert _by_name(_closeout(state))["open_items"]["status"] == "unmeasured"
    (state / "open_items.json").write_text("{not json", encoding="utf-8")
    assert _by_name(_closeout(state))["open_items"]["status"] == "unmeasured"


def test_open_item_of_another_project_is_not_read(state, monkeypatch):
    _items(state, [{"id": "OI-2", "status": "open", "origin_dispatch_id": "dlv-1", "project_id": "other"}])
    _good_gh(monkeypatch)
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


def test_unknown_track_exits_3(state, monkeypatch):
    _good_gh(monkeypatch)
    assert _closeout(state, track="nope")["exit_code"] == 3


def test_same_track_id_in_another_project_does_not_leak(state, monkeypatch):
    _track(state, TRACK, project="proj-b", pr_ref="#99")
    _dispatch(state, "dlv-x", "failed", output_ref="pr:dlv-x", project="proj-b")
    _items(state, [{"id": "OI-1", "status": "done", "origin_dispatch_id": "dlv-1"},
                   {"id": "OI-3", "status": "open", "origin_dispatch_id": "dlv-x"}])
    _good_gh(monkeypatch)
    assert [c["status"] for c in _closeout(state)["checks"]] == ["pass"] * 4
    assert _closeout(state, project="proj-c")["exit_code"] == 3


def test_track_with_nothing_recorded_is_not_a_pass(tmp_path, monkeypatch):
    sd = _build_state(tmp_path)
    _track(sd, pr_ref=None)
    _items(sd, [])
    _good_gh(monkeypatch)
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


def test_store_is_byte_identical_after_a_run(state, monkeypatch):
    _good_gh(monkeypatch)
    before = _fingerprint(state)
    _closeout(state)
    after = _fingerprint(state)
    assert {k: v for k, v in after.items() if v != before.get(k)} == {}
    assert after.keys() == before.keys()


def test_store_with_a_live_wal_is_not_touched(state, monkeypatch):
    _good_gh(monkeypatch)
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


def test_cli_text_json_and_exit_codes(state, monkeypatch, capsys):
    _good_gh(monkeypatch)
    base = ["objective", "closeout", TRACK, "--project-id", PROJECT, "--state-dir", str(state)]
    assert planning_cli.main(base) == 0
    out = capsys.readouterr().out
    assert "deliverables" in out and "dlv-1" in out and "exit 0" in out
    assert planning_cli.main(base + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["exit_code"] == 0
    assert planning_cli.main(["objective", "closeout", "nope", "--project-id", PROJECT,
                              "--state-dir", str(state)]) == 3
    assert planning_cli.main(["objective", "closeout", TRACK, "--project-id", PROJECT,
                              "--state-dir", str(state.parent / "missing")]) == 2
    assert "nothing measured" in capsys.readouterr().err
