"""The ``action:`` point of the inbox (ADR-118 AB-7a): it opens by itself, and only the state of its proposal closes it."""
import fcntl
import shlex
from itertools import product
from types import SimpleNamespace

import pytest
from test_action_cli import TOKEN, setting
from test_action_ledger import ID, NEXT, P, al, at, lines
from test_action_ledger_write import SPAWN
from test_action_list import BOTH, HAND, made
from test_action_repair import mend, now

import action_ledger_write as w
import action_list
import action_point as ap
import operator_queue as oq
import operator_queue_ask as qa

REF, FREE = f"action:{ID}", {"expires_at": None}
OTHER = {**lines("offer")[0], "proposal_id": NEXT, "chain_id": NEXT, "idempotency_key": "k-2"}


@pytest.fixture
def box(tmp_path):
    (tmp_path / "action_proposals.ndjson").write_bytes(made("offer"))
    return tmp_path


def put(box, data):
    (box / "action_proposals.ndjson").write_bytes(data)


def opens(box, minute=5, second=0):
    return ap.open_missing(P, state_dir=box, now=now(minute, second))


def queue(box):
    return (box / oq.LEDGER_FILENAME).read_bytes()


def read(box, minute=5):  # (revision, state, why) of each ``action:`` point after the reader of the inbox ran
    qa.read_asked(P, data_root=box, now=w._stamp(None, now(minute)), state_dir=box)
    return [(one["revisie"], one["state"], one["bewijs"] or one["unknown_reden"])
            for one in oq.read_state(P, state_dir=box)["points"].values() if one["ref"].startswith("action:")]


def harm(box, how):
    (box / "action_proposals.ndjson").unlink()
    if how == "folder":
        (box / "action_proposals.ndjson").mkdir()
    elif how != "gone":
        put(box, {"empty": b"", "damaged": made("offer") + b"x\n", "other": made("offer", "proj-b")}.get(how, made("offer")))


@pytest.mark.parametrize("how, why", [
    *product(("gone", "empty"), ["is not in"]), *product(("damaged", "other"), ["ledger_damaged"]),
    ("folder", "ledger_unreadable"), ("clock", "clock_went_back")])
def test_without_an_answer_of_the_ledger_the_point_stays_open(box, how, why):
    assert opens(box) == (ID,)
    harm(box, how)
    minute = -10 if how == "clock" else 40  # at 40 the offer has expired, so a readable ledger would close it
    (revision, state, reason), = read(box, minute)
    assert (revision, state) == (1, "open") and why in reason and "/" not in reason
    before = queue(box)
    assert read(box, minute) == [(1, "open", reason)] and queue(box) == before
    assert before.count(b'"kind": "unknown"') == 1 and str(box).encode() not in before


def test_a_damaged_ledger_does_not_stop_the_other_points(box):
    opens(box)
    asked = qa.ask(P, bron="vraag", ref="antwoord", vraag="Go on?", sluit_bij="x", opened_by="T0", state_dir=box)
    qa.answer(P, asked["point_id"], quote="yes", vastgelegd_door="T0", state_dir=box)
    harm(box, "damaged")
    assert read(box)[0][1] == "open" and oq.read_state(P, state_dir=box)["points"][asked["point_id"]]["state"] == "beantwoord"


def test_the_clock_of_the_reader_and_one_picture_for_each_source(box, monkeypatch):
    verdict = lambda when: qa._eval_action(qa._Source(P, box, now=when, state_dir=box), ID)  # noqa: E731
    assert {verdict(bad)[0] for bad in ("soon", "", "2027-01-01T09:05:00", 5)} == {"unknown"}
    monkeypatch.setattr(qa, "datetime", SimpleNamespace(now=lambda _zone: now(31)))
    assert verdict(None)[:2] == ("closed", "vervallen") and verdict(at(5)) == ("open",)
    source = qa._Source(P, box, now=at(5), state_dir=box)
    qa._eval_action(source, ID)
    harm(box, "damaged")
    assert qa._eval_action(source, ID) == ("open",) and qa._eval_action(source, NEXT)[0] == "unknown"
    monkeypatch.setattr(ap, "standing", lambda *_: (_ for _ in ()).throw(RuntimeError(str(box))))
    assert verdict(at(5)) == ("unknown", "the approval ledger gives no answer (RuntimeError)")


def test_ask_and_answer_refuse_the_form(box):
    opens(box)
    (pid, point), = oq.read_state(P, state_dir=box)["points"].items()
    before, block = queue(box), oq.read_lines(P, state_dir=box)[0]["kopieerblok"]
    for bron, (vraag, text), ref in product(qa.BRON, (("q?", "rm x"), (point["vraag"], block)), (REF, f"action:{NEXT}")):
        with pytest.raises(qa.RefRefused, match="approval box opens"):
            qa.ask(P, bron=bron, ref=ref, vraag=vraag, kopieerblok=text, sluit_bij="x", opened_by="T0", state_dir=box)
    for ref in (REF + "\n", REF[:-1], REF + "0", REF.upper(), "action:", f"action:../{ID}"):
        with pytest.raises(qa.RefRefused, match="action:<proposal_id>"):
            qa.parse_ref(ref)
    with pytest.raises(oq.QueueRefused, match="the source decides"):
        qa.answer(P, pid, quote="yes", vastgelegd_door="T0", state_dir=box)
    assert queue(box) == before


def test_a_proposal_that_waits_again_gets_the_next_revision(box):
    put(box, made("offer", **FREE))
    assert opens(box) == (ID,) and read(box) == [(1, "open", None)]
    put(box, made("offer approve", **FREE))
    closed = (1, "beantwoord", f"approval ledger: {ID}.state=approved")
    assert opens(box) == () and read(box) == [closed]
    assert opens(box, 40) == (ID,) and read(box, 40) == [closed, (2, "open", None)]  # the approval has lapsed
    put(box, made("offer"))
    assert read(box, 29)[1][1] == "open" and read(box, 30)[1][1] == "vervallen"


def test_an_unclaimed_one_waits_from_the_limit(box):
    put(box, made("log", **FREE))
    assert opens(box, 24 * 60, 59) == ()
    assert opens(box, 24 * 60 + 1) == (ID,) and b"(not_claimed, offered 2027-01-01T09:01:00Z)" in queue(box)


def test_list_and_standing_judge_at_the_same_moment(box, monkeypatch):
    setting(box, {"VNX_ACTION_UNCLAIMED_H": "1"}, P)
    put(box, made("rule", **FREE) + al.encode({**OTHER, "seq": 2, "ts": "2027-01-01T10:01:00Z", **FREE}))
    monkeypatch.setattr(action_list, "state_dir_for", lambda _own: box)
    early = now(61, -5)  # the last line of the ledger stands on the limit of the first proposal
    listed = {item["proposal_id"]: item["decisions"] for item in action_list._source(P, early)[1]}
    assert {own: list(got) for own, (_, got) in ap.standing(P, box, early).items()} == listed == {ID: BOTH, NEXT: HAND}


def race(box, together, answer):
    real = oq.read_lines  # each of the two waits until the other one has seen a queue without the point
    oq.read_lines = lambda *args, **named: (real(*args, **named), together.wait(60))[0]
    answer.write_text(repr(opens(box)))


def test_two_callers_open_one_point(box, tmp_path):
    together, answers = SPAWN.Barrier(2), [tmp_path / f"answer-{n}" for n in range(2)]
    found = [SPAWN.Process(target=race, args=(box, together, answer)) for answer in answers]
    [step(child) for step in (SPAWN.Process.start, SPAWN.Process.join) for child in found]
    assert sorted(one.read_text() for one in answers) == [repr((ID,)), "()"]
    assert opens(box) == () and queue(box).count(b"\n") == 1


@pytest.mark.parametrize("road", [None, "offer reject"])
def test_when_nothing_waits_no_file_is_made(box, road):
    (put(box, made(road)), ap.standing(P, box, now(5))) if road else harm(box, "gone")
    before = sorted(box.rglob("*"))  # with a ledger, its own lock is there already
    assert opens(box) == () and sorted(box.rglob("*")) == before


def test_a_queue_that_cannot_be_read_is_an_error(box):
    (box / oq.LEDGER_FILENAME).write_bytes(b"x\n")
    with pytest.raises(oq.QueueUnreadable):
        opens(box)
    assert queue(box) == b"x\n"


def test_a_lost_offer_is_opened_first_and_says_so(box):
    put(box, al.encode(OTHER) + made("offer").replace(b'"seq":1', b'"seq":x'))
    mend(box / "action_proposals.ndjson", "damaged")
    assert opens(box, 25) == (ID, NEXT)
    lost, other = oq.read_lines(P, state_dir=box)
    assert "offer itself is lost" in lost["vraag"] and "None" not in lost["vraag"] + lost["kopieerblok"]
    assert (lost["asked_at"], other["asked_at"], other["ts"]) == (at(20), at(1), at(25)) and opens(box, 25) == ()


@pytest.mark.parametrize("road, choices", [("offer", HAND), ("lost", BOTH)])
def test_the_texts_hold_fixed_fields_and_one_whole_command_for_each_choice(box, road, choices):
    put(box, made(road, description=f"Write to Zqname {TOKEN}", content_ref="zqcontent", client_ref="zqclient",
                  account_ref="zqaccount"))
    opens(box)
    for name in (oq.LEDGER_FILENAME, oq.SUMMARY_FILENAME, oq.STATE_FILENAME):
        text = (box / name).read_text()
        assert ID in text and TOKEN not in text and "zq" not in text.lower()
    block = oq.read_lines(P, state_dir=box)[0]["kopieerblok"].split("\n")
    assert [shlex.split(line.replace("<text>", "seen; by hand")) for line in block] == [
        ["vnx", "action", "resolve", ID, "--project", P, "--outcome", one, "--reason", "seen; by hand"] for one in choices]


@pytest.mark.parametrize("name, kind, shown", [
    ("mail.send", "outward", "mail.send of class outward"), ("a." + "b" * 98, "c" * 60, "a." + "b" * 98),
    ("a." + "b" * 300, "outward", "a." + "b" * 58 + "...")])
def test_the_question_fits_the_queue(box, name, kind, shown):
    put(box, made("offer", action=name, **{"class": kind}))
    assert opens(box) and oq.read_lines(P, state_dir=box)[0]["vraag"] == f"The action {shown} waits for you (open, offered {at(1)})."


@pytest.mark.parametrize("free_after, opened", [(None, 0), (0.6, 1)])
def test_all_points_together_wait_at_most_wait_s(box, monkeypatch, free_after, opened):
    put(box, made("offer") + al.encode({**OTHER, "seq": 2}))
    held, clock, real = [open(box / oq.LOCK_FILENAME, "a+")], [0.0], oq.open_point
    fcntl.flock(held[0], fcntl.LOCK_EX)

    def sleep(seconds):
        clock[0] += seconds
        if free_after is not None and clock[0] >= free_after and not held[0].closed:
            held[0].close()

    def then_taken_again(*args, **named):  # after the first point somebody else holds the lock again
        line = real(*args, **named)
        held.append(open(box / oq.LOCK_FILENAME, "a+"))
        fcntl.flock(held[-1], fcntl.LOCK_EX)
        return line

    stand_in = SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
    monkeypatch.setattr(ap, "time", stand_in)
    monkeypatch.setattr(oq, "time", stand_in)
    monkeypatch.setattr(oq, "open_point", then_taken_again)
    with pytest.raises(TimeoutError):
        ap.open_missing(P, state_dir=box, now=now(5), wait_s=1.0)
    [one.close() for one in held]
    assert 1.0 <= clock[0] < 1.05 and len(oq.read_lines(P, state_dir=box)) == opened
