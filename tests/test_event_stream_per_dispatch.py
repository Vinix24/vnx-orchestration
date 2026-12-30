"""ADR-119 decision 8 (V-12): every dispatch has its own event stream, on every terminal."""

from __future__ import annotations

import gzip
import json
import multiprocessing
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "scripts" / sub) for sub in ("lib", "")]

import decision_executor  # noqa: E402
import dispatch_start  # noqa: E402
import dispatch_worktree_isolation as dwi  # noqa: E402
import event_analyzer  # noqa: E402
import event_store  # noqa: E402
import plan_gate_panel  # noqa: E402
import report_assembler  # noqa: E402
import report_extraction  # noqa: E402
import retroactive_backfill  # noqa: E402
import t0_decision_summarizer  # noqa: E402
from event_store import EventStore  # noqa: E402

A, B = "20261224-job", "20261224-job-extra"  # one id is a prefix of the other
PROJECT = "vnx-dev"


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
    """The numbers in *path*, a file or a ledger line."""
    return [event["data"].get("n") for event in _read(event_store.archive_of_line(path) if isinstance(path, dict) else path)]


def _old_shared_file(events, *dispatch_ids):
    events.mkdir(exist_ok=True)
    (events / "T1.ndjson").write_text("".join(json.dumps(
        {"type": "text", "dispatch_id": d, "terminal": "T1", "sequence": n, "data": {"n": n}}) + "\n" for n, d in enumerate(dispatch_ids)))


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


def test_an_old_shared_file_is_divided_once(store, events):
    _old_shared_file(events, A, B, A, "", B)
    ledger = '{"type":"x","dispatch_id":"%s","sequence":1}\n' % A
    (events / "decisions.ndjson").write_text(ledger)
    for _ in range(2):
        _put(EventStore(events_dir=events), A, 9)
        assert [_numbers(store.resolve_archive("T1", d)) for d in (A, B)] == [[0, 2], [1, 4]]
        assert _numbers(events / "T1.ndjson") == [3]
    store.close_attempt(A, 1)
    assert (events / "decisions.ndjson").read_text() == ledger


def test_the_lines_of_an_archive_that_cannot_be_written_stay(store, events, caplog):
    _old_shared_file(events, A, B)
    (events / "archive" / "T1").mkdir(parents=True)
    (events / "archive" / "T1" / f"{A}.ndjson.gz").write_bytes(b"no gzip")
    _put(store, "other", 1)
    assert _numbers(events / "T1.ndjson") == [0] and _numbers(store.resolve_archive("T1", B)) == [1]
    assert "old lines left in" in caplog.text and report_extraction.dispatch_events(events, "T1", A) == [] and "cannot read" in caplog.text


def test_an_interrupted_split_leaves_the_shared_file_whole(store, events, tmp_path, monkeypatch, caplog):
    _old_shared_file(events, A, B, "")
    shared, before, real = events / "T1.ndjson", (events / "T1.ndjson").read_bytes(), event_store.os.replace
    with monkeypatch.context() as patch:
        patch.setattr(event_store.os, "replace", lambda src, dest: real(src, tmp_path if Path(dest) == shared else dest))
        _put(store, "other", 1)
    assert shared.read_bytes() == before and not list(events.glob("*.tmp")) and "old lines left in" in caplog.text
    _put(EventStore(events_dir=events), "other", 2)
    assert _numbers(store.live_path("T1", "other")) == [1, 2] and _numbers(shared) == [2]
    assert [_numbers(store.resolve_archive("T1", d)) for d in (A, B)] == [[0], [1]]


@pytest.mark.parametrize("step, left", [("_split_shared", [2, 9]), ("_rotate_on_size", [2, 9]), ("clear", [])])
def test_a_waiter_on_a_divided_shared_file_leaves_the_new_one_right(events, monkeypatch, step, left):
    """While the step waits on the lock, another store divides the file and appends line 9."""
    _old_shared_file(events, A, B, "")
    waiter = EventStore(events_dir=events, rotation_threshold_bytes=1)
    waiter._divided.add("T1")
    real = event_store.fcntl.flock
    def flock(fd, operation):
        monkeypatch.setattr(event_store.fcntl, "flock", real)
        _put(EventStore(events_dir=events), "", 9)
        real(fd, operation)
    monkeypatch.setattr(event_store.fcntl, "flock", flock)
    getattr(waiter, step)("T1")
    assert _numbers(events / "T1.ndjson") == left
    assert {path.name: _numbers(path) for path in waiter.list_archive_ids("T1")} == {f"{A}.ndjson": [0], f"{B}.ndjson": [1]}


@pytest.fixture()
def second_start(tmp_path, monkeypatch):
    for name, fake in (("lifecycle_enabled", lambda: True), ("process_started_at", lambda pid: "now"),
                       ("_plan_attempt", lambda **key: 2), ("_append_start_line", lambda *a, **k: None)):
        monkeypatch.setattr(dispatch_start, name, fake)
    state = tmp_path / "state"

    def begin():
        handover = dispatch_start.begin(project_id=PROJECT, dispatch_id=A, role="r", base_sha="b", spec_file=tmp_path / "spec", target_slot="T1", state_dir=state)
        assert handover.attempt == 2
        return dispatch_start.previous_attempt_open_path(state, PROJECT, A, 2)
    return begin


def test_a_line_without_a_number_gets_the_oldest_archive(store, events):
    for name, n in ((f"{A}.attempt-10", 10), (f"{A}.attempt-2", 2), (f"{B}.attempt-1", 1)):
        _put(store, name, n)
        store.archive("T1", name)
    assert event_store.archive_of_line({"events_path": f"{events}/archive/T1/{A}.ndjson"}) == store.resolve_archive("T1", f"{A}.attempt-2")


@pytest.mark.parametrize("compressed, number", [(c, n) for c in (False, True) for n in ({"attempt": 1}, {})])  # {}: from before V-12
def test_attempt_two_leaves_two_files(store, events, second_start, compressed, number):
    _put(store, A, 1, 2)
    plain = store.archive("T1", A)
    first_line = {"events_path": str(plain), **number}
    if compressed:
        Path(f"{plain}.gz").write_bytes(gzip.compress(plain.read_bytes()))
        plain.unlink()
    assert _numbers(first_line) == [1, 2]
    _put(store, A, 3)  # left in the live file
    _put(store, B, 7)
    assert not second_start().exists() and _numbers(first_line) == [1, 2, 3]
    _put(store, A, 4)
    assert _numbers({"events_path": str(store.archive("T1", A)), "attempt": 2}) == [4] and _numbers(first_line) == [1, 2, 3]
    assert [_numbers({**first_line, "attempt": n}) for n in (None, True, "1")] == [[1, 2, 3]] * 3  # no number: the oldest
    assert not any(map(event_store.archive_of_line, ({}, {"attempt": 1}, {**first_line, "events_path": f"{plain}/absent"})))
    with pytest.raises(FileExistsError):  # the name of a closed attempt is never replaced
        store.close_attempt(A, 1)
    assert (first := store.resolve_archive("T1", f"{A}.attempt-1")).name.endswith(".gz") is compressed and _numbers(first) == [1, 2, 3] and store.event_count("T1", B) == 1
    assert event_store.find_archive_file(events / "archive", A) == plain
    rows = event_analyzer.analyze_all(events / "archive")  # both attempts count under the one dispatch
    assert ([row.dispatch_id for row in rows], event_analyzer.get_summary(rows)["total_dispatches"]) == ([A, A], 1)


def test_a_failed_rename_leaves_a_mark_and_the_run_starts(store, second_start, monkeypatch):
    _put(store, A, 1)
    with monkeypatch.context() as patch:
        patch.setattr(event_store.os, "rename", lambda *a: (_ for _ in ()).throw(OSError("disk")))
        mark = second_start()
    assert "disk" in mark.read_text() and _numbers(store.resolve_archive("T1", A)) == [1]
    assert not second_start().exists()  # a later hand-over that succeeds takes the mark away


def test_backfill_reads_both_attempts_of_a_dispatch(store, events, monkeypatch):
    for attempt, command in ((1, "git commit"), (2, "git push")):
        store.append("T1", {"type": "tool_use", "data": {"name": "Bash", "input": {"command": command}}}, dispatch_id=A)
        store.close_attempt(A, attempt) if attempt == 1 else store.archive("T1", A)
    monkeypatch.setattr(retroactive_backfill, "ARCHIVE_DIR", events / "archive")
    index = retroactive_backfill._build_archive_index()
    assert [path.name for path in index.pop(A)] == [f"{A}.attempt-1.ndjson", f"{A}.ndjson"] and not index
    summary = retroactive_backfill._parse_archive(*retroactive_backfill._build_archive_index()[A])
    assert summary.committed and summary.pushed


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
