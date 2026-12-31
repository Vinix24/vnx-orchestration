"""action_ledger_write (ADR-118 decisions 1, 5 and 7): one writer, only our own files, a stop at every byte is safe."""
import fcntl
import multiprocessing
import os
import time
import traceback
from datetime import datetime, timedelta, timezone

import pytest
from test_action_ledger import ADDED, ID, P, STEP, al, at, json, lines, raw

import action_ledger_write as w
import action_repair

SECRET, SPAWN = "planted-in-the-path", multiprocessing.get_context("spawn")
LINES = [raw(line) for line in lines("offer approve claim")]


def refused(code, call, *args):
    """``code`` is None for a ``ValueError``. The whole traceback holds no planted value and no path."""
    with pytest.raises(w.ActionRefused if code else ValueError) as caught:
        call(*args)
    text = "".join(traceback.format_exception(caught.value))
    assert code in (None, str(caught.value)) and SECRET not in text and "action_proposals" not in text


@pytest.fixture
def ledger(tmp_path):
    """An offer, its approval and its claim, with the lock file beside it."""
    path = tmp_path / SECRET / "action_proposals.ndjson"
    path.parent.mkdir()
    path.write_bytes(b"".join(LINES))
    path.with_name(path.name + ".lock").touch(0o600)
    return path


def hold(ledger, mode, together):
    with open(f"{ledger}.lock") as handle:
        fcntl.flock(handle, mode)
        together.wait(60)
        together.wait(60)


@pytest.mark.parametrize("held", [LINES, []], ids=["full", "zero-bytes"])
@pytest.mark.parametrize("mode", [fcntl.LOCK_EX, fcntl.LOCK_SH])
def test_a_writer_with_the_lock_is_a_timeout_and_two_readers_do_not_wait(ledger, monkeypatch, mode, held):
    ledger.write_bytes(b"".join(held))
    monkeypatch.setattr(w, "LOCK_WAIT_S", 0.2)
    together = SPAWN.Barrier(2)
    child = SPAWN.Process(target=hold, args=(ledger, mode, together))
    child.start()
    together.wait(60)
    start = time.monotonic()
    if mode == fcntl.LOCK_EX:
        refused("lock_timeout", w.read, ledger, P)
        assert 0.2 <= time.monotonic() - start < 9
    else:
        assert w.read(ledger, P).last_seq == len(held)
    together.wait(60)
    child.join()
    assert child.exitcode == 0 and w.read(ledger, P).last_seq == len(held)


def test_the_picture_is_of_the_bytes_under_the_lock_and_the_lock_is_free_after_it(ledger, monkeypatch):
    real = w._lock

    def after_a_writer(path, mode):
        assert mode == fcntl.LOCK_SH
        path.write_bytes(b"".join(LINES))
        return real(path, mode)
    ledger.write_bytes(LINES[0])
    monkeypatch.setattr(w, "_lock", after_a_writer)
    got = w.read(ledger, P)
    assert got == al.fold(b"".join(LINES), P) and [one.state for one in got.proposals.values()] == ["claimed"]
    with open(f"{ledger}.lock") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("name", ["", ".lock"])
@pytest.mark.parametrize("kind", ["symlink", "folder", "pipe", "owner", "rights", "absent"])
def test_a_file_that_is_not_ours_is_unreadable(ledger, tmp_path, monkeypatch, name, kind):
    target, me = ledger.with_name(ledger.name + name), os.geteuid()
    if kind == "rights":
        target.chmod(0)
    elif kind == "absent":
        ledger = tmp_path / "absent" / ledger.name
    elif kind == "owner":  # ``read`` opens the lock first, then the ledger, each once
        owners = iter([me + 1] if name else [me, me + 1])
        monkeypatch.setattr(w.os, "geteuid", lambda: next(owners))
    else:
        target.rename(tmp_path / "kept")
        {"folder": target.mkdir, "pipe": lambda: os.mkfifo(target),
         "symlink": lambda: target.symlink_to(tmp_path / "kept")}[kind]()
    start = time.monotonic()
    refused("ledger_unreadable", w.read, ledger, P)
    assert time.monotonic() - start < 9 and not (tmp_path / "absent").exists()


def test_an_entry_that_cannot_be_looked_up_is_unreadable_and_not_absent(ledger, monkeypatch):
    def denied(path):
        raise PermissionError(13, "denied", str(path))
    monkeypatch.setattr(w.os, "lstat", denied)
    refused("ledger_unreadable", w.read, ledger, P)


def test_no_ledger_is_an_empty_picture_and_makes_no_file(tmp_path):
    for name in ("action_proposals.ndjson", "action_probe.ndjson"):
        assert w.read(tmp_path / name, P) == al.fold(b"", P)
    assert not list(tmp_path.glob("action_*"))


@pytest.mark.parametrize("name", ["other.ndjson", "action_proposals.ndjson.lock", "action_proposals", "x-action_probe"])
def test_another_name_of_the_file_is_a_value_error(ledger, name):
    before = sorted(ledger.parent.iterdir())
    refused(None, w.read, ledger.with_name(name), P)
    assert sorted(ledger.parent.iterdir()) == before


def test_a_damaged_ledger_gives_its_picture_with_the_code(ledger):
    newer = LINES[0].replace(b"action_proposal/1", b"action_proposal/3")
    for data, project, code in ((b"".join(LINES)[:-1], P, "ledger_damaged"), (LINES[0] + LINES[2], P, "ledger_damaged"),
                                (b"".join(LINES), "proj-b", "ledger_damaged"), (newer, P, "ledger_newer")):
        ledger.write_bytes(data)
        got = w.read(ledger, project)
        assert got.code == code and got == al.fold(data, project) and ledger.read_bytes() == data


@pytest.mark.parametrize("held", [LINES, []], ids=["full", "zero-bytes"])
def test_a_missing_lock_file_is_made_for_this_user_only(ledger, held):
    ledger.write_bytes(b"".join(held))
    lock = ledger.with_name(ledger.name + ".lock")
    lock.unlink()
    assert w.read(ledger, P) == al.fold(b"".join(held), P)
    assert lock.stat().st_mode & 0o777 == 0o600 and lock.read_bytes() == b""


FOREVER, SWEEP = {"expires_at": None}, ["expired", "approval_lapsed", "lease_passed"]


def line(name, number=1, **last):
    """What ``build`` knows of a step of ``test_action_ledger``, for the proposal with that number."""
    event, fields = STEP[name]
    own = {"proposal_id": al.proposal_id(P, f"k-{number}")}
    if event == "offered":
        own.update({"idempotency_key": f"k-{number}", "chain_id": own["proposal_id"]})
    return {"event": event, **{k: v for k, v in fields.items() if k != "ts"}, **ADDED.get(event, {}), **own, **last}


def put(ledger, minute, *lines, second=0):
    now = datetime(2027, 1, 1, 9, tzinfo=timezone.utc) + timedelta(minutes=minute, seconds=second)
    return w.transact(ledger, P, lines[0] if lines and callable(lines[0]) else lambda _picture: lines, now=now)


def events(ledger):
    return [json.loads(raw)["event"] for raw in ledger.read_bytes().splitlines()][6:]


@pytest.fixture
def trio(tmp_path):
    """One proposal that expires, one approval that lapses and one claim whose lease passes, all at minute 30."""
    path = tmp_path / "action_proposals.ndjson"
    put(path, 1, line("offer"), line("offer", 2, **FOREVER), line("approve", 2), line("offer", 3, **FOREVER),
        line("approve", 3), line("claim", 3))
    return path


def stopping(patch, room):
    """``os.write`` writes at most 200 bytes at once and raises when ``room`` bytes are written."""
    real, left = os.write, [room]

    def write(fd, data):
        left.append(left[-1] - (real(fd, data[:min(left[-1], 200)]) if left[-1] else os.open(SECRET, os.O_RDONLY)))
        return left[-2] - left[-1]
    patch.setattr(w.os, "write", write)


@pytest.mark.parametrize("minute, lines", [(2, [line("offer", 5, revision_of=ID, chain_id=ID)]),
                                           (2, [line("claim", 2)]), (30, [])], ids=["revision", "claim", "sweep"])
def test_a_stop_at_every_byte_leaves_whole_lines_or_visible_damage(trio, monkeypatch, minute, lines):
    before = trio.read_bytes()
    stopping(monkeypatch, 10**6)  # only short writes: they go on
    assert put(trio, minute, *lines).last_seq == 6 + (len(lines) or 3)
    new = trio.read_bytes()[len(before):].splitlines(keepends=True)
    whole = {len(b"".join(new[:n])): al.fold(before + b"".join(new[:n]), P) for n in range(len(new) + 1)}
    for stop in range(max(whole)):
        trio.write_bytes(before)
        with monkeypatch.context() as patch:
            stopping(patch, stop)
            refused("write_failed", put, trio, minute, *lines)
        assert len(trio.read_bytes()) == len(before) + stop
        if stop in whole:
            assert w.read(trio, P) == whole[stop] and put(trio, 30).code is None
        else:
            assert w.read(trio, P).code == "ledger_damaged"
            refused("ledger_damaged", put, trio, 30, pytest.fail)


def test_the_sweep_is_on_disk_before_build_and_stays_when_the_rest_stops(trio, monkeypatch):
    before, synced, offer = trio.read_bytes(), [], line("offer", 9, **FOREVER)
    with monkeypatch.context() as patch:
        patch.setattr(w.os, "fsync", lambda _fd: synced.append(events(trio)))  # the file, then the folder
        put(trio, 30, lambda _picture: synced.append("build") or [])
    assert synced == [SWEEP, SWEEP, "build"]
    swept = trio.read_bytes()
    trio.write_bytes(before)
    with monkeypatch.context() as patch:
        stopping(patch, len(swept) - len(before))
        refused("write_failed", put, trio, 30, offer)
    assert trio.read_bytes() == swept and put(trio, 30, offer).last_seq == 10
    for name, broken in (("write", lambda *_a: 0), ("fsync", lambda _fd: os.stat(SECRET))):
        with monkeypatch.context() as patch:
            patch.setattr(w.os, name, broken)
            refused("write_failed", put, trio, 30, line("offer", 8, **FOREVER))
    assert w.read(trio, P).last_seq == 11


def claim(ledger, answer, together):
    w.LOCK_WAIT_S = 60
    together.wait(60)
    try:
        answer.write_text(f"seq {put(ledger, 2, line('claim', 2)).last_seq}")
    except w.ActionRefused as error:
        answer.write_text(str(error))


def test_twenty_processes_claim_and_one_succeeds(trio, tmp_path):
    answers, together = [tmp_path / f"answer-{n}" for n in range(20)], SPAWN.Barrier(20)
    found = [SPAWN.Process(target=claim, args=(trio, answer, together)) for answer in answers]
    [child.start() for child in found]
    [child.join() for child in found]
    assert sorted(one.read_text() for one in answers) == ["seq 7"] + ["transition_refused"] * 19
    assert events(trio) == ["claimed"]


@pytest.mark.parametrize("mode", [fcntl.LOCK_EX, fcntl.LOCK_SH])
def test_a_writer_waits_for_a_writer_and_for_a_reader_and_then_gives_up(trio, monkeypatch, mode):
    before = trio.read_bytes()
    monkeypatch.setattr(w, "LOCK_WAIT_S", 0.2)
    together = SPAWN.Barrier(2)
    child = SPAWN.Process(target=hold, args=(trio, mode, together))
    child.start()
    together.wait(60)
    start = time.monotonic()
    refused("lock_timeout", put, trio, 2, pytest.fail)
    assert 0.2 <= time.monotonic() - start < 9
    together.wait(60)
    child.join()
    assert child.exitcode == 0 and trio.read_bytes() == before and put(trio, 2, line("claim", 2)).last_seq == 7


def test_the_last_ts_counts_as_now_up_to_300_seconds_back(trio):
    put(trio, 29, second=59)
    assert events(trio) == []  # one second before the limits, and no write
    put(trio, 29, line("offer", 7, expires_at=at(29)))
    refused("clock_went_back", lambda: put(trio, 24, pytest.fail, second=-1))
    refused(None, lambda: w.transact(trio, P, pytest.fail, now=datetime(2027, 1, 1, 9, 29)))
    got = put(trio, 24, line("offer", 8))
    assert events(trio) == ["offered", "expired", "offered"] and got.last_ts == at(29)
    east = datetime(2027, 1, 1, 11, 29, 0, 999999, tzinfo=timezone(timedelta(hours=2)))
    assert w.transact(trio, P, lambda _picture: [line("offer", 9)], now=east).last_ts == at(29)


def test_each_limit_gives_one_line_at_the_moment_itself(trio):
    put(trio, 2, line("offer", 4), line("approve", 4), line("lost", 5), line("offer", 6, **FOREVER))
    got = put(trio, 30, line("done", 3, claim=6))  # a late result meets the state after the sweep
    assert events(trio)[4:] == [*SWEEP, "expired", "result"]
    states = [one.state for one in got.proposals.values()]
    assert states == ["expired", "open", "executed", "expired", "unknown", "open"]
    assert put(trio, 10**6) == got


NEW, LONE = line("offer", 9), "transition_refused"


@pytest.mark.parametrize("name", ["action_proposal", "action_probe"])
def test_a_ledger_of_the_first_form_goes_on_in_the_second(tmp_path, name):
    ledger = tmp_path / f"{name.replace('sal', 'sals')}.ndjson"
    ledger.write_bytes(b"".join(LINES).replace(b"action_proposal", name.encode()))
    shown = w.at_now(ledger, P, datetime(2027, 1, 1, 9, 30, tzinfo=timezone.utc))[1]
    assert shown == put(ledger, 30) and shown.lines[-1]["event"] == "lease_passed"
    put(ledger, 31, NEW)
    action_repair.repair(ledger, P, basis="restored", expected=[NEW["proposal_id"]], now=datetime(2028, 1, 1, tzinfo=timezone.utc))
    assert [one["schema"] for one in w.read(ledger, P).lines] == [f"{name}/1"] * 3 + [f"{name}/2"] * 3


@pytest.mark.parametrize("code, bad", [
    *((None, {**NEW, name: 1}) for name in ("seq", "schema", "project_id", "ts")), (None, line("mend")), (None, None),
    (LONE, line("claim", 2)), (LONE, line("reject", text=SECRET)), (LONE, {**NEW, "client_ref": SECRET + "@"}),
    (LONE, {**NEW, SECRET: 1}), (LONE, {**NEW, "event": SECRET}), (LONE, {}), ("box_off", w.ActionRefused("box_off"))])
def test_a_refused_line_leaves_only_the_sweep(trio, code, bad):
    def build(picture):
        assert picture.last_seq == 9
        if isinstance(bad, Exception):
            raise bad
        return [NEW, bad]
    refused(code, put, trio, 31, build)
    assert events(trio) == SWEEP


@pytest.mark.parametrize("name", ["", ".lock"])
@pytest.mark.parametrize("kind", ["symlink", "folder", "pipe", "owner", "rights", "absent"])
def test_a_writer_refuses_a_file_that_is_not_ours(trio, tmp_path, monkeypatch, name, kind):
    target, me = trio.with_name(trio.name + name), os.geteuid()
    if kind == "rights":
        target.chmod(0)
    elif kind == "absent":
        trio = tmp_path / "absent" / trio.name
    elif kind == "owner":  # ``transact`` opens the lock first, then the ledger
        owners = iter([me + 1] if name else [me, me + 1])
        monkeypatch.setattr(w.os, "geteuid", lambda: next(owners))
    else:
        target.rename(tmp_path / "kept")
        {"folder": target.mkdir, "pipe": lambda: os.mkfifo(target),
         "symlink": lambda: target.symlink_to(tmp_path / "kept")}[kind]()
    refused("ledger_unreadable", put, trio, 2, pytest.fail)
    assert not (tmp_path / "absent").exists()


def test_the_name_the_mode_and_the_files_of_a_new_ledger(tmp_path):
    new, probe, other = (tmp_path / f"{name}.ndjson" for name in ("action_proposals", "action_probe", "other"))
    assert w.read(new, P) == al.fold(b"", P) and not list(tmp_path.glob("*.ndjson*"))
    assert put(new, 1).last_seq == put(probe, 1).last_seq == 0 and not new.exists() and not probe.exists()
    assert put(probe, 1, NEW).last_seq == 1 and b'"schema":"action_probe/2"' in probe.read_bytes()
    put(new, 1, NEW)
    assert {one.stat().st_mode & 0o777 for one in tmp_path.glob("*.ndjson*")} == {0o600}
    later = datetime(2027, 1, 2, tzinfo=timezone.utc)
    refused("ledger_damaged", lambda: w.transact(new, "proj-b", pytest.fail, now=later))
    refused(None, w.read, other, P)
    refused(None, put, other, 1)
