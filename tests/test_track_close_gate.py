"""`vnx objective close` reads the closeout (CG-4): real store, real closeout, GitHub through its factory seam."""

from __future__ import annotations

import contextlib
import functools
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(_ROOT / p) for p in ("scripts/lib", "scripts", "tests")]  # scripts/daily_metrics.py shadows lib's

import objective_reconcile  # noqa: E402
import operator_queue  # noqa: E402
import operator_queue_ask  # noqa: E402
import planning_cli  # noqa: E402
import track_closeout  # noqa: E402
import track_done_when  # noqa: E402
from test_track_closeout import (  # noqa: E402
    PROJECT, SHA, TRACK, FakeGithub, _build_state, _dispatch, _items, _merged, _run, _sql, _track)

GATE = "VNX_TRACK_CLOSEOUT_GATE"


@pytest.fixture()
def state(tmp_path, monkeypatch) -> Path:
    """A complete track; its one ``check:`` command passes when the closeout may run it."""
    for name in (GATE, "VNX_OVERRIDE_TRACK_CLOSEOUT_GATE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "global-config.json"))
    fake = FakeGithub(monkeypatch, pr={10: _merged()}, runs=[_run(SHA)])
    github = SimpleNamespace(health="ok", reachable=lambda: True, pr=fake.pr.get, json=lambda args: fake._json(args, None))
    monkeypatch.setattr(track_closeout, "run_closeout",
                        functools.partial(track_closeout.run_closeout, github_factory=lambda _root: github))
    monkeypatch.setattr(objective_reconcile, "gather_close_evidence", lambda *a, **k: {
        "merged_pr_numbers": frozenset({10}), "consulted_gh": True, "gh_health": "ok", "pr_numbers": [10]})
    monkeypatch.setattr(track_done_when, "_run_in_worktree", lambda *a: [
        {"status": "pass", "id": "check-1", "detail": "exit 0"}])
    sd = _build_state(tmp_path)
    _track(sd, phase="active")
    _sql(sd, "UPDATE tracks SET goal_state = 'g\ncheck: `python3 ok.py`' WHERE track_id = ?", (TRACK,))
    _dispatch(sd, "dlv-1", "completed", output_ref="pr:dlv-1")
    _items(sd, [{"id": "OI-1", "status": "done", "origin_dispatch_id": "dlv-1"}])
    return sd


def _break(sd: Path) -> None:
    """One ``fail``: an item of this track is still open."""
    _items(sd, [{"id": "OI-7", "status": "open", "origin_dispatch_id": "dlv-1"}])


def _close(sd: Path, *extra: str, apply: bool = True) -> int:
    write = ["--apply", "--approval-id", "AP-1"] if apply else []
    return planning_cli.main(["objective", "close", TRACK, "--project-id", PROJECT, "--state-dir", str(sd),
                              *write, *extra])


def _record(sd: Path) -> tuple:
    """Phase, pr_ref and history of the track."""
    with contextlib.closing(sqlite3.connect(str(sd / "runtime_coordination.db"))) as conn:
        return (*conn.execute("SELECT phase, pr_ref FROM tracks WHERE track_id = ?", (TRACK,)).fetchone(),
                conn.execute("SELECT to_phase, reason FROM track_phase_history WHERE track_id = ?", (TRACK,)).fetchall())


def _events(sd: Path, kind: str = "track_closeout_gate") -> list:
    path = sd.parent / "events" / "track_events.ndjson"
    lines = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [line["details"] for line in lines if line["event_type"] == kind]


def _points(sd: Path) -> list:
    return [line for line in operator_queue.read_lines(PROJECT, state_dir=sd) if line["kind"] == "opened"]


@pytest.mark.parametrize("fail, said, code", [(True, "open_items  fail: OI-7 open", 1),
                                              (False, "done_when  unmeasured: check-1 not run", 2)])
def test_refuse_leaves_a_track_with_one_missing_check_unchanged(state, monkeypatch, capsys, fail, said, code):
    monkeypatch.setenv(GATE, "refuse")
    if fail:
        _break(state)
    before = _record(state)
    assert _close(state, *(["--run-commands"] if fail else [])) == 2
    assert _record(state) == before and before[:2] == ("active", "#10")
    out = capsys.readouterr().out
    assert said in out and "--attest" in out and f"(exit {code})" in out
    assert not _events(state) and not _events(state, "track_phase_transition")


def test_warn_is_the_default_and_the_event_names_the_checks(state, capsys):
    _break(state)
    assert _close(state) == 0
    assert _record(state)[0] == "done" and not _points(state)
    assert _events(state) == [{"setting": "warn", "status": "fail", "exit_code": 1,
                               "not_passed": ["open_items", "done_when"], "approval_id": "AP-1"}]
    assert "OI-7" in capsys.readouterr().out


def test_off_runs_no_closeout(state, monkeypatch, capsys):
    monkeypatch.setenv(GATE, "off")
    monkeypatch.setattr(track_closeout, "run_closeout", lambda *a, **k: pytest.fail("a closeout was run"))
    assert _close(state) == 0
    assert _record(state)[0] == "done" and "no closeout was run" in capsys.readouterr().out
    assert _events(state)[0]["status"] == "not_run" and not _points(state)


@pytest.mark.parametrize("value", ["", "OFF", "warning", "0", None])
def test_an_unknown_or_unreadable_value_refuses_and_is_named_with_its_source(state, monkeypatch, tmp_path, capsys, value):
    if value is None:
        (tmp_path / "global-config.json").write_text("{not json", encoding="utf-8")
    else:
        monkeypatch.setenv(GATE, value)
    assert _close(state) == 2
    assert _record(state)[0] == "active"
    assert f"{GATE} is {value!r} from {'env' if value is not None else 'global_config_error'}" in capsys.readouterr().out


def _boom(*_args, **_kwargs):
    raise RuntimeError("it broke")


def test_a_closeout_that_raises(state, monkeypatch, capsys):
    monkeypatch.setattr(track_closeout, "run_closeout", _boom)
    monkeypatch.setenv(GATE, "refuse")
    assert _close(state) == 2
    assert _record(state)[0] == "active" and "it broke" in capsys.readouterr().out
    monkeypatch.setenv(GATE, "warn")
    assert _close(state) == 0
    assert _record(state)[0] == "done"
    assert _events(state)[0].items() >= {"status": "unmeasured", "error": "RuntimeError: it broke"}.items()


@pytest.mark.parametrize("raises", [False, True])
def test_attest_closes_under_refuse_and_records_what_was_missing(state, monkeypatch, raises):
    monkeypatch.setenv(GATE, "refuse")
    _break(state)
    if raises:
        monkeypatch.setattr(track_closeout, "run_closeout", _boom)
    assert _close(state, "--attest", "moved on") == 0
    assert _record(state)[0] == "done" and not _points(state)
    closeout = _events(state, "track_ops_attest")[0]["closeout"]
    assert (closeout["status"], closeout["exit_code"], closeout["not_passed"]) == (
        ("unmeasured", 2, ["closeout"]) if raises else ("fail", 1, ["open_items", "done_when"]))


@pytest.mark.parametrize("setting", ["warn", "refuse"])
def test_the_dry_run_shows_the_result_and_writes_nothing(state, monkeypatch, capsys, setting):
    monkeypatch.setenv(GATE, setting)
    _break(state)
    def files():  # a reader of a WAL store may leave -wal and -shm files; the store itself does not change
        return {p: p.read_bytes() for p in state.parent.rglob("*") if p.is_file() and p.name[-4:] not in ("-wal", "-shm")}

    before = files(), _record(state)
    assert _close(state, apply=False) == 0 and (files(), _record(state)) == before
    out = capsys.readouterr().out
    assert "OI-7" in out and ("would refuse" in out) is (setting == "refuse")


def test_two_refusals_open_one_point_that_closes_with_the_track(state, monkeypatch):
    monkeypatch.setenv(GATE, "refuse")
    _break(state)
    assert [_close(state), _close(state)] == [2, 2]
    [point] = _points(state)
    assert point["ref"] == f"track:{TRACK}:done" and "open punten" in point["vraag"]
    assert "Herstellen, of toch sluiten" in point["vraag"] and "--attest" in point["kopieerblok"]
    read = functools.partial(operator_queue_ask.read_asked, PROJECT, data_root=state.parent, state_dir=state)
    assert not any(source["closed"] for source in read())
    assert _close(state, "--attest", "moved on") == 0
    assert [pid for source in read() for pid in source["closed"]] == [point["point_id"]]


def test_an_inbox_that_cannot_be_written_leaves_the_refusal(state, monkeypatch, capsys):
    monkeypatch.setenv(GATE, "refuse")
    _break(state)
    (state / operator_queue.LEDGER_FILENAME).write_text("not a line\n", encoding="utf-8")
    assert _close(state) == 2
    assert _record(state)[0] == "active" and "could not be written" in capsys.readouterr().err


def test_no_audit_line_no_close(state, monkeypatch, capsys):
    monkeypatch.setattr(planning_cli.tracks_lib, "_emit_track_event", _boom)
    assert _close(state) == 2
    assert _record(state)[0] == "active" and "audit event" in capsys.readouterr().out


@pytest.mark.parametrize("setting", ["off", "warn", "refuse"])
def test_a_passing_closeout_closes_under_each_setting(state, monkeypatch, capsys, setting):
    monkeypatch.setenv(GATE, setting)
    assert _close(state, "--run-commands", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "closed" and payload["closeout_gate"]["not_passed"] == []
    assert payload["closeout_gate"]["exit_code"] == (None if setting == "off" else 0)
    assert _record(state)[0] == "done" and not _points(state)


def _outcome(code=0, status="pass", **kw):
    return {"exit_code": code, "checks": [{"name": n, "status": status, "findings": []} for n in "abcdef"], **kw}


@pytest.mark.parametrize("outcome", [
    None, "junk", {}, {"exit_code": 0}, _outcome(checks=[]), _outcome(checks=None), _outcome(checks=["pass"]),
    _outcome(code=None), _outcome(code=False), _outcome(code="0"), _outcome(code=3), _outcome(status=None),
    _outcome(status="PASS"), _outcome(checks=[{"name": "x"}]), _outcome(checks=[{"name": "x", "findings": "y"}]),
])
def test_an_outcome_that_is_no_proven_pass_never_goes_under_refuse(outcome):
    import track_close_gate as gate
    refused = gate.decide(outcome, "refuse")
    assert refused.go is False and refused.record["not_passed"] and refused.record["status"] != "pass"
    assert gate.decide(_outcome(), "refuse").go is True
