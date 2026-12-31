"""ADR-119 decision 9 (V-13): the end line proves the event stream of its attempt.

Every line goes through the public path (``begin``, ``finalize_exit``, ``_LaneExit``, ``sweep``, ``recover``) into
a real ledger, over a real event store, both under ``tmp_path``.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts" / "lib"), str(ROOT / "scripts")]

import dispatch_cancel  # noqa: E402
import dispatch_envelope  # noqa: E402
import dispatch_exit  # noqa: E402
import dispatch_lifecycle as lifecycle  # noqa: E402
import dispatch_start  # noqa: E402
import dispatch_worktree_isolation  # noqa: E402
import event_store  # noqa: E402
import receipt_schema  # noqa: E402
from append_receipt_internals import payload  # noqa: E402
from append_receipt_internals.lifecycle import end_intent_path, load_end_intent  # noqa: E402
from envelope_types import _AdapterResult  # noqa: E402
from event_store import EventStore  # noqa: E402

PROJECT, DISPATCH, TERMINAL = "vnx-dev", "dlv-a", "ephemeral"
START, LATER = "2026-11-01T10:00:00Z", datetime(2026, 11, 1, 10, tzinfo=timezone.utc) + timedelta(days=2)
PROOF = {"events_count", "events_sha256", "events_path"}
STREAM = PROOF | {"events_unavailable"}


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    real = payload.append_receipt_payload
    monkeypatch.setattr("governance_receipts.append_receipt_payload",
                        lambda receipt, **kw: real(receipt, **{"skip_enrichment": True, **kw}))
    monkeypatch.setattr(payload.facade, "_emit_dispatch_register", lambda receipt: False)
    monkeypatch.setattr(dispatch_start, "process_started_at", lambda pid: "Mon Nov  3 10:00:00 2026")
    monkeypatch.setattr(dispatch_start, "_now", lambda: START)
    monkeypatch.setattr(lifecycle, "liveness", lambda *_a: (lifecycle.LIVENESS_DEAD, None))
    monkeypatch.setenv("VNX_LEDGER_LIFECYCLE", "1")
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    (tmp_path / "state").mkdir()
    return tmp_path / "state"


@pytest.fixture()
def events(tmp_path):
    return EventStore(events_dir=tmp_path / "events")


def begin(state, slot=TERMINAL):
    spec = state.parent / "dispatch-spec.json"
    spec.write_text("{}")
    return dispatch_start.begin(project_id=PROJECT, dispatch_id=DISPATCH, role="backend-developer", base_sha="b1",
                                spec_file=spec, target_slot=slot, state_dir=state)


def put(events, *numbers):
    for n in numbers:
        events.append(TERMINAL, {"type": "text", "data": {"n": n}}, dispatch_id=DISPATCH)


def finished(state):
    lines = map(json.loads, (state / "t0_receipts.ndjson").read_text().splitlines())
    return [line for line in lines if line["event_type"] == "dispatch_finished"]


def stream_of(line):
    return {name: value for name, value in line.items() if name in STREAM}


def end(state, handover, status="success"):
    dispatch_exit.finalize_exit(handover, state_dir=state, status=status)
    return finished(state)[-1]


def proven(state, events, *numbers):
    """One finished attempt with *numbers* as its events: ``(end line, archive)``."""
    handover = begin(state)
    put(events, *numbers)
    line = end(state, handover)
    assert set(stream_of(line)) == PROOF
    return line, events.resolve_archive(TERMINAL, DISPATCH)


def check(state, line):
    return event_store.check_stream_proof(line, state.parent / "events")


def compress(path):
    gz = path.with_name(path.name + ".gz")
    gz.write_bytes(gzip.compress(path.read_bytes()))
    path.unlink()
    return gz


@pytest.mark.parametrize("compressed", ["not", "after the end", "before the end"])
def test_the_proof_holds_for_plain_and_gz_before_and_after_the_teardown(state, events, compressed):
    handover = begin(state)
    put(events, 0, 1)
    raw = events.archive(TERMINAL, DISPATCH)
    if compressed == "before the end":
        compress(raw)
    put(events, 2)  # still live when the attempt ends
    line = end(state, handover)
    assert not events.live_path(TERMINAL, DISPATCH).exists()
    if compressed == "after the end":
        compress(raw)
    archive = events.resolve_archive(TERMINAL, DISPATCH)
    with event_store.open_archive_text(archive) as f:
        content = f.read().encode()
    suffix = ".gz" if compressed == "before the end" else ""
    assert stream_of(line) == {"events_count": 3, "events_sha256": hashlib.sha256(content).hexdigest(),
                               "events_path": f"archive/{TERMINAL}/{DISPATCH}.ndjson{suffix}"}
    assert check(state, line) == "match"
    put(events, 3)
    assert events.archive_late_events(TERMINAL, DISPATCH) == archive
    assert check(state, line) == "match"


def test_a_stream_above_the_rotation_threshold_has_one_proof_over_everything(state, events, monkeypatch):
    monkeypatch.setattr(event_store, "_SIZE_ROTATION_BYTES", 500)
    monkeypatch.setattr(event_store, "_PROOF_BLOCK_BYTES", 7, raising=False)  # a line spans many blocks
    line, archive = proven(state, events, *range(40))
    assert [json.loads(raw)["data"]["n"] for raw in archive.read_text().splitlines()] == list(range(40))
    assert (line["events_count"], line["events_sha256"]) == (40, hashlib.sha256(archive.read_bytes()).hexdigest())
    put(events, 40)
    events.archive_late_events(TERMINAL, DISPATCH)
    assert check(state, line) == "match"


def test_attempt_1_still_holds_after_attempt_2_has_run(state, events):
    first, _archive = proven(state, events, 1)
    second, _archive = proven(state, events, 2, 3)
    assert (first["attempt"], second["attempt"]) == (1, 2)
    assert [Path(line["events_path"]).name for line in (first, second)] == [
        f"{DISPATCH}.ndjson", f"{DISPATCH}.attempt-2.ndjson"]
    assert [check(state, line) for line in (first, second)] == ["match", "match"]
    assert check(state, {**first, "events_path": second["events_path"]}) == "mismatch"


def test_a_late_end_of_attempt_1_never_takes_the_stream_of_attempt_2(state, events):
    handover = begin(state)
    put(events, 1)
    events.start_attempt(DISPATCH, 2)
    put(events, 2)
    assert stream_of(end(state, handover)) == {"events_unavailable": "archive_failed"}
    assert events.event_count(TERMINAL, DISPATCH) == 1


@pytest.mark.parametrize("zipped", [False, True])
def test_a_change_counts_in_the_first_n_lines_only(state, events, zipped):
    line, archive = proven(state, events, 0, 1, 2)
    raw = archive.read_bytes()
    late = raw + b'{"late":1}\n'
    cases = {"mismatch": raw.replace(b'"n":1', b'"n":7') + b'{"late":1}\n', "shorter": raw[:raw.index(b"\n") + 1],
             "match": late.replace(b"late", b"LATE")}
    for expected, content in cases.items():
        archive.write_bytes(content)
        if zipped:
            compress(archive)
        assert check(state, line) == expected


def test_an_unterminated_last_line_is_not_counted(state, events):
    handover = begin(state)
    put(events, 0, 1)
    archive = events.archive(TERMINAL, DISPATCH)
    whole = archive.read_bytes()
    archive.write_bytes(whole + b'{"torn":')
    line = end(state, handover)
    assert (line.get("events_count"), line.get("events_sha256")) == (2, hashlib.sha256(whole).hexdigest())
    put(events, 2)  # the teardown ends the torn line with a newline of its own
    events.archive_late_events(TERMINAL, DISPATCH)
    assert check(state, line) == "match"


@pytest.mark.parametrize("content", [None, b"", b'{"torn":'])
def test_an_attempt_without_a_whole_line_is_no_stream(state, events, content):
    handover = begin(state)
    if content is not None:
        events.archive_dir(TERMINAL).mkdir(parents=True)
        (events.archive_dir(TERMINAL) / f"{DISPATCH}.ndjson").write_bytes(content)
    assert stream_of(end(state, handover)) == {"events_unavailable": "no_stream"}


@pytest.mark.parametrize("cancelled", [False, True])
def test_the_sweep_writes_abandoned_and_leaves_the_stream_alone(state, events, monkeypatch, cancelled):
    begin(state)
    put(events, 0)
    if cancelled:
        monkeypatch.setattr(dispatch_cancel, "now_utc", lambda: START)
        dispatch_cancel.write_request(state, PROJECT, DISPATCH, 1, actor="T0", reason="stop")
    lifecycle.sweep(state_dir=state, now=LATER)
    line, = finished(state)
    assert line["end_state"] == ("failed" if cancelled else "abandoned")
    assert stream_of(line) == {"events_unavailable": "abandoned"}
    assert events.event_count(TERMINAL, DISPATCH) == 1 and events.resolve_archive(TERMINAL, DISPATCH) is None


@pytest.mark.parametrize("status, end_state", [("success", "completed"), ("failure", "failed"), ("timeout", "timed_out")])
@pytest.mark.parametrize("fault", ["read", "move", "damaged gz", "no terminal"])
def test_a_failed_measurement_keeps_the_end_line_and_its_outcome(state, events, monkeypatch, caplog, fault, status, end_state):
    handover = begin(state, slot=None if fault == "no terminal" else TERMINAL)
    put(events, 0)
    if fault == "damaged gz":
        gz = compress(events.archive(TERMINAL, DISPATCH))
        gz.write_bytes(gz.read_bytes()[:-12])

    def denied(*_a, **_kw):
        raise PermissionError("denied")

    if fault == "read":
        monkeypatch.setattr(event_store, "open_archive_bytes", denied, raising=False)
    elif fault == "move":
        monkeypatch.setattr(event_store, "_write_archive", denied)
    with caplog.at_level(logging.WARNING, logger="dispatch_exit"):
        line = end(state, handover, status)
    assert line["end_state"] == end_state
    assert stream_of(line) == {"events_unavailable": "archive_failed"}
    assert len([r for r in caplog.records if "not proven" in r.getMessage()]) == 1


def test_a_replay_writes_the_frozen_fields_and_does_not_measure_again(state, events, monkeypatch):
    handover = begin(state)
    put(events, 0, 1)
    with monkeypatch.context() as crash:  # the lane dies between the freeze and the append
        crash.setattr(lifecycle, "_append_end_line", lambda *_a, **_kw: 1 / 0)
        assert dispatch_exit.finalize_exit(handover, state_dir=state, status="success") is None
    frozen = stream_of(json.loads(load_end_intent(end_intent_path(state, PROJECT, DISPATCH, 1))["line"]))
    assert frozen.get("events_count") == 2 and finished(state) == []
    put(events, 2)
    assert dispatch_exit.stream_fields(handover, state) == frozen
    assert events.event_count(TERMINAL, DISPATCH) == 1  # the second attempt to finish moved nothing
    events.archive_late_events(TERMINAL, DISPATCH)
    lifecycle.recover(state_dir=state, project_id=PROJECT, dispatch_id=DISPATCH, attempt=1)
    line, = finished(state)
    assert stream_of(line) == frozen and check(state, line) == "match"


def test_the_lane_measures_after_govern_and_before_the_teardown(state, events, monkeypatch):
    handover = begin(state)
    put(events, 0)
    monkeypatch.setattr(dispatch_envelope, "_govern", lambda *_a, **_kw: put(events, 1) or (None, state / "t0_receipts.ndjson"))
    monkeypatch.setattr(dispatch_worktree_isolation, "remove_dispatch_worktree", lambda *_a, **_kw: put(events, 2))
    lane = dispatch_envelope._LaneExit(handover, state_dir=state, wt_path=None, dispatch_id=DISPATCH,
                                       project_root=state, terminal_id=TERMINAL)
    lane.govern(SimpleNamespace(), _AdapterResult(returncode=0, completion_text="", status="success"), None, None)
    line, = finished(state)
    assert (line["end_state"], line.get("events_count")) == ("completed", 2)
    assert len(events.run_lines(TERMINAL, DISPATCH)) == 4  # three lines and the empty end
    assert check(state, line) == "match"


def test_the_line_holds_no_absolute_path_and_the_schema_names_its_fields(state, events):
    line, _archive = proven(state, events, 0)
    assert not Path(line["events_path"]).is_absolute() and str(state.parent) not in json.dumps(line)
    assert STREAM <= set(receipt_schema.LIFECYCLE_OPTIONAL_FIELDS["dispatch_finished"])
    receipt_schema.validate_lifecycle_receipt({name: value for name, value in line.items() if name not in STREAM})


@pytest.mark.parametrize("change", [
    {"events_count": None}, {"events_count": 0}, {"events_count": True}, {"events_count": "1"}, {"events_sha256": None},
    {"events_sha256": "A" * 64}, {"events_path": None}, {"events_path": "archive/ephemeral/other.ndjson"},
    {"events_path": "archive/ephemeral"}, {"events_path": "../outside.ndjson"}, {"events_path": "/outside.ndjson"},
    {"events_path": "archive/link.ndjson"}, {"events_path": f"archive/{TERMINAL}/../{TERMINAL}/{DISPATCH}.ndjson"},
    {"events_unavailable": "no_stream"}])
def test_a_line_without_a_usable_proof_is_unreadable(state, events, change):
    line, archive = proven(state, events, 0)
    outside = state.parent / "outside.ndjson"
    outside.write_bytes(archive.read_bytes())
    (events.archive_dir(TERMINAL).parent / "link.ndjson").symlink_to(outside)
    if change.get("events_path") == "/outside.ndjson":
        change = {"events_path": str(outside)}
    assert check(state, {**line, **change}) == "unreadable"
    assert check(state, {name: value for name, value in line.items() if name not in change}) == (
        "match" if "events_unavailable" in change else "unreadable")


@pytest.mark.parametrize("damage", [
    lambda raw: raw[:-12], lambda raw: raw[:12] + b"\xff" * 8 + raw[20:], lambda _raw: b"no gzip", None])
def test_a_damaged_or_missing_archive_is_unreadable_and_never_raises(state, events, damage):
    line, archive = proven(state, events, 0, 1)
    gz = compress(archive)
    assert check(state, line) == "match"
    gz.unlink() if damage is None else gz.write_bytes(damage(gz.read_bytes()))
    assert check(state, line) == "unreadable"
