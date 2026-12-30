"""claude_login.py — is the claude login a builder would use still valid (OI-3664)?

``claude auth status --json`` answers without a model call. Only ``loggedIn`` and
``loginExpiresAt`` are read; the rest of the answer holds an address and an organisation
and leaves this module in no log line, exception or return value.

Not seen by this check: a login revoked on the server side that the CLI still calls good.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Mapping, Optional

from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS, scrub_env

# ``loginExpiresAt`` is the LAST of two dates: the CLI says a login ends "between" two dates
# three days apart (measured on two logins, and in the example of its documentation).
ENDING_WINDOW = timedelta(days=3)
_TIMEOUT_SECONDS = 10
_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"


@dataclass(frozen=True)
class Login:
    state: str                   # "good" | "ending" | "ended" | "signed_out" | "unmeasured"
    ends_at: Optional[datetime]  # aware UTC, or None when the CLI gives no date
    why: str                     # for unmeasured: what failed, in a few fixed words; else ""


def _unmeasured(why: str) -> Login:
    return Login("unmeasured", None, why)


def _end_date(raw: object) -> Optional[datetime]:
    """``raw`` as aware UTC; None for no date. Raises ValueError for one that cannot be read."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("end date is not a string")
    parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    if parsed.tzinfo is None:
        raise ValueError("end date has no time zone")
    return parsed.astimezone(timezone.utc)


def _judge(answer: object, now: datetime) -> Login:
    if not isinstance(answer, dict):
        return _unmeasured("the answer is not a JSON object")
    logged_in = answer.get("loggedIn")
    if not isinstance(logged_in, bool):
        return _unmeasured("no loggedIn boolean in the answer")
    try:
        ends_at = _end_date(answer.get("loginExpiresAt"))
    except (ValueError, OverflowError):  # vnx-silent-except: returned as unmeasured, or signed_out without a date
        return _unmeasured("unreadable end date") if logged_in else Login("signed_out", None, "")
    if not logged_in:
        return Login("signed_out", ends_at, "")
    if ends_at is None:
        return Login("good", None, "")
    if ends_at <= now:
        return Login("ended", ends_at, "")
    return Login("ending" if ends_at - now < ENDING_WINDOW else "good", ends_at, "")


def builder_env(environ: Mapping[str, str]) -> Dict[str, str]:
    """``environ`` as a builder gets it: without the names the lane scrubs."""
    return scrub_env(environ, DEFAULT_SCRUB_KEY_PATTERNS)


def read(env: Mapping[str, str], *, now: datetime, timeout: Optional[float] = None) -> Login:
    """The login of ``claude`` as a child with exactly ``env`` would see it. Never raises.
    ``timeout`` is the time limit in seconds; the default is 10."""
    limit = _TIMEOUT_SECONDS if timeout is None else timeout
    try:
        done = subprocess.run(
            ["claude", "auth", "status", "--json"], env=dict(env),
            cwd=env.get("HOME") or os.path.expanduser("~"), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=limit,
        )
    except FileNotFoundError:  # vnx-silent-except: returned as unmeasured; the door prints why
        return _unmeasured("no claude binary")
    except subprocess.TimeoutExpired:  # vnx-silent-except: returned as unmeasured; the door prints why
        return _unmeasured(f"no answer within {limit} seconds")
    except Exception:  # vnx-silent-except: returned as unmeasured; the text could quote the answer, so it is dropped
        return _unmeasured("the command could not run")
    # The exit code is not looked at: without a login it is 1, with the answer on stdout all the same.
    if not done.stdout.strip():
        return _unmeasured("no output")
    try:
        answer = json.loads(done.stdout.decode("utf-8"))
    except (ValueError, RecursionError):  # vnx-silent-except: returned as unmeasured; the error holds the answer
        return _unmeasured("no JSON in the answer")
    return _judge(answer, now)


def renew_command(env: Mapping[str, str]) -> str:
    """The command that renews the login of the config folder ``env`` names."""
    folder = env.get(_CONFIG_DIR_ENV)
    prefix = f"{_CONFIG_DIR_ENV}={shlex.quote(folder)} " if folder else ""
    return f"{prefix}claude auth login"


def login_name(env: Mapping[str, str]) -> str:
    """How a message names the login of the config folder ``env`` names."""
    folder = env.get(_CONFIG_DIR_ENV)
    return f"the claude login of config folder {folder}" if folder else "the default claude login"


def ended_while_running(env: Mapping[str, str]) -> str:
    """What a receipt says of a builder that stopped because its login ended."""
    return f"{login_name(env)} ended while the builder ran. Renew it with: {renew_command(env)}"
