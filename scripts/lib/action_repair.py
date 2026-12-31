"""``repair``: the way on after a damaged ledger, and it never frees a claim (ADR-118 decision 7).

It removes and rewrites nothing: one ``repaired`` line names the damage and the proposals that become ``unknown``.
The lock, the file, the append and the clock are those of ``action_ledger_write``; the reader checks the line."""
from __future__ import annotations

import fcntl
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence, Tuple

import action_ledger as al
import action_ledger_write as w
from action_classes import ActionRefused


@dataclass(frozen=True)
class Repair:
    before: al.Fold  # the picture that the line answers, with the damage
    fold: al.Fold  # the picture after the line
    unknown: Tuple[str, ...]  # the proposals that became unknown


def _asked(basis: str, now: datetime) -> None:
    if basis not in ("damaged", "restored", "clock"):
        raise ValueError("the basis is damaged, restored or clock")
    w._aware(now)


def _ids(picture: al.Fold, basis: str) -> Tuple[str, ...]:
    waiting = [own for own, one in picture.proposals.items() if one.state in al._WAITING and basis != "damaged"]
    return tuple(sorted({*picture.lost, *waiting}))


def _time(picture: al.Fold, basis: str, now: datetime) -> str:
    """The ``ts`` of the line, or the refusal."""
    if picture.code not in (None, "ledger_damaged"):
        raise ActionRefused(picture.code)
    if basis == "clock":
        stamp, needed = w._stamp(None, now), w._went_back(picture.last_ts, now)
    else:  # a file cut off at the end of a line looks whole, so ``restored`` is always needed
        stamp, needed = w._stamp(picture.last_ts, now), basis == "restored" or picture.code is not None
    if not needed:
        raise ActionRefused("nothing_to_repair")
    return stamp


def _made(data: bytes, schema: str, project_id: str, basis: str, now: datetime) -> Tuple[bytes, Repair]:
    """The bytes to append, a closing of a half last line included, and the answer after them."""
    closing = b"#\n" if data and not data.endswith(b"\n") else b""
    before = al.fold(data + closing, project_id, schema=schema)
    stamp, unknown, form = _time(before, basis, now), _ids(before, basis), al.WRITTEN[schema]
    new = closing + w._tried("internal_error", al.encode, {
        "proposal_id": None, "event": "repaired", "revision_of": None, "seq": before.last_seq + 1, "schema": form,
        "project_id": project_id, "ts": stamp, "basis": basis, "missing_seq": before.missing, "unknown": unknown,
        "damaged": [{"offset": d.offset, "length": d.length, "sha256": d.sha256} for d in before.damaged]}, form)
    after = al.fold(data + new, project_id, schema=schema)
    # Against ``before``: a proposal can be ``unknown`` since this same second without this line.
    turned = {own: one for own, one in after.proposals.items() if one != before.proposals.get(own)}
    if after.code is not None or turned.keys() != set(unknown) \
            or any((one.state, one.state_since) != ("unknown", stamp) for one in turned.values()):
        raise ActionRefused("internal_error")
    return new, Repair(before, after, unknown)


def plan(ledger: Path, project_id: str, *, basis: str, now: datetime) -> Repair:
    """What ``repair`` would do now, or its refusal. It writes nothing."""
    _asked(basis, now)
    return _made(w._seen(ledger), w._schema(ledger), project_id, basis, now)[1]


def repair(ledger: Path, project_id: str, *, basis: str, expected: Sequence[str], now: datetime) -> Repair:
    """Appends the ``repaired`` line when its ids are the ``expected`` ones, in whatever order."""
    _asked(basis, now)
    schema = w._schema(ledger)
    if basis != "restored" and w._tried("ledger_unreadable", w._absent, ledger):
        raise ActionRefused("nothing_to_repair")  # before the lock, which would make its file
    with w._tried("ledger_unreadable", w._lock, ledger, fcntl.LOCK_EX):
        data = w._tried("ledger_unreadable", w._load, ledger)
        new, answer = _made(data, schema, project_id, basis, now)
        if sorted(expected) != list(answer.unknown):
            raise ActionRefused("confirmation_differs")
        w._tried("write_failed", w._append, ledger, new)
        return answer
