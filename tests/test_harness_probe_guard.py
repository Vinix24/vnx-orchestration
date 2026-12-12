"""P3c: the seat probe's request cap, wall-clock kill, orphan guard and settlement. No ``claude``."""
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts" / "probes"), str(ROOT / "scripts" / "lib"), str(ROOT / "tests")]
import cost_ledger
import harness_probe_guard as guard
import harness_sandbox_probe as probe
import paid_lane_budget as plb
from test_harness_probe_budget import _open_gate, state_dir  # noqa: F401 (fixture)

STEPS = [object()]  # request cap 3
USAGE = {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 0}
RESULT = {"type": "result", "subtype": "success", "is_error": False, "usage": USAGE}
HANG = "import subprocess,time; subprocess.Popen(['/bin/sleep','60']); {}time.sleep(60)"


def printing(*records):
    return "".join(f"print({json.dumps(r)!r}, flush=True);" for r in records)


def says(message_id):
    return {"type": "assistant", "message": {"id": message_id, "content": []}}


def spawn(code):
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})


def first_line(child):
    line = child.stdout.readline()
    if not line.endswith(b"\n"):
        pytest.fail(f"child gave no line, exit {child.wait(timeout=30)}: {child.stderr.read().decode(errors='replace')}")
    return line


def gone(pgid):
    for _ in range(200):
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:  # macOS: only zombies are left
            pass
        time.sleep(0.05)
    return False


def open_gate(monkeypatch, state):
    _open_gate(state)
    monkeypatch.setenv(plb.ENV_DAILY_BUDGET, "100")
    monkeypatch.setenv("VNX_HARNESS_PROBE_CAP_USD", "10")  # room for R=3 records that carry no usage


def run_seam(state, code):
    plan = NS(state_dir=state, project_id="vnx-dev", layout=NS(run_id="seat-1"), steps=STEPS)
    calls = []

    def launch(bound):
        calls.append((bound, plb.spent_today_usd(state), spawn(code)))
        return calls[-1][2]

    out = probe.budget_seam(plan, launch)
    [(bound, reserved, child)] = calls
    assert reserved == bound > 0 and gone(child.pid)
    return out, bound


@pytest.mark.parametrize("limit,records,reason", [
    (30, [says("a"), says("a"), says("b"), says("c")], "request_cap"),
    (30, ["noise", says(None), says(None)], "request_cap"), (1, [says("a")], "wall_clock")])
def test_the_cap_and_the_clock_kill_the_whole_group(limit, records, reason):
    child = spawn(HANG.format(printing(*records)))
    run = guard.supervise(child, 3, limit)
    assert run.stopped == reason and gone(child.pid)


def used(message_id, count=None):  # an input count of 100_000 costs $0.132
    record = says(message_id)
    if count is not None:
        record["message"]["usage"] = {**dict.fromkeys(USAGE, 0), "input_tokens": count}
    return record


def spend(records, cap_usd, request_usd=0.5, priced_as=("deepseek-harness", "deepseek-v4-pro")):
    """Supervise a child that prints ``records`` and then hangs: ``stopped``."""
    child = spawn(HANG.format(printing(*records)))
    run = guard.supervise(child, 9, 2, cap_usd=cap_usd, request_usd=request_usd, priced_as=priced_as)
    assert gone(child.pid)
    return run.stopped


@pytest.mark.parametrize("records,stopped", [
    ([used("a", 100_000), used("b", 100_000)], "wall_clock"),  # 0.264 + 0.5 stays under 0.8
    ([used("a", 100_000), used("b", 100_000), used("c", 100_000)], "spend_cap"),
    ([used("a", 100_000)] * 5, "wall_clock"),  # one id is counted once
    ([used("a", 1), used("a", 300_000), used("a", 1)], "spend_cap"),  # at its highest usage
    ([used("a")], "spend_cap"),  # no usage: one full request's bound, 0.5 + 0.5
    ([used("a", 0)], "spend_cap"), ([used("a", -1)], "spend_cap"), ([used("a", "1")], "spend_cap"),
    (["noise"], "spend_cap")])
def test_the_spend_on_the_stream_stops_the_run_before_the_next_request(records, stopped):
    assert spend(records, 0.8) == stopped


@pytest.mark.parametrize("cap_usd,request_usd,priced_as", [
    (math.nan, 0.5, ("deepseek-harness", "deepseek-v4-pro")),
    (0.8, math.nan, ("deepseek-harness", "deepseek-v4-pro")),
    (0.8, 0.5, None), (0.8, 0.5, ("deepseek-harness", "deepseek-v9"))])
def test_a_spend_that_cannot_be_judged_stops_the_run(cap_usd, request_usd, priced_as):
    assert spend([used("a", 1)], cap_usd, request_usd, priced_as) == "spend_cap"


def test_the_seam_holds_the_run_to_the_reserved_cap(state_dir, monkeypatch):  # noqa: F811
    open_gate(monkeypatch, state_dir)
    monkeypatch.setenv("VNX_HARNESS_PROBE_CAP_USD", "2")  # one request's bound is about $1.35
    (out, _, cost), bound = run_seam(state_dir, HANG.format(printing(used("a", 600_000))))
    assert "probe_stopped: spend_cap" in out and cost is None
    assert bound == pytest.approx(2.0 + REQUEST_USD) and plb.spent_today_usd(state_dir) == bound


REQUEST_USD = (1_000_000 * 1.32 + 8192 * 3.96) / 1e6  # one request's bound


@pytest.mark.parametrize("ids", [("a", "b"), ("a", "b", "c")])
def test_requests_already_running_at_the_kill_are_never_booked_short(state_dir, monkeypatch, ids):  # noqa: F811
    open_gate(monkeypatch, state_dir)
    monkeypatch.setenv("VNX_HARNESS_PROBE_CAP_USD", "2")
    monkeypatch.setattr(guard, "request_cap", lambda steps: 9)  # the spend, not the request cap, stops it
    burst = "".join(json.dumps(used(i, 1_000_000)) + "\n" for i in ids)  # one write
    (out, _, cost), bound = run_seam(state_dir, HANG.format(f"import sys; sys.stdout.write({burst!r}); sys.stdout.flush();"))
    seen = len(ids) * 1.32
    assert "probe_stopped: spend_cap" in out and cost is None
    assert plb.spent_today_usd(state_dir) == pytest.approx(max(bound, seen))
    assert (seen > bound) == (len(ids) == 3)


def test_a_ceiling_below_cap_plus_one_request_refuses_before_the_spawn(state_dir, monkeypatch):  # noqa: F811
    open_gate(monkeypatch, state_dir)
    monkeypatch.setenv("VNX_HARNESS_PROBE_CAP_USD", "2")
    monkeypatch.setenv(plb.ENV_DAILY_BUDGET, "3")
    plan = NS(state_dir=state_dir, project_id="vnx-dev", layout=NS(run_id="seat-1"), steps=STEPS)
    with pytest.raises(cost_ledger.BudgetRefused, match="^budget_exceeded"):
        probe.budget_seam(plan, lambda bound: pytest.fail("launched"))


def test_both_pipes_drain_and_a_failed_exit_is_named():
    child = spawn("import sys; sys.stderr.write('e'*300000); sys.stdout.write('o'*300000); sys.exit(7)")
    run = guard.supervise(child, 3, 30)
    assert (len(run.stdout), len(run.stderr), run.stopped) == (300000, 300000, "exit:7")


def test_the_watchdog_kills_the_group_when_the_driver_is_killed():
    driver = spawn("import sys,time,subprocess; sys.path.insert(0,{!r}); import harness_probe_guard as g\n"
                   "c=subprocess.Popen(['/bin/sleep','60'],start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); d=g.arm(c.pid,60)\n"
                   "print(c.pid,flush=True); time.sleep(60)".format(str(ROOT / "scripts" / "probes")))
    pgid = int(first_line(driver))
    driver.kill()
    driver.wait(timeout=30)
    assert gone(pgid)


def test_a_silent_child_is_named_by_exit_code_and_stderr():
    with pytest.raises(pytest.fail.Exception, match="(?s)exit 1.*boom"):
        first_line(spawn("raise SystemExit('boom')"))


def test_the_watchdog_has_its_own_clock_and_must_report_armed(monkeypatch):
    child = spawn("import time; time.sleep(60)")
    dog = guard.arm(child.pid, 0.5)
    assert child.wait(timeout=30) < 0
    guard.disarm(dog)
    monkeypatch.setattr(guard, "WATCHDOG", "pass")
    with pytest.raises(OSError, match="watchdog_unarmed"):
        guard.arm(child.pid, 1)


def test_a_complete_run_settles_to_the_measured_cost(state_dir, monkeypatch):  # noqa: F811
    open_gate(monkeypatch, state_dir)
    (out, _, cost), bound = run_seam(state_dir, printing(says("a"), RESULT))
    assert cost == pytest.approx((1500 * 1.32 + 100 * 3.96) / 1e6)
    assert plb.spent_today_usd(state_dir) == pytest.approx(cost) and "probe_stopped" not in out


@pytest.mark.parametrize("code,limit", [
    (printing(says("a")), 30), (printing(RESULT) + "raise SystemExit(1)", 30),
    (HANG.format(printing(RESULT)), 1),
    (HANG.format(printing(says("a"), says("b"), says("c"))), 30)])
def test_no_measurement_keeps_the_bound(state_dir, monkeypatch, code, limit):  # noqa: F811
    open_gate(monkeypatch, state_dir)
    monkeypatch.setattr(probe.proof, "PROBE_TIMEOUT_S", limit)
    (_, _, cost), bound = run_seam(state_dir, code)
    assert cost is None and plb.spent_today_usd(state_dir) == bound


@pytest.mark.parametrize("bad", [None, math.nan, math.inf, -0.1, 0.0, True, "0.1"])
def test_an_unusable_cost_keeps_the_bound(state_dir, monkeypatch, bad):  # noqa: F811
    open_gate(monkeypatch, state_dir)
    monkeypatch.setattr(guard, "measured_cost", lambda *a: bad)
    (_, _, cost), bound = run_seam(state_dir, "pass")
    assert cost is None and plb.spent_today_usd(state_dir) == bound


@pytest.mark.parametrize("change", [
    {"usage": None}, {"usage": {}}, {"usage": {**USAGE, "output_tokens": None}},
    {"usage": {**USAGE, "input_tokens": -1}}, {"usage": {**USAGE, "input_tokens": "1"}},
    {"usage": dict.fromkeys(USAGE, 0)}, {"subtype": "error_max_turns"}, {"is_error": None}, {"type": "other"}])
def test_a_malformed_result_record_is_no_measurement(change):
    line = json.dumps({**RESULT, **change})
    assert guard.measured_cost(line, "deepseek-harness", "deepseek-v4-pro") is None


@pytest.mark.parametrize("override,reason", [(None, "budget_gate_closed"), ("1", "budget_override"),
                                             ("price", "budget_bound_unknown")])
def test_a_refused_reservation_launches_nothing(state_dir, monkeypatch, override, reason):  # noqa: F811
    if override:
        _open_gate(state_dir)
    if override == "1":
        monkeypatch.setenv(plb.ENV_OVERRIDE, "1")
    if override == "price":
        monkeypatch.setattr(probe.deepseek, "DEFAULT_DEEPSEEK_HARNESS_MODEL", "deepseek-v9")
    plan = NS(state_dir=state_dir, project_id="vnx-dev", layout=NS(run_id="seat-1"), steps=STEPS)
    with pytest.raises(cost_ledger.BudgetRefused, match=reason):
        probe.budget_seam(plan, lambda bound: pytest.fail("launched"))
    assert plb.spent_today_usd(state_dir) == 0.0
