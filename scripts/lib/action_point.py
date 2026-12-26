"""A waiting proposal as one point in the inbox (ADR-118 decision 12); the reader of the inbox closes it, on ``standing``."""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Mapping, Optional, Tuple

import action_ledger as al
import action_ledger_write as w
import action_list
import action_settings
import operator_queue as oq
from action_classes import ActionRefused
from action_output import masked

_BESLUIT, _MOST, _CUT = 2, oq._LIMITS["vraag"], 60


def standing(project_id: str, state_dir: Path, now: datetime) -> Mapping[str, Tuple[al.Proposal, Tuple[str, ...]]]:
    """Every proposal as it stands after a sweep at ``now``, with its choices: empty when it does not wait.
    ``ActionRefused`` when the ledger gives no answer; only a ledger that does not exist is an empty mapping."""
    held, swept = w.at_now(state_dir / action_list._LEDGER, project_id, now)
    if swept is None:
        raise ActionRefused(held.code or "clock_went_back")
    at = al._parse_ts(w._stamp(held.last_ts, now))  # the moment of ``list``, so that both give the same choices
    hours = action_settings.read(project_id, state_dir).unclaimed_h
    return {own: (one, al.waits(one, at, hours)) for own, one in swept.proposals.items()}


def _question(one: al.Proposal, choices: Tuple[str, ...]) -> str:  # fixed fields only, each masked on its own
    why = masked(action_list.reason(one, choices) or one.state)
    if one.offered["ts"] is None:
        return f"A proposal waits for you and its offer itself is lost ({why}, since {masked(one.state_since)})."
    name, kind, ts = (masked(one.offered[field]) for field in ("action", "class", "ts"))
    texts = [f"The action {shown} waits for you ({why}, offered {ts})."
             for shown in (f"{name} of class {kind}", name, name[:_CUT] + "...")]
    return next((text for text in texts if len(text) <= _MOST), texts[-1])


def open_missing(project_id: str, *, state_dir: Path, now: datetime,
                 wait_s: Optional[float] = None) -> Tuple[str, ...]:
    """Opens a point for every waiting proposal without an open one, and returns the ids of those, the oldest first.
    A queue that cannot be read raises. Two callers at once make the same id, and the queue takes it once.
    ``wait_s`` is the longest wait for the queue lock, all points together: TimeoutError, the opened ones stay."""
    waiting = [(one.offered["ts"] or "", own, one, choices)  # a lost offer sorts first, as in ``list``
               for own, (one, choices) in standing(project_id, state_dir, now).items() if choices]
    made, points = [], oq._fold(oq.read_lines(project_id, state_dir=state_dir)).values() if waiting else ()
    deadline = None if wait_s is None else time.monotonic() + wait_s
    for ts, own, one, choices in sorted(waiting):  # an id stands there once, so nothing after it is compared
        mine = [point for point in points if (point["bron"], point["ref"]) == (_BESLUIT, f"action:{own}")]
        block = "\n".join(action_list.command(masked(own), masked(project_id), choice) for choice in choices)
        if all(point["state"] != "open" for point in mine) and oq.open_point(
                project_id, bron=_BESLUIT, ref=f"action:{own}", vraag=_question(one, choices), kopieerblok=block,
                revisie=max((point["revisie"] for point in mine), default=0) + 1, opened_by="approval-box",
                sluit_bij="the proposal no longer waits", asked_at=ts or one.state_since,
                now=w._stamp(None, now), state_dir=state_dir, deadline=deadline) is not None:
            made.append(own)
    return tuple(made)
