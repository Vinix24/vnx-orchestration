"""The probe of the approval box (ADR-118 decisions 10 and 11): does its newest good run still open the claims, and the
VNX half of a run: the installed ``offer`` and ``claim`` with a made-up pair in memory only. ``run`` is the whole run."""
from __future__ import annotations

import secrets
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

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
_FORM, NEEDED = "vnx-probe/1", 14  # decision 11: ``needed``, the good days in a row
_OLD_S, _AHEAD_S = 3600, 300  # decision 11: ``observed_at`` before and after the start of the run
_SEEN = al._object({"account_ref": al._REF, "observed_account": al._opt(al._REF), "observed_at": al._time,
                    "error": al._opt(al._one("login_failed", "read_failed", "account_not_in_table"))})


def newest_good(state_dir: Path, project_id: str, now: datetime, max_age_h: int) -> Optional[datetime]:
    """The start of the newest ``passed`` run, or None, and None closes the claims. Never raises.

    A ``failed`` run came after it when it started later or when its line stands later."""
    try:
        w._aware(now)
        picture = w.read(state_dir / "action_probe.ndjson", project_id)
        # The clock of the writer: it refuses one that went back more than 300 s.
        return None if picture.code is not None else _open_from(picture.probe_results, w._stamp(picture.last_ts, now), max_age_h)
    except Exception:  # vnx-silent-except: None is the refusal, the caller answers ``probe_stale``
        return None


def _open_from(runs: Sequence[Mapping[str, Any]], stamp: str, max_age_h: int) -> Optional[datetime]:
    """The one rule for ``newest_good`` and ``good_until``, over the runs in the order of the ledger."""
    placed = [(run["started_at"], at, run["result"]) for at, run in enumerate(runs)]
    start, place, _ = max((run for run in placed if run[2] == "passed"), default=(None, 0, None))
    if start is None or any(run[2] == "failed" and (run[0] > start or run[1] > place) for run in placed):
        return None
    started = al._parse_ts(start)
    return started if started + timedelta(hours=max_age_h) > al._parse_ts(stamp) else None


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
    return _half(_start(state_dir, project_id), state_dir, project_id, project_root, run_id, now)


def _start(state_dir: Path, project_id: str) -> content_class.Boundary:
    """The boundary file that the whole run judges with, or the refusal before its first line."""
    action_offer._settings(project_id, state_dir)  # ``box_off``
    ac.load()
    real = content_class.load_boundary()
    _need(real.configured is True and real.file_state == "good" and real.client_account_rules_error == "",
          "account_rules_unreadable")
    _need(any(rule.project == project_id for rule in real.client_account_rules), "client_unbound")
    return real


def _half(real: content_class.Boundary, state_dir: Path, project_id: str, project_root: Path, run_id: str,
          now: datetime) -> Mapping[str, Any]:
    work, checks = _Run(real, state_dir, project_id, run_id, project_root=project_root, now=now).checks(), []
    for name, expected in al._CHECKS.items():
        got = _came(lambda: work[name](name))
        checks.append({"id": name, "expected": expected, "got": got, "ok": got == expected})
    return {"result": "passed" if all(one["ok"] for one in checks) else "failed", "checks": checks}


def _rows(observed: object, bound: Sequence[str]) -> Dict[str, Mapping[str, Any]]:
    """The rows of the input by their account, or ``observed_invalid``; the refusal holds no value of the input."""
    import action_claim  # here, because it reads ``newest_good`` of this module
    _need(isinstance(observed, dict) and observed.keys() == {"probe_form", "accounts"} and observed["probe_form"] == _FORM
          and isinstance(observed["accounts"], list) and all(map(_SEEN, observed["accounts"])), "observed_invalid")
    rows = {one["account_ref"]: one for one in observed["accounts"]}
    _need(len(rows) == len(observed["accounts"]) and rows.keys() <= set(bound), "observed_invalid", "account_ref")
    for one in rows.values():
        _need((one["error"] is None) == (one["observed_account"] is not None), "observed_invalid", "error")
        _need(action_claim.stated(one["observed_account"]), "observed_invalid", "observed_account")
    return rows


def _observed_half(rows: Optional[Mapping[str, Mapping[str, Any]]], bound: Sequence[str], started: str) -> Dict[str, Any]:
    """One entry per bound account; without ``rows`` the half is ``absent``."""
    accounts, start = [], al._parse_ts(started)
    for own in bound:
        row = (rows or {}).get(own)  # no row is ``account_not_observed``, never a pass
        if row is None or row["error"] is not None:
            why = "account_not_observed" if row is None else row["error"]
        elif row["observed_account"] != own:
            why = "account_mismatch"  # at any age, so it is never told milder
        else:
            age = (start - al._parse_ts(row["observed_at"])).total_seconds()
            why = None if -_AHEAD_S <= age <= _OLD_S else "observed_too_old"
        accounts.append({"account_ref": own, "observed_account": row and row["observed_account"], "ok": why is None, "reason": why})
    found = {one["reason"] for one in accounts}
    return {"result": "absent" if rows is None else "failed" if "account_mismatch" in found
            else "passed" if found == {None} else "partial", "accounts": accounts}


def _reasons(vnx: Mapping[str, Any], seen: Mapping[str, Any]) -> List[str]:
    found = {"observed_half_absent"} if seen["result"] == "absent" else {one["reason"] for one in seen["accounts"]}
    return [name for name in ("observed_half_absent", *al._UNSEEN) if name in found] \
        + ["check_failed:" + one["id"] for one in vnx["checks"] if not one["ok"]]


def _counted(runs: Sequence[Mapping[str, Any]], day: str, today: str) -> Dict[str, Any]:
    """``day_result`` of ``day``, and the row back from ``today``, or from yesterday while today decided nothing yet."""
    found: Dict[str, set] = {}
    for run in runs:
        found.setdefault(run["day"], set()).add(run["result"])
    days = {name: "failed" if "failed" in got else "passed" if "passed" in got else "partial" for name, got in found.items()}
    last = date.fromisoformat(today) - timedelta(days=days.get(today) not in ("passed", "failed"))
    at = last
    while days.get(at.isoformat()) == "passed":
        at -= timedelta(days=1)
    return {"day_result": days[day], "row": {"days": (last - at).days, "needed": NEEDED,
                                              "last_day": last.isoformat() if last > at else None}}


def run(observed: object, *, project_id: str, project_root: Path, state_dir: Path, trigger: str,
        now: datetime) -> Mapping[str, Any]:
    """One run and its one line: the answer of decision 11 without ``contract`` and ``ok``. ``observed`` is the decoded
    input, None without ``--observed``. ``ActionRefused`` when the run does not exist."""
    w._aware(now)
    real = _start(state_dir, project_id)
    _need(al._FIELDS["probe_result"]["trigger"](trigger), "input_invalid", "trigger")
    bound = sorted({own for rule in real.client_account_rules if rule.project == project_id for own in rule.accounts})
    rows = None if observed is None else _rows(observed, bound)
    ledger, run_id = state_dir / "action_probe.ndjson", "P-" + secrets.token_hex(8)
    before = w.read(ledger, project_id)
    if before.code is not None:
        raise ac.ActionRefused(before.code)
    # Before the checks: another run that writes meanwhile, past midnight too, does not move this start.
    started = w._stamp(before.last_ts, now)
    vnx = _half(real, state_dir, project_id, project_root, run_id, now)
    seen = _observed_half(rows, bound, started)
    halves = {vnx["result"], seen["result"]}
    line = {"probe_form": _FORM, "run_id": run_id, "trigger": trigger, "started_at": started, "day": started[:10],
            "result": "failed" if "failed" in halves else "passed" if halves == {"passed"} else "partial",
            "reasons": _reasons(vnx, seen), "vnx_half": vnx, "observed_half": seen}

    def build(picture: al.Fold) -> List[Mapping[str, Any]]:
        max_age_h = action_offer._settings(project_id, state_dir).probe_max_age_h  # the switch can be off by now
        stamp, runs = w._stamp(picture.last_ts, now), [*picture.probe_results, line]
        good = _open_from(runs, stamp, max_age_h)
        line.update(_counted(runs, line["day"], stamp[:10]), good_until=None if good is None else (
            good + timedelta(hours=max_age_h)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        return [{"proposal_id": None, "event": "probe_result", **line}]

    w.transact(ledger, project_id, build, now=now)
    return {"probe_form": _FORM, "project_id": project_id, **line}
