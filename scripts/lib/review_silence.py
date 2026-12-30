"""A project that builds on without a review verdict gets one inbox point (OI-3660, ADR-076 amendment 2026-12-26).
``measure`` counts the builds since the last verdict and writes nothing; ``refresh`` also keeps the inbox point."""
from __future__ import annotations

import json
import re
import shlex
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

import operator_queue as oq
import review_rounds
from standing_grants import _setting  # the project row or the default: no environment, no global file

LIMIT, OFF, DEFAULT_LIMIT = "VNX_REVIEW_SILENCE_LIMIT", "VNX_REVIEW_SILENCE_OFF", 20
BRON, REF, OPENED_BY = 8, f"config:{OFF}", "review-silence"
BUILDS = frozenset({"01_code_generation", "03_refactoring", "05_debugging"})
_BLOCK, _MOST_BYTES, _WAIT_S = 2**20, 64 * 2**20, 0.2  # seconds for a locked settings store
_INBOX_WAIT_S = 2.0  # one budget per sync for the lock of the inbox, all points together (OI-3667)


def _lines_back(path: Path) -> Iterator[Optional[bytes]]:
    """The lines from the last to the first, one block at a time; a last ``None`` says that it stopped at the most."""
    with path.open("rb") as fh:
        at, rest, read = fh.seek(0, 2), b"", 0
        while at > 0 and read < _MOST_BYTES:
            step = min(_BLOCK, at)
            at, read = at - step, read + step
            fh.seek(at)
            rest, *lines = (fh.read(step) + rest).split(b"\n")
            yield from reversed(lines)
        yield rest if at == 0 else None


def _builds(path: Path, project_id: str, since: Optional[datetime]) -> Tuple[int, int, bool]:
    """``(builds after since, damaged lines, read far enough)``; no file is no builds, another failure raises."""
    seen, damaged, older = set(), 0, False  # older: the receipt read last is from before the verdict
    for raw in _lines_back(path) if path.exists() else ():
        if raw is None:
            return len(seen), damaged, older
        if not raw or (b'"dispatch_governed"' not in raw and raw.endswith(b"}")):
            continue
        try:
            if (one := json.loads(raw)).get("event_type") != "dispatch_governed":
                continue
            at, own, status = oq.parse_ts(one["timestamp"]), one["dispatch_id"], one["status"]
            if at is None or not oq._text(own) or not oq._text(status):
                raise ValueError("a field has no value")
        except (ValueError, KeyError, AttributeError):  # vnx-silent-except: counted, and the line names it
            damaged += not older
            continue
        older = since is not None and at < since  # for each receipt anew: they are not in order of time
        if (status == "success" and one.get("task_class") in BUILDS and one.get("project_id") in (None, "", project_id)
                and (since is None or at > since)):
            seen.add(own)
    return len(seen), damaged, True


def _governed(raw: bytes, project_id: str) -> Optional[Tuple[str, Optional[bool]]]:
    """``(dispatch, ended as a finished build)`` of one receipt line, ``None`` for the second when the line is damaged."""
    try:
        one = json.loads(raw)
        other = project_id and one.get("project_id") not in (None, "", project_id)  # an unknown own id excludes nothing
        if one.get("event_type") != "dispatch_governed" or other:
            return None
        if not oq._text(one["dispatch_id"]) or not oq._text(one["status"]):
            raise ValueError("a field has no value")
        return one["dispatch_id"], one["status"] == "success" and one.get("task_class") in BUILDS
    except (ValueError, KeyError, TypeError, AttributeError):  # vnx-silent-except: the named dispatch stays undecided
        named = re.search(rb'"dispatch_id"\s*:\s*"([^"]+)"', raw)
        return (named.group(1).decode("utf-8", "replace"), None) if named else None


class BuildReceipts:
    """Which dispatches ended as a finished build, by their last receipt; read at most once, and only when asked."""

    def __init__(self, path: Path, project_id: str) -> None:
        self._path, self._project_id = path, project_id
        self._known: set = set()
        self._read: Optional[Tuple[Dict[str, Optional[bool]], bool, Optional[OSError]]] = None

    def known(self, dispatch_id: str) -> None:
        """The record of this dispatch already says so: the receipts are not asked again."""
        self._known.add(dispatch_id)

    def ended_as_build(self, dispatch_id: str) -> Optional[bool]:
        """``None`` when the receipts give no answer; an unreadable file raises OSError. No receipt is ``False``."""
        if dispatch_id in self._known:
            return True
        self._read = self._read or self._scan()
        last, whole, failure = self._read
        if failure is not None:
            raise failure
        return last[dispatch_id] if dispatch_id in last else (False if whole else None)

    def _scan(self) -> Tuple[Dict[str, Optional[bool]], bool, Optional[OSError]]:
        last: Dict[str, Optional[bool]] = {}
        try:
            for raw in _lines_back(self._path) if self._path.exists() else ():
                if raw is None:
                    return last, False, None
                if raw and (b'"dispatch_governed"' in raw or not raw.endswith(b"}")) and (one := _governed(raw, self._project_id)):
                    last.setdefault(*one)  # from the back: the first one met is the last one written
        except OSError as exc:  # vnx-silent-except: kept, and raised to each caller
            return last, False, exc
        return last, True, None


def _last_verdict(state_dir: Path, project_id: str, now: datetime) -> Tuple[Optional[Dict[str, Any]], int]:
    """The newest verdict, and how many lines give no answer; an unreadable ledger raises OSError."""
    ledger = review_rounds.read_ledger(review_rounds.ledger_path(state_dir / "review_gates"))
    mine = [(oq.parse_ts(one.recorded_at), n, one) for n, one in enumerate(ledger.lines) if one.project_id in ("", project_id)
            and "ci_gate" not in (one.seat, one.reviewer) and not one.reanchored_from]
    dated = [entry for entry in mine if entry[0] is not None and entry[0] <= now]  # one of the future proves nothing
    one = max(dated)[2] if dated else None  # the number decides between two of the same second
    return (one and {"at": one.recorded_at, "seat": one.seat, "pr": one.pr_number, "verdict": one.verdict},
            len(ledger.bad) + len(mine) - len(dated))


def _off(text: str, now: datetime) -> Tuple[Optional[datetime], str, str]:
    """``(last day off, reason, why it does not count)``; a day in the past is given back with its why."""
    day, _, reason = " ".join(text.split()).partition(" ")
    until = oq.parse_ts(f"{day}T00:00:00Z") if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) else None
    if until and reason:
        return until, reason[:80], "" if until > now - timedelta(days=1) else f"{day} is in the past"
    return None, "", "" if not text else "it has no reason" if until else "it does not start with a date that exists"


def measure(project_id: str, state_dir: Path, *, now: datetime, receipts: Optional[Path] = None) -> Dict[str, Any]:
    """The state of the reviews at ``now``; writes nothing. A source that gives no answer is ``unmeasured``."""
    ended, off = None, _setting(OFF, project_id, state_dir, _WAIT_S)
    text = _setting(LIMIT, project_id, state_dir, _WAIT_S) if off is not None else str(DEFAULT_LIMIT)
    limit = int(text) if (counts := re.fullmatch(r"[1-9][0-9]?|100", text or "")) else DEFAULT_LIMIT
    notes = "" if counts else f"; {LIMIT} does not count: it is no whole number from 1 to 100"
    until, reason, why = _off(off or "", now)
    if why:
        until, reason, ended, notes = None, "", until and until + timedelta(days=1), f"{notes}; {OFF} does not count: {why}"
    state = {"status": "unmeasured", "builds": None, "limit": limit, "last_verdict": None, "since": None,
             "off_until": until and str(until.date()), "off_reason": reason or None}
    try:
        if off is None:
            raise OSError("the settings cannot be read")
        last, bad = _last_verdict(state_dir, project_id, now)
        at = oq.parse_ts(last["at"]) if last else None
        count, damaged, whole = _builds(receipts or state_dir / "t0_receipts.ndjson", project_id, at)
    except (OSError, ValueError) as exc:
        return {**state, "line": f"reviews: unmeasured ({type(exc).__name__}: {exc})"[:300] + notes}
    since = max((one for one in (at, ended) if one), default=None)  # where a silence starts
    state.update(builds=count, last_verdict=last, since=since and since.isoformat())
    notes += f"; damaged lines: {bad} in the round ledger, {damaged} in the receipts" if bad or damaged else ""
    many = f"{'' if whole else 'at least '}{count} build{'' if count == 1 else 's'}"
    what = f"since the last verdict ({last['seat']}, PR {last['pr']}, {last['at']})" if last else "and never a verdict"
    status = "off" if until else "silent" if count >= limit else "ok" if whole and count + damaged < limit else "unmeasured"
    text = f"signal off until {state['off_until']}, {reason}; {many} without a verdict" if until else f"{many} {what}, limit {limit}"
    return {**state, "status": status, "line": f"reviews: {'unmeasured, ' * (status == 'unmeasured')}{text}{notes}"}


def sync_inbox(project_id: str, state_dir: Path, state: Dict[str, Any], now: datetime) -> None:
    """While the reviews are ``silent`` there is one open point, whatever closed the last one; one of an older silence closes.
    A lock that is not free within the budget raises TimeoutError."""
    lines, last = oq.read_lines(project_id, state_dir=state_dir), state["last_verdict"]
    where = {"now": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "state_dir": state_dir, "deadline": time.monotonic() + _INBOX_WAIT_S}
    own = {one["point_id"] for one in lines if one["kind"] == "opened" and one["opened_by"] == OPENED_BY}
    same = [one for one in oq._fold(lines).values() if (one["bron"], one["ref"]) == (BRON, REF)]
    for point in (one for one in same if one["point_id"] in own and one["state"] == "open"):
        if state["status"] == "silent" and oq.parse_ts(point["asked_at"]) >= oq.parse_ts(state["since"] or point["asked_at"]):
            return  # this silence has its open point
        outcome, proof = "vervallen", f"signal off until {state['off_until']}" if state["status"] == "off" else state["line"]
        if last and oq.parse_ts(last["at"]) >= oq.parse_ts(point["asked_at"]):
            outcome, proof = "beantwoord", f"verdict {last['verdict']} of {last['seat']} on PR {last['pr']}, {last['at']}"
        oq.close_point(project_id, point["point_id"], uitkomst=outcome, bewijs=proof, beantwoord_door=OPENED_BY, **where)
    if state["status"] == "silent":
        seen = f"the last was {last['seat']} on PR {last['pr']}, {last['at']}" if last else "there never was one"
        oq.open_point(project_id, bron=BRON, ref=REF, opened_by=OPENED_BY, revisie=max((p["revisie"] for p in same), default=0) + 1, **where,
                      vraag=f"{state['builds']} builds without a review verdict; {seen}. Get the reviews running or switch the signal off."[:200],
                      sluit_bij="a review verdict, or a date and a reason in the setting", kopieerblok=f"vnx config set {OFF} "
                      f"'<YYYY-MM-DD> <reason>' --project-id {shlex.quote(project_id)} --approval-id '<approval id>' --reason '<reason>'")


def refresh(project_id: str, state_dir: Path, *, now: datetime, receipts: Optional[Path] = None) -> Dict[str, Any]:
    """``measure`` and then the inbox; an inbox that cannot be written stands in the line, the count stays."""
    state = measure(project_id, state_dir, now=now, receipts=receipts)
    try:
        if state["status"] != "unmeasured":
            sync_inbox(project_id, state_dir, state, now)
    except (oq.QueueRefused, oq.QueueUnreadable, OSError) as exc:
        state["line"] += f"; the inbox is not up to date ({type(exc).__name__})"
    return state
