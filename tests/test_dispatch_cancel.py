"""BS-3 part 1 (ADR-112): the claude lane stops on a cancel request and books it as cancelled."""
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
import test_k5b_governed_end_state as k5b  # puts scripts/lib on the path
import test_oi1634_escalation_track_id as escalation
from test_k5b_governed_end_state import _hermetic_append, _isolated_store  # noqa: F401
import dispatch_cancel as dc
import plan_gate_panel
import subprocess_adapter as sa
from provider_spawns import claude_spawn

SILENT = "import subprocess, time; subprocess.Popen(['sleep', '60']); time.sleep(60)"
CHATTY = "import time\nwhile True: print('{\"type\": \"x\"}', flush=True); time.sleep(0.02)"
DONE = "print('{\"type\": \"x\"}')"
HELD = DONE + "; import subprocess; subprocess.Popen(['sleep', '60'])"  # exits 0, its child keeps stdout
REQUEST = {"reason": "auth timeout in the wrong branch", "actor": "t0"}
HELD_GROUPS = []  # their child outlives the builder, so the fixture stops it, also after a failed assertion


@pytest.fixture(autouse=True)
def _short_interval(monkeypatch):
    monkeypatch.setattr(sa, "CANCEL_POLL_SECONDS", 0.1)
    for name in ("VNX_CHUNK_TIMEOUT", "VNX_TOTAL_DEADLINE"): monkeypatch.delenv(name, raising=False)
    yield
    while HELD_GROUPS: os.killpg(HELD_GROUPS.pop(), signal.SIGKILL)


def _spawn(adapter, script, terminal="T1"):
    adapter._event_store_loaded = True  # and no store: nothing is written outside tmp_path
    adapter._processes[terminal] = child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, start_new_session=True)
    if script == HELD: HELD_GROUPS.append(child.pid)
    return child


def _read(script, ask, chunk=30.0, deadline=30.0):
    child = _spawn(adapter := sa.SubprocessAdapter(), script)
    if script in (DONE, HELD): child.wait()
    list(adapter.read_events_with_timeout("T1", chunk, deadline, cancel_request=ask))
    return adapter, child


def _lane(tmp_path, monkeypatch, spawn, **handover):
    data, state = k5b._stores(tmp_path)
    begun = k5b.dispatch_start.replace(k5b._begin(tmp_path, data, state, "bs3"), **handover)
    k5b._write_report(data, "bs3", valid=True)
    monkeypatch.setattr(k5b, "_fake_spawn", lambda *_a: spawn)
    return k5b._run_lane("headless", tmp_path, state, data, "bs3", begun, worker_status="success", phantom_diff=k5b._REAL_DIFF)


class TestDispatchCancel:
    @pytest.mark.parametrize("script,answers", [(SILENT, [None, REQUEST]), (CHATTY, [None, REQUEST]), (DONE, [REQUEST]), (HELD, [REQUEST] * 99)])
    def test_a_request_stops_the_group_of_a_running_builder_only(self, script, answers):
        adapter, child = _read(script, iter(answers).__next__)
        assert (adapter.cancelled, adapter._returncode_cache["T1"] == 0, adapter.was_timed_out("T1")) == (({"T1": REQUEST}, False, False) if script in (SILENT, CHATTY) else ({}, True, False))
        if script != HELD:
            with pytest.raises((ProcessLookupError, PermissionError)):  # macOS: EPERM while the group is a zombie
                for _ in range(200):
                    time.sleep(os.killpg(child.pid, 0) or 0.01)

    @pytest.mark.parametrize("ask,warnings", [(lambda: None, 0), (iter(()).__next__, 1)])  # the second one raises
    @pytest.mark.parametrize("script,chunk,deadline,exceeded", [(SILENT, 0.6, 1.0, None), (SILENT, 5.0, 0.5, 0.5), (CHATTY, 5.0, 0.5, 0.5)])
    def test_the_two_clocks_keep_their_moment(self, ask, warnings, script, chunk, deadline, exceeded, caplog):
        started = time.monotonic()
        adapter, _ = _read(script, ask, chunk, deadline)
        assert adapter.was_timed_out("T1") and not adapter.cancelled and time.monotonic() - started >= min(chunk, deadline)
        assert (adapter.deadline_exceeded_seconds("T1"), caplog.text.count("cancel request ignored")) == (exceeded, warnings)

    def test_the_first_request_and_the_first_close_stand(self, tmp_path):
        key = (tmp_path, "p", "d", 1)
        with ThreadPoolExecutor(2) as pool:
            won = list(pool.map(lambda who: dc.write_request(*key, reason=f"by {who}", actor=who), "ab"))
        assert sorted(won) == [False, True] and dc.error_text(dc.read_request(*key)).endswith(" by {0}: by {0}".format("ab"[won[1]]))
        assert [dc.close_request(*key, outcome=o) for o in (dc.HONOURED, dc.CAME_TOO_LATE)] == [True, False]

    @pytest.mark.parametrize("project,dispatch,reason,error", [
        *[("p", "d", bad, dc.CancelRequestError) for bad in ("", " ", None, "x" * 501, "ghp_" + "a" * 24)],
        *[(project, dispatch, "r", k5b.dispatch_start.AppendReceiptError) for project, dispatch in (("p", ".."), ("p", "a/b"), ("/p", "d"))]])
    def test_a_refused_request_writes_nothing_and_hides_the_reason(self, tmp_path, project, dispatch, reason, error):
        with pytest.raises(error) as refused:
            dc.write_request(tmp_path, project, dispatch, 1, reason=reason, actor="t0")
        assert not (tmp_path / "dispatch_end").exists() and "aaaa" not in str(refused.value)

    @pytest.mark.parametrize("other,cut", [(("q", "d", 1), None), (("p", "d1", 1), None), (("p", "d", 2), None), (("p", "x", 1), 9)])
    def test_only_the_request_of_this_attempt_is_read(self, tmp_path, other, cut):
        dc.write_request(tmp_path, *other, **REQUEST)
        assert dc.read_request(tmp_path, "p", "d", 1) is None
        (path := dc.request_path(tmp_path, "p", "d", 1)).parent.mkdir(exist_ok=True)
        path.write_bytes(dc.request_path(tmp_path, *other).read_bytes()[:cut])
        with pytest.raises(dc.CancelRequestError):
            dc.read_request(tmp_path, "p", "d", 1)

    @pytest.mark.parametrize("script", [SILENT, DONE, HELD])
    def test_the_lane_books_a_cancel_and_leaves_an_ended_run_alone(self, tmp_path, monkeypatch, script):
        key, real = (tmp_path / "vnx-data" / "state", k5b.PROJECT, "bs3", 1), claude_spawn.spawn_claude
        def deliver(adapter, terminal, dispatch_id, **_kw):
            child = _spawn(adapter, script, terminal)
            if script == HELD: child.wait(), dc.write_request(*key, **REQUEST)  # asked for during the read
            return sa.DeliveryResult(True, terminal, dispatch_id, None, "subprocess")
        def spawn(**kw):  # the request comes before the run, or right after it ended by itself
            if script == SILENT: dc.write_request(*key, **REQUEST)
            return [real(**kw), dc.write_request(*key, **REQUEST)][0]
        monkeypatch.setattr(sa.SubprocessAdapter, "deliver", deliver)
        result = _lane(tmp_path, monkeypatch, spawn)
        (end,), (governed,) = k5b._finished(key[0], "bs3"), [line for line in k5b._ledger_lines(key[0]) if line["event_type"] == "dispatch_governed"]
        assert (result.status, end["end_state"], end.get("reason"), governed.get("failure_class"), governed.get("failure_reason")) == (
            ("failure", "failed", "cancelled", "cancelled", dc.error_text(REQUEST)) if script == SILENT else
            ("success", "completed", None, None, None))
        assert [o for o in (dc.HONOURED, dc.CAME_TOO_LATE) if o in dc.request_path(*key).with_suffix(".cancel-closed").read_text()] == ["honoured" if script == SILENT else "came_too_late"]

    def test_a_cancelled_run_stages_no_followup(self, tmp_path, monkeypatch):
        monkeypatch.setattr(escalation.dispatch_cli, "_maybe_stage_escalation", lambda plan, result, _real=escalation.dispatch_cli._maybe_stage_escalation, **kw:
                            _real(plan, k5b._AdapterResult(1, "", "failure", error=dc.error_text(REQUEST)), **kw))
        with pytest.raises(AssertionError, match="found 0"):  # the helper finds one bundle for its own 500 error
            escalation._run_maybe_stage_escalation(tmp_path, monkeypatch, track_id=None)

    def test_a_legacy_hand_over_and_the_plan_gate_seat_pass_no_callable(self, tmp_path, monkeypatch):
        spawn = Mock(side_effect=BrokenPipeError)
        _lane(tmp_path, monkeypatch, spawn, lifecycle_mode="legacy")
        monkeypatch.setattr(claude_spawn, "spawn_claude", spawn)
        plan_gate_panel._run_claude_headless_seat(dispatch_id="seat", model="opus", instruction="x", scratch=tmp_path, role="plan-reviewer", base=tmp_path / "seat", timeout_seconds=60)
        assert ["cancel_request" in call.kwargs for call in spawn.call_args_list] == [False, False]
