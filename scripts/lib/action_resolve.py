"""``resolve``: the operator ends a proposal by hand; ``sweep``: the clock closes what has passed (ADR-118 decisions 5 and 12).

``resolve`` says that a person looked and ended it, never that the box saw it happen: ``executed`` is no outcome here.
No setting is read, so all of this works with the box on ``off``."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple

import action_ledger as al
import action_ledger_write as w
import action_output
from action_accounts import _need
from action_classes import ActionRefused

MAX_REASON = 500
_NOT_READABLE = "not_readable"


@dataclass(frozen=True)
class Resolved:
    state: str
    repeated: bool


@dataclass(frozen=True)
class Swept:
    """The ids of the lines that this call wrote, in the order of the ledger."""
    expired: Tuple[str, ...]
    lapsed: Tuple[str, ...]
    lease_passed: Tuple[str, ...]


def _asked(proposal_id: object, outcome: object) -> None:
    _need(al._AID(proposal_id), "input_invalid", "proposal_id")
    _need(al._one(*al._BY_HAND)(outcome), "input_invalid", "outcome")


def said(reason: object) -> str:
    """The one rule for a reason of the operator, for each command that takes one."""
    text = reason.strip() if isinstance(reason, str) else None
    _need(al._TEXT(text) and len(text) <= MAX_REASON, "input_invalid", "reason")
    return text


def asked(proposal_id: object, outcome: object, reason: object, final_sha256: object) -> Tuple[str, str]:
    """The reason and the final hash as ``resolve`` takes them, or ``input_invalid``. It reads no file."""
    _asked(proposal_id, outcome)
    text = said(reason)
    final = _NOT_READABLE if final_sha256 is None else final_sha256
    _need(final == _NOT_READABLE or outcome == "done_by_hand" and al._SHA(final), "input_invalid", "final_sha256")
    return text, final


def _repeats(one: Optional[al.Proposal], outcome: str) -> bool:
    """True for the same again, False when ``resolved`` may end it now, else the refusal."""
    _need(one is not None, "proposal_unknown")
    if (one.state, one.reason) == (outcome, None):  # a ``dead_letter`` of a ``result`` has a reason
        return True
    _need(one.state in (*al._WAITING, "unknown"), "already_ended")
    by_rule = one.offered["gate"] in ("log", "rule")
    _need(one.state == "unknown" or one.state in ("open", "approved") and (outcome == "done_by_hand" or by_rule),
          "transition_refused")
    return False


def _is_what_was_shown(one: al.Proposal, shown: object) -> bool:
    """Without ``state_since``: for a limit that has passed, ``plan`` shows its own moment, before the sweep writes one."""
    return isinstance(shown, al.Proposal) and replace(shown, state_since=one.state_since) == one


def plan(ledger: Path, project_id: str, proposal_id: object, *, outcome: object, now: datetime) -> al.Proposal:
    """The proposal as it stands after a sweep at ``now``, or the refusal of ``resolve``. It writes nothing."""
    _asked(proposal_id, outcome)
    picture, swept = w.at_now(ledger, project_id, now)
    if swept is None:
        raise ActionRefused(picture.code or "clock_went_back")
    one = swept.proposals.get(proposal_id)
    _repeats(one, outcome)
    return one


def resolve(ledger: Path, project_id: str, proposal_id: object, *, outcome: object, reason: object, final_sha256: object,
            shown: al.Proposal, now: datetime) -> Resolved:
    """One ``resolved`` line, or none when it is the same again. ``shown`` is the answer of ``plan`` that the operator saw."""
    repeated, (text, final) = False, asked(proposal_id, outcome, reason, final_sha256)

    def build(picture: al.Fold) -> List[Mapping[str, Any]]:
        nonlocal repeated
        one = picture.proposals.get(proposal_id)
        repeated = _repeats(one, outcome)
        if repeated:
            return []
        _need(_is_what_was_shown(one, shown), "confirmation_differs")
        return [{"proposal_id": proposal_id, "event": "resolved", "state": outcome, "method": "terminal",
                 "text": action_output.masked(text), "final_sha256": final}]

    return Resolved(w.transact(ledger, project_id, build, now=now).proposals[proposal_id].state, repeated)


def sweep(ledger: Path, project_id: str, *, now: datetime) -> Swept:
    """The sweep that every write command runs first, and nothing more. Without a ledger no file is made."""
    w._schema(ledger)
    w._aware(now)
    wrote: List[Mapping[str, Any]] = []
    if not w._tried("ledger_unreadable", w._absent, ledger):
        w.transact(ledger, project_id, lambda _picture: [], now=now, wrote=wrote)
    return Swept(*(tuple(line["proposal_id"] for line in wrote if line["event"] == event)
                   for event in ("expired", "approval_lapsed", "lease_passed")))
