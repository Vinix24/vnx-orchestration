"""V-2: the five readers read a dispatch's end line, not only ``task_complete``.

End lines come from the real builder (``dispatch_exit.build_end_line``); the
start and lane lines carry the fields of their writers (``dispatch_start``,
``subprocess_dispatch_internals/receipt_writer``).
"""

from __future__ import annotations

import importlib.util
import json
import queue
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "lib"))

import backfill_dispatch_metadata as bfm  # noqa: E402
import headless_orchestrator  # noqa: E402
import headless_trigger  # noqa: E402
import retroactive_backfill as rb  # noqa: E402
from dispatch_exit import build_end_line  # noqa: E402

# scripts/lib holds a module of the same name, so the script is loaded by path.
_SPEC = importlib.util.spec_from_file_location("v2_intel_script", SCRIPTS / "intelligence_backfill.py")
intel = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(intel)

PID, DID = "vnx-dev", "dlv-v2-readers"


def end(end_state, attempt=1, did=DID, project=PID):
    handover = SimpleNamespace(project_id=project, dispatch_id=did, attempt=attempt)
    return build_end_line(handover, role="backend-developer", end_state=end_state,
                          reason=None if end_state == "completed" else "lane_failed",
                          no_push="no_push:no_worktree", timestamp="2026-12-23T10:05:00Z")


def start(attempt=1):
    return {"timestamp": "2026-12-23T10:00:00Z", "event_type": "dispatch_started",
            "project_id": PID, "dispatch_id": DID, "attempt": attempt,
            "role": "backend-developer", "lifecycle_mode": "v3"}


def lane(status, event_type="subprocess_completion", **extra):
    return {"timestamp": "2026-12-23T10:04:00Z", "event_type": event_type,
            "receipt_kind": "dispatch", "dispatch_id": DID, "terminal": "T1",
            "status": status, "source": "subprocess", "gate": "planning", **extra}


REPORT = {"timestamp": "2026-12-23T10:06:00Z", "event_type": "report_ingested",
          "project_id": PID, "dispatch_id": DID, "attempt": 1, "gate": "planning"}
GOVERNED = {"timestamp": "2026-12-23T10:04:00Z", "event_type": "dispatch_governed",
            "project_id": PID, "dispatch_id": DID, "status": "success", "gate": "planning"}


def ledger(tmp_path, *lines):
    path = tmp_path / "t0_receipts.ndjson"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


def metadata(tmp_path, monkeypatch, *lines):
    best = bfm._best_receipt_per_dispatch(bfm._load_completion_receipts(ledger(tmp_path, *lines)), PID)
    return {did: bfm._outcome(rec) for did, rec in best.items()}


def experiments(tmp_path, monkeypatch, *lines):
    monkeypatch.setattr(rb, "RECEIPTS_PATH", ledger(tmp_path, *lines))
    return {did: {True: "success", False: "failure", None: "unknown"}[
        rb._experiment_receipt_fallback(rec, None, None)[0]]
        for did, rec in rb._load_receipts().items()}


def gates(tmp_path, monkeypatch, *lines):
    monkeypatch.setattr(intel, "RECEIPTS_NDJSON", ledger(tmp_path, *lines))
    results = intel.load_gate_results()
    assert len(results) == len({r["dispatch_id"] for r in results}), "a dispatch counts once"
    return {r["dispatch_id"]: {"pass": "success", "fail": "failure"}[r["status"]] for r in results}


READERS = [metadata, experiments, gates]
# A dispatch_finished names no gate; the gate reader takes it from the dispatch's other lines.
GATED = {gates: (GOVERNED,)}


@pytest.mark.parametrize("read", READERS)
@pytest.mark.parametrize("end_state,expected", [("completed", "success"), ("failed", "failure")])
def test_only_an_end_line(tmp_path, monkeypatch, read, end_state, expected):
    lines = (start(), *GATED.get(read, ()), end(end_state))
    assert read(tmp_path, monkeypatch, *lines) == {DID: expected}


@pytest.mark.parametrize("read", READERS)
@pytest.mark.parametrize("end_state", ["timed_out", "abandoned"])
def test_a_lost_attempt_is_never_a_success(tmp_path, monkeypatch, read, end_state):
    found = read(tmp_path, monkeypatch, start(), lane("success", "task_complete"), end(end_state))
    assert found.get(DID) != "success"


@pytest.mark.parametrize("read", READERS)
def test_the_end_line_wins_over_a_legacy_line(tmp_path, monkeypatch, read):
    lines = (start(), lane("success", "task_complete"), end("failed"), lane("success"))
    assert read(tmp_path, monkeypatch, *lines) == {DID: "failure"}


@pytest.mark.parametrize("read", READERS)
def test_the_highest_attempt_wins(tmp_path, monkeypatch, read):
    lines = (start(1), *GATED.get(read, ()), end("failed", 1), start(2), end("completed", 2))
    assert read(tmp_path, monkeypatch, *lines) == {DID: "success"}


@pytest.mark.parametrize("read", READERS)
@pytest.mark.parametrize("first", [end("completed"), lane("success", "task_complete")])
def test_a_running_second_attempt_has_no_success(tmp_path, monkeypatch, read, first):
    assert read(tmp_path, monkeypatch, start(1), first, start(2)) == {}


@pytest.mark.parametrize("read", READERS)
def test_report_ingested_and_dispatch_governed_end_nothing(tmp_path, monkeypatch, read):
    assert read(tmp_path, monkeypatch, REPORT, GOVERNED) == {}


@pytest.mark.parametrize("read", READERS)
def test_an_unreadable_ledger_raises(tmp_path, monkeypatch, read):
    (tmp_path / "t0_receipts.ndjson").mkdir()
    monkeypatch.setattr(sys.modules[__name__], "ledger", lambda p, *a: p / "t0_receipts.ndjson")
    with pytest.raises(OSError):
        read(tmp_path, monkeypatch)


@pytest.mark.parametrize("status", ["failed", "blocked", "bananas", "", None])
def test_a_non_success_task_complete_gives_no_pass(tmp_path, monkeypatch, status):
    assert gates(tmp_path, monkeypatch, lane(status, "task_complete")).get(DID) != "success"


def test_another_project_does_not_speak_for_this_one(tmp_path, monkeypatch):
    lines = (end("completed"), end("failed", project="other"))
    assert metadata(tmp_path, monkeypatch, *lines) == {DID: "success"}
    assert experiments(tmp_path, monkeypatch, *lines) == {}


class Watch:
    """One watcher on a tmp ledger; ``poll`` appends lines and returns the wakes so far."""

    def __init__(self, kind, tmp_path, monkeypatch):
        self.path = tmp_path / "t0_receipts.ndjson"
        self.wakes: list = []
        if kind == "trigger":
            monkeypatch.setattr(headless_trigger, "_refresh_t0_state", lambda _dir: True)
            monkeypatch.setattr(headless_trigger, "trigger_headless_t0",
                                lambda **kw: self.wakes.append(kw["context"]))
            self.watcher = headless_trigger.ReceiptWatcher(tmp_path, headless_trigger.TriggerState(), True)
            self.bus = None
        else:
            self.bus = queue.Queue()
            self.watcher = headless_orchestrator._OrchestratedReceiptWatcher(
                tmp_path, threading.Event(), self.bus, True)
            self.watcher._refresh_t0_state = lambda _dir: True

    def poll(self, *lines):
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(line) + "\n" for line in lines))
        self.watcher._check_new_lines()
        while self.bus is not None and not self.bus.empty():
            self.wakes.append(self.bus.get().context)
        return len(self.wakes)


@pytest.fixture(params=["trigger", "orchestrator"])
def watch(request, tmp_path, monkeypatch):
    return Watch(request.param, tmp_path, monkeypatch)


@pytest.mark.parametrize("end_state,status", [("completed", "success"), ("failed", "failure")])
def test_only_an_end_line_wakes_once(watch, end_state, status):
    assert watch.poll(start()) == 0
    assert watch.poll(end(end_state)) == 1
    assert watch.wakes[0]["receipt_status"] == status


@pytest.mark.parametrize("order", [(lane("done"), end("completed")), (end("completed"), lane("done"))])
def test_both_kinds_wake_once_across_polls(watch, order):
    watch.poll(start(), order[0])
    assert watch.poll(order[1]) == 1


def test_a_second_attempt_wakes_again(watch):
    watch.poll(start(1), lane("failed"))
    watch.poll(end("failed", 1))
    assert watch.poll(start(2), lane("done")) == 2
    assert watch.poll(end("completed", 2)) == 2


def test_a_late_rejection_of_a_woken_success_wakes_again(watch):
    watch.poll(lane("done", "task_complete"))
    assert watch.poll(lane("failed", phantom_rejected=True)) == 2
    assert watch.poll(end("failed")) == 2


def test_report_and_governed_lines_do_not_wake(watch):
    assert watch.poll(REPORT, GOVERNED) == 0


def test_an_unreadable_ledger_is_logged_as_an_error(watch, caplog):
    watch.path.mkdir()
    watch.watcher._file_pos = -1 if watch.bus is None else 0
    stop = watch.watcher.trigger_state.shutdown_event if watch.bus is None else watch.watcher._shutdown
    stop.wait = lambda timeout=None: stop.set()
    watch.watcher._poll_loop()
    assert any(r.levelname == "ERROR" and "cannot read" in r.getMessage() for r in caplog.records)
