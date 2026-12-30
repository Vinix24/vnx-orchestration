"""`vnx deliverable end-attempt` ends a failed round (OI-3375): real CLI, real store."""

from __future__ import annotations

import json

import pytest

# First: importing the withdraw tests puts scripts/ and scripts/lib on sys.path.
from test_deliverable_withdraw import LEDGER, PID, SRC, _add, _cli, _row, _set_state, _sql, _track, store  # noqa: F401

import planning_cli
import track_reconciler


def _round(store, dispatch_id, state, track=SRC, pid=PID):
    _sql(store, "INSERT INTO dispatches (dispatch_id, project_id, state, track) VALUES (?, ?, ?, ?)",
         (dispatch_id, pid, state, track))
    return dispatch_id


def _end(store, dispatch_id, *extra, reason="replaced within the hour", pid=PID):
    return _cli(store, "deliverable", "end-attempt", dispatch_id, "--reason", reason, *extra, pid=pid)


def _derived(store, merged=frozenset()):
    conn = planning_cli._db_conn(store)
    try:
        return track_reconciler._compute_derived_status(conn, SRC, PID, merged)
    finally:
        conn.close()


def _events(store):
    return _sql(store, "SELECT * FROM coordination_events WHERE event_type = 'dispatch_attempt_ended'")


def _ledger(store):
    path = store / LEDGER
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    return [r for r in map(json.loads, lines) if r.get("trigger", "").startswith("deliverable_end_attempt")]


def _linked_pr(store):
    _sql(store, "UPDATE tracks SET pr_ref = '#7' WHERE track_id = ? AND project_id = ?", (SRC, PID))


@pytest.mark.parametrize("prior", ["failed_delivery", "timed_out"])
def test_an_ended_attempt_lets_the_delivered_track_reach_done(store, prior):
    _linked_pr(store)
    _set_state(store, _add(store), "completed")
    _round(store, "old", prior)
    _round(store, "new", "completed")
    assert _derived(store, frozenset({7})) == "queued"
    rc, out, err = _end(store, "old", "--replaced-by", "new", "--json")
    assert rc == 0, err
    assert json.loads(out)["state"] == _row(store, "old")["state"] == "expired"
    assert _derived(store, frozenset({7})) == "done"
    [event], [line] = _events(store), _ledger(store)
    assert (event["from_state"], event["to_state"], event["reason"]) == (prior, "expired", "replaced within the hour")
    assert json.loads(event["metadata_json"]) == {"track": SRC, "prior_state": prior, "replaced_by": "new"}
    assert (line["event_type"], line["prior_state"], line["reason"], line["replaced_by"]) == \
        ("state_mutation", prior, "replaced within the hour", "new")


def test_an_ended_attempt_is_no_proof_of_delivery(store):
    _linked_pr(store)
    _round(store, "old", "timed_out")
    rc, out, err = _end(store, "old")
    assert rc == 0, err
    assert "timed_out -> expired" in out
    assert _derived(store) == "in_progress"
    assert "replaced_by" not in _ledger(store)[0]


_REFUSALS = {
    "completed": ("completed", [], {}, "only failed_delivery or timed_out"),
    "expired": ("expired", [], {}, "only failed_delivery or timed_out"),
    "unknown id": (None, [], {}, "not found"),
    "other project": ("timed_out", [], {"pid": "other-proj"}, "not found"),
    "empty project": ("timed_out", [], {"pid": ""}, "ADR-007"),
    "empty reason": ("timed_out", [], {"reason": "  "}, "--reason"),
    "itself": ("timed_out", ["--replaced-by", "old"], {}, "itself"),
    "no such successor": ("timed_out", ["--replaced-by", "nope"], {}, "not in project"),
    "empty successor": ("timed_out", ["--replaced-by", ""], {}, "not in project"),
    "foreign successor": ("timed_out", ["--replaced-by", "foreign"], {}, "not in project"),
    "other track": ("timed_out", ["--replaced-by", "elsewhere"], {}, "another track"),
    "open successor": ("timed_out", ["--replaced-by", "open"], {}, "not 'completed'"),
}


@pytest.mark.parametrize("case", _REFUSALS)
def test_refusal_is_exit_2_with_nothing_written(store, case):
    state, extra, kwargs, why = _REFUSALS[case]
    _track(store, "feat-other")
    if state:
        _round(store, "old", state)
    _round(store, "foreign", "completed", pid="other-proj")
    _round(store, "elsewhere", "completed", track="feat-other")
    _round(store, "open", "running")
    before = _sql(store, "SELECT * FROM dispatches")
    rc, _, err = _end(store, "old", *extra, **kwargs)
    assert rc == 2 and why in err and len(err.strip().splitlines()) == 1, err
    assert _sql(store, "SELECT * FROM dispatches") == before
    assert not _events(store) and not _ledger(store)


def test_a_deliverable_row_is_sent_to_close_or_withdraw(store):
    dlv = _set_state(store, _add(store), "timed_out")
    rc, _, err = _end(store, dlv)
    assert rc == 2 and "deliverable close" in err and "deliverable withdraw" in err
    assert _row(store, dlv)["state"] == "timed_out" and not _events(store) and not _ledger(store)


def test_a_second_call_refuses(store):
    _round(store, "old", "failed_delivery")
    assert _end(store, "old")[0] == 0
    rc, _, err = _end(store, "old")
    assert rc == 2 and "'expired'" in err
    assert len(_events(store)) == 1 and len(_ledger(store)) == 1


def test_a_row_that_changes_between_check_and_write_is_exit_1(store, monkeypatch):
    _round(store, "old", "timed_out")
    check = planning_cli._end_attempt_check

    def _then_recover(*args):
        row = check(*args)
        _set_state(store, "old", "recovered")
        return row

    monkeypatch.setattr(planning_cli, "_end_attempt_check", _then_recover)
    rc, _, err = _end(store, "old")
    assert rc == 1 and "changed while this command ran" in err, err
    assert _row(store, "old")["state"] == "recovered" and not _events(store)
    assert [r["trigger"] for r in _ledger(store)] == ["deliverable_end_attempt", "deliverable_end_attempt_aborted"]
