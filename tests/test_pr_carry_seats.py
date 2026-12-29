"""Steps 2 and 3 of pr-carry (ADR-128): the chain waits for the verdicts and reads their warnings.

J1 to J9 are the promises of ADR-128. A test that waits runs the chain in this process on a clock that only a
sleep moves, so it depends on no load; the others run the real command. No reviewer is started."""
from __future__ import annotations

import importlib.util
import json
import types

import pytest

from test_pr_carry import DISPATCH, HEAD, INVENTED, OTHER_HEAD, PROJECT, ended, in_process, world  # noqa: F401

STACK, TWO = "VNX_OVERRIDE_DEFAULT_REVIEW_STACK", "codex_gate,deepseek_gate"
WARNING = {"severity": "warning", "message": f"leaks {INVENTED}"}


@pytest.fixture
def chain(world, monkeypatch):
    """The whole chain in this process; ``at`` says what happens just before look number n at the records."""
    pr_carry = in_process(world, monkeypatch)
    assert importlib.util.find_spec("pr_carry_seats"), "the chain has no review step"
    import pr_carry_seats as seats

    made = types.SimpleNamespace(world=world, pr_carry=pr_carry, seats=seats, looks=0, clock=0.0)

    def sleep(seconds):
        made.clock += seconds

    def carry(at=None, limit=600.0):
        look = seats._records_seen

        def looked(ctx):
            made.looks += 1
            (at or {}).get(made.looks, lambda: None)()
            return look(ctx)

        monkeypatch.setattr(seats, "time", types.SimpleNamespace(monotonic=lambda: made.clock, sleep=sleep))
        monkeypatch.setattr(seats, "_records_seen", looked)
        pr_carry.chain_main(world.root, world.state, PROJECT, 5, DISPATCH, HEAD, 60.0, lambda: None, limit)
        done = world.wait()
        end = json.loads(done.stdout)
        return done.returncode, end["result"], end["step"]

    made.carry = carry
    return made


def steps(world):
    return [(e["step"], e["code"]) for e in world.events()]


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
    ({"advisory_findings": [{"severity": "info", "message": "i"}]}, "ready", 0, 3),
], ids=["fail", "no-verdict", "other-head", "warning", "no-severity", "string", "no-list", "rerun", "info"])
def test_j5_what_the_record_says_decides_the_end(world, record, word, code, step):
    """J5, and J6 for ``unavailable``: a limit of one second, so only a silent seat meets it."""
    world.verdict(**record)
    exit_code, end = ended(world, "--seat-limit-minutes", "0.02")
    assert (exit_code, end["result"], end["step"]) == (code, word, step)
    assert steps(world)[:-1] == [("ci", "passed"), ("seats", "passed")][:step - 1]
    if word in ("rejected", "needs_reading"):
        assert end["findings"][0]["gate"] == "codex_gate" and end["findings"][0]["report"]
    assert end.get("reason") == record.get("reason")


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
    assert (chain.looks, head_reads(chain.world)) == (20, 4)  # before the pass, and first and last in the next step


def test_the_second_of_two_required_seats_arrives_while_the_chain_waits(chain, monkeypatch):
    """J6 with two seats: one verdict is no pass, and the chain goes on once the other is there."""
    monkeypatch.setenv(STACK, TWO)
    chain.world.verdict()
    assert chain.carry({3: lambda: chain.world.verdict("deepseek_gate")}) == (0, "ready", 3)
    assert chain.looks == 3
    assert steps(chain.world) == [("ci", "passed"), ("seats", "passed"), ("warnings", "passed")]
