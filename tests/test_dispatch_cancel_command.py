"""BS-3 part 2 (ADR-112): ``vnx dispatch cancel``, and what the sweep and recover do with a cancel."""
import gzip
import hashlib
import json
import os
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest
import test_dispatch_cancel as part1  # puts scripts/lib on the path
import test_k6_sweep as k6
import test_ledger_epoch_rotation as rotation
from test_dispatch_cancel import _short_interval  # noqa: F401
from test_k6_sweep import _hermetic_append, data_dir, state_dir  # noqa: F401
import dispatch_cancel as dc
import dispatch_cancel_cli as cli
import compact_state as cs
import dispatch_lifecycle as lifecycle
import dispatch_outcome_classifier as classifier
import dispatch_start
import runtime_reconciler as rr

ROOT = Path(__file__).resolve().parents[1]
DID, WHY = k6.DISPATCH, "auth timeout in the wrong worktree"
FAKE = "ghp_" + "a" * 24
ASKED = k6.START_DT + timedelta(seconds=60)
GRACE = timedelta(seconds=lifecycle.ABANDON_GRACE_SECONDS)
CANCELLED = {"end_state": "failed", "reason": "cancelled"}
SHELL = 'err() { echo "$*" >&2; }; log() { :; }; source "$VNX_HOME/scripts/commands/dispatch.sh"; cmd_dispatch "$@"'


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for name in ("VNX_DISPATCH_ID", "VNX_CURRENT_DISPATCH_ID", "VNX_TERMINAL", "VNX_TERMINAL_ID", "VNX_STATE_DIR"): monkeypatch.delenv(name, raising=False)
    for name, value in {"CLAUDE_ROLE": "orchestrator", "VNX_LEDGER_LIFECYCLE": "1", "VNX_PROJECT_ID": k6.PROJECT,
                        "VNX_DATA_DIR": str(tmp_path / "vnx-data"), "VNX_DATA_DIR_EXPLICIT": "1",
                        "VNX_HOME": str(ROOT), "VNX_PYTHON": sys.executable}.items(): monkeypatch.setenv(name, value)


def _shell(*args, **env):
    done = subprocess.run(["bash", "-c", SHELL, "vnx", "cancel", *args], capture_output=True, text=True, env={**os.environ, **env})
    return done.returncode, done.stdout + done.stderr


def _files(root):
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _start(state, alive="live", provider="claude", **line):
    spec, _ = k6._spec(state, dispatch_id=line.get("dispatch_id", DID), subdir="pending")
    spec.write_text(json.dumps({"provider": provider}))
    door = {"door_pid": os.getpid(), "door_started_at": k6._live_process_start(os.getpid())} if alive == "live" else {}
    k6._start_line(state, spec_sha=hashlib.sha256(spec.read_bytes()).hexdigest(), **door, **line)
    if alive == "unknown": k6._spawn_file(state, child_pid=1, child_started_at="x").write_text("{")


def _ask(state, monkeypatch, attempt=1, did=DID, at=ASKED):
    monkeypatch.setattr(dc, "now_utc", lambda: at.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert dc.write_request(state, k6.PROJECT, did, attempt, reason=WHY, actor="t0")


def _closed(state, attempt=1):
    path = dc.request_path(state, k6.PROJECT, DID, attempt).with_suffix(".cancel-closed")
    return path.exists() and json.loads(path.read_text())["outcome"]


def _end(state, attempt=1, did=DID, **fields):
    line = k6._end_line(dispatch_id=did, attempt=attempt, **fields)
    lifecycle.finalize(state_dir=state, project_id=k6.PROJECT, dispatch_id=did, attempt=attempt, end_state=line["end_state"], end_line=line)


def test_the_shell_command_stops_a_real_builder_and_its_end_line_says_why(tmp_path, monkeypatch):
    k5b, answers, real_spawn = part1.k5b, [], part1.claude_spawn.spawn_claude

    def begin(tmp, data, state, did):
        spec, _ = k6._spec(state, dispatch_id=did, subdir="pending")
        spec.write_text(json.dumps({"provider": "claude"}))
        return dispatch_start.begin(project_id=k5b.PROJECT, dispatch_id=did, role="backend-developer", base_sha="a" * 40,
                                    spec_file=spec, target_slot="T1", state_dir=state)

    def deliver(adapter, terminal, dispatch_id, **_kw):
        part1._spawn(adapter, part1.SILENT, terminal)
        asker.start()
        return part1.sa.DeliveryResult(True, terminal, dispatch_id, None, "subprocess")

    asker = threading.Thread(target=lambda: answers.append(_shell("bs3", "--reason", WHY)))
    monkeypatch.setattr(k5b, "_begin", begin)
    monkeypatch.setattr(part1.sa.SubprocessAdapter, "deliver", deliver)
    monkeypatch.setenv("VNX_TOTAL_DEADLINE", "60")
    result, _ = part1._lane(tmp_path, monkeypatch, real_spawn), asker.join()
    (end,) = k5b._finished(tmp_path / "vnx-data" / "state", "bs3")
    assert answers[0][0] == 0 and answers[0][1].startswith("cancel_requested: "), answers
    assert (result.status, end["end_state"], end["reason"], end["failure_reason"]) == (
        "failure", "failed", "cancelled", f"{dc.CANCELLED_PREFIX} by t0: {WHY}")


def _ledger_line(state, text):
    with k6._ledger(state).open("a") as handle: handle.write(text + "\n")


def _finished(state): _start(state), _end(state)
def _standing(state): _start(state), dc.write_request(state, k6.PROJECT, DID, 1, reason="the first", actor="operator")
def _broken_request(state): _standing(state), dc.request_path(state, k6.PROJECT, DID, 1).write_text("{")


@pytest.mark.parametrize("prepare,argv,env,code,exit_code,words", [
    (_standing, [], {}, "already_requested", 0, ["the first", "operator", "20"]),
    (lambda s: _start(s, dispatch_id=DID + "-2"), [], {}, "unknown_dispatch", 3, []),
    (_finished, ["--attempt", "2"], {}, "unknown_dispatch", 3, []),
    (lambda s: _start(s, project_id=k6.OTHER_PROJECT), [], {}, "other_project", 3, []),
    (_finished, [], {}, "already_finished", 3, ["completed"]),
    (lambda s: _start(s, provider="kimi"), [], {}, "lane_does_not_listen", 3, []),
    (lambda s: _start(s, alive="dead"), [], {}, "lane_is_gone", 3, ["sweep"]),
    (_start, ["--reason"], {}, "bad_reason", 2, []),
    (_start, ["--reason", " "], {}, "bad_reason", 2, []),
    (_start, ["--reason", "x" * 501], {}, "bad_reason", 2, ["500"]),
    (_start, ["--reason", FAKE], {}, "bad_reason", 2, ["secret pattern"]),
    (_start, ["--reason", "no", "quotes", FAKE], {}, "bad_arguments", 2, []),
    (_start, [], {"CLAUDE_ROLE": "", "VNX_DISPATCH_ID": "d-other"}, "worker_may_not_cancel", 3, []),
    (lambda s: None, [], {}, "cannot_tell", 4, []),  # no ledger at all
    (lambda s: (_start(s), k6._spec(s, subdir="pending")), [], {}, "cannot_tell", 4, []),
    (lambda s: _start(s, provider="auto"), [], {}, "cannot_tell", 4, []),
    (lambda s: _start(s, provider=None), [], {}, "cannot_tell", 4, []),
    (lambda s: (_start(s), _ledger_line(s, '{"dispatch_id": "%s", ' % DID)), [], {}, "cannot_tell", 4, []),
    (_broken_request, [], {}, "cannot_tell", 4, []),
])
def test_an_answer_that_writes_nothing(state_dir, monkeypatch, capsys, prepare, argv, env, code, exit_code, words):
    prepare(state_dir)
    for name, value in env.items(): monkeypatch.setenv(name, value)
    before = _files(state_dir.parent)
    try: got = cli.main([DID, *(argv if "--reason" in argv else ["--reason", WHY, *argv])])
    except SystemExit as stop: got = stop.code
    out = "".join(capsys.readouterr())
    assert got == exit_code and f"{code}: " in out and all(word in out for word in words), out
    assert _files(state_dir.parent) == before and "aaaa" not in out and k6.OTHER_PROJECT not in out


@pytest.mark.parametrize("alive", ["live", "unknown"])
def test_a_running_attempt_gets_one_request_with_the_derived_actor(state_dir, capsys, alive):
    _start(state_dir, alive=alive)
    _ledger_line(state_dir, '{"dispatch_id": "another", ')  # a broken line of another dispatch blocks nothing
    before = _files(state_dir.parent).keys()
    assert cli.main([DID, "--reason", WHY, "--attempt", "1"]) == 0
    out, request = capsys.readouterr().out, dc.read_request(state_dir, k6.PROJECT, DID, 1)
    assert out.startswith("cancel_requested: ") and all(word in out for word in ("0.1 seconds", "worktree", f"by-dispatch {DID}"))
    assert (request["reason"], request["actor"]) == (WHY, "t0") and _files(state_dir.parent).keys() - before == {dc.request_path(state_dir, k6.PROJECT, DID, 1)}


def test_another_attempt_is_refused_and_recorded_without_the_reason(state_dir, capsys):
    _start(state_dir), _end(state_dir), _start(state_dir, attempt=2)
    assert cli.main([DID, "--reason", WHY, "--attempt", "1"]) == 3
    assert "other_attempt: attempt 2 " in capsys.readouterr().out
    with k6.get_connection(state_dir) as conn:
        (event,) = [dict(row) for row in conn.execute("SELECT * FROM coordination_events WHERE entity_id = ?", (DID,))]
    assert (event["event_type"], event["project_id"], event["actor"], json.loads(event["metadata_json"])) == (
        "dispatch_cancel_refused", k6.PROJECT, "t0", {"attempt_asked": 1, "attempt_running": 2, "actor_class": "t0"})
    assert WHY not in str(event) and not list(state_dir.rglob("*.cancel"))
    k6.coordination_db.db_path_from_state_dir(state_dir).unlink()
    assert cli.main([DID, "--reason", WHY, "--attempt", "1"]) == 4 and "cannot be read" in capsys.readouterr().out


def test_two_commands_at_once_and_a_retired_key_and_the_help(state_dir):
    answers: list = _start(state_dir) or []
    askers = [threading.Thread(target=lambda who=who: answers.append(_shell(DID, "--reason", f"by {who}", VNX_DISPATCH_LEGACY="1"))) for who in "ab"]
    for step in (threading.Thread.start, threading.Thread.join):
        for asker in askers: step(asker)
    (_, late), (_, won) = sorted(answers)
    assert [code for code, _ in answers] == [0, 0] and won.startswith("cancel_requested: "), answers
    assert late.startswith("already_requested: ") and dc.read_request(state_dir, k6.PROJECT, DID, 1)["reason"] in late
    before, (code, text) = _files(state_dir.parent), _shell("--help")
    assert code == 0 and "--spec-file" in text and _files(state_dir.parent) == before


@pytest.mark.parametrize("alive,asked,after,counter,ends", [
    ("dead", True, GRACE, None, []),
    ("dead", True, GRACE + timedelta(seconds=1), "cancelled", [("failed", "cancelled")]),
    ("dead", False, GRACE + timedelta(seconds=1), None, []),  # without a request the deadline still counts
    ("dead", False, timedelta(days=1), "abandoned", [("abandoned", "deadline_passed_no_liveness")]),
    ("live", True, timedelta(days=1), "live", []),
    ("unknown", True, timedelta(days=1), "unknown_liveness", []),
])
def test_the_sweep_ends_a_dead_lane_with_a_request_as_cancelled(state_dir, monkeypatch, alive, asked, after, counter, ends):
    k6._insert_row(state_dir), _start(state_dir, alive=alive)
    if asked: _ask(state_dir, monkeypatch)
    results = [lifecycle.sweep(state_dir=state_dir, now=ASKED + after) for _ in range(2)]
    counts = {name: getattr(results[0], name) for name in ("cancelled", "abandoned", "live", "unknown_liveness") if getattr(results[0], name)}
    assert counts == ({counter: 1} if counter else {}) and results[0].errors == results[1].errors == ()
    assert [(line["end_state"], line["reason"]) for line in k6._finished(state_dir)] == ends
    if counter == "cancelled":
        assert k6._finished(state_dir)[0]["failure_reason"] == f"{dc.CANCELLED_PREFIX} by t0: {WHY}" and _closed(state_dir) == "honoured"
        assert (k6._row(state_dir)["state"], results[1].cancelled) == ("failed_delivery", 0)


@pytest.mark.parametrize("spoil", ["malformed", "other_attempt", "bad_time", "far_future", "closed"])
def test_the_sweep_takes_todays_path_for_a_request_it_cannot_trust(state_dir, monkeypatch, caplog, spoil):
    _start(state_dir, alive="dead")
    _ask(state_dir, monkeypatch, at=ASKED + timedelta(days=9 if spoil == "far_future" else 0))
    request = json.loads((path := dc.request_path(state_dir, k6.PROJECT, DID, 1)).read_text())
    path.write_text({"malformed": "{", "other_attempt": json.dumps({**request, "attempt": 2}),
                     "bad_time": json.dumps({**request, "requested_at": "yesterday"})}.get(spoil, json.dumps(request)))
    if spoil == "closed": dc.close_request(state_dir, k6.PROJECT, DID, 1, outcome=dc.CAME_TOO_LATE)
    result = lifecycle.sweep(state_dir=state_dir, now=ASKED + timedelta(days=1))
    assert (result.abandoned, result.cancelled, caplog.text.count("cancel request of")) == (1, 0, 0 if spoil == "closed" else 1)


@pytest.mark.parametrize("fields,outcome", [({}, "came_too_late"), (CANCELLED, "honoured")])
def test_the_sweep_closes_once_the_request_of_an_ended_attempt(state_dir, monkeypatch, fields, outcome):
    _start(state_dir), _end(state_dir, **fields), _ask(state_dir, monkeypatch), _ask(state_dir, monkeypatch, attempt=2)
    ledger, place = k6._ledger(state_dir).read_bytes(), state_dir / "dispatch_end" / k6.PROJECT
    after = [lifecycle.sweep(state_dir=state_dir, now=ASKED) and _files(place) for _ in range(2)]
    assert (_closed(state_dir), _closed(state_dir, 2), k6._ledger(state_dir).read_bytes()) == (outcome, False, ledger) and after[0] == after[1]


def _recover(state):
    engine = rr.RuntimeReconciler(state, rr.ReconcilerConfig(auto_recover_dispatches=True, dispatch_stuck_seconds=300))
    runs = [engine.run(dry_run=dry, now=ASKED + timedelta(days=1)) for dry in (True, False)]
    dry, real = [({a.entity_id for a in run.recovered_dispatches if a.from_state == "failed_delivery"},
                  {a.entity_id for a in run.timed_out_dispatches}, [a.entity_id for a in run.needs_review], run.errors) for run in runs]
    assert dry == real
    return real


def test_recover_leaves_exactly_the_cancelled_attempt(state_dir):
    for did, attempt, count in (("d", 1, 1), ("d-1", 1, 2), ("d-over", 3, 3), ("d-plain", 0, 1), ("d-none", 0, 0)):
        k6._insert_row(state_dir, dispatch_id=did, state="failed_delivery", attempt_count=count)
        if attempt: _end(state_dir, attempt, did, **CANCELLED)
    _end(state_dir, 1, "d-plain", end_state="failed", reason="lane_failed")
    recovered, _, review, errors = _recover(state_dir)
    assert (recovered, sorted(review), errors) == ({"d-1", "d-plain", "d-none"}, ["d", "d-over"], [])
    assert {k6._row(state_dir, did)["state"] for did in ("d", "d-over")} == {"failed_delivery"}


@pytest.mark.parametrize("alive,mode,stays", [("live", "v3", True), ("unknown", "v3", True), ("dead", "v3", False), ("live", "legacy", False)])
@pytest.mark.parametrize("row", ["running", "delivering"])  # the door leaves the row of a building dispatch on delivering
def test_recover_does_not_time_out_a_builder_that_may_still_run(state_dir, row, alive, mode, stays):
    k6._insert_row(state_dir, state=row)
    with k6.get_connection(state_dir) as conn:
        conn.execute("UPDATE dispatches SET updated_at = ?", (k6.START,)), conn.commit()
    _start(state_dir, alive=alive, mode=mode)
    assert _recover(state_dir)[1] == (set() if stays else {DID})
    assert (k6._row(state_dir)["state"] == row) is stays


@pytest.mark.parametrize("spoil", ["directory", "broken_line"])
def test_recover_moves_no_failed_delivery_row_on_evidence_it_cannot_read(state_dir, spoil):
    k6._insert_row(state_dir, state="failed_delivery")
    if spoil == "directory": k6._ledger(state_dir).mkdir()
    if spoil == "broken_line": _ledger_line(state_dir, "{garbled")
    recovered, _, _, errors = _recover(state_dir)
    assert (recovered, len(errors), k6._row(state_dir)["state"]) == (set(), 1, "failed_delivery")


def test_the_cancel_prefix_wins_over_every_keyword_of_the_classifier():
    assert classifier._map_captured_reason(f"{dc.CANCELLED_PREFIX} by t0: {WHY}, phantom") == "cancelled"
    assert classifier._map_captured_reason(f"timeout after {dc.CANCELLED_PREFIX}") == "deadline-kill" and "failed⟨cancelled⟩" in classifier.CLOSED_OUTCOMES


def _rotate(state, monkeypatch, **end):
    """A finished attempt whose start and end the real rotation moved to the epoch 1 archive."""
    monkeypatch.setattr(cs, "_refuse_a_git_anchor", lambda live_file: None)
    monkeypatch.setattr(cs, "RECEIPTS_MAX_RECORDS", rotation.CAP)
    ledger = k6._ledger(state)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    rotation.nhc.append_epoch_marker(ledger, 1)
    _start(state), _end(state, **end)
    rotation._due(ledger)
    assert cs.compact_receipts(state) == 0 and DID.encode() not in ledger.read_bytes()
    return rotation._archive(ledger)


@pytest.mark.parametrize("both_places", [False, True])  # True: a rotation that stopped halfway
def test_a_cancelled_attempt_in_an_archive_stays_cancelled(state_dir, monkeypatch, capsys, both_places):
    k6._insert_row(state_dir, state="failed_delivery", attempt_count=1)
    archive = _rotate(state_dir, monkeypatch, **CANCELLED)
    if both_places:
        ledger = k6._ledger(state_dir)
        ledger.write_bytes(gzip.decompress(archive.read_bytes()) + ledger.read_bytes())
    recovered, _, review, errors = _recover(state_dir)
    assert (recovered, review, errors, k6._row(state_dir)["state"]) == (set(), [DID], [], "failed_delivery")
    (action,) = rr.RuntimeReconciler(state_dir, rr.ReconcilerConfig(auto_recover_dispatches=True)).run(dry_run=True).needs_review
    assert "Cancelled on request" in action.reason
    assert cli.main([DID, "--reason", WHY, "--attempt", "1"]) == 3
    assert "already_finished: attempt 1 already ended as failed" in capsys.readouterr().out


@pytest.mark.parametrize("how", ["missing", "unreadable", "empty"])
def test_a_damaged_archive_is_never_read_as_not_cancelled(state_dir, monkeypatch, capsys, how):
    k6._insert_row(state_dir, state="failed_delivery", attempt_count=1)
    rotation._damage(_rotate(state_dir, monkeypatch, **CANCELLED), how)
    if how == "missing":  # only a later epoch tells the reader that epoch 1 has to exist
        assert not rotation._archive(k6._ledger(state_dir)).exists()
    assert cli.main([DID, "--reason", WHY, "--attempt", "1"]) == 4
    assert "cannot_tell: " in capsys.readouterr().out and not list(state_dir.rglob("*.cancel"))
    recovered, _, review, errors = _recover(state_dir)
    assert (recovered, review, len(errors), k6._row(state_dir)["state"]) == (set(), [], 1, "failed_delivery")
