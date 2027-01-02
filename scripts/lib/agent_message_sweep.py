"""``vnx msg sweep`` (ADR-115, MSG-3b): ring again, report to the operator once, stamp the round. No model.

A round rings a role once: it collects what is due, claims it all and then rings.
The claim is written before the bell, so one attempt has one ringer. The report point is opened before the
``report`` line; its id follows from message, reason and count, so a repeat after a crash gives the same point.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import agent_messages as am
import config_registry
import operator_queue as oq
import operator_queue_ask as qa
from project_root import resolve_central_data_dir

LAG_S = 60  # a release written while this round waited for the lock is that much "later" than ``now``, not in the future
MAX_ATTEMPTS = 3  # the ledger refuses a fourth attempt: one by send, two by sweep
_DETAILS = ("none", "command_failed", "command_missing", "timeout", "bell_unwritable", "listener_gone")


def runner_is_fresh(fold: am.Fold, *, now: datetime, fresh_s: int) -> bool:
    """True only on a readable stamp of a scheduled sweep, not in the future and at most ``fresh_s`` old."""
    stamp = getattr(fold, "last_runner_sweep", None)
    if not isinstance(stamp, datetime) or stamp.tzinfo is None:
        return False
    return 0 <= (now - stamp).total_seconds() <= fresh_s


def _setting(key: str) -> str:
    value, source = config_registry.resolve_with_source(key, strict_resolver=True)
    if source in config_registry.ERROR_SOURCES or value is None:
        raise am.Refused("config_invalid", f"{key}: {source}")
    return value.strip()


def _number(key: str) -> int:
    value = _setting(key)
    if not re.fullmatch(r"[0-9]{1,9}", value):
        raise am.Refused("config_invalid", key)
    return int(value)


def _switch(key: str) -> bool:
    value = _setting(key).lower()
    if value not in ("0", "1", "true", "false", "yes", "no", "on", "off"):
        raise am.Refused("config_invalid", key)
    return value in ("1", "true", "yes", "on")


def _line_times(directory: Path) -> Dict[str, datetime]:
    """``event_id`` -> ``ts`` from a read-only pass; a line that cannot be read gives no time."""
    try:
        fd = os.open(Path(directory) / am.LEDGER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise am.LedgerUnreadable("", f"{directory}: {type(exc).__name__}") from exc
    times: Dict[str, datetime] = {}
    for raw in data.split(b"\n"):
        try:
            line = json.loads(raw.decode("utf-8"))
            stamp = oq.parse_ts(line["ts"])
            if stamp is not None:
                times[line["event_id"]] = stamp
        except (ValueError, KeyError, TypeError, RecursionError):  # vnx-silent-except: no time; a user of it reports that
            continue
    return times


def _age(times: Mapping[str, datetime], event_id: Optional[str], now: datetime) -> Optional[float]:
    """Seconds since that line; None when unknown. A time in the future counts as overdue (ADR-115)."""
    stamp = times.get(event_id)
    if stamp is None:
        return None
    seconds = (now - stamp).total_seconds()
    return seconds if seconds >= 0 else float("inf")


def _left_behind(fold: am.Fold, role: str, now: datetime, return_s: int) -> List[dict]:
    """The transitions to ``unknown`` of a role whose last line is a release of more than ``return_s`` ago. A time that
    cannot be read or lies in the future counts as too old."""
    import agent_message_roles
    last = fold.last_line.get(role)
    if last is None or last.action != "released":
        return []
    stamp = oq.parse_ts(last.ts)
    if stamp is not None and -LAG_S <= (now - stamp).total_seconds() <= return_s:
        return []
    return agent_message_roles.to_unknown(fold, role, "release")


class _Round:
    def __init__(self, directory: Path, now: datetime) -> None:
        self.directory, self.now = Path(directory), now
        self.rung, self.reported = 0, 0
        self.errors: List[str] = []
        self.due: Dict[str, List[Tuple[str, str, int]]] = {}  # role -> (message, about, attempt)
        self.fold = am.read_fold(self.directory)
        self.times = _line_times(self.directory)

    def nobody_came_back(self, return_s: int) -> None:
        """One transaction per role. The fold of this round only picks the roles; the fold under the lock decides."""
        for role in sorted(self.fold.last_line):
            if _left_behind(self.fold, role, self.now, return_s):
                self.fold = am.transact(self.directory, lambda fold: _left_behind(fold, role, self.now, return_s),
                                        now=self.now)[0]
                self.times = _line_times(self.directory)

    def ring_due(self) -> None:
        for role in sorted(self.due):
            self._ring_role(role, self.due[role])

    def _ring_role(self, role: str, due: List[Tuple[str, str, int]]) -> None:
        """All claims first, then one ring whose result is recorded on each of them."""
        claims = []
        for mid, about, attempt in due:
            try:
                claim = am.claim_ring(self.directory, mid, about, attempt, role, now=self.now)
            except am.Refused as exc:
                self.errors.append(f"{mid}: {exc.code}")
                continue
            if claim is not None:
                claims.append((mid, claim))
        if not claims:
            return
        outcome, detail, fault = self._bell(role)
        if fault:
            self.errors.append(f"{role}: {fault}, {len(claims)} message(s)")
        self.rung += outcome == "unverified"
        for mid, claim in claims:
            try:
                am.record_ring(self.directory, mid, claim, outcome, detail, now=self.now)
            except am.Refused as exc:
                self.errors.append(f"{mid}: {exc.code}")

    def _bell(self, role: str) -> Tuple[str, str, Optional[str]]:
        """(outcome, detail, fault); a fault means the attempt failed. The claims stay used."""
        try:
            import agent_message_bell
            outcome, detail = agent_message_bell.ring(self.directory, self.fold.listeners[role])
            if outcome not in ("failed", "unverified") or detail not in _DETAILS:
                raise ValueError("the bell gave an answer outside the contract")
        except ImportError:
            return "failed", "command_missing", "no bell module"
        except Exception as exc:  # the failure is in the ledger and in errors
            return "failed", "command_failed", f"bell failed ({type(exc).__name__})"
        return outcome, detail, None

    def unanswered(self, message: am.Message, bell: bool, after_s: int, max_attempt: int) -> None:
        """A request or blocker still ``new``: the next ring when due, else the report after the last wait."""
        mine = {key[2]: claim for key, claim in self.fold.claims.items()
                if key[:2] == (message.message_id, message.state_about)}
        highest = max(mine, default=1)
        age = _age(self.times, mine.get(highest, message.state_about), self.now)
        if age is None:
            self.errors.append(f"{message.message_id}: age unknown")
        elif bell and highest < max_attempt and message.to_role in self.fold.listeners:
            if age >= after_s:
                self.due.setdefault(message.to_role, []).append((message.message_id, message.state_about, highest + 1))
        elif age >= (max(max_attempt - highest, 0) + 1) * after_s:
            self.report(message, "no_ack", message.occurrences.get("new", 1),
                        _age(self.times, message.state_about, self.now))

    def stale(self, message: am.Message, stale_s: int) -> None:
        age = _age(self.times, message.state_about, self.now)
        if age is None:
            self.errors.append(f"{message.message_id}: age unknown")
        elif age > stale_s:
            # counted on ``taken``: taken to waiting is the same stay, so it gives no second point
            self.report(message, "stale", message.occurrences.get("taken", 1), age)

    def report(self, message: am.Message, reason: str, occurrence: int, age: Optional[float]) -> None:
        mid = message.message_id
        if (mid, reason, occurrence) in self.fold.reports:
            return
        if message.from_role is None:
            self.errors.append(f"{mid}: {reason}, but its sent line is lost, so no project to report to")
            return
        try:
            project = _store_of(message)
            if project is None:
                self.errors.append(f"{mid}: {reason}, but neither sender nor receiver has a store")
                return
            _open_point(project, message, reason, occurrence, age)
        except (OSError, ValueError) as exc:  # no report line, so the next round tries again
            self.errors.append(f"{mid}: {reason}, the point was not opened ({type(exc).__name__})")
            return
        line = {"message_id": mid, "event": "report", "project_id": message.project_id, "reason": reason,
                "occurrence": occurrence, "point_ref": f"msg:{mid}:{reason}"}
        written = am.transact(self.directory, lambda fold: [] if (mid, reason, occurrence) in fold.reports else [line],
                              now=self.now)[1]
        self.reported += len(written)

    def message(self, message: am.Message, bell: bool, after_s: int, max_attempt: int, stale_s: int) -> None:
        mid = message.message_id
        for about in message.outcomes_unseen:  # decision 11: an outcome nobody claimed a ring for
            if bell and message.from_role in self.fold.listeners and (mid, about, 1) not in self.fold.claims:
                self.due.setdefault(message.from_role, []).append((mid, about, 1))
        if message.state == "unknown":
            age = _age(self.times, message.state_about, self.now)
            self.report(message, "unknown", message.occurrences.get("unknown", 1), age)
        elif message.kind in am.RINGING and message.state == "new":
            self.unanswered(message, bell, after_s, max_attempt)
        elif message.kind in am.RINGING and message.state in ("taken", "waiting"):
            self.stale(message, stale_s)


def _store_of(message: am.Message) -> Optional[str]:
    """The sender's project when it has a store, else the receiver's, else None. Never makes a store."""
    for role in (message.from_role, message.to_role):
        project = role.split("/")[0]
        try:
            os.stat(resolve_central_data_dir(project) / "state")
        except FileNotFoundError:
            continue  # any other OSError is not "no store" and reaches the caller
        return project
    return None


def _open_point(project: str, message: am.Message, reason: str, occurrence: int, age: Optional[float]) -> None:
    """Id, roles, kind and age; never a body. An existing point is left as it is."""
    old = "unknown" if age is None or age == float("inf") else f"{int(age // 60)} min"
    text = (f"{reason}: {message.kind} {message.message_id} from {message.from_role} "
            f"to {message.to_role}, age {old}")
    oq.open_point(project, bron=qa.BRON["besluit"], ref=f"msg:{message.message_id}:{reason}", revisie=occurrence,
                  vraag=text[:200], sluit_bij="the message leaves this state", kopieerblok="vnx msg status",
                  opened_by="msg-sweep")


def sweep(directory: Path, *, runner: Optional[str], now: datetime) -> Dict[str, Any]:
    """One round: ``{"rung", "reported", "errors"}``; ``rung`` counts rings, not messages. ``runner`` names a scheduled runner, None an ordinary call.

    With messages off it only writes its stamp and, when needed, the ``switch`` line for off. An unreadable or
    unwritable ledger raises; a failure of one message is named in ``errors``.
    """
    enabled = _switch("VNX_MSG_ENABLED")
    round_ = _Round(directory, now)
    if enabled:
        bell = _switch("VNX_MSG_DOORBELL")
        after_s = _number("VNX_MSG_RING_AFTER_S")
        max_attempt = min(1 + _number("VNX_MSG_RING_RETRIES"), MAX_ATTEMPTS)
        stale_s = _number("VNX_MSG_STALE_H") * 3600
        round_.nobody_came_back(_number("VNX_MSG_RETURN_S"))
        for message in round_.fold.messages.values():
            try:
                round_.message(message, bell, after_s, max_attempt, stale_s)
            except am.Refused as exc:
                round_.errors.append(f"{message.message_id}: {exc.code}")
        round_.ring_due()
    stamp = {"message_id": None, "event": "sweep", "project_id": None, "runner": runner or None,
             "rung": round_.rung, "reported": round_.reported}
    off = {"message_id": None, "event": "switch", "project_id": None, "state": "off"}
    am.transact(round_.directory, lambda fold: [stamp] + ([off] if fold.switched_on and not enabled else []), now=now)
    return {"rung": round_.rung, "reported": round_.reported, "errors": round_.errors}
