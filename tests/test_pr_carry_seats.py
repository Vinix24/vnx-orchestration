"""Steps 2 and 3 of pr-carry (ADR-128): the chain waits for the verdicts and reads their warnings.

A1 to A12 are the promises of the ask (A8 is in test_gate_run_guard.py).
J1 to J9 are the promises of ADR-128. A test that waits runs the chain in this process on a clock that only a
sleep moves, so it depends on no load; the others run the real command. No reviewer is started."""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import types

import pytest

from test_pr_carry import DISPATCH, HEAD, INVENTED, OTHER_HEAD, PROJECT, REPO, ended, in_process, until, world  # noqa: F401

STACK, TWO = "VNX_OVERRIDE_DEFAULT_REVIEW_STACK", "codex_gate,deepseek_gate"
WARNING = {"severity": "warning", "message": f"leaks {INVENTED}"}


@pytest.fixture
def chain(world, monkeypatch):
    """The whole chain in this process; ``at`` says what happens just before look number n at the records."""
    pr_carry = in_process(world, monkeypatch)
    assert importlib.util.find_spec("pr_carry_seats"), "the chain has no review step"
    import pr_carry_seats as seats

    made = types.SimpleNamespace(world=world, pr_carry=pr_carry, seats=seats, looks=0, clock=0.0, slept=lambda: None)

    def sleep(seconds):
        made.clock += seconds
        made.slept()

    def carry(at=None, limit=600.0, ask=False):
        assert hasattr(seats, "MANAGER"), "the chain asks nobody"
        look = seats._records_seen

        def looked(ctx):
            made.looks += 1
            (at or {}).get(made.looks, lambda: None)()
            return look(ctx)

        monkeypatch.setattr(seats, "time", types.SimpleNamespace(monotonic=lambda: made.clock, sleep=sleep, time=lambda: 1.0))
        monkeypatch.setattr(seats, "_records_seen", looked)
        pr_carry.chain_main(world.root, world.state, PROJECT, 5, DISPATCH, HEAD, 60.0, lambda: None, limit,
                            world.manager, not ask)
        done = world.wait()
        end = json.loads(done.stdout)
        return done.returncode, end["result"], min(end["step"], 3)  # step 4 has its own tests

    made.carry = carry
    return made


def steps(world):
    return [(e["step"], e["code"]) for e in world.events() if e["step"] != "merge"]


def head_reads(world):  # by the review steps; every other call of ``gh`` asks for other fields
    return sum("baseRefName" in line for line in (world.tmp / "calls").read_text().splitlines())


def test_j1_a_verdict_that_is_gone_before_the_last_look_is_not_ready(chain, monkeypatch):
    """J1"""
    chain.world.verdict()
    record = chain.pr_carry.record_step

    def then_the_result_goes(ctx, step, code, **more):
        written = record(ctx, step, code, **more)
        if step == "seats":
            (chain.world.state / "review_gates" / "results" / "pr-5-codex_gate.json").unlink()
        return written

    monkeypatch.setattr(chain.pr_carry, "record_step", then_the_result_goes)
    assert chain.carry() == (3, "seat_unavailable", 3)
    assert steps(chain.world) == [("ci", "passed"), ("seats", "passed"), ("warnings", "seat_unavailable")]


def test_j2_a_state_file_from_before_the_review_step_is_read_and_a_start_goes_on(world):
    """J2"""
    world.file().parent.mkdir()
    world.file().write_text(json.dumps({
        "schema": "pr_carry/1", "project_id": PROJECT, "pr": 5, "dispatch_id": DISPATCH, "head": HEAD, "step": 1,
        "done": 1, "pid": 1, "started_at": None, "progress_at": 1.0,
        "end": {"code": "ready_for_review", "run_id": None}}))
    waited = world.wait()
    assert waited.returncode == 3 and json.loads(waited.stdout)["result"] == "ready_for_review"
    world.verdict()
    code, end = ended(world)
    assert (code, end["result"]) == (0, "ready")
    assert end["merge"] == f"python3 scripts/pr_merge.py --pr 5 --dispatch-id {DISPATCH}"
    assert steps(world) == [("seats", "passed"), ("warnings", "passed")]  # CI is not run again


def test_j3_a_pass_on_another_head_never_fills_the_seat(chain):
    """J3"""
    chain.world.verdict(commit_sha=OTHER_HEAD)
    assert chain.carry() == (7, "timed_out", 2)
    assert steps(chain.world) == [("ci", "passed"), ("seats", "timed_out")]


@pytest.mark.parametrize("change,verdict,word,code", [
    ({"head": OTHER_HEAD}, False, "head_moved", 3), ({"state": "MERGED"}, False, "pr_closed", 3),
    ({"state": "?"}, False, "head_unknown", 7), ({"fail_on": "pr view", "error": "down"}, False, "head_unknown", 7),
    ({"head": OTHER_HEAD}, True, "head_moved", 3),
    ({"branch": None}, True, "head_unknown", 7), ({"branch": "dispatch/dlv-carry-10"}, True, "head_unknown", 7)])
def test_j4_the_head_is_read_again_while_the_chain_waits_and_before_a_pass(chain, change, verdict, word, code):
    """J4: with ``verdict`` the PASS arrives with the change, before the next read of the head is due."""
    def happens():
        if verdict:
            chain.world.verdict()
        chain.world.set(**change)

    assert chain.carry({2: happens}) == (code, word, 2)
    assert chain.looks == (2 if verdict else 6)  # 30 seconds hold six looks of 5 seconds
    assert steps(chain.world) == [("ci", "passed"), ("seats", word)]


def test_j4_the_head_is_read_once_more_right_before_ready(chain, monkeypatch):
    """J4"""
    chain.world.verdict()
    read = chain.seats.findings_on_head

    def then_the_head_moves(*args):
        chain.world.set(head=OTHER_HEAD)
        return read(*args)

    monkeypatch.setattr(chain.seats, "findings_on_head", then_the_head_moves)
    assert chain.carry() == (3, "head_moved", 3)
    assert steps(chain.world)[1:] == [("seats", "passed"), ("warnings", "head_moved")]


@pytest.mark.parametrize("record,word,code,step", [
    ({"status": "fail", "blocking_findings": [{"severity": "blocking", "message": "no"}]}, "rejected", 3, 2),
    ({"status": "unavailable", "reason": "lane_exhausted"}, "seat_unavailable", 3, 2),
    ({"commit_sha": OTHER_HEAD}, "timed_out", 7, 2),
    ({"advisory_findings": [WARNING]}, "needs_reading", 3, 3),
    ({"advisory_findings": [{"message": "no severity"}]}, "needs_reading", 3, 3),
    ({"advisory_findings": ["a string"]}, "needs_reading", 3, 3),
    ({"advisory_findings": None}, "needs_reading", 3, 3),
    ({"required_reruns": ["codex_gate"]}, "needs_reading", 3, 3),
    ({"advisory_findings": [{"severity": "info", "message": "i"}]}, "ready", 0, 4),
], ids=["fail", "no-verdict", "other-head", "warning", "no-severity", "string", "no-list", "rerun", "info"])
def test_j5_what_the_record_says_decides_the_end(world, record, word, code, step):
    """J5, and J6 for ``unavailable``: a limit of one second, so only a silent seat meets it."""
    world.verdict(**record)
    exit_code, end = ended(world, "--seat-limit-minutes", "0.02", "--wait-only")
    assert (exit_code, end["result"], end["step"]) == (code, word, step)
    assert steps(world)[:-1] == [("ci", "passed"), ("seats", "passed")][:step - 1]
    if word in ("rejected", "needs_reading"):
        assert end["findings"][0]["gate"] == "codex_gate" and end["findings"][0]["report"]
    assert end.get("reason") == ("merge_off" if word == "ready" else record.get("reason"))


def test_j5_a_contract_record_that_cannot_be_read_beside_a_pass_needs_reading(world):
    """J5: the reader of the merge door skips a corrupt file, so the chain has to name it."""
    world.verdict()
    (world.state / "review_gates" / "results" / "5-codex_gate-contract.json").write_text("{half")
    code, end = ended(world)
    assert (code, end["result"], end["findings"][0]["kind"]) == (3, "needs_reading", "unreadable")


@pytest.mark.parametrize("status", ["running", None])
def test_j6_a_silent_seat_is_waited_for_until_the_limit(chain, status):
    """J6: 100 seconds hold 21 looks (every 5) and 4 reads of the head (at 0, 30, 60 and 90), as ADR-128 decides."""
    if status:
        chain.world.verdict(status=status)
    seen = []
    note = lambda: seen.append(json.loads(chain.world.file().read_text())["progress_at"])  # noqa: E731
    assert chain.carry({2: note, 12: note}, limit=100.0) == (7, "timed_out", 2)
    assert seen[0] < seen[1]
    assert chain.world.asked() == []  # A11: the chain of ``--wait-only`` asks nobody; the last line shows no claim
    assert (chain.looks, head_reads(chain.world)) == (21, 4)
    assert steps(chain.world) == [("ci", "passed"), ("seats", "timed_out")]


def test_j7_a_stack_that_cannot_be_read_is_seats_unknown(world):
    """J7"""
    world.env[STACK] = "no_such_gate"
    code, end = ended(world)
    assert (code, end["result"], end["step"]) == (7, "seats_unknown", 2)
    assert steps(world) == [("ci", "passed"), ("seats", "seats_unknown")]


def test_j8_the_text_of_a_finding_stays_out_of_the_state_and_the_ledger(world):
    """J8"""
    world.verdict(advisory_findings=[WARNING])
    code, end = ended(world)
    said = json.dumps(end) + world.run("status", "5").stdout
    assert code == 3 and end["result"] == "needs_reading" and "leaks <secret>" in said and INVENTED not in said
    assert json.loads(world.file().read_text())["detail"] == {"gates": ["codex_gate"], "counts": {"advisory": 1}}
    assert world.events()[-1]["counts"] == {"advisory": 1}
    kept = world.file().read_text() + (world.state / "t0_receipts.ndjson").read_text()
    assert "leaks" not in kept and INVENTED not in kept + world.file("log").read_text()


def test_j9_waiting_does_not_load_github(chain, monkeypatch):
    """J9: twenty looks, one read of the head and one fetch until the verdict is there."""
    import review_risk_class
    fetches, before = [], []
    monkeypatch.setattr(review_risk_class, "fetch_merge_refs", lambda *a, **k: fetches.append(1) or "off")
    for name, seconds in (("FILES_EVERY_S", 0.05), ("HEAD_EVERY_S", 60.0)):
        monkeypatch.setattr(chain.seats, name, seconds)

    def arrives():
        before.extend((head_reads(chain.world), len(fetches)))
        chain.world.verdict()

    assert chain.carry({20: arrives}) == (0, "ready", 3)
    assert before == [1, 1]
    assert (chain.looks, head_reads(chain.world)) == (20, 5)  # before the pass, first and last in step 3, and in step 4


def test_the_second_of_two_required_seats_arrives_while_the_chain_waits(chain, monkeypatch):
    """J6 with two seats: one verdict is no pass, and the chain goes on once the other is there."""
    monkeypatch.setenv(STACK, TWO)
    chain.world.verdict()
    assert chain.carry({3: lambda: chain.world.verdict("deepseek_gate")}) == (0, "ready", 3)
    assert chain.looks == 3
    assert steps(chain.world) == [("ci", "passed"), ("seats", "passed"), ("warnings", "passed")]


def state_of(world, pr=5):
    return json.loads(world.file().with_name(f"{pr}.json").read_text())


def waits(world, pr=5):
    """The chain is in the seat step and makes progress there: it waits."""
    until(lambda: state_of(world, pr)["step"] == 2)
    seen = state_of(world, pr)["progress_at"]
    until(lambda: state_of(world, pr)["progress_at"] > seen)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a1_one_review_at_a_time_also_when_the_chain_that_asked_dies(world):
    """A1"""
    world.review(hold=str(world.tmp / "go"))
    assert world.start().returncode == 0
    until(lambda: world.asked("run"))
    os.kill(state_of(world)["pid"], signal.SIGKILL)
    assert world.start("--seat-limit-minutes", "1", pr="6").returncode == 0  # no test leaves it for long
    waits(world, 6)
    assert len(world.asked()) == 1 and state_of(world, 6)["ask"] is None
    (world.tmp / "go").write_text("")
    until(lambda: [row[1] for row in world.asked()] == ["5", "6"])


def test_a2_without_a_confirmed_line_nothing_starts(chain, monkeypatch):
    """A2"""
    record = chain.pr_carry.record_step
    monkeypatch.setattr(chain.pr_carry, "record_step", lambda ctx, step, code, **more: (
        code != "asking" and record(ctx, step, code, **more)))
    assert chain.carry(ask=True) == (3, "ledger_unwritable", 2)
    assert chain.world.asked() == [] and state_of(chain.world)["ask"] is None


def named(world):
    """The seats of every call, and the seats of every claim, in order."""
    return ([row[2] for row in world.asked()],
            [",".join(e["seats"]) for e in world.events() if e["code"] == "asking"])


def test_a3_two_seats_are_asked_one_by_one_and_never_again_on_this_head(chain, monkeypatch):
    """A3: before the second start the verdicts go, so only the claims keep it from asking."""
    monkeypatch.setenv(STACK, TWO)
    assert chain.carry(ask=True) == (0, "ready", 3)
    for result in (chain.world.state / "review_gates" / "results").iterdir():
        result.unlink()
    assert chain.carry(ask=True) == (7, "review_outcome_unknown", 2)
    assert [row[1:] for row in chain.world.asked()] == [
        ["5", seat, f"dispatch/{DISPATCH}", "request-and-execute"] for seat in TWO.split(",")]
    assert named(chain.world)[1] == TWO.split(",")


@pytest.mark.parametrize("record,paths,fired,seats,end", [
    ({}, (), (), ["codex_gate"], (0, "ready", 3)),
    ({"advisory_findings": [WARNING]}, (), ("real_warning",), TWO.split(","), (3, "needs_reading", 3)),
    ({}, (("scripts/lib/login.py", "security"),), ("security_path",), TWO.split(","), (0, "ready", 3)),
], ids=["clean", "warning", "security-path"])
def test_seat_2_is_asked_only_when_a_signal_fires_after_the_verdict_of_seat_1(
        chain, monkeypatch, record, paths, fired, seats, end):
    """Until seat 1 has a verdict the signal rule requires both seats. HEAD is not in its sample of heads."""
    import review_risk_class
    risk = review_risk_class.RiskClass(
        risk_class="medium", derived="medium", reason="fixture", deciding=paths, irreversible=False, head_sha=HEAD,
        merge_base=OTHER_HEAD, base_ref="main", rule_version="fixture", files=1)
    monkeypatch.setattr(review_risk_class, "merge_head_risk_class", lambda *a, **k: risk)
    monkeypatch.setenv(STACK, TWO)
    monkeypatch.setenv("VNX_REVIEW_SEAT_RULE", "first_seat_or_every_seat_on_signal")
    chain.world.review(record=record)
    evaluate, made = chain.seats._evaluate, []
    monkeypatch.setattr(chain.seats, "_evaluate", lambda *args: made.append(evaluate(*args)) or made[-1])
    assert chain.carry(ask=True) == end
    assert named(chain.world) == (seats, seats)
    assert (made[-1].signal.signals, made[-1].signal.unknown) == (fired, ())  # not asked for want of a field


@pytest.mark.parametrize("record,word", [
    ({"status": "fail", "blocking_findings": [{"severity": "blocking", "message": "no"}]}, "rejected"),
    ({"status": "unavailable", "reason": "lane_exhausted"}, "seat_unavailable")])
def test_seat_1_without_a_pass_ends_the_chain_before_seat_2_is_asked(chain, monkeypatch, record, word):
    monkeypatch.setenv(STACK, TWO)
    chain.world.review(record=record)
    assert chain.carry(ask=True) == (3, word, 2)
    assert named(chain.world) == (["codex_gate"], ["codex_gate"])


def test_seat_2_is_not_asked_while_somebody_elses_run_for_seat_1_lives(chain, monkeypatch):
    monkeypatch.setenv(STACK, TWO)
    lock = chain.seats.gate_run_guard.acquire(chain.world.state, pr_ref=5, gate="codex_gate", head_sha=HEAD)
    before = []

    def lands():
        before.append(named(chain.world))
        chain.world.verdict()
        lock.release()

    assert chain.carry({4: lands}, ask=True) == (0, "ready", 3)
    assert (before, named(chain.world)) == ([([], [])], (["deepseek_gate"], ["deepseek_gate"]))


@pytest.mark.parametrize("record", [None, {"status": "unavailable", "reason": "lane_exhausted"}])
def test_a4_a_run_of_somebody_else_is_waited_for(chain, record):
    """A4: also next to an ``unavailable`` record, because a rerun writes its new one at the end (OI-3786)."""
    if record:
        chain.world.verdict(**record)
    lock = chain.seats.gate_run_guard.acquire(chain.world.state, pr_ref=5, gate="codex_gate", head_sha=HEAD)

    def lands():
        chain.world.verdict()
        lock.release()

    assert chain.carry({4: lands}, ask=True) == (0, "ready", 3)
    assert (chain.looks, chain.world.asked()) == (4, [])


@pytest.mark.parametrize("held,lives,word,code", [
    ("hold", True, "ready", 0), ("before", True, "ready", 0), ("hold", False, "review_outcome_unknown", 7)])
def test_a5_an_ask_that_lost_its_chain_is_waited_for_and_never_repeated(world, held, lives, word, code):
    """A5: ``before`` is a run that lives and holds no lock of a gate, as between two reviewers."""
    world.review(**{held: str(world.tmp / "go")})
    assert world.start().returncode == 0
    until(lambda: world.asked("run" if held == "hold" else "ask"))
    os.kill(state_of(world)["pid"], signal.SIGKILL)
    if not lives:
        os.kill(int(world.asked()[0][0]), signal.SIGKILL)
        until(lambda: not alive(int(world.asked()[0][0])))
    assert world.wait().returncode == 8 and world.start().returncode == 0
    if lives:
        waits(world)
        (world.tmp / "go").write_text("")
    done = world.wait()
    assert (done.returncode, json.loads(done.stdout)["result"], len(world.asked())) == (code, word, 1)


LIBPROC_PS = """import ctypes, sys
lib, pids = ctypes.CDLL("/usr/lib/libproc.dylib"), (ctypes.c_int * 8192)()
one = [int(sys.argv[sys.argv.index("-p") + 1])] if "-p" in sys.argv else []
for pid in one or pids[:lib.proc_listallpids(pids, ctypes.sizeof(pids))]:
    raw = (ctypes.c_uint32 * 34)()
    if lib.proc_pidinfo(pid, 3, ctypes.c_uint64(0), raw, 136) == 136:
        print(*([raw[30]] if one else [pid, raw[4], pid, 0.0, 0, "x"]))
    elif one:
        sys.exit(1)
"""


@pytest.fixture
def hanging(world):
    """A run that never ends by itself, next to a stranger. Whatever a failed test leaves of them ends here."""
    if sys.platform == "darwin":  # a builder sandbox refuses its setuid ``ps``; CI runs the real one
        shim = world.tmp / "bin" / "ps"
        shim.write_text(f"#!{sys.executable}\n{LIBPROC_PS}")
        shim.chmod(0o755)
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    world.review(hang=True)
    try:
        yield stranger
    finally:
        stranger.kill()
        stranger.wait()
        chains = [json.loads(path.read_text()) for path in world.file().parent.glob("*.json")]
        for pid in [state["pid"] for state in chains if not state["end"]] + [
                int(pid) for row in world.asked("below") + [row[:1] for row in world.asked()] for pid in row]:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def test_a6_a_run_over_the_limit_ends_with_everything_below_it_and_nothing_else(world, hanging):
    """A6"""
    code, end = ended(world, "--seat-limit-minutes", "0.05")
    assert (code, end["result"], end["step"]) == (7, "timed_out", 2)
    child, below = int(world.asked()[0][0]), int(world.asked("below")[0][0])
    until(lambda: not alive(child) and not alive(below))
    assert hanging.poll() is None


def test_a6_the_limit_also_holds_when_the_chain_is_dead(world, hanging):
    """A6: the run would sleep 60 seconds, so only the limit of 6 seconds ends it within these 30."""
    assert world.start("--seat-limit-minutes", "0.1").returncode == 0
    until(lambda: world.asked("below"))
    os.kill(state_of(world)["pid"], signal.SIGKILL)
    assert world.wait().returncode == 8  # it died while the run lived
    child, below = int(world.asked()[0][0]), int(world.asked("below")[0][0])
    until(lambda: not alive(child) and not alive(below))
    assert hanging.poll() is None
    world.review(hold=str(world.tmp / "go"))
    assert world.start("--seat-limit-minutes", "1", pr="6").returncode == 0
    until(lambda: [row[1] for row in world.asked()] == ["5", "6"])


def test_a5_a_dead_supervisor_is_no_answer_and_no_second_ask(world, hanging):
    """A5: its run holds the lock, so the chain waits for it, and stops at its own limit of 12 seconds."""
    assert world.start("--seat-limit-minutes", "0.2").returncode == 0
    until(lambda: world.asked("below"))
    os.kill(int(world.asked("below")[0][1]), signal.SIGKILL)
    done = world.wait()
    assert (done.returncode, json.loads(done.stdout)["result"], len(world.asked())) == (7, "timed_out", 1)
    assert alive(int(world.asked()[0][0]))


def test_a6_a_supervisor_that_hangs_is_ended_by_the_chain_and_counts_as_the_limit(chain, monkeypatch):
    """A6: stopped before it starts anything, so nothing but the bound of the chain ends it."""
    popen, hung = subprocess.Popen, []

    def stopped(command, *args, **kwargs):
        child = popen(command, *args, **kwargs)
        if "--watch" in command:
            child.send_signal(signal.SIGSTOP)
            hung.append(child)
        return child

    monkeypatch.setattr(chain.seats.subprocess, "Popen", stopped)
    monkeypatch.setattr(chain.seats, "_ENDING_S", 0.2, raising=False)
    monkeypatch.setattr(chain.seats, "_GRACE_S", 0.2)
    ctx = types.SimpleNamespace(seat_limit_s=0.2, root=chain.world.root, progress=lambda: None)
    with open(chain.world.tmp / "place", "wb") as place:
        assert chain.seats._run_child(ctx, [sys.executable, "-c", "pass"], place.fileno()) == (False, None)
    assert [child.poll() for child in hung] == [-signal.SIGKILL]


@pytest.mark.parametrize("arguments", [
    (), ("--watch", "nan", "--", "true"), ("--watch", "0", "--", "true"), ("--watch", "x", "--", "true"),
    ("--watch", "5", "--"), ("--watch", "5", "true")])
def test_a_supervisor_without_a_limit_or_a_command_starts_nothing(world, arguments):
    """The chain reads 0 and 124 as an answer of the supervisor, so a refusal is neither."""
    done = subprocess.run([sys.executable, str(REPO / "scripts" / "lib" / "pr_carry_seats.py"), *arguments],
                          env=world.env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and done.stderr


def test_a7_the_exit_code_and_the_output_of_the_run_are_no_pass(chain):
    """A7"""
    chain.world.review(out=json.dumps({"gates": [{"gate": "codex_gate", "passed": True, "status": "pass"}]}))
    assert chain.carry(ask=True) == (7, "review_outcome_unknown", 2)
    assert len(chain.world.asked()) == 1


CLAIM = {"event_type": "pr_carry_step", "project_id": PROJECT, "pr_number": 5, "commit_sha": HEAD, "step": "seats",
         "code": "asking", "seats": ["codex_gate"]}


@pytest.mark.parametrize("line,end", [
    (CLAIM, (7, "review_outcome_unknown", 2)), ({**CLAIM, "commit_sha": OTHER_HEAD}, (0, "ready", 3)),
    ({**CLAIM, "pr_number": 55}, (0, "ready", 3)), ({**CLAIM, "project_id": "carry-proj-2"}, (0, "ready", 3)),
    ({**CLAIM, "pr_number": None}, (3, "ledger_unreadable", 2)), ({**CLAIM, "seats": []}, (3, "ledger_unreadable", 2)),
    ("{half pr_carry_step", (3, "ledger_unreadable", 2)),
    ("{half pr_carry_step\t#vnx-torn-tail-closed", (0, "ready", 3)),  # never confirmed, so it started nothing
], ids=["claim", "head", "pr", "project", "no-pr", "no-seats", "broken", "torn"])
def test_a9_the_ledger_line_is_the_claim(chain, line, end):
    """A9: the state knows of no ask."""
    text = line if isinstance(line, str) else json.dumps(line)
    (chain.world.state / "t0_receipts.ndjson").write_text(text + "\n")
    assert chain.carry(ask=True) == end
    assert len(chain.world.asked()) == (1 if end[1] == "ready" else 0)


def test_a10_a_refusal_of_the_manager_is_a_stop_with_its_code_and_masked_text(world):
    """A10"""
    world.review(out=json.dumps({"gates": [{"reason": "lane_exhausted"}]}), say=f"ERROR: {INVENTED}", exit=2)
    code, end = ended(world)
    assert (code, end["result"], end["reason"]) == (7, "review_outcome_unknown", "lane_exhausted")
    kept = "".join(p.read_text() for p in world.state.rglob("*") if p.is_file())
    assert world.asked("run") == [] and "ERROR: <secret>" in world.file("log").read_text() and INVENTED not in kept


@pytest.mark.parametrize("failures,end", [(1, (0, "ready", 3)), (3, (7, "head_unknown", 2))])
def test_a12_a_failed_read_of_the_head_is_repeated_twice(chain, failures, end):
    """A12: the read at 30 seconds fails so many times."""
    chain.slept = lambda: head_reads(chain.world) > failures and chain.world.set(fail_on=None)
    breaks = lambda: chain.world.set(fail_on="pr view", error="down")  # noqa: E731
    assert chain.carry({2: breaks, 8: chain.world.verdict}) == end
    assert chain.looks == (8 if failures == 1 else 6)
