"""``result``: what the executor says after its claim (ADR-118 decisions 5, 6 and 12).

Only a read-back that is equal in every field ends as ``executed``; everything else stays visible as ``unknown``.
No setting is read: a claim that is open can also end when the box is ``off``."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import action_content
import action_ledger as al
import action_ledger_write as w
from action_accounts import _need
from action_claim import stated
from action_classes import ActionRefused
from action_offer import _form


@dataclass(frozen=True)
class Result:
    state: str
    reason: Optional[str]
    differs_in: Tuple[str, ...]
    repeated: bool


def _sha(content: object) -> Optional[str]:
    """The hash, or None for what is no valid content; None equals no hash, so it never passes a comparison."""
    try:
        return action_content.sha256(content)
    except ActionRefused:
        return None


_NOTHING = dict.fromkeys(("claimed", "read_back", "observed_account", "result_ref", "reason"), lambda value: value is None)
# The fields of stdin by outcome. ``readback_differs`` is not a word of the executor: VNX finds a difference itself.
_FORMS: Dict[str, Dict[str, Callable[[Any], bool]]] = {
    "executed": {**_NOTHING, "claimed": lambda value: value is not None, "read_back": lambda value: True,
                 "observed_account": stated, "result_ref": lambda value: value is not None and stated(value)},
    "not_started": {**_NOTHING, "reason": al._one(*al._RESULTS["dead_letter"])},
    "unknown": {**_NOTHING, "observed_account": stated, "result_ref": stated,
                "reason": al._one("readback_missing", "readback_unreadable", "executor_unsure")},
    "observed": {**_NOTHING, "read_back": lambda value: _sha(value) is not None}}


def _found(one: al.Proposal, outcome: str, data: Mapping[str, Any]) -> Tuple[str, Optional[str], Tuple[str, ...]]:
    """State, reason and ``differs_in``. For ``executed`` the claimed content is already the approved one."""
    if outcome != "executed":
        return "dead_letter" if outcome == "not_started" else "unknown", data["reason"], ()
    read_back, account = data["read_back"], data["observed_account"]
    if read_back is None or account is None:
        return "unknown", "readback_missing", ()
    if not isinstance(read_back, dict):
        return "unknown", "readback_unreadable", ()
    differs = set(action_content.differs_in(data["claimed"], read_back))
    if one.offered["account_ref"] not in (None, account):
        differs.add("account")
    if not differs:
        return "executed", None, ()
    order = dict.fromkeys((*action_content._KINDS[one.offered["content_schema"]], "account"))
    return "unknown", "readback_differs", tuple(name for name in order if name in differs)


def result(ledger: Path, project_id: str, proposal_id: object, *, claim: object, outcome: object, data: object,
           now: datetime) -> Result:
    """The state after this result, or ``ActionRefused`` and no line about it. ``data`` is the decoded stdin."""
    repeated = False
    _need(al._AID(proposal_id), "input_invalid", "proposal_id")
    _need(al._NUMBER(claim), "input_invalid", "claim")
    _need(al._one(*_FORMS)(outcome), "input_invalid", "outcome")
    _form(data, _FORMS[outcome])

    def build(picture: al.Fold) -> List[Mapping[str, Any]]:
        nonlocal repeated
        one, seen = picture.proposals.get(proposal_id), _sha(data["read_back"])
        _need(one is not None, "proposal_unknown")
        _need(one.claim == claim, "claim_mismatch")  # None after a repair, and that is no number
        line = {"proposal_id": proposal_id, "claim": claim}
        if outcome == "observed":
            _need(one.state == "executed", "transition_refused")
            repeated = one.final_sha256 == seen
            return [] if repeated else [{**line, "event": "observed", "final_sha256": seen}]
        _need(outcome != "executed" or _sha(data["claimed"]) == one.offered["content_sha256"], "claimed_content_differs")
        state, reason, differs = _found(one, outcome, data)
        repeated = (one.state, one.reason, one.differs_in, one.result_ref) == (state, reason, differs, data["result_ref"])
        if repeated:
            return []
        compared = state == "executed" or reason == "readback_differs"
        _need(not (one.difference_seen and compared), "difference_seen")
        _need(one.state in ("claimed", "unknown"), "already_ended")
        _need(one.state == "claimed" or compared, "transition_refused")
        return [{**line, "event": "result", "state": state, "reason": reason, "differs_in": differs, "readback_sha256": seen,
                 "observed_account": data["observed_account"], "result_ref": data["result_ref"]}]

    one = w.transact(ledger, project_id, build, now=now).proposals[proposal_id]
    return Result(one.state, one.reason, one.differs_in, repeated)
