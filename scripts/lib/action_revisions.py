"""``revisions``: what the producer must make again after a rejection (ADR-123 decision 4). It writes nothing."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

import action_ledger as al
import action_ledger_write as w
import action_output
import action_settings
import content_class
from action_classes import ActionRefused

_LEDGER, _OFFERED = "action_proposals.ndjson", ("chain_id", "action", "data_class", "content_ref", "trigger_ref")


@dataclass(frozen=True)
class Revision:
    """A rejection that waits for its new version. None is a value that the ledger lost."""
    proposal_id: str
    chain_id: Optional[str]
    round: Optional[int]
    action: Optional[str]
    data_class: Optional[str]
    content_ref: Optional[str]
    trigger_ref: Optional[str]
    rejected_at: str
    text: Optional[str]  # as the ledger holds it: nobody asked yet who may have it


def wants_version(one: al.Proposal) -> bool:
    """The one rule for "waits for a new version", for ``waiting`` and for the point in the inbox."""
    return (one.state, one.follow_up, one.successor) == ("rejected", "revise", None)


def due_at(rejected_at: str, due_h: int) -> str:
    """The moment that the new version is due, in the form of the ledger, so that two moments compare as text."""
    return w._stamp(None, al._parse_ts(rejected_at) + timedelta(hours=due_h))


def waiting(project_id: str, state_dir: Path, now: datetime) -> Tuple[Revision, ...]:
    """Each ``rejected`` with ``revise`` and no successor, the oldest first; ``ActionRefused`` when the ledger cannot say."""
    held, swept = w.at_now(state_dir / _LEDGER, project_id, now)
    if swept is None:
        raise ActionRefused(held.code or "clock_went_back")
    found = []
    for line in swept.lines:  # in the order of the rejections; a ``revise`` stands once per proposal
        one = swept.proposals[line["proposal_id"]] if line["event"] == "rejected" else None
        if one and wants_version(one):
            found.append(Revision(proposal_id=line["proposal_id"], round=one.round, rejected_at=line["ts"],
                                  text=line["text"], **{name: one.offered[name] for name in _OFFERED}))
    return tuple(found)


def _item(one: Revision, due_h: int, allowed: bool) -> Dict[str, Any]:
    texts = {name: getattr(one, name) for name in ("proposal_id", *_OFFERED, "rejected_at")}
    return {**{name: None if text is None else action_output.masked(text) for name, text in texts.items()},
            "round": one.round, "due_at": due_at(one.rejected_at, due_h),
            "text": action_output.masked(one.text) if allowed else None,
            "text_withheld": None if allowed else "content_class_refused"}


def answer(project_id: str, *, state_dir: Path, project_root: Path, provider: object, boundary: content_class.Boundary,
           now: datetime) -> Mapping[str, Any]:
    """The items for ``provider``. The words of the operator stand there only when that provider may have them."""
    if not isinstance(provider, str) or not provider.strip():
        raise ActionRefused("input_invalid", "provider")
    due_h = action_settings.read(project_id, state_dir).revision_due_h
    return {"items": [_item(one, due_h, action_output.may_have(
        provider, text=one.text, data_class=one.data_class, project_id=project_id, project_root=project_root,
        boundary=boundary)) for one in waiting(project_id, state_dir, now)]}
