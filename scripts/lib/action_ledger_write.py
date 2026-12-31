"""The one writer of the approval ledger (ADR-118 decisions 1, 5 and 7).

It never truncates and never tries again: a stop leaves nothing, whole lines, or a damaged line that every command
refuses. The reader itself checks new lines, so there is no second copy of a rule here."""
from __future__ import annotations

import fcntl
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping, Optional, Sequence

import action_ledger as al
from action_classes import ActionRefused

LOCK_WAIT_S, MAX_BACK_S = 10.0, 300
_SCHEMAS = {"action_proposals.ndjson": al.PROPOSAL, "action_probe.ndjson": al.PROBE}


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


def _open(path: Path, flags: int, mode: str, *, dir_fd: Optional[int] = None) -> BinaryIO:
    """A regular file of this user, or ``OSError``; never through a symlink and never waiting for a pipe."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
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


def _append(ledger: Path, payload: bytes) -> None:
    with _open(ledger, os.O_WRONLY | os.O_APPEND | os.O_CREAT, "ab") as handle:
        os.fchmod(handle.fileno(), 0o600)
        while payload:
            written = os.write(handle.fileno(), payload)
            if written <= 0:
                raise OSError("the write made no progress")
            payload = payload[written:]
        os.fsync(handle.fileno())
    folder = os.open(ledger.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def _aware(now: datetime) -> None:
    if now.utcoffset() is None:
        raise ValueError("now needs a time zone")


def _went_back(last_ts: Optional[str], now: datetime) -> bool:
    return last_ts is not None and (al._parse_ts(last_ts) - now).total_seconds() > MAX_BACK_S


def _stamp(last_ts: Optional[str], now: datetime) -> str:
    """Now as a ``ts``, never before the last one, so that a passed limit stays passed."""
    now = now.astimezone(timezone.utc).replace(microsecond=0)
    last = al._parse_ts(last_ts) if last_ts else now
    if _went_back(last_ts, now):
        raise ActionRefused("clock_went_back")
    return max(last, now).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sweep(picture: al.Fold, stamp: str) -> list[dict[str, Any]]:
    """At most one line per proposal, in the order of the ledger. A limit has passed when now equals it."""
    lines = []
    for own, one in picture.proposals.items():
        limits = (("expired", "clock_passed", ("open", "approved"), one.offered["expires_at"]),
                  ("approval_lapsed", "approval_lapsed", ("approved",), one.approval_expires_at),
                  ("lease_passed", "lease_passed", ("claimed",), one.lease_until))
        lines += [{"proposal_id": own, "event": event, "reason": reason} for event, reason, states, limit in limits
                  if one.state in states and limit is not None and limit <= stamp][:1]
    return lines


def _seen(ledger: Path) -> bytes:
    """The bytes under the shared lock. No ledger: none, and no file is made. No folder: a refusal."""
    _schema(ledger)
    if _tried("ledger_unreadable", _absent, ledger):
        return b""
    with _tried("ledger_unreadable", _lock, ledger, fcntl.LOCK_SH):
        return _tried("ledger_unreadable", _load, ledger)


def read(ledger: Path, project_id: str) -> al.Fold:
    """The picture of what ``_seen`` gives."""
    return al.fold(_seen(ledger), project_id, schema=_schema(ledger))


def _encoded(picture: al.Fold, own: Mapping[str, Any], lines: Sequence[Mapping]) -> bytes:
    return b"".join(_tried("transition_refused", al.encode, {"revision_of": None, **line, **own, "seq": seq},
                           own["schema"]) for seq, line in enumerate(lines, picture.last_seq + 1))


def at_now(ledger: Path, project_id: str, now: datetime) -> tuple[al.Fold, Optional[al.Fold]]:
    """The picture of the ledger, and the one that a sweep would give at ``now``; no line is written.

    The second is None when no clock can be judged: the first has a ``code``, or the clock went back."""
    _aware(now)
    data, schema = _seen(ledger), _schema(ledger)
    picture = al.fold(data, project_id, schema=schema)
    if picture.code or _went_back(picture.last_ts, now):
        return picture, None
    own = {"seq": 0, "schema": al.WRITTEN[schema], "project_id": project_id, "ts": _stamp(picture.last_ts, now)}
    swept = al.fold(data + _encoded(picture, own, _sweep(picture, own["ts"])), project_id, schema=schema)
    if swept.code:
        raise ActionRefused("transition_refused")
    return picture, swept


def transact(ledger: Path, project_id: str, build: Callable[[al.Fold], Sequence[Mapping]], *,
             now: datetime, wrote: Optional[list[Mapping]] = None) -> al.Fold:
    """Appends the lines of the sweep, then those of ``build``, and returns the picture after them.

    ``build`` gets the picture after the sweep. When it refuses, the lines of the sweep stay: they are true anyway.
    ``wrote`` gets the lines of this call once they are on disk, those of the sweep too."""
    schema = _schema(ledger)
    _aware(now)
    with _tried("ledger_unreadable", _lock, ledger, fcntl.LOCK_EX):
        data = _tried("ledger_unreadable", _load, ledger)
        picture = al.fold(data, project_id, schema=schema)
        if picture.code:
            raise ActionRefused(picture.code)
        own = {"seq": 0, "schema": al.WRITTEN[schema], "project_id": project_id, "ts": _stamp(picture.last_ts, now)}
        for make in (lambda before: _sweep(before, own["ts"]), build):
            lines = list(make(picture))
            if any(not isinstance(line, Mapping) or own.keys() & line.keys() or line.get("event") == "repaired"
                   for line in lines):
                raise ValueError("a line of build is a mapping without the fields of transact, and never a repair")
            new = _encoded(picture, own, lines)
            if new:
                after = al.fold(data + new, project_id, schema=schema)
                if after.code:
                    raise ActionRefused("transition_refused")
                _tried("write_failed", _append, ledger, new)
                data, picture = data + new, after
                if wrote is not None:
                    wrote.extend(lines)
        return picture
