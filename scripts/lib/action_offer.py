"""``offer``: a proposal becomes one line in the approval ledger, or nothing (ADR-118 decisions 2 to 5, 9 and 12).

Every check comes before the line, inside the transaction of the writer: a draft is ``approved`` at once."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

import action_classes as ac
import action_content
import action_ledger as al
import action_ledger_write as w
import action_output
import action_settings
import content_class
import secret_patterns
from action_accounts import _need, check_pair

_STATE = {"operator": "open", "log": "approved", "rule": "approved"}  # by gate; the fourth one is not ours
_COPIED = ("idempotency_key", "action", "client_ref", "account_ref", "content_ref", "trigger_ref", "revision_of")
_SAME = ("action", "content_sha256", "data_class", "client_ref", "account_ref", "revision_of")  # "the same key"
_PRODUCER = {name: check for name, check in al.OFFERED_PRODUCER.items() if name != "role"}
_OFFER: Dict[str, Callable[[Any], bool]] = {
    **{name: al.OFFERED[name] for name in _COPIED}, "known_proposal_id": al.OFFERED["revision_of"],
    "data_class": lambda value: isinstance(value, str) and value in action_output._STATED,
    "producer": lambda value: isinstance(value, dict), "content": lambda value: True}  # that one has its own code


@dataclass(frozen=True)
class Offered:
    proposal_id: str
    content_sha256: str
    state: str
    reason: Optional[str]
    repeated: bool


def _form(value: Any, form: Mapping[str, Callable[[Any], bool]], whole: Optional[str] = None) -> None:
    """Exactly these fields. The name of an extra one comes from the caller, so it is not repeated."""
    _need(isinstance(value, dict) and not value.keys() - form.keys(), "input_invalid", whole)
    for name, check in form.items():
        _need(name in value and check(value[name]), "input_invalid", name)


def _judged(data: Dict[str, Any], register: ac.Register, project_id: str, project_root: Path,
            made_up: Optional[content_class.Boundary]) -> Dict[str, Any]:
    """What the line says of the action and the content, after every check on them."""
    row = ac.row(register, data["action"])
    gate, account, content = register.classes[row.action_class], data["account_ref"], data["content"]
    _need(gate in _STATE, "use_dispatch_door")
    _need(not row.account_check or account is not None, "input_invalid", "account_ref")
    if isinstance(content, dict) and content.get("content_schema") == row.content_schema == "mail/1":
        _need(content.get("account") == account, "content_invalid", "account")  # another kind is refused below
    boundary = content_class.load_boundary() if made_up is None else made_up
    data_class = action_output.check_content(row, data_class=data["data_class"], project_id=project_id, content=content,
                                             project_root=project_root, provider=data["producer"]["provider"],
                                             boundary=boundary)
    # A token also fits the form of an id, and the ids go into the ledger as they are.
    for name, value in (*data.items(), *data["producer"].items()):
        for pattern in secret_patterns.find(value) if isinstance(value, str) else ():
            if pattern in action_output.REFUSED_PATTERNS:
                raise action_output.SecretRefused(name, pattern)
    if row.account_check:
        check_pair(boundary, project_id=project_id, client_ref=data["client_ref"], account=account)
    return {**{name: data[name] for name in _COPIED}, "class": row.action_class, "gate": gate,
            "register_version": register.version, "register_sha256": register.sha256, "description": row.description,
            "data_class": data_class, "content_schema": row.content_schema,
            "content_sha256": action_content.sha256(content)}


def _chain(picture: al.Fold, ref: Optional[str], own: str, lost: bool) -> str:
    old = picture.proposals.get(ref)
    _need(old is None or old.follow_up != "drop", "revision_refused", "revision_of")  # also for a lost offer
    if ref is not None and not lost:
        _need(old is not None, "proposal_unknown", "revision_of")
        _need(old.state in al.REVISABLE, "revision_refused", "revision_of")
        _need(old.successor is None, "already_revised", "revision_of")
    return (old.offered["chain_id"] if old else None) or own  # null when the ledger lost it


def _settings(project_id: str, state_dir: Path) -> action_settings.Settings:
    settings = action_settings.read(project_id, state_dir)
    _need(settings.mode != "off", "box_off")
    return settings


def offer(data: object, *, project_id: str, project_root: Path, state_dir: Path, role: Optional[str],
          now: datetime, made_up: Optional[content_class.Boundary] = None) -> Offered:
    """``data`` is the decoded offer of decision 12. The answer, or ``ActionRefused`` and no line for this offer.
    ``made_up`` is the boundary of the probe (decision 11): with it the line never goes to the real ledger."""
    repeated = False
    _settings(project_id, state_dir)  # before the other codes; what counts is read under the lock
    _form(data, _OFFER)
    _form(data["producer"], _PRODUCER, "producer")
    _need(al.OFFERED_PRODUCER["role"](role), "input_invalid", "role")
    own = al.proposal_id(project_id, data["idempotency_key"])
    _need(data["revision_of"] != own, "input_invalid", "revision_of")
    _need(data["known_proposal_id"] in (None, own), "input_invalid", "known_proposal_id")
    register = ac.load()

    def build(picture: al.Fold) -> List[Mapping[str, Any]]:
        nonlocal repeated
        settings = _settings(project_id, state_dir)  # the operator can turn the switch while this call waits
        judged, known = _judged(data, register, project_id, project_root, made_up), picture.proposals.get(own)
        if known is not None:
            _need(all(known.offered[name] == judged[name] for name in _SAME), "idempotency_conflict")
            repeated = True
            return []
        lost = data["known_proposal_id"] is not None  # its claim may be lost too, so it is never approved again
        ends = al._parse_ts(w._stamp(picture.last_ts, now)) + timedelta(hours=settings.expiry_h)
        return [{**judged, "proposal_id": own, "event": "offered", "producer": {"role": role, **data["producer"]},
                 "chain_id": _chain(picture, data["revision_of"], own, lost), "reason": "offer_lost" if lost else None,
                 "state": "unknown" if lost else _STATE[judged["gate"]],
                 "expires_at": None if judged["data_class"] == "client" else ends.strftime("%Y-%m-%dT%H:%M:%SZ")}]

    ledger = state_dir / ("action_proposals.ndjson" if made_up is None else "action_probe.ndjson")
    one = w.transact(ledger, project_id, build, now=now).proposals[own]
    return Offered(own, one.offered["content_sha256"], one.state, one.reason, repeated)
