"""action_repair (ADR-118 decision 7): a repair names the damage of the reader, and it never frees a claim."""
import fcntl
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from test_action_ledger import ID, LOSS, NEXT, A, C, O, P, Y, al, at, hurt, mended
from test_action_ledger_write import SPAWN, line, put, refused, stopping, w

import action_repair as r

BASES, BOTH, X = ("damaged", "restored", "clock"), sorted([ID, NEXT]), b"x\n"
NEWER = O + A.replace(b"proposal/1", b"proposal/2")


@pytest.fixture
def ledger(tmp_path):
    return tmp_path / "action_proposals.ndjson"


def now(minute, second=0):
    return datetime(2027, 1, 1, 9, tzinfo=timezone.utc) + timedelta(minutes=minute, seconds=second)


@pytest.fixture(params=["proposals", "probe"])
def either(request, tmp_path):
    """Each of the two ledgers, and the bytes of a test with the schema of that one."""
    old, new = b'"action_proposal/', b'"action_probe/' if request.param == "probe" else b'"action_proposal/'
    return tmp_path / f"action_{request.param}.ndjson", lambda data: data.replace(old, new)


def mend(ledger, basis, minute=20, second=0, expected=None):
    """``repair`` with what ``plan`` shows, unless ``expected`` is given."""
    when = now(minute, second)
    shown = r.plan(ledger, P, basis=basis, now=when).unknown if expected is None else expected
    return r.repair(ledger, P, basis=basis, expected=shown, now=when)


@pytest.mark.parametrize("data", [O + A + C + X, O + A + hurt(C)], ids=["claimed", "claim-damaged"])
@pytest.mark.parametrize("basis, minute", [("damaged", 20), ("restored", 20), ("clock", -10)])
def test_a_repair_never_makes_a_claimed_proposal_claimable(either, data, basis, minute):
    ledger, own = either
    ledger.write_bytes(own(data))
    got = mend(ledger, basis, minute)
    assert got.unknown == (ID,) and got.fold.proposals[ID].state == "unknown" and got.fold == w.read(ledger, P)
    refused("transition_refused", put, ledger, minute, line("claim"))


def test_a_stop_at_every_byte_of_a_repair(ledger, monkeypatch):
    half = O + A + C[:-9]
    ledger.write_bytes(half)
    assert r.plan(ledger, P, basis="damaged", now=now(20)).unknown == (ID,) and ledger.read_bytes() == half
    mend(ledger, "damaged")
    whole = ledger.read_bytes()
    assert whole == half + b"#\n" + mended(half + b"#\n", ts=at(20))
    for stop in range(len(whole) - len(half)):
        ledger.write_bytes(half)
        with monkeypatch.context() as patch:
            stopping(patch, stop)
            refused("write_failed", mend, ledger, "damaged")
        assert ledger.read_bytes() == whole[:len(half) + stop]
        got = mend(ledger, "damaged")
        assert (got.unknown, got.fold.code, got.fold.proposals[ID].state) == ((ID,), None, "unknown")


@pytest.mark.parametrize("name", LOSS)
def test_the_line_says_what_the_reader_computed(ledger, name):
    data, lost = LOSS[name]
    every = sorted({*lost, *al.fold(data, P).proposals})
    for basis, ids, when in (("damaged", sorted(lost), at(20)), ("restored", every, at(20)),
                             ("clock", every, "2027-01-01T08:50:00Z")):
        ledger.write_bytes(data)
        assert mend(ledger, basis, -10 if basis == "clock" else 20).unknown == tuple(ids)
        assert ledger.read_bytes() == data + mended(data, basis=basis, ts=when, unknown=ids)


@pytest.mark.parametrize("data, basis, minute, code", [
    (NEWER, "damaged", -10, "ledger_newer"), (NEWER + X, "restored", -10, "ledger_newer"),
    (NEWER, "clock", 20, "ledger_newer"), (NEWER, "damaged", 20, "ledger_newer"),
    (O, "damaged", -10, "clock_went_back"), (O + X, "damaged", -10, "clock_went_back"),
    (O, "restored", -10, "clock_went_back"), (O, "damaged", 20, "nothing_to_repair"),
    (O, "clock", 20, "nothing_to_repair"), (O + X, "clock", 20, "nothing_to_repair"),
    (b"", "damaged", 20, "nothing_to_repair"), (b"", "clock", 20, "nothing_to_repair"),
    (O + X, "damaged", 20, "confirmation_differs"), (O, "restored", 20, "confirmation_differs"),
    (O, "clock", -10, "confirmation_differs")])
def test_the_first_refusal_wins_and_nothing_is_written(either, monkeypatch, data, basis, minute, code):
    """``expected`` is wrong in every case, so each earlier code also wins from ``confirmation_differs``."""
    ledger, data = either[0], either[1](data)

    def both(want):
        refused(want, mend, ledger, basis, minute, 0, [NEXT])
        if want != "confirmation_differs":
            refused(want, mend, ledger, basis, minute)  # ``plan`` refuses
        assert ledger.read_bytes() == data
    ledger.write_bytes(data)
    both(code)
    monkeypatch.setattr(w, "LOCK_WAIT_S", 0)
    with open(f"{ledger}.lock") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        both("lock_timeout")
    monkeypatch.setattr(w.os, "geteuid", lambda: -1)
    both("ledger_unreadable")


def test_a_ledger_that_is_not_there(ledger):
    for basis, shown in (("damaged", None), ("damaged", []), ("clock", None), ("clock", [])):
        refused("nothing_to_repair", mend, ledger, basis, 20, 0, shown)
    assert r.plan(ledger, P, basis="restored", now=now(20)).unknown == () and not list(ledger.parent.glob("action_*"))
    refused("confirmation_differs", mend, ledger, "restored", 20, 0, [ID])
    got = mend(ledger, "restored")
    assert (got.unknown, got.fold.last_seq, got.fold.last_repair) == ((), 1, at(20))
    refused("ledger_unreadable", mend, ledger.parent / "absent" / ledger.name, "damaged", 20, 0, [])


@pytest.mark.parametrize("basis", BASES)
def test_the_clock_at_300_and_301_seconds_back(ledger, basis):
    ledger.write_bytes(O + X)
    bad, code, good, stamp = (0, "nothing_to_repair", -1, "2027-01-01T08:55:59Z") if basis == "clock" else (
        -1, "clock_went_back", 0, at(1))
    refused(code, mend, ledger, basis, -4, bad)
    assert mend(ledger, basis, -4, good).fold.last_ts == stamp == put(ledger, -4, line("offer", 3), second=good).last_ts


def test_restored_on_a_whole_ledger_again_and_again(ledger):
    """The second one in the same second: a proposal that was ``unknown`` already is not one of its ids."""
    ledger.write_bytes(O + A)
    got = [mend(ledger, "restored", minute) for minute in (20, 20, 21)]
    assert [(one.unknown, one.fold.last_repair) for one in got] == [((ID,), at(20)), ((), at(20)), ((), at(21))]


def test_what_the_operator_saw(ledger):
    ledger.write_bytes(O + Y + X)
    for wrong in ([], BOTH[:1], BOTH[1:], [*BOTH, "A-" + "0" * 16], [ID, ID], [*BOTH, ID]):
        refused("confirmation_differs", mend, ledger, "damaged", 20, 0, wrong)
    assert ledger.read_bytes() == O + Y + X and mend(ledger, "damaged", expected=BOTH[::-1]).unknown == tuple(BOTH)


@pytest.mark.parametrize("steps", [[line("claim")], [line("claim"), line("done", claim=3)]])
def test_a_claim_by_another_process_after_the_plan(ledger, monkeypatch, steps):
    """The claim comes in just before the exclusive lock, so the ids must be those of the bytes under it."""
    ledger.write_bytes(O + A)
    real, shown = w._lock, r.plan(ledger, P, basis="restored", now=now(5)).unknown

    def after_the_other(path, mode):
        child = SPAWN.Process(target=put, args=(path, 5, *steps))
        child.start()
        child.join()
        assert child.exitcode == 0 and mode == fcntl.LOCK_EX
        return real(path, mode)
    with monkeypatch.context() as patch:
        patch.setattr(w, "_lock", after_the_other)
        if len(steps) == 1:  # approved or claimed, the same id
            assert mend(ledger, "restored", expected=shown).fold.proposals[ID].state == "unknown"
        else:
            refused("confirmation_differs", mend, ledger, "restored", 20, 0, shown)
            assert w._load(ledger).count(b"\n") == 4
    refused("transition_refused", put, ledger, 20, line("claim"))


def test_a_line_that_the_reader_refuses_is_not_written(ledger, monkeypatch):
    real = al.fold
    ledger.write_bytes(O + A + X)
    for module, name, wrong in ((r, "_ids", lambda _picture, _basis: ()), (
            al, "fold", lambda data, project, **own: replace(real(data, project, **own),
                                                             proposals=real(O + A, project).proposals))):
        with monkeypatch.context() as patch:
            patch.setattr(module, name, wrong)
            refused("internal_error", mend, ledger, "damaged", 20, 0, [ID])
        assert ledger.read_bytes() == O + A + X


def test_a_wrong_call_is_a_value_error(ledger):
    for path, basis, when in ((ledger, "other", now(20)), (ledger, None, now(20)),
                              (ledger.with_name("x"), "damaged", now(20)), (ledger, "restored", datetime(2027, 1, 1))):
        refused(None, lambda: r.plan(path, P, basis=basis, now=when))
        refused(None, lambda: r.repair(path, P, basis=basis, expected=[], now=when))
    assert not list(ledger.parent.glob("action_*"))
