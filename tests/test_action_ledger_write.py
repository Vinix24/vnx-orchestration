"""action_ledger_write.read (ADR-118 decisions 1 and 7): under the shared lock, and only a file of our own."""
import fcntl
import multiprocessing
import os
import time
import traceback

import pytest
from test_action_ledger import P, al, lines, raw

import action_ledger_write as w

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
    newer = LINES[0].replace(b"action_proposal/1", b"action_proposal/2")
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
