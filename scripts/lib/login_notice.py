"""login_notice.py — when does each claude login the fabric uses end (OI-3664, part 2)?

``measure`` is one measurement for the T0 state and ``vnx doctor``. It writes nothing and never raises.
``refresh`` also keeps the one inbox point of this machine (ADR-076 amendment 2026-12-26).
Only the states and dates that ``claude_login`` reads leave this module. A login that is not
visible from here is ``unseen``, never ``ended``: only a date in the past says that.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import claude_login
import operator_queue as oq
from standing_grants import _setting  # the project row or the default: no environment, no global file
from vnx_ids import PROJECT_ID_RE

DAYS, DEFAULT_DAYS = "VNX_LOGIN_NOTICE_DAYS", 7
BRON, REF, OPENED_BY = 8, f"config:{DAYS}", "login-notice"
_WAIT_S = 0.2  # seconds for a locked settings store
_INBOX_WAIT_S = 2  # seconds for the lock of the inbox: one budget for all writes of a build
_TIMEOUT_SECONDS = 3  # shorter than the door's: this runs in every state build
_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
_STATUS_ORDER = ("ended", "ending", "unseen", "good")


def _shown(path: Path, home: Path) -> str:
    if path == home:
        return "~"
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def _env_for(path: Path, default: Path) -> Dict[str, str]:
    """The env that asks for the login of ``path``. The CLI keeps one login per VALUE of the
    variable, so the default folder is asked without it, and the folder of this process with
    the value exactly as this process has it."""
    env = claude_login.builder_env(os.environ)
    own = env.pop(_CONFIG_DIR_ENV, None)
    if path == default:
        return env
    same = bool(own) and Path(own).expanduser().resolve() == path
    env[_CONFIG_DIR_ENV] = own if same else str(path)
    return env


def _entry(folder: str, state: str, why: str = "", last: Optional[datetime] = None) -> Dict[str, Any]:
    first = last - claude_login.ENDING_WINDOW if last else None
    return {"folder": folder, "state": state,
            "first_date": first.astimezone(timezone.utc).isoformat() if first else None,
            "last_date": last.isoformat() if last else None, "why": why}


def _judged(folder: str, login: "claude_login.Login", now: datetime, days: int) -> Dict[str, Any]:
    last = login.ends_at
    if login.state == "unmeasured":
        return _entry(folder, "unseen", "no binary" if login.why == "no claude binary" else "no answer")
    if last is not None and last <= now:
        return _entry(folder, "ended", last=last)
    if login.state == "signed_out":
        return _entry(folder, "unseen", "signed out from here", last)
    warn_from = last - claude_login.ENDING_WINDOW - timedelta(days=days) if last else None
    return _entry(folder, "ending" if warn_from and now >= warn_from else "good", last=last)


def _ask(path: Path, home: Path, default: Path, now: datetime, days: int) -> Tuple[Dict[str, Any], str]:
    """One folder: its entry and the command that renews its login."""
    folder = _shown(path, home)
    try:
        env = _env_for(path, default)
        renew = claude_login.renew_command(env)
        # A folder that is not there is not asked: the CLI would make files in it.
        there = path.exists() or (path == default and (home / ".claude.json").exists())
        if not there:
            return _entry(folder, "unseen", "no such folder"), renew
        login = claude_login.read(env, now=now, timeout=_TIMEOUT_SECONDS)
        return _judged(folder, login, now, days), renew
    except Exception:  # vnx-silent-except: returned as unseen, which the line names
        return _entry(folder, "unseen", "no answer"), ""


def _named(entry: Dict[str, Any]) -> str:
    folder, state = entry["folder"], entry["state"]
    if state == "unseen":
        return f"{folder} is not seen ({entry['why']})"
    verb = "has ended, its end lay" if state == "ended" else "ends"
    return f"{folder} {verb} between {entry['first_date'][:10]} and {entry['last_date'][:10]}"


def _answer(logins: List[Dict[str, Any]], renews: List[str]) -> Dict[str, Any]:
    states = {entry["state"] for entry in logins}
    status = next((state for state in _STATUS_ORDER if state in states), "unseen")
    due = [(entry["last_date"], renew, entry["folder"]) for entry, renew in zip(logins, renews)
           if entry["state"] in ("ended", "ending")]
    _, renew, first = min(due) if due else (None, None, None)
    parts = [_named(entry) for entry in logins if entry["state"] != "good"]
    line = "logins: " + ("; ".join(parts) if parts else "every claude login is good")
    if renew:
        line += f", log in again with: {renew}"
    return {"status": status, "logins": logins, "renew": renew or None, "due": first, "line": line}


def unmeasured(why: str) -> Dict[str, Any]:
    """The answer when nothing could be measured at all."""
    return {"status": "unseen", "logins": [], "renew": None, "due": None, "line": f"logins: not measured ({why})"}


def measure(*, now: datetime, days: int = DEFAULT_DAYS) -> Dict[str, Any]:
    """The login of every account folder. ``days`` is how long before the first end date a
    login counts as ``ending``."""
    try:
        from permission_account_dirs import account_dirs  # noqa: PLC0415

        home = Path.home().resolve()
        default = (home / ".claude").resolve()
        asked = [_ask(path, home, default, now, days) for path in account_dirs().values()]
        return _answer([entry for entry, _ in asked], [renew for _, renew in asked])
    except Exception as exc:  # vnx-silent-except: returned as unseen with the reason; never raises
        return unmeasured(f"the account folders cannot be read: {type(exc).__name__}")


def _owner() -> Optional[str]:
    """The first project of the registry; ``None`` when it names none, and then each project is its own owner."""
    try:
        first = json.loads((Path.home() / ".vnx" / "projects.json").read_text(encoding="utf-8"))["projects"][0]["project_id"]
        return first if PROJECT_ID_RE.fullmatch(first) else None
    except (OSError, ValueError, LookupError, TypeError, RecursionError):  # vnx-silent-except: more points, never none
        return None


def _outcome(opened: Dict[str, Any], state: Dict[str, Any], days: int) -> Optional[Tuple[str, str]]:
    """How the point that ``opened`` began closes now, as ``(uitkomst, bewijs)``; ``None`` leaves it open."""
    if days == 0:
        return "vervallen", f"{DAYS} is 0"
    entry = next((one for one in state["logins"] if one["folder"] == opened.get("login_folder")), None)
    if entry is None or entry["state"] != "good":
        return None  # not seen is not renewed
    if entry["last_date"] == opened.get("login_last_date"):  # good by a lower setting, not by a renewal
        return "vervallen", f"{entry['folder']} still ends on {entry['last_date']}, {DAYS} is {days}"
    return "beantwoord", f"{entry['folder']} is good, " + (
        f"its new end date is {entry['last_date']}" if entry["last_date"] else "without an end date")


def sync_inbox(project_id: str, state_dir: Path, state: Dict[str, Any], days: int, now: datetime) -> None:
    """At most one open point, about one folder. A build that closes it opens no other: the next build does.
    A lock that is not free within the budget raises TimeoutError."""
    lines = oq.read_lines(project_id, state_dir=state_dir)
    where = {"now": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "state_dir": state_dir, "deadline": time.monotonic() + _INBOX_WAIT_S}
    own = {one["point_id"]: one for one in lines if one["kind"] == "opened" and one["opened_by"] == OPENED_BY}
    same = [one for one in oq._fold(lines).values() if (one["bron"], one["ref"]) == (BRON, REF)]
    held = [one["point_id"] for one in same if one["point_id"] in own and one["state"] == "open"]
    for pid in held:
        if end := _outcome(own[pid], state, days):
            oq.close_point(project_id, pid, uitkomst=end[0], bewijs=end[1], beantwoord_door=OPENED_BY, **where)
    if held or days == 0 or state["due"] is None:
        return
    entry = next(one for one in state["logins"] if one["folder"] == state["due"])
    verb = "has ended, its end lay" if entry["state"] == "ended" else "ends"
    oq.open_point(project_id, bron=BRON, ref=REF, opened_by=OPENED_BY, revisie=max((p["revisie"] for p in same), default=0) + 1, **where,
                  vraag=f"A Claude login {verb} between {entry['first_date'][:10]} and {entry['last_date'][:10]}. Then every T0 "
                        f"and builder on it stops. Log in again for {entry['folder']}"[:200],
                  sluit_bij="a login with a new end date", kopieerblok=state["renew"] or "",
                  extra={"login_folder": entry["folder"], "login_last_date": entry["last_date"]})


def refresh(project_id: str, state_dir: Path, *, now: datetime) -> Dict[str, Any]:
    """``measure`` with the days of the project, and then the inbox of the owner. What went wrong stands in the line."""
    text = _setting(DAYS, project_id, state_dir, _WAIT_S)
    counts = re.fullmatch(r"[0-9]|[12][0-9]|30", text or "")
    days = int(text) if counts else DEFAULT_DAYS
    state = measure(now=now, days=days)
    if text is None:  # it may be 0, so the inbox stays as it is
        state["line"] += f"; {DAYS} cannot be read, {DEFAULT_DAYS} counts and the inbox is not up to date"
        return state
    if not counts:
        state["line"] += f"; {DAYS} does not count: it is no whole number from 0 to 30, {DEFAULT_DAYS} counts"
    try:
        if _owner() in (None, project_id):
            sync_inbox(project_id, state_dir, state, days, now)
    except (oq.QueueRefused, oq.QueueUnreadable, OSError) as exc:
        state["line"] += f"; the inbox is not up to date ({type(exc).__name__})"
    return state
