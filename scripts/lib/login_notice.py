"""login_notice.py — when does each claude login the fabric uses end (OI-3664, part 2a)?

One measurement for the T0 state and ``vnx doctor``. It writes nothing and never raises.
Only the states and dates that ``claude_login`` reads leave this module. A login that is not
visible from here is ``unseen``, never ``ended``: only a date in the past says that.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import claude_login

DEFAULT_DAYS = 7
_TIMEOUT_SECONDS = 3  # shorter than the door's: this runs in every state build
_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
_STATUS_ORDER = ("ended", "ending", "good", "unseen")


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
    due = [(entry["last_date"], renew) for entry, renew in zip(logins, renews)
           if entry["state"] in ("ended", "ending")]
    renew = (min(due)[1] or None) if due else None
    parts = [_named(entry) for entry in logins if entry["state"] != "good"]
    line = "logins: " + ("; ".join(parts) if parts else "every claude login is good")
    if renew:
        line += f", log in again with: {renew}"
    return {"status": status, "logins": logins, "renew": renew, "line": line}


def unmeasured(why: str) -> Dict[str, Any]:
    """The answer when nothing could be measured at all."""
    return {"status": "unseen", "logins": [], "renew": None, "line": f"logins: not measured ({why})"}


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
