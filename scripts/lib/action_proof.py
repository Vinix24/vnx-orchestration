"""The proof of one process (ADR-123): the daily check (13), the report of who decided and helped (15), the days (12, 14)."""
from __future__ import annotations

import contextlib
import itertools
import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

import action_content
import action_ledger as al
import action_ledger_write as w
import action_resolve
import action_settings
import operator_queue as oq
from action_classes import ActionRefused
from action_offer import _form, _need
from action_output import masked

_FORM = {n: al.DAY_CHECKED[n] for n in ("day", "ran", "items_in", "items_offered", "items_incomplete", "items_no_action")}
FAST_S, MIN_CHAINS, DAYS = 10, 30, 14  # constants: another number is a change of ADR-123
_COUNTED = ("approved_fast", "dropped", "withdrawn", "expired", "replaced", "changed_after_execution")
_REASONS = ("box_off", "box_unknown", "ledger_unreadable", "probe_unreadable", "check_missing", "check_failed",
            "items_unexplained", "process_not_run", "answer_missing")  # the order of decision 12


def parse(data: bytes) -> Dict[str, Any]:
    """One JSON object that may hold numbers; no key twice at any level, no ``NaN`` and no ``Infinity``."""
    value = None
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=action_content._object, parse_constant=int)
    except (ValueError, RecursionError, ActionRefused):  # int("NaN") is a ValueError
        pass  # vnx-silent-except: refused on the next line, because the error of the parser may hold the input
    _need(isinstance(value, dict), "input_invalid")
    return value


def _on_all_day(state_dir: Path, project_id: str, day: str) -> bool:
    """An error when the past of the switch cannot be told."""
    db, own = (Path(state_dir) / "runtime_coordination.db").absolute(), (project_id, "VNX_BUSINESS")
    with contextlib.closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")  # both tables as they were at one moment
        rows = conn.execute("SELECT * FROM project_config_audit WHERE project_id = ? AND config_key = ? ORDER BY id",
                            own).fetchall()
        current = conn.execute("SELECT config_value, approval_id FROM project_config WHERE project_id = ? "
                               "AND config_key = ?", own).fetchone()
    start = datetime.strptime(day, "%Y-%m-%d")
    on, stands, last = False, None, None  # without a row the switch is its default, off
    for row in rows:
        at = datetime.strptime(row["changed_at"], "%Y-%m-%dT%H:%M:%S.%fZ")  # the one form that the store writes
        if row["operation"] not in ("set", "unset") or (last is not None and at < last):
            raise ValueError("a row that cannot be judged")
        if at > start and row["old_value"] != (stands[0] if stands else None):
            raise ValueError("a row is missing before this one")
        stands, last = None if row["operation"] == "unset" else (row["new_value"], row["approval_id"]), at
        if at < start + timedelta(days=1):
            approved = stands is not None and isinstance(stands[1], str) and bool(stands[1].strip())
            on = approved and stands[0] == "on" and (on or at <= start)  # once off within the day stays off
    if stands != (None if current is None else tuple(current)):
        raise ValueError("the rows do not lead to the value of now")
    return on


def box(state_dir: Path, project_id: str, day: str) -> str:
    """Was ``VNX_BUSINESS`` ``on`` for the whole UTC ``day``: ``on``, ``not_on`` or ``unknown``. It writes nothing."""
    try:
        return "on" if _on_all_day(state_dir, project_id, day) else "not_on"
    except (sqlite3.Error, ValueError, TypeError, IndexError):  # IndexError: a column is not there
        return "unknown"  # a word of its own in the ledger, and the report breaks the day on it


def check(data: Any, *, project_id: str, state_dir: Path, now: datetime,
          stands: Optional[List[Mapping[str, Any]]] = None) -> bool:
    """Writes the check of yesterday. True when the same one stands already; another one is refused.

    ``stands`` gets the line that holds for the day, the earlier one for a repeated check."""
    w._aware(now)
    _form(data, _FORM)
    for name in ("items_offered", "items_incomplete", "items_no_action"):
        _need(data[name] <= data["items_in"], "input_invalid", name)
    yesterday = now.astimezone(timezone.utc).date() - timedelta(days=1)
    _need(data["day"] == yesterday.isoformat(), "day_not_open")
    line = {"proposal_id": None, "event": "day_checked", **data, "box": box(state_dir, project_id, data["day"])}
    earlier: List[Mapping[str, Any]] = []

    def build(picture: al.Fold) -> List[Mapping[str, Any]]:
        earlier.extend(one for one in picture.lines if one["event"] == "day_checked" and one["day"] == data["day"])
        _need(all(one.get(name) == data[name] for one in earlier for name in _FORM), "already_checked")
        return [] if earlier else [line]

    w.transact(Path(state_dir) / "action_proposals.ndjson", project_id, build, now=now)
    if stands is not None:
        stands.extend(earlier or [line])
    return bool(earlier)


@dataclass
class _Seen:
    """What the lines say about one proposal."""
    steered_by: Set[str] = field(default_factory=set)
    unsure: bool = False  # a steering fact may be there that nobody can read
    decided: bool = False  # a decision of a person stands
    opened: Optional[str] = None  # when it became ``open``, as far as the lines tell
    first: Optional[Tuple[int, Optional[int]]] = None  # the first decision: its ``seq``, and the seconds since ``opened``
    between: Tuple[str, str] = ("", "")  # only for a lost offer: it was written after the first and before the second
    counts: Counter = field(default_factory=Counter)


def _unread(picture: al.Fold) -> Dict[int, Tuple[str, str]]:
    """By the ``seq`` of a ``repaired`` line: between which two moments a line was lost. ``--clock`` can turn them around.
    Damage of now stands at 0 and has no end. An empty text comes before every moment."""
    found, seq, ts, gap = {}, 0, "", None
    for line in picture.lines:
        gap = ts if gap is None and line["seq"] != seq + 1 else gap  # the last good line before the first lost one
        if line["event"] == "repaired":
            around = (ts, line["ts"], ts if gap is None else gap)
            found[line["seq"]], gap = (min(around), max(around)), None
        seq, ts = line["seq"], line["ts"]
    return found if picture.code is None else {**found, 0: (ts if gap is None else min(ts, gap), "9999-12-31")}


def _walk(picture: al.Fold) -> Dict[str, _Seen]:
    """The lines once, in their order. Who a ``repaired`` line names may have lost a line of each kind."""
    seen: Dict[str, _Seen] = {own: _Seen() for own in picture.proposals}
    unread, taken = _unread(picture), None
    for line in picture.lines:
        event, one = line["event"], seen.get(line["proposal_id"])
        sha = picture.proposals[line["proposal_id"]].offered["content_sha256"] if one else None  # None: it was lost
        if event in ("approved", "rejected", "resolved"):
            taken = one.opened and int((al._parse_ts(line["ts"]) - al._parse_ts(one.opened)).total_seconds())
            one.decided, one.first = True, one.first or (line["seq"], taken)
        if event == "repaired":
            for lost in map(seen.__getitem__, line["unknown"]):
                lost.unsure, lost.decided, lost.opened, lost.between = True, False, None, unread[line["seq"]]
        elif event == "offered":
            one.opened, one.unsure = (line["ts"] if line["state"] == "open" else None), line["reason"] == "offer_lost"
        elif event == "approved":
            one.counts.update([line["method"]] + ["approved_fast"] * (taken is not None and taken <= FAST_S))
            one.opened = line["approval_expires_at"]  # a lapse opens it again then; after a void nobody can approve it
        elif event == "rejected":
            choice = line.get("follow_up", "not known")  # a line of the first form has no such field
            one.unsure |= choice == "not known"
            one.steered_by |= {"revise"} & {choice}
            one.counts[{"drop": "dropped", None: "withdrawn"}.get(choice, choice)] += 1
        elif event == "resolved" and line["state"] == "done_by_hand" and line["final_sha256"] != sha:
            known = sha is not None and line["final_sha256"] != "not_readable"
            one.steered_by |= {"changed_by_hand"} if known else set()
            one.unsure |= not known
        elif event in ("approval_voided", "approval_lapsed"):
            one.decided = False
        elif event == "expired" or event == "observed" and line["final_sha256"] != sha:
            one.counts["expired" if event == "expired" else "changed_after_execution"] = 1
    return seen


def _answers(own: str, one: al.Proposal, decided: bool) -> Dict[str, str]:
    """The four answers of decision 9. Only a value that has the form of the ledger is ``present``."""
    offered, producer = one.offered, one.offered["producer"] or {}  # of a lost offer: each value is missing then
    by_rule = al._WORD(offered["class"]) and al._SHA(offered["register_sha256"])
    who = {"operator": decided or one.state == "expired" and one.reason in ("clock_passed", "superseded"),
           "log": by_rule, "rule": by_rule}.get(offered["gate"], False)
    found = {"who": who, "model": al._REF(producer.get("provider")) and al._MODEL(producer.get("model")),
             "account": al._REF(producer.get("account")), "reason": al._REF(offered["trigger_ref"])}
    return {"proposal_id": own, **{name: "present" if there is True else "missing" for name, there in found.items()}}


def _chain(chain_id: str, members: Mapping[str, al.Proposal], seen: Mapping[str, _Seen], asked: Optional[Set[str]],
           limit: int) -> Dict[str, Any]:
    facts, last = [seen[own] for own in members], list(members.values())[-1]
    found = set().union(*(one.steered_by for one in facts), ["question"] if (asked or set()) & members.keys() else [])
    rounds = None if any(one.offered["ts"] is None for one in members.values()) else len(members)
    ended = last.state == "done_by_hand" or (last.state, last.follow_up) == ("rejected", "drop")
    unknown = last.reason == "ledger_repaired" or ended and rounds is None
    return {"chain_id": chain_id, "started_at": next(iter(members.values())).offered["ts"],
            "steered": True if found else None if asked is None or any(one.unsure for one in facts) else False,
            "steered_by": [name for name in ("revise", "changed_by_hand", "question") if name in found],
            "rounds": rounds, "state": last.state, "escalated": None if unknown else ended and rounds - 1 >= limit,
            "open_to_decision_s": min((one.first for one in facts if one.first), default=(0, None))[1],
            "answers": [_answers(own, one, seen[own].decided) for own, one in members.items()]}


def _unanswered(one: Mapping[str, Any], members: Mapping[str, al.Proposal]) -> bool:
    """The chain has ended (decision 8), and one of its proposals misses an answer."""
    # A rejection of the first form is ``not known`` in ``_walk``; here it counts as ended, which can only break a day.
    ended = one["state"] in ("executed", "done_by_hand", "dead_letter", "expired") \
        or one["state"] == "rejected" and list(members.values())[-1].follow_up != "revise"
    return ended and any(value != "present" for own in one["answers"] for name, value in own.items() if name != "proposal_id")


class _Days:
    """Judges each day on one picture (decisions 12 and 14)."""

    def __init__(self, picture: al.Fold, unanswered: List[Tuple[str, str]], project_id: str, state_dir: Path,
                 now: datetime) -> None:
        self.checks, self.accepted = ({line["day"]: line for line in reversed(picture.lines) if line["event"] == event}
                                      for event in ("day_checked", "day_accepted"))  # reversed: the first stands
        self.today, self.unanswered = now.astimezone(timezone.utc).date(), unanswered
        self.lost, self.probe_lost = list(_unread(picture).values()), [("", "9999-12-31")]
        self.probes: Dict[str, Set[str]] = {}
        try:
            probe = w.read(Path(state_dir) / "action_probe.ndjson", project_id)
        except ActionRefused as error:
            if error.code != "ledger_unreadable":  # a lock that is held says nothing of a day, so there is no answer
                raise
            return  # every day is ``probe_unreadable``
        self.probe_lost = list(_unread(probe).values())
        for line in probe.lines:
            if line["event"] == "probe_result":
                self.probes.setdefault(line["day"], set()).add(line["result"])

    def _reasons(self, day: str, check: Optional[Mapping[str, Any]]) -> List[str]:
        def within(parts: List[Tuple[str, str]]) -> bool:
            return any(early[:10] <= day <= late[:10] for early, late in parts)
        found = {"ledger_unreadable": within(self.lost), "probe_unreadable": within(self.probe_lost),
                 "check_missing": check is None, "answer_missing": within(self.unanswered)}
        if check is not None:
            rest = check.get("items_no_action")  # None: a line from before the field, and unknown is never good
            told = rest if rest is None else check["items_offered"] + check["items_incomplete"] + rest
            found.update(box_off=check["box"] == "not_on", box_unknown=check["box"] not in ("on", "not_on"),
                         check_failed=check["items_incomplete"] != 0, items_unexplained=check["items_in"] != told,
                         process_not_run=check["ran"] is not True)
        return [name for name in _REASONS if found.get(name)]

    def day(self, day: str) -> Dict[str, Any]:
        check, accepted, probes = self.checks.get(day), self.accepted.get(day), self.probes.get(day, ())
        pending = day >= self.today.isoformat() or check is None and day == (self.today - timedelta(days=1)).isoformat()
        reasons = [] if pending else self._reasons(day, check)
        return {"day": day, "state": "pending" if pending else "broken" if reasons else "counted" if check["items_in"]
                else "quiet", "reasons": reasons,
                "check": check and {name: check.get(name) for name in (*_FORM, "box") if name != "day"},
                "probe": next((name for name in ("failed", "passed", "partial") if name in probes), "none"),
                "accepted": accepted and {"ts": accepted["ts"], "text": masked(accepted["text"])}}

    def run(self) -> Dict[str, Any]:
        """Back from the newest day that is not ``pending``. It ends: a day without a check and a decision is ``broken``."""
        row: List[Dict[str, Any]] = []
        for back in itertools.count():
            one = self.day((self.today - timedelta(days=back)).isoformat())
            if one["state"] == "broken" and one["accepted"] is None:
                break
            row += [one] if one["state"] != "pending" else []
        states = Counter(one["state"] for one in row)
        return {"counted": states["counted"], "quiet": states["quiet"], "accepted": states["broken"],
                "first": row[-1]["day"] if row else None, "last": row[0]["day"] if row else None}


def _swept(project_id: str, state_dir: Path, now: datetime) -> al.Fold:
    held, swept = w.at_now(Path(state_dir) / "action_proposals.ndjson", project_id, now)
    if swept is None:
        raise ActionRefused(held.code or "clock_went_back")
    return swept


_Every = List[Tuple[str, str, Dict[str, Any], Counter]]  # the first and last moment that a chain can have started, it, its counts


def _judged(swept: al.Fold, project_id: str, state_dir: Path, now: datetime) -> Tuple[_Every, _Days]:
    """Every chain of the ledger, and the judge of its days."""
    try:  # no file is an inbox without questions
        asked = {line["about"] for line in oq.read_lines(project_id, state_dir=state_dir) if "about" in line}
    except (oq.QueueUnreadable, TypeError, RecursionError):  # the last two: a form that its reader does not expect
        asked = None  # each chain without another fact is ``steered: null`` then
    limit = action_settings.read(project_id, state_dir).revision_rounds
    seen, chains, every, unanswered = _walk(swept), {}, [], []
    for own, one in swept.proposals.items():
        before = swept.proposals.get(one.offered["revision_of"])  # a lost offer: the rule of ``action_ledger._offer``
        chains.setdefault(one.offered["chain_id"] or (before and before.offered["chain_id"]) or own, {})[own] = one
    for chain_id, members in chains.items():
        head, start = next(iter(members)), next(iter(members.values())).offered["ts"]
        early, late = (start, start) if start else seen[head].between
        chain = _chain(chain_id, members, seen, asked, limit)
        unanswered += [(early, late)] if _unanswered(chain, members) else []
        replaced = Counter(replaced=sum(one.reason == "superseded" for one in members.values()))
        every.append((early, late, chain, sum((seen[own].counts for own in members), replaced)))
    return every, _Days(swept, unanswered, project_id, state_dir, now)


def _within(every: _Every, first: str, last: str) -> _Every:
    return [one for one in every if one[0][:10] <= last and first <= one[1][:10]]


def _line(every: _Every, days: _Days, run: Mapping[str, Any]) -> Optional[str]:
    if not days.checks:
        return None
    own = [chain for _, _, chain, _ in _within(every, run["first"], run["last"])] if run["first"] else []
    return (f"Proof: day {run['counted']} of {DAYS}, {len(own)} chains, {sum(one['steered'] is True for one in own)} steered, "
            f"{run['accepted']} broken")


def line(project_id: str, *, state_dir: Path, now: datetime) -> Optional[str]:
    """The one line of decision 16, over the days of the run. None until the first daily check."""
    every, days = _judged(_swept(project_id, state_dir, now), project_id, state_dir, now)
    return _line(every, days, days.run())


def asked(day: object, reason: object) -> str:
    """The reason as ``accept`` takes it, or ``input_invalid``. It reads no file."""
    _need(al._day(day), "input_invalid", "day")
    return action_resolve.said(reason)


def _to_accept(picture: al.Fold, project_id: str, state_dir: Path, day: str, now: datetime) -> Dict[str, Any]:
    """The day as the report has it, when it is ``broken`` or was accepted already."""
    found = _judged(picture, project_id, state_dir, now)[1].day(day)
    _need(found["accepted"] is not None or found["state"] == "broken", "day_not_broken")
    return found


def plan(project_id: str, *, state_dir: Path, day: str, now: datetime) -> Mapping[str, Any]:
    """The day that the screen shows, or the refusal of ``accept``. It writes nothing."""
    _need(al._day(day), "input_invalid", "day")
    return _to_accept(_swept(project_id, state_dir, now), project_id, state_dir, day, now)


def accept(project_id: str, *, state_dir: Path, day: str, reason: object, shown: object, now: datetime) -> bool:
    """The operator accepts one broken day (decision 14). True when it was accepted already, and then the first stands.

    ``shown`` holds the reasons that the screen showed: the day is judged again under the lock, and must still have them."""
    repeated, text = False, asked(day, reason)

    def build(picture: al.Fold) -> List[Mapping[str, Any]]:
        nonlocal repeated
        found = _to_accept(picture, project_id, state_dir, day, now)
        if repeated := found["accepted"] is not None:
            return []
        _need(isinstance(shown, (list, tuple)) and list(shown) == found["reasons"], "confirmation_differs")
        return [{"proposal_id": None, "event": "day_accepted", "day": day, "method": "terminal", "text": masked(text)}]

    w.transact(Path(state_dir) / "action_proposals.ndjson", project_id, build, now=now)
    return repeated


def report(project_id: str, *, state_dir: Path, first: object, last: object, now: datetime) -> Mapping[str, Any]:
    """The chains that started on a UTC day from ``first`` to ``last``, as they stand at ``now``. It writes no line.

    ``open_to_decision_s``: for the first decision of the chain, from the ``offered`` line with state ``open`` to the first
    ``approved``, ``rejected`` or ``resolved`` line of that proposal. It is None without one of the two lines.
    A chain of which the offer was lost has no ``started_at``. It counts in each period in which it can have started."""
    w._aware(now)
    _need(al._day(last) and last <= now.astimezone(timezone.utc).date().isoformat(), "input_invalid", "to")
    _need(al._day(first) and first <= last, "input_invalid", "from")
    every, days = _judged(_swept(project_id, state_dir, now), project_id, state_dir, now)
    own, run = _within(every, first, last), days.run()
    found, counts = [chain for _, _, chain, _ in own], sum((one for *_, one in own), Counter())
    found.sort(key=lambda one: one["started_at"] or "")  # the same second: the order of the ledger
    steered, unknown = (sum(one["steered"] is value for one in found) for value in (True, None))
    reason = "too_few" if len(found) < MIN_CHAINS else "steered_unknown" if unknown else None
    start = date.fromisoformat(first)
    return {"from": first, "to": last, "chains": found, "totals": {
        "chains": len(found), "steered": steered, "steered_unknown": unknown,
        "share": None if reason else steered / len(found), "share_reason": reason,
        "approved_by_method": {name: counts[name] for name in ("terminal", "passkey")},
        **{name: counts[name] for name in _COUNTED}},
        "days": [days.day((start + timedelta(days=n)).isoformat()) for n in range((date.fromisoformat(last) - start).days + 1)],
        "run": run, "line": _line(every, days, run)}
