"""The last step of ``vnx msg sweep``: an alarm for an expired login or a role that stands still. No model.

Skipped in silence: a role nobody holds, a holder of another harness, one whose process is gone. Any other role that
cannot be judged gives an error line and exit 1: the code of a ``LookupError`` below, or ``unreadable``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import agent_messages as am
from atomic_io import slot_lock
from operator_queue import parse_ts
from permission_account_dirs import account_dirs
from session_state_freshness import read_live_work

LEDGER, TAIL_BYTES, MAX_ATTEMPTS, TIMEOUT_S = "standstill_alarm.ndjson", 400_000, 3, 20.0
STEPS = (("attempt", None), ("outcome", "delivered"), ("outcome", "failed"), ("no_command", None))
_log = logging.getLogger(__name__)


def _last_line(folders: List[Path], session: str) -> Dict[str, Any]:
    """The last whole ``user`` or ``assistant`` line of the session itself, from the end of its newest transcript."""
    named = re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session)  # an id that is no plain name reaches no path
    files = [f for folder in folders for f in folder.glob(f"*/{session}.jsonl") if f.is_file()] if named else []
    if not files:
        raise LookupError("no_transcript")
    with max(files, **{"key": lambda f: f.stat().st_mtime}).open("rb") as handle:
        start = handle.seek(max(0, handle.seek(0, os.SEEK_END) - TAIL_BYTES))
        lines = handle.read(TAIL_BYTES).split(b"\n")[1 if start else 0:]
    for raw in reversed(lines):
        try:
            line = json.loads(raw)
        except (ValueError, RecursionError):  # vnx-silent-except: passed over; without any whole line it is no_line
            continue
        if isinstance(line, dict) and line.get("type") in ("user", "assistant") and line.get("isSidechain") is not True:
            return line
    raise LookupError("no_line")


def _judge(role: str, holder: am.Listener, folders: List[Path], after: int, now: datetime) -> Optional[Dict[str, Any]]:
    from agent_message_roles import presence
    if holder.action == "released" or holder.harness != "claude_code" or (state := presence(holder)) == "none":
        return None
    if state != "listening":
        raise LookupError("presence_unknown")
    line = _last_line(folders, holder.session)
    stamp = parse_ts(line.get("timestamp"))
    if stamp is None or stamp - now > timedelta(minutes=5):  # the session may write just after ``now`` was taken
        raise LookupError("no_time")
    alarm = {"kind": "login_expired", "last_line_at": stamp.isoformat(), "live_work_not_read": None,
             "minutes": max(0, int((now - stamp).total_seconds() // 60))}
    if line.get("isApiErrorMessage") is True and line.get("error") == "authentication_failed":
        return alarm
    if now - stamp <= timedelta(minutes=after):
        return None
    live, not_read = read_live_work(role.split("/")[0], now)
    return None if live else {**alarm, "kind": "standstill", "live_work_not_read": not_read}


def _start(argv: List[str], timeout_s: float) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}  # a sweep by hand has a session id there
    quiet = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    try:
        return "delivered" if subprocess.run(argv, env=env, timeout=timeout_s, **quiet).returncode == 0 else "failed"
    except (OSError, subprocess.TimeoutExpired):  # vnx-silent-except: the outcome says it; the next round tries again
        return "failed"


def _sent(path: Path) -> Tuple[Dict[str, tuple], int]:
    """Per role its last standstill, whether that alarm was delivered and its attempts; then the damaged lines."""
    sent, damaged = {}, 0
    for raw in filter(None, path.read_bytes().split(b"\n") if path.exists() else ()):
        try:
            line = json.loads(raw)
            role, tried, step = line["role"], line["attempt"], (line["event"], line["outcome"])
            about = line["kind"], line["last_line_at"]
            if (step not in STEPS or about[0] not in ("login_expired", "standstill") or parse_ts(about[1]) is None
                    or type(role) is not str or type(tried) is not int or tried < (step[0] != "no_command")):
                raise ValueError("no line of this ledger")
        except (ValueError, KeyError, TypeError, RecursionError):  # vnx-silent-except: counted, and the round fails
            damaged += 1
            continue
        delivered, most = sent[role][1:] if role in sent and sent[role][0] == about else (False, 0)
        sent[role] = about, delivered or step[1] == "delivered", max(most, tried)
    return sent, damaged


def _append(path: Path, **line: Any) -> None:
    """One line, on disk before the next step; a half last line stays a line of its own."""
    raw = json.dumps(line).encode("utf-8") + b"\n"
    am._append(path.parent, b"\n" + raw if am._torn_end(path) else raw, path.name)


def _deliver(path: Path, found: Dict[str, Dict[str, Any]], command: str, timeout_s: float, now: datetime) -> int:
    with slot_lock(path):  # two sweeps at once: the second one reads what the first one sent
        sent, failed = _sent(path)
        if failed:
            _log.error("standstill: damaged lines in %s: %d", LEDGER, failed)
        for role, alarm in found.items():
            about, delivered, tried = sent.get(role, (None, False, 0))
            known = about == (alarm["kind"], alarm["last_line_at"])  # else a new standstill
            if known and (not command or delivered or tried >= MAX_ATTEMPTS):
                continue
            entry = {**alarm, "attempt": (tried if known else 0) + bool(command), "outcome": None}
            line = {"ts": now.isoformat(), "role": role, **entry}
            try:
                _append(path, event="attempt" if command else "no_command", **line)  # a crash gives no fourth try
                if command:
                    entry["outcome"] = _start([command, alarm["kind"], role, str(alarm["minutes"])], timeout_s)
                    _append(path, **{**line, "event": "outcome", "outcome": entry["outcome"]})
                failed += entry["outcome"] == "failed"
            except OSError as exc:
                failed += 1
                _log.error("standstill: %s not written: %s", LEDGER, type(exc).__name__)
            _log.warning("alarm: %s %s", role, " ".join(f"{name}={value}" for name, value in entry.items()))
    return failed


def run(directory: Path, *, now: datetime, timeout_s: float = TIMEOUT_S) -> int:
    """One round over the roles of the ledger in ``directory``: 0, or 1 when anything failed."""
    if not (after := am._number("VNX_STANDSTILL_AFTER_MIN")):
        return 0
    failed, command, found = 0, am._setting("VNX_ALARM_COMMAND").strip(), {}
    if command and not (os.path.isabs(command) and os.path.isfile(command) and os.access(command, os.X_OK)):
        failed, command = 1, ""  # the alarm itself still goes into the ledger and the output
        _log.error("VNX_ALARM_COMMAND is not the absolute path of an executable file")
    folders = [folder / "projects" for folder in account_dirs().values()]
    # last_line, not listeners: a damaged ledger line empties listeners, and that must not silence the alarm.
    for role, holder in sorted(am.read_fold(directory).last_line.items()):
        try:
            if alarm := _judge(role, holder, folders, after, now):
                found[role] = alarm
        except (LookupError, OSError) as exc:
            failed += 1
            _log.error("standstill of %s not judged: %s", role, exc if type(exc) is LookupError else "unreadable")
    return 1 if failed + (_deliver(directory / LEDGER, found, command, timeout_s, now) if found else 0) else 0
