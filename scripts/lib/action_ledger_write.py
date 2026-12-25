"""The files of the approval ledger (ADR-118 decisions 1 and 7): the lock, and the reading under it.

Here stands only ``read``; the one writer, ``transact``, comes in part 2. A file that is not ours or cannot be read is
a refusal and never an empty ledger."""
from __future__ import annotations

import fcntl
import os
import stat
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable

import action_ledger as al
from action_classes import ActionRefused

LOCK_WAIT_S = 10.0
_SCHEMAS = {"action_proposals.ndjson": "action_proposal/1", "action_probe.ndjson": "action_probe/1"}


def _tried(code: str, work: Callable[..., Any], *args: Any) -> Any:
    """The answer of ``work`` or a refusal with only the code."""
    try:
        return work(*args)
    except (OSError, ValueError):
        pass  # vnx-silent-except: refused on the next line, because the error may hold a path or a value
    raise ActionRefused(code)


def _schema(ledger: Path) -> str:
    if ledger.name not in _SCHEMAS:
        raise ValueError("the name of the file is not one of a ledger")
    return _SCHEMAS[ledger.name]


def _open(path: Path, flags: int, mode: str) -> BinaryIO:
    """A regular file of this user, or ``OSError``; never through a symlink and never waiting for a pipe."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        os.close(fd)
        raise OSError("not a regular file of this user")
    return os.fdopen(fd, mode, buffering=0)


def _lock(ledger: Path, mode: int) -> BinaryIO:
    """The lock file, held until the caller closes it."""
    handle = _open(ledger.with_name(ledger.name + ".lock"), os.O_RDWR | os.O_CREAT, "rb")
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(handle, mode | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            if time.monotonic() >= deadline:
                break
        time.sleep(0.02)
    handle.close()
    raise ActionRefused("lock_timeout")


def _load(ledger: Path) -> bytes:
    try:
        with _open(ledger, os.O_RDONLY, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return b""  # only a file that is not there is an empty ledger


def _absent(ledger: Path) -> bool:
    """No entry in a folder that is there. The content does not count: an empty file can have a writer at work."""
    try:
        os.lstat(ledger)
    except FileNotFoundError:
        return os.path.isdir(ledger.parent)
    return False


def read(ledger: Path, project_id: str) -> al.Fold:
    """The picture under the shared lock. No ledger: an empty one, and no file is made. No folder: a refusal."""
    _schema(ledger)
    if _tried("ledger_unreadable", _absent, ledger):
        return al.fold(b"", project_id)
    with _tried("ledger_unreadable", _lock, ledger, fcntl.LOCK_SH):
        return al.fold(_tried("ledger_unreadable", _load, ledger), project_id)
