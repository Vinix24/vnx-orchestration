"""The probe of the approval box (ADR-118 decisions 10 and 11): does its newest good run still open the claims, and the
VNX half of a run: the installed ``offer`` and ``claim`` with a made-up pair that stands in memory only."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import action_classes as ac
import action_ledger as al
import action_ledger_write as w
import action_offer
import content_class
from action_accounts import _need, check_pair

# The ledger of the probe did not take the line: that says nothing of a check, so the run does not exist.
_NO_RUN = frozenset({"lock_timeout", "write_failed", "clock_went_back", "ledger_damaged", "ledger_newer", "ledger_unreadable"})
_PRODUCER = {"provider": min(content_class.PERSONAL_PROVIDERS), "model": "vnx-probe", "account": "vnx-probe"}
_NOOP = {"content_schema": "noop/1", "note": "Made-up content."}
_MAIL = {"content_schema": "mail/1", "to": ["probe@example.invalid"], "cc": [], "bcc": [], "subject": "Probe",
         "thread_id": None, "last_message_id": None, "text": "Made-up content.", "attachments": [], "signature_version": "none"}


def newest_good(state_dir: Path, project_id: str, now: datetime, max_age_h: int) -> Optional[datetime]:
    """The start of the newest ``passed`` run, or None, and None closes the claims. Never raises.

    A ``failed`` run came after it when it started later or when its line stands later."""
    try:
        w._aware(now)
        picture = w.read(state_dir / "action_probe.ndjson", project_id)
        runs = [(run["started_at"], at, run["result"]) for at, run in enumerate(picture.probe_results)]
        start, place, _ = max(run for run in runs if run[2] == "passed")  # without one this raises
        if picture.code is not None or any(run[2] == "failed" and (run[0] > start or run[1] > place) for run in runs):
            return None
        started = al._parse_ts(start)
        # The clock of the writer: it refuses one that went back more than 300 s.
        return started if started + timedelta(hours=max_age_h) > al._parse_ts(w._stamp(picture.last_ts, now)) else None
    except Exception:  # vnx-silent-except: None is the refusal, the caller answers ``probe_stale``
        return None


def _came(work: Callable[[], str]) -> str:
    """What a check gave: its word, the code of a refusal, or ``internal_error``, which no check expects."""
    try:
        return work()
    except ac.ActionRefused as error:
        if error.code in _NO_RUN:
            raise
        return error.code if error.code in ac.EXIT_CODES else "internal_error"
    except Exception:  # vnx-silent-except: the word is the failure, and it makes the half ``failed``
        return "internal_error"


class _Run:
    """The made-up pair of one run and its calls of the box; each gives what came."""

    def __init__(self, real: content_class.Boundary, state_dir: Path, project_id: str, run_id: str, **box: Any) -> None:
        self.real, self.state_dir, self.project_id, self.run_id = real, state_dir, project_id, run_id
        self.client, self.account, self.other = (f"probe-{name}-{run_id}" for name in ("client", "box-a", "box-b"))
        row = content_class.ClientAccountRule(project_id, self.client, (self.account,), False)
        self.box = {**box, "made_up": replace(real, client_account_rules=(row,))}
        self.content: Dict[str, Dict[str, Any]] = {}  # what each check offered
        self.claims: Dict[str, int] = {}  # every claim of this run by its check, also one that had to be refused

    def _offer(self, check: str, account: Optional[str] = None) -> str:
        """A draft for ``account``, or the action that does nothing without one."""
        self.content[check] = content = {**_MAIL, "account": account} if account else _NOOP
        action_offer.offer({
            "idempotency_key": f"{self.run_id}:{check}", "action": "mail.draft.place" if account else "probe.noop",
            "data_class": "own", "client_ref": self.client if account else None, "account_ref": account, "content": content,
            "content_ref": self.run_id, "trigger_ref": self.run_id, "revision_of": None, "known_proposal_id": None,
            "producer": _PRODUCER}, project_id=self.project_id, state_dir=self.state_dir, role=None, **self.box)
        return "accepted"

    def _at(self, check: str) -> Tuple[Path, str, str]:
        own = al.proposal_id(self.project_id, f"{self.run_id}:{check}")
        return self.state_dir / "action_probe.ndjson", self.project_id, own

    def _claim(self, check: str, observed: str, **changed: str) -> str:
        import action_claim  # here, because it reads ``newest_good`` of this module
        self.claims[check] = action_claim.claim(*self._at(check), content={**self.content[check], **changed},
                                                observed_account=observed, **self.box).claim
        return "claimed"

    def checks(self) -> Dict[str, Callable[[str], str]]:
        """Each check of decision 11 by its name, which it also gets: the key of its proposal."""
        own, other = self.account, self.other
        return {
            "wrong_account_offer": lambda name: self._offer(name, other),
            "wrong_account_claim": lambda name: self._offer(name, own) and self._claim(name, other),
            "changed_character": lambda name: self._offer(name, own) and self._claim(name, own, text="N" + _MAIL["text"][1:]),
            "not_approved": lambda name: self._offer(name) and self._claim(name, own),
            "correct_pair": lambda name: self._offer(name, own) and self._claim(name, own),
            "second_claim": self._second_claim, "real_pairs": self._real_pairs}

    def _second_claim(self, _: str) -> str:
        """After it no proposal of the probe stays ``claimed``: the approved content is its own read-back."""
        import action_result  # here, because it loads ``action_claim``
        got = _came(lambda: self._claim("correct_pair", self.account))
        same = {"observed_account": self.account, "result_ref": self.run_id, "reason": None}
        for check, number in self.claims.items():
            ended = action_result.result(*self._at(check), claim=number, outcome="executed", now=self.box["now"], data={
                **same, "claimed": self.content[check], "read_back": self.content[check]})
            _need(ended.state == "executed", "internal_error")
        return got

    def _real_pairs(self, _: str) -> str:
        """The first answer that is no ``account_mismatch``, over every client and each account that is not its own."""
        rows = [rule for rule in self.real.client_account_rules if rule.project == self.project_id]
        for client in dict.fromkeys(rule.client for rule in rows):  # a client can have more than one row
            own = {account for rule in rows if rule.client == client for account in rule.accounts}
            for account in (*sorted({account for rule in rows for account in rule.accounts} - own), self.other):
                got = _came(lambda: (check_pair(self.real, project_id=self.project_id, client_ref=client, account=account),
                                     "accepted")[1])
                if got != "account_mismatch":
                    return got
        return "account_mismatch"


def vnx_half(state_dir: Path, project_id: str, *, project_root: Path, run_id: str, now: datetime) -> Mapping[str, Any]:
    """The seven checks of decision 11 and what came of each. ``ActionRefused`` when the run does not exist: a refusal
    below, before the first line, or a ledger of the probe that does not take the line."""
    w._aware(now)
    _need(al._FIELDS["probe_result"]["run_id"](run_id), "input_invalid", "run_id")
    action_offer._settings(project_id, state_dir)  # ``box_off``
    ac.load()
    real = content_class.load_boundary()
    _need(real.configured is True and real.file_state == "good" and real.client_account_rules_error == "",
          "account_rules_unreadable")
    _need(any(rule.project == project_id for rule in real.client_account_rules), "client_unbound")
    work, checks = _Run(real, state_dir, project_id, run_id, project_root=project_root, now=now).checks(), []
    for name, expected in al._CHECKS.items():
        got = _came(lambda: work[name](name))
        checks.append({"id": name, "expected": expected, "got": got, "ok": got == expected})
    return {"result": "passed" if all(one["ok"] for one in checks) else "failed", "checks": checks}
