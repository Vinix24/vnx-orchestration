"""The operator decides on exactly what the screen showed (ADR-118 decisions 4, 5, 8 and 12). The command asks and prints."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple

import action_claim
import action_classes as ac
import action_ledger as al
import action_ledger_write as w
import action_offer
import action_output
import action_resolve
import action_screen
import content_class
from action_accounts import _need


@dataclass(frozen=True)
class Decided:
    state: str
    repeated: bool


def _asked(proposal_id: object, decision: object) -> None:
    _need(al._AID(proposal_id), "input_invalid", "proposal_id")
    _need(al._one("approve", "reject", "withdraw")(decision), "input_invalid", "decision")


def asked(proposal_id: object, decision: object, reason: object) -> Optional[str]:
    """The reason as ``decide`` takes it, or ``input_invalid``. It reads no file."""
    _asked(proposal_id, decision)
    if decision == "approve":  # its line has no place for a reason, and a reason may not vanish
        return _need(reason is None, "input_invalid", "reason")
    return action_resolve.asked(proposal_id, "done_by_hand", reason, None)[0]  # the one rule for a reason


def _repeats(one: Optional[al.Proposal], decision: str) -> bool:
    """True for the same again, False when the decision may be written now, else the refusal."""
    _need(one is not None, "proposal_unknown")
    if one.state == "rejected":
        _need(decision != "approve", "already_decided")
        return True
    _need(one.state in (*al._WAITING, "unknown"), "already_ended")  # below: the yes of a rule is not that of a person
    _need(one.offered["gate"] == "operator" and one.state in ("open", "approved"), "transition_refused")
    _need(one.state == "open" or decision != "reject", "already_decided")
    _need(not one.voided or decision != "approve", "transition_refused")
    return one.state == "approved" and decision == "approve"


def plan(ledger: Path, project_id: str, proposal_id: object, *, decision: object, now: datetime) -> al.Proposal:
    """The proposal as it stands after a sweep at ``now``, or the refusal of ``decide``. It writes nothing."""
    action_offer._settings(project_id, ledger.parent)  # ``box_off`` before every other code
    _asked(proposal_id, decision)
    picture, swept = w.at_now(ledger, project_id, now)
    _need(swept is not None, picture.code or "clock_went_back")
    one = swept.proposals.get(proposal_id)
    _repeats(one, decision)
    return one


def screen(proposal: al.Proposal, *, decision: object, folder: Optional[str], project_id: str, project_root: Path,
           boundary: content_class.Boundary) -> Tuple[str, ...]:
    """What the operator must see, or the refusal; for ``withdraw`` a line, so that taking back works without the content."""
    offered, register = proposal.offered, ac.load()
    _asked(offered["proposal_id"], decision)
    if decision == "withdraw":
        return action_screen.screen(folder, proposal, row=register.actions.get(offered["action"]), project_id=project_id,
                                    project_root=project_root, boundary=boundary)
    row = action_claim.open_row(register, offered)
    content = action_screen.content(folder, proposal)
    action_output.check_content(row, data_class=offered["data_class"], project_id=project_id, content=content,
                                project_root=project_root, provider=offered["producer"]["provider"], boundary=boundary)
    hidden = action_screen.hidden(proposal, content) if decision == "approve" else None
    _need(hidden is None, "content_not_fully_visible", hidden)
    return action_screen.lines(proposal, content, None)


def decide(ledger: Path, project_id: str, proposal_id: object, *, decision: object, reason: object, shown: al.Proposal,
           shown_at: datetime, now: datetime) -> Decided:
    """One line, or none when it is the same again. ``shown`` is the answer of ``plan`` that the operator saw."""
    action_offer._settings(project_id, ledger.parent)
    repeated, text = False, asked(proposal_id, decision, reason)
    w._aware(shown_at)

    def build(picture: al.Fold) -> List[Mapping[str, Any]]:
        nonlocal repeated
        settings = action_offer._settings(project_id, ledger.parent)  # the switch can turn while this call waits
        one = picture.proposals.get(proposal_id)
        if repeated := _repeats(one, decision):
            return []
        _need(action_resolve._is_what_was_shown(one, shown), "confirmation_differs")
        ts = w._stamp(picture.last_ts, now)
        line = {"proposal_id": proposal_id, "content_sha256": one.offered["content_sha256"], "method": "terminal",
                "shown_at": min(w._stamp(None, shown_at), ts)}
        if decision != "approve":
            return [{**line, "event": "rejected", "text": action_output.masked(text)}]
        ends = w._stamp(None, al._parse_ts(ts) + timedelta(hours=settings.approval_ttl_h))
        return [{**line, "event": "approved", "approval_expires_at": ends}]

    return Decided(w.transact(ledger, project_id, build, now=now).proposals[proposal_id].state, repeated)
