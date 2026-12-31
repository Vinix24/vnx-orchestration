"""ADR-119 decision 8 (V-12): every dispatch has its own event stream, on every terminal."""

from __future__ import annotations

import gzip
import json
import multiprocessing
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import atomic_io  # noqa: E402
import decision_executor  # noqa: E402
import dispatch_start  # noqa: E402
import dispatch_worktree_isolation as dwi  # noqa: E402
import event_analyzer  # noqa: E402
import event_store  # noqa: E402
import governance_receipts  # noqa: E402
import plan_gate_panel  # noqa: E402
import report_assembler  # noqa: E402
import report_extraction  # noqa: E402
import t0_decision_summarizer  # noqa: E402
from event_store import EventStore  # noqa: E402
from test_k4b_door_hand_over import PROJECT, _hermetic_append  # noqa: E402,F401

A, B = "20261224-job", "20261224-job-extra"  # one id is a prefix of the other


@pytest.fixture()
def events(tmp_path):
    return tmp_path / "events"


@pytest.fixture()
def store(events):
    return EventStore(events_dir=events)


def _put(store, dispatch_id, *numbers, terminal="T1", pad=""):
    for n in numbers:
        store.append(terminal, {"type": "text", "data": {"n": n, "text": f"{n}{pad}"}}, dispatch_id=dispatch_id)


def _read(path):
    with event_store.open_archive_text(path) as f:
        return [json.loads(line) for line in f]


def _numbers(path):
    return [event["data"].get("n") for event in _read(path)]


def _line(n, dispatch_id=A, *, terminal="T1", at=None):
    """An event as an older version wrote it, *at* seconds into a fixed minute; ``at=""`` leaves the time out."""
    event = {"type": "text", "timestamp": f"2001-05-01T10:00:{n if at is None else at:0>2}+00:00", "dispatch_id": dispatch_id,
             "terminal": terminal, "sequence": n, "data": {"n": n, "text": str(n)}}
    return json.dumps({key: value for key, value in event.items() if key != "timestamp" or at != ""}) + "\n"


def _put_file(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines))
    return path


def _run_numbers(events, dispatch_id=A, terminal="T1"):
    lines = report_extraction.dispatch_events(events, terminal, dispatch_id)
    return [json.loads(line)["data"]["n"] for line in lines if line]


def _write_many(events, dispatch_id, start):
    store = EventStore(events_dir=events)
    start.wait(30)
    _put(store, dispatch_id, *range(100))
    store.archive("T1", dispatch_id)


def test_two_dispatches_in_turn_keep_their_lines(store, events):
    for n in range(40):
        _put(store, (A, B)[n % 2], n // 2)
    assert store.run_ids("T1") == [A, B] and store.event_count("T1", A) == 20
    assert len(list(store.tail_lane("T1"))) == 40 and store.last_event("T1", B)["dispatch_id"] == B
    assert [(lane["id"], lane["event_count"], len(lane["runs"])) for lane in store.list_lanes()] == [("T1", 40, 2)]
    assert [_numbers(store.archive("T1", d)) for d in (A, B)] == [list(range(20))] * 2 and not (events / "T1.ndjson").exists()


def test_two_processes_at_the_same_time(store, events):
    context = multiprocessing.get_context("spawn")
    start = context.Event()
    workers = [context.Process(target=_write_many, args=(events, d, start)) for d in (A, B)]
    for worker in workers:
        worker.start()
    start.set()
    assert [(worker.join(60), worker.exitcode) for worker in workers] == [(None, 0)] * 2
    assert [_numbers(store.resolve_archive("T1", d)) for d in (A, B)] == [list(range(100))] * 2


def test_an_event_without_a_usable_id_stays_in_the_shared_file(store, events):
    for dispatch_id in ("", None, "../escape", "a/b"):
        _put(store, dispatch_id, 1)
    store.clear("T1", archive_dispatch_id="a/b")
    assert _numbers(events / "T1.ndjson") == [1] * 4
    assert store.archive("T1", "../escape") is None and not (events / "archive").exists()


def test_a_report_finds_a_finished_dispatch_in_the_old_shared_file(events, tmp_path, monkeypatch):
    """Nobody wrote on these terminals since the upgrade: the three callers of ``run_lines`` still find the run."""
    monkeypatch.delenv("VNX_HAIKU_CLASSIFY", raising=False)  # 1 starts a real claude (OI-3835)
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path))
    shared = [_put_file(events / f"{t}.ndjson", *(_line(n, d, terminal=t) for n, d in enumerate((A, B, A, B)))) for t in ("T1", "T0")]
    before = [path.read_bytes() for path in shared]
    trigger = _put_file(tmp_path / "trigger.json", json.dumps({"dispatch_id": A, "terminal": "T1", "track": "A"}))
    assembled = report_assembler.assemble_from_trigger(trigger, repo_path=tmp_path).report.extraction
    for extraction in (assembled, report_extraction.run_extraction(A, "T1", "A", "", repo_path=tmp_path)):
        assert (extraction.exit_summary, extraction.events.text_block_count) == ("2", 2)
    assert [event["data"]["n"] for event in t0_decision_summarizer.load_session_events(A)] == [0, 2]
    assert [path.read_bytes() for path in shared] == before and not (events / "archive").exists()


def test_only_the_events_of_this_run_and_this_terminal_count(events):
    ledger = '{"type":"x","dispatch_id":"%s","sequence":1,"data":{"n":9}}\n' % A  # a system stream names no terminal
    _put_file(events / "T1.ndjson", _line(1), _line(2, B), _line(3, terminal="T2"), _line(4, ""), ledger, "torn\n", _line(5))
    _put_file(events / "decisions.ndjson", ledger)
    assert _run_numbers(events) == [1, 5] and _run_numbers(events, terminal="decisions") == []


def test_old_shared_lines_stand_in_the_order_of_their_time(events):
    """The archive holds lines from before and after the old ones, so no fixed place of the old lines is right."""
    _put_file(events / "archive" / "T1" / f"{A}.ndjson", _line(1), _line(6), _line(7, at=""))
    shared = _put_file(events / "T1.ndjson", _line(1), _line(2).replace("+00:00", "Z"), _line(3, at="02.500"))
    _put_file(events / "T1" / f"{A}.ndjson", _line(8))
    assert _run_numbers(events) == [1, 2, 3, 6, 7, 8]  # 1 stands in two files and counts once; 7 has no time and stays behind 6
    assert report_extraction.extract_exit_summary(report_extraction.dispatch_events(events, "T1", A), A) == "8"
    shared.unlink()
    assert _run_numbers(events) == [1, 6, 7, 8]


@pytest.mark.parametrize("name", ["T1.ndjson", f"T1/{A}.ndjson", f"archive/T1/{A}.ndjson.gz"])
def test_a_file_that_cannot_be_read_is_logged_and_gives_none(store, events, caplog, name):
    _put_file(events / "T1.ndjson", _line(1))
    if name.endswith(".gz"):
        _put_file(events / name, "no gzip")
    else:
        (events / name).unlink(missing_ok=True)
        (events / name).mkdir(parents=True)  # a directory cannot be read as a file, by any user
    with pytest.raises(OSError):
        store.run_lines("T1", A)
    assert report_extraction.dispatch_events(events, "T1", A) == [] and "cannot read the events of" in caplog.text


def test_a_lane_shows_its_old_shared_lines_and_a_run_that_writes_now_does_not(store, events):
    _put_file(events / "T1.ndjson", _line(1), _line(2, B))
    assert [event["data"]["n"] for event in store.tail_lane("T1")] == [1, 2] == [event["data"]["n"] for event in store.tail("T1")]
    assert store.last_event("T1")["data"]["n"] == 2 and store.event_count("T1") == 2
    assert [(lane["id"], lane["event_count"], lane["dispatch_id"], lane["runs"]) for lane in store.list_lanes()] == [("T1", 2, B, [])]
    assert store.last_event("T1", A) is None and store.event_count("T1", A) == 0


@pytest.mark.parametrize("teardown", [
    lambda store: store.archive("T1", A), lambda store: store.archive_late_events("T1", A),
    lambda store: store.archive_completed_stream("T1", A), lambda store: store.clear("T1", dispatch_id=A)])
def test_a_run_leaves_the_old_shared_file_alone(store, events, teardown):
    shared = _put_file(events / "T1.ndjson", _line(1), _line(2, B), _line(3))
    before = shared.read_bytes()
    _put(store, A, 4, 5)
    assert shared.read_bytes() == before and _run_numbers(events) == [1, 3, 4, 5]
    teardown(store)
    assert shared.read_bytes() == before and _run_numbers(events) == [1, 3, 4, 5]
    assert _numbers(store.resolve_archive("T1", A)) == [4, 5] and store.run_ids("T1") == []


def test_an_event_without_an_id_goes_behind_the_old_lines_until_a_clear(store, events):
    shared = _put_file(events / "T1.ndjson", _line(1), _line(2, B))
    archive = _put_file(events / "archive" / "T1" / f"{B}.ndjson", _line(0, B))
    _put(store, "", 3)
    assert _numbers(shared) == [1, 2, 3] and _run_numbers(events) == [1]
    store.clear("T1")
    assert shared.read_bytes() == b"" and _numbers(archive) == [0] and _run_numbers(events) == []


@pytest.mark.parametrize("disk_full", [False, True])
def test_the_size_limits_take_the_whole_shared_file(events, monkeypatch, disk_full):
    """The old lines go along to an archive a report does not read; docs/operations/EVENT_STREAMS.md names this limit."""
    shared = _put_file(events / "T1.ndjson", _line(1), _line(2, B))
    store = EventStore(events_dir=events, rotation_threshold_bytes=1)
    if disk_full:
        monkeypatch.setattr(event_store, "_write_archive", Mock(side_effect=OSError("disk full")))
        monkeypatch.setattr(event_store, "_SIZE_HARD_LIMIT_BYTES", 10)
    _put(store, "", 3)
    assert [event["type"] for event in _read(shared)] == ["stream_truncated"] * disk_full
    assert [(p.name[:14], _numbers(p)) for p in store.list_archive_ids("T1")] == [("size-rotation-", [1, 2, 3])] * (not disk_full)
    assert _run_numbers(events) == []


@pytest.mark.parametrize("terminal", ["T1", "ephemeral"])
@pytest.mark.parametrize("compressed", [False, True])
def test_a_second_legacy_attempt_writes_behind_the_first(store, events, begin, monkeypatch, terminal, compressed):
    monkeypatch.setenv("VNX_LEDGER_LIFECYCLE", "0")
    assert [begin(), begin()] == [1, 1] and not (events / f"{A}.attempt").exists()
    _put(store, A, 1, 2, terminal=terminal)
    _put(store, B, 7, terminal=terminal)
    archive = store.archive(terminal, A)
    if compressed:
        plain, archive = archive, Path(f"{archive}.gz")
        archive.write_bytes(gzip.compress(plain.read_bytes()))
        plain.unlink()
    _put(store, A, 3, 4, terminal=terminal)
    assert store.archive(terminal, A) == archive and _numbers(archive) == [1, 2, 3, 4]
    assert store.list_archive_ids(terminal) == [archive] and _numbers(events / terminal / f"{B}.ndjson") == [7]


def test_a_run_above_the_threshold_has_one_archive_in_order(events):
    store = EventStore(events_dir=events, rotation_threshold_bytes=2000)
    _put(store, A, *range(60), pad="x" * 100)
    archive = store.archive("T1", A)
    assert _numbers(archive) == list(range(60)) and list(archive.parent.glob("*.ndjson")) == [archive]


@pytest.mark.parametrize("writes_fail", [1, 10**6])
def test_the_hard_limit_empties_the_stream(store, events, monkeypatch, writes_fail):
    """The rotation fails; the hard limit moves the lines, or records their loss when it fails too."""
    real = event_store._write_archive
    write = Mock(side_effect=lambda *a: real(*a) if write.call_count > writes_fail else (_ for _ in ()).throw(OSError("disk full")))
    _put(store, A, *range(5))
    monkeypatch.setattr(event_store, "_write_archive", write)
    monkeypatch.setattr(event_store, "_SIZE_ROTATION_BYTES", 10)
    monkeypatch.setattr(event_store, "_SIZE_HARD_LIMIT_BYTES", 10)
    before = store.live_path("T1", A).stat().st_size
    _put(store, A, 5)
    live = _read(store.live_path("T1", A))
    if writes_fail == 1:
        assert live == [] and _numbers(store.resolve_archive("T1", A)) == list(range(6))
    else:
        assert [event["type"] for event in live] == ["stream_truncated"]
        assert live[0]["data"]["bytes_lost"] > before and live[0]["dispatch_id"] == A
    assert store.oversize_flags() == []


def test_the_report_finds_the_events_during_the_run_and_after(store, tmp_path, monkeypatch):
    monkeypatch.delenv("VNX_HAIKU_CLASSIFY", raising=False)  # 1 starts a real claude (OI-3835)
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path))
    trigger = tmp_path / "trigger.json"
    trigger.write_text(json.dumps({"dispatch_id": A, "terminal": "T1", "track": "A"}))

    def summary():
        extraction = report_assembler.assemble_from_trigger(trigger, repo_path=tmp_path).report.extraction
        return extraction.exit_summary, extraction.events.text_block_count

    _put(store, B, 8)
    _put(store, A, 1)
    store.archive("T1", A)  # as a size rotation does: the head in the archive, the rest live
    _put(store, A, 2)
    assert summary() == ("2", 2)
    store.archive("T1", A)
    assert summary() == ("2", 2)


def test_the_summarizer_reads_t0_through_the_store(store, tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path))
    _put(store, A, 1, terminal="T0")
    assert len(t0_decision_summarizer.load_session_events()) == 1
    store.archive("T0", A)
    assert len(t0_decision_summarizer.load_session_events(A)) == 1
    with pytest.raises(FileNotFoundError):
        t0_decision_summarizer.load_session_events(B)


@pytest.mark.parametrize("terminal, disk_full", [(t, d) for t in ("T0", "plan-gate-parent") for d in (False, True)])
def test_a_writer_without_a_teardown_archives_its_own_stream(store, tmp_path, monkeypatch, caplog, terminal, disk_full):
    monkeypatch.setattr(event_store, "_write_archive", Mock(side_effect=OSError("disk full") if disk_full else event_store._write_archive))
    if terminal == "T0":
        monkeypatch.setattr(decision_executor, "_cycle_dispatch_count", 0)  # earlier tests in this process count too
        monkeypatch.setattr(decision_executor, "_get_dispatch_writer", lambda: (Mock(), lambda **_: A))
        assert "dispatched" == decision_executor._handle_dispatch({"dispatch_target": "T1", "dispatch_task": "a task"}, "test", state_dir=tmp_path / "state", dry_run=False)
    else:
        reaped = Mock(preserved_path=None, branch_kept_local=False, branch_kept_remote=False)
        monkeypatch.setattr(dwi, "resolve_consumer_project_root", lambda: tmp_path)
        monkeypatch.setattr(dwi, "_dispatch_worktree_dir", lambda *_: tmp_path / "absent")  # the real one may run git
        monkeypatch.setattr(dwi, "remove_dispatch_worktree_if_present", lambda d, **kw: dwi._emit_provider_teardown_events(
            kw["terminal_id"], d, "clean", reaped, None, fabric_versions=("", ""), data_dir=kw["data_dir"]))
        monkeypatch.setattr(plan_gate_panel.subprocess, "run", Mock(side_effect=plan_gate_panel.subprocess.TimeoutExpired("child", 1)))
        with pytest.raises(plan_gate_panel.subprocess.TimeoutExpired):
            plan_gate_panel._run_provider_lane_child(["child"], env={}, timeout_seconds=1, dispatch_id=A, data_dir=tmp_path)
    assert ([lane["dispatch_id"] for lane in store.list_lanes()], "disk full" in caplog.text) == ([A] * disk_full, disk_full)
    assert [e["dispatch_id"] for e in _read((store.live_path if disk_full else store.resolve_archive)(terminal, A))] == [A]


@pytest.fixture()
def begin(tmp_path, monkeypatch, _hermetic_append):  # noqa: F811
    """The hand-over of the next attempt of A; the lane of the one before it is dead."""
    monkeypatch.setenv("VNX_LEDGER_LIFECYCLE", "1")
    monkeypatch.setattr(dispatch_start, "_liveness", lambda *a, **kw: None)
    spec = _put_file(tmp_path / "state" / "spec.json", "{}")
    return lambda: dispatch_start.begin(project_id=PROJECT, dispatch_id=A, role="backend-developer", base_sha="a1",
                                        spec_file=spec, target_slot="T1", state_dir=spec.parent).attempt


def test_every_attempt_has_its_own_file(store, events, begin, monkeypatch):
    import retroactive_backfill
    monkeypatch.setattr(retroactive_backfill, "ARCHIVE_DIR", events / "archive")
    paths = []
    for k in (1, 2, 3):
        assert begin() == k
        _put(store, A, k, 10 * k)
        _put(store, B, k)
        assert (store.run_ids("T1"), len(store.list_lanes()[0]["runs"]), len(list(store.tail_lane("T1")))) == ([A, B], 2, 2 + k)
        paths.append(store.archive("T1", A))  # what a ledger line holds as events_path
        assert _numbers(paths[-1]) == _run_numbers(events) == [k, 10 * k]
        assert store.resolve_archive("T1", A) == paths[-1]
    assert [path.name for path in paths] == [f"{A}.ndjson", f"{A}.attempt-2.ndjson", f"{A}.attempt-3.ndjson"]
    assert [event_store.find_archive_file(events, name) for name in (A, f"{A}.attempt-2", f"{A}.attempt-4")] == [paths[2], paths[1], None]
    assert [(b.dispatch_id, b.total_events) for b in event_analyzer.analyze_all(events / "archive")] == [(A, 6)]
    assert retroactive_backfill._build_archive_index() == {A: paths}
    assert [json.loads(line)["data"]["n"] for line in retroactive_backfill._archive_lines(paths)] == [1, 10, 2, 20, 3, 30]
    for path in paths:
        Path(f"{path}.gz").write_bytes(gzip.compress(path.read_bytes()))
        path.unlink()
    assert [_numbers(path) for path in paths] == [[1, 10], [2, 20], [3, 30]] and _run_numbers(events, B) == [1, 2, 3]


@pytest.mark.parametrize("fails", [False, True])
def test_what_attempt_1_left_live_never_mixes_with_attempt_2(store, events, begin, caplog, fails):
    begin()
    _put(store, A, 1)
    _put(store, A, 2, terminal="T2")
    if fails:
        _put_file(events / "archive", "a file where the folder must be")
    assert begin() == 2
    _put(store, A, 3)
    first = events if fails else events / "archive"
    assert [_numbers(first / t / f"{A}.ndjson") for t in ("T1", "T2")] == [[1], [2]]
    assert _numbers(events / "T1" / f"{A}.attempt-2.ndjson") == [3] and store.run_ids("T1") == [A]
    assert sum("are not archived" in record.message for record in caplog.records) == fails


@pytest.mark.parametrize("write", [Mock(side_effect=OSError("disk full")), lambda path, text: _put_file(path, "x")])
def test_an_attempt_without_a_readable_number_does_not_start(tmp_path, begin, monkeypatch, write):
    begin()
    ledger = tmp_path / "state" / "t0_receipts.ndjson"
    before = ledger.read_bytes()
    with monkeypatch.context() as patch, pytest.raises(dispatch_start.StartRefused) as refused:
        patch.setattr(atomic_io, "atomic_write_text", write)
        begin()
    assert refused.value.code == "event_stream_attempt_unwritable" and refused.value.code in dispatch_start.REFUSALS_BEFORE_START_LINE
    assert ledger.read_bytes() == before and begin() == 2


@pytest.mark.parametrize("number", ["x", "0", "1", "-2", "", "2\n"])
def test_a_bad_number_file_never_gives_the_plain_name(store, events, number):
    _put_file(events / f"{A}.attempt", number)
    _put(store, B, 1)
    for call in (lambda: _put(store, A, 1), lambda: store.run_lines("T1", A), lambda: store.archive("T1", A)):
        with pytest.raises(OSError, match="no attempt number"):
            call()
    assert not (events / "T1" / f"{A}.ndjson").exists() and store.run_ids("T1") == [B]


def test_old_shared_lines_belong_to_attempt_1(store, events, begin):
    _put_file(events / "T1.ndjson", _line(1), _line(2, B))
    assert begin() == 1 and _run_numbers(events) == [1]
    assert begin() == 2 and _run_numbers(events) == [] and _run_numbers(events, B) == [2]


def test_a_large_attempt_2_rotates_into_its_own_archive(events):
    store = EventStore(events_dir=events, rotation_threshold_bytes=2000)
    _put(store, A, 1)
    first = store.archive("T1", A)
    before, second = first.read_bytes(), first.with_name(f"{A}.attempt-2.ndjson")
    _put_file(events / f"{A}.attempt", "2")
    _put(store, A, *range(2, 40), pad="x" * 100)
    assert first.read_bytes() == before and second.exists()
    assert _numbers(second) + _numbers(store.live_path("T1", A)) == list(range(2, 40))


def test_a_run_with_a_bad_number_is_named_and_the_others_are_listed(store, events, caplog):
    _put(store, A, 1), _put(store, B, 1)
    _put_file(events / f"{A}.attempt", "x")
    assert store.run_ids("T1") == [B] and f"run {A} of T1" in caplog.text


def test_the_readers_of_the_archives_take_attempt_2_alone_and_beside_a_broken_attempt_1(events, capsys):
    import retroactive_backfill
    second = _put_file(events / "archive" / "T1" / f"{A}.attempt-2.ndjson", _line(1), _line(2))
    assert [b.dispatch_id for b in event_analyzer.analyze_all(events / "archive")] == [A]
    broken = _put_file(second.with_name(f"{A}.ndjson.gz"), "no gzip")
    assert [(b.dispatch_id, b.total_events) for b in event_analyzer.analyze_all(events / "archive")] == [(A, 2)]
    assert broken.name in capsys.readouterr().err
    assert list(retroactive_backfill._archive_lines([broken, second])) == [_line(1), _line(2)]
    assert broken.name in capsys.readouterr().err


def _refuse_in_the_append_layer(patch, code="receipt_tail_sealed", status=None):
    """The append layer refuses with *code*, or answers *status*; neither writes a line."""
    error = governance_receipts.AppendReceiptError(code, 1, "invented")
    patch.setattr(governance_receipts, "append_receipt_payload",
                  Mock(side_effect=error) if status is None else Mock(return_value=Mock(status=status)))


def _refused_begin(begin, monkeypatch, tmp_path, *, spec_gone=False, **append):
    with monkeypatch.context() as patch, pytest.raises(dispatch_start.StartRefused) as refused:
        if spec_gone:
            (tmp_path / "state" / "spec.json").rename(tmp_path / "spec.gone")
        else:
            _refuse_in_the_append_layer(patch, **append)
        begin()
    if spec_gone:
        (tmp_path / "spec.gone").rename(tmp_path / "state" / "spec.json")
    return refused.value.code


@pytest.mark.parametrize("spec_gone, code", [(True, "spec_unreadable"), (False, "receipt_tail_sealed")])
@pytest.mark.parametrize("done", [1, 2])
def test_a_refused_start_keeps_the_last_attempt_readable(store, events, begin, monkeypatch, tmp_path, spec_gone, code, done):
    for k in range(1, done + 1):
        begin()
        _put(store, A, k)
        store.archive("T1", A)
    marker = store.attempt_marker(A)
    assert _refused_begin(begin, monkeypatch, tmp_path, spec_gone=spec_gone) == code
    assert store.attempt_marker(A) == marker == (None if done == 1 else "2") and _run_numbers(events) == [done]
    assert begin() == done + 1
    _put(store, A, 9)
    assert _run_numbers(events) == [9] and _numbers(events / "archive" / "T1" / f"{A}.ndjson") == [1]


@pytest.mark.parametrize("append, code", [
    ({"status": "duplicate"}, "start_line_duplicate"), ({"status": "queued"}, "start_line_unconfirmed"),
    ({"code": "receipt_write_failed"}, "receipt_write_failed"), ({"code": "lock_failed"}, "lock_failed")])
def test_a_start_line_that_may_be_there_keeps_the_new_marker(store, begin, monkeypatch, tmp_path, append, code):
    begin()
    assert _refused_begin(begin, monkeypatch, tmp_path, **append) == code
    assert store.attempt_marker(A) == "2"


def test_a_marker_that_cannot_be_put_back_leaves_the_first_refusal(store, begin, monkeypatch, tmp_path, caplog):
    begin()
    monkeypatch.setattr(EventStore, "restore_attempt_marker", Mock(side_effect=OSError("disk full")))
    assert _refused_begin(begin, monkeypatch, tmp_path) == "receipt_tail_sealed"
    assert "could not be put back" in caplog.text and "disk full" in caplog.text


def test_a_marker_that_cannot_be_read_is_named_and_not_guessed(store, begin, monkeypatch, tmp_path, caplog):
    begin()
    monkeypatch.setattr(EventStore, "attempt_marker", Mock(side_effect=OSError("no access")))
    assert _refused_begin(begin, monkeypatch, tmp_path) == "receipt_tail_sealed"
    assert "could not be put back" in caplog.text and "no access" in caplog.text
