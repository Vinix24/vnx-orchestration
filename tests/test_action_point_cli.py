"""The commands of ``vnx action`` and the inbox (ADR-118 AB-7a): a write opens the missing points after its answer, ``sweep``
before it. The home, ids and texts are invented."""
import fcntl
import json
import os
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import test_action_claim_cli as claim_cli
from test_action_claim_cli import CLAIM, SCRIPT, box, env, mode, says  # noqa: F401  box is a fixture
from test_action_cli import ARGS, GOOD, INPUT, MARK, ROOT, action_cli, answered, call, home, ledger, no  # noqa: F401
from test_action_ledger import ID, NEXT, P, al
from test_action_list import made
from test_action_offer import NONE, OWN
from test_action_resolve_cli import ENDED, ask  # noqa: F401  a fixture
from test_action_result_cli import OTHER, RESULT, saw

import operator_queue as oq

NEVER, NEW = {"expires_at": None}, GOOD.replace(b"k-9", b"k-8")
HAND = ("resolve", ID, "--project", P, "--outcome", "done_by_hand", "--reason", "seen")


def old(road, **offered):
    """A road in a year that is over: the command has the real clock."""
    return made(road, **offered).replace(b"2027-", b"2020-")


def points(home, project=P):  # noqa: F811
    state = oq.read_state(project, state_dir=ledger(home, project).parent)
    assert state["status"] == "ok"
    return [(one["ref"], one["state"]) for one in state["points"].values()]


def forget(home):  # noqa: F811
    """No point is there any more, so the next write command has one to open."""
    for path in (oq.LEDGER_FILENAME, oq.LOCK_FILENAME):
        (ledger(home).parent / path).unlink(missing_ok=True)


@pytest.fixture
def older(home):  # noqa: F811
    """A proposal that waits for the operator already, before those of ``box``."""
    ledger(home).write_bytes(old("offer", **NEVER))
    return home


@pytest.fixture
def still(monkeypatch):
    clock = SimpleNamespace(now=lambda _zone: datetime(2020, 1, 1, 10, tzinfo=timezone.utc))
    for module in (action_cli, claim_cli):
        monkeypatch.setattr(module, "datetime", clock)


@pytest.mark.parametrize("name", [oq.LEDGER_FILENAME, oq.LOCK_FILENAME])
def test_a_fault_of_the_inbox_changes_no_answer_except_that_of_sweep(still, older, box, monkeypatch, capfdbinary, name):  # noqa: F811
    start = ledger(box).read_bytes()

    def three():
        ledger(box).write_bytes(start)
        for argv, stdin in ((ARGS, NEW), (CLAIM, says()), ((*RESULT, "--claim", "4"), saw())):
            monkeypatch.setattr(action_cli, "_stdin", lambda data=stdin: json.loads(data))
            yield action_cli.main(list(argv)), *capfdbinary.readouterr()
    forget(box)
    good = list(three())
    assert [(code, err) for code, _, err in good] == [(0, b"")] * 3 and points(box) == [(f"action:{ID}", "open")]
    forget(box)
    (ledger(box).parent / name).mkdir()
    bad = list(three())
    assert [one[:2] for one in bad] == [one[:2] for one in good]
    for _, _, err in bad:
        assert err.startswith(b"vnx action: the points in the inbox are not opened: ")
        assert err.count(b"\n") == 1 and err.endswith(b"\n") and b"/" not in err
    assert action_cli.main(["sweep", "--project", P]) == 1
    answer = json.loads(capfdbinary.readouterr().out)
    assert answer["code"] == "internal_error" and "/" not in answer["detail"]
    (ledger(box).parent / name).rmdir()
    assert action_cli.main(["sweep", "--project", P]) == 0
    assert json.loads(capfdbinary.readouterr().out)["points"] == [ID]


def test_a_refusal_while_sweep_opens_the_points_is_an_internal_error(older, call, monkeypatch):  # noqa: F811
    def refuse(*_, **__):
        raise action_cli.ActionRefused("clock_went_back")
    monkeypatch.setattr(action_cli.action_point, "open_missing", refuse)
    assert call("sweep", "--project", P) == (1, {"code": "internal_error", "detail": "RuntimeError"})


def test_the_answer_of_claim_is_there_while_another_process_holds_the_inbox(older, box, call):  # noqa: F811
    forget(box)
    with open(ledger(box).parent / oq.LOCK_FILENAME, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = subprocess.run([*SCRIPT, *CLAIM], input=says(), capture_output=True, env=env(box), timeout=60)
        code, answer = answered(box, done.returncode, done.stdout, done.stderr)
        assert (code, answer["claim"], points(box)) == (0, 3, [])
        assert done.stderr == b"vnx action: the points in the inbox are not opened: TimeoutError\n"
    assert call("sweep", "--project", P)[1]["points"] == [ID] and points(box) == [(f"action:{ID}", "open")]


def test_sweep_says_that_the_inbox_stayed_held(older, call, monkeypatch):  # noqa: F811
    assert (action_cli.ANSWERED_WAIT_S, action_cli.SWEEP_WAIT_S) == (2, 10)
    monkeypatch.setattr(action_cli, "SWEEP_WAIT_S", 0.01)
    with open(ledger(older).parent / oq.LOCK_FILENAME, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert call("sweep", "--project", P) == (1, {"code": "internal_error", "detail": "TimeoutError"})


def test_a_closed_stdout_still_opens_and_a_closed_stderr_changes_nothing(older, box):  # noqa: F811
    forget(box)
    reads, writes = os.pipe()
    os.close(reads)
    with open(writes, "wb", buffering=0) as gone:
        assert subprocess.run([*SCRIPT, *CLAIM], input=says(), stdout=gone, env=env(box)).returncode == 1
        assert points(box) == [(f"action:{ID}", "open")]
        forget(box)
        (ledger(box).parent / oq.LEDGER_FILENAME).mkdir()
        for closed in ({"stderr": gone}, {"preexec_fn": lambda: os.close(2)}):
            done = subprocess.run([*SCRIPT, *ARGS], input=GOOD, stdout=subprocess.PIPE, env=env(box), **closed)
            assert answered(box, done.returncode, done.stdout, b"")[1]["repeated"] is True


def test_the_road_through_the_real_entry(box, ask):  # noqa: F811
    (box / "mode.json").write_text('{"mode": "operator"}')
    ledger(box).unlink()  # the offer goes through the entry too

    def vnx(*argv, stdin=b""):
        done = subprocess.run([f"{ROOT}/bin/vnx", *argv], input=stdin, capture_output=True, timeout=60,
                              env=env(box, VNX_DATA_DIR=str(box), VNX_DATA_DIR_EXPLICIT="1"))
        assert done.returncode == 0, done.stderr
        return done.stdout
    vnx("action", *ARGS, stdin=GOOD)
    vnx("action", *CLAIM, stdin=says())
    assert points(box) == [] and not [*ledger(box).parent.glob("operator_queue*")]
    mode(box, "off")
    vnx("action", *RESULT, stdin=saw(read_back=OTHER))
    assert points(box) == [(f"action:{OWN}", "open")] and points(box, "proj-b") == []
    (opened,) = oq.read_lines(P, state_dir=ledger(box).parent)
    shown = vnx("inbox", "--project-id", P, "--present").decode()
    assert "readback_differs" in opened["vraag"] and opened["vraag"] in shown
    assert f"resolve {OWN} " in opened["kopieerblok"]
    assert all(line in shown for line in opened["kopieerblok"].split("\n"))
    assert ask(OWN)[:2] == ENDED and points(box) == [(f"action:{OWN}", "open")]  # only the reader closes it
    vnx("inbox", "--project-id", P)
    assert points(box) == [(f"action:{OWN}", "beantwoord")]


@pytest.mark.parametrize("road, passed", [("offer approve claim", [ID]), ("log", [])], ids=["lease", "unclaimed"])
def test_sweep_opens_what_waits_since_a_time_that_passed(home, call, road, passed):  # noqa: F811
    ledger(home).write_bytes(old(road, **NEVER))
    mode(home, "off")
    nothing = {"expired": [], "lapsed": [], "lease_passed": [], "points": []}
    assert call("sweep", "--project", P) == (0, {**nothing, "lease_passed": passed, "points": [ID]})
    assert call("sweep", "--project", P) == (0, nothing) and points(home) == [(f"action:{ID}", "open")]


def test_a_refused_call_opens_what_its_sweep_let_wait(home, call):  # noqa: F811
    ledger(home).write_bytes(old("offer approve claim"))
    mode(home, "on")
    assert call("claim", NONE, *CLAIM[2:], stdin=says()) == no("proposal_unknown")
    assert points(home) == [(f"action:{ID}", "open")]
    forget(home)
    assert call(*ARGS, stdin=b"") == no(INPUT, field="stdin")  # the flags and the project were right
    assert points(home) == [(f"action:{ID}", "open")]


@pytest.mark.parametrize("argv, code", [
    ((*ARGS, "--yes"), INPUT), (("claim", MARK, *CLAIM[2:]), INPUT), ((*CLAIM, "--observed-account", ""), INPUT),
    ((*RESULT, "--claim", "0"), INPUT), ((*HAND, "--reason", " "), INPUT), (("sweep", "--project", P, "--yes"), INPUT),
    *(((*argv, "--project", "proj-z"), "project_unknown") for argv in (
        ARGS, CLAIM, RESULT, HAND, ("repair", "--project", P), ("sweep", "--project", P))),
    (HAND, "actor_not_operator"), (("repair", "--project", P), "actor_not_operator")], ids=str)
def test_without_right_flags_a_project_or_the_operator_nothing_is_made(older, call, argv, code):  # noqa: F811
    mode(older, "on")
    ledger(older, "proj-z").parent.mkdir(parents=True)  # a folder in the store does not make it a project
    ledger(older, "proj-z").write_bytes(made("offer", "proj-z", **NEVER).replace(b"2027-", b"2020-"))
    before = sorted(older.rglob("*"))
    got = call(*argv, stdin=saw() if argv[0] == "result" else says() if argv[0] == "claim" else GOOD)
    assert (got[0], got[1]["code"]) == (2, code) and sorted(older.rglob("*")) == before


def test_resolve_and_repair_open_with_the_box_off_and_the_probe_and_a_reader_do_not(home, call, monkeypatch):  # noqa: F811
    monkeypatch.setattr(action_cli.action_operator, "need_operator", lambda: None)
    monkeypatch.setattr(action_cli.action_operator, "need_typed", lambda *_: None)
    mode(home, "off")
    ledger(home).write_bytes(old("offer approve claim"))
    ledger(home).with_name("action_probe.ndjson").write_bytes(b"x\n")
    for argv in (("repair", "--project", P, "--probe"), ("list", "--project", P), ("classes",)):
        assert call(*argv)[0] == 0 and points(home) == []
    with ledger(home).open("ab") as damaged:
        damaged.write(b"x\n")
    assert call("repair", "--project", P) == (0, {"unknown": [ID]}) and points(home) == [(f"action:{ID}", "open")]
    second = json.loads(old("offer", **NEVER)) | {"proposal_id": NEXT, "chain_id": NEXT, "idempotency_key": "k-2", "seq": 2}
    ledger(home).write_bytes(old("offer", **NEVER) + al.encode(second))
    forget(home)
    assert call(*HAND) == ENDED and points(home) == [(f"action:{NEXT}", "open")]


def test_two_commands_at_once_open_one_point(older):
    calls = [subprocess.Popen([*SCRIPT, "sweep", "--project", P], env=env(older), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) for _ in range(2)]
    got = [answered(older, one.returncode, *said) for one in calls for said in [one.communicate()]]
    assert sorted(answer["points"] for _, answer in got) == [[], [ID]] and points(older) == [(f"action:{ID}", "open")]
    assert len(oq.read_lines(P, state_dir=ledger(older).parent)) == 1
