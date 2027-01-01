"""The ``revision:`` point of the inbox (ADR-123 decision 7): a new version that does not come. Ids and texts are invented."""
import fcntl
import json
import shlex
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_action_cli import ARGS, TOKEN, action_cli, call, home, ledger, setting  # noqa: F401  two are fixtures
from test_action_ledger import ID, P, at
from test_action_ledger_schema2 import step
from test_action_repair import mend, now
from test_action_revisions import NEXT_ONE, ROADS, SEVEN, again

import action_ledger_write as w
import action_point as ap
import operator_queue as oq
import operator_queue_ask as qa

REF, DUE, OPEN = f"revision:{ID}", now(2 + 24 * 60), "open"
TWO = json.loads(NEXT_ONE.splitlines()[2])["proposal_id"]
STOP = f'vnx action decide {ID} --project {P} --decision reject --drop --reason "<text>"'


@pytest.fixture
def sweep(home, monkeypatch, capfdbinary):  # noqa: F811
    """The ids that ``vnx action sweep`` opened a point for at ``when``, after the ledger got ``data``."""
    def run(when=DUE, data=None):
        if data is not None:
            ledger(home).write_bytes(data)
        monkeypatch.setattr(action_cli, "datetime", SimpleNamespace(now=lambda _zone: when))
        code, answer = action_cli.main(["sweep", "--project", P]), json.loads(capfdbinary.readouterr().out)
        return answer["points"] if code == 0 else (code, answer["detail"])
    return run


def points(home):  # noqa: F811
    found = oq.read_state(P, state_dir=ledger(home).parent)["points"].values()
    return [(one["ref"], one["revisie"], one["state"], one["bewijs"] or one["unknown_reden"]) for one in found]


def read(home, when=DUE):  # noqa: F811
    qa.read_asked(P, data_root=ledger(home).parent, now=w._stamp(None, when), state_dir=ledger(home).parent)
    return points(home)


def written(home):  # noqa: F811
    return b"".join(path.read_bytes() for path in ledger(home).parent.glob("*operator_*") if path.is_file())


@pytest.mark.parametrize("hours", [None, 3])
def test_the_point_opens_at_the_limit_with_the_command_that_stops_the_wait(home, sweep, hours):  # noqa: F811
    if hours:
        setting(ledger(home).parent, {"VNX_ACTION_REVISION_DUE_H": str(hours)}, P)
    limit = now(2) + timedelta(hours=hours or 24)
    assert sweep(limit - timedelta(seconds=1), again()) == [] and points(home) == []
    assert sweep(limit) == [ID] and sweep(limit) == [] and points(home) == [(REF, 1, OPEN, None)]
    line, = oq.read_lines(P, state_dir=ledger(home).parent)
    assert (line["bron"], line["opened_by"], line["asked_at"], line["kopieerblok"]) == (2, "approval-box", at(2), STOP)
    args = action_cli._parser().parse_args(shlex.split(STOP)[2:])
    assert (args.run, args.decision, args.drop, args.revise) == (action_cli._decide, "reject", True, False)


def test_two_at_the_same_time_open_one_point(home, sweep, monkeypatch):  # noqa: F811
    real, other = oq.read_lines, []

    def meanwhile(*args, **named):  # a whole second sweep runs after the first one saw a queue without the point
        lines = real(*args, **named)
        monkeypatch.setattr(oq, "read_lines", real)
        other.append(sweep())
        return lines
    monkeypatch.setattr(oq, "read_lines", meanwhile)
    assert sweep(data=again()) == [] and other == [[ID]] and len(points(home)) == 1


@pytest.mark.parametrize("data, state, why", [
    (NEXT_ONE, "vervallen", f"approval ledger: {ID}.successor={TWO}"),
    (again() + step(3, "reject", follow_up="drop", text="zqstop"), "beantwoord", f"approval ledger: {ID}.state=rejected, follow_up=drop"),
    (again(), OPEN, None), (again() + b"x\n", OPEN, "the approval ledger gives no answer (ledger_damaged)"),
    *((data, OPEN, f"{ID} is not in the approval ledger") for data in (None, step(1, "offer", 7, chain_id=SEVEN))),
    *((data, OPEN, f"approval ledger: {ID}.state={state} does not say what became of the new version") for data, state in (
        (step(1, "offer", expires_at=None), "open"), (step(1, "offer") + step(2, "reject"), "rejected")))],
    ids=["successor", "drop", "waits", "damaged", "missing", "other", "open", "no-choice"])
def test_only_the_ledger_closes_the_point(home, sweep, data, state, why):  # noqa: F811
    assert sweep(data=again()) == [ID]
    setting(ledger(home).parent, {"VNX_ACTION_REVISION_DUE_H": "9000"}, P)  # a longer one closes nothing
    ledger(home).unlink() if data is None else ledger(home).write_bytes(data)
    assert read(home) == [(REF, 1, state, why)] and b"zq" not in written(home)


def test_a_successor_that_a_repair_lost_gives_the_next_revision(home, sweep):  # noqa: F811
    sweep(data=again())
    ledger(home).write_bytes(NEXT_ONE)
    assert read(home)[0][2] == "vervallen" and sweep() == []
    ledger(home).write_bytes(NEXT_ONE.replace(b'"seq":3', b'"seq":x'))
    mend(ledger(home), "damaged", 3 + 24 * 60)
    assert sweep(now(4 + 24 * 60)) == [TWO, ID]  # a lost offer sorts first
    assert [one[:3] for one in points(home)[1:]] == [(f"action:{TWO}", 1, OPEN), (REF, 2, OPEN)]


@pytest.mark.parametrize("name, shown, count", [
    ("mail.send", "of the action mail.send came", 1), ("a." + "b" * 300, "of the action a." + "b" * 58 + "... came", 1),
    (f"mail {TOKEN}", "of the action mail <secret> came", 1), (None, "came of a proposal whose offer itself is lost", "unknown")],
    ids=["short", "long", "secret", "lost"])
def test_the_question_holds_masked_fields_and_fits(home, sweep, monkeypatch, name, shown, count):  # noqa: F811
    real = w.at_now

    def changed(*args):  # the ledger itself takes no such name, and a repair leaves no round with a lost offer
        held, swept = real(*args)
        one = swept.proposals[ID]
        offered = {**one.offered, "action": name} if name else dict.fromkeys(one.offered)
        return held, replace(swept, proposals={ID: replace(one, offered=offered, round=one.round if name else None)})
    monkeypatch.setattr(w, "at_now", changed)
    assert sweep(data=again()) == [ID]
    line, = oq.read_lines(P, state_dir=ledger(home).parent)
    assert line["vraag"] == f"No new version {shown} (round {count}, rejected {at(2)})."
    assert b"zqwords" not in written(home) and TOKEN.encode() not in written(home)


def test_no_other_command_opens_it(home, call, monkeypatch):  # noqa: F811
    monkeypatch.setattr(action_cli.action_operator, "need_operator", lambda: None)
    ledger(home).write_bytes(again().replace(b"2027-", b"2020-"))  # long due for the real clock
    for argv in (ARGS, ("decide", ID, "--project", P, "--decision", "reject", "--revise", "--reason", "no"), ("list", "--project", P)):
        assert call(*argv)[0] == 0 and points(home) == []
    assert call("sweep", "--project", P)[1]["points"] == [ID]


@pytest.mark.parametrize("road", ROADS)
def test_only_a_rejection_that_waits_for_a_version_gives_a_point(home, sweep, road):  # noqa: F811
    data, want = ROADS[road]
    assert sweep(now(9 * 24 * 60), data) == [own for own, _ in want] == [one[0][9:] for one in points(home)]


def test_ask_and_answer_refuse_the_form(tmp_path):
    for bron in qa.BRON:
        with pytest.raises(qa.RefRefused, match="approval box opens each revision:"):
            qa.ask(P, bron=bron, ref=REF, vraag="q?", kopieerblok="x", sluit_bij="x", opened_by="T0", state_dir=tmp_path)
    for ref in (REF + "\n", REF[:-1], REF + "0", REF.upper(), f"revision:{ID.upper()}"):
        with pytest.raises(qa.RefRefused, match="revision:<proposal_id>"):
            qa.parse_ref(ref)
    line = oq.open_point(P, bron=2, ref=REF, vraag="q", sluit_bij="x", opened_by="t", state_dir=tmp_path)
    with pytest.raises(oq.QueueRefused, match="the source decides"):
        qa.answer(P, line["point_id"], quote="yes", vastgelegd_door="T0", state_dir=tmp_path)


def test_both_kinds_in_one_sweep_wait_once_for_the_lock_and_are_read_once(home, sweep, monkeypatch):  # noqa: F811
    clock, real, reads = [0.0], w.at_now, []
    stand_in = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    # The last line of the ledger stands on the limit, so the limit has passed for a clock that is a little behind.
    data = again() + step(3, "offer", 7, chain_id=SEVEN, expires_at=None, ts=w._stamp(None, DUE))
    with monkeypatch.context() as patch, ledger(home).with_name(oq.LOCK_FILENAME).open("a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        [patch.setattr(module, "time", stand_in) for module in (ap, oq)]
        assert sweep(DUE - timedelta(seconds=5), data) == (1, "TimeoutError") and 10 <= clock[0] < 10.1
    assert sweep(DUE - timedelta(seconds=5)) == [ID, SEVEN]
    monkeypatch.setattr(w, "at_now", lambda *args: (reads.append(1), real(*args))[1])
    assert read(home) == [(REF, 1, OPEN, None), (f"action:{SEVEN}", 1, OPEN, None)] and reads == [1]
