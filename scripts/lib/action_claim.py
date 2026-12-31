"""``claim``: the last check before a consumer acts with its own keys (ADR-118 decision 6).

Every check runs again under the lock, and the line is on disk before the answer: an approval is used at most once."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, List, Mapping, Optional

import action_classes as ac
import action_content
import action_ledger as al
import action_ledger_write as w
import action_output
import action_probe
import action_settings
import content_class
import secret_patterns
from action_accounts import _need, check_pair


@dataclass(frozen=True)
class Claim:
    claim: int  # the ``seq`` of the ``claimed`` line
    lease_until: str


def stated(value: object) -> bool:
    """None or an id that the executor states: it goes into the ledger as it is, so never a secret."""
    return al.OFFERED["account_ref"](value) and not action_output.REFUSED_PATTERNS.intersection(
        secret_patterns.find(value or ""))


def open_row(register: ac.Register, offered: Mapping[str, Any]) -> ac.Row:
    """The row while the action is open with the same gate and accepts the recorded class, else ``register_changed``."""
    row = register.actions.get(offered["action"])
    _need(row is not None and row.open is True and register.classes[row.action_class] == offered["gate"]
          and offered["data_class"] in row.data_classes and (not row.account_check or offered["account_ref"] is not None),
          "register_changed")
    return row


def _settings(ledger: Path, project_id: str, real: bool) -> action_settings.Settings:
    """The settings of this moment, or the refusal of the switch, which does not count for the ledger of the probe."""
    settings = action_settings.read(project_id, ledger.parent)
    _need(not real or settings.mode != "off", "box_off")
    _need(not real or settings.mode in ("trial", "on"), "claims_closed")
    return settings


def claim(ledger: Path, project_id: str, proposal_id: object, *, content: object, observed_account: object,
          project_root: Path, now: datetime, made_up: Optional[content_class.Boundary] = None) -> Claim:
    """The claim, or ``ActionRefused``. Only ``content_changed`` on an approved proposal writes a line about it.
    ``made_up`` takes the place of the boundary file, in the ledger of the probe alone (decision 10)."""
    # Only the name of the file makes it the ledger of the probe: no caller can ask for that exception.
    real = w._schema(ledger) != al.PROBE
    _need(made_up is None or not real, "probe_on_real_ledger")
    _settings(ledger, project_id, real)  # before the other codes; what counts is read under the lock
    _need(al._AID(proposal_id), "input_invalid", "proposal_id")
    _need(stated(observed_account), "input_invalid", "observed_account")

    def build(picture: al.Fold) -> List[Mapping[str, Any]]:
        settings = _settings(ledger, project_id, real)  # the operator can turn the switch while this call waits
        one = picture.proposals.get(proposal_id)
        _need(one is not None, "proposal_unknown")
        waits = one.reason if one.voided or one.reason == "approval_lapsed" else "not_approved"
        _need(one.state == "approved", {"open": waits, "claimed": "already_claimed", "unknown": "state_unknown"}.get(
            one.state, "already_ended"))
        offered, register = one.offered, ac.load()
        row, own = open_row(register, offered), offered["account_ref"]
        boundary = content_class.load_boundary() if made_up is None else made_up
        pair = {"project_id": project_id, "client_ref": offered["client_ref"], "account": observed_account}
        if row.account_check:
            check_pair(boundary, **pair)  # and its ``mode`` only after the account of the offer
        _need(own is None or observed_account is not None, "account_not_observed", "account_ref")
        _need(own in (None, observed_account), "account_mismatch", "account_ref")  # not only one of the same client
        if real and row.account_check:
            check_pair(boundary, **pair, mode=settings.mode)
        if real and (offered["gate"] == "operator" or row.account_check):
            _need(action_probe.newest_good(ledger.parent, project_id, now, settings.probe_max_age_h) is not None, "probe_stale")
        sha = action_content.sha256(content)
        line = {"proposal_id": proposal_id, "observed_account": observed_account}
        if sha != offered["content_sha256"]:
            return [{**line, "event": "approval_voided", "offered_sha256": sha, "reason": "content_changed"}]
        action_output.check_content(row, data_class=offered["data_class"], project_id=project_id, content=content,
                                    project_root=project_root, provider=offered["producer"]["provider"], boundary=boundary)
        ends = al._parse_ts(w._stamp(picture.last_ts, now)) + timedelta(seconds=settings.claim_lease_s)
        return [{**line, "event": "claimed", "content_sha256": sha, "register_sha256": register.sha256,
                 "lease_until": ends.strftime("%Y-%m-%dT%H:%M:%SZ")}]

    one = w.transact(ledger, project_id, build, now=now).proposals[proposal_id]
    _need(one.state == "claimed", "content_changed")  # the voided one, told after its line is on disk
    return Claim(one.claim, one.lease_until)
