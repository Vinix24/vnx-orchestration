"""A waiting proposal (ADR-118 decision 12), or a new version that does not come (ADR-123 decision 7), as one point in the
inbox; the reader of the inbox closes it, on ``standing``."""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import action_ledger as al
import action_ledger_write as w
import action_list
import action_revisions
import action_settings
import operator_queue as oq
from action_classes import ActionRefused
from action_output import masked

_BESLUIT, _MOST, _CUT = 2, oq._LIMITS["vraag"], 60


def standing(project_id: str, state_dir: Path, now: datetime) -> Mapping[str, Tuple[al.Proposal, Tuple[str, ...]]]:
    """Every proposal as it stands after a sweep at ``now``, with its choices: empty when it does not wait.
    ``ActionRefused`` when the ledger gives no answer; only a ledger that does not exist is an empty mapping."""
    return _seen(project_id, state_dir, now)[0]


def _seen(project_id: str, state_dir: Path, now: datetime) -> Tuple[Dict[str, Any], str]:
    """``standing``, and the moment that it was judged at."""
    held, swept = w.at_now(state_dir / action_list._LEDGER, project_id, now)
    if swept is None:
        raise ActionRefused(held.code or "clock_went_back")
    stamp = w._stamp(held.last_ts, now)  # the moment of ``list``, so that both give the same choices
    hours = action_settings.read(project_id, state_dir).unclaimed_h
    return {own: (one, al.waits(one, al._parse_ts(stamp), hours)) for own, one in swept.proposals.items()}, stamp


def _question(one: al.Proposal, choices: Tuple[str, ...]) -> str:  # fixed fields only, each masked on its own
    why = masked(action_list.reason(one, choices) or one.state)
    if one.offered["ts"] is None:
        return f"A proposal waits for you and its offer itself is lost ({why}, since {masked(one.state_since)})."
    name, kind, ts = (masked(one.offered[field]) for field in ("action", "class", "ts"))
    texts = [f"The action {shown} waits for you ({why}, offered {ts})."
             for shown in (f"{name} of class {kind}", name, name[:_CUT] + "...")]
    return next((text for text in texts if len(text) <= _MOST), texts[-1])


def _late_question(one: al.Proposal) -> str:
    """As ``_question``. The words of the rejection stand in no field of ``one``."""
    count = "unknown" if one.round is None else masked(str(one.round))
    said = f"(round {count}, rejected {masked(one.state_since)})"
    if one.offered["action"] is None:
        return f"No new version came of a proposal whose offer itself is lost {said}."
    name = masked(one.offered["action"])
    return f"No new version of the action {name if len(name) <= 100 else name[:_CUT] + '...'} came {said}."


def _wanted(project_id: str, state_dir: Path, now: datetime, revisions: bool) -> List[Tuple[str, str, Dict[str, str]]]:
    """Since when, the id, and what its point says, in order. From one picture, so no proposal is in it twice."""
    found, stamp = _seen(project_id, state_dir, now)
    # A lost offer sorts first, as in ``list``. An id stands there once, so nothing after it is compared.
    out = [(one.offered["ts"] or "", own, {
        "ref": f"action:{own}", "asked_at": one.offered["ts"] or one.state_since, "vraag": _question(one, choices),
        "sluit_bij": "the proposal no longer waits",
        "kopieerblok": "\n".join(action_list.command(masked(own), masked(project_id), choice) for choice in choices)})
        for own, (one, choices) in found.items() if choices]
    if revisions:  # ``state_since`` of a rejection is the moment of that line
        due_h = action_settings.read(project_id, state_dir).revision_due_h
        out += [(one.state_since, own, {
            "ref": f"revision:{own}", "asked_at": one.state_since, "vraag": _late_question(one),
            "sluit_bij": "a new version is offered, or the rejection gets --drop",
            "kopieerblok": action_list.command(masked(own), masked(project_id), "reject", ("drop",))})
            for own, (one, _) in found.items()
            if action_revisions.wants_version(one) and action_revisions.due_at(one.state_since, due_h) <= stamp]
    return sorted(out)


def open_missing(project_id: str, *, state_dir: Path, now: datetime,
                 wait_s: Optional[float] = None, revisions: bool = False) -> Tuple[str, ...]:
    """Opens a point for every waiting proposal without an open one, and returns the ids of those, the oldest first.
    With ``revisions`` also for every rejection whose new version is due.
    A queue that cannot be read raises. Two callers at once make the same id, and the queue takes it once.
    ``wait_s`` is the longest wait for the queue lock, all points together: TimeoutError, the opened ones stay."""
    wanted = _wanted(project_id, state_dir, now, revisions)
    made, points = [], oq._fold(oq.read_lines(project_id, state_dir=state_dir)).values() if wanted else ()
    deadline = None if wait_s is None else time.monotonic() + wait_s
    for _, own, new in wanted:
        mine = [point for point in points if (point["bron"], point["ref"]) == (_BESLUIT, new["ref"])]
        if all(point["state"] != "open" for point in mine) and oq.open_point(
                project_id, bron=_BESLUIT, **new,
                revisie=max((point["revisie"] for point in mine), default=0) + 1, opened_by="approval-box",
                now=w._stamp(None, now), state_dir=state_dir, deadline=deadline) is not None:
            made.append(own)
    return tuple(made)
